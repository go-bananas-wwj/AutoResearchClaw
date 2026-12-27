"""Fixture-only prospective audit: no API requests or scientific project execution."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import yaml

from researchclaw.data_acquisition.download import sha256_file
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline import execution_contract as ec, experiment_prep as prep
from researchclaw.pipeline.experiment_spec import build_spec, manifest_summary
from researchclaw.pipeline.experiment_tree import ExperimentTree, GATES, result_path
from researchclaw.research_loop import diagnostic as diag, preflight as pf
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs
from tests.test_research_diagnostic import _case, _image, _models, _observe

_CODE = """import numpy as np
from frozen_inputs import audit_inputs
def audit():
    inputs = audit_inputs()
    with np.load(inputs['prepared_data']['files'][0]['path'], allow_pickle=False) as arr:
        ids = np.unique(arr['actual_ids']).tolist()
    return {'summary': {'counts': {'total': len(ids)}, 'measurements': {}}, 'members': {'counts.total': ids}}
"""
_RULES = {"enough": {"op": ">=", "threshold": 3, "path": "counts.total", "quote": "Require 3 or more unique entries."}}


def _fixture(tmp, monkeypatch, *, passed=True, docker=False):
    parent, cfg, original, _ = _case(tmp)
    tree = ExperimentTree(parent, "minimize")
    old_files = {"main.py": "print('fixture')\n"}
    node = tree.add(old_files, action="implement", parent=None, stage=10)["id"]
    previous = result_path(parent, node)
    write_json(previous, {"score": 8})
    for gate in GATES:
        tree.gate(node, gate, True)
    tree.set_metric(node, 8, metric_key="score", results_sha256=sha256_file(previous))
    assert tree.promote(node)[0]
    best = tree.best()
    with monkeypatch.context() as patch:
        author, _ = _models(patch)
        patch.setattr(diag, "_sandbox", Mock(return_value=_observe(original)))
        assert diag.run_diagnostic(parent, cfg, author, 1)["ok"]

    root = (tmp / "rc-replication-fixture").resolve()
    charter = read_json(parent / "research_loop/charter.json")
    primary = charter["primary_metric"]
    task = "Independent validation on entirely new inputs."
    protocol = {"primary_metric": primary, "charter": charter, "benchmark_protocol": {"scope": "fixed"},
                "parent_review": {"next_task": task}, "processing_record": {}, "protocol_actions": {},
                "frozen_implementation": {**{k: best[k] for k in ("node", "commit", "results_sha256")},
                                          "code_hash": ec.digest(old_files)},
                "design": {"action": "register", "reason": "verify", "title": "fixture", "question": "test?",
                           "advisor_quote": task, "scope": "all entries", "publication_rules": "report all",
                           "verification": "Count every unique entry.", "stop_conditions": _RULES["enough"]["quote"],
                           "limitations": "fixture only"}}
    link = {"run_id": root.name, "parent_run_id": parent.name, "parent_best": best, "registered_protocol": protocol,
            "protocol_hash": fingerprint(protocol), "approval": {"decision": "approve", "issues": []}}
    write_json(root / "replication.json", link)
    jobs.write_job(root, {"replication_hash": fingerprint(link), "paper_campaign": True, "auto_approve": True})
    write_json(root / "research_brief.json", {"topic": "fixture", "scientific_question": "test?"})
    write_json(root / "stage-09/data_plan.json", {"scope": "new", "benchmark_protocol": {"scope": "fixed"}})
    base = Path(cfg.experiment.execution_check.data_base)
    raw, source = base / "runs" / root.name, base / "shared/new.json"
    ids = [18, 20, 22] if passed else [18, 20]
    write_json(source, ids)
    m = Manifest(raw, files_root=base)
    m.add_file("new", source, source_url="fixture", kind="fixture", license="fixture")
    m.save()
    execution = {"execution": {"validation_level": "real", "datasets": [{"id": "new", "kind": "local", "path": str(raw)}]}}
    text = yaml.safe_dump(execution, allow_unicode=True)
    (root / "stage-09/exp_plan.yaml").write_text(text)
    spec = build_spec(execution, ec.confirmed_method(root, execution), {"real_data": [manifest_summary(raw)]},
                      metric_key=primary["key"], metric_direction=primary["direction"])
    write_json(root / "stage-09/experiment_spec.json", spec)
    producer = root / "prep/workspace/prepare.py"
    producer.parent.mkdir(parents=True)
    producer.write_text("# fixture producer\n")
    sample = raw / "prepared/fresh.npz"
    sample.parent.mkdir()
    np.savez(sample, actual_ids=np.array(ids))
    prepared = Manifest(sample.parent)
    row = prepared.add_file("new/fresh.npz", sample, dataset_id="new", sources=["new"], kind="prepared",
                            license="fixture", source_url="prepare.py")
    prepared.save()
    card = {"root": str(sample.parent), "manifest": str(prepared.path), "path_rule": "absolute file",
            "prepare_script_sha256": ec.digest(producer.read_text()),
            "files": [{**row, "kind": "local", "path": str(sample), "arrays": prep._describe_array(sample)}]}
    write_json(root / "prep/dataset_card.json", card)
    write_json(root / "prep/record.json", {"ok": True, "key": prep._input_key(spec, text), "files": 1})
    case = SimpleNamespace(root=root, parent=parent, sample=sample, ids=ids, config=cfg, author=object(),
                           clients=[], sources=[], script=_CODE, verdict=None,
                           area=root / "research_loop/preflight", rules=deepcopy(_RULES))
    case.data = {"calls": ["rc_audit.py:audit", "frozen_inputs.py:audit_inputs"], "opened": [str(sample)], "log": "",
                 "output": {"summary": {"counts": {"total": len(ids)}, "measurements": {}},
                            "members": {"counts.total": ids}}}
    case.sandbox = Mock(side_effect=lambda *a: deepcopy(case.data))
    if not docker:
        monkeypatch.setattr(diag, "_sandbox", case.sandbox)
    monkeypatch.setattr(pf.LLMClient, "from_rc_config", lambda config: object())

    def ask(client, system, payload, **kwargs):
        if system == pf._AUTHOR:
            assert client is case.author
            assert payload["parent_audit"]["script"].startswith("from frozen")
            assert "actual_ids" in json.dumps(payload["prepared_data"])
            assert "original_ids" not in json.dumps(payload["prepared_data"])
            case.sources.append(payload)
            if case.script is None:
                return {"unavailable": "measurement cannot be made"}
            code = case.script(payload) if callable(case.script) else case.script
            return {"code": code, "rules": case.rules}
        assert client is not case.author and client not in case.clients
        case.clients.append(client)
        response = {"ok": True, "audit_only": True, "no_training": True, "no_effect_metrics": True,
                    "frozen_rules": True, "counts_grounded": True, "rules_checked": ["enough"],
                    "scope_unchanged": True, "thresholds_unchanged": True, "adaptation_only": True,
                    "assessment": "fixture review", "plan_quote": "Count every unique entry.", "code_quote": "def audit():"}
        if system == pf._PRE:
            return {**response, "forbidden_calls": []}
        assert system == pf._POST and payload["data_receipts"]
        passed = payload["output"]["summary"]["gates_passed"]
        return {**response, "stop_checked": True, "verdict": case.verdict or ("proceed" if passed else "stop"),
                "output_quote": '"gates_passed": ' + str(passed).lower()}

    monkeypatch.setattr(diag, "ask_json", ask)
    case.run = lambda: pf.ensure_preflight(root, cfg, case.author)
    return case


@pytest.mark.parametrize("passed", [False, True])
def test_isolated_docker_without_new_winner_or_training(monkeypatch, passed):
    _image()
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".preflight-test-") as tmp:
        p = _fixture(Path(tmp), monkeypatch, passed=passed, docker=True)
        if not passed:
            with pytest.raises(ValueError, match="停止"):
                p.run()
            assert read_json(p.area / "receipt.json")["verdict"] == "stop"
            with pytest.raises(ValueError):
                p.run()
        else:
            record = p.run()
            assert record == pf.verify_preflight(p.root) == p.run()
            assert record["scope_hash"] and record["thresholds_hash"]
            assert record["summary"]["counts"]["total"] == len(p.ids)
            assert record["summary"]["model_trained"] is False and record["verdict"] == "proceed"
            assert all(sha256_file(p.root / k) == value for k, value in record["hashes"].items())
        assert len(p.sources) == 1 and len(p.clients) == 2
        assert not (p.root / "experiment_tree").exists() and not (p.root / "stage-10").exists()
        assert not (p.root / ".formal_runs").exists()


@pytest.mark.parametrize("fault", ["counts", "duplicates", "read", "calls", "log", "manual_gate", "training", "effect",
                                   "threshold", "quote", "model", "unavailable", "direction"])
def test_false_preflight_cannot_start_comparison(tmp_path, monkeypatch, fault):
    p = _fixture(tmp_path, monkeypatch)
    if fault == "counts":
        p.data["output"]["summary"]["counts"]["total"] += 1
    elif fault == "duplicates":
        p.data["output"]["members"]["counts.total"] = ["x", "y", "y"]
    elif fault == "read":
        p.data["opened"] = []
    elif fault == "calls":
        p.data["calls"].append("rc_audit.py:fit")
    elif fault == "log":
        p.data["log"] = "score: 0.3"
    elif fault == "manual_gate":
        p.data["output"]["summary"]["gates_passed"] = True
    elif fault == "training":
        p.script = _CODE.replace("def audit():", "def audit():\n    fit()")
    elif fault == "effect":
        p.data["output"]["summary"]["measurements"]["score"] = 1.0
    elif fault == "threshold":
        p.rules["enough"]["threshold"] = 2
    elif fault == "quote":
        p.rules["enough"]["quote"] = "Not found, 3 fake entries."
    elif fault == "model":
        p.config.llm.fallback_models = ["other"]
    elif fault == "unavailable":
        p.script = None
    else:
        p.config.experiment.metric_direction = "maximize"
    with pytest.raises(ValueError):
        p.run()
    assert read_json(p.area / "failure.json")["ok"] is False
    assert not (p.area / "receipt.json").exists()
    with pytest.raises(ValueError):
        pf.verify_preflight(p.root)


@pytest.mark.parametrize("tamper", ["script", "input", "threshold", "array", "raw", "parent", "summary", "review", "registered"])
def test_read_only_verification_refuses_drift(tmp_path, monkeypatch, tamper):
    p = _fixture(tmp_path, monkeypatch)
    record = p.run()
    attempt = p.area / record["attempt"]
    target = {"script": attempt / "rc_audit.py", "input": p.root / "research_brief.json",
              "threshold": p.area / "locked_rules.json", "array": p.sample, "raw": p.sample.parent.parent / "data_manifest.json",
              "parent": p.parent / "research_loop/diagnostics/round-01/attempt-01/rc_audit.py",
              "summary": attempt / "output.json", "review": attempt / "review.json",
              "registered": p.root / "replication.json"}[tamper]
    target.write_text("{}")
    before = {p.relative_to(tmp_path): sha256_file(p) for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        pf.verify_preflight(p.root)
    after = {p.relative_to(tmp_path): sha256_file(p) for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after
    with pytest.raises(ValueError):
        p.run()
    assert p.sandbox.call_count == 1


def test_stop_cannot_be_retried_when_independent_reviewer_ignores_it(tmp_path, monkeypatch):
    p = _fixture(tmp_path, monkeypatch, passed=False)
    p.config.experiment.research_loop.max_fix_attempts = 3
    p.verdict = "proceed"
    for _ in range(2):
        with pytest.raises(ValueError):
            p.run()
    assert p.sandbox.call_count == len(p.sources) == 1
    assert read_json(p.area / "attempt-01/output.json")["summary"]["gates_passed"] is False


def test_technical_repair_keeps_first_authorized_thresholds(tmp_path, monkeypatch):
    p = _fixture(tmp_path, monkeypatch)
    p.config.experiment.research_loop.max_fix_attempts = 1
    p.sandbox.side_effect = [ValueError("array column not found"), p.data]
    record = p.run()
    assert record["attempt"] == "attempt-02"
    assert p.sources[-1]["locked_rules"] == _RULES
    assert "array column" in p.sources[-1]["repair"]["error"]


def test_cancel_starts_no_implementation_or_model(tmp_path, monkeypatch):
    p = _fixture(tmp_path, monkeypatch)
    jobs.request_cancel(p.root)
    with pytest.raises(InterruptedError):
        p.run()
    assert not p.sources and not p.sandbox.called


@pytest.mark.parametrize("fault", ["constant", "array_metadata", "wrong_source", "wrong_parent"])
def test_uncorroborated_inputs_do_not_reach_the_sandbox(tmp_path, monkeypatch, fault):
    p = _fixture(tmp_path, monkeypatch)
    if fault == "constant":
        p.script = _CODE.replace("len(ids)", "3")
    elif fault == "array_metadata":
        path = p.root / "prep/dataset_card.json"
        card = read_json(path)
        card["files"][0]["arrays"][0]["shape"] = [200]
        write_json(path, card)
    elif fault == "wrong_source":
        (p.root / "prep/workspace/prepare.py").write_text("changed")
    else:
        path = p.parent / "research_loop/diagnostics/round-01/receipt.json"
        write_json(path, {**read_json(path), "verdict": "stop"})
    with pytest.raises(ValueError):
        p.run()
    assert not p.sandbox.called and not (p.area / "receipt.json").exists()


def test_repair_cannot_lower_authorized_threshold_after_runtime_error(tmp_path, monkeypatch):
    p = _fixture(tmp_path, monkeypatch)
    p.config.experiment.research_loop.max_fix_attempts = 1

    def fail(*args):
        p.rules = {"enough": {**_RULES["enough"], "op": "<="}}
        raise ValueError("fixture runtime error")

    p.sandbox.side_effect = fail
    with pytest.raises(ValueError, match="不得更改"):
        p.run()
    assert p.sandbox.call_count == 1
    assert read_json(p.area / "locked_rules.json") == _RULES


def test_resume_after_reviewer_transport_loss_reuses_measured_data(tmp_path, monkeypatch):
    p = _fixture(tmp_path, monkeypatch)
    ask = diag.ask_json
    attempts = []

    def flaky(client, system, payload, **kwargs):
        if system == pf._POST and not attempts:
            attempts.append(True)
            raise RuntimeError("fixture service unavailable")
        return ask(client, system, payload, **kwargs)

    monkeypatch.setattr(diag, "ask_json", flaky)
    with pytest.raises(ValueError, match="fixture service unavailable"):
        p.run()
    assert p.run()["ok"] and p.sandbox.call_count == 1
