"""Classify explicit research decisions separately from repairable diagnostic failures."""

from __future__ import annotations

from pathlib import Path
import re

from researchclaw.pipeline.result_checks import scientific_stop
from researchclaw.research_loop.common import read_json


HOLD = ("review_stopped", "awaiting_new_evidence", "invalid_review")


def current_failure(root: Path, job: dict, summary: dict) -> bool:
    """An old or foreign failure cannot authorize a model call, rollback or new experiment."""
    from researchclaw.worker import jobs

    if (not isinstance(summary, dict) or not isinstance(job, dict) or root.is_symlink()
            or (root / "pipeline_summary.json").is_symlink()):
        return False
    stage = summary.get("final_stage")
    if type(stage) is not int or not 9 <= stage <= 23:
        return False
    first = job.get("from_stage") or summary.get("from_stage") or 1
    if (type(first) is not int or not 1 <= first <= stage or summary.get("from_stage", first) != first
            or summary.get("run_id", root.name) != root.name or job.get("run_id", root.name) != root.name):
        return False
    try:
        jobs.validate_schedule(root, job)
        expected = jobs.next_stage_from_checkpoint(root, first=first, last=job.get("to_stage"))
    except ValueError:
        return False
    if expected is not None and expected != stage:
        return False
    decision = root / f"stage-{stage:02d}/decision.json"
    if decision.parent.is_symlink() or decision.is_symlink():
        return False
    if decision.exists():
        row = read_json(decision)
        if not isinstance(row, dict) or row.get("run_id", root.name) != root.name:
            return False
        if "stage_id" in row and str(row["stage_id"]).split("-", 1)[0] != str(stage).zfill(2):
            return False
        if "status" in row and row["status"] != summary.get("final_status"):
            return False
    return True


def disposition(root: Path, stage: int | None) -> str:
    """No LLM or network. Repeat under the job lock before any requeue."""
    if scientific_stop(root):
        return "scientific_stop"
    if (root / "formal_recovery_hold.json").is_file():
        return "awaiting_new_evidence"
    if (root / ".linear_formal").exists():
        from researchclaw.pipeline.linear_formal import pending_node
        try:
            if pending_node(root) and stage is not None and stage != 13:
                return "invalid_review"
        except (OSError, ValueError, TypeError, KeyError):
            return "invalid_review"
    repair = False
    if (root / "validation_reviews").exists() or (root / ".validation_trials").exists():
        from researchclaw.pipeline.validation_review import disposition as validation_disposition
        veto = validation_disposition(root, stage)
        if veto == "diagnostic_repair":
            repair = True
        elif veto:
            return veto
    loop = root / "research_loop"
    for path, key, stops in (
        (root / "stage-16/protocol_check.json", "verdict", ("stop",)),
        (loop / "response/stop.json", "verdict", ("stop",)),
        (loop / "response/after.json", "verdict", ("stop",)),
        (loop / "response/review.json", "decision", ("stop", "pivot")),
    ):
        if path.is_symlink():
            return "invalid_review"
        if not path.exists():
            continue
        row = read_json(path)
        if not isinstance(row, dict) or not isinstance(row.get(key), str):
            return "invalid_review"
        if row[key] in stops:
            return "review_stopped"

    from researchclaw.research_loop.diagnostic import pending_measurement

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
    if (root / "research_loop/readiness").exists():
        from researchclaw.research_loop.readiness import disposition as eligibility
        status = eligibility(root, stage)
        if status:
            return status
    return "diagnostic_repair" if repair else ""
