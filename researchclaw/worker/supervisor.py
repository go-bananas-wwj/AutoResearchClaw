"""rc-worker supervisor: launch queued jobs, resume interrupted ones.

``python -m researchclaw.worker [--artifacts artifacts] [--config cfg.yaml]``

The supervisor makes no LLM calls.  It only checks process liveness and the
job records, so it is cheap enough to run continuously.  A job whose process
vanished without writing a final state (kill, OOM, container restart) is
resumed from ``checkpoint.json`` with exponential backoff, up to
``server.max_auto_resumes`` times.  A pipeline that *finished* as failed is a
real result and is never retried automatically.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from researchclaw.pipeline.result_checks import scientific_stop
from researchclaw.worker import formal_watch, jobs, review_state

logger = logging.getLogger(__name__)

Spawner = Callable[[Path], subprocess.Popen]


@contextmanager
def _execution_lease(run_dir: Path):
    """An executor can survive its supervisor. Never archive a live child's files."""
    with (run_dir / ".execution.lock").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield lease.fileno()


def _default_spawn(run_dir: Path, lease: int) -> subprocess.Popen:
    with (run_dir / "worker.log").open("a") as log:
        return subprocess.Popen([sys.executable, "-m", "researchclaw.worker.child", str(run_dir)],
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                pass_fds=(lease,))


def _campaign_stopped(run_dir: Path, job: dict[str, Any]) -> bool:
    """Cancellation can precede the coordinator's first receipt of a new run ID."""
    cid = job.get("campaign_id")
    return bool(job.get("paper_campaign") and isinstance(cid, str) and re.fullmatch(r"cp-[0-9a-f]{20}", cid)
                and jobs.cancel_requested(run_dir.parent / "campaigns" / cid))


def _review_blocked(root, job):
    if not job.get("paper_campaign") and not any((root / name).exists() for name in ("validation_reviews", ".validation_trials")):
        return False
    gate = review_state.disposition(root, job.get("from_stage") if job.get("state") == "queued" else None)
    if gate in review_state.HOLD or gate == "scientific_stop":
        jobs.update_job(root, expect_state=(job["state"],), state="failed", finished_at=jobs.now(),
                        pid=None, reason=f"独立审查未放行，保留原证据并停止执行（{gate}）")
        return True
    return False


class Supervisor:
    def __init__(self, artifacts: Path, *, max_concurrent: int = 1, max_auto_resumes: int = 5,
                 spawn: Spawner | None = None, backoff_base_sec: float = 30.0) -> None:
        self.artifacts = artifacts
        self.max_concurrent = max_concurrent
        self.max_auto_resumes = max_auto_resumes
        self.spawn = spawn
        self.backoff_base_sec = backoff_base_sec
        self.boot_id = uuid.uuid4().hex
        self.children: dict[str, subprocess.Popen] = {}

    # -------------------------------------------------------------- scanning
    def _run_dirs(self) -> list[Path]:
        return sorted(p.parent for p in self.artifacts.glob("rc-*/" + jobs.JOB_FILE)
                      if not p.is_symlink() and not p.parent.is_symlink())

    def scan_once(self) -> None:
        exits = {}
        for run_id, proc in list(self.children.items()):
            code = proc.poll()
            if code is None:
                continue
            del self.children[run_id]
            run_dir = self.artifacts / run_id
            job = jobs.read_job(run_dir)
            jobs.append_event(run_dir, "child_exit", code=code, state=(job or {}).get("state"))
            exits[run_id] = f"执行进程意外退出（exit {code}）"

        queued: list[tuple[str, Path, dict[str, Any], str | None]] = []
        inherited = 0
        for run_dir in self._run_dirs():
            try:
                inherited += self._scan_project(run_dir, queued, exits)
            except OSError as exc:
                inherited += 1  # A failed inspection is not proof of a vacant slot.
                logger.error("Cannot inspect %s (%s)", run_dir.name, type(exc).__name__)

        now = datetime.now(timezone.utc)
        # A detached job already consumes a slot during backoff. Rejoining it
        # transfers that reservation to the new owner, without counting it twice.
        allocated = len(self.children) + inherited
        for _, run_dir, job, reserved in sorted(queued, key=lambda item: (not item[3], item[0])):
            if allocated - int(bool(reserved)) >= self.max_concurrent:
                continue
            not_before = job.get("not_before")
            if not_before and datetime.fromisoformat(not_before) > now:
                continue
            try:
                self._launch(run_dir, reserved)
                if not reserved and run_dir.name in self.children:
                    allocated += 1
            except OSError as exc:
                logger.error("Cannot launch %s (%s)", run_dir.name, type(exc).__name__)

    def _scan_project(self, run_dir, queued, exits) -> int:
        job = jobs.read_job(run_dir) or {}
        state = job.get("state")
        if state in ("queued", "running") and _campaign_stopped(run_dir, job):
            if not jobs.cancel_requested(run_dir):
                jobs.request_cancel(run_dir)
            jobs.update_job(run_dir, expect_state=(state,), reason="用户已停止",
                            state="stopped" if state == "queued" else "stopping")
            state = (jobs.read_job(run_dir) or {}).get("state")
        if run_dir.name in self.children:
            return 0
        reserved = None
        work = run_dir / ".formal_runs"
        if state in ("running", "stopping") or work.is_symlink() or any(work.glob("*.state.json")):
            with _execution_lease(run_dir) as lease:
                if lease is None:
                    return 1
                latest = jobs.read_job(run_dir) or {}
                occupied = formal_watch.reservations(run_dir, latest)
                if occupied:
                    if latest.get("run_id") != run_dir.name:
                        return len(occupied)
                    if jobs.cancel_requested(run_dir) or latest.get("state") in ("stopping", "stopped"):
                        if latest.get("state") != "stopping":
                            jobs.update_job(run_dir, expect_state=(latest.get("state"),), state="stopping",
                                            pid=None, reason="正在核对正式实验是否已停止")
                        return len(occupied)
                    if len(occupied) != 1 or not occupied[0]:
                        return len(occupied)
                    reserved = occupied[0]
                if latest.get("state") in ("running", "stopping"):
                    reason = exits.get(run_dir.name, "执行进程已不存在（worker 重启或进程被终止）")
                    try:
                        jobs.validate_schedule(run_dir, latest)
                        self._interrupted(run_dir, latest, reason, reserved)
                    except ValueError as exc:
                        jobs.suspend_invalid(run_dir, latest, str(exc))
                        return len(occupied)
            job = jobs.read_job(run_dir) or {}
            state = job.get("state")
        if state == "queued":
            try:
                jobs.validate_schedule(run_dir, job)
            except ValueError as exc:
                jobs.suspend_invalid(run_dir, job, str(exc))
                return int(bool(reserved))
            queued.append((job.get("queued_at", ""), run_dir, job, reserved))
        return int(bool(reserved))

    # -------------------------------------------------------------- actions
    def _launch(self, run_dir: Path, reserved: str | None = None) -> None:
        with _execution_lease(run_dir) as lease:
            if lease is None:
                return
            if reserved:
                current = jobs.read_job(run_dir) or {}
                if (current.get("run_id") != run_dir.name or jobs.cancel_requested(run_dir)
                        or _campaign_stopped(run_dir, current)
                        or not formal_watch.matches_resume(run_dir, reserved, current.get("from_stage"))):
                    return
            if (run_dir/"formal_recovery_hold.json").is_file():
                jobs.update_job(run_dir, expect_state=("queued",),state="failed",pid=None,
                                reason="正式运行记录无法核验，未重新执行",finished_at=jobs.now())
                return
            if scientific_stop(run_dir):
                jobs.update_job(run_dir, expect_state=("queued",), state="failed", pid=None,
                                reason="正式结果已记录科学停止，不再执行", finished_at=jobs.now())
                return
            if jobs.cancel_requested(run_dir) or _campaign_stopped(run_dir, jobs.read_job(run_dir) or {}):
                jobs.update_job(run_dir, expect_state=("queued",), state="stopped", pid=None, reason="用户已停止")
                return
            current = jobs.read_job(run_dir) or {}
            if current.get("state") != "queued" or _review_blocked(run_dir, current):
                return
            job = jobs.update_job(run_dir, expect_state=("queued",), state="running",
                                  boot_id=self.boot_id, started_at=jobs.now())
            if job is None:
                return
            proc = self.spawn(run_dir) if self.spawn else _default_spawn(run_dir, lease)
            self.children[run_dir.name] = proc
            jobs.update_job(run_dir, expect_state=("running",), pid=proc.pid, attempts=int(job.get("attempts") or 0) + 1)
        jobs.append_event(run_dir, "launch", pid=proc.pid, from_stage=job.get("from_stage"))
        logger.info("launched %s (pid %s)", run_dir.name, proc.pid)

    def _interrupted(self, run_dir: Path, job: dict[str, Any], reason: str, reserved: str | None = None) -> None:
        from researchclaw.pipeline.stages import Stage

        if (run_dir/"formal_recovery_hold.json").is_file():
            jobs.update_job(run_dir, expect_state=("running","stopping"),state="failed",pid=None,
                            reason="正式运行记录无法核验，未自动恢复",finished_at=jobs.now())
            return
        if scientific_stop(run_dir):
            jobs.update_job(run_dir, expect_state=("running", "stopping"), state="failed", pid=None,
                            reason="正式结果已记录科学停止，不再恢复", finished_at=jobs.now())
            return
        if job.get("state") == "stopping" or jobs.cancel_requested(run_dir):
            if reserved:
                return  # Cancellation raced the last inspection. Reconcile before acknowledging.
            jobs.update_job(run_dir, state="stopped", pid=None, reason="用户已停止")
            jobs.clear_cancel(run_dir)
            return
        if _review_blocked(run_dir, job):
            return
        resumes = int(job.get("auto_resumes") or 0)
        # Only child.on_start can confirm the brief, evidence and cost log
        # have all been copied. A partial copy is safe to repeat in place.
        initializing = job.get("materialized") is False or (
            bool(job.get("brief")) and "materialized" not in job)
        next_stage = job.get("from_stage") if initializing else (
            jobs.next_stage_from_checkpoint(run_dir, first=job.get("from_stage") or 1, last=job.get("to_stage"))
            or job.get("from_stage"))
        if reserved and (initializing or not formal_watch.matches_resume(run_dir, reserved, next_stage)):
            return
        end = int(job.get("to_stage") or max(Stage))
        if not initializing and next_stage and next_stage > end:
            self._finish_checkpoint(run_dir, job, end)
            return
        if resumes >= self.max_auto_resumes or (not initializing and not next_stage):
            jobs.update_job(run_dir, state="interrupted", pid=None,
                            reason=f"{reason}；自动续跑已达上限 {self.max_auto_resumes} 次，请检查后手动恢复")
            jobs.append_event(run_dir, "give_up", reason=reason, auto_resumes=resumes)
            return
        archived = None if initializing else jobs.archive_resume_outputs(run_dir, next_stage)
        with (run_dir / "resume_history.jsonl").open("a") as history:
            history.write(json.dumps({"at": jobs.now(), "from_stage": Stage(next_stage).name if next_stage else None,
                                      "archived": str(archived.relative_to(run_dir)) if archived else None,
                                      "initializing": initializing, "auto": True,
                                      "reason": reason}, ensure_ascii=False) + "\n")
        delay = min(600.0, self.backoff_base_sec * (2 ** resumes))
        not_before = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        jobs.update_job(run_dir, state="queued", pid=None, from_stage=next_stage, materialized=not initializing,
                        auto_resumes=resumes + 1, queued_at=jobs.now(), not_before=not_before,
                        reason=reason)
        jobs.append_event(run_dir, "auto_resume", reason=reason, from_stage=next_stage,
                          auto_resumes=resumes + 1, delay_sec=delay)
        try:
            from researchclaw.pipeline.activity import emit
            resume = ("重新完成任务初始化。" if initializing else
                      f"从阶段 {next_stage} 继续，原产物已保留在历史记录中。")
            emit("run", "执行中断，已安排自动续跑",
                 f"{reason}。约 {int(delay)} 秒后{resume}",
                 run_dir=run_dir, status="running", phase="pipeline")
        except Exception:  # noqa: BLE001
            logger.debug("activity emit failed", exc_info=True)

    @staticmethod
    def _finish_checkpoint(run_dir, job, end):
        """Handle a crash after the last checkpoint but before child.main saved its outcome."""
        from researchclaw.pipeline.stages import Stage
        from researchclaw.research_loop.common import read_json
        from researchclaw.pipeline.stage_impls._loop_publication import verify_delivery

        summary = read_json(run_dir / "pipeline_summary.json")
        decision = read_json(run_dir / f"stage-{end:02d}/decision.json")
        if (not isinstance(summary, dict) or summary.get("run_id") != run_dir.name
                or summary.get("final_status") != "done" or summary.get("final_stage") != end
                or type(summary.get("stages_done")) is not int or summary["stages_done"] < 1
                or summary.get("stages_failed") != 0 or summary.get("stages_blocked") != 0
                or summary.get("stages_paused") != 0 or not isinstance(decision, dict)
                or decision.get("status") != "done" or decision.get("decision") == "abort"):
            raise ValueError("终点检查点与流水线摘要或阶段决定不符，保留交付并暂停")
        if end == Stage.CITATION_VERIFY and job.get("paper_campaign"):
            try:
                verify_delivery(run_dir)
            except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                raise ValueError("中断后的交付文件不完整，保留原始材料并暂停") from exc
        state = "results_ready" if end == Stage.RESULT_ANALYSIS else "completed"
        with jobs._locked(run_dir):
            if jobs.read_job(run_dir) != job or jobs.cancel_requested(run_dir) or scientific_stop(run_dir):
                return
            jobs._write(run_dir, {**job, "state":state, "stages_done":summary["stages_done"],
                                  "stages_failed":0,"reason":"", "pid":None, "finished_at":jobs.now(),
                                  "updated_at":jobs.now()})
        jobs.append_event(run_dir,"recovered_completion",stage=end)

    def serve_forever(self, interval: float = 5.0) -> None:
        from researchclaw.worker.campaign_supervisor import CampaignSupervisor

        campaigns = CampaignSupervisor(self.artifacts, max_concurrent=self.max_concurrent,
                                       max_auto_resumes=self.max_auto_resumes)
        logger.info("rc-worker supervisor started (boot %s, artifacts=%s)", self.boot_id, self.artifacts)
        while True:
            try:
                self.scan_once()
            except Exception:  # noqa: BLE001
                logger.exception("supervisor scan failed")
            # A campaign can be waiting for a pipeline child. It must never
            # occupy the only slot in which that child could be launched.
            try:
                campaigns.scan_once()
            except Exception:  # noqa: BLE001
                logger.exception("campaign supervisor scan failed")
            time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m researchclaw.worker")
    parser.add_argument("--artifacts", default="artifacts")
    parser.add_argument("--config", default="")
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    max_concurrent, max_resumes = 1, 5
    if args.config:
        from researchclaw.config import RCConfig

        server = RCConfig.load(args.config, check_paths=False).server
        max_concurrent, max_resumes = server.max_concurrent_runs, server.max_auto_resumes
    Supervisor(Path(args.artifacts), max_concurrent=max_concurrent,
               max_auto_resumes=max_resumes).serve_forever(args.interval)
    return 0
