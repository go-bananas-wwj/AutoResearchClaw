from types import SimpleNamespace

import pytest

from researchclaw.research_loop import processing_review as pr


@pytest.mark.parametrize('bad', ['empty', 'unknown', 'wrong_id', 'claim_without_basis'])
def test_provenance_requires_traceable_source_and_scope(bad):
    result = {"id":"issue-1", "finding":"observed", "basis":"versioned_code", "limits":"default only",
              "sources": ["S1"]}
    reply = {"findings":[result], "limitations":"unobserved overrides"}
    assert pr.grounded(reply, {"issue-1": {}}, {"S1":{}})
    result.update({"empty": {"sources":[]}, "unknown": {"sources":["S2"]}, "wrong_id":{"id":"other"},
                   "claim_without_basis":{"basis":"maybe"}}[bad])
    assert not pr.grounded(reply, {"issue-1": {}}, {"S1":{}})


def test_collection_requires_real_reads_and_replays_unchanged_steps(tmp_path, monkeypatch):
    tool = SimpleNamespace(read_lines=lambda root, name, start, end:
                           {"path":name, "text":"source text", "start":start, "end":end})
    replies = iter([{"requests":[{"op":"read", "path":"file", "start":2, "end":5}]},
                    {"findings":[{"id":"x","basis":"unknown","finding":"missing","limits":"unavailable",
                                  "sources":["S1"]}], "limitations":"still unknown"}])
    monkeypatch.setattr(pr, "ask_json", lambda *a, **k: next(replies))
    evidence = {"review":{"x":{}}, "index":{}}
    args = (tmp_path, tool, object, evidence, tmp_path / "history")
    first = pr.trace(*args)
    assert first[1]["S1"]["text"] == "source text"
    assert pr.trace(*args) == first


def test_review_requires_new_reference_for_changed_finding():
    from researchclaw.research_loop.protocol_check import validate
    payload = {"evidence":{"R1":{}, "D1":{}, "E1":{}, "A1":{"id":"x"}, "P1":{"id":"x"}},
               "requirements":{"x":{}}, "processing":{"requested":["x"]}, "addendum":{"requirements":["x"]}}
    answer = {"verdict":"proceed", "assessment":"checked", "checks":[
        {"id":"x", "finding":"checked", "test":"", "evidence":["R1","D1","E1","A1"], "status":"pass"}]}
    assert validate(answer, payload)
    answer["checks"][0]["evidence"].append("P1")
    assert not validate(answer, payload)


def test_new_version_evidence_reopens_only_current_review_once(tmp_path, monkeypatch):
    from researchclaw.worker import jobs
    from researchclaw.research_loop.common import write_json
    from researchclaw.pipeline import execution_contract

    tree = SimpleNamespace(best=lambda: {"node": "n1"})
    monkeypatch.setattr(execution_contract, "_tree", lambda *a: tree)
    job = jobs.write_job(tmp_path, {"state": "failed", "auto_approve": True, "paper_campaign": True,
                                    "response_review": {"node":"n1"}})
    evidence = {"receipt_hash":"new", "review_hash":"prior"}
    monkeypatch.setattr(pr, "load_verified", lambda *a: evidence)
    write_json(tmp_path / "research_loop/processing_review/n1/receipt.json", evidence)
    write_json(tmp_path / "pipeline_summary.json", {"final_status":"failed", "final_stage":16})
    after = tmp_path / "research_loop/response/after.json"
    for verdict, key in (("stop", "prior"), ("revise", "stale")):
        write_json(after, {"verdict":verdict, "input_hash":key})
        assert not pr.queue_changed_evidence(tmp_path, job, None)
    write_json(after, {"verdict":"revise", "input_hash":"prior"})
    assert pr.queue_changed_evidence(tmp_path, job, None)
    assert not pr.queue_changed_evidence(tmp_path, job, None)
    updated = jobs.read_job(tmp_path)
    assert updated["processing_checked"] == "new" and updated["from_stage"] == 16
