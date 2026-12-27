"""Real source reads, review binding and requeue. LLM and external services are offline doubles."""

import pytest

from researchclaw.research_loop import corrigendum, processing_review as pr, protocol_check as pc
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import evidence_followup as followup, jobs
from tests.test_protocol_check import project, reply  # noqa: F401
from tests.test_research_supplement import _prepare


def _revise(project, monkeypatch, stage=16):
    p = _prepare(project, monkeypatch)
    p.execute()
    monkeypatch.setattr(pc, "ask_json", lambda *a, **kw: reply("revise"))
    receipt = pc.review(p.run, p.config)
    write_json(p.run / "research_loop/response/after.json", receipt)
    write_json(p.run / "pipeline_summary.json", {"final_stage": stage, "final_status": "failed"})
    job = jobs.update_job(
        p.run,
        state="failed",
        reason="arbitrary provider message",
        response_review={"decision":"supplement", "node":p.best["node"], "results_sha256":p.best["results_sha256"],
                         "review_hash": p.receipt["input_hash"]},
    )
    return p, job


@pytest.mark.parametrize("stage", [13, 16])
def test_read_only_followup_uses_only_bound_execution_and_reopens_once(project, monkeypatch, stage):
    p, job = _revise(project, monkeypatch, stage)
    before = (p.run / "experiment_tree/nodes.jsonl").read_bytes()
    selected = []

    def choose(client, system, payload, **kwargs):
        assert set(payload["tools"]) == ({"execution"} if not selected else {"correct_record"})
        action = next(iter(payload["tools"]))
        selected.append(action)
        return {"action": action, "reason": "registered scope", "id": "stop_rule", "quote": "test finding"}

    def trace(client, system, payload, **kwargs):
        if not payload["excerpts"]:
            return {"requests": [{"op": "read", "path": "experiment/main.py", "start": 1, "end": 2}]}
        assert payload["excerpts"]["S1"]["text"] == "print('test')"
        return {
            "findings": [
                {
                    "id": "stop_rule",
                    "finding": "called",
                    "basis": "versioned_code",
                    "limits": "source only",
                    "sources": ["S1"],
                }
            ],
            "limitations": "registered execution only",
        }

    monkeypatch.setattr(followup, "ask_json", choose)
    monkeypatch.setattr(pr, "ask_json", trace)
    monkeypatch.setattr(followup.processing_provenance, "gather", lambda *a: pytest.fail("unrelated adapter"))
    assert pr.queue_changed_evidence(p.run, job, p.config, client_factory=object)
    assert not pr.queue_changed_evidence(p.run, job, p.config, client_factory=object)
    assert jobs.read_job(p.run)["from_stage"] == stage
    assert selected == ["execution"]
    version = pr.load_verified(p.run, p.best)
    assert version["provider"] == "execution"
    assert pc.materials(p.run, p.config)["processing"]["provider"] == "execution"
    tool = pr._source_tool(p.run, p.best, version["review_hash"], "execution")
    assert tool.search(p.run, "print", prefix="", limit=1)[0]["line"] == 1
    with pytest.raises(ValueError):
        tool.read_lines(p.run, "../.env", 1, 5)
    new_review = pc.review(p.run, p.config)
    write_json(p.run / "research_loop/response/after.json", new_review)
    write_json(p.run / "pipeline_summary.json", {"final_stage": stage, "final_status": "failed"})
    current = jobs.update_job(p.run, state="failed")

    def correct(*args, **kwargs):
        return {
            "amendments": [
                {
                    "id": "stop_rule",
                    "withdraw": "claim",
                    "replacement": "observation",
                    "limits": "local only",
                    "refs": ["S1", "J1", "R1", "P1", "A1"],
                }
            ],
            "processing_record": "actual code",
            "conclusion": "limited",
            "scope": "test",
            "prospective": False,
        }

    monkeypatch.setattr(corrigendum, "ask_json", correct)
    assert pr.queue_changed_evidence(p.run, current, p.config, client_factory=object)
    assert selected == ["execution", "correct_record"]
    assert not pr.queue_changed_evidence(p.run, current, p.config, client_factory=object)
    bound = pc.materials(p.run, p.config)
    assert bound["evidence"]["J1"]["commit"] == p.best["commit"]
    assert bound["corrigendum"]["record"]["review_hash"] == new_review["input_hash"]
    assert p.tree.best() == p.best and (p.run / "experiment_tree/nodes.jsonl").read_bytes() == before


@pytest.mark.parametrize("fault", ["stop", "hold", "unregistered", "corrupt", "cancel"])
def test_no_vote_shopping_when_proof_missing_or_refused(project, monkeypatch, fault):
    p, job = _revise(project, monkeypatch)
    path = p.run / "research_loop/response/after.json"
    original = read_json(path)
    if fault == "stop":
        write_json(path, {**original, "verdict": "stop"})
    if fault == "corrupt":
        write_json(path, {**original, "reply_hash": "changed"})
    if fault == "cancel":
        jobs.request_cancel(p.run)
    calls = []

    def model(*args, **kwargs):
        calls.append(1)
        return {
            "action": "product_versions" if fault == "unregistered" else "hold",
            "id": "stop_rule",
            "reason": "outside scope",
            "quote": "test finding",
        }

    monkeypatch.setattr(followup, "ask_json", model)
    monkeypatch.setattr(pr, "gather_review", lambda **k: pytest.fail("no authority"))
    for _ in range(2):
        assert not pr.queue_changed_evidence(p.run, job, p.config, client_factory=object)
    assert len(calls) == {"hold": 1, "unregistered": 2}.get(fault, 0)
    assert jobs.read_job(p.run) == job and not (p.run / "recovery_history").exists()
