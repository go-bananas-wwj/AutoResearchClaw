from copy import deepcopy

from researchclaw.research_loop.corrigendum import validate_change
from researchclaw.research_loop.protocol_check import validate


def test_correction_does_not_claim_prior_registration_or_change_measurements():
    payload = {"review": {"i": {}}, "evidence": {"J1": {}, "S1": {}, "R1": {}}}
    row = {"id": "i", "withdraw": "old label", "replacement": "new label", "limits": "disclosure",
           "refs": ["J1", "S1", "R1"]}
    answer = {"prospective": False, "processing_record": "source", "conclusion": "finding",
              "scope": "retrospective", "amendments": [row]}
    assert not validate_change(answer, payload)
    assert validate_change({**answer, "prospective": True}, payload)
    for field in ({"refs":["S1"]}, {"refs":["S1","R1","J1","fake"]}, {"id":"other"}, {"withdraw":""}):
        assert validate_change({**answer, "amendments":[{**row, **field}]}, payload)


def test_review_of_revision_must_bind_both_job_record_and_correction():
    refs = {"J1": {}, "S1": {}, "D1": {}, "E1": {}, "R1": {}, "P1":{"id":"i"}, "C1":{"id":"i"}}
    payload = {"requirements":{"i": {}}, "processing":{"requested":["i"]}, "corrigendum":True, "evidence":refs}
    answer = {"assessment": "test", "verdict":"proceed", "checks":[
        {"id":"i", "status":"pass", "finding":"test", "test":"", "evidence": list(refs)}]}
    assert not validate(answer, payload)
    for missing in ("J1","P1","C1"):
        changed = deepcopy(answer)
        changed["checks"][0]["evidence"].remove(missing)
        assert validate(changed, payload)
