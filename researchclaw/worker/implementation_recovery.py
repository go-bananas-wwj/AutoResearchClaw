"""Budget and bind technical recovery to the exact failed implementation, including its branches."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from researchclaw.data_acquisition.download import sha256_file
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline.activity import clean
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs, review_state


def _phase(name: str, kind: str) -> str:
    # Integration missions receive fresh sequence numbers after a recheck.
    if kind == "repair" or re.fullmatch(r"repair-\d+", name):
        return "integration"
    return "tower/" + name


def checkpoints(root: Path, state=None) -> list[str]:
    prep = read_json(root / "prep/record.json", {})
    if isinstance(prep, dict) and prep.get("ok") is False:
        return ["preparation"]
    if state is None:
        state = read_json(root / ".tower/missions.json", {})
    failed = [
        _phase(row["id"], row["kind"]) for row in state.get("missions", []) if row.get("status") == "failed"
    ]
    if failed:
        return sorted(set(failed))
    stage = root / "stage-10"
    # Earlier archives did not copy the resumable .tower tree. Use only the
    # coordinator's anchored prefix, never a model's description of the failure.
    error = read_json(stage / "decision.json", {}).get("error") or ""
    match = re.match(r"^Tower 实现未完成：([a-zA-Z0-9_.-]+): ", str(error))
    if match:
        return [_phase(match[1], "")]
    if (stage / "method_acceptance.json").exists():
        return ["acceptance"]
    if state.get("missions"):
        return ["integration"]
    return ["10"]


def failed_snapshot(root: Path, state=None) -> tuple[dict, list[dict]]:
    """Capture failed rows only for the reviewer. Hash every row and the actual Git refs."""
    tower = root / ".tower"
    if state is None:
        state = read_json(tower / "missions.json", {})
    rows = [row for row in state.get("missions", []) if row["status"] == "failed"]
    if not rows or checkpoints(root, state) == ["preparation"]:
        return {}, []
    repo = tower / "repo"
    if tower.is_symlink() or repo.is_symlink() or not (repo / ".git").is_dir():
        raise ValueError("实施仓库不完整，不能授权重新派工")
    refs = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            "refs/heads/",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.splitlines()
    if not refs:
        raise ValueError("缺少实施分支，不能授权重新派工")
    checkpoint = {
        "phases": checkpoints(root, state),
        "state_hash": fingerprint([root.name, state, sorted(refs)]),
        "failed": [m["id"] for m in rows],
    }
    evidence = [
        {
            "id": m["id"],
            "kind": m["kind"],
            "scope": m["scope"],
            "attempts": m["attempts"],
            "framework": m.get("framework"),
            "last_failure": clean((m.get("feedback") or [""])[-1], 4000),
        }
        for m in rows
    ]
    return checkpoint, evidence


def verified_diagnosis(root: Path, decision: dict, checkpoint: dict) -> bool:
    key = decision.get("input_hash")
    return bool(
        checkpoint
        and decision.get("tower_checkpoint") == checkpoint
        and decision.get("action") == "repair"
        and decision.get("stage") == 10
        and isinstance(key, str)
        and re.fullmatch("[0-9a-f]{64}", key)
        and read_json(root / "failure_reviews" / key / "decision.json") == decision
    )


def preparation_error(root: Path) -> dict:
    """Do not present a stale script or unrelated output as evidence of this failure."""
    from researchclaw.pipeline.execution_contract import digest

    prep = root / "prep"
    record, attempt = (read_json(prep / name, {}) for name in ("record.json", "attempt.json"))
    script = prep / "workspace/prepare.py"
    if (
        not isinstance(record, dict)
        or not isinstance(attempt, dict)
        or record.get("ok") is not False
        or not record.get("key")
        or record["key"] != attempt.get("key")
        or not attempt.get("errors")
        or not script.is_file()
        or script.is_symlink()
    ):
        return {}
    body = script.read_text(encoding="utf-8")
    if attempt.get("prepare_script_sha256") != digest(body):
        return {}
    return {
        "script": clean(body, 60000),
        "output_tail": clean(attempt.get("output_tail"), 8000),
        "key": record["key"],
        "script_sha256": attempt["prepare_script_sha256"],
    }


def preserve_failure(root: Path, history: Path, checkpoint: dict | None) -> None:
    """A rebase can discard the failed commits. Archive a standalone bundle before redispatch."""
    error = preparation_error(root)
    if error:
        write_json(history / "preparation_error.json", error)
    if not checkpoint:
        return
    state = read_json(root / ".tower/missions.json")
    write_json(history / "missions.json", state)
    bundle = history / "implementation.bundle"
    subprocess.run(
        ["git", "-C", str(root / ".tower/repo"), "bundle", "create", str(bundle.resolve()), "--branches"],
        check=True,
        capture_output=True,
        timeout=120,
    )
    write_json(history / "implementation.json", {"sha256": sha256_file(bundle)})
    if not verify_failure(root, history, checkpoint):
        raise ValueError("实施历史与诊断时的分支不符")


def verify_failure(root: Path, history: Path, checkpoint: dict) -> bool:
    bundle = history / "implementation.bundle"
    if not bundle.is_file() or bundle.is_symlink() or (history / "missions.json").is_symlink():
        return False
    if {"sha256": sha256_file(bundle)} != read_json(history / "implementation.json"):
        return False
    state = read_json(history / "missions.json")
    result = subprocess.run(
        ["git", "bundle", "list-heads", str(bundle.resolve())], capture_output=True, text=True, timeout=30
    )
    if result.returncode or not state:
        return False
    refs = sorted(f"{ref} {sha}" for sha, ref in (line.split() for line in result.stdout.splitlines()))
    return bool(refs and fingerprint([root.name, state, refs]) == checkpoint["state_hash"])


def authorized_repair(root: Path, state: dict) -> str:
    """Reopen a failed mission once. Persisting its new state consumes the authorization."""
    from researchclaw.worker.campaign import delegated
    from researchclaw.worker.supervisor import _campaign_stopped

    job = jobs.read_job(root) or {}
    if (
        not delegated(job)
        or not job.get("materialized")
        or job.get("from_stage") != 10
        or job.get("run_id", root.name) != root.name
        or job.get("state") not in ("queued", "running")
        or jobs.cancel_requested(root)
        or _campaign_stopped(root, job)
        or job.get("protocol_veto")
        or review_state.disposition(root, 10)
    ):
        return ""
    repairs = job.get("campaign_repairs") or []
    if not repairs or repairs[-1] != read_json(root / "repair_context.json"):
        return ""
    receipt = repairs[-1]
    if (not receipt.get("tower_checkpoint")
            or not re.fullmatch(r"recovery_history/\d{8}-\d{6}-\d{6}", str(receipt.get("archive")))):
        return ""
    checkpoint, _ = failed_snapshot(root, state)
    decision = {k: v for k, v in receipt.items() if k not in ("archive", "phase")}
    history = root / receipt["archive"]
    if (history.parent.is_symlink() or history.is_symlink() or not verified_diagnosis(root, decision, checkpoint)
            or not verify_failure(root, history, checkpoint)):
        return ""
    return decision["input_hash"]
