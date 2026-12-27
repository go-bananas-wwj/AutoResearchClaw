import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from researchclaw.ideation.campaign import advance, choose
from researchclaw.ideation.service import IdeationService
from researchclaw.ideation.store import SessionError
from researchclaw.llm.client import IncompleteCompletion
from tests.test_grounded_ideation import engine


@pytest.fixture
def survey(tmp_path):
    config = SimpleNamespace(llm=SimpleNamespace(primary_model='test'))
    service = IdeationService(tmp_path, config)
    data = service.store.create('test direction', 0)
    data.update(phase='idea_review', status='waiting', approved_revision=1,
                cards=[{'card_id': 'r1-spark-1', 'selection_ready': True}])
    service.store.save(data)
    return service, data


def test_retry_rejected_completion_with_new_reservation(survey):
    service, data = survey
    calls = []

    def chat(messages, **kwargs):
        calls.append(kwargs['max_tokens'])
        if len(calls) == 1:
            raise RuntimeError('all failed') from IncompleteCompletion()
        return SimpleNamespace(content='{"ok":true}', finish_reason='stop')

    service.llm = SimpleNamespace(chat=chat)
    assert service._json(data, threading.Event(), 'synthesis', {}) == {'ok': True}
    assert calls == [16384, 32768]
    assert [u['status'] for u in data['usage']] == ['failed', 'returned']
    assert data['usage'][0]['failure'] == 'incomplete_completion'


def test_campaign_cannot_approve_direction_or_override_stop(survey):
    service, data = survey
    sid = data['session_id']
    assert advance(service, sid, 1)['phase'] == 'idea_review'
    for update in ({'status': 'stopped'}, {'status': 'waiting', 'approved_revision': None}):
        data.update(update)
        service.store.save(data)
        with pytest.raises(SessionError):
            advance(service, sid, 1)


def test_invalid_card_or_direction_is_not_accepted(survey, monkeypatch):
    service, data = survey
    reply = dict(card_id='r1-spark-1', metric_key='error', direction='minimize',
                 comparison='comparison', validation='test', risks='risk')
    replies = iter([{**reply, 'card_id': 'foreign'}, {**reply, 'direction': ''}, reply])
    monkeypatch.setattr(service, '_json', lambda *a: next(replies))
    receipt = choose(service, data)
    assert service.snapshot(data['session_id'])['reviews'][-1] == receipt
    assert receipt['result'] == reply


@pytest.mark.parametrize('delegated', [True, False])
def test_explicit_delegation_reaches_worker_without_changing_default(tmp_path, monkeypatch, delegated, engine):
    from researchclaw.config import RCConfig
    from researchclaw.ideation.idea_first import IdeaFirstBatch
    from researchclaw.server.app import _app_state
    from researchclaw.server.routes import ideation
    from researchclaw.worker.execution import load_job_config
    from researchclaw.worker.jobs import read_job
    from tests.test_ideation_idea_first import comparisons, prepared
    from pathlib import Path

    path = str(Path('config.rc-remote-sensing.yaml').resolve())
    config = RCConfig.load(path, check_paths=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(_app_state, 'config', config)
    monkeypatch.setitem(_app_state, 'config_path', path)
    monkeypatch.setitem(_app_state, 'ideation_service', engine)
    host, _ = prepared(engine)
    monkeypatch.setattr(IdeaFirstBatch, 'model', comparisons)
    host.run()
    data = host.data
    card_id = data['cards'][0]['card_id']
    if delegated:
        monkeypatch.setattr(engine, '_json', lambda *args: dict(
            card_id=card_id, metric_key='error', direction='minimize',
            comparison='comparison', validation='test', risks='risk'))
    monkeypatch.setitem(_app_state, 'delegated_choice', choose(engine, data) if delegated else None)
    req = ideation.ConfirmRequest(revision=data['revision'], card_id=card_id)
    started = asyncio.run(ideation.confirm_session(data['session_id'], req))
    job = read_job(tmp_path / 'artifacts' / started['run_id'])
    assert job['auto_approve'] is delegated
    assert job.get('to_stage') == (None if delegated else 14)
    assert load_job_config(job).experiment.research_loop.enabled is delegated


def _failed_run(tmp_path):
    from researchclaw.worker import jobs
    from researchclaw.research_loop.common import write_json

    job = jobs.write_job(tmp_path, dict(state="failed", materialized=True, paper_campaign=True,
        auto_approve=True, idempotency_key="test", reason="known failure", finished_at="2026-01-01"))
    write_json(tmp_path / "pipeline_summary.json", {"final_stage": 10, "final_status": "failed"})
    write_json(tmp_path / "stage-10/decision.json", {"error": "known failure"})
    write_json(tmp_path / "stage-09/experiment_spec.json", {"ok": True})
    return job


def test_diagnosed_repair_is_idempotent_and_scoped(tmp_path, monkeypatch):
    from researchclaw.worker import jobs, campaign
    job = _failed_run(tmp_path)
    response = {"action": "repair", "cause": "defect", "correction": "repair the code",
                "verification": "run", "evidence": "known failure"}
    monkeypatch.setattr(campaign, "ask_json", lambda *a, **k: response)
    decision = campaign.diagnose(run_dir=tmp_path, job=job, client_factory=object)
    assert campaign.recover(tmp_path, job, decision)
    assert not campaign.recover(tmp_path, job, decision)
    assert jobs.read_job(tmp_path)["from_stage"] == 10
    assert jobs.read_job(tmp_path)["state"] == "queued"
    assert jobs.repair_advice(tmp_path, 9) == ""
    assert "repair the code" in jobs.repair_advice(tmp_path, 10)
    assert (tmp_path / "stage-09/experiment_spec.json").exists()
    assert not (tmp_path / "stage-10").exists()
    assert len(list(tmp_path.glob("recovery_history/*/stage-10/decision.json"))) == 1


@pytest.mark.parametrize("case", ["stop", "not_delegated", "stale", "skip", "redesign"])
def test_repair_refuses_unapproved_transition(tmp_path, case):
    from researchclaw.worker import jobs, campaign
    job = _failed_run(tmp_path)
    decision = {"action": "repair", "stage": 10, "input_hash": "test"}
    if case == "stop":
        jobs.request_cancel(tmp_path)
    elif case == "not_delegated":
        job = jobs.update_job(tmp_path, paper_campaign=False)
    elif case == "stale":
        jobs.update_job(tmp_path, state="running")
    elif case == "skip":
        decision["stage"] = 11
    elif case == "redesign":
        decision["action"] = "redesign"
    assert not campaign.recover(tmp_path, job, decision)
    assert (tmp_path / "stage-10/decision.json").exists()


def test_entry_requires_explicit_delegation():
    from researchclaw.autopaper import main
    with pytest.raises(SystemExit) as error:
        main(["--config", "unused.yaml", "direction"])
    assert error.value.code == 2


def test_changed_direction_invalidates_delegation(tmp_path):
    from researchclaw.worker.campaign_supervisor import ensure_session, submit, path_for
    record = submit(tmp_path, "test.yaml", "test direction", delegated=True)
    directory = path_for(tmp_path, record["campaign_id"])
    service = IdeationService(tmp_path / "ideation", SimpleNamespace(), recover=False, campaign_dir=directory)
    data = service.store.create("different direction", 0, 10, session_id=record["session_id"],
                                campaign_id=directory.name)
    data.update(revision=2, phase="literature_review", status="waiting")
    service.store.save(data)
    with pytest.raises(SessionError, match="方向"):
        ensure_session(directory, record, service)



@pytest.mark.parametrize("repaired", [True, False])
def test_worker_and_summary_agree_on_repair(tmp_path, monkeypatch, repaired):
    from researchclaw.pipeline import runner
    from researchclaw.pipeline.executor import StageResult
    from researchclaw.pipeline.stages import Stage, StageStatus
    from researchclaw.worker.execution import execute_job

    results = [StageResult(stage=Stage.EXPERIMENT_RUN, status=StageStatus.FAILED, artifacts=())]
    if repaired:
        results.append(StageResult(stage=Stage.EXPERIMENT_RUN, status=StageStatus.DONE, artifacts=()))
    results.append(StageResult(stage=Stage.CITATION_VERIFY, status=StageStatus.DONE, artifacts=()))
    monkeypatch.setattr(runner, "execute_pipeline", lambda **kw: results)
    config = SimpleNamespace(knowledge_base=SimpleNamespace(root=""))
    outcome = execute_job(tmp_path, {"auto_approve": True}, config, threading.Event())
    summary = runner._build_pipeline_summary(run_id="test", results=results, from_stage=Stage.EXPERIMENT_RUN)
    assert summary["failed_attempts"] == [12]
    assert summary["stages_failed"] == outcome["stages_failed"] == int(not repaired)
    assert outcome["status"] == ("completed" if repaired else "failed")


def test_completed_decline_is_not_revoted(survey, monkeypatch):
    from researchclaw.ideation.campaign import NoViableChoice
    service, data = survey
    data["usage"] = [{"stage": "paper_choice", "status": "returned", "call_id": "abc"}]
    out = service.store.directory(data["session_id"]) / "model_outputs"
    out.mkdir()
    (out / "r1-abc-paper_choice.txt").write_text('{"card_id":"","comparison":"no independent data"}')
    monkeypatch.setattr(service, '_json', lambda *args: pytest.fail("do not resample a veto"))
    with pytest.raises(NoViableChoice, match="no independent data"):
        choose(service, data)


def test_bound_decline_is_not_revoted(survey, monkeypatch):
    from researchclaw.ideation.campaign import NoViableChoice

    service, data = survey
    service.llm = SimpleNamespace(chat=lambda *a, **kw: SimpleNamespace(
        content='{"card_id":"","comparison":"no independent data"}', finish_reason="stop"))
    with pytest.raises(NoViableChoice, match="no independent data"):
        choose(service, data)
    monkeypatch.setattr(service, "_json", lambda *a: pytest.fail("must not resample a veto"))
    with pytest.raises(NoViableChoice, match="no independent data"):
        choose(service, service.snapshot(data["session_id"]))


def _interrupted_choice(survey, monkeypatch, *, retry=False, before_usage=False):
    """Lose the selector after the service committed its paid response."""
    service, data = survey
    data["cards"].append({"card_id": "r1-spark-2", "selection_ready": True})
    data["synthesis"] = {"paper_id": "source-1"}
    choice = dict(card_id="r1-spark-1", comparison="first", metric_key="score", direction="maximize",
                  validation="held out", risks="sampling")
    calls = []

    def chat(messages, **kwargs):
        payload = json.loads(messages[0]["content"])
        assert payload["synthesis"]["paper_id"] == "P1"
        calls.append(payload)
        if retry and len(calls) == 1:
            return SimpleNamespace(content="incomplete", finish_reason="length")
        return SimpleNamespace(content=json.dumps(choice), finish_reason="stop")

    save = service.store.save

    def crash(record):
        if before_usage and record["usage"][-1].get("choice_response_hash"):
            raise InterruptedError
        if any(item.get("type") == "delegated_choice" for item in record["reviews"]):
            raise InterruptedError
        save(record)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(service, "llm", SimpleNamespace(chat=chat))
        interrupted.setattr(service.store, "save", crash)
        with pytest.raises(InterruptedError):
            choose(service, data)
    recovered = IdeationService(service.store.root, service.config, recover=False)
    monkeypatch.setattr(recovered, "_json", lambda *a: pytest.fail("must not vote again"))
    fresh = recovered.snapshot(data["session_id"])
    assert len(calls) == len(fresh["usage"]) == 1 + int(retry)
    assert not fresh["reviews"]
    return recovered, fresh, choice, calls[-1]


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("before_usage", [False, True])
def test_completed_selection_survives_crash_and_tool_documentation_change(survey, monkeypatch, retry, before_usage):
    from researchclaw.data_acquisition.sources import REGISTRY
    from researchclaw.ideation.store import fingerprint

    service, data, choice, request = _interrupted_choice(survey, monkeypatch, retry=retry, before_usage=before_usage)
    assert data["usage"][-1]["status"] == ("pending" if before_usage else "returned")
    if before_usage and retry:
        # The atomic call receipt may even precede the public text copy.
        next((service.store.directory(data["session_id"]) / "model_outputs").glob("*.txt")).unlink()
    assert ("output_feedback" in request) == retry
    monkeypatch.setitem(REGISTRY, "extra", SimpleNamespace(describe="new tool"))
    receipt = choose(service, data)
    assert receipt["result"] == choice
    assert receipt["tools_hash"] == fingerprint(request["available_data_tools"])
    persisted = service.snapshot(data["session_id"])
    assert choose(service, persisted) == receipt
    assert persisted["reviews"] == [receipt]
    assert persisted["usage"][-1]["status"] == "returned"
    assert len(persisted["usage"]) == 1 + int(retry)


@pytest.mark.parametrize("change", ["materials", "template", "request", "reply", "missing", "legacy", "revision", "usage"])
def test_changed_selection_evidence_cannot_authorize_or_resample(survey, monkeypatch, change):
    from researchclaw.ideation.prompts import PROMPTS

    service, data, choice, _ = _interrupted_choice(survey, monkeypatch, before_usage=change == "usage")
    entry = data["usage"][-1]
    out = service.store.directory(data["session_id"]) / "model_outputs"
    path = out / f"r1-{entry['call_id']}-paper_choice.txt"
    if change == "materials":
        data["synthesis"]["paper_id"] = "source-2"  # Same wire alias, different evidence.
    elif change == "template":
        monkeypatch.setitem(PROMPTS, "paper_choice", "new template")
    elif change in ("request", "usage"):
        request = path.with_suffix(".choice.json")
        saved = json.loads(request.read_text())
        if change == "usage":
            saved["usage"]["prompt_tokens"] += 1
        else:
            saved["payload"]["available_data_tools"] = {}
        request.write_text(json.dumps(saved))
    elif change == "reply":
        path.write_text(json.dumps({**choice, "card_id": "r1-spark-2"}))
    elif change == "missing":
        path.unlink()
    elif change == "legacy":
        path.with_suffix(".choice.json").unlink()
        data["usage"] = [{k: entry[k] for k in ("stage", "status", "call_id")}]
    else:
        data["revision"] = entry["choice_revision"] = 2
        for file in out.glob("r1-*"):
            file.rename(file.with_name(file.name.replace("r1-", "r2-")))
    with pytest.raises(SessionError, match="选题"):
        choose(service, data)
    assert not data["reviews"]


def test_availability_only_reports_matching_authorized_products(survey, monkeypatch):
    from researchclaw.ideation.availability import inventory
    from researchclaw.data_acquisition import sources
    from researchclaw.worker import jobs
    from researchclaw.research_loop.common import write_json

    service, data = survey
    rid = "rc-20260101-123456-aaaaaa"
    run = service.store.root.parent / rid
    jobs.write_job(run, {"paper_campaign": True})
    parent = service.store.create(data["direction"], 0)
    parent["run_id"] = rid
    service.store.save(parent)
    data["parent_campaign"] = {"run_id": rid, "session_id": parent["session_id"]}
    write_json(run / "stage-09/data_plan.json", {
        "targets": [{"id": "one", "reference": {"paper_id": "source"}}],
        "acquisitions": [{"tool": "asf_insar_burst", "params": {}, "target": "one"}]})
    assert inventory(service, data)["records"] == []
    data["papers"] = [{"paper_id": "source", "overview": "ok", "selected": True}]
    monkeypatch.setattr(service, "_summary_material", lambda *a: {"pages": [1]})
    monkeypatch.setattr(sources, "earthdata_token", lambda: None)
    monkeypatch.setattr(sources, "Hyp3", lambda t: SimpleNamespace(all_jobs=lambda: [
        {"job_parameters": {"granules": ["a", "b"], "looks": "10x2"},
         "files": [{"url": "not-public"}], "status_code": "SUCCEEDED"}]))
    monkeypatch.setattr(sources.REGISTRY["asf_insar_burst"], "estimate", lambda *a: {
        "looks": "10x2", "bursts": {"a": {"scenes": 3, "pairs": 2, "granule_pairs": [["a","b"],["b","c"]]}}})
    result = inventory(service, data)
    assert "not-public" not in str(result)
    assert result["records"][0]["groups"]["a"]["remote_status"] == {"SUCCEEDED": 1, "not_listed": 1}


def test_redirect_refreshes_lineage_even_when_last_plan_was_not_submitted(tmp_path, monkeypatch):
    from researchclaw.ideation import availability
    from researchclaw.ideation.redirect import redirect
    from researchclaw.research_loop.common import write_json
    from researchclaw.worker import jobs

    from pathlib import Path
    config = str(Path("config.rc-remote-sensing.yaml").resolve())
    service = IdeationService(tmp_path / "ideation", SimpleNamespace())
    data = service.store.create("direction", 0)
    run = tmp_path / "rc-20260101-101010-ffffff"
    data.update(status="completed", phase="handed_off", approved_revision=1, confirmed_card_id="r1-spark-1",
                run_id=run.name, reviews=[{"type": "delegated_choice"}])
    service.store.save(data)
    root = service.store.directory(data["session_id"])
    for name in ("fulltext", "related work"):
        (root / name).mkdir()
    jobs.write_job(run, dict(state="failed", auto_approve=True, paper_campaign=True, config_path=config,
                           idempotency_key=data["session_id"] + ":1:r1-spark-1"))
    decision = dict(stage=9, action="redesign", input_hash="hash", cause="no coverage")
    write_json(run / "failure_reviews/hash/decision.json", decision)
    monkeypatch.setattr(availability, "inventory", lambda service, data: {"parent": data["parent_campaign"]["run_id"]})
    monkeypatch.setattr(IdeationService, "launch", lambda self, sid: self.jobs.update(
        {sid: (SimpleNamespace(join=lambda: None),)}))
    link = redirect(run, diagnosis=decision)
    new = service.snapshot(link["session_id"])
    assert new["availability"]["parent"] == run.name
    assert new["revision"] == 2 and not new["run_id"]
    assert service.snapshot(data["session_id"])["run_id"] == run.name


def test_acquisition_allows_conditions_but_requires_pre_run_actions():
    from researchclaw.research_loop.protocol_review import validate, instructions_for, ACQUISITION
    from researchclaw.pipeline.execution_contract import _protocol_errors
    payload = {"protocol": {"review_scope": "acquisition_v2", "source": "a real sample"}}
    issue = {"severity": "empirical", "problem": "coverage", "test": "measure", "evidence": "real sample"}
    report = {"verdict": "proceed", "issues": [issue], "assessment": "inspect", "stop_rule": "no support"}
    assert instructions_for(payload) == ACQUISITION
    assert validate(report, payload) == ""
    assert validate({**report, "issues": [{**issue, "severity": "major"}]}, payload)
    source = {"required_protocol_actions": {"issue-1": issue, "stop_rule": "no support"}}
    assert _protocol_errors({}, source)
    action = {"procedure": "count", "result_key": "count", "reject_if": "empty"}
    assert _protocol_errors({"protocol_actions": {"issue-1": action}}, source)
    assert not _protocol_errors({"protocol_actions": {"issue-1": action, "stop_rule": action}}, source)


def test_schema_recovery_reuses_only_an_unambiguous_matching_reply(tmp_path):
    from researchclaw.pipeline.stage_impls._experiment_design import _recover_enveloped_design, _unwrap_plan
    from researchclaw.worker import jobs, campaign
    from researchclaw.research_loop.common import write_json

    root = tmp_path
    job = jobs.write_job(root, {"state": "blocked", "auto_approve": True, "idempotency_key": "a",
                               "paper_campaign": True, "materialized": True, "brief": {"topic": "same"}})
    write_json(root / "pipeline_summary.json", {"final_stage": 9, "final_status": "paused"})
    path = root / "stage-09/decision.json"
    write_json(path, {"status": "paused", "decision": "approval"})
    assert not campaign.schema_pause(root, job)
    write_json(path, {"status": "paused", "decision": "schema_deficient"})
    reply = "```yaml\nexperiment_plan:\n  baselines: [comparison]\n  details: [unchanged]\n```"
    (root / "stage-09/design_response.txt").write_text(reply)
    assert campaign.recover(root, job, {"action": "repair", "stage": 9, "input_hash": "test"})
    queued = jobs.read_job(root)
    assert _recover_enveloped_design(root, queued) == reply
    assert not _recover_enveloped_design(root, {**queued, "brief": {"topic": "other"}})
    obj = {"experiment_plan": {"baselines": ["a"]}, "other": 1}
    assert _unwrap_plan(obj) == obj
    assert _unwrap_plan({"experiment_plan": {"baselines": ["a"]}}) == {"baselines": ["a"]}


def test_distinct_planning_failures_do_not_consume_acquisition_retries(tmp_path):
    from researchclaw.worker.campaign import repair_available

    history = []
    for i, name in enumerate(("design_response.txt", "data_plan_review_0.json", "data_plan.json")):
        root = tmp_path / "recovery_history" / str(i)
        (root / "stage-09").mkdir(parents=True)
        (root / "stage-09" / name).touch()
        history.append({"stage": 9, "archive": str(root.relative_to(tmp_path))})
    (tmp_path / "stage-09").mkdir()
    (tmp_path / "stage-09/data_plan.json").touch()
    assert repair_available(tmp_path, history, 9)
    history.extend([{"stage": 9, "phase": "acquisition"}] * 2)
    assert not repair_available(tmp_path, history, 9)
    (tmp_path / "stage-09/execution_resources.json").touch()
    assert repair_available(tmp_path, history, 9)
    assert not repair_available(tmp_path, history + [{"stage": 10}] * 3, 9)


def test_manuscript_progress_has_own_budget_but_cannot_resample_a_stop(tmp_path):
    from researchclaw.worker.campaign import repair_available
    from researchclaw.research_loop.common import write_json
    path = tmp_path / "research_loop/diagnostics/round-06/receipt.json"
    prior = [{"stage": 9, "phase": "design"}] * 8
    assert not repair_available(tmp_path, prior, 10)
    assert repair_available(tmp_path, prior, 16)
    write_json(path, {"ok": True, "verdict": "stop"})
    assert not repair_available(tmp_path, prior, 16)
    write_json(path, {"ok": False, "verdict": "stop"})
    assert repair_available(tmp_path, prior, 16)
    assert not repair_available(tmp_path, prior + [{"stage": 16, "phase": "diagnostic"}] * 3, 16)


def test_implementation_retries_follow_progress_and_never_lose_the_global_limit(tmp_path):
    from researchclaw.worker.campaign import failure_phase, repair_available
    from researchclaw.research_loop.common import write_json

    archive = tmp_path / "recovery_history/old"
    write_json(archive / "stage-10/decision.json", {"error": "Tower 实现未完成：layout: 初始故障"})
    prior = [{"stage": 10, "phase": "10", "archive": "recovery_history/old"}] * 3
    path = tmp_path / ".tower/missions.json"

    def failed(*ids):
        write_json(path, {"missions": [dict(id=name, kind="req", status="failed") for name in ids]})
    failed("layout")
    assert not repair_available(tmp_path, prior, 10)
    failed("A")
    assert failure_phase(tmp_path, 10) == "tower/A"
    assert repair_available(tmp_path, prior, 10)
    parallel = {"stage": 10, "phase": "tower/A", "tower_checkpoint": {"phases": ["tower/A", "tower/B"]}}
    failed("B", "C")
    assert not repair_available(tmp_path, prior + [parallel] * 3, 10)
    failed("C")
    assert repair_available(tmp_path, prior + [parallel] * 3, 10)
    assert not repair_available(tmp_path, prior + [parallel] * 5, 10)
    failed("repair-10")
    assert failure_phase(tmp_path, 10) == "integration"
    assert not repair_available(tmp_path, [{"stage": 10, "phase": "integration"}] * 3, 10)
    write_json(tmp_path / "prep/record.json", {"ok": False})
    assert failure_phase(tmp_path, 10) == "preparation"
    assert not repair_available(tmp_path, [{"stage": 10, "phase": "10"}] * 3, 10)


def test_diagnosis_large_prepared_interface_is_parseable_including_rare_fields(tmp_path):
    from researchclaw.worker.campaign import observed_interfaces
    from researchclaw.research_loop.common import write_json
    import json

    rows = [{"dataset_id": "source", "arrays": [{"array": "common", "shape": [i + 1]}]} for i in range(1500)]
    rows[900]["arrays"].append({"array": "rare"})
    write_json(tmp_path / "prep/dataset_card.json", {"files": rows})
    view = json.loads(observed_interfaces(tmp_path, tmp_path / "stage-10")["prepared_arrays"])
    assert view["file_count"] == 1500
    assert view["groups"][0]["fields"]["rare"]["count"] == 1
