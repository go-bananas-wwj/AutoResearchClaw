"""Durable direction-to-delivery coordinator. It never occupies an experiment slot."""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from researchclaw.ideation.store import SessionError, fingerprint
from researchclaw.worker import jobs

ID = re.compile(r"cp-[0-9a-f]{20}")
ACTIVE = ("queued", "running")
LOG = logging.getLogger(__name__)


def check_config(config, venue: str) -> None:
    """Check dependencies shared by data preparation, detached runs and publication."""
    from researchclaw.research_loop.venues import venue_profile
    venue_profile(venue)
    exp = config.experiment
    check = exp.execution_check
    errors = []
    if config.server.executor != "worker":
        errors.append("server.executor=worker")
    if exp.mode != "docker":
        errors.append("experiment.mode=docker（需要可重连的正式运行与隔离出图）")
    if not check.enabled or not check.prepare_data:
        errors.append("experiment.execution_check.enabled 和 prepare_data 均为 true")
    base = Path(check.data_base)
    if not check.data_base or not base.is_absolute() or base == Path("/"):
        errors.append("experiment.execution_check.data_base 为专用绝对路径")
    elif not any(Path(m).is_absolute() and base.is_relative_to(Path(m)) for m in exp.docker.data_mounts):
        errors.append("experiment.docker.data_mounts 覆盖 data_base")
    if errors:
        raise ValueError("委托配置不完整，请检查 " + "、".join(errors))


def path_for(artifacts: Path, cid: str) -> Path:
    if not isinstance(cid, str) or not ID.fullmatch(cid):
        raise ValueError("委托编号无效")
    directory = artifacts / "campaigns" / cid
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("委托目录不能为符号链接")
    return directory


def _verified(directory: Path) -> dict:
    record = jobs.read_job(directory)
    if not record:
        raise ValueError("未找到委托记录")
    request = record.get("request")
    if (not isinstance(request, dict) or request.get("scope") != "direction_through_paper"
            or directory.name != record.get("campaign_id") or not ID.fullmatch(directory.name)
            or directory.is_symlink() or directory.parent.is_symlink()
            or not re.fullmatch(r"is-[0-9a-f]{20}", str(record.get("session_id", "")))
            or record.get("authorization_hash") != fingerprint(request)):
        raise ValueError("委托记录不可验证")
    return record


def submit(artifacts: Path, config_path: str, direction: str, feedback: str = "", paper_limit: int = 10,
           *, delegated: bool = False, request_id: str | None = None, venue: str = "general",
           visible_budget: float | None = None) -> dict:
    """Persist authorization and identity before any literature or model call."""
    if not delegated or not 4 <= len(direction.strip()) <= 4000 or paper_limit not in (10, 20, 30):
        raise ValueError("需要明确委托、有效的方向和文献数量")
    if request_id is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", request_id):
        raise ValueError("请求编号无效")
    identity = uuid.uuid4().hex if request_id is None else fingerprint(["delegated-v1", request_id])
    cid = "cp-" + identity[:20]
    directory = path_for(artifacts, cid)
    from researchclaw.research_loop.venues import venue_profile
    from researchclaw.research_loop.readiness import PROFILE
    scope = {"direction": direction.strip(), "feedback": feedback, "paper_limit":paper_limit,
             "venue":venue_profile(venue)["id"],
             "input_review_profile": PROFILE,
             "config_path": str(Path(config_path).resolve()), "scope":"direction_through_paper"}
    record = {"campaign_id":cid, "session_id":"is-"+uuid.uuid4().hex[:20], "request":scope,
              "authorization_hash":fingerprint(scope), "state":"queued", "phase":"survey",
              "queued_at":jobs.now(), "attempts":0, "auto_resumes":0}
    with jobs._locked(directory):
        existing = (directory / jobs.JOB_FILE).exists()
        if existing:
            prior = _verified(directory)
            compare = scope if "input_review_profile" in prior["request"] else {
                key: value for key, value in scope.items() if key != "input_review_profile"}
            if prior.get("request") != compare:
                raise ValueError("同一请求编号已有不同委托，拒绝覆盖")
            record = prior
        else:
            jobs._write(directory, record)
        if visible_budget is not None and record["state"] == "queued":
            # The Web client needs a stable read-only page immediately, even
            # while other campaigns hold all the controller slots. No model call.
            from researchclaw.ideation.store import SessionStore
            store = SessionStore(artifacts / "ideation")
            sid = record["session_id"]
            if not (store.directory(sid) / "session.json").exists():
                store.create(scope["direction"],visible_budget,paper_limit,session_id=sid,campaign_id=cid)
    if not existing:
        jobs.append_event(directory, "delegated", session_id=record["session_id"])
    return record


def status(directory: Path) -> dict:
    from researchclaw.research_loop.common import read_json

    state = _verified(directory)
    result = {k: state[k] for k in ("campaign_id","session_id","state","phase","run_id","reason",
              "attempts","auto_resumes","updated_at","outcome_hash") if k in state}
    watch = read_json(directory / "watch.json", {})
    if not isinstance(watch, dict):
        watch = {}
        result["watch_error"] = "监管记录无效"
    rid = watch.get("run_id") or result.get("run_id")
    if isinstance(rid, str) and re.fullmatch(r"rc-[0-9]{8}-[0-9]{6}-[0-9a-f]+",rid):
        experiment = directory.parent.parent / rid
        if experiment.is_symlink():
            raise ValueError("项目目录不能为符号链接")
        attached = jobs.read_job(experiment) or {}
        if attached.get("campaign_id") != directory.name:
            raise ValueError("项目与本次委托无关联")
        result["run_id"] = rid
        result["project_state"] = attached.get("state")
        from researchclaw.data_acquisition.progress import project_progress
        acquisition = project_progress(experiment)
        if acquisition:
            result["data"] = acquisition
        heartbeat = read_json(experiment/"heartbeat.json",{})
        if (isinstance(heartbeat,dict) and heartbeat.get("run_id") == rid
                and type(heartbeat.get("last_stage")) is int and 1<=heartbeat["last_stage"]<=23
                and attached.get("state")=="running"):
            result["current_stage"] = heartbeat["last_stage"]
        if attached.get("reason") and attached.get("state") not in jobs.ACTIVE_STATES:
            from researchclaw.pipeline.activity import clean
            result["project_reason"] = clean(str(attached["reason"]), 600)
        try:
            jobs.validate_schedule(experiment, attached)
            next_stage = jobs.next_stage_from_checkpoint(experiment, first=attached.get("from_stage") or 1,
                                                         last=attached.get("to_stage"))
            result["last_completed_stage"] = next_stage - 1 if next_stage else None
        except ValueError as exc:
            result["last_completed_stage"] = None
            result["checkpoint_error"] = str(exc)
        if (result.get("current_stage") == 10 and result.get("last_completed_stage") == 9
                and state["state"] == "running" and attached.get("paper_campaign")
                and attached.get("run_id") == rid):
            from researchclaw.worker.implementation_progress import progress
            snapshot = progress(experiment)
            if snapshot:
                result["implementation"] = snapshot
    elif rid is not None:
        raise ValueError("项目编号无效")
    else:
        sid = state["session_id"]
        survey = read_json(directory.parent.parent / "ideation" / sid / "session.json", {})
        if isinstance(survey, dict) and survey:
            result.update(survey_phase=survey.get("phase"), survey_status=survey.get("status"))
            papers=survey.get("papers") or []
            result["survey_counts"] = {"records":len(papers),
               "overviews":sum(bool(p.get("selected") and p.get("asset_document_hash") and p.get("overview"))
                               for p in papers if isinstance(p,dict)),
               "read":len(survey.get("reading") or {}), "candidates":len(survey.get("cards") or [])}
    return result


def cancel(directory: Path):
    state = status(directory)
    if state["state"] not in (*ACTIVE, "interrupted", "awaiting_balance"):
        return
    jobs.request_cancel(directory)
    jobs.update_job(directory, expect_state=("interrupted", "awaiting_balance"), state="stopped",
                    reason="用户已停止", finished_at=jobs.now())
    jobs.append_event(directory, "cancel_requested")
    if state.get("run_id"):
        root = directory.parent.parent / state["run_id"]
        job = jobs.read_job(root)
        if (job and job.get("campaign_id") == directory.name and job.get("paper_campaign")
                and job.get("state") in jobs.ACTIVE_STATES):
            jobs.request_cancel(root)
            jobs.update_job(root, expect_state=("queued",), state="stopped", finished_at=jobs.now())


def _join(service, sid, directory):
    thread, event = service.jobs[sid]
    while thread.is_alive():
        if jobs.cancel_requested(directory):
            event.set()
        thread.join(0.3)


def _prior_choice(data):
    return any(r.get("type") == "delegated_choice" and r.get("revision") == data["revision"]
               for r in data["reviews"])


def consume_balance_check(directory, service, data):
    """Bind a successful balance check to exactly one blocked survey call.

    Saving the receipt and clearing the blocker is a single session write.
    If the process dies before launch, the next owner sees interrupted work.
    """
    if (not directory or data.get("campaign_id") != directory.name
            or data.get("status") != "blocked" or "HTTP 402" not in str(data.get("blocker"))):
        raise BalanceHold("HTTP 402：账户不可用")
    record = _verified(directory)
    usage = data.get("usage") or []
    previous = [r for r in data["reviews"] if r.get("type") == "balance_recovery"]
    key = fingerprint([record["authorization_hash"], data["session_id"], data["revision"],
                       data["phase"], data["blocker"], usage[-1].get("call_id") if usage else None,
                       len(previous)])
    if record.get("approved_balance_check") != key:
        jobs.update_job(directory, balance_hold=key)
        raise BalanceHold("HTTP 402：调研等待原账户恢复")
    if jobs.cancel_requested(directory):
        raise InterruptedError("委托已取消")
    data["reviews"].append({"type":"balance_recovery","at":jobs.now(),"revision":data["revision"],
                            "phase":data["phase"],"blocker":data["blocker"],"receipt":key})
    data.update(status="interrupted", blocker=None, missing=[])
    service.store.save(data)
    jobs.append_event(directory, "survey_account_restored", session_id=data["session_id"], receipt=key)


def ensure_session(directory, record, service):
    """Resume only the preallocated session, never change a human-reviewed scope."""
    sid = record["session_id"]
    request = record["request"]
    if fingerprint(request) != record["authorization_hash"] or request["scope"] != "direction_through_paper":
        raise SessionError("委托内容变化，停止交接")
    session = service.store.directory(sid) / "session.json"
    if not session.is_file():
        service.store.create(request["direction"], float(getattr(getattr(service.config, "hitl", None), "cost_budget_usd", 0) or 0),
                             request["paper_limit"], session_id=sid, campaign_id=directory.name)
    while True:
        if jobs.cancel_requested(directory):
            raise InterruptedError("委托已取消")
        data = service.snapshot(sid)
        if (data.get("campaign_id") != directory.name or data["direction"] != request["direction"]
                or data["paper_limit"] != request["paper_limit"]):
            raise SessionError("会话所有权、方向或文献范围与委托不一致")
        if data["status"] in ("stopping","stopped"):
            raise InterruptedError("调研已停止")
        if data.get("run_id") or _prior_choice(data):
            return data
        if data["phase"] == "literature_review" and data["status"] == "waiting":
            if data["revision"] != 1 or data.get("approved_revision") is not None:
                raise SessionError("调研范围变化，旧授权无效")
            if not any(r.get("type") == "cli_delegation" for r in data["reviews"]):
                data["reviews"].append({"type":"cli_delegation","at":jobs.now(),"revision":1,
                                        "authorization_hash":record["authorization_hash"]})
                service.store.save(data)
            jobs.update_job(directory, phase="reading")
            service.confirm_direction(sid, data["revision"], request["feedback"])
            _join(service, sid, directory)
            continue
        if data["phase"] == "idea_review" and data["status"] == "waiting":
            if data.get("approved_revision") != data["revision"]:
                raise SessionError("缺少同版本文献确认")
            return data
        if data["status"] == "blocked" and "HTTP 402" in str(data.get("blocker")):
            consume_balance_check(directory, service, data)
        elif data["status"] == "blocked":
            blocker = data.get("blocker") or {}
            if blocker.get("category") != "technical":
                raise SessionError("调研需要补充证据或审核，保留原状态")
            # Shared cap per revision survives supervisor and dashboard restarts.
            attempts = [r for r in data["reviews"] if r.get("type") == "technical_recovery"
                        and r.get("revision") == data["revision"]]
            if len(attempts) >= 2:
                raise SessionError("当前调研版本已用尽技术恢复次数")
            data["reviews"].append({"type":"technical_recovery","revision":data["revision"],
                                    "phase":data["phase"],"at":jobs.now(),"blocker":blocker})
            service.store.save(data)
        elif data["status"] == "waiting" and data["phase"] == "synthesis" and any(
                r.get("type") == "auto_refine" and r.get("revision") == data["revision"] - 1
                and r.get("inherited_literature_approval") == r["revision"] for r in data["reviews"]):
            # A crash between persisting an automatic revision and starting its worker.
            pass
        elif data["status"] not in ("running", "pending", "interrupted"):
            raise SessionError("不是可自动恢复的调研状态")
        if data["phase"] in ("idea_review","literature_review","handed_off"):
            raise SessionError("审核中的会话不能回退或跳过")
        if data["phase"] != "retrieval" and data["approved_revision"] != data["revision"]:
            raise SessionError("过期调研版本不得继续")
        # Called only under the separate cross-process owner lease; an old
        # process cannot still be operating on this session.
        if data["status"] == "running":
            data["status"] = "interrupted"
            service.store.save(data)
        jobs.update_job(directory, phase=data["phase"])
        if data["status"] == "pending":
            service.launch(sid)
        else:
            service.resume(sid, data["revision"])
        _join(service,sid,directory)


class BalanceHold(Exception):
    pass


def execute(directory):
    from researchclaw.config import RCConfig
    from researchclaw.ideation.campaign import launch
    from researchclaw.ideation.service import IdeationService
    from researchclaw.worker.campaign import watch

    job = _verified(directory)
    request = job["request"]
    artifacts = directory.parent.parent
    if jobs.cancel_requested(directory):
        cancel(directory)
        return "stopped"
    config = RCConfig.load(request["config_path"],check_paths=False)
    check_config(config, request.get("venue", config.experiment.research_loop.venue))
    rid = job.get("root_run_id") or job.get("run_id")
    if not rid:
        service = IdeationService(artifacts / "ideation", config, recover=False, campaign_dir=directory)
        data = ensure_session(directory,job,service)
        jobs.update_job(directory,phase="handoff",revision=data["revision"])
        rid = asyncio.run(launch(request["config_path"], job["session_id"], data["revision"],
                                 campaign_dir=directory))
        jobs.update_job(directory,phase="pipeline",root_run_id=rid,run_id=rid)
        jobs.append_event(directory,"handed_off",run_id=rid)
    if (not re.fullmatch(r"rc-\d{8}-\d{6}-[0-9a-f]+",rid) or (artifacts / rid).is_symlink()
            or (jobs.read_job(artifacts / rid) or {}).get("campaign_id") != directory.name):
        raise SessionError("无效项目交接记录")
    current, terminal = watch(artifacts / rid, campaign_dir=directory)
    if terminal in ("scientific_stop", "stopped"):
        # The experiment records a stop before saving its final summary. Wait
        # for the worker to close the job before hashing the terminal evidence.
        while (jobs.read_job(current) or {}).get("state") in jobs.ACTIVE_STATES:
            time.sleep(1)
    jobs.update_job(directory,run_id=current.name)
    return terminal


def run_child(directory):
    from researchclaw.llm.client import LLMAccountError
    from researchclaw.pipeline.activity import clean

    reason = ""
    try:
        result = execute(directory)
    except (InterruptedError, KeyboardInterrupt):
        result = "stopped" if jobs.cancel_requested(directory) else "interrupted"
    except (SessionError, LLMAccountError, BalanceHold) as exc:
        reason = clean(str(exc), 600)
        result = "awaiting_balance" if isinstance(exc,BalanceHold) or "HTTP 402" in reason else "blocked"
    except Exception as exc:
        result, reason = "failed", clean(f"{type(exc).__name__}: {exc}", 600)
    if jobs.cancel_requested(directory):
        result = "stopped"
    from researchclaw.worker.outcome import collect
    from researchclaw.research_loop.common import write_json
    receipt = None
    try:
        record = collect(directory, result)
        write_json(directory / "outcome.json", record)
        receipt = fingerprint(record)
    except (ValueError, OSError, TypeError, KeyError, RuntimeError) as exc:
        if result == "completed":
            result = "verification_failed"
        reason = clean(f"{reason} 终态凭据不可验证：{exc}", 600)
    jobs.update_job(directory,state=result,reason=reason,finished_at=jobs.now(),pid=None,outcome_hash=receipt)
    jobs.append_event(directory,"campaign_exit",state=result)


class CampaignSupervisor:
    """Independent subprocess slots for orchestration; crashes have a bounded durable recovery."""
    def __init__(self, artifacts, max_concurrent=1, max_auto_resumes=5, spawn=None, backoff_base_sec=30):
        self.root = Path(artifacts) / "campaigns"
        self.maximum = max_concurrent
        self.limit = max_auto_resumes
        self.backoff = backoff_base_sec
        self.spawn = spawn or self._spawn
        self.children = {}

    @staticmethod
    def _spawn(directory, fd):
        with (directory / "controller.log").open("a") as out:
            return subprocess.Popen([sys.executable, "-m", "researchclaw.worker.campaign_supervisor",
                                     str(directory.resolve()), str(fd)], pass_fds=(fd,), start_new_session=True,
                                    stdout=out, stderr=subprocess.STDOUT)

    def scan_once(self):
        for cid, child in list(self.children.items()):
            if child.poll() is not None:
                del self.children[cid]
        if not self.root.is_dir() or self.root.is_symlink():
            return
        # Serialize slot accounting across supervisor replacements. An orphan's
        # inherited owner lease counts even if its ID sorts after the new queue.
        with (self.root / ".dispatch.lock").open("a") as dispatch:
            try:
                fcntl.flock(dispatch, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            pending = []
            occupied = len(self.children)
            for path in sorted(self.root.glob("cp-*/job.json")):
                directory = path.parent
                if (directory.name in self.children or not ID.fullmatch(directory.name) or directory.is_symlink()
                        or path.is_symlink() or (directory / ".owner.lock").is_symlink()):
                    continue
                status = self._inspect(directory)
                if status == "busy":
                    occupied += 1
                elif status == "ready":
                    pending.append(directory)
            for directory in pending:
                if occupied >= self.maximum:
                    break
                if self._inspect(directory, launch=True) == "busy":
                    occupied += 1

    def _inspect(self, directory, launch=False):
        state = None
        try:
            record = jobs.read_job(directory)
            if not record or record.get("state") not in ACTIVE:
                return
            with (directory / ".owner.lock").open("a") as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return "busy"
                state = jobs.read_job(directory)
                if not state or state.get("state") not in ACTIVE:
                    return
                _verified(directory)
                jobs.validate_schedule(directory, state, campaign=True)
                if jobs.cancel_requested(directory):
                    cancel(directory)
                    jobs.update_job(directory,state="stopped",finished_at=jobs.now(),pid=None)
                    return
                if state["state"] == "running":
                    count = state.get("auto_resumes",0)
                    if count >= self.limit:
                        jobs.update_job(directory,state="interrupted",pid=None,reason="监管进程中断次数达到上限")
                        return
                    jobs.update_job(directory,state="queued",auto_resumes=count+1,pid=None,
                                    not_before=time.time()+min(600,self.backoff*2**count))
                    jobs.append_event(directory,"campaign_recovered",attempt=count+1)
                    return
                if state.get("not_before",0) > time.time():
                    return
                if not launch:
                    return "ready"
                if not jobs.update_job(directory,expect_state=("queued",),state="running",
                                       attempts=state.get("attempts",0)+1,started_at=jobs.now()):
                    return
                proc = self.spawn(directory,lease.fileno())
                self.children[directory.name] = proc
                jobs.update_job(directory,expect_state=("running",),pid=proc.pid)
                return "busy"
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            if state:
                from researchclaw.pipeline.activity import clean
                try:
                    jobs.suspend_invalid(directory, state, clean(exc, 400))
                except OSError:
                    LOG.warning("Cannot quarantine campaign %s", directory.name)
        except OSError:
            LOG.warning("Cannot inspect or launch campaign %s", directory.name)
            if directory.name in self.children:
                return "busy"


if __name__ == "__main__":
    directory, lease = Path(sys.argv[1]), int(sys.argv[2])
    if os.fstat(lease).st_ino != (directory / ".owner.lock").stat().st_ino:
        raise SystemExit("invalid campaign lease")
    run_child(directory)
