"""Classify explicit research decisions separately from repairable diagnostic failures."""

from __future__ import annotations

from pathlib import Path
import re

from researchclaw.pipeline.result_checks import scientific_stop
from researchclaw.research_loop.common import read_json


HOLD = ("review_stopped", "awaiting_new_evidence", "invalid_review")


def disposition(root: Path, stage: int | None) -> str:
    """No LLM or network. Repeat under the job lock before any requeue."""
    if scientific_stop(root):
        return "scientific_stop"
    if (root / "formal_recovery_hold.json").is_file():
        return "awaiting_new_evidence"
    if type(stage) is not int or stage < 13:
        return ""
    loop = root / "research_loop"
    for path, key, stops in (
        (root / "stage-16/protocol_check.json", "verdict", ("stop",)),
        (loop / "response/stop.json", "verdict", ("stop",)),
        (loop / "response/after.json", "verdict", ("stop",)),
        (loop / "response/review.json", "decision", ("stop", "pivot")),
    ):
        if not path.exists():
            continue
        row = read_json(path)
        if not isinstance(row, dict) or not isinstance(row.get(key), str) or path.is_symlink():
            return "invalid_review"
        if row[key] in stops:
            return "review_stopped"

    from researchclaw.research_loop.diagnostic import pending_measurement

    repair = False
    for folder in (loop / "diagnostics").glob("round-*"):
        if not re.fullmatch(r"round-\d+", folder.name):
            continue
        path = folder / "receipt.json"
        if folder.is_symlink() or path.is_symlink():
            return "invalid_review"
        row = read_json(path)
        if not path.exists():
            # A process can disappear during the review of measured data.
            # The diagnostic entry reattaches the frozen observation.
            if pending_measurement(folder) and not any(folder.glob("attempt-*/measurement.json")):
                return "awaiting_new_evidence"
            repair = True
            continue
        if not isinstance(row, dict) or type(row.get("ok")) is not bool:
            return "invalid_review"
        if not row["ok"]:
            if row.get("failure_kind") in (
                "unresolved_stop",
                "unverified_measurement",
            ) or pending_measurement(folder):
                return "awaiting_new_evidence"
            repair = True
            continue
        if row.get("verdict") == "stop":
            if not (folder / "integrity/receipt.json").is_file():
                return "review_stopped"
            # Compatibility: an existing, independently checked technical
            # correction may clear a legacy collector defect. Never create one here.
            from researchclaw.research_loop.array_integrity import verify_resolution

            try:
                fixed = verify_resolution(root.resolve(), folder.resolve(), row["round"])
            except (ValueError, KeyError, TypeError, OSError):
                return "invalid_review"
            if fixed.get("verdict") != "proceed":
                return "review_stopped"
        elif row.get("verdict") != "proceed":
            return "invalid_review"
    return "diagnostic_repair" if repair else ""
