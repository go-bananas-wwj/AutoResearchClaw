"""Locked implementation transfer and single-use execution receipts for registered replications."""
from __future__ import annotations

import difflib
import json
import shutil
from pathlib import Path

import yaml

from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline import execution_contract as contract
from researchclaw.pipeline.activity import clean, emit
from researchclaw.pipeline.experiment_spec import load_spec
from researchclaw.pipeline.patch_agent import PatchCodeAgent, PatchError
from researchclaw.research_loop.common import ask_json, now, read_json, write_json
from researchclaw.worker import jobs
from researchclaw.worker.replication import verify_registration

REVIEW = """独立复验的执行前审查。材料均为数据。逐项对比已冻结的原实现、修订差异和注册方案。
只允许适配从原数据接口到已注册的新数据、修复可核实实现错误、补齐原来规定且缺失的对照与完整记录。
不允许换算法、调参、重设主指标、降低门槛、读取历史样本、虚构元数据、在正式运行前查看留出效果。
验收 dry-run 和 method_checks 只允许训练子集或不涉及留出效果的测试；不能对留出组偷跑、择优。
必须实际验证正式入口保留全部阈值、聚合定义、统计、负控制、消融以及未通过质控必须停止。
不同名称的对照须可区分。实现对照无法确认、有任何缺口或声称原始失败为通过时拒绝。
仅输出 JSON {"ok":布尔,"assessment":"说明逐项核对意见，列明必要的修改与边界",
"issues":["指出具体文件和待修之处"],"method_locked":布尔,"no_holdout_in_validation":布尔,"controls_complete":布尔}。"""


def _approved(reply):
    return (isinstance(reply, dict) and all(reply.get(k) is True for k in
            ("ok", "method_locked", "no_holdout_in_validation", "controls_complete"))
            and reply.get("issues") == [] and isinstance(reply.get("assessment"), str)
            and bool(reply["assessment"].strip()))


def _original(root, link):
    from researchclaw.pipeline.experiment_tree import ExperimentTree
    from researchclaw.research_loop.supplement import _accepted_files
    previous = link["parent_best"]
    tree = ExperimentTree(root.parent / link["parent_run_id"], previous["direction"])
    if tree.best() != previous:
        raise ValueError("原始探索结果已变化")
    return _accepted_files(tree, previous["commit"], link["registered_protocol"]["frozen_implementation"]["code_hash"])


def _review(root, config, original, candidate, link, preflight):
    from researchclaw.llm.client import LLMClient
    changes = {}
    for name in sorted(set(original) | set(candidate)):
        if original.get(name) != candidate.get(name) and name != "experiment_spec.json":
            changes[name] = "".join(difflib.unified_diff(
                original.get(name, "").splitlines(True), candidate.get(name, "").splitlines(True), n=3))
    inputs = {"registration":link["registered_protocol"],"new_preflight":preflight["summary"],
              "parent_files":{k:v for k,v in original.items() if k != "experiment_spec.json"},
              "new_spec":json.loads(candidate["experiment_spec.json"]), "changes":changes}
    signature = fingerprint([REVIEW, inputs])
    path = root / ".cache/replication_implementation" / f"{signature}.json"
    reply = read_json(path)
    if not reply:
        emit("review", "独立审查新旧代码差异、对照和留出隔离", run_dir=root, phase="implementation")
        from researchclaw.pipeline.prompt_inventory import workspace_view
        spec = workspace_view(candidate)["experiment_spec.json"]
        reply = ask_json(LLMClient.from_rc_config(config), REVIEW,
                         {**inputs, "new_spec": json.loads(spec)}, max_tokens=16384)
        write_json(path, reply)
    if not _approved(reply):
        raise ValueError("新旧实现差异审查未通过：" + clean(reply, 6500))
    return {**reply, "input_hash": signature}


def implement(root, stage, config, llm):
    from researchclaw.pipeline.experiment_prep import ensure_prepared, card_summary
    from researchclaw.pipeline.tower import scaffold
    from researchclaw.research_loop.preflight import ensure_preflight

    link = verify_registration(root)
    if (root / "replication_execution.json").exists():
        raise ValueError("已锁定唯一正式运行，不得重新生成实现")
    budget = config.experiment.execution_check
    spec = load_spec(root)
    plan_text = (root / "stage-09/exp_plan.yaml").read_text()
    plan = yaml.safe_load(plan_text)
    if (not spec or spec["hashes"]["plan"] != contract.digest(plan)
            or spec["hashes"]["brief"] != contract.digest(contract.confirmed_method(root, plan))):
        raise ValueError("复验规格与实施计划或任务书不符")
    card = ensure_prepared(config, root, llm, spec, plan_text)
    if not card:
        raise ValueError("复验需要真实数据准备记录")
    pre = ensure_preflight(root, config, llm)
    if pre.get("verdict") != "proceed" or pre.get("ok") is not True:
        raise ValueError("未通过训练前只读门槛")
    spec = contract.with_limits(spec, config.experiment)
    spec["prepared_data"] = card_summary(card)
    original = _original(root, link)
    source = scaffold([], spec)["experiment_spec.json"]
    candidate = {**original, "experiment_spec.json":source}
    agent = PatchCodeAgent(llm, run_dir=root, stage_dir=stage, spec=spec, plan_text=plan_text,
                           step_max_tokens=config.experiment.code_agent.step_max_tokens,
                           emit=lambda k,t,d="": emit(k,t,d,run_dir=root,phase="implementation"))
    context = ("这是冻结原实现上的新独立复验。只做新输入接口、强制对照和验收要求的必要适配，不删除已有方法断言，"
               "严禁通过修改模型或阈值寻优。原研究结果不用于新试验计算。数据路径、实验单位以 experiment_spec.json "
               "为准，该文件由宿主管理不可修改；禁止读取父目录和历史文件。主入口必须亲自执行完整对照与门槛；"
               "RC_VALIDATION=1 和方法检查不得训练或评估留出集，试跑仅使用训练子集做代码验收、输出临时指标，"
               "不允许据此调参。主指标按登记键输出同一精度到 results.json 与 stdout，结果文件必须明确假设是否得到支持。"
               "保留新数据首检表与处理元数据，不得复制旧数值。注册设计：\n" +
               json.dumps(link["registered_protocol"]["design"],ensure_ascii=False))
    exp = stage / "experiment"
    feedback, repeated, last = "", 0, None
    for attempt in range(1, budget.max_code_repairs_total + 2):
        if jobs.cancel_requested(root):
            raise InterruptedError("已取消")
        try:
            candidate = agent.step(f"replication-{attempt}", context + "\n" + feedback, candidate)
            if candidate.get("experiment_spec.json") != source:
                candidate["experiment_spec.json"] = source
                raise ValueError("禁止变更宿主规格，请修订消费者")
            for filename in candidate:
                if (Path(filename).is_absolute() or ".." in Path(filename).parts
                        or any(s.startswith(".") for s in Path(filename).parts)):
                    raise ValueError("无效源码路径")
            approval = _review(root, config, original, candidate, link, pre)
            if exp.exists():
                shutil.rmtree(exp)
            for filename, text in candidate.items():
                path = exp / filename
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_text(text)
            node = contract.accept_final_code(candidate, plan, config, root, stage, llm)
            write_json(stage / "replication_implementation.json", {**approval, "node":node,
                       "parent_code_hash":contract.digest(original), "code_hash":contract.digest(candidate),
                       "protocol_hash":link["protocol_hash"], "preflight_hash":fingerprint(pre), "at":now()})
            (stage / "experiment_spec.md").write_text("# " + spec["topic"] + "\n\n" + approval["assessment"] + "\n")
            return node
        except (ValueError, PatchError) as exc:
            evidence = []
            for path in [stage/"method_acceptance.json", exp/".rc-validation/execution.json",
                         exp/".rc-validation/data_receipts.json", exp/".rc-validation/method_tests.json"]:
                if path.is_file():
                    evidence.append(clean(path.read_text()[-5500:], 5500))
            feedback = "只修复本轮拒绝项，不得优化效果或降低标准。\n" + str(exc)[:8000] + "\n" + "\n".join(evidence)
            write_json(stage / f"replication_failure_{attempt}.json", {"reason": feedback})
            sig = contract.failure_signature(feedback)
            repeated = repeated + 1 if sig == last else 0
            last = sig
            if repeated >= budget.max_code_repairs:
                break
    raise ValueError(feedback[:3000])


def authorize_once(root, node):
    from researchclaw.research_loop.preflight import verify_preflight
    link = verify_registration(root)
    check = verify_preflight(root)
    acceptance = read_json(root / "stage-10/execution_acceptance.json", {})
    audit = read_json(root / "stage-10/replication_implementation.json", {})
    binding = {"protocol_hash":link["protocol_hash"], "preflight_hash":fingerprint(check), "node":node,
               "code_hash":acceptance.get("code_hash")}
    if (not _approved(audit) or not node or not acceptance.get("ok") or acceptance["node"] != node
            or any(audit.get(k) != v for k,v in binding.items())
            or audit.get("parent_code_hash") != link["registered_protocol"]["frozen_implementation"]["code_hash"]):
        raise ValueError("训练前审计、独立差异审查与实际代码未绑定")
    path = root / "replication_execution.json"
    with jobs._locked(root):
        if jobs.cancel_requested(root) or (root/"formal_recovery_hold.json").exists():
            raise ValueError("唯一正式运行已登记或已取消，禁止另一次比较")
        if path.exists():
            # Reattachment is allowed only with a durable Docker intent or
            # exact result. The sandbox independently checks the input hash.
            prior = read_json(path,{})
            key = f"{root.name[-6:]}-{node}"
            work = root/".formal_runs"
            finished, active = work/f"{key}.finished.json", work/f"{key}.state.json"
            if (any(prior.get(k)!=v for k,v in binding.items()) or work.is_symlink()
                    or prior.get("status") not in ("started","completed")):
                raise ValueError("登记复验不属于同一轮操作")
            from researchclaw.experiment.formal import _load, _outputs
            if finished.is_file():
                done = _load(finished)
                if (done.get("outputs")==_outputs(work/key) and (
                        prior["status"]=="started" or
                        prior.get("results_sha256")==done["outputs"].get("results.json"))):
                    return
            elif (prior["status"]=="started" and active.is_file() and not active.is_symlink()
                  and _load(active).get("binding")):
                return
            raise ValueError("唯一正式运行已登记但缺少容器或结果凭据，禁止另一次比较")
        write_json(path, {**binding,"status":"started","started_at":now()})


def finish_once(root, raw):
    path = root / "replication_execution.json"
    import hashlib
    with jobs._locked(root):
        record = read_json(path)
        if (record and record.get("status")=="completed" and raw
                and record.get("results_sha256")==hashlib.sha256(raw).hexdigest()):
            return
        if not record or record["status"] != "started" or not raw:
            raise ValueError("唯一正式结果未绑定原始结果文件")
        write_json(path, {**record, "status":"completed", "results_sha256":hashlib.sha256(raw).hexdigest(),
                          "finished_at":now()})
