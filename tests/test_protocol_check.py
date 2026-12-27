"""Delegated post-acquisition gate: actual experiment tree and data receipts, no remote calls."""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
import yaml

from researchclaw.adapters import AdapterBundle
from researchclaw.config import ExperimentConfig, ExecutionCheckConfig, ResearchLoopConfig
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline import execution_contract as ec
from researchclaw.pipeline.experiment_tree import GATES, result_path
from researchclaw.pipeline.stage_impls import _paper_writing as writing
from researchclaw.pipeline.stages import StageStatus
from researchclaw.research_loop import paper, protocol_check as pc, protocol_review as pre
from researchclaw.research_loop.common import read_json, round_dir, save_state, state, write_json
from researchclaw.worker import jobs
from tests.test_data_acquisition import _run_with_paper


def reply(verdict="proceed"):
    return {"verdict": verdict, "assessment": "test assessment",
            "checks": [{"id": key, "status": verdict if verdict != "proceed" and key == "stop_rule" else "pass",
                        "finding": "test finding", "test": "check again", "evidence": ["R1", "D1", "E1"]}
                       for key in ("benchmark-1", "stop_rule", "issue-1")]}


@pytest.fixture()
def project(tmp_path, monkeypatch):
    run = _run_with_paper(tmp_path)
    jobs.write_job(run, {"paper_campaign": True, "auto_approve": True})
    store = tmp_path / "store"
    root = store / "runs" / run.name
    prepared = root / "prepared"
    prepared.mkdir(parents=True)
    array = prepared / "file.npy"
    array.write_bytes(b"prepared bytes")
    host = Manifest(prepared)
    host.add_file("X/file.npy", array, kind="prepared", dataset_id="X", sources=["raw-1"],
                  source_url="prepare.py", license="fixture")
    host.save()
    write_json(run / "prep/dataset_card.json", {"root": str(prepared), "files": [{
        "dataset_id": "X", "path": str(array), "kind": "local", "file": array.name, "sources": ["raw-1"],
        "bytes": array.stat().st_size, "sha256": sha256_file(array), "arrays": [{"shape": [8]}]}]})
    write_json(run / "prep/record.json", {"ok": True})
    write_json(run / "research_loop/charter.json", {"max_rounds": 5})
    save_state(run, status="write", round=1)
    cfg = SimpleNamespace(llm=SimpleNamespace(primary_model="test"), experiment=ExperimentConfig(
        metric_key="score", metric_direction="minimize", research_loop=ResearchLoopConfig(enabled=True),
        execution_check=ExecutionCheckConfig(enabled=True, data_base=str(store))))
    proposal = {"targets": [{"reference": {"paper_id": "p-1"}}], "benchmark_protocol": {"condition": "measured"},
                "estimates": {"size": 100}}
    key = fingerprint([pre.SYSTEM + pre.PRE_ACQUISITION, pre.materials(run, proposal)])
    receipt = {"input_hash": key, "verdict": "proceed", "assessment": "test", "stop_rule": "missing values",
               "issues": [{"severity": "minor", "evidence": "occurred in the early morning",
                           "problem": "must check", "test": "measure"}]}
    write_json(run / "protocol_reviews" / key / "review.json", receipt)
    write_json(run / "stage-09/data_plan.json", {**proposal, "protocol_review": receipt})
    plan = {"execution": {"datasets": [{"id": "X", "kind": "local", "path": str(root)}]},
            "benchmark_protocol": proposal["benchmark_protocol"], "protocol_review": receipt}
    (run / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan))
    tree = ec._tree(run, cfg)

    def promote(score, n=None):
        code = {"main.py": "print('test')\n"}
        node = tree.add(code, action=f"round-{n}" if n else "implement", parent=None, stage=13 if n else 10)["id"]
        out = result_path(run, node)
        write_json(out, {"score": score, "checks": {"measured": 8}, "comment": "formal"})
        write_json(out.parent / "data_manifest.json", [{"id": "X", "path": str(array)}])
        accepted = round_dir(run, n) if n else run / "stage-10"
        formal = accepted if n else run / "stage-12"
        info = {"ok": True, "code_hash": ec.digest(code), "plan_hash": ec.digest(plan),
                "source_hash": ec.digest(ec.confirmed_method(run, plan)), "node": node,
                "data_manifest_hashes": ec._manifest_hashes(plan, prepared)}
        write_json(accepted / "execution_acceptance.json", info)
        write_json(accepted / "method_acceptance.json", {**info, "requirements": [{
            "id": "x", "code_evidence": [{"file": "main.py", "quote": "print('test')"}], "test_evidence": []}]})
        assert not ec.formal_data_failure(out.parent, plan, cfg, run, accepted, formal, node)
        for gate in GATES:
            tree.gate(node, gate, True)
        tree.set_metric(node, score, metric_key="score", results_sha256=sha256_file(out))
        assert tree.promote(node)[0]
        return node

    p = SimpleNamespace(run=run, config=cfg, promote=promote, node=promote(9), calls=[], replies=[reply()],
                        writes=[], repairs=[], clients=[])
    write_json(run / "stage-12/runs/results.json", {"score": 99})
    write_json(run / "research_loop/rounds/round-01/report.json", {"summary": "AUTHOR_HISTORY"})

    class Reviewer:
        def __init__(self):
            p.clients.append(self)

        def chat(self, messages, *, system, json_mode, **kwargs):
            assert system.startswith(pc.SYSTEM) and json_mode and len(messages) == 1 and messages[0]["role"] == "user"
            p.calls.append(json.loads(messages[0]["content"]))
            return SimpleNamespace(content=json.dumps(p.replies.pop(0)))

    monkeypatch.setattr("researchclaw.llm.client.LLMClient.from_rc_config", lambda config: Reviewer())

    def write(run_dir, config, llm):
        p.writes.append(tree.best()["node"])
        return {"ok": True}

    monkeypatch.setattr(paper, "write_paper", write)
    def analysis_chat(messages, **kwargs):
        from researchclaw.research_loop.result_analysis import SYSTEM
        assert kwargs["system"] == SYSTEM
        data = json.loads(messages[0]["content"])
        return SimpleNamespace(content=json.dumps({
            "findings": [{"text": "核对结果。", "refs": ["R0"]}],
            "comparisons": [{"text": "保留各个对照。", "refs": list(data["evidence"])}],
            "limitations": [{"text": "仅限当前材料。", "refs": ["R0"]}],
        }))
    author = SimpleNamespace(chat=analysis_chat)
    p.write = lambda: writing._write_loop_manuscript(run, cfg, AdapterBundle(), author)
    p.stage = lambda: writing._execute_paper_outline(run / "stage-16", run, cfg, AdapterBundle(), llm=author)
    return p


def test_gate_uses_actual_best_and_independent_context_with_stable_cache(project):
    p = project
    assert p.write()["ok"] and p.write()["ok"]
    assert len(p.calls) == 1
    payload = p.calls[0]
    assert payload["results"]["score"] == 9 and payload["evidence"]["R1"]["value"] == 9
    assert payload["evidence"]["D1"]["sources"] == ["raw-1"]
    assert payload["evidence"]["E1"]["receipts"][0]["manifest_entry"] == "X/file.npy"
    assert payload["requirements"]["issue-1"] == payload["protocol_review"]["issues"][0]
    assert "AUTHOR_HISTORY" not in json.dumps(payload)
    check = read_json(p.run / "stage-16/protocol_check.json")
    assert check["node"] == p.node and check["verdict"] == "proceed"
    assert read_json(p.run / "research_loop/protocol_checks" / check["input_hash"] / "check.json") == check


@pytest.mark.parametrize("bad", ["missing", "duplicate", "unknown", "invented", "no_result", "contradiction"])
def test_no_empty_unbound_or_contradictory_review(project, bad):
    p, invalid = project, reply()
    if bad == "missing":
        invalid["checks"].pop()
    elif bad == "duplicate":
        invalid["checks"].append(deepcopy(invalid["checks"][0]))
    elif bad == "unknown":
        invalid["checks"][0]["id"] = "wrong"
    elif bad == "invented":
        invalid["checks"][0]["evidence"] = ["R999"]
    elif bad == "no_result":
        invalid["checks"][1]["evidence"] = ["E1"]
    else:
        invalid["checks"][0]["status"] = "revise"
    p.replies = [invalid] * 3
    result = p.stage()
    assert result.status == StageStatus.FAILED and not p.writes
    assert len(p.calls) == len(set(p.clients)) == 3 and p.calls[-1]["format_feedback"]
    assert "previous_reply" not in p.calls[-1]
    assert read_json(p.run / "stage-16/protocol_check.json")["verdict"] == "error"


@pytest.mark.parametrize("path", ["stage-09/data_plan.json", "stage-12/formal_data_receipts.json",
                                  "stage-10/execution_acceptance.json", "prep/dataset_card.json",
                                  "formal", "paper"])
def test_changed_evidence_cannot_inherit_check(project, path):
    p = project
    p.write()
    if path == "formal":
        write_json(result_path(p.run, p.node), {"score": 9, "checks": {"measured": 88}})
    elif path == "paper":
        (p.run / "ideation_evidence/related work/p-1/fulltext.txt").write_text("changes")
    else:
        old = read_json(p.run / path)
        if path.startswith("prep"):
            old["files"][0]["sha256"] = "incorrect"
        elif path.startswith("stage-09"):
            old["protocol_review"]["stop_rule"] = "changed"
        else:
            old["node"] = "wrong"
        write_json(p.run / path, old)
    result = p.stage()
    assert result.status == StageStatus.FAILED and len(p.writes) == len(p.calls) == 1


def test_stop_never_reaches_experiment_or_writing(project):
    p = project
    p.replies = [reply("stop")]
    assert p.stage().status == StageStatus.FAILED
    assert p.stage().status == StageStatus.FAILED
    assert len(p.calls) == 1 and not p.writes and not state(p.run).get("protocol_repairs")
    assert read_json(p.run / "stage-16/protocol_check.json")["verdict"] == "stop"


@pytest.mark.parametrize("changed", [True, False])
def test_revise_assigns_real_feedback_and_requires_new_evidence(project, monkeypatch, changed):
    p = project
    p.replies = [reply("revise"), reply()]

    def repair(run_dir, *args, **kwargs):
        assert not p.writes
        note = round_dir(run_dir, 2) / "advisor_note_protocol.md"
        assert "check again" in note.read_text()
        p.repairs.append(2)
        if changed:
            p.new = p.promote(8, 2)
        save_state(run_dir, status="write", round=2)
        return {"status": "write", "round": 2}

    monkeypatch.setattr("researchclaw.research_loop.run_research_loop", repair)
    if changed:
        assert p.write()["ok"] and p.writes == [p.new]
        assert len(p.calls) == 2 and p.calls[1]["results"]["score"] == 8
    else:
        assert p.stage().status == StageStatus.FAILED and not p.writes
        assert len(p.calls) == 1
    assert p.repairs == [2] and state(p.run)["protocol_pending_round"] is None


def test_repairs_are_bounded_even_with_different_results(project, monkeypatch):
    p = project
    p.replies = [reply("revise")] * 3

    def repair(run_dir, *args, **kwargs):
        n = state(run_dir)["protocol_pending_round"]
        p.promote(9 - n, n)
        p.repairs.append(n)
        save_state(run_dir, status="write", round=n)
        return {"status": "write", "round": n}

    monkeypatch.setattr("researchclaw.research_loop.run_research_loop", repair)
    assert p.stage().status == StageStatus.FAILED
    assert not p.writes and p.repairs == [2, 3] and len(p.calls) == 3


def test_resume_interrupted_repair_does_not_allocate_a_second_round(project, monkeypatch):
    p = project
    p.replies = [reply("revise"), reply()]

    def repair(run_dir, *args, **kwargs):
        p.repairs.append(state(run_dir)["protocol_pending_round"])
        if len(p.repairs) == 1:
            save_state(run_dir, status="running", round=2)
            raise RuntimeError("interrupted")
        p.promote(8, 2)
        save_state(run_dir, status="write", round=2)
        return {"status": "write", "round": 2}

    monkeypatch.setattr("researchclaw.research_loop.run_research_loop", repair)
    assert p.stage().status == StageStatus.FAILED and not p.writes
    assert p.write()["ok"]
    assert p.repairs == [2, 2] and len(state(p.run)["protocol_repairs"]) == 1
    assert len(p.calls) == 2


def test_paper_review_reopening_requires_new_independent_result_check(project, monkeypatch):
    p = project
    p.replies = [reply(), reply("stop")]

    def repair(run_dir, *args, **kwargs):
        p.promote(8, 2)
        save_state(run_dir, status="write", round=2)
        return {"status": "write", "round": 2}

    def write(*args):
        p.writes.append(p.node)
        return {"ok": False, "needs_experiments": [{"issue": "needed"}], "review": {"recommendation": "major"}}

    monkeypatch.setattr("researchclaw.research_loop.run_research_loop", repair)
    monkeypatch.setattr(paper, "write_paper", write)
    assert p.stage().status == StageStatus.FAILED
    assert p.writes == [p.node] and len(p.calls) == 2
    assert read_json(p.run / "stage-16/protocol_check.json")["verdict"] == "stop"


def test_protocol_changes_during_writing_invalidate_review(project, monkeypatch):
    p = project

    def changed(*args):
        p.promote(8, 2)
        return {"ok": True}

    monkeypatch.setattr(paper, "write_paper", changed)
    result = p.stage()
    assert result.status == StageStatus.FAILED and "须重新复核" in result.error
    assert read_json(p.run / "stage-16/protocol_check.json")["verdict"] == "error"


def test_no_repairs_after_charter_limit_or_cancellation(project):
    p = project
    write_json(p.run / "research_loop/charter.json", {"max_rounds": 1})
    p.replies = [reply("revise")]
    assert p.stage().status == StageStatus.FAILED
    assert not state(p.run).get("protocol_pending_round") and not p.writes
    jobs.request_cancel(p.run)
    assert p.stage().status == StageStatus.FAILED and len(p.calls) == 1


def test_partial_review_completes_only_missing_ids(project):
    first = reply("revise")
    missing = first["checks"].pop()
    second = {**reply("revise"), "checks": [missing]}
    project.replies = [first, second]
    result = pc.review(project.run, project.config)
    assert result["verdict"] == "revise"
    assert result["checks"] == [*first["checks"], missing]
    assert project.calls[-1]["format_feedback"]["return_only"] == ["issue-1"]


def test_retry_cannot_overwrite_adverse_check(project):
    original = reply("revise")
    original["checks"].pop()
    payload = pc.materials(project.run, project.config)
    merged, error = pc._merge_checks(original, reply(), payload)
    assert error and merged["verdict"] == "revise"
