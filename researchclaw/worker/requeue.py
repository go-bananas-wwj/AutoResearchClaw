"""Crash-safe handoff from one terminal worker attempt to one authorized continuation.

All operations that change a project hold its job lock. The original job acquires
a pointer to the complete intent before the first move. The last atomic rename
both spends the authorization and exposes the next queue entry.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from researchclaw.ideation.store import fingerprint
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs, review_state

_RESET = {"reason", "started_at", "finished_at", "not_before", "stages_failed", "stages_done"}
_ACTIONS = {"campaign_repairs", "account_restored_at", "response_review", "processing_checked"}
PENDING = "pending_requeue"


def _held(root: Path, job: dict, stage: int) -> bool:
    from researchclaw.worker.supervisor import _campaign_stopped

    return bool(
        jobs.cancel_requested(root)
        or _campaign_stopped(root, job)
        or job.get("protocol_veto")
        or review_state.disposition(root, stage) not in ("", "diagnostic_repair")
    )


def begin(root: Path, job: dict, stage: int, *, action: str, value, extra=None) -> Path | None:
    """Called with jobs._locked held, only after the action-specific checks."""
    summary = read_json(root / "pipeline_summary.json")
    if (
        action not in _ACTIONS
        or job.get("state") not in ("failed", "blocked")
        or PENDING in job
        or jobs.read_job(root) != job
        or not review_state.current_failure(root, job, summary)
        or summary["final_stage"] != stage
        or _held(root, job, stage)
    ):
        return None
    history = jobs.new_history(root)
    write_json(history / "job.json", job)
    path = root / "checkpoint.json"
    if path.exists():
        shutil.copy2(path, history / path.name)
    for name, data in (extra or {}).items():
        if name not in ("research_state.json", "pre_provenance_review.json"):
            raise ValueError("未知恢复附件")
        write_json(history / name, data)
    if stage == 10:
        from researchclaw.worker.implementation_recovery import preserve_failure

        preserve_failure(
            root, history, value.get("tower_checkpoint") if action == "campaign_repairs" else None
        )
    if action == "campaign_repairs":
        value = {**value, "archive": str(history.relative_to(root))}
    intent = {
        "run_id": root.name,
        "history": history.name,
        "stage": stage,
        "action": action,
        "value": value,
        "original_hash": fingerprint(job),
        "summary_hash": fingerprint(summary),
        "checkpoint_hash": fingerprint(read_json(history / "checkpoint.json")),
    }
    write_json(history / "intent.json", intent)
    pending = {**job, PENDING: {"history": history.name, "hash": fingerprint(intent)}}
    jobs._write(root, pending)
    return _finish(root, pending)


def resume(root: Path, pending: dict) -> bool:
    """The controller checks for a committed intent before consulting any reviewer."""
    with jobs._locked(root):
        if jobs.read_job(root) != pending:
            return True  # Another owner already advanced the project. Read again.
        return _finish(root, pending) is not None


def _finish(root: Path, pending: dict) -> Path | None:
    marker = pending[PENDING]
    if not isinstance(marker, dict) or not re.fullmatch(r"\d{8}-\d{6}-\d{6}", str(marker.get("history"))):
        raise ValueError("恢复事务编号无效")
    history = root / "recovery_history" / marker["history"]
    if (
        history.parent.is_symlink()
        or history.is_symlink()
        or any(
            (history / f).is_symlink()
            for f in ("intent.json", "job.json", "checkpoint.json", "pipeline_summary.json")
        )
    ):
        raise ValueError("恢复事务目录无效")
    intent = read_json(history / "intent.json")
    original = {k: v for k, v in pending.items() if k != PENDING}
    if (
        not isinstance(intent, dict)
        or fingerprint(intent) != marker.get("hash")
        or intent.get("run_id") != root.name
        or intent.get("history") != history.name
        or intent.get("action") not in _ACTIONS
        or fingerprint(original) != intent.get("original_hash")
        or original != read_json(history / "job.json")
        or fingerprint(read_json(history / "checkpoint.json")) != intent.get("checkpoint_hash")
    ):
        raise ValueError("恢复事务与原作业不匹配")
    stage, action, value = intent["stage"], intent["action"], intent["value"]
    summaries = [
        p / "pipeline_summary.json" for p in (root, history) if (p / "pipeline_summary.json").exists()
    ]
    if (
        len(summaries) != 1
        or fingerprint(read_json(summaries[0])) != intent["summary_hash"]
        or not review_state.current_failure(root, original, read_json(summaries[0]))
    ):
        raise ValueError("恢复事务与失败摘要不匹配")
    if _held(root, original, stage) or review_state.disposition(history, stage):
        return None
    if action == "campaign_repairs" and value.get("tower_checkpoint"):
        from researchclaw.worker import implementation_recovery as implementation

        checkpoint, _ = implementation.failed_snapshot(root)
        decision = {k: v for k, v in value.items() if k not in ("archive", "phase")}
        if not implementation.verified_diagnosis(
            root, decision, checkpoint
        ) or not implementation.verify_failure(root, history, checkpoint):
            raise ValueError("实施失败快照或独立诊断已改变")
    jobs.archive_resume_outputs(root, stage, history=history)
    if _held(root, original, stage) or review_state.disposition(history, stage):
        return None
    if action == "campaign_repairs":
        write_json(root / "repair_context.json", value)
        value = original.get(action, []) + [value]
    updated = {k: v for k, v in original.items() if k not in _RESET}
    jobs._write(
        root,
        {
            **updated,
            action: value,
            "state": "queued",
            "from_stage": stage,
            "pid": None,
            "queued_at": jobs.now(),
            "updated_at": jobs.now(),
        },
    )
    return history
