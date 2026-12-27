"""Application-independent tests for registered result and diagnostic routing."""
import json
from types import SimpleNamespace

import pytest

from researchclaw.pipeline import result_checks as gate
from researchclaw.research_loop import diagnostic
from researchclaw.research_loop.round import Round, execution_mode
from researchclaw.research_loop.common import results_rows


def _contract(key):
    return {"result_contract":gate.VERSION, "protocol_actions":{"eligibility":{"result_key":key}}}


@pytest.mark.parametrize("key,data", [
    ("checks/dataset", {"checks":{"dataset":{"passed":False,"observed":0,"reason":"missing"}}}),
    ("analysis.splits", {"analysis":{"splits":{"status":"stop"}}}),
    ("preregistered_group", {"preregistered_group":{"audit_only":True}}),
])
def test_domain_stop_precedes_metric(key,data):
    stopped, _ = gate.observed_checks({**data,"accuracy":1.0},_contract(key),full=True)
    assert stopped and key in stopped


def test_absent_invalid_or_ambiguous_checks_never_pass_as_results():
    plan = _contract("cohort/size")
    valid = {"passed":True,"observed":0,"reason":"checked"}
    assert gate.observed_checks({"cohort":{"size":valid},"falsified":True},plan,full=True) == ("",[])
    assert gate.observed_checks({"cohort/size":valid},plan,full=True) == ("",[])
    for data in ({},{"cohort/size":True},{"cohort/size":{"passed":True}},
                 {"cohort/size":valid,"cohort":{"size":{**valid,"passed":False}}}):
        assert gate.observed_checks(data,plan,full=True)[1]
    assert gate.observed_checks({"falsified":True},{},full=True)==("",[])


def test_marker_is_immutable_and_excludes_raw_body(tmp_path):
    gate.preserve_stop(tmp_path,"first","scientific limit",b"private",_contract("key"))
    gate.preserve_stop(tmp_path,"second","different",b"x",{})
    assert gate.scientific_stop(tmp_path)
    marker = json.loads((tmp_path/"scientific_stop.json").read_text())
    assert marker["node"] == "first" and "private" not in str(marker)


def test_conflicting_or_unspecified_mode_is_not_permission_to_train():
    with pytest.raises(ValueError):
        execution_mode({},required=True)
    with pytest.raises(ValueError):
        execution_mode({"execution_mode":"formal","implementation_instruction":"audit_only"})
    assert execution_mode({"audit_only":True}) == "audit_only"
    assert execution_mode({"execution_mode":"formal"}) == "formal"
    assert execution_mode({}) == "formal"  # historical plan


@pytest.mark.parametrize("verdict", ["proceed","stop"])
def test_audit_mode_never_executes_training_or_promotes_scores(tmp_path,monkeypatch,verdict):
    base = {"id":"n1","commit":"abc"}
    fake_tree = SimpleNamespace(best=lambda: {"node":"n1","metric":1}, files_at=lambda ref: {"test.py":"pass"})
    cfg = SimpleNamespace(experiment=SimpleNamespace(research_loop=SimpleNamespace()))
    step = Round(1, run_dir=tmp_path, config=cfg, llm=object(), charter={"primary_metric":{"key":"error"}},
                 spec={},exec_plan=_contract("guard"),plan_text="fixture",tree=fake_tree,final_round=True)
    monkeypatch.setattr(step,"base",lambda prior:base)
    monkeypatch.setattr(step,"plan",lambda prior, files:{"execution_mode":"audit_only","hypothesis":"test"})
    for name in ("implement_and_run","_formal","figures"):
        monkeypatch.setattr(step,name,lambda *a:pytest.fail("attempted to run a formal step"))
    monkeypatch.setattr(diagnostic,"run_diagnostic",lambda *a:{"ok":True,"verdict":verdict,
        "summary":{"count":7},"assessment":"test"})
    seen = []
    monkeypatch.setattr(step, "report", lambda plan,outcome,before:seen.append(outcome) or {})
    monkeypatch.setattr(step, "review", lambda *a:{"decision":"stop"})
    if verdict=="stop":
        with pytest.raises(ValueError, match="只读审计"):
            step.run(None)
        assert results_rows(tmp_path) == []
    else:
        step.run(None)
        assert seen[0]["diagnostic"]["summary"]["count"] == 7
        assert seen[0]["metrics"] == {} and not seen[0]["node"]
        assert not results_rows(tmp_path)[0]["primary_metric"]


@pytest.mark.parametrize("exit_code", [0, 4])
@pytest.mark.parametrize("approval", ["verified", "missing"])
@pytest.mark.parametrize("declaration", [
    {"status":"stop","issues":{"ready":{"passed":True,"reason":"ok","observed":3}}},
    {"issues":{"ready":{"passed":False,"reason":"insufficient","observed":0}}},
])
def test_scientific_stop_wins_even_when_process_exits_nonzero(tmp_path, exit_code, declaration, approval):
    from researchclaw.experiment.sandbox import SandboxResult
    from researchclaw.pipeline.execution_contract import accept_formal_result, digest
    from researchclaw.research_loop.common import write_json
    from researchclaw.worker import jobs, outcome, review_state
    jobs.write_job(tmp_path, {"paper_campaign":True})
    plan = _contract("issues/ready")
    config = SimpleNamespace(experiment=SimpleNamespace(execution_check=SimpleNamespace(data_base="")))
    if approval == "verified":
        write_json(tmp_path / "execution_acceptance.json", {
            "ok": True, "node": "n1", "plan_hash": digest(plan),
            "data_manifest_hashes": {}, "trial_inputs": [], "trial_inputs_hash": digest([])})
    work = tmp_path / "current"
    work.mkdir()
    (work / "results.json").write_text(json.dumps(dict(declaration,score=0.9)))
    gates = []
    tree = SimpleNamespace(node=lambda _:{"id":"n1"},gate=lambda *a:gates.append(a),
                           set_metric=lambda *a,**kw:pytest.fail("recorded a stopped score"),
                           promote=lambda *a:pytest.fail("promoted a stopped experiment"))
    result, failure, _ = accept_formal_result(
        SandboxResult(exit_code,"score: 0.9","",1.0,{}),work,config=config,run_dir=tmp_path,
        plan=plan,metric_key="score",tree=tree,node="n1",
        accepted_dir=tmp_path,output_dir=tmp_path)
    assert failure
    assert not result.metrics and gates[0][2] is False
    if approval == "verified":
        assert gate.scientific_stop(tmp_path)
        assert outcome._stop_receipt(tmp_path)["node"] == "n1"
    else:
        assert not gate.scientific_stop(tmp_path)
        assert review_state.disposition(tmp_path, 12) == "awaiting_new_evidence"
        record = json.loads((tmp_path / "formal_recovery_hold.json").read_text())
        raw = tmp_path / "formal_holds" / (record["report_sha256"] + ".json")
        assert raw.read_bytes() == (work / "results.json").read_bytes()


def test_aliases_cannot_count_one_observation_twice():
    from researchclaw.pipeline.execution_contract import _protocol_errors
    plan = _contract("cohort/size")
    plan["protocol_actions"]["second"] = {"result_key":"cohort.size"}
    for row in plan["protocol_actions"].values():
        row.update(procedure="check",reject_if="insufficient")
    source = {"required_protocol_actions":["eligibility","second"],"result_contract":gate.VERSION}
    assert _protocol_errors(plan, source)
    block = {"passed":True,"observed":1,"reason":"seen"}
    assert gate.observed_checks({"cohort":{"size":block}},plan,full=True)[1]


def test_measurement_units_are_not_interpreted_as_probabilities():
    from researchclaw.pipeline.execution_contract import execution_failure
    from researchclaw.experiment.sandbox import SandboxResult
    actual = SandboxResult(0,"","",1.0,{"score":0.6,"sampling_rate":16000,"readings/coverage":20000})
    assert not execution_failure(actual,"score",plan={})
    assert not execution_failure(actual,"sampling_rate",plan={})
    assert execution_failure(SandboxResult(0,"","",1.0,{"rmse":-0.5}),"rmse",plan={})


@pytest.mark.parametrize("approval",["rejected","paused","done"])
def test_inner_repair_loop_cannot_bypass_gate_or_scientific_stop(tmp_path,monkeypatch,approval):
    from researchclaw.pipeline import runner
    from researchclaw.pipeline.stages import Stage,StageStatus
    (tmp_path/"formal_failure.json").write_text("{}")
    config=SimpleNamespace(experiment=SimpleNamespace(
        execution_check=SimpleNamespace(enabled=True),code_agent=SimpleNamespace(backend="tower")))
    stages=[]
    def execute(stage,**kwargs):
        stages.append(int(stage))
        if stage == Stage.CODE_GENERATION:
            return SimpleNamespace(status=StageStatus(approval))
        gate.preserve_stop(tmp_path,"n1","stop",b"{}",{})
        return SimpleNamespace(status=StageStatus.FAILED)
    monkeypatch.setattr(runner,"execute_stage",execute)
    runner._repair_and_retry_experiment_run(stage=Stage.EXPERIMENT_RUN,run_dir=tmp_path,run_id="demo",
        config=config,adapters=None,auto_approve_gates=True,prefix="test")
    assert stages == ([10,12] if approval=="done" else [10])
