from types import SimpleNamespace
import pytest

from researchclaw.research_loop import response
from researchclaw.research_loop.common import write_json, read_json, save_state
from researchclaw.worker import jobs


def test_diagnostic_only_follows_explicit_last_round():
    reply = {"decision": "supplement", "reason": "fix", "evidence": "missing evidence",
             "diagnostic_round": 3, "disclosures": ["scope"]}
    payload = {"rounds": [{"round": 3, "plan": {"task": "audit_only"}}], "comment": "missing evidence"}
    assert response.check_decision(reply, payload)
    assert not response.check_decision({**reply, "diagnostic_round": 2}, payload)
    assert not response.check_decision({**reply, "evidence": "invented evidence"}, payload)
    payload["rounds"][0]["plan"] = {"task": "train"}
    assert not response.check_decision(reply, payload)


@pytest.mark.parametrize("verdict", ["stop", "proceed"])
def test_no_response_when_no_independent_revision_request(tmp_path, monkeypatch, verdict):
    save_state(tmp_path, status="stop", round=6)
    write_json(tmp_path / "research_loop/charter.json", {"confirmed": True})
    monkeypatch.setattr(response.protocol_check, "review", lambda *a: {"verdict": verdict})
    assert response.assess(run_dir=tmp_path, config=None, client_factory=lambda: pytest.fail("model")) is None


def test_immutable_response_follows_independent_decision_only_once(tmp_path, monkeypatch):
    save_state(tmp_path, status="stop", round=6)
    loop = tmp_path / "research_loop"
    write_json(loop / "charter.json", {"confirmed": True})
    write_json(tmp_path / "pipeline_summary.json", {"final_stage": 13, "final_status": "failed"})
    write_json(loop / "rounds/round-06/plan.json", {"task": "audit_only"})
    write_json(loop / "rounds/round-06/round.json", {"done": True})
    job = jobs.write_job(tmp_path, {"state": "failed", "auto_approve": True, "paper_campaign": True,
                                   "run_id": tmp_path.name})
    evidence = {"verdict": "revise", "node": "n1", "input_hash": "hash", "assessment": "missing evidence",
                "results_sha256": "123"}
    monkeypatch.setattr(response.protocol_check, "review", lambda *a: evidence)
    reply = {"decision": "supplement", "evidence": "missing evidence", "reason": "audit",
             "diagnostic_round": 6, "disclosures": ["scope"]}
    monkeypatch.setattr(response, "ask_json", lambda *a, **kw: reply)
    decision = response.assess(run_dir=tmp_path, config=SimpleNamespace(), client_factory=object)
    with pytest.raises(ValueError):
        response.queue_response(tmp_path, job, {**decision, "node": "other"})
    assert response.queue_response(tmp_path, job, decision)
    assert not response.queue_response(tmp_path, job, decision)
    assert jobs.read_job(tmp_path)["from_stage"] == 13
    assert read_json(loop / "state.json")["status"] == "stop"
    assert read_json(loop / "rounds/round-06/plan.json") == {"task": "audit_only"}


@pytest.mark.parametrize("audit_success,review_status", [(False, "proceed"), (True, "stop"), (True, "proceed")])
def test_supplement_cannot_unlock_writing_without_all_checks(tmp_path, monkeypatch, audit_success, review_status):
    from researchclaw.research_loop import diagnostic, supplement
    from researchclaw.llm.client import LLMClient

    root = tmp_path / "research_loop"
    save_state(tmp_path, round=6, status="stop")
    decision = {"input_hash": "input", "review_hash": "before", "node": "n1", "results_sha256": "frozen",
                "decision": "supplement", "diagnostic_round": 6, "disclosures": ["retrospective"]}
    best = {"node": "n1", "results_sha256": "frozen", "results_path": "formal"}
    write_json(root / "response/proposals/input/decision.json", decision)
    write_json(root / "protocol_checks/before/check.json", {"verdict": "revise", "node": "n1", "input_hash": "before"})
    tree = SimpleNamespace(best=lambda: best)
    config = SimpleNamespace(experiment=SimpleNamespace(research_loop=SimpleNamespace(advisor_max_tokens=1000)))
    calls = []
    monkeypatch.setattr(diagnostic, "run_diagnostic", lambda *a: {"ok": audit_success, "verdict": "proceed"})
    monkeypatch.setattr(supplement, "run_supplement", lambda *a: calls.append("supplement"))
    monkeypatch.setattr(response.protocol_check, "review", lambda *a: {
        "verdict": review_status, "assessment": "independent", "input_hash": "after"})
    monkeypatch.setattr(response.protocol_check, "materials", lambda *a: {"results": "frozen"})
    monkeypatch.setattr(LLMClient, "from_rc_config", lambda c: object())
    monkeypatch.setattr(response.advisor, "review_round", lambda *a, **k: {
        "decision": "write", "assessment": "new evidence", "paper_core_claim": "negative result"})
    if audit_success and review_status == "proceed":
        outcome = response.respond(tmp_path, config, None, decision, tree)
        assert outcome["status"] == "write"
        assert "retrospective" in outcome["review"]["must_report_limitations"]
    else:
        with pytest.raises(ValueError):
            response.respond(tmp_path, config, None, decision, tree)
        assert response.state(tmp_path)["status"] == "stop"
    assert len(calls) == int(audit_success)


def test_preparation_evidence_uses_registration_digest(tmp_path):
    from researchclaw.pipeline.execution_contract import digest
    from researchclaw.worker.campaign import observed_interfaces
    path = tmp_path / "prep/workspace/prepare.py"
    path.parent.mkdir(parents=True)
    path.write_text("print(42)\n")
    write_json(tmp_path / "prep/dataset_card.json", {"prepare_script_sha256": digest(path.read_text())})
    assert "producer" in observed_interfaces(tmp_path, tmp_path)
    path.write_text("print(43)\n")
    assert "producer" not in observed_interfaces(tmp_path, tmp_path)


def test_technical_repair_routes_only_when_auditor_authorizes(tmp_path, monkeypatch):
    save_state(tmp_path, status="stop", round=6)
    history = [{"stage": 13, "action": "repair"}]
    job = jobs.write_job(tmp_path, {"state": "running", "paper_campaign": True, "auto_approve": True,
                                    "campaign_repairs": history})
    tree = SimpleNamespace(best=lambda: {"node": "winner"})
    path = tmp_path / "research_loop/rounds/round-06/round.json"
    write_json(path, {"done": True, "outcome": {"metrics": {"value": 0}, "failure": "bad"}})
    assert response.assess_technical_retry(tmp_path, None, job, tree) is None
    write_json(path, {"done": True, "outcome": {"metrics": {}, "failure": "gate"}})
    decision = {"decision": "supplement", "review_hash": "review"}
    monkeypatch.setattr(response, "assess", lambda **kw: decision)
    assert response.assess_technical_retry(tmp_path, None, job, tree) == decision
    assert jobs.read_job(tmp_path)["response_review"] == decision
    assert read_json(path)["done"] is True


def test_writing_review_requires_authorization_and_preserves_prior_stages(tmp_path, monkeypatch):
    from researchclaw.pipeline import execution_contract
    save_state(tmp_path, status="write", round=6)
    write_json(tmp_path / "research_loop/charter.json", {"max_rounds": 6})
    job = jobs.write_job(tmp_path, {"state": "running", "paper_campaign": True, "auto_approve": True})
    config = SimpleNamespace(experiment=SimpleNamespace(research_loop=SimpleNamespace(max_rounds=6)))
    decision = {"decision": "halt", "reason": "scientific stop"}
    monkeypatch.setattr(response, "assess", lambda **kw: decision)
    monkeypatch.setattr(execution_contract, "_tree", lambda *a: object())
    monkeypatch.setattr(response, "respond", lambda *args: {"status": "write"})
    with pytest.raises(ValueError, match="scientific stop"):
        response.close_before_drafting(tmp_path, config, None)
    assert jobs.read_job(tmp_path) == job
    decision = {"decision": "supplement", "review_hash": "test"}
    response.close_before_drafting(tmp_path, config, None)
    assert jobs.read_job(tmp_path)["response_review"] == decision


@pytest.mark.parametrize("plan,allowed", [
    ({"implementation_instruction":"只读诊断"},True),
    ({"implementation_instruction":"no training"},True),
    ({"execution_mode":"audit_only"},True),
    ({"execution_mode":"formal","comment":"audit_only explicitly rejected"},False),
    ({"execution_mode":"formal","implementation_instruction":"no training"},False),
])
def test_supplement_and_round_share_diagnostic_authorization(plan,allowed):
    reply={"decision":"supplement","reason":"reviewed","evidence":"verified source",
           "diagnostic_round":1,"disclosures":["scope"]}
    payload={"rounds":[{"plan":plan,"round":1}],"finding":"verified source"}
    assert response.check_decision(reply,payload) is allowed
