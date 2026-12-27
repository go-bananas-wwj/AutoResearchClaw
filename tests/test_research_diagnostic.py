"""Isolated audit acceptance with fixtures only. Never use any real project or account."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from researchclaw.config import DockerSandboxConfig
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.pipeline import execution_contract as contract
from researchclaw.pipeline.experiment_tree import result_path
from researchclaw.research_loop import diagnostic as diag
from researchclaw.research_loop.common import read_json, write_json

_IMAGE = "researchclaw/sandbox-rs:latest"
_CODE = """from frozen import load_members
def audit():
    items = load_members()
    passed = len(items) >= 3
    return {"summary":{"audit_only":True, "model_trained":False, "primary_metric_computed":False,
                       "gates":{"enough": passed}, "gates_passed":passed, "n":len(items)},
            "members":{"n":items}}
"""
_SOURCE = """import json
from dataclasses import dataclass
from pathlib import Path
import numpy as np
@dataclass
class Fixture:
    observed: list
def load_members():
    spec = json.loads(Path("experiment_spec.json").read_text())
    values = json.loads(Path(spec["path"]).read_text())
    return Fixture(np.asarray(values).tolist()).observed
def fit():
    raise AssertionError("training was reached")
def score():
    raise AssertionError("metric was reached")
"""


def _case(tmp_path, *, passed=True):
    root = (tmp_path / "rc-diagnostic-fixture").resolve()
    folder = root / "research_loop/rounds/round-01"
    base = tmp_path.resolve() / "data"
    raw = base / "runs" / root.name
    prepared = raw / "prepared"
    source = base / "shared/example.json"
    write_json(source, {"fixture": True})
    provenance = Manifest(raw, files_root=base)
    provenance.add_file("fixture", source, source_url="fixture", kind="fixture", license="fixture")
    provenance.save()
    sample = prepared / "example.json"
    write_json(sample, ["one", "two", "three"] if passed else ["one", "two"])
    manifest = Manifest(prepared)
    row = manifest.add_file("d/example.json", sample, source_url="prepare.py", kind="prepared",
                            dataset_id="d", license="fixture", sources=["fixture"])
    manifest.save()
    producer = root / "prep/workspace/prepare.py"
    producer.parent.mkdir(parents=True)
    producer.write_text("# synthetic fixture\n")
    card = {"root": str(prepared), "manifest": str(manifest.path),
            "prepare_script_sha256": contract.digest(producer.read_text()),
            "files": [{**row, "path": str(sample)}]}
    write_json(root / "prep/dataset_card.json", card)
    primary = {"key": "score", "direction": "minimize"}
    write_json(root / "research_loop/charter.json", {"confirmed": True, "primary_metric": primary})
    write_json(folder / "plan.json", {"implementation_instruction": "audit_only=True. Count unique input IDs only.",
                                      "decision_rule": "Need at least three distinct members."})
    exec_plan = {"execution": {"datasets": [{"id": "d", "kind": "local", "path": str(raw)}]}}
    write_json(root / "stage-09/exp_plan.yaml", exec_plan)
    write_json(root / "stage-09/experiment_spec.json", {"primary_metric": primary,
                                                        "hashes": {"plan": contract.digest(exec_plan)}})
    write_json(folder / "experiment/experiment_spec.json", {"primary_metric": primary, "path": str(sample)})
    (folder / "experiment/frozen.py").write_text(_SOURCE)
    (folder / "experiment/main.py").write_text('raise AssertionError("formal entry was reached")')
    formal = result_path(root, "n1")
    write_json(formal, {"score": 123})
    best = {"node": "n1", "metric_key": "score", "direction": "minimize", "metric": 123,
            "results_sha256": sha256_file(formal)}
    write_json(root / "experiment_tree/best.json", best)
    cfg = SimpleNamespace(llm=SimpleNamespace(primary_model="deepseek-flash", fallback_models=[]),
        experiment=SimpleNamespace(metric_key="score", metric_direction="minimize", mode="docker",
            research_loop=SimpleNamespace(student_max_tokens=4096, advisor_max_tokens=4096, max_fix_attempts=0),
            docker=DockerSandboxConfig(image=_IMAGE, memory_limit_mb=512),
            time_budget_sec=30, execution_check=SimpleNamespace(data_base=str(base))))
    return root, cfg, sample, best


def _models(monkeypatch, code=_CODE, *, source_ok=True, verdict=None, quote=None):
    clients = []
    author = object()

    def ask(client, system, payload, **kwargs):
        if system == diag._AUTHOR:
            assert client is author
            return {"code": code(payload) if callable(code) else code}
        assert client is not author and client not in clients
        clients.append(client)
        result = {"ok": source_ok, "assessment": "Fixture reviewed", "audit_only": True,
                  "no_training": True, "no_effect_metrics": True, "frozen_rules": True, "counts_grounded": True,
                  "plan_quote": "Count unique input IDs only.", "code_quote": "def audit():"}
        if system == diag._PRE:
            return {**result, "forbidden_calls": []}
        assert system == diag._POST and payload["data_receipts"]
        passed = payload["output"]["summary"]["gates_passed"]
        return {**result, "stop_checked": True, "verdict": verdict or ("proceed" if passed else "stop"),
                "output_quote": quote or '"gates_passed": ' + str(passed).lower()}

    monkeypatch.setattr(diag.LLMClient, "from_rc_config", lambda config: object())
    monkeypatch.setattr(diag, "ask_json", ask)
    return author, clients


def _observe(sample):
    values = read_json(sample)
    passed = len(values) >= 3
    return {"calls": ["rc_audit.py:audit", "frozen.py:load_members"], "opened": [str(sample)], "log": "",
            "output": {"summary": {"audit_only": True, "model_trained": False, "primary_metric_computed": False,
                                   "gates": {"enough": passed}, "gates_passed": passed, "n": len(values)},
                       "members": {"n": values}}}


def _image():
    if not shutil.which("docker") or subprocess.run(
            ["docker", "image", "inspect", _IMAGE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        pytest.skip("offline sibling image absent")


@pytest.mark.parametrize("passed", [True, False])
def test_real_docker_audit_counts_files_and_preserves_stops(monkeypatch, passed):
    _image()
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".diagnostic-test-") as tmp:
        root, cfg, sample, best = _case(Path(tmp), passed=passed)
        author, clients = _models(monkeypatch)
        original = root / "experiment_tree/best.json"
        frozen = root / "research_loop/rounds/round-01/plan.json"
        before = [p.read_bytes() for p in (original, frozen)]
        result = diag.run_diagnostic(root, cfg, author, 1)
        assert result["ok"], result
        assert result["verdict"] == ("proceed" if passed else "stop") and len(clients) == 2
        assert result["summary"]["n"] == len(read_json(sample))
        assert result == diag.load_verified(root, best)
        assert result == diag.run_diagnostic(root, cfg, author, 1)
        assert len(clients) == 2
        assert before == [p.read_bytes() for p in (original, frozen)]
        assert not (root / "experiment_tree/nodes.jsonl").exists()
        assert len(list((root / ".formal_runs").iterdir())) == 1
        assert all(sha256_file(root / path) == expected for path, expected in result["hashes"].items())


@pytest.mark.parametrize("name", ["fit", "score"])
def test_real_docker_blocks_aliased_training_and_metric_calls(monkeypatch, name):
    _image()
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".diagnostic-test-") as tmp:
        root, cfg, _, _ = _case(Path(tmp))
        author, _ = _models(monkeypatch, _CODE.replace("items = load_members()",
                    f"from frozen import {name} as helper\n    helper()\n    items = load_members()"))
        result = diag.run_diagnostic(root, cfg, author, 1)
        assert not result["ok"] and "diagnostic boundary: " + name in result["assessment"], result


@pytest.mark.parametrize("fault", ["wrong_count", "duplicates", "training", "effect", "primary", "empty_receipt",
                                   "wrong_file", "trace", "stdout", "missing_call", "gate"])
def test_host_blocks_improper_diagnostic_despite_model_approval(tmp_path, monkeypatch, fault):
    root, cfg, sample, _ = _case(tmp_path)
    author, clients = _models(monkeypatch)
    obs = _observe(sample)
    summary = obs["output"]["summary"]
    if fault == "wrong_count":
        summary["n"] += 1
    elif fault == "duplicates":
        obs["output"]["members"]["n"] = ["a", "a", "b"]
    elif fault == "training":
        summary["model_trained"] = True
    elif fault == "effect":
        summary["primary_metric_computed"] = True
    elif fault == "primary":
        summary["conditions"] = [{"score": None}]
    elif fault == "empty_receipt":
        obs["opened"] = []
    elif fault == "wrong_file":
        obs["opened"].append(str(tmp_path / "foreign"))
    elif fault == "trace":
        obs["calls"].append("frozen.py:fit")
    elif fault == "stdout":
        obs["log"] = "score: 0"
    elif fault == "missing_call":
        obs["calls"] = ["rc_audit.py:audit"]
    elif fault == "gate":
        summary["gates"]["enough"] = False
    monkeypatch.setattr(diag, "_sandbox", Mock(return_value=obs))
    result = diag.run_diagnostic(root, cfg, author, 1)
    assert not result["ok"] and result["verdict"] == "stop" and len(clients) == 1
    assert not (root / "experiment_tree/nodes.jsonl").exists()


@pytest.mark.parametrize("fault", ["plan", "producer", "raw", "code", "receipt", "output", "review", "data", "best"])
def test_reader_rechecks_all_evidence(tmp_path, monkeypatch, fault):
    root, cfg, sample, best = _case(tmp_path)
    assert diag.load_verified(root, best) is None
    author, _ = _models(monkeypatch)
    monkeypatch.setattr(diag, "_sandbox", Mock(return_value=_observe(sample)))
    result = diag.run_diagnostic(root, cfg, author, 1)
    assert result["ok"] and result == diag.load_verified(root, best)
    folder = root / "research_loop/diagnostics/round-01"
    attempt = folder / result["attempt"]
    if fault == "best":
        best = {**best, "node": "n2"}
    else:
        target = {"plan": root / "research_loop/rounds/round-01/plan.json",
                  "producer": root / "prep/workspace/prepare.py",
                  "raw": sample.parent.parent / "data_manifest.json",
                  "code": attempt / "rc_audit.py", "receipt": folder / "receipt.json",
                  "output": attempt / "output.json", "review": attempt / "review.json",
                  "data": sample}[fault]
        target.write_text("{}")
    with pytest.raises(ValueError):
        diag.load_verified(root, best)


def test_technical_repair_changes_entry_only(tmp_path, monkeypatch):
    root, cfg, sample, _ = _case(tmp_path)
    cfg.experiment.research_loop.max_fix_attempts = 1
    author, clients = _models(monkeypatch, lambda p: _CODE if "error" in p["repair"] else "def audit(")
    monkeypatch.setattr(diag, "_sandbox", Mock(return_value=_observe(sample)))
    result = diag.run_diagnostic(root, cfg, author, 1)
    assert result["ok"] and result["attempt"] == "attempt-02" and len(clients) == 2
    assert (root / "research_loop/diagnostics/round-01/attempt-01/failure.json").is_file()


@pytest.mark.parametrize("fault", ["unapproved_source", "unmatched_quote", "ignored_stop", "different_plan", "not_flash"])
def test_does_not_infer_permission_or_accept_unverified_verdict(tmp_path, monkeypatch, fault):
    root, cfg, sample, _ = _case(tmp_path, passed=False)
    if fault == "different_plan":
        write_json(root / "research_loop/rounds/round-01/plan.json",
                   {"implementation_instruction": "run a formal experiment", "decision_rule": "result"})
    if fault == "not_flash":
        cfg.llm.fallback_models = ["other"]
    author, _ = _models(monkeypatch, source_ok=fault != "unapproved_source",
                        verdict="proceed" if fault == "ignored_stop" else None,
                        quote="unmatched proof" if fault == "unmatched_quote" else None)
    sandbox = Mock(return_value=_observe(sample))
    monkeypatch.setattr(diag, "_sandbox", sandbox)
    result = diag.run_diagnostic(root, cfg, author, 1)
    assert not result["ok"] and result["verdict"] == "stop"
    assert sandbox.call_count == int(fault in ("unmatched_quote", "ignored_stop"))


def test_each_named_count_is_grounded_in_actual_members(tmp_path):
    _, _, sample, _ = _case(tmp_path)
    output = _observe(sample)["output"]
    output["summary"]["counts"] = {"subset": {"a": 2, "b": 1}}
    output["members"]["counts.subset.a"] = ["one", "two"]
    with pytest.raises(ValueError, match="缺少计数成员"):
        diag._check_output(output, "score")
    output["members"]["counts.subset.b"] = ["three"]
    assert diag._check_output(output, "score")["n"] == 3


def test_large_evidence_lists_are_bound_and_prompts_are_not_truncated(tmp_path, monkeypatch):
    items = [f"input-{n}" for n in range(4000)]
    preview = diag._preview(items)
    assert preview["count"] == len(items)
    assert preview["sha256"] == contract.digest(items)
    assert len(preview["examples"]) == 6 and preview["omitted"] == 3994
    assert diag._preview(["x" * 20000])["omitted"] == 1
    root, cfg, _, _ = _case(tmp_path)
    monkeypatch.setattr(diag, "_INPUT_BYTES", 128)
    monkeypatch.setattr(diag, "ask_json", lambda *a, **kw: pytest.fail("sent an oversized context"))
    result = diag.run_diagnostic(root, cfg, object(), 1)
    assert not result["ok"] and "材料过长" in result["assessment"]


def test_cancel_prevents_model_or_execution_and_leaves_original_records(tmp_path, monkeypatch):
    root, cfg, _, _ = _case(tmp_path)
    monkeypatch.setattr(diag, "cancel_requested", lambda run: True)
    monkeypatch.setattr(diag, "ask_json", lambda *a, **kw: pytest.fail("called model after stop"))
    with pytest.raises(InterruptedError):
        diag.run_diagnostic(root, cfg, object(), 1)
    assert not (root / "research_loop/diagnostics").exists()


def test_no_resampling_when_reviewer_ignores_measured_stop(tmp_path, monkeypatch):
    root, cfg, sample, _ = _case(tmp_path, passed=False)
    cfg.experiment.research_loop.max_fix_attempts = 2
    author, _ = _models(monkeypatch, verdict="proceed")
    sandbox = Mock(side_effect=lambda *args: _observe(sample))
    monkeypatch.setattr(diag, "_sandbox", sandbox)
    assert not diag.run_diagnostic(root, cfg, author, 1)["ok"]
    assert sandbox.call_count == 1


def test_docker_allows_regex_but_not_dynamic_python(monkeypatch):
    _image()
    with pytest.raises(ValueError):
        diag._check_code('def audit():\n    compile("x", "x", "exec")', "score")
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".diagnostic-test-") as tmp:
        root, cfg, _, _ = _case(Path(tmp))
        code = 'import re\nPATTERN = re.compile(r"[0-9]+")\n' + _CODE
        author, _ = _models(monkeypatch, code)
        result = diag.run_diagnostic(root, cfg, author, 1)
        assert result["ok"], result


@pytest.mark.parametrize("after_review",[False,True])
def test_reconnect_uses_original_diagnostic_measurement(tmp_path, monkeypatch, after_review):
    root,cfg,sample,best=_case(tmp_path)
    author,clients=_models(monkeypatch)
    sandbox=Mock(side_effect=lambda *args:_observe(sample))
    monkeypatch.setattr(diag,"_sandbox",sandbox)
    original=diag._review_measurement
    def interrupted(*args):
        if after_review:
            original(*args)
        raise InterruptedError("simulated process loss")
    monkeypatch.setattr(diag,"_review_measurement",interrupted)
    with pytest.raises(InterruptedError):
        diag.run_diagnostic(root,cfg,author,1)
    monkeypatch.setattr(diag,"_review_measurement",original)
    result=diag.run_diagnostic(root,cfg,author,1)
    assert result["ok"] and result["verdict"]=="proceed" and sandbox.call_count==1
    assert len(clients)==2 and diag.load_verified(root,best)==result


def test_interrupted_measurement_must_match_all_input_hashes(tmp_path,monkeypatch):
    root,cfg,sample,best=_case(tmp_path)
    author,_=_models(monkeypatch)
    sandbox=Mock(side_effect=lambda *args:_observe(sample))
    monkeypatch.setattr(diag,"_sandbox",sandbox)
    monkeypatch.setattr(diag,"_review_measurement",Mock(side_effect=InterruptedError()))
    with pytest.raises(InterruptedError):
        diag.run_diagnostic(root,cfg,author,1)
    folder=root/"research_loop/diagnostics/round-01"
    write_json(folder/"attempt-01/output.json",{"changed":True})
    for _ in range(2):
        assert diag.run_diagnostic(root,cfg,author,1)["failure_kind"]=="unverified_measurement"
    assert sandbox.call_count==1


def test_failed_measured_gate_cannot_be_retried_by_controller(tmp_path, monkeypatch):
    root,cfg,sample,_=_case(tmp_path,passed=False)
    author,_=_models(monkeypatch,verdict="proceed")
    sandbox=Mock(side_effect=lambda *args:_observe(sample))
    monkeypatch.setattr(diag,"_sandbox",sandbox)
    from researchclaw.worker.review_state import disposition
    for _ in range(2):
        result=diag.run_diagnostic(root,cfg,author,1)
        assert result["failure_kind"] == "unresolved_stop"
        assert disposition(root,13)=="awaiting_new_evidence"
    assert sandbox.call_count==1
