"""Durable co-pilot refinement. Reattach a registered candidate before proposing another one."""

from __future__ import annotations

from pathlib import Path
import re
import tempfile

from researchclaw.experiment import formal
from researchclaw.pipeline import execution_contract as contract
from researchclaw.pipeline.activity import clean
from researchclaw.pipeline.experiment_tree import primary_value
from researchclaw.pipeline.result_checks import scientific_stop
from researchclaw.pipeline.validation_review import ValidationHold
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs

DIRECTORY = ".linear_formal"


def _folders(root):
    base = root / DIRECTORY
    if base.is_symlink():
        raise ValueError("候选归档目录无效")
    if not base.exists():
        return []
    result = []
    for folder in sorted(base.iterdir()):
        if folder.name.startswith(".") and not folder.is_symlink():
            continue
        if (
            folder.is_symlink()
            or not re.fullmatch("step-[0-9]{4}", folder.name)
            or not folder.is_dir()
            or not (folder / "intent.json").is_file()
        ):
            raise ValueError("候选登记不完整")
        result.append(folder)
    return result


def _intent(root, folder):
    item = formal._load(folder / "intent.json")
    if (
        item.get("run_id") != root.name
        or not re.fullmatch("n[0-9]+", str(item.get("node")))
        or type(item.get("iteration")) is not int
        or folder.name != f"step-{item['iteration']:04d}"
        or item.get("acceptance", {}).get("node") != item["node"]
        or item["acceptance"].get("ok") is not True
        or contract.digest(item["files"]) != item["acceptance"].get("code_hash")
    ):
        raise ValueError("候选运行与原验收凭据不匹配")
    return item


def pending_node(root: Path):
    """Only one owner and one pending candidate may consume a detached slot."""
    pending = [f for f in _folders(root) if not (f / "finished.json").exists()]
    if len(pending) > 1:
        raise ValueError("存在多项未完成的正式候选")
    if pending:
        return _intent(root, pending[0])["node"]
    return None


def _save_attempt(root, workspace, acceptance, node, record, files, tree, plan, prior, config):
    receipt = read_json(acceptance / "execution_acceptance.json")
    body = {
        "run_id": root.name,
        "node": node,
        "iteration": record["iteration"],
        "record": record,
        "prior": prior,
        "plan": contract.digest(plan),
        "files": files,
        "commit": tree.node(node)["commit"],
        "acceptance": receipt,
        "mode": config.experiment.mode,
        "metric": config.experiment.metric_key,
        "timeout": config.experiment.time_budget_sec,
        "direction": config.experiment.metric_direction,
        "proof": {
            key: (workspace / ".rc-validation" / key).read_text() for key in receipt["validation_hashes"]
        },
        "method_review": read_json(acceptance / "method_acceptance.json"),
    }
    parent = root / DIRECTORY
    parent.mkdir(exist_ok=True)
    target = parent / f"step-{record['iteration']:04d}"
    with tempfile.TemporaryDirectory(prefix=".saving-", dir=parent) as d:
        formal._save(Path(d) / "intent.json", body)
        Path(d).rename(target)
    return target


def _restore(item, stage):
    """Rebuild the exact archived candidate and checks, never a new model output."""
    version = stage / f"experiment_v{item['iteration']}"
    accepted = stage / f"acceptance_v{item['iteration']}"
    for directory in (version, accepted, version / ".rc-validation"):
        if directory.is_symlink():
            raise ValueError("候选恢复目录无效")
    for key, text in {
        **item["files"],
        **{".rc-validation/" + k: v for k, v in item["proof"].items()},
    }.items():
        target = version / key
        if (
            Path(key).is_absolute()
            or ".." in Path(key).parts
            or target.resolve() != version.resolve() / key
            or (target.exists() and target.read_text() != text)
        ):
            raise ValueError("工作区内容与待恢复候选不符")
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
    for name, data in (
        ("execution_acceptance.json", item["acceptance"]),
        ("method_acceptance.json", item["method_review"]),
    ):
        path = accepted / name
        if path.is_symlink() or (path.exists() and read_json(path) != data):
            raise ValueError("候选批准已改变")
        if not path.exists():
            write_json(path, data)
    return version, accepted


def _load_result(root, folder, item):
    saved = formal._load(folder / "returned.json")
    key = f"{root.name[-6:]}-{item['node']}"
    if saved["node"] != item["node"] or saved["intent"] != contract.digest(item):
        raise ValueError("候选输出所属节点不符")
    if saved["detached"]:
        project = root / ".formal_runs" / key
    else:
        project = folder / "sandbox" / saved["project"]
        if not re.fullmatch(r"_(?:docker_)?project_[0-9]+", saved["project"]):
            raise ValueError("候选执行目录无效")
    if project.resolve() != root.resolve() / project.relative_to(root):
        raise ValueError("候选工作区指向其他目录")
    return formal._result(saved, project), project


def _run_once(root, folder, item, config, workspace):
    from researchclaw.experiment.factory import create_sandbox

    if (folder / "returned.json").is_file():
        return _load_result(root, folder, item)
    key = f"{root.name[-6:]}-{item['node']}"
    state_root = root / ".formal_runs"
    exp = config.experiment
    launch = folder / "launch.json"
    if launch.exists() and not any(
        (state_root / (key + end)).is_file() for end in (".state.json", ".finished.json")
    ):
        raise ValueError("不能确认原正式候选是否已经执行，保留工作区")
    sandbox = create_sandbox(exp, folder / "sandbox")
    detached = hasattr(sandbox, "run_project_detached")
    proof = {"key": key, "intent": contract.digest(item), "detached": detached}
    if launch.exists():
        if not detached or formal._load(launch) != proof:
            raise ValueError("不能确认原正式候选是否已经执行，保留工作区")
    else:
        formal._save(launch, proof)
    if detached:
        result = sandbox.run_project_detached(
            workspace, run_key=key, state_root=state_root, timeout_sec=exp.time_budget_sec
        )
        project = state_root / key
    else:
        result = sandbox.run_project(workspace, timeout_sec=exp.time_budget_sec)
        project = contract.sandbox_project(sandbox, exp.mode)
    formal._save(
        folder / "returned.json",
        {
            **proof,
            "node": item["node"],
            "project": project.name,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "elapsed_sec": result.elapsed_sec,
            "stdout": clean(result.stdout, len(result.stdout) + 1),
            "stderr": clean(result.stderr, len(result.stderr) + 1),
            "outputs": formal._outputs(project),
        },
    )
    return _load_result(root, folder, item)


def _finish(root, stage, folder, plan, config, tree):
    item = _intent(root, folder)
    node, exp = item["node"], config.experiment
    if (
        item["plan"] != contract.digest(plan)
        or item["mode"] != exp.mode
        or item["metric"] != exp.metric_key
        or item["timeout"] != exp.time_budget_sec
        or item["direction"] != exp.metric_direction
        or (tree.node(node) or {}).get("commit") != item["commit"]
    ):
        raise ValueError("候选执行配置或代码已变化")
    workspace, accepted = _restore(item, stage)
    finished = folder / "finished.json"
    if finished.exists():
        # Rebuilding an earlier log must not consume or veto the next iteration's pending review.
        done = formal._load(finished)
        _load_result(root, folder, item)
        if (
            done.get("intent") != contract.digest(item)
            or done.get("result") != contract.digest(formal._load(folder / "returned.json"))
            or done["record"].get("node") != node
            or item["acceptance"]["validation_hashes"] != contract._validation_hashes(workspace, plan)
            or item["acceptance"]["source_hash"] != contract.digest(contract.confirmed_method(root, plan))
        ):
            raise ValueError("候选最终记录无法核实")
        return done["record"], item
    if contract.verify_accepted_code(workspace, root, accepted_dir=accepted) != plan:
        raise ValueError("候选批准与实际实验计划不符")
    contract.verify_formal_inputs(root, config, plan, accepted, node=node)
    result, project = _run_once(root, folder, item, config, workspace)
    checked, failure, _ = contract.accept_formal_result(
        result,
        project,
        config=config,
        run_dir=root,
        plan=plan,
        metric_key=exp.metric_key,
        tree=tree,
        node=node,
        accepted_dir=accepted,
        output_dir=accepted,
    )
    if scientific_stop(root) or (root / "formal_recovery_hold.json").exists():
        raise ValidationHold("正式候选触发停止或证据待核对，禁止继续选优")
    record = {
        **item["record"],
        "node": node,
        "method_accepted": True,
        "formal_failure": failure,
        "sandbox": {
            "returncode": checked.returncode,
            "metrics": checked.metrics if not failure else {},
            "elapsed_sec": checked.elapsed_sec,
            "timed_out": checked.timed_out,
            "stdout": checked.stdout[:50000],
            "stderr": checked.stderr[:2000],
        },
        "ratchet_blocked": (tree.best() or {}).get("node") != node,
        "metric": None if failure else primary_value(checked.metrics, exp.metric_key, plan),
    }
    formal._save(
        finished,
        {
            "record": record,
            "intent": contract.digest(item),
            "result": contract.digest(formal._load(folder / "returned.json")),
        },
    )
    return record, item


def _protected_finish(root, stage, folder, plan, config, tree):
    if jobs.cancel_requested(root):
        raise InterruptedError("已请求停止候选评估")
    if scientific_stop(root) or (root / "formal_recovery_hold.json").exists():
        raise ValidationHold("正式实验已有停止记录")
    try:
        return _finish(root, stage, folder, plan, config, tree)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        if (
            not scientific_stop(root)
            and not jobs.cancel_requested(root)
            and not (root / "formal_recovery_hold.json").exists()
        ):
            write_json(
                root / "formal_recovery_hold.json", {"reason": clean(exc, 600), "phase": "linear_refine"}
            )
        raise ValidationHold(f"保留正式候选原件，禁止重复执行：{clean(exc, 500)}") from exc


def candidate(*, files, workspace, stage_dir, run_dir, config, llm, plan, record, prior=()):
    from researchclaw.worker import review_state

    if jobs.cancel_requested(run_dir):
        raise InterruptedError("已停止候选评估")
    if review_state.disposition(run_dir, 13) not in ("", "diagnostic_repair"):
        raise ValidationHold("项目已有停止或待处理的审查凭据，保留原实验记录")
    tree = contract._tree(run_dir, config)
    folder = run_dir / DIRECTORY / f"step-{record['iteration']:04d}"
    if folder.exists():
        existing = _intent(run_dir, folder)
        if existing["files"] != files:
            raise ValidationHold("不能用新代码覆盖已登记候选")
        node = existing["node"]
    else:
        if pending_node(run_dir):
            raise ValidationHold("应先接回正在执行的正式候选")
        accepted = stage_dir / f"acceptance_v{record['iteration']}"
        accepted.mkdir(exist_ok=True)
        node = contract.accept_final_code(
            files,
            plan,
            config,
            run_dir,
            accepted,
            llm,
            workspace=workspace,
            tree_parent=(tree.best() or {}).get("node"),
            tree_action="improve",
            stage=13,
        )
        folder = _save_attempt(run_dir, workspace, accepted, node, record, files, tree, plan, prior, config)
    record.update(node=node, method_accepted=True)
    outcome, _ = _protected_finish(run_dir, stage_dir, folder, plan, config, tree)
    record.update(outcome)
    return record["metric"]


def replay(root, stage, config, plan):
    """Close the last candidate before any call to the code generator, preserving previous iterations."""
    tree = contract._tree(root, config)
    prior = []
    for folder in _folders(root):
        record, item = _protected_finish(root, stage, folder, plan, config, tree)
        prior = [*item["prior"], record]
    return prior
