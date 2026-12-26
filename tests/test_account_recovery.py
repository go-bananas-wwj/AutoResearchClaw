from types import SimpleNamespace

import pytest

from researchclaw.worker import jobs, account
from researchclaw.research_loop.common import write_json
from researchclaw.research_loop.protocol_check import review_view


@pytest.mark.parametrize("available", [True, False])
def test_only_resume_funded_same_stage_without_model(monkeypatch, tmp_path, available):
    config = SimpleNamespace(llm=SimpleNamespace(base_url="https://api.deepseek.com/v1",
        primary_model="deepseek-flash", fallback_models=[], api_key="fixture"))
    def fetch(url, **kw):
        assert url == "https://api.deepseek.com/user/balance"
        assert kw["allow_redirects"] is False
        return SimpleNamespace(status_code=200, json=lambda: {"is_available": available})
    monkeypatch.setattr(account.requests, "get", fetch)
    job = jobs.write_job(tmp_path, {"state":"failed", "paper_campaign":True, "auto_approve":True,
        "materialized":True, "idempotency_key":"abc", "reason":"HTTP 402", "campaign_repairs":[]})
    write_json(tmp_path / "pipeline_summary.json", {"final_stage":16, "final_status":"failed"})
    evidence = tmp_path / "research_loop/addendum/test.json"
    write_json(evidence, {"verified": True})
    assert account.resume_if_available(tmp_path, job, config) is available
    assert jobs.read_job(tmp_path)["campaign_repairs"] == [] and evidence.is_file()
    if available:
        assert jobs.read_job(tmp_path)["from_stage"] == 16
        assert not account.resume_if_available(tmp_path, job, config)
    else:
        assert jobs.read_job(tmp_path) == job
        assert not (tmp_path / "recovery_history").exists()


def test_non_official_endpoint_cannot_receive_credentials(monkeypatch):
    cfg = SimpleNamespace(llm=SimpleNamespace(base_url="https://example.invalid"))
    monkeypatch.setattr(account.requests, "get", lambda *a, **kw: pytest.fail("external call"))
    assert not account.balance_available(cfg)


def test_review_keeps_all_measured_evidence_and_does_not_mutate_original():
    data = {"evidence": {"R1": {"value": 7}, "D1":{"sources":list(range(100))},
                         "A1":{"values":list(range(100))}}, "addendum":{"observed_reads": list(range(80))}}
    view = review_view(data)
    assert len(data["evidence"]["D1"]["sources"]) == 100
    assert view["evidence"]["D1"]["sources"]["count"] == 100
    assert view["evidence"]["A1"] == data["evidence"]["A1"]
    assert view["evidence"]["R1"] == data["evidence"]["R1"]
    assert view["addendum"]["observed_reads"]["count"] == 80
