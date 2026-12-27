"""Exercise explicit delegation through the actual local HTTP route without a worker or model."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import shutil
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from researchclaw.config import RCConfig
from researchclaw.ideation.service import IdeationService
from researchclaw.server.app import _app_state
from researchclaw.server.routes import ideation, pipeline, projects
from researchclaw.worker import jobs, campaign_supervisor


ORIGIN = "http://localhost:8088"
POST = "/api/ideation/delegation"
REQUEST = {
    "request_id": "7" * 32,
    "paper_limit": 10,
    "direction": "Sample project",
    "delegate_through_paper": True,
}


@pytest.fixture
def backend(tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)
    deployment = RCConfig.load(str(repo / "config.rc-remote-sensing.yaml"), check_paths=False)
    shutil.copyfile(repo / "config.campaign.example.yaml", tmp_path / "config.campaign.example.yaml")
    service = IdeationService(tmp_path / "artifacts/ideation", deployment, recover=False)
    monkeypatch.setattr(ideation, "REPO_ROOT", tmp_path)
    monkeypatch.setitem(_app_state, "config", deployment)
    monkeypatch.setitem(_app_state, "ideation_service", service)
    monkeypatch.setattr(service, "launch", lambda sid: pytest.fail("dashboard ran a model"))
    app = FastAPI()
    app.include_router(ideation.router)
    app.include_router(pipeline.router)
    app.include_router(projects.router)

    def client(peer="127.0.0.1", address=ORIGIN):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(peer, 10001)), base_url=address
        )

    return SimpleNamespace(service=service, config=deployment, client=client, root=tmp_path / "artifacts")


@pytest.mark.asyncio
async def test_web_queue_is_readable_before_worker_and_retry_is_idempotent(backend):
    headers = {"origin": ORIGIN}
    async with backend.client() as cli:
        assert (await cli.get(POST)).json() == {"enabled": True, "unlimited": True}
        queued = await cli.post(POST, headers=headers, json=REQUEST)
        assert queued.status_code == 200
        data = queued.json()
        assert set(data) == {"state", "campaign_id", "session_id"} and data["state"] == "queued"
        second = await cli.post(POST, headers=headers, json=REQUEST)
        assert second.json() == data
        assert (
            await cli.post(POST, headers=headers, json={**REQUEST, "direction": "other direction"})
        ).status_code == 409
        assert not list(backend.root.glob("rc-*"))
        assert len(backend.service.store.list()) == 1
        path = "/api/ideation/sessions/" + data["session_id"]
        info = (await cli.get(path)).json()
        assert info["campaign"]["state"] == "queued" and info["usage"] == []
        assert info["direction"] == REQUEST["direction"] and info["status"] == "pending"
        assert (await cli.post(path + "/resume", json={"revision": 1})).status_code == 409
        assert (await cli.post(path + "/stop")).status_code == 200
    campaign_supervisor.CampaignSupervisor(
        backend.root, spawn=lambda *a: pytest.fail("cancelled")
    ).scan_once()
    directory = campaign_supervisor.path_for(backend.root, data["campaign_id"])
    assert jobs.read_job(directory)["state"] == "stopped" and jobs.cancel_requested(directory)
    # A terminal campaign's pending survey is not a new ordinary dashboard job.
    before = backend.service.store.load(data["session_id"])
    async with backend.client() as cli:
        assert (await cli.post(path + "/resume", json={"revision": 1})).status_code == 409
        assert (await cli.post(path + "/scope", json={"revision":1, "direction":"Changed direction"})).status_code == 409
    assert backend.service.store.load(data["session_id"]) == before


@pytest.mark.asyncio
async def test_web_scope_and_approval_are_not_implied(backend, monkeypatch):
    async with backend.client() as cli:
        for req in (
            {k: v for k, v in REQUEST.items() if k != "delegate_through_paper"},
            {**REQUEST, "delegate_through_paper": False},
            {**REQUEST, "delegate_through_paper": "true"},
            {**REQUEST, "from_stage": 10},
            {**REQUEST, "config": "injected.yaml"},
            {**REQUEST, "paper_limit": 8},
        ):
            assert (await cli.post(POST, headers={"origin": ORIGIN}, json=req)).status_code in (403, 409, 422)
        for headers in (
            {},
            {"origin": "https://unrelated.invalid"},
            {"origin": ORIGIN, "sec-fetch-site": "cross-site"},
            {"origin": ORIGIN, "x-forwarded-for": "127.0.0.1"},
        ):
            assert (await cli.post(POST, headers=headers, json=REQUEST)).status_code == 403
        for server in (
            replace(backend.config.server, campaign_config=""),
            replace(backend.config.server, campaign_config="../outside.yaml"),
            replace(backend.config.server, executor="inprocess"),
        ):
            monkeypatch.setitem(_app_state, "config", replace(backend.config, server=server))
            assert (await cli.get(POST)).json() == {"enabled": False}
            assert (await cli.post(POST, headers={"origin": ORIGIN}, json=REQUEST)).status_code == 403
    monkeypatch.setitem(_app_state, "config", backend.config)
    async with backend.client(peer="192.0.2.4") as remote:
        assert (await remote.get(POST)).json() == {"enabled": False}
        assert (await remote.post(POST, headers={"origin": ORIGIN}, json=REQUEST)).status_code == 403
    assert not list(backend.root.glob("campaigns/*/job.json"))


@pytest.mark.asyncio
async def test_ordinary_survey_cannot_be_promoted_with_extra_fields(backend, monkeypatch):
    started = []
    monkeypatch.setattr(backend.service, "launch", lambda sid: started.append(sid))
    async with backend.client() as cli:
        resp = await cli.post("/api/ideation/sessions", headers={"origin": ORIGIN}, json=REQUEST)
        assert resp.status_code == 200
        assert "campaign_id" not in resp.json() and len(started) == 1
    assert not list(backend.root.glob("campaigns/*/job.json"))


def _attached(backend, controller="running", project="running"):
    record = campaign_supervisor.submit(
        backend.root, "fixture.yaml", "Fixture direction", delegated=True, visible_budget=0,
    )
    owner = campaign_supervisor.path_for(backend.root, record["campaign_id"])
    sid = record["session_id"]
    run = backend.root / "rc-20010101-000000-abcdef"
    jobs.write_job(run, {"run_id":run.name, "state":project, "campaign_id":owner.name,
                         "paper_campaign":True, "auto_approve":True, "idempotency_key":sid + ":1:r1-c1"})
    jobs.update_job(owner, state=controller, phase="pipeline", run_id=run.name)
    session = backend.service.store.load(sid)
    session.update(run_id=run.name, phase="handed_off", status="completed")
    backend.service.store.save(session)
    return owner, sid, run


@pytest.mark.asyncio
@pytest.mark.parametrize("through", ["project", "survey"])
@pytest.mark.parametrize("controller,project", [
    ("running","running"), ("running","queued"), ("running","failed"),
    ("awaiting_balance","failed"), ("interrupted","failed"),
])
async def test_stop_after_handoff_cancels_only_this_owner(backend, through, controller, project):
    owner, sid, run = _attached(backend, controller, project)
    peer = backend.root / "rc-20010101-000000-bbbbbb"
    original = jobs.write_job(peer, {"run_id":peer.name, "state":"queued"})
    survey = f"/api/ideation/sessions/{sid}"
    snapshot = backend.service.store.load(sid)
    async with backend.client() as cli:
        target = "/api/pipeline/stop?run_id=" + run.name if through == "project" else survey + "/stop"
        reply = await cli.post(target)
        assert reply.status_code == 200, reply.text
        assert jobs.cancel_requested(owner)
        assert jobs.cancel_requested(run) == (project in jobs.ACTIVE_STATES)
        if project == "queued":
            assert jobs.read_job(run)["state"] == "stopped"
        expected = "stopped" if controller in ("awaiting_balance","interrupted") else "stopping"
        assert (await cli.get(survey)).json()["campaign"]["state"] == expected
        assert backend.service.store.load(sid) == snapshot
        assert jobs.read_job(peer) == original and not jobs.cancel_requested(peer)


@pytest.mark.asyncio
async def test_redirected_predecessor_cannot_stop_or_claim_the_current_project(backend):
    owner, sid, run = _attached(backend)
    old = backend.root / "rc-20010101-000000-123abc"
    jobs.write_job(old, {"run_id":old.name, "state":"failed", "paper_campaign":True, "campaign_id":owner.name})
    async with backend.client() as cli:
        assert (await cli.post("/api/pipeline/stop", params={"run_id":old.name})).status_code == 409
        assert not any(jobs.cancel_requested(path) for path in (owner, run, old))
        entries = {p["id"]:p for p in (await cli.get("/api/projects")).json()["projects"]}
        assert entries[old.name]["status"] == "failed" and "campaign" not in entries[old.name]
        assert entries[run.name]["campaign"]["run_id"] == run.name
        # The survey control explicitly addresses the whole delegation.
        data = backend.service.store.load(sid)
        data["run_id"] = old.name
        backend.service.store.save(data)
        assert (await cli.post(f"/api/ideation/sessions/{sid}/stop")).status_code == 200
        assert jobs.cancel_requested(owner) and jobs.cancel_requested(run)
        assert not jobs.cancel_requested(old)


@pytest.mark.asyncio
async def test_ambiguous_stops_and_repeated_chat_never_pick_a_different_project(backend):
    from researchclaw.server.dialog.router import _handle_stop
    from researchclaw.server.dialog.session import ChatSession

    owner, sid, run = _attached(backend)
    peer = backend.root / "rc-20010101-000000-bbbbbb"
    jobs.write_job(peer, {"run_id":peer.name, "state":"queued"})
    survey = backend.service.store.create("Other direction", 0)
    async with backend.client() as cli:
        assert (await cli.post("/api/pipeline/stop")).status_code == 409
        assert (await cli.post("/api/pipeline/stop?run_id=")).status_code == 400
        assert (await cli.post("/api/ideation/stop")).status_code == 409
        assert not any(jobs.cancel_requested(path) for path in (owner, run, peer))
        chat = ChatSession("fixture", current_run=peer.name, pending={"ideation_session":sid})
        assert peer.name in await _handle_stop("停止", chat)
        assert jobs.read_job(peer)["state"] == "stopped"
        assert "失败" in await _handle_stop("停止", chat)
        assert not jobs.cancel_requested(owner) and not jobs.cancel_requested(run)
        assert backend.service.store.load(survey["session_id"])["status"] == "pending"
        # The legacy entry still works when there is exactly one running pipeline.
        assert (await cli.post("/api/pipeline/stop")).json()["run_id"] == run.name
        assert jobs.cancel_requested(owner) and jobs.cancel_requested(run)


@pytest.mark.asyncio
async def test_project_completion_requires_the_controllers_matching_receipt(backend, monkeypatch):
    from researchclaw.pipeline.stage_impls import _loop_publication
    from researchclaw.research_loop.common import write_json

    owner, sid, run = _attached(backend, project="completed")
    write_json(run / "checkpoint.json", {"last_completed_stage":23})
    write_json(run / "pipeline_summary.json", {"final_stage":23,"final_status":"done","stages_failed":0})
    monkeypatch.setattr(campaign_supervisor, "execute", lambda _: "completed")
    monkeypatch.setattr(_loop_publication, "verify_delivery", lambda _: {"files":{"paper.tex":"fixture"}})
    async with backend.client() as cli:
        async def states():
            campaign = (await cli.get(f"/api/ideation/sessions/{sid}")).json()["campaign"]
            item = (await cli.get("/api/projects")).json()["projects"][0]
            detail = (await cli.get("/api/runs/" + run.name)).json()["project"]
            assert campaign == item["campaign"] == detail["campaign"]
            assert detail["status"] == item["status"]
            return campaign["state"], item["status"]

        assert await states() == ("running", "running")
        campaign_supervisor.run_child(owner)
        assert await states() == ("completed", "completed")
        write_json(owner / "outcome.json", {"state":"completed"})
        assert await states() == ("verification_failed", "failed")
        jobs.update_job(run, state="failed", reason="worker failed on retry")
        latest = (await cli.get("/api/projects")).json()["projects"][0]
        assert latest["status"] == "failed" and latest["reason"] == "worker failed on retry"


@pytest.mark.asyncio
async def test_single_legacy_stop_counts_diagnosis_and_queued_projects_separately(backend):
    owner, _, run = _attached(backend, project="failed")
    peer = backend.root / "rc-20010101-000000-bbbbbb"
    jobs.write_job(peer, {"run_id":peer.name, "state":"queued"})
    async with backend.client() as cli:
        assert (await cli.post("/api/pipeline/stop")).status_code == 409
        assert not jobs.cancel_requested(owner) and not jobs.cancel_requested(peer)
        jobs.update_job(peer, state="completed")
        assert (await cli.post("/api/pipeline/stop")).json()["run_id"] == run.name
        assert jobs.cancel_requested(owner) and not jobs.cancel_requested(peer)


@pytest.mark.asyncio
async def test_stop_during_handoff_is_bound_to_reserved_session(backend):
    owner, _, run = _attached(backend, project="queued")
    jobs.update_job(owner, run_id=None, phase="handoff")
    async with backend.client() as cli:
        response = await cli.post("/api/pipeline/stop", params={"run_id":run.name})
        assert response.status_code == 200
        assert jobs.cancel_requested(owner) and jobs.cancel_requested(run)
        assert jobs.read_job(run)["state"] == "stopped"


@pytest.mark.asyncio
async def test_inprocess_stop_does_not_ignore_selected_project(backend, monkeypatch):
    import threading

    cfg = replace(backend.config, server=replace(backend.config.server, executor="inprocess"))
    monkeypatch.setitem(_app_state, "config", cfg)
    event = threading.Event()
    monkeypatch.setattr(pipeline, "_run_cancel_event", event)
    monkeypatch.setattr(pipeline, "_run_task", object())
    monkeypatch.setattr(pipeline, "_active_run", {"run_id":"selected", "status":"running"})
    async with backend.client() as cli:
        assert (await cli.post("/api/pipeline/stop?run_id=other")).status_code == 404
        assert not event.is_set()
        assert (await cli.post("/api/pipeline/stop?run_id=selected")).status_code == 200
        assert event.is_set()
