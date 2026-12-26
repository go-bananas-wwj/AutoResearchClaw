"""Formal and validation runs must each supply their own data and results."""
from dataclasses import replace
import json
import sys
from types import SimpleNamespace

import pytest
import yaml

from researchclaw.adapters import AdapterBundle
from researchclaw.config import ExperimentConfig, ExecutionCheckConfig, SandboxConfig
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.experiment.sandbox import SandboxResult
from researchclaw.pipeline import execution_contract as ec
from researchclaw.pipeline.stage_impls import _analysis, _execution
from researchclaw.pipeline.stages import StageStatus
from researchclaw.research_loop.common import save_state


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _fixture(tmp_path, monkeypatch):
    run = tmp_path / "rc-20260101-010101-abcdef"
    base = tmp_path / "store"
    raw = base / "runs" / run.name
    raw.mkdir(parents=True)
    sample = raw / "sample.bin"
    sample.write_bytes(b"registered input")
    host = Manifest(raw)
    host.add_file("entry", sample, kind="test", source_url="fixture", license="test")
    host.save()
    plan = {"execution": {"validation_level": "real", "datasets": [
        {"kind": "local", "id": "D", "path": str(raw)}]}}
    (run / "stage-09").mkdir(parents=True)
    (run / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan))
    exp = ExperimentConfig(mode="sandbox", metric_key="score", metric_direction="minimize", max_iterations=1,
                           sandbox=SandboxConfig(python_path=sys.executable),
                           execution_check=ExecutionCheckConfig(enabled=True, data_base=str(base)))
    cfg = SimpleNamespace(experiment=replace(exp, code_agent=replace(exp.code_agent, backend="patch")),
                          research=SimpleNamespace(topic="fixture"))
    code = {"main.py": _entry(sample), "method_checks.py": "assert 1 + 1 == 2\nprint('RC_METHOD_CHECKS_OK')\n"}
    accepted = run / "stage-10"
    (accepted / "experiment").mkdir(parents=True)
    for name, text in code.items():
        (accepted / "experiment" / name).write_text(text)
    monkeypatch.setattr(ec, "audit_implementation", lambda *args: {
        "ok": True, "source_hash": ec.digest(plan), "issues": []})
    monkeypatch.setattr(_execution, "_ensure_sandbox_deps", lambda *args: None)
    node = ec.accept_final_code(code, plan, cfg, run, accepted, object())
    return run, sample, cfg, plan, node


def _entry(sample, *, forged=False, score=2):
    return (
        "import os, json\nfrom pathlib import Path\n"
        f"p = Path({str(sample)!r})\n"
        f"if {forged} and os.getenv('RC_VALIDATION') != '1':\n"
        "    p = Path('local.bin')\n    p.write_bytes(b'not registered')\n"
        "assert p.read_bytes()\n"
        "Path('data_manifest.json').write_text(json.dumps([{'id': 'D', 'path': str(p)}]))\n"
        f"print('score: {score}')\n"
        f"Path('results.json').write_text(json.dumps({{'score': {score}, 'trials': [1, 2]}}))\n"
    )


@pytest.mark.parametrize("invalid", ["unregistered", "wrong_dataset", "missing", "changed_manifest", "tampered", ""])
def test_detached_results_and_actual_data_before_promotion(tmp_path, monkeypatch, invalid):
    run, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch)
    stage = run / "stage-12"
    data = {"score": 2, "conditions": {"A": {"seeds": [1, 2, 3], "score": 2}}}
    source = json.dumps(data, indent=4).encode() + b"\n"
    _write(stage / "runs/sandbox/_project/results.json", {"score": 0})

    def detached(project_dir, *, run_key, state_root, timeout_sec):
        out = state_root / run_key
        out.mkdir(parents=True)
        (out / "results.json").write_bytes(source)
        path = sample
        if invalid == "unregistered":
            path = out / "local.bin"
            path.write_bytes(b"untrusted")
        elif invalid == "wrong_dataset":
            path = sample.parent / "prepared/input.npy"
            path.parent.mkdir()
            path.write_bytes(b"unrelated")
            prepared = Manifest(path.parent)
            prepared.add_file("X/input.npy", path, kind="prepared", dataset_id="X", source_url="prepare.py", license="test")
            prepared.save()
        elif invalid == "tampered":
            sample.write_bytes(b"modified")
        elif invalid == "changed_manifest":
            sample.write_bytes(b"replaced")
            m = Manifest(sample.parent)
            m.add_file("entry", sample, kind="test", source_url="fixture", license="test")
            m.save()
        if invalid != "missing":
            _write(out / "data_manifest.json", [{"id": "D", "path": str(path)}])
        return SandboxResult(0, "", "", 6.0, {})

    monkeypatch.setattr("researchclaw.experiment.factory.create_sandbox",
                        lambda *a: SimpleNamespace(run_project_detached=detached))
    result = _execution._execute_experiment_run(stage, run, cfg, AdapterBundle())
    record = json.loads((stage / "formal_data_receipts.json").read_text())
    assert record["node"] == node
    tree = ec._tree(run, cfg)
    if invalid:
        assert result.status == StageStatus.FAILED
        assert "数据验收失败" in result.error and not record["ok"]
        assert not tree.node(node)["gates"]["formal"]["ok"] and tree.best() is None
        assert (run / "formal_failure.json").is_file()
    else:
        assert result.status == StageStatus.DONE and record["ok"]
        assert tree.best()["node"] == node
        assert record["receipts"][0]["manifest_entry"] == "entry"
        assert (stage / "runs/results.json").read_bytes() == source
        saved = json.loads((stage / "runs/run-1.json").read_text())
        assert saved["structured_results"] == data
        assert saved["metrics"]["conditions/A/score"] == 2


def test_workdir_cannot_substitute_local_even_in_validation(tmp_path, monkeypatch):
    run, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch)
    exp = run / "stage-10/experiment"
    (exp / "main.py").write_text(_entry(sample, forged=True).replace("os.getenv('RC_VALIDATION') != '1'", "True"))
    (exp / "EXPERIMENT_PLAN.yaml").write_text("execution: {datasets: []}")
    assert ec.validate_workspace(exp, timeout=10, plan=plan) == 1
    assert "未在对应的宿主清单登记" in (exp / ".rc-validation/data_receipts.json").read_text()


def test_unmanaged_local_root_allows_actual_host_file_without_data_base(tmp_path):
    project = tmp_path / "work"
    sample = tmp_path / "data" / "input"
    sample.parent.mkdir()
    sample.write_bytes(b"input")
    plan = {"execution": {"datasets": [{"id": "D", "kind": "local", "path": str(sample.parent)}]}}
    _write(project / "data_manifest.json", [{"id": "D", "path": str(sample)}])
    assert ec.collect_data_receipts(project, plan)[0]["bytes"] == 5
    (project / "copy").write_bytes(b"invented")
    _write(project / "data_manifest.json", [{"id": "D", "path": "copy"}])
    with pytest.raises(ValueError, match="宿主清单"):
        ec.collect_data_receipts(project, plan)


@pytest.mark.parametrize("forged", [False, True])
def test_stage13_checks_full_run_not_only_successful_dry_run(tmp_path, monkeypatch, forged):
    run, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch)
    stage = run / "stage-12"
    result = _execution._execute_experiment_run(stage, run, cfg, AdapterBundle())
    assert result.status == StageStatus.DONE
    assert json.loads((stage / "runs/results.json").read_text())["trials"] == [1, 2]
    monkeypatch.setattr("researchclaw.pipeline.patch_agent.PatchCodeAgent.step",
                        lambda self, label, hint, files: {**files, "main.py": _entry(sample, forged=forged, score=1)})
    monkeypatch.setattr(_execution, "validate_code", lambda code: SimpleNamespace(ok=True, summary=lambda: "ok"))
    refine = run / "stage-13"
    refine.mkdir()
    _execution._execute_iterative_refine(refine, run, cfg, AdapterBundle(), llm=object())
    log = json.loads((refine / "refinement_log.json").read_text())
    attempt = log["iterations"][0]
    assert attempt["method_accepted"]
    assert bool(attempt["formal_failure"]) == forged
    assert attempt["improved"] == (not forged)
    assert ec._tree(run, cfg).best()["node"] == (node if forged else attempt["node"])
    assert bool(_analysis._selected_refinement(log)) == (not forged)


def test_stage14_does_not_resurrect_rejected_or_pre_repair_results():
    old = {"metrics": {"score": 1}}
    fixed = {"metrics": {"score": 2}, "returncode": 0}
    it = {"version_dir": "experiment_v1/", "sandbox": old, "sandbox_after_fix": fixed}
    log = {"best_version": "experiment/", "iterations": [it]}
    assert not _analysis._selected_refinement(log)
    log["best_version"] = it["version_dir"]
    assert _analysis._selected_refinement(log) == fixed
    for flag in ({"method_accepted": False}, {"ratchet_blocked": True}, {"formal_failure": "no data"},
                 {"sandbox_after_fix": {**fixed, "returncode": 1}}, {"sandbox_after_fix": {**fixed, "timed_out": True}}):
        assert not _analysis._selected_refinement({**log, "iterations": [{**it, **flag}]})


@pytest.mark.parametrize("status", ["running", "exhausted", "stop", "pivot", "write"])
def test_stage15_resume_respects_research_loop_decision(tmp_path, status):
    cfg = SimpleNamespace(experiment=SimpleNamespace(mode="docker", research_loop=SimpleNamespace(enabled=True)))
    save_state(tmp_path, status=status)
    result = _analysis._execute_research_decision(tmp_path, tmp_path, cfg, AdapterBundle())
    assert result.status == (StageStatus.DONE if status == "write" else StageStatus.FAILED)


def test_primary_selection_uses_aggregate_or_declared_method_without_guessing():
    from researchclaw.pipeline.experiment_tree import primary_value
    plan = {"baselines": ["B"], "proposed_methods": [{"id": "P", "name": "method"}]}
    values = {"conditions/B/score": 7.0, "conditions/P/score": 2.0}
    assert primary_value(values, "score", plan) == 2
    assert primary_value({"conditions/P/metrics/score": 2, "conditions/B/metrics/score": 7}, "score", plan) == 2
    assert primary_value(dict(reversed(list(values.items()))), "score", plan) == 2
    assert primary_value({**values, "score": 3.0}, "score", plan) == 3
    assert primary_value({**values, "metrics/score": 4.0}, "score", plan) == 4
    assert primary_value({"B/score": 7.0}, "score", plan) is None
    assert primary_value({"method/score": 2.0}, "score", plan) == 2
    assert primary_value({"single/score": 2.0}, "score") == 2
    assert primary_value(values, "score") is None
    result = SandboxResult(0, "", "", 2.0, values)
    assert "无法唯一确定" in ec.execution_failure(result, "score", plan={})
    assert not ec.execution_failure(result, "score", plan=plan)


@pytest.mark.parametrize("baselines", [[], ["unmatched"], ["A", "Z"], [{"id": "Z", "name": "declared"}]])
def test_stage14_only_uses_unambiguous_declared_baseline(tmp_path, monkeypatch, baselines):
    (tmp_path / "stage-09").mkdir()
    (tmp_path / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump({"baselines": baselines}))
    metrics = {f"conditions/{name}/run/{i}/score": val for name, values in {"A": [2, 5, 4], "Z": [1, 2, 3]}.items()
               for i, val in enumerate(values)}
    _write(tmp_path / "stage-12/runs/run-1.json", {"metrics": metrics, "status": "completed"})
    stage = tmp_path / "stage-14"
    stage.mkdir()
    cfg = SimpleNamespace(experiment=ExperimentConfig(metric_key="score"),
                          research=SimpleNamespace(topic="fixture", domains=[]))
    monkeypatch.setattr("researchclaw.experiment.visualize.generate_all_charts", lambda *a, **kw: [])
    result = _analysis._execute_result_analysis(stage, tmp_path, cfg, AdapterBundle())
    assert result.status == StageStatus.DONE
    summary = json.loads((stage / "experiment_summary.json").read_text())
    assert set(summary["condition_summaries"]) == {"A", "Z"}
    comparisons = summary.get("paired_comparisons")
    if baselines and isinstance(baselines[0], dict):
        assert len(comparisons) == 1
        assert comparisons[0]["baseline"] == "Z" and comparisons[0]["method"] == "A"
    else:
        assert not comparisons
