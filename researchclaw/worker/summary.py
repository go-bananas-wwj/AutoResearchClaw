"""Read-only accounting by delegated request. Never infer publication or real GPU hours."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import statistics

from researchclaw.worker import campaign_supervisor as campaigns, jobs, outcome

_BUCKETS = {
    "queued": "active",
    "running": "active",
    "stopping": "active",
    "stopped": "cancelled",
    "awaiting_balance": "account_hold",
    "account_resume_exhausted": "account_hold",
    "review_stopped": "review_stop",
    "scientific_stop": "scientific_stop",
    "registration_stopped": "review_stop",
    "awaiting_new_evidence": "evidence_hold",
    "blocked": "blocked",
    "interrupted": "interrupted",
    "failed": "failed",
    "verification_failed": "invalid_delivery",
    "invalid_review": "invalid_records",
    "completed": "verified_delivery",
}
_ERRORS = (
    KeyError,
    TypeError,
    ValueError,
    OSError,
    RuntimeError,
    AttributeError,
    OverflowError,
    RecursionError,
)


def _measure(directory, record):
    state = record["state"]
    group = _BUCKETS.get(state, "invalid_records")
    if state == "completed":
        try:
            current = outcome.verify(directory)
            if not current["project"]["delivery"]["files"]:
                group = "invalid_delivery"
        except _ERRORS:
            group = "invalid_delivery"
    seconds = None
    if group == "verified_delivery":
        try:
            # A manual recovery changes queued_at. Measure from the initial
            # delegation, not the latest retry or a later scientific pivot.
            with (directory / "worker_events.jsonl").open() as stream:
                event = next(
                    (t for line in stream if (t := json.loads(line)).get("kind") == "delegated"), None
                )
            if event:
                span = datetime.fromisoformat(record["finished_at"]) - datetime.fromisoformat(event["at"])
                if span.total_seconds() >= 0:
                    seconds = span.total_seconds()
        except _ERRORS:
            pass
    return group, seconds


def _usage(base, owners):
    """Deduplicate inherited survey calls. Unidentified worker rows belong to one project log only."""
    seen = set()
    figures = Counter()
    problems = 0

    def add(row, owner):
        nonlocal problems
        if not isinstance(row, dict):
            problems += 1
            return
        key = row.get("call_id")
        if key is not None:
            if not isinstance(key, str) or not key:
                problems += 1
                return
            if (owner, key) in seen:
                return
            seen.add((owner, key))
        values = (row.get("prompt_tokens", 0), row.get("completion_tokens", 0), row.get("cost_usd", 0))
        if any(type(v) not in (int, float) or v < 0 or not math.isfinite(v) for v in values):
            problems += 1
            return
        figures.update(records=1, input_tokens=values[0], output_tokens=values[1], reserved_usd=values[2])

    for directory in sorted(base.glob("rc-*")):
        if not directory.is_dir() or directory.is_symlink():
            continue
        job = jobs.read_job(directory) or {}
        cid = job.get("campaign_id")
        if (
            not isinstance(cid, str)
            or cid not in owners
            or not job.get("paper_campaign")
            or job.get("run_id") != directory.name
        ):
            continue
        figures["projects"] += 1
        path = directory / "cost_log.jsonl"
        if not path.is_file():
            continue
        if path.is_symlink():
            problems += 1
            continue
        try:
            with path.open() as stream:
                for line in stream:
                    if line.strip():
                        try:
                            add(json.loads(line), cid)
                        except _ERRORS:
                            problems += 1
        except OSError:
            problems += 1
    for path in (base / "ideation").glob("is-*/session.json"):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            session = json.loads(path.read_text())
            cid = session.get("campaign_id")
            if not isinstance(cid, str) or cid not in owners or path.parent.name != session.get("session_id"):
                continue
            for item in session.get("usage", []):
                if not isinstance(item, dict) or not item.get("call_id"):
                    problems += 1
                else:
                    add(item, cid)
        except _ERRORS:
            problems += 1
    return {
        "project_count": figures["projects"],
        "usage_records": figures["records"],
        "input_tokens": figures["input_tokens"],
        "output_tokens": figures["output_tokens"],
        "reserved_usd": round(figures["reserved_usd"], 6),
        "unreadable_usage": problems,
        "scope": "已登记的项目和调研用量，含保守预留和未完成请求。非账单，不含外部数据处理费。缺失日志不能推断为零费用。",
    }


def summarize(artifacts: Path):
    counts = Counter()
    duration = []
    owners = set()
    for path in (artifacts / "campaigns").glob("cp-*/job.json"):
        if not campaigns.ID.fullmatch(path.parent.name):
            continue
        try:
            if path.is_symlink():
                raise ValueError()
            record = campaigns._verified(path.parent)
            group, elapsed = _measure(path.parent, record)
            owners.add(path.parent.name)
            if elapsed is not None:
                duration.append(elapsed)
        except _ERRORS:
            group = "invalid_records"
        counts[group] += 1
    return {
        "campaigns": sum(counts.values()),
        "states": dict(sorted(counts.items())),
        "verified_manuscripts": counts["verified_delivery"],
        "delivery_time": {
            "count": len(duration),
            "median_wall_seconds": round(statistics.median(duration), 1) if duration else None,
        },
        "usage": _usage(artifacts, owners),
        "scope": "仅统计后台委托。一次委托内重试和转向不增加委托次数。耗时含排队和暂停，不代表 GPU 用时。稿件通过内部核验不代表期刊录用。",
    }
