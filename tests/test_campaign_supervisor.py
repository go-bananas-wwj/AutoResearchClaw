"""Orchestration contracts. The only model/search records here are isolated test doubles."""
from __future__ import annotations

import asyncio
import dataclasses
import fcntl
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from researchclaw.ideation.service import IdeationService
from researchclaw.ideation.store import SessionError, SessionStore
from researchclaw.worker import campaign_supervisor as cs, jobs


def _create(base):
    record = cs.submit(base, "cfg.yaml", "test direction", delegated=True, request_id="client-one")
    return cs.path_for(base, record["campaign_id"]),record


def test_idempotent_submission_and_scope_lock(tmp_path):
    directory, record = _create(tmp_path)
    assert _create(tmp_path)[1] == jobs.read_job(directory)
    assert record["session_id"].startswith("is-")
    with pytest.raises(ValueError):
        cs.submit(tmp_path, "cfg.yaml", "another direction", delegated=True, request_id="client-one")
    with pytest.raises(ValueError):
        cs.submit(tmp_path, "cfg.yaml", "test direction")
    with pytest.raises(ValueError):
        cs.path_for(tmp_path, "../anything")
    assert len(list(tmp_path.glob("campaigns/*/job.json"))) == 1


def test_live_owner_is_not_reaped_by_dashboard_or_other_worker(tmp_path):
    directory, record = _create(tmp_path)
    jobs.update_job(directory,state="running")
    store = SessionStore(tmp_path / "ideation")
    data = store.create("test direction",0,10,session_id=record["session_id"],campaign_id=directory.name)
    with (directory / ".owner.lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        cs.CampaignSupervisor(tmp_path,spawn=lambda *a:pytest.fail("concurrent controller")).scan_once()
        store.recover()
        assert store.load(data["session_id"])["status"] == "pending"
        assert jobs.read_job(directory)["state"] == "running"
    cs.CampaignSupervisor(tmp_path,backoff_base_sec=0).scan_once()
    assert jobs.read_job(directory)["auto_resumes"] == 1
    jobs.update_job(directory,state="running")
    cs.CampaignSupervisor(tmp_path,max_auto_resumes=1).scan_once()
    assert jobs.read_job(directory)["state"] == "interrupted"


def test_queued_cancellation_cannot_create_run(tmp_path):
    directory,_ = _create(tmp_path)
    cs.cancel(directory)
    cs.CampaignSupervisor(tmp_path,spawn=lambda *a:pytest.fail("cancelled")).scan_once()
    assert cs.status(directory)["state"] == "stopped"
    assert not list(tmp_path.glob("rc-*"))


def test_existing_cancel_reaches_project_even_before_child_starts(tmp_path):
    directory,_ = _create(tmp_path)
    rid = "rc-20260101-000000-abc932"
    jobs.update_job(directory,state="running",run_id=rid)
    jobs.write_job(tmp_path / rid, {"state":"queued","paper_campaign":True,"campaign_id":directory.name})
    cs.cancel(directory)
    assert jobs.read_job(tmp_path / rid)["state"] == "stopped"
    assert jobs.cancel_requested(tmp_path / rid)


def test_crashed_controller_on_invalid_configuration_does_not_retry_forever(tmp_path):
    directory, _ = _create(tmp_path)
    # Exercise the real subprocess, inherited lease and journal without a network call.
    supervisor = cs.CampaignSupervisor(tmp_path)
    supervisor.scan_once()
    supervisor.children[directory.name].wait(timeout=30)
    supervisor.scan_once()
    assert jobs.read_job(directory)["state"] == "failed"
    assert directory.name not in supervisor.children


def test_recovery_limits_survive_ideation_restarts(tmp_path):
    directory,record = _create(tmp_path)
    service = IdeationService(tmp_path / "ideation", SimpleNamespace(),recover=False,campaign_dir=directory)
    data = service.store.create("test direction",0,10,session_id=record["session_id"],campaign_id=directory.name)
    data.update(status="blocked",blocker={"category":"technical"},
                reviews=[{"type":"technical_recovery","revision":1}]*2)
    service.store.save(data)
    with pytest.raises(SessionError,match="用尽"):
        cs.ensure_session(directory,record,service)


@pytest.mark.parametrize("domain,metric,direction", [("table","error","minimize"),("images","quality","maximize")])
def test_direction_to_real_job_and_idempotent_reattach(tmp_path,monkeypatch,domain,metric,direction):
    from researchclaw.config import RCConfig
    from researchclaw.ideation import campaign
    from researchclaw.ideation.prompts import PROMPTS
    from researchclaw.server.app import _app_state
    from researchclaw.server.routes import ideation
    from tests.test_grounded_ideation import LLM, Sources
    from researchclaw.worker.execution import load_job_config
    import yaml

    monkeypatch.chdir(tmp_path)
    monkeypatch.delitem(_app_state, "config", raising=False)
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump({
        "project":{"name":"fixture"}, "research":{"topic":"placeholder"},
        "runtime":{"timezone":"UTC"}, "notifications":{"channel":"console"},
        "knowledge_base":{"root":str(tmp_path/"kb")},
        "server":{"executor":"worker","results_first":True},
        "llm":{"base_url":"https://example.invalid", "api_key_env":"TEST_UNUSED","ideation_backend":"builtin"},
        "literature_search":{"sources":["openalex"]}}))
    config = RCConfig.load(str(config_file),check_paths=False)
    base = tmp_path/"artifacts"
    rec = cs.submit(base,str(config_file),domain+" test direction",delegated=True)
    directory = cs.path_for(base,rec["campaign_id"])
    service = IdeationService(base/"ideation",config,llm=LLM(),sources=Sources(),recover=False,campaign_dir=directory)
    monkeypatch.setattr(campaign, "IdeationService", lambda *a, **k:service)
    monkeypatch.setattr(ideation, "_check_data_access", lambda card:None)
    source_chat = service.llm.chat
    selections = []
    def chat(messages, *, system, **kwargs):
        if system == PROMPTS["paper_choice"]:
            data = json.loads(messages[0]["content"])
            selections.append(data)
            obj = {"card_id":data["cards"][0]["card_id"], "metric_key":metric, "direction":direction,
                   "comparison":"comparison", "validation":"verify", "risks":"limits"}
            return SimpleNamespace(content=json.dumps(obj),model="test",finish_reason="stop")
        result = source_chat(messages,system=system,**kwargs)
        if system == PROMPTS["generate"]:
            parsed = json.loads(result.content)
            for card in parsed["cards"]:
                card.update(title=domain+" test candidate",metrics=[{"metric_key":metric,"direction":direction}])
            result.content=json.dumps(parsed)
        return result
    service.llm.chat = chat
    session = cs.ensure_session(directory, rec, service)
    sid,revision = session["session_id"],session["revision"]
    assert session["phase"]=="idea_review"
    assert not list(base.glob("rc-*"))
    first = asyncio.run(campaign.launch(str(config_file),sid,revision,campaign_dir=directory))
    repeat = asyncio.run(campaign.launch(str(config_file),sid,revision,campaign_dir=directory))
    assert first == repeat
    assert len(selections) == 1
    assert len(list(base.glob("rc-*/job.json"))) == 1
    job = jobs.read_job(base / first)
    assert job["campaign_id"]==directory.name and job["state"]=="queued"
    assert job["auto_approve"] and not job.get("to_stage")
    resolved = load_job_config(job)
    assert resolved.experiment.metric_key == metric and resolved.experiment.metric_direction == direction
    assert not _app_state.get("delegated_choice")


@pytest.mark.parametrize("phase", ["retrieval", "synthesis"])
def test_account_recovery_applies_to_only_one_survey_failure(tmp_path,monkeypatch,phase):
    from researchclaw import autopaper
    from researchclaw.ideation.campaign import advance
    from researchclaw.worker import account
    directory, record = _create(tmp_path)
    config = SimpleNamespace(hitl=SimpleNamespace(cost_budget_usd=0))
    service = IdeationService(tmp_path/"ideation",config,recover=False,campaign_dir=directory)
    sid = record["session_id"]
    data = service.store.create("test direction",0,10,session_id=sid,campaign_id=directory.name)
    error = {"category":"technical", "message":"HTTP 402"}
    data.update(status="blocked",phase=phase,blocker=error,usage=[{"call_id":"first"}],
                approved_revision=1 if phase == "synthesis" else None)
    service.store.save(data)
    method = (lambda: advance(service,sid,1)) if phase=="synthesis" else (
        lambda: cs.ensure_session(directory,jobs.read_job(directory),service))
    with pytest.raises(cs.BalanceHold):
        method()
    assert jobs.read_job(directory)["balance_hold"]
    jobs.update_job(directory,state="awaiting_balance")
    monkeypatch.setattr(autopaper.RCConfig,"load",lambda *a,**k:config)
    monkeypatch.setattr(account,"balance_available",lambda _c:False)
    with pytest.raises(ValueError,match="尚不可用"):
        autopaper.resume(directory)
    assert jobs.read_job(directory)["state"] == "awaiting_balance"
    monkeypatch.setattr(account,"balance_available",lambda _c:True)
    autopaper.resume(directory)
    calls = []
    def fail_again(sid,event):
        fresh = service.store.load(sid)
        calls.append(fresh["status"])
        fresh["usage"].append({"call_id":"second"})
        fresh.update(status="blocked",blocker=error)
        service.store.save(fresh)
    monkeypatch.setattr(service,"_work",fail_again)
    with pytest.raises(cs.BalanceHold):
        method()
    current = jobs.read_job(directory)
    assert current["balance_hold"] != current["approved_balance_check"]
    assert calls == ["running"]
    assert [r["type"] for r in service.store.load(sid)["reviews"]] == ["balance_recovery"]
    jobs.update_job(directory,state="awaiting_balance")
    cs.cancel(directory)
    assert jobs.read_job(directory)["state"] == "stopped"
    with pytest.raises(ValueError):
        autopaper.resume(directory)


def test_can_resume_saved_automatic_revision_but_not_human_edits(tmp_path,monkeypatch):
    directory,record = _create(tmp_path)
    service = IdeationService(tmp_path/"ideation",SimpleNamespace(),recover=False,campaign_dir=directory)
    data = service.store.create("test direction",0,10,session_id=record["session_id"],campaign_id=directory.name)
    data.update(phase="synthesis",status="waiting",approved_revision=2,revision=2)
    service.store.save(data)
    with pytest.raises(SessionError):
        cs.ensure_session(directory,record,service)
    data["reviews"].append({"type":"auto_refine","revision":1,"inherited_literature_approval":1})
    service.store.save(data)
    def develop(sid,event):
        fresh = service.store.load(sid)
        fresh.update(status="waiting",phase="idea_review")
        service.store.save(fresh)
    monkeypatch.setattr(service,"_work",develop)
    assert cs.ensure_session(directory,record,service)["revision"]==2


def test_cancel_refuses_a_different_project_or_symbolic_directory(tmp_path):
    directory,record = _create(tmp_path)
    rid = "rc-20260101-000000-abc932"
    jobs.update_job(directory,state="running",run_id=rid)
    jobs.write_job(tmp_path/rid, {"state":"queued","paper_campaign":True,"campaign_id":"other"})
    with pytest.raises(ValueError):
        cs.cancel(directory)
    assert not jobs.cancel_requested(tmp_path/rid) and jobs.read_job(tmp_path/rid)["state"]=="queued"
    alias = "cp-"+"b"*20
    (tmp_path/"campaigns"/alias).symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError):
        cs.path_for(tmp_path,alias)


def test_local_checks_and_generic_profile_do_not_issue_paid_calls(tmp_path,monkeypatch,capsys):
    from researchclaw import autopaper
    from researchclaw.config import RCConfig
    from researchclaw.worker.execution import load_job_config
    config_path = str(Path(autopaper.DEFAULT_CONFIG).resolve())
    config = RCConfig.load(config_path,check_paths=False)
    assert not config.research.domains and not config.project.profile
    assert config.llm.primary_model == "deepseek-flash" and not config.llm.fallback_models
    assert not config.overleaf.enabled and not config.overleaf.auto_push
    assert config.hitl.cost_budget_usd == config.experiment.cli_agent.max_budget_usd == 0
    assert not config.experiment.research_loop.enabled
    check = config.experiment.execution_check
    exp = config.experiment
    for invalid in (dataclasses.replace(exp,mode="sandbox"),dataclasses.replace(exp,
                    execution_check=dataclasses.replace(check,prepare_data=False)),dataclasses.replace(exp,
                    execution_check=dataclasses.replace(check,data_base="")),dataclasses.replace(exp,
                    docker=dataclasses.replace(exp.docker,data_mounts=()))):
        with pytest.raises(ValueError,match="委托配置"):
            cs.check_config(dataclasses.replace(config,experiment=invalid),"general")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(autopaper,"DEFAULT_CONFIG",config_path)
    monkeypatch.setattr(autopaper.subprocess,"run",lambda *a,**k:SimpleNamespace(returncode=0))
    monkeypatch.setattr(autopaper.os,"access",lambda *a:True)
    monkeypatch.setattr(Path,"is_dir",lambda self: True)
    monkeypatch.setenv(config.llm.api_key_env,"test-value-should-not-appear")
    assert autopaper.main(["--check"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["ok"] and "test-value-should-not-appear" not in output
    assert not (tmp_path/"artifacts").exists()
    assert autopaper.main(["--delegate-through-paper","--request-id","client-1","通用委托测试"]) == 0
    view = json.loads(capsys.readouterr().out)
    owner = tmp_path/"artifacts"/"campaigns"/view["campaign_id"]
    assert jobs.read_job(owner)["request"]["venue"] == "general"
    assert not (tmp_path/"artifacts"/"ideation").exists()
    resolved = load_job_config({"paper_campaign":True,"campaign_venue":"general","config_path":config_path})
    assert resolved.experiment.research_loop.venue == "general" and resolved.export.target_conference == "generic"
    with pytest.raises(SystemExit):
        autopaper.main(["--delegate-through-paper","--request-id","client-1","--venue","grsl","通用委托测试"])


def test_terminal_state_cannot_substitute_for_verified_deliverables(tmp_path,monkeypatch):
    from researchclaw.worker.outcome import verify
    directory,_ = _create(tmp_path)
    rid = "rc-20260101-000000-abcdef"
    root = tmp_path/rid
    jobs.write_job(root,dict(state="completed",campaign_id=directory.name,run_id=rid,
                             paper_campaign=True,auto_approve=True))
    jobs.update_job(directory,state="running",run_id=rid)
    (root/"pipeline_summary.json").write_text(json.dumps(
        dict(final_stage=23,final_status="done",stages_failed=0)))
    (root/"checkpoint.json").write_text(json.dumps(dict(last_completed_stage=23)))
    monkeypatch.setattr(cs,"execute",lambda _: "completed")
    cs.run_child(directory)
    status=cs.status(directory)
    assert status["state"]=="verification_failed" and status["project_state"]=="completed"
    assert "凭据不可验证" in status["reason"]
    with pytest.raises(ValueError):
        verify(directory)


def test_web_session_reports_delegation_without_exposing_controller_config(tmp_path,monkeypatch):
    from researchclaw.server.routes import ideation
    directory, record = _create(tmp_path)
    config = SimpleNamespace(llm=SimpleNamespace())
    service = IdeationService(tmp_path/"ideation",config,recover=False)
    data = service.store.create("test direction",0,10,session_id=record["session_id"],campaign_id=directory.name)
    jobs.update_job(directory,state="running",phase="reading")
    monkeypatch.setattr(ideation,"get_service",lambda:service)
    for view in [asyncio.run(ideation.list_sessions())["sessions"][0],asyncio.run(ideation.session_detail(data["session_id"]))]:
        assert view["campaign_id"] == directory.name and view["campaign"] == {"state":"running","phase":"reading"}
        assert "config_path" not in str(view) and "authorization_hash" not in str(view)
    with pytest.raises(SessionError,match="后台委托"):
        service._editable(data)
    assert "campaign" not in ideation.public(service.store.create("web default",0,10))


def test_list_delegations_is_read_only_and_does_not_reveal_private_configuration(tmp_path,monkeypatch,capsys):
    from researchclaw import autopaper
    monkeypatch.chdir(tmp_path)
    base = tmp_path/"artifacts"
    directory,record = _create(base)
    malformed = base/"campaigns"/("cp-"+"f"*20)
    jobs.write_job(malformed,{"state":"failed","request":{"config_path":"/private/cfg.yaml"}})
    before = (directory/"job.json").read_bytes()
    assert autopaper.main(["--list"])==0
    output = capsys.readouterr().out
    rows = json.loads(output)
    assert len(rows)==2 and rows[0]["campaign_id"]==record["campaign_id"]
    assert rows[1]["state"]=="unavailable"
    assert "cfg.yaml" not in output and "authorization_hash" not in output
    assert (directory/"job.json").read_bytes()==before
    assert not (base/"ideation").exists()


def test_summary_counts_requests_not_redirects_or_inherited_calls(tmp_path,monkeypatch,capsys):
    from researchclaw import autopaper
    from researchclaw.research_loop.common import write_json
    monkeypatch.chdir(tmp_path)
    root=tmp_path/"artifacts"
    owner,record=_create(root)
    cid=owner.name
    sid=record["session_id"]
    usage={"prompt_tokens":10,"completion_tokens":12,"cost_usd":0.002,"call_id":"shared"}
    write_json(root/"ideation"/sid/"session.json",{"campaign_id":cid,"session_id":sid,
                                                     "usage":[usage,{**usage,"call_id":"new"}]})
    for name in ("rc-20260101-000000-123456","rc-20260101-010101-aabbcc"):
        jobs.write_job(root/name,{"run_id":name,"paper_campaign":True,"campaign_id":cid})
        (root/name/"cost_log.jsonl").write_text(json.dumps(usage)+"\n"+json.dumps(
            {"prompt_tokens":50,"cost_usd":0.001})+"\n")
    jobs.write_job(root/"rc-foreign",{"run_id":"rc-foreign","campaign_id":"unknown","paper_campaign":True})
    (root/"rc-foreign/cost_log.jsonl").write_text(json.dumps({"prompt_tokens":999}))
    jobs.update_job(owner,state="awaiting_balance")
    assert autopaper.main(["--summary"])==0
    report=json.loads(capsys.readouterr().out)
    assert report["campaigns"]==1 and report["verified_manuscripts"]==0
    assert report["states"]=={"account_hold":1} and report["delivery_time"]["median_wall_seconds"] is None
    assert report["usage"]["project_count"]==2 and report["usage"]["usage_records"]==4
    assert report["usage"]["input_tokens"]==120 and report["usage"]["reserved_usd"]==pytest.approx(0.006)
    assert "direction" not in str(report)


def _ordered_pair(tmp_path):
    for index in (1, 2):
        cs.submit(tmp_path, "cfg.yaml", "amended direction", delegated=True, request_id=f"slot-{index}")
    return sorted((tmp_path / "campaigns").glob("cp-*"))


def test_later_live_lease_reserves_capacity_across_supervisor_replacement(tmp_path):
    waiting, live = _ordered_pair(tmp_path)
    jobs.update_job(live, state="running")
    supervisor = cs.CampaignSupervisor(tmp_path, max_concurrent=1, spawn=lambda *a: pytest.fail("oversubscribed"))
    with (live / ".owner.lock").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        supervisor.scan_once()
    assert jobs.read_job(waiting)["state"] == "queued" and jobs.read_job(live)["state"] == "running"


def test_unrelated_cancellation_is_quarantined_without_blocking_next_controller(tmp_path):
    bad, good = _ordered_pair(tmp_path)
    other = tmp_path / "rc-20260101-000000-abcd"
    jobs.write_job(other, {"campaign_id": good.name, "state": "running", "paper_campaign": True})
    (bad / "watch.json").write_text(json.dumps({"run_id": other.name}))
    jobs.request_cancel(bad)
    launched = []
    def spawn(path, fd):
        launched.append(path)
        return SimpleNamespace(pid=99)
    cs.CampaignSupervisor(tmp_path, spawn=spawn).scan_once()
    assert launched == [good]
    assert jobs.read_job(bad)["invalid_record"]
    assert not jobs.cancel_requested(other)
