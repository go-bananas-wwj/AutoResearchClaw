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
from researchclaw.server.routes import ideation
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
    deployment = RCConfig.load(str(repo / "config.rc-remote-sensing.yaml"), check_paths=False)
    shutil.copyfile(repo / "config.campaign.example.yaml", tmp_path / "config.campaign.example.yaml")
    service = IdeationService(tmp_path / "artifacts/ideation", deployment, recover=False)
    monkeypatch.setattr(ideation, "REPO_ROOT", tmp_path)
    monkeypatch.setitem(_app_state, "config", deployment)
    monkeypatch.setitem(_app_state, "ideation_service", service)
    monkeypatch.setattr(service, "launch", lambda sid: pytest.fail("dashboard ran a model"))
    app = FastAPI()
    app.include_router(ideation.router)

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
