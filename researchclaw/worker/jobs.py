"""Durable job records shared by the Web process and the rc-worker supervisor.

A job lives in ``<run_dir>/job.json``.  The Web process only creates or
re-queues jobs and reads their state; the supervisor owns execution.  All
writes go through a temp file + rename under an ``fcntl`` lock, so the two
processes (and a crashing child) never leave a half-written record.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

JOB_FILE = "job.json"
CONTROL_DIR = ".control"
ACTIVE_STATES = ("queued", "running", "stopping")
FINAL_STATES = ("results_ready", "completed", "failed", "blocked", "stopped", "interrupted")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _locked(run_dir: Path) -> Iterator[None]:
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / ".job.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _write(run_dir: Path, job: dict[str, Any]) -> None:
    tmp = run_dir / f".{JOB_FILE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, run_dir / JOB_FILE)


def read_job(run_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((run_dir / JOB_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_job(run_dir: Path, job: dict[str, Any]) -> dict[str, Any]:
    with _locked(run_dir):
        job = {**job, "updated_at": now()}
        _write(run_dir, job)
    return job


def update_job(run_dir: Path, *, expect_state: tuple[str, ...] | None = None,
               **fields: Any) -> dict[str, Any] | None:
    """Merge ``fields`` into the job; return None when ``expect_state`` does not match."""
    with _locked(run_dir):
        job = read_job(run_dir)
        if job is None or (expect_state is not None and job.get("state") not in expect_state):
            return None
        job.update(fields)
        job["updated_at"] = now()
        _write(run_dir, job)
        return job


def append_event(run_dir: Path, kind: str, **fields: Any) -> None:
    """Supervisor history (one JSON line per launch/resume/exit) for audit."""
    with (run_dir / "worker_events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": now(), "kind": kind, **fields}, ensure_ascii=False) + "\n")


def request_cancel(run_dir: Path) -> None:
    control = run_dir / CONTROL_DIR
    control.mkdir(exist_ok=True)
    (control / "cancel").write_text(now())


def cancel_requested(run_dir: Path) -> bool:
    return (run_dir / CONTROL_DIR / "cancel").exists()


def clear_cancel(run_dir: Path) -> None:
    (run_dir / CONTROL_DIR / "cancel").unlink(missing_ok=True)


def validate_schedule(run_dir: Path, job: dict, *, campaign: bool = False) -> None:
    """Reject invalid queue metadata before sorting, launching or moving any evidence."""
    for key in ("auto_resumes", "attempts"):
        if key in job and (type(job[key]) is not int or job[key] < 0):
            raise ValueError(f"无效的调度字段 {key}")
    for key in ("queued_at", "not_before"):
        if key not in job:
            continue
        value = job[key]
        if key == "not_before" and campaign:
            if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
                raise ValueError("无效的调度字段 not_before")
            continue
        if not isinstance(value, str):
            raise ValueError(f"无效的调度字段 {key}")
        try:
            if datetime.fromisoformat(value.replace("Z","+00:00")).tzinfo is None:
                raise ValueError()
        except ValueError:
            raise ValueError(f"无效的调度字段 {key}") from None
    if not campaign:
        from researchclaw.pipeline.stages import Stage
        if job.get("run_id", run_dir.name) != run_dir.name:
            raise ValueError("任务编号与目录不一致")
        for key in ("from_stage", "to_stage"):
            if job.get(key) is not None and (type(job[key]) is not int or not 1 <= job[key] <= max(Stage)):
                raise ValueError(f"无效的调度字段 {key}")
        if (job.get("from_stage") or 1) > (job.get("to_stage") or max(Stage)):
            raise ValueError("任务阶段范围倒置")


def suspend_invalid(run_dir: Path, original: dict, reason: str) -> None:
    """Keep the faulty project isolated and never replace a concurrently changed job."""
    with _locked(run_dir):
        if read_job(run_dir) != original:
            return
        _write(run_dir, {**original, "state":"interrupted", "pid":None,
                         "updated_at":now(), "reason":reason, "invalid_record":True})
    append_event(run_dir, "invalid_record", reason=reason)


def next_stage_from_checkpoint(run_dir: Path, *, first: int = 1, last: int | None = None) -> int | None:
    """Only absence permits a fresh start. Malformed or foreign progress is not reusable."""
    from researchclaw.pipeline.stages import Stage
    path = run_dir / "checkpoint.json"
    if path.is_symlink():
        raise ValueError("检查点不能为符号链接")
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise ValueError("检查点无法读取") from None
    if not isinstance(data, dict) or data.get("run_id", run_dir.name) != run_dir.name:
        raise ValueError("检查点内容无效或项目编号不符")
    completed = data.get("last_completed_stage")
    if type(completed) is not int or not first - 1 <= completed <= (last or max(Stage)):
        raise ValueError("检查点阶段无效或不在本次任务范围内")
    if ("last_completed_name" in data
            and data["last_completed_name"] != (Stage(completed).name if completed else "")):
        raise ValueError("检查点阶段名称与编号不符")
    return completed + 1


def new_history(run_dir: Path) -> Path:
    parent = run_dir / "recovery_history"
    if parent.is_symlink():
        raise ValueError("恢复历史不能为符号链接")
    history = parent / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    history.mkdir(parents=True)
    return history


def archive_resume_outputs(run_dir: Path, from_stage: int, *, history: Path | None = None) -> Path:
    """Preserve previous evidence while isolating the next execution attempt."""
    from researchclaw.pipeline.stages import Stage
    from researchclaw.research_loop.common import write_json

    if history is None:
        history = new_history(run_dir)
        checkpoint = run_dir / "checkpoint.json"
        if checkpoint.is_file():
            shutil.copy2(checkpoint, history / checkpoint.name)
    elif (history.parent != run_dir / "recovery_history" or history.parent.is_symlink()
          or history.is_symlink() or not history.is_dir()):
        raise ValueError("恢复目录无效")

    def preserve(path):
        target = history / path.name
        if target.exists() or target.is_symlink():
            raise ValueError(f"同名归档已存在，拒绝覆盖 {path.name}")
        path.rename(target)

    for path in list(run_dir.iterdir()):
        match = re.match(r"^stage-(\d{2})(?:$|_)", path.name)
        if match and int(match[1]) >= int(from_stage):
            preserve(path)
    for name in ("pipeline_summary.json", "heartbeat.json", "experiment_repair_result.json",
                 "deliverables", "experiment_summary_best.json", "experiment_diagnosis.json", "repair_prompt.txt"):
        path = run_dir / name
        if path.exists():
            preserve(path)
    plan = run_dir / "stage-09" / "exp_plan.yaml"
    if plan.is_file() and not (history / "exp_plan_before_resume.yaml").exists():
        shutil.copy2(plan, history / "exp_plan_before_resume.yaml")
    if (run_dir / "hitl").is_dir():
        preserve(run_dir / "hitl")
    previous = max(0, int(from_stage) - 1)
    write_json(run_dir / "checkpoint.json", {"run_id": run_dir.name,
        "last_completed_stage": previous, "last_completed_name": Stage(previous).name if previous else "",
        "status": "running", "timestamp": now()})
    return history


def repair_advice(run_dir: Path, stage: int) -> str:
    """Only use the current worker attempt's independently recorded feedback."""
    job = read_job(run_dir) or {}
    repairs = job.get("campaign_repairs") or []
    if not job.get("paper_campaign") or not repairs or repairs[-1].get("stage") != stage:
        return ""
    decision = repairs[-1]
    return "独立诊断意见（不能改变任务书、指标与验收）：\n" + json.dumps(
        {key: decision[key] for key in ("cause", "correction", "verification")}, ensure_ascii=False)
