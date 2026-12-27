"""Crash boundaries for worker handoff and delegated supervision, with no real runs."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from researchclaw.config import RCConfig
from researchclaw.ideation import campaign as selection
from researchclaw.ideation.idea_first import IdeaFirstBatch
from researchclaw.ideation.service import IdeationService
from researchclaw.ideation.store import SessionStore
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.server.app import _app_state
from researchclaw.server.routes import ideation, pipeline
from researchclaw.worker import account, campaign, campaign_supervisor, execution, jobs, supervisor
from tests.test_grounded_ideation import engine
from tests.test_ideation_idea_first import comparisons, prepared


class PowerLoss(BaseException):
    """Simulate a vanished process without running ordinary exception handlers."""


ROOT = "rc-20260101-010101-aaaaaa"
NEXT = "rc-20260101-010102-bbbbbb"
CID = "cp-" + "1" * 20


@pytest.fixture
def worker_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = RCConfig.from_dict({
        "project": {"name": "fixture"}, "research": {"topic": "fixture"}, "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "console"}, "knowledge_base": {"root": str(tmp_path / "kb")},
        "llm": {"base_url": "https://example.invalid", "api_key_env": "TEST"},
        "server": {"executor": "worker", "results_first": True},
    }, check_paths=False)
    monkeypatch.setitem(_app_state, "config", cfg)
    monkeypatch.setitem(_app_state, "config_path", str(tmp_path / "mock.yaml"))
    monkeypatch.setitem(_app_state, "delegated_choice", None)
    monkeypatch.setitem(_app_state, "campaign_dir", None)
    return cfg


@pytest.mark.parametrize("executor", ["worker", "inprocess"])
@pytest.mark.asyncio
async def test_public_start_cannot_create_an_ideation_handoff(
        tmp_path, engine, worker_config, executor, monkeypatch):
    from dataclasses import replace
    import httpx
    from researchclaw.server.app import create_app

    app = create_app(replace(worker_config, server=replace(worker_config.server, executor=executor)))
    monkeypatch.setitem(_app_state, "ideation_service", engine)
    host, _ = prepared(engine)
    monkeypatch.setattr(IdeaFirstBatch, "model", comparisons)
    host.run()
    data = host.data
    card = data["cards"][0]
    sid = data["session_id"]
    key = f"{sid}:{data['revision']}:{card['card_id']}"
    monkeypatch.setattr(pipeline, "_active_run", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        for attempted in [key, "is-" + "f" * 20 + ":2:r2-c1"]:
            body = {"idempotency_key": attempted}
            assert (await client.post("/api/pipeline/start", json=body)).status_code == 409
            body.update(topic=card["title"], brief={"topic": card["title"]}, from_stage="9",
                        auto_approve=True, delegated_choice=True, confirmed_handoff=True)
            assert (await client.post("/api/pipeline/start", json=body)).status_code == 409
        source = engine.store.directory(sid) / "exports" / "unconfirmed"
        body = {"brief": {"topic": card["title"], "source_ideation_run": str(source)}}
        assert (await client.post("/api/pipeline/start", json=body)).status_code == 409
    assert not list((tmp_path / "artifacts").glob("rc-*"))
    assert engine.snapshot(sid)["status"] == "waiting"


def test_plain_chat_brief_can_still_reuse_legacy_survey(tmp_path, worker_config):
    survey = tmp_path / "artifacts" / "id-legacy"
    survey.mkdir(parents=True)
    brief = {"topic": "original topic", "source_ideation_run": str(survey)}
    started = asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(brief=brief)))
    queued = jobs.read_job(Path(started.output_dir))
    assert queued["brief"] == brief and queued["state"] == "queued"
    assert not queued["auto_approve"] and not queued.get("paper_campaign")


def test_same_second_new_runs_never_overwrite_existing_projects(tmp_path, worker_config, monkeypatch):
    import datetime
    import hashlib

    class FixedTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 1, 1, 1, tzinfo=tz)

    monkeypatch.setattr(datetime, "datetime", FixedTime)
    topic = "same subject"
    suffix = hashlib.sha256(topic.encode()).hexdigest()[:6]
    empty = tmp_path / "artifacts" / f"rc-20260101-010101-{suffix}"
    empty.mkdir(parents=True)
    suffixes = iter(["aaaaaa", "aaaaaa", "bbbbbb"])
    monkeypatch.setattr(pipeline.secrets, "token_hex", lambda _: next(suffixes))
    first = asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(topic=topic)))
    first_root = Path(first.output_dir)
    original = jobs.update_job(first_root, state="running")
    second = asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(topic=topic, auto_approve=True)))
    assert first.run_id != second.run_id and not list(empty.iterdir())
    assert jobs.read_job(first_root) == original and original["auto_approve"] is False
    assert jobs.read_job(Path(second.output_dir))["auto_approve"] is True


@pytest.mark.parametrize("where", ["original", "export"])
def test_interrupted_handoff_must_revalidate_the_same_card_and_fulltext(
        tmp_path, engine, worker_config, monkeypatch, where):
    host, _ = prepared(engine, count=2)
    monkeypatch.setattr(IdeaFirstBatch, "model", comparisons)
    host.run()
    monkeypatch.setitem(_app_state, "ideation_service", engine)
    data = host.data
    sid = data["session_id"]
    revision = data["revision"]
    first, second = (ideation.ConfirmRequest(revision=revision, card_id=c["card_id"]) for c in data["cards"])
    with monkeypatch.context() as cut:
        cut.setattr(jobs, "write_job", lambda *a, **k: (_ for _ in ()).throw(PowerLoss()))
        with pytest.raises(PowerLoss):
            asyncio.run(ideation.confirm_session(sid, first))
    root, = (tmp_path / "artifacts").glob("rc-*")
    engine.store.recover()
    assert engine.snapshot(sid)["status"] == "interrupted"
    with pytest.raises(HTTPException) as error:
        asyncio.run(ideation.confirm_session(sid, second))
    assert error.value.status_code == 409
    folder = engine.store.directory(sid)
    if where == "export":
        folder = folder / "exports" / f"r{revision}-{first.card_id}"
    source = folder / "fulltext" / (next(iter(data["reading"])) + ".json")
    original = source.read_bytes()
    write_json(source, {"pages": [{"text": "changed", "location": "test"}]})
    with pytest.raises(HTTPException) as error:
        asyncio.run(ideation.confirm_session(sid, first))
    assert error.value.status_code == 409
    assert not jobs.read_job(root)
    source.write_bytes(original)
    assert asyncio.run(ideation.confirm_session(sid, first))["run_id"] == root.name
    assert list((tmp_path / "artifacts").glob("rc-*")) == [root]
    assert jobs.read_job(root)["state"] == "queued"


@pytest.mark.parametrize("when", ["pre_queue", "post_queue", "missing_legacy_job"])
@pytest.mark.parametrize("delegated", [False, True])
def test_reconfirm_reuses_original_card_and_enqueues_exactly_once(
        tmp_path, engine, worker_config, monkeypatch, when, delegated):
    if delegated:
        # Match the worker's shared artifacts root. A campaign ID on a Web
        # session alone must not authorize a new handoff after cancellation.
        monkeypatch.setattr(engine, "store", SessionStore(tmp_path / "artifacts/ideation"))
    host, _ = prepared(engine)
    monkeypatch.setattr(IdeaFirstBatch, "model", comparisons)
    host.run()
    data = host.data
    sid = data["session_id"]
    card_id = data["cards"][0]["card_id"]
    req = ideation.ConfirmRequest(revision=data["revision"], card_id=card_id)
    monkeypatch.setitem(_app_state, "ideation_service", engine)
    if delegated:
        choice = {"type": "delegated_choice", "revision": req.revision,
                  "result": {"card_id": card_id, "metric_key": "m", "direction": "minimize",
                             "comparison": "compare", "validation": "validate", "risks": "limits"}}
        data["reviews"].append(choice)
        data["campaign_id"] = CID
        engine.store.save(data)
        owner = tmp_path / "artifacts/campaigns" / CID
        jobs.write_job(owner, {"state":"running", "campaign_id":CID, "session_id":sid})
        monkeypatch.setattr(engine, "campaign_dir", owner)
        monkeypatch.setitem(_app_state, "delegated_choice", choice)
        monkeypatch.setitem(_app_state, "campaign_dir", owner)
    key = f"{sid}:{req.revision}:{card_id}"

    def crash(*a, **kw):
        raise PowerLoss

    if when == "missing_legacy_job":
        first = asyncio.run(ideation.confirm_session(sid, req))
        root = tmp_path / "artifacts" / first["run_id"]
        (root / "job.json").unlink()
        (root / "worker_events.jsonl").unlink()
        write_json(root / "ideation_origin.json", {"key": key})
    else:
        with monkeypatch.context() as cut:
            cut.setattr(jobs, "write_job" if when == "pre_queue" else "append_event", crash)
            with pytest.raises(PowerLoss):
                asyncio.run(ideation.confirm_session(sid, req))
        root, = (tmp_path / "artifacts").glob("rc-*")
        assert engine.snapshot(sid)["status"] == "handoff"
        assert bool(jobs.read_job(root)) == (when == "post_queue")
        if when == "pre_queue":
            # The idempotency key alone is not enough to reconstruct a brief.
            with pytest.raises(HTTPException) as exc:
                asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(idempotency_key=key)))
            assert exc.value.status_code == 409
            assert not jobs.read_job(root)
        with pytest.raises(HTTPException):
            asyncio.run(ideation.confirm_session(sid, ideation.ConfirmRequest(
                revision=req.revision, card_id="r1-spark-2")))
    result = asyncio.run(ideation.confirm_session(sid, req))
    assert result["run_id"] == root.name
    assert list((tmp_path / "artifacts").glob("rc-*")) == [root]
    job = jobs.read_job(root)
    assert job["state"] == "queued" and job["idempotency_key"] == key
    assert job["auto_approve"] is delegated
    assert job.get("to_stage") == (None if delegated else 14)
    assert job.get("campaign_id") == (CID if delegated else None)
    assert bool(job.get("paper_campaign")) is delegated
    saved = engine.snapshot(sid)
    assert [r.get("run_id") for r in saved["reviews"] if r.get("run_id")] == [root.name]
    jobs.update_job(root, state="stopped")
    response = asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(idempotency_key=key)))
    assert response.run_id == root.name and response.status == "stopped"
    with pytest.raises(HTTPException) as conflict:
        asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(idempotency_key=key, topic="changed")))
    assert conflict.value.status_code == 409
    assert jobs.read_job(root)["state"] == "stopped"


@pytest.mark.parametrize("file", ["checkpoint.json", "job.json", ".control/cancel", "stage-09/data_plan.json"])
def test_ambiguous_or_cancelled_orphan_cannot_be_overwritten(tmp_path, worker_config, file, engine, monkeypatch):
    from tests.test_grounded_ideation import develop

    monkeypatch.setitem(_app_state, "ideation_service", engine)
    monkeypatch.setattr(ideation, "_check_data_access", lambda _: None)
    data = develop(engine)
    sid = data["session_id"]
    req = ideation.ConfirmRequest(revision=data["revision"], card_id=data["cards"][0]["card_id"])
    root = tmp_path / "artifacts" / ROOT
    key = f"{sid}:{req.revision}:{req.card_id}"
    write_json(root / "ideation_origin.json", {"key": key})
    marker = root / file
    marker.parent.mkdir(exist_ok=True)
    marker.write_text("preserve")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ideation.confirm_session(sid, req))
    assert exc.value.status_code == 409 and marker.read_text() == "preserve"
    assert list((tmp_path / "artifacts").glob("rc-*")) == [root]


def test_ordinary_resume_cannot_discard_delegate_or_steal_owned_session(tmp_path, worker_config):
    artifacts = tmp_path / "artifacts"
    root = artifacts / ROOT
    original = jobs.write_job(root, {"state": "failed", "paper_campaign": True})
    write_json(root / "checkpoint.json", {"last_completed_stage": 14})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(resume_run_id=ROOT, from_stage="15")))
    assert exc.value.status_code == 409 and jobs.read_job(root) == original
    assert not (root / "recovery_history").exists()
    directory = artifacts / "campaigns" / CID
    jobs.write_job(directory, {"state": "running"})
    sid = SessionStore(artifacts / "ideation").create("fixture direction", 0, campaign_id=CID)["session_id"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(pipeline.start_pipeline(pipeline.PipelineStartRequest(idempotency_key=f"{sid}:1:r1-c1")))
    assert exc.value.status_code == 409
    assert list(artifacts.glob("rc-*")) == [root]


@pytest.mark.parametrize("requested", [9, None])
def test_crash_before_materialization_retries_original_brief(tmp_path, worker_config, monkeypatch, requested):
    from researchclaw.hardware import HardwareProfile
    from researchclaw.pipeline.stages import Stage, StageStatus

    root = tmp_path / "artifacts" / ROOT
    source = tmp_path / "artifacts/ideation/source"
    source.mkdir(parents=True)
    (source / "cost_log.jsonl").write_text('{"fixture":true}\n')
    write_json(source / "manifest.json", {"ok": True})
    write_json(root / "ideation_evidence/manifest.json", {"ok": False})
    job = {"run_id": ROOT, "state": "running", "materialized": False, "from_stage": requested,
           "auto_approve": True, "idempotency_key": "fixture",
           "brief": {"topic": "original topic", "source_ideation_run": str(source), "experiment_scope": "test"}}
    jobs.write_job(root, job)
    sup = supervisor.Supervisor(root.parent, max_concurrent=0)
    sup.scan_once()
    recovered = jobs.read_job(root)
    assert recovered["state"] == "queued" and recovered["materialized"] is False
    assert recovered["from_stage"] == requested and recovered["brief"] == job["brief"]
    assert not (root / "checkpoint.json").exists()
    monkeypatch.setattr("researchclaw.hardware.detect_hardware",
                        lambda: HardwareProfile(False, "cpu", "CPU", None, "limited", ""))

    def run(**kwargs):
        assert jobs.read_job(root)["materialized"] is True
        assert read_json(root / "ideation_evidence/manifest.json") == {"ok": True}
        assert read_json(root / "research_brief.json")["topic"] == "original topic"
        assert (root / "cost_log.jsonl").read_text() == (source / "cost_log.jsonl").read_text()
        return [SimpleNamespace(stage=Stage.CITATION_VERIFY, status=StageStatus.DONE, decision="")]

    monkeypatch.setattr("researchclaw.pipeline.runner.execute_pipeline", run)
    result = execution.execute_job(root, recovered, worker_config, SimpleNamespace(is_set=lambda: False),
                                   on_start=lambda stage: jobs.update_job(root, materialized=True, from_stage=stage))
    assert result["status"] == "completed"


def test_supervisor_scans_both_queues_with_one_experiment_slot(tmp_path, monkeypatch):
    jobs.write_job(tmp_path / ROOT, {"state": "queued", "from_stage": 9})
    observed = []
    sup = supervisor.Supervisor(tmp_path, max_concurrent=1, max_auto_resumes=2,
                                spawn=lambda _: SimpleNamespace(pid=44, poll=lambda: None))

    def coordinator(artifacts, **settings):
        assert artifacts == tmp_path and settings == {"max_concurrent": 1, "max_auto_resumes": 2}
        return SimpleNamespace(scan_once=lambda: observed.append(list(sup.children)))

    def tick(_):
        if len(observed) == 2:
            raise PowerLoss

    monkeypatch.setattr(campaign_supervisor, "CampaignSupervisor", coordinator)
    monkeypatch.setattr(supervisor.time, "sleep", tick)
    with pytest.raises(PowerLoss):
        sup.serve_forever()
    assert observed == [[ROOT], [ROOT]]


def failed_run(root, *, stage=9, reason="fixture failure", **fields):
    job = jobs.write_job(root, {"run_id": root.name, "state": "failed", "paper_campaign": True,
                                "auto_approve": True, "materialized": True, "config_path": "mock.yaml",
                                "idempotency_key": "fixture", "reason": reason, "finished_at": jobs.now(), **fields})
    write_json(root / "pipeline_summary.json", {"final_stage": stage, "final_status": "failed"})
    return job


@pytest.mark.parametrize("when", ["during_copy", "after_confirm"])
def test_redirection_survives_restart_without_extra_selection_or_new_budget(
        tmp_path, worker_config, monkeypatch, when):
    from researchclaw.ideation import availability, redirect

    artifacts = tmp_path / "artifacts"
    directory = artifacts / "campaigns" / CID
    jobs.write_job(directory, {"state": "running"})
    root = artifacts / ROOT
    store = SessionStore(artifacts / "ideation")
    parent = store.create("test direction", 0, campaign_id=CID)
    sid = parent["session_id"]
    parent.update(run_id=ROOT, status="completed", phase="handed_off", approved_revision=1,
                  confirmed_card_id="r1-c1", reviews=[{"type": "delegated_choice"}])
    store.save(parent)
    write_json(store.directory(sid) / "fulltext/paper.json", {"text": "fixture"})
    failed_run(root, campaign_id=CID, idempotency_key=f"{sid}:1:r1-c1")
    monkeypatch.setattr(execution, "load_job_config", lambda _: worker_config)
    monkeypatch.setattr(redirect, "load_job_config", lambda _: worker_config)
    monkeypatch.setattr(availability, "inventory", lambda *a: {})
    monkeypatch.setattr(IdeationService, "launch", lambda self, child: self.jobs.update(
        {child: (SimpleNamespace(join=lambda: None),)}))
    diagnoses, selections = [], []

    def diagnose(*, run_dir, **kw):
        diagnoses.append(run_dir.name)
        result = {"input_hash": "diagnosis", "action": "redesign", "stage": 9, "cause": "fixture"}
        write_json(run_dir / "failure_reviews/diagnosis/decision.json", result)
        return result

    async def launch(config, child, rev, *, campaign_dir):
        assert campaign_dir == directory
        selections.append(child)
        data = store.load(child)
        assert data["campaign_id"] == CID
        assert read_json(store.directory(child) / "fulltext/paper.json") == {"text": "fixture"}
        card = f"r{rev}-c1"
        data.update(run_id=NEXT, phase="handed_off", status="completed", confirmed_card_id=card)
        store.save(data)
        failed_run(artifacts / NEXT, campaign_id=CID, idempotency_key=f"{child}:{rev}:{card}")
        if when == "after_confirm":
            raise PowerLoss
        return NEXT

    monkeypatch.setattr(campaign, "diagnose", diagnose)
    monkeypatch.setattr(selection, "launch", launch)
    with monkeypatch.context() as cut:
        if when == "during_copy":
            cut.setattr(redirect.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(PowerLoss()))
        with pytest.raises(PowerLoss):
            campaign.watch(root, campaign_dir=directory, poll=0, max_redesigns=1)
    child = read_json(root / ".control/redirect.json")["session_id"]
    assert len(store.list()) == 2
    # Raising the limit on reconnection cannot grant more attempts.
    assert campaign.watch(root, campaign_dir=directory, poll=0, max_redesigns=9) == (artifacts / NEXT, "failed")
    saved = read_json(directory / "watch.json")
    assert saved["root_run_id"] == ROOT and saved["run_id"] == NEXT
    assert len(saved["redesigns"]) == saved["max_redesigns"] == 1
    assert saved["redesigns"][0]["session_id"] == child
    assert diagnoses == [ROOT, NEXT] and selections == [child]
    assert len(store.list()) == 2 and store.load(sid)["run_id"] == ROOT
    # The old project remains failed even after its successor finishes.
    jobs.update_job(artifacts / NEXT, state="completed")
    assert campaign.watch(root, campaign_dir=directory) == (artifacts / NEXT, "completed")
    assert jobs.read_job(root)["state"] == "failed"


def test_paid_diagnosis_is_not_reissued_after_saved_reply(tmp_path, monkeypatch):
    original = failed_run(tmp_path)
    replies = []

    def issue(*a, **kw):
        replies.append("paid")
        return {"action": "halt", "evidence": "fixture failure", "cause": "fixture",
                "correction": "none", "verification": "none"}

    def write(path, data):
        if path.name == "decision.json":
            raise PowerLoss
        write_json(path, data)

    monkeypatch.setattr(campaign, "ask_json", issue)
    with monkeypatch.context() as cut:
        cut.setattr(campaign, "write_json", write)
        with pytest.raises(PowerLoss):
            campaign.diagnose(run_dir=tmp_path, job=original, client_factory=object)
    assert campaign.diagnose(run_dir=tmp_path, job=original, client_factory=object)["action"] == "halt"
    assert replies == ["paid"]


def test_balance_recovery_survives_exit_between_job_and_watch_writes(tmp_path, worker_config, monkeypatch):
    root = tmp_path / "artifacts" / ROOT
    failed_run(root, reason="HTTP 402", stage=16)
    monkeypatch.setattr(execution, "load_job_config", lambda _: worker_config)
    monkeypatch.setattr(campaign, "diagnose", lambda **kw: pytest.fail("must not send a paid request"))
    monkeypatch.setattr(account, "balance_available", lambda _: False)
    assert campaign.watch(root) == (root, "awaiting_balance")
    watch = root / ".control/watch.json"
    assert read_json(watch)["restored"] == []

    def crash(path, data):
        if path == watch and data.get("restored"):
            raise PowerLoss
        write_json(path, data)

    monkeypatch.setattr(account, "balance_available", lambda _: True)
    with monkeypatch.context() as cut:
        cut.setattr(campaign, "write_json", crash)
        with pytest.raises(PowerLoss):
            campaign.watch(root)
    assert jobs.read_job(root)["state"] == "queued" and jobs.read_job(root)["from_stage"] == 16
    assert jobs.read_job(root)["account_restored_at"] and not read_json(watch)["restored"]
    jobs.update_job(root, state="failed", reason="HTTP 402")
    write_json(root / "pipeline_summary.json", {"final_stage": 16, "final_status": "failed"})
    monkeypatch.setattr(account, "balance_available", lambda _: pytest.fail("spent recovery"))
    assert campaign.watch(root) == (root, "account_resume_exhausted")
    assert read_json(watch)["restored"] == [ROOT]
    assert len(list((root / "recovery_history").iterdir())) == 1


@pytest.mark.parametrize(("state", "target"), [("queued", "stopped"), ("running", "stopping")])
def test_cancel_reaches_attached_project_without_overwriting_prior_request(tmp_path, state, target):
    directory = tmp_path / "campaigns" / CID
    directory.mkdir(parents=True)
    root = tmp_path / ROOT
    failed_run(root, campaign_id=CID)
    jobs.update_job(root, state=state)
    jobs.request_cancel(directory)
    if state == "running":
        jobs.request_cancel(root)
        (root / ".control/cancel").write_text("original cancellation")
    assert campaign.watch(root, campaign_dir=directory) == (root, "stopped")
    assert jobs.read_job(root)["state"] == target and jobs.cancel_requested(root)
    if state == "running":
        assert (root / ".control/cancel").read_text() == "original cancellation"


def test_registered_comparison_cannot_be_reopened_for_balance_or_redesign(tmp_path, worker_config, monkeypatch):
    failed_run(tmp_path, stage=12, reason="HTTP 402", replication_hash="registered")
    monkeypatch.setattr(execution, "load_job_config", lambda _: worker_config)
    monkeypatch.setattr(account, "resume_if_available", lambda *a: pytest.fail("cannot rerun the comparison"))
    assert campaign.watch(tmp_path) == (tmp_path, "registration_stopped")
    failed_run(tmp_path, stage=9, replication_hash="registered")
    monkeypatch.setattr(campaign, "diagnose", lambda **k: {"action": "redesign", "stage": 9})
    assert campaign.watch(tmp_path) == (tmp_path, "failed")
    assert not read_json(tmp_path / ".control/watch.json")["redesigns"]


def test_watch_refuses_to_reset_broken_counters_or_share_a_run(tmp_path):
    import fcntl

    jobs.write_job(tmp_path, {"state": "completed", "auto_approve": True, "paper_campaign": True,
                              "idempotency_key": "fixture"})
    with (tmp_path / ".campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            campaign.watch(tmp_path)
    write_json(tmp_path / ".control/watch.json", {"run_id": tmp_path.name})
    with pytest.raises(ValueError, match="额度"):
        campaign.watch(tmp_path)


def test_live_executor_keeps_lease_and_slot_across_supervisor_replacement(tmp_path, monkeypatch):
    """Start only a tiny stand-in child so pass_fds is actually exercised."""
    import subprocess
    import sys

    first = tmp_path / ROOT
    second = tmp_path / NEXT
    jobs.write_job(first, {"state": "queued", "from_stage": 10, "materialized": True})
    write_json(first / "checkpoint.json", {"last_completed_stage": 9})
    write_json(first / "stage-10/active.json", {"partial": True})
    spawn = subprocess.Popen

    def stand_in(args, **kwargs):
        assert "researchclaw.worker.child" in args
        return spawn([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, **kwargs)

    monkeypatch.setattr(supervisor.subprocess, "Popen", stand_in)
    old = supervisor.Supervisor(tmp_path)
    old.scan_once()
    proc = old.children[ROOT]
    jobs.write_job(second, {"state": "queued", "from_stage": 9})
    replacement = supervisor.Supervisor(tmp_path, spawn=lambda _: pytest.fail("executor already running"))
    try:
        replacement.scan_once()
        assert jobs.read_job(first)["state"] == "running"
        assert jobs.read_job(second)["state"] == "queued"
        assert (first / "stage-10/active.json").is_file()
        assert not (first / "recovery_history").exists()
    finally:
        proc.communicate(timeout=5)
    replacement.max_concurrent = 0
    replacement.scan_once()
    assert jobs.read_job(first)["auto_resumes"] == 1
    assert len(list((first / "recovery_history").glob("*/stage-10/active.json"))) == 1


def test_campaign_cancel_before_coordinator_saved_new_run_id_prevents_launch(tmp_path):
    directory = tmp_path / "campaigns" / CID
    jobs.write_job(directory, {"state": "running", "campaign_id": CID})
    jobs.request_cancel(directory)
    root = tmp_path / ROOT
    jobs.write_job(root, {"state": "queued", "paper_campaign": True, "campaign_id": CID})
    supervisor.Supervisor(tmp_path, spawn=lambda _: pytest.fail("cancelled experiment launched")).scan_once()
    assert jobs.read_job(root)["state"] == "stopped" and jobs.cancel_requested(root)
    assert jobs.cancel_requested(directory)


@pytest.mark.parametrize("state", ["running", "queued", "failed"])
def test_scientific_stop_never_enters_technical_or_account_recovery(tmp_path, monkeypatch, state):
    root = tmp_path / ROOT
    job = failed_run(root, stage=12, reason="HTTP 402", state=state, from_stage=12)
    write_json(root / "scientific_stop.json", {"node": "formal", "reason": "registered stop"})
    write_json(root / "stage-12/results.json", {"measured": True})
    monkeypatch.setattr(campaign, "diagnose", lambda **kw: pytest.fail("scientific stop diagnosed"))
    monkeypatch.setattr(account, "balance_available", lambda _: pytest.fail("account lookup after stop"))
    assert not campaign.recover(root, job, {"action": "repair", "stage": 12})
    assert not account.resume_if_available(root, job, object())
    assert campaign.watch(root) == (root, "scientific_stop")
    supervisor.Supervisor(tmp_path, spawn=lambda _: pytest.fail("resampled after stop")).scan_once()
    assert jobs.read_job(root)["state"] == "failed"
    assert read_json(root / "stage-12/results.json") == {"measured": True}
    assert not (root / "recovery_history").exists()


def test_negative_result_alone_is_not_a_scientific_stop(tmp_path):
    jobs.write_job(tmp_path, {"state": "completed", "paper_campaign": True, "auto_approve": True,
                              "idempotency_key": "fixture"})
    write_json(tmp_path / "stage-12/results.json", {"hypothesis_supported": False})
    assert campaign.watch(tmp_path) == (tmp_path, "completed")


@pytest.mark.parametrize("stage",[13,16])
@pytest.mark.parametrize("path,marker",[
    ("stage-16/protocol_check.json",{"verdict":"stop"}),
    ("research_loop/response/stop.json",{"verdict":"stop"}),
    ("research_loop/response/after.json",{"verdict":"stop"}),
    ("research_loop/response/review.json",{"decision":"stop"}),
    ("research_loop/diagnostics/round-01/receipt.json",{"ok":True,"verdict":"stop"}),
])
def test_confirmed_refusals_stop_before_paid_diagnosis_or_recovery(tmp_path, monkeypatch,stage,path,marker):
    root=tmp_path/ROOT
    job=failed_run(root,stage=stage,reason="HTTP 402")
    write_json(root/path,marker)
    monkeypatch.setattr(campaign,"diagnose",lambda **kw:pytest.fail("unneeded model call"))
    monkeypatch.setattr(account,"balance_available",lambda _:pytest.fail("not an account error"))
    assert campaign.watch(root)==(root,"review_stopped")
    assert not campaign.recover(root,job,{"stage":stage,"action":"repair","input_hash":"test"})
    assert not account.resume_if_available(root,job,None)
    assert not (root/"recovery_history").exists()


@pytest.mark.parametrize("stage",[13,16])
def test_incomplete_diagnostic_skips_supplement_assessment_until_repair(tmp_path,monkeypatch,stage):
    from researchclaw.research_loop import response
    root=tmp_path/ROOT
    failed_run(root,stage=stage)
    write_json(root/"research_loop/diagnostics/round-02/receipt.json",
               {"ok":False,"verdict":"stop","failure_kind":"technical","assessment":"invalid file"})
    write_json(root/"experiment_tree/best.json",{"node":"n2"})
    monkeypatch.setattr(execution,"load_job_config",lambda job:object())
    monkeypatch.setattr(response,"assess",lambda **kw:pytest.fail("premature assessment"))
    calls=[]
    def diagnosis(**kw):
        calls.append(kw["job"]["state"])
        return {"stage":stage,"action":"repair","input_hash":"review",
                "correction":"restore file","verification":"original measurement"}
    monkeypatch.setattr(campaign,"diagnose",diagnosis)
    def tick(*args):
        assert jobs.read_job(root)["state"]=="queued"
        jobs.update_job(root,state="stopped")
    monkeypatch.setattr(campaign,"time",SimpleNamespace(sleep=tick))
    assert campaign.watch(root)==(root,"stopped")
    assert calls==["failed"] and jobs.read_job(root)["from_stage"]==stage


@pytest.mark.parametrize("fault", ["job", "summary", "from", "ahead", "behind", "foreign", "decision", "status"])
def test_wrong_failure_cannot_reopen_or_pay_for_review(tmp_path, monkeypatch, fault):
    root = tmp_path / ROOT
    job = failed_run(root, stage=10, from_stage=9)
    summary = dict(run_id=root.name, final_stage=10, final_status="failed", from_stage=9)
    decision = dict(run_id=root.name, stage_id="10-code_generation", status="failed")
    checkpoint = dict(run_id=root.name, last_completed_stage=9)
    if fault == "job":
        job = jobs.update_job(root, run_id="foreign")
    elif fault == "summary":
        summary["run_id"] = "foreign"
    elif fault == "from":
        summary["from_stage"] = 10
    elif fault == "ahead":
        checkpoint["last_completed_stage"] = 15
    elif fault == "behind":
        checkpoint["last_completed_stage"] = 8
    elif fault == "foreign":
        checkpoint["run_id"] = "foreign"
    elif fault == "decision":
        decision["run_id"] = "foreign"
    elif fault == "status":
        decision["status"] = "done"
    write_json(root / "pipeline_summary.json", summary)
    write_json(root / "stage-10/decision.json", decision)
    write_json(root / "checkpoint.json", checkpoint)
    monkeypatch.setattr(campaign, "diagnose", lambda **kw: pytest.fail("foreign failure diagnosed"))
    assert campaign.watch(root) == (root, "invalid_review")
    assert not campaign.recover(root, job, {"stage": 10, "action": "repair", "input_hash": "test"})
    assert not (root / "recovery_history").exists()
    with pytest.raises(ValueError, match="可信失败阶段"):
        campaign.failure_material(root, job)
    assert jobs.read_job(root) == job and read_json(root / "stage-10/decision.json") == decision


@pytest.mark.parametrize("state", ["queued", "running", "failed"])
def test_late_protocol_stop_cannot_be_erased_by_an_earlier_checkpoint(tmp_path, monkeypatch, state):
    root = tmp_path / ROOT
    job = failed_run(root, stage=10, state=state, from_stage=10)
    write_json(root / "checkpoint.json", {"run_id": root.name, "last_completed_stage": 9})
    marker = root / "stage-16/protocol_check.json"
    write_json(marker, {"verdict": "stop"})
    supervisor.Supervisor(tmp_path, spawn=lambda _: pytest.fail("stop bypassed")).scan_once()
    assert jobs.read_job(root)["state"] == "failed"
    assert not campaign.recover(root, job, {"action": "repair", "stage": 10, "input_hash": "fake"})
    assert campaign.watch(root) == (root, "review_stopped")
    assert read_json(marker)["verdict"] == "stop" and not (root / "recovery_history").exists()


@pytest.mark.asyncio
async def test_unresolved_validation_blocks_co_pilot_web_worker_and_runner(worker_config, tmp_path, monkeypatch):
    from researchclaw.pipeline import runner
    from researchclaw.pipeline.stages import Stage, StageStatus
    from researchclaw.adapters import AdapterBundle
    root = tmp_path / "artifacts" / ROOT
    jobs.write_job(root, {"state":"failed", "from_stage":9, "run_id":ROOT, "materialized":True})
    write_json(root / "checkpoint.json", {"run_id":ROOT,"last_completed_stage":12})
    write_json(root / "stage-12/runs/run-1.json", {"status":"completed"})
    write_json(root / ".validation_trials/hold.json", {"reason":"unverified eligibility"})
    with pytest.raises(HTTPException) as err:
        await pipeline.start_pipeline(pipeline.PipelineStartRequest(resume_run_id=ROOT,from_stage="14"))
    assert err.value.status_code == 409
    assert not (root / "recovery_history").exists()
    jobs.update_job(root,state="queued",from_stage=14)
    supervisor.Supervisor(root.parent,spawn=lambda *_:pytest.fail("worker skipped hold")).scan_once()
    assert jobs.read_job(root)["state"] == "failed"
    monkeypatch.setattr(runner, "execute_stage",lambda *a, **kw:pytest.fail("runner skipped hold"))
    result = runner.execute_pipeline(run_id=ROOT,run_dir=root,config=worker_config,adapters=AdapterBundle(),
                                    from_stage=Stage.RESULT_ANALYSIS, to_stage=Stage.RESULT_ANALYSIS)
    assert result[-1].status == StageStatus.FAILED and "准入" in result[-1].error
    assert read_json(root / "stage-12/runs/run-1.json")["status"] == "completed"
