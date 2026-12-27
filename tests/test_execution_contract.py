"""Regression checks for real execution, resource limits and method evidence."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from researchclaw.config import ExperimentConfig, SandboxConfig
from researchclaw.llm.client import LLMClient, LLMConfig, LLMResponse
from researchclaw.pipeline.execution_contract import (
    ExecutionContractError, audit_implementation, digest, execution_failure, has_real_metric,
    prepare_agent_tools, validate_plan, validate_workspace, verify_accepted_code,
    repair_acceptance_code, accept_final_code,
)
from researchclaw.pipeline.opencode_bridge import OpenCodeBridge


def plan_fixture():
    source = {"experiment_scope": "通过加权最小二乘估计斜率，比较样本外误差。"}
    plan = {"execution": {"gpu_count": 1, "estimated_runtime_sec": 600,
        "memory_mb": 1024, "validation_level": "synthetic",
        "datasets": [{"id": "D1", "kind": "synthetic", "generator": "固定种子线性观测"}]},
        "method_requirements": [{"id": "M1", "source_quote": "通过加权最小二乘估计斜率",
            "description": "实现正规方程", "acceptance_test": "无噪声恢复正确斜率"}]}
    resources = {"gpu_count": 1, "time_budget_sec": 900, "memory_limit_mb": 24576, "datasets": []}
    return plan, resources, source


def test_disabled_opencode_repairs_via_native_llm_and_preserves_modules(tmp_path):
    from researchclaw.prompts import PromptManager
    from unittest.mock import Mock
    config = SimpleNamespace(experiment=replace(ExperimentConfig(),
        opencode=replace(ExperimentConfig().opencode, enabled=False)))
    llm = Mock()
    llm.chat.return_value = LLMResponse(content="```filename:main.py\nimport method\nprint('crps: 1')\n```", model="native")
    with patch.object(OpenCodeBridge, "generate", side_effect=AssertionError("OpenCode must stay disabled")):
        files = repair_acceptance_code({"main.py": "broken", "method.py": "slope = 2"},
            "main entry is broken", config, llm, PromptManager(), tmp_path,
            exp_plan="preserve the slope method", metric="crps")
    assert files["main.py"].startswith("import method")
    assert files["method.py"] == "slope = 2"
    assert llm.chat.call_args.kwargs["max_tokens"] == 32768


def test_native_acceptance_repair_without_code_fails(tmp_path):
    from researchclaw.prompts import PromptManager
    from unittest.mock import Mock
    config = SimpleNamespace(experiment=replace(ExperimentConfig(),
        opencode=replace(ExperimentConfig().opencode, enabled=False)))
    llm = Mock()
    llm.chat.return_value = LLMResponse(content="", model="native")
    with pytest.raises(ExecutionContractError, match="内置模型验收修复失败"):
        repair_acceptance_code({"main.py": "broken"}, "no entry", config, llm,
            PromptManager(), tmp_path, exp_plan="same method", metric="crps")


def test_refined_workspace_is_actually_validated_and_failure_is_rejected(tmp_path):
    plan, _, source = plan_fixture()
    workspace = tmp_path / "stage-13/experiment_v1"
    workspace.mkdir(parents=True)
    metadata = tmp_path / "stage-13/acceptance_v1"
    metadata.mkdir()
    config = SimpleNamespace(experiment=ExperimentConfig())
    with patch("researchclaw.pipeline.execution_contract.audit_implementation", return_value={
        "ok": True, "source_hash": digest(source)}), patch(
        "researchclaw.pipeline.execution_contract.validate_workspace", return_value=1) as validate:
        with pytest.raises(ExecutionContractError, match="实际执行"):
            accept_final_code({"main.py": "pass"}, plan, config, tmp_path, metadata,
                              object(), workspace=workspace)
    assert validate.call_args.args[0] == workspace
    assert not (metadata / "execution_acceptance.json").exists()


def test_four_gpus_and_200_hours_cannot_pass_v100_plan():
    plan, resources, source = plan_fixture()
    plan["execution"].update(gpu_count=4, estimated_runtime_sec=200 * 3600)
    errors = validate_plan(plan, resources, source)
    assert any("gpu_count" in s for s in errors)
    assert any("runtime" in s for s in errors)


def test_unavailable_real_data_and_invented_method_quote_are_rejected():
    plan, resources, source = plan_fixture()
    plan["execution"]["datasets"] = [{"id": "D1", "kind": "local", "path": "/missing/gnss.csv"}]
    plan["method_requirements"][0]["source_quote"] = "用 GRU 替代全部方法"
    errors = validate_plan(plan, resources, source)
    assert any("数据" in s for s in errors)
    assert any("source_quote" in s for s in errors)


def test_runtime_that_catches_all_exceptions_and_exits_zero_fails():
    result = SimpleNamespace(returncode=0, timed_out=False, stdout="[error] GRU got 4D\n",
                             metrics={"total_time_s": 2.9})
    assert execution_failure(result, "crps")
    result.stdout = ""  # Missing main guard also exits zero.
    assert execution_failure(result, "crps")


def test_seed_namespaces_and_scientific_time_endpoints_remain_valid():
    assert has_real_metric({"proposed/seed0/crps": 1.2}, "crps")
    assert has_real_metric({"failure_time_rmse": 2.5}, "failure_time_rmse")
    assert not has_real_metric({"total_time_s": 1.2})


def test_method_review_cannot_invent_code_evidence():
    plan, _, source = plan_fixture()
    reply = {"ok": True, "issues": [], "requirements": [{"id": "M1", "status": "implemented",
        "code_evidence": [{"file": "main.py", "quote": "solve_normal_equation()"}],
        "test_evidence": [{"file": "method_checks.py", "quote": "assert recovered == 2"}]}]}
    llm = SimpleNamespace(chat=lambda *a, **kw: LLMResponse(content=json.dumps(reply), model="reviewer"))
    audit = audit_implementation({"main.py": "pass", "method_checks.py": "pass"}, plan, source, llm)
    assert not audit["ok"]
    assert any("证据" in s for s in audit["issues"])


def test_actual_subprocess_execution_requires_real_metric_and_method_assertions(tmp_path):
    import sys
    exp = ExperimentConfig(mode="sandbox", time_budget_sec=20, metric_key="rmse",
                           sandbox=SandboxConfig(python_path=sys.executable))
    prepare_agent_tools(tmp_path, exp)
    (tmp_path / "main.py").write_text(
        "import math\nxs=[0.,1.,2.]\nys=[1.,3.,5.]\n"
        "slope=sum(x*(y-1) for x,y in zip(xs,ys))/sum(x*x for x in xs)\n"
        "print('rmse: '+str(abs(slope-2)))\n")
    checks = tmp_path / "method_checks.py"
    checks.write_text("import main\nassert abs(main.slope-2.) < 1e-12\nprint('RC_METHOD_CHECKS_OK')\n")
    assert validate_workspace(tmp_path, timeout=20) == 0
    plan, _, _ = plan_fixture()
    (tmp_path / "EXPERIMENT_PLAN.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True))
    assert validate_workspace(tmp_path, timeout=20) == 1  # A declared dataset is not proof of availability.
    with (tmp_path / "main.py").open("a") as code:
        code.write("import json\nfrom pathlib import Path\n"
            "Path('observations.json').write_text(json.dumps({'x':xs,'y':ys}))\n"
            "Path('data_manifest.json').write_text(json.dumps([{'id':'D1','path':'observations.json'}]))\n")
    assert validate_workspace(tmp_path, timeout=20) == 0
    receipts = json.loads((tmp_path / ".rc-validation/data_receipts.json").read_text())
    assert receipts[0]["bytes"] > 0 and len(receipts[0]["sha256"]) == 64
    checks.write_text("assert False, 'wrong method'\nprint('RC_METHOD_CHECKS_OK')\n")
    assert validate_workspace(tmp_path, timeout=20) == 1
    (tmp_path / "main.py").write_text("def main():\n    print('rmse: 0')\n")
    assert validate_workspace(tmp_path, timeout=20) == 1


def test_code_or_confirmed_method_change_invalidates_acceptance(tmp_path):
    plan, _, source = plan_fixture()
    (tmp_path / "stage-09").mkdir()
    (tmp_path / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True))
    (tmp_path / "research_brief.json").write_text(json.dumps(source, ensure_ascii=False))
    stage = tmp_path / "stage-10"
    exp = stage / "experiment"
    exp.mkdir(parents=True)
    files = {"main.py": "print('error: 0')"}
    (exp / "main.py").write_text(files["main.py"])
    receipt = {"ok": True, "code_hash": digest(files), "plan_hash": digest(plan),
        "source_hash": digest(source), "files": {"main.py": hashlib.sha256(files["main.py"].encode()).hexdigest()}}
    (stage / "execution_acceptance.json").write_text(json.dumps(receipt))
    verify_accepted_code(exp, tmp_path)
    (exp / "main.py").write_text("print('error: 100')")
    with pytest.raises(ExecutionContractError):
        verify_accepted_code(exp, tmp_path)


def test_thinking_mode_preserves_requested_budget_and_rejects_incomplete_output():
    client = LLMClient(LLMConfig(base_url="https://api.deepseek.com/v1", api_key="test",
        primary_model="deepseek-flash", fallback_models=[], thinking="enabled"))
    with patch.object(client, "_call_with_retry", return_value=LLMResponse(content="ok", model="deepseek-flash")) as request:
        client.chat(messages=[{"role": "user", "content": "x"}], max_tokens=1024)
        assert request.call_args.args[2] == 1024
    with patch.object(client, "_call_with_retry", return_value=LLMResponse(content="partial", model="deepseek-flash", truncated=True)):
        with pytest.raises(RuntimeError, match="截断"):
            client.chat(messages=[{"role": "user", "content": "x"}])


def test_opencode_deepseek_uses_chat_provider_and_interleaved_reasoning():
    bridge = OpenCodeBridge(model="deepseek-flash", llm_base_url="https://api.deepseek.com/v1",
                            api_key_env="DEEPSEEK_API_KEY", thinking="enabled")
    config = bridge._build_opencode_config()
    provider = config["provider"]["deepseek"]
    model = provider["models"]["deepseek-flash"]
    assert provider["npm"] == "@ai-sdk/deepseek"
    assert model["interleaved"] == {"field": "reasoning_content"}
    assert config["model"] == bridge._resolve_opencode_model() == "deepseek/deepseek-flash"
    assert "{env:DEEPSEEK_API_KEY}" == provider["options"]["apiKey"]


def test_stage12_failure_starts_repair_without_a_stage14_summary(tmp_path):
    from researchclaw.config import ExperimentRepairConfig
    from researchclaw.pipeline.experiment_repair import run_repair_loop
    experiment = tmp_path / "stage-10/experiment"
    experiment.mkdir(parents=True)
    (experiment / "main.py").write_text("raise RuntimeError('bad shape')")
    runs = tmp_path / "stage-12/runs"
    runs.mkdir(parents=True)
    (runs / "run-1.json").write_text(json.dumps({"status": "failed", "metrics": {},
        "stdout": "[error] GRU: expected 3D, got 4D", "stderr": "bad shape", "returncode": 1}))
    config = SimpleNamespace(experiment=ExperimentConfig(mode="sandbox",
        repair=ExperimentRepairConfig(max_cycles=1, use_opencode=False)))
    with patch("researchclaw.llm.create_llm_client", return_value=SimpleNamespace()), patch(
        "researchclaw.pipeline.experiment_repair._get_repaired_code", return_value=None) as repair:
        result = run_repair_loop(tmp_path, config)
    assert result.total_cycles == 1
    assert "bad shape" in repair.call_args.args[0]


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="Linux process tree check")
def test_agent_timeout_terminates_descendant_processes(tmp_path):
    script = tmp_path / "fake-agent.sh"
    script.write_text("sleep 30 &\necho $! > child.pid\nwait\n")
    bridge = OpenCodeBridge(timeout_sec=1, experiment_config=ExperimentConfig(mode="sandbox"))
    with patch.object(bridge, "_build_opencode_command", return_value=["/bin/sh", str(script)]):
        ok, log, _ = bridge._invoke_opencode(tmp_path, "test timeout")
    assert not ok and "TIMEOUT" in log
    child = int((tmp_path / "child.pid").read_text())
    status = Path(f"/proc/{child}/stat")
    if status.exists():
        assert status.read_text().rsplit(")", 1)[1].split()[0] == "Z"
    assert (tmp_path / ".rc_agent_events.jsonl").is_file()


def test_repair_promotion_uses_current_cycle_and_real_best_run_metrics(tmp_path):
    from researchclaw.pipeline.runner import _promote_best_repair_code
    target = tmp_path / "stage-10/experiment"
    target.mkdir(parents=True)
    (target / "main.py").write_text("broken")
    for cycle in (1, 9):
        directory = tmp_path / f"stage-14_repair_v{cycle}"
        (directory / "experiment").mkdir(parents=True)
        (directory / "experiment/main.py").write_text(f"print('rmse: {cycle}')")
        (directory / "experiment_summary.json").write_text(json.dumps({
            "best_run": {"metrics": {"proposed/rmse": float(cycle)}},
            "metrics_summary": {}, "total_metric_keys": cycle}))
    (tmp_path / "experiment_repair_result.json").write_text(json.dumps({
        "cycle_history": [{"cycle": 1, "repair_applied": True, "error": ""}]}))
    assert _promote_best_repair_code(tmp_path, "test")
    assert (target / "main.py").read_text() == "print('rmse: 1')"


def test_mounted_real_data_receipt_checks_host_manifest(tmp_path):
    import sys
    from researchclaw.data_acquisition.manifest import Manifest
    store, run = tmp_path / "store", tmp_path / "store" / "runs" / "rc-x"
    (store / "shared").mkdir(parents=True)
    real = store / "shared" / "phase.tif"
    real.write_bytes(b"real-bytes")
    m = Manifest(run, files_root=store)
    m.add_file("site/phase.tif", real, source_url="https://x", license="c", kind="insar_product")
    m.save()
    work = tmp_path / "work"
    work.mkdir()
    exp = ExperimentConfig(mode="sandbox", time_budget_sec=20, metric_key="rmse",
                           sandbox=SandboxConfig(python_path=sys.executable))
    prepare_agent_tools(work, exp)
    (work / "method_checks.py").write_text("assert 1 + 1 == 2\nprint('RC_METHOD_CHECKS_OK')\n")
    plan, _, _ = plan_fixture()
    plan["execution"]["datasets"] = [{"id": "R", "kind": "local", "path": str(run)}]
    (work / "EXPERIMENT_PLAN.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True))
    (work / "main.py").write_text(
        "import json\nopen('data_manifest.json','w').write(json.dumps([{'id':'R','path':%r}]))\n"
        "print('rmse: 0.5')\n" % str(real))
    assert validate_workspace(work, timeout=20) == 0
    receipt = json.loads((work / ".rc-validation/data_receipts.json").read_text())[0]
    assert receipt["manifest_entry"] == "site/phase.tif"
    real.write_bytes(b"tampered!!")  # 与宿主清单哈希不符即拒绝
    assert validate_workspace(work, timeout=20) == 1


def test_receipt_accepts_registered_prepared_files(tmp_path):
    import sys
    from researchclaw.data_acquisition.manifest import Manifest
    prepared = tmp_path / "prepared"
    prepared.mkdir()
    syn = prepared / "syn.npy"
    syn.write_bytes(b"synthetic-bytes")
    m = Manifest(prepared)
    m.add_file("D1/syn.npy", syn, source_url="prepare.py", license="synthetic", kind="prepared", dataset_id="D1")
    m.save()
    work = tmp_path / "work"
    work.mkdir()
    exp = ExperimentConfig(mode="sandbox", time_budget_sec=20, metric_key="rmse",
                           sandbox=SandboxConfig(python_path=sys.executable))
    prepare_agent_tools(work, exp)
    settings = json.loads((work / ".rc_execution.json").read_text())
    settings["prepared_root"] = str(prepared)
    (work / ".rc_execution.json").write_text(json.dumps(settings))
    (work / "method_checks.py").write_text("assert 1 + 1 == 2\nprint('RC_METHOD_CHECKS_OK')\n")
    plan, _, _ = plan_fixture()  # D1 为合成数据集
    (work / "EXPERIMENT_PLAN.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True))
    (work / "main.py").write_text("import json\nopen('data_manifest.json','w').write(json.dumps("
                                  "[{'id':'D1','path':%r}]))\nprint('rmse: 0.5')\n" % str(syn))
    assert validate_workspace(work, timeout=20) == 0
    syn.write_bytes(b"changed-bytes!!")
    assert validate_workspace(work, timeout=20) == 1


def test_read_sandbox_metrics_handles_frozen_result(tmp_path):
    from researchclaw.experiment.sandbox import SandboxResult
    from researchclaw.pipeline.execution_contract import read_sandbox_metrics
    (tmp_path / "results.json").write_text(json.dumps({"留一滑坡CRPS": 1.5, "nested": {"cov": 0.9}}))
    result = SandboxResult(returncode=0, stdout="", stderr="", elapsed_sec=1.0, metrics={"a": 1.0})
    merged = read_sandbox_metrics(None, result, "docker", project=tmp_path)
    assert merged.metrics == {"a": 1.0, "留一滑坡CRPS": 1.5, "nested/cov": 0.9}


def test_resources_key_ignores_summary_details():
    from researchclaw.pipeline.execution_contract import resources_key
    a = {"gpu_count": 1, "real_data": [{"root": "/r", "manifest_sha256": "h", "entries": 3, "bytes": 9,
                                        "entry_examples": {}}]}
    b = json.loads(json.dumps(a))
    b["real_data"][0]["file_samples"] = {"x.txt": "Baseline: 1"}
    assert resources_key(a) == resources_key(b)
    b["real_data"][0]["manifest_sha256"] = "other"  # 登记时间戳变化等：不算数据集变化
    assert resources_key(a) == resources_key(b)
    b["real_data"][0]["entries"] = 4
    assert resources_key(a) != resources_key(b)


def test_accepted_package_init_files_still_bind(tmp_path):
    plan, _, source = plan_fixture()
    (tmp_path / "stage-09").mkdir()
    (tmp_path / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True))
    (tmp_path / "research_brief.json").write_text(json.dumps(source, ensure_ascii=False))
    stage = tmp_path / "stage-10"
    exp = stage / "experiment"
    (exp / "methods" / "__pycache__").mkdir(parents=True)
    files = {"main.py": "print('error: 0')", "methods/__init__.py": ""}
    for name, text in files.items():
        (exp / name).write_text(text)
    (exp / "methods/__pycache__/x.py").write_text("cache")
    receipt = {"ok": True, "code_hash": digest(files), "plan_hash": digest(plan), "source_hash": digest(source),
               "files": {n: hashlib.sha256(t.encode()).hexdigest() for n, t in files.items()}}
    (stage / "execution_acceptance.json").write_text(json.dumps(receipt))
    verify_accepted_code(exp, tmp_path)  # 包的 __init__.py 参与验收，__pycache__ 不计


def test_metric_domain_rejects_negative_crps_and_bad_coverage():
    from researchclaw.pipeline.execution_contract import metric_domain_problems
    probs = metric_domain_problems({"留一滑坡CRPS": -858.1, "rmse": 0.2, "crps_delta": -3.0,
                                    "phase_only_minus_full_crps_mm": -9.0, "interval_coverage_90": 120.0,
                                    "success_rate": 1.0, "coverage_pct": 95.0})
    assert any("留一滑坡CRPS" in p for p in probs) and any("interval_coverage_90" in p for p in probs)
    assert not any(k in "".join(probs) for k in ("rmse=", "crps_delta", "minus_full", "success_rate", "coverage_pct"))


def test_formal_failure_binds_to_accepted_code_hash(tmp_path):
    from types import SimpleNamespace
    from researchclaw.pipeline.execution_contract import formal_failure_for, record_formal_failure
    files = {"main.py": "print(1)"}
    stage = tmp_path / "stage-10"
    stage.mkdir()
    (stage / "execution_acceptance.json").write_text(json.dumps({"code_hash": digest(files)}))
    record_formal_failure(tmp_path, stage, "指标超出其数学定义域", SimpleNamespace(stdout="CRPS -1", stderr=""))
    assert "指标超出其数学定义域" in formal_failure_for(tmp_path, files)
    assert formal_failure_for(tmp_path, {"main.py": "print(2)"}) == ""  # 代码改了，旧失败不再套用


def test_failed_gate_revokes_best(tmp_path):
    from researchclaw.pipeline.experiment_tree import ExperimentTree
    tree = ExperimentTree(tmp_path, "minimize")
    node = tree.add({"main.py": "x"}, action="implement", parent=None, stage=10)
    for gate in tw_gates():
        tree.gate(node["id"], gate, True)
    tree.set_metric(node["id"], -858.0)
    assert tree.promote(node["id"])[0]
    tree.gate(node["id"], "formal", False, "指标超出其数学定义域")
    assert tree.best() is None


def tw_gates():
    from researchclaw.pipeline.experiment_tree import GATES
    return GATES


def test_audit_reasks_when_only_quotes_mismatch():
    plan, _, source = plan_fixture()
    files = {"main.py": "def solve():\n    return solve_normal_equation()\n",
             "method_checks.py": "assert recovered == 2\n"}
    good = {"ok": True, "issues": [], "requirements": [{"id": "M1", "status": "implemented",
            "code_evidence": [{"file": "main.py", "quote": "return   solve_normal_equation()"}],
            "test_evidence": [{"file": "method_checks.py", "quote": "assert recovered == 2"}]}]}
    bad = json.loads(json.dumps(good))
    bad["requirements"][0]["code_evidence"][0]["quote"] = "made_up()"
    seen = []

    def chat(*a, **kw):
        user = kw["messages"][-1]["content"] if "messages" in kw else a[0][-1]["content"]
        seen.append("evidence_problem" in user)
        return LLMResponse(content=json.dumps(good if seen[-1] else bad), model="reviewer")
    audit = audit_implementation(files, plan, source, SimpleNamespace(chat=chat))
    assert audit["ok"] and seen == [False, True]  # 只重问审查者；空白差异不算不逐字


def test_registered_acquisition_must_feed_real_execution_with_unique_dataset_ids(tmp_path):
    plan,resources,source=plan_fixture()
    source["result_contract"]="protocol_checks_v1"
    assert any("预审" in e for e in validate_plan(plan,resources,source))
    resources["datasets"]=[{"root":str(tmp_path)}]
    data={"id":"A","kind":"local","path":str(tmp_path)}
    plan["execution"].update(validation_level="real",datasets=[data])
    assert not validate_plan(plan,resources,source)
    plan["execution"]["datasets"].append(dict(data))
    assert any("唯一" in e for e in validate_plan(plan,resources,source))
    plan["execution"]["datasets"]=[{"id":"A","kind":"download","url":"https://example.invalid/placeholder"}]
    assert any("预审" in e for e in validate_plan(plan,resources,source))
    plan["execution"].update(gpu_count=0.5,datasets=[data])
    assert any("gpu_count" in e for e in validate_plan(plan,resources,source))


@pytest.mark.parametrize("formal,validation", [(690, 113), (120, 217)])
def test_distinct_runtime_budgets_reach_plan_author_and_patch_agent(tmp_path,monkeypatch,formal,validation):
    from researchclaw.pipeline import execution_contract as ec
    from researchclaw.pipeline.experiment_spec import build_spec
    from researchclaw.pipeline.patch_agent import PatchCodeAgent
    exp = ExperimentConfig(mode="sandbox",time_budget_sec=formal)
    exp = replace(exp, execution_check=replace(exp.execution_check, validation_timeout_sec=validation))
    monkeypatch.setattr("researchclaw.hardware.detect_hardware",lambda: SimpleNamespace(has_gpu=False))
    measured = ec.measure_resources(SimpleNamespace(experiment=exp),tmp_path)
    assert measured["method_checks_timeout_sec"] == validation
    assert measured["dry_run_timeout_sec"] == min(formal,validation)
    assert measured["planning_limit_sec"] == formal * 0.8
    assert "dry_run_timeout_sec" in ec._PLAN_SYSTEM
    plan,_,source = plan_fixture()
    plan["execution"].update(gpu_count=0,estimated_runtime_sec=20,memory_mb=1,
        estimated_checks_sec=validation,estimated_dry_run_sec=min(formal,validation))
    assert ec.validate_plan(plan,measured,source) == []
    spec=build_spec(plan, source, measured, metric_key="score", metric_direction="maximize")
    agent=PatchCodeAgent(None,run_dir=tmp_path,stage_dir=tmp_path,spec=spec,plan_text="complete")
    prompt=agent._prompt("layout","build",{},[])
    assert f"整套 method_checks.py 共用 {validation} 秒" in prompt
    assert f"RC_VALIDATION=1 的主程序另有 {min(formal,validation)} 秒" in prompt
    assert f"正式主程序的上限是 {formal} 秒" in prompt
    plan["execution"]["estimated_dry_run_sec"] += 1
    plan["execution"]["estimated_checks_sec"] = float("nan")
    errors = ec.validate_plan(plan,measured,source)
    assert len(errors)==2 and all("execution.estimated_" in msg for msg in errors)
    old = {k:v for k,v in measured.items() if k not in ("method_checks_timeout_sec","dry_run_timeout_sec","planning_limit_sec")}
    assert ec.resources_key(old)==ec.resources_key(measured)
    assert ec.with_limits({"resources":old},exp)["resources"]==measured


def test_combined_method_timeout_is_not_reported_as_failed_assertion_or_study(tmp_path, monkeypatch):
    from researchclaw.experiment.sandbox import SandboxResult
    from researchclaw.research_loop.common import read_json
    exp = ExperimentConfig(mode="sandbox",time_budget_sec=300)
    prepare_agent_tools(tmp_path, exp)
    (tmp_path/"method_checks.py").write_text("assert True\n")
    calls=[]
    def run(project,**kwargs):
        calls.append(kwargs)
        return SandboxResult(-1,"","",21.,{},timed_out=True)
    monkeypatch.setattr("researchclaw.experiment.factory.create_sandbox",
                        lambda *_: SimpleNamespace(run_project=run))
    assert validate_workspace(tmp_path,timeout=21)==1
    status=read_json(tmp_path/".rc-validation/method_tests.json")
    assert status["timed_out"] and status["timeout_sec"]==status["elapsed_sec"]==21
    assert "整套方法断言共用 21 秒" in status["failure"]
    assert len(calls)==1 and calls[0]["entry_point"]=="method_checks.py"
    assert not (tmp_path/".rc-validation/execution.json").exists()
