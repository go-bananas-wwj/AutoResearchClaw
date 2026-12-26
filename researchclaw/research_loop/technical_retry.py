"""Resume a failed implementation inside its existing round, without creating new trials."""
from __future__ import annotations

import shutil
from pathlib import Path

from researchclaw.research_loop.common import loop_dir, read_json, round_dir, save_state, state, write_json
from researchclaw.worker.jobs import read_job


def resume_failed_round(run_dir: Path, tree, limit: int) -> bool:
    job = read_job(run_dir) or {}
    repairs = job.get("campaign_repairs") or []
    if not (job.get("paper_campaign") and job.get("auto_approve") and repairs):
        return False
    decision = repairs[-1]
    if decision.get("stage") != 13 or decision.get("action") != "repair":
        return False
    history = (run_dir / decision["archive"]).resolve()
    if history.parent != (run_dir / "recovery_history").resolve() or not history.is_dir():
        return False
    current = state(run_dir)
    n = current.get("round")
    if type(n) is not int or not 1 <= n <= limit:
        return False
    folder = round_dir(run_dir, n)
    backup = history / "failed_round"
    marker = read_json(history / "technical_retry.json")
    if marker:
        if marker["round"] != n:
            return False
        if current.get("technical_retry") == decision["input_hash"]:
            return current["status"] == "running"
    else:
        meta = read_json(folder / "round.json", {})
        outcome = meta.get("outcome") or {}
        if (not outcome.get("failure") or outcome.get("stage") not in ("implement", "gate", "formal")
                or not (folder / "plan.json").is_file() or current.get("status") == "rejected"):
            return False
        # A successful or adverse scientific result can never be discarded to
        # obtain a better score. Here there is no accepted observation to replace.
        if outcome.get("metrics") or (outcome.get("node") and
                (tree.node(outcome["node"]) or {}).get("gates", {}).get("formal", {}).get("ok")):
            return False
        nodes = [item for item in tree.nodes() if item["action"] == f"round-{n}" and item["stage"] == 13]
        base = nodes[-1] if nodes else tree.node(meta.get("base"))
        if not base:
            return False
        marker = {"round": n, "base": base["id"], "review": decision["input_hash"],
                  "failure": str(outcome["failure"])[:8000]}
        write_json(history / "technical_retry.json", marker)
    if not backup.exists():
        folder.rename(backup)
        folder.mkdir()
    for name in ("plan.json", "plan.md", "advisor_note*.md"):
        for src in backup.glob(name):
            shutil.copy2(src, folder / src.name)
    for path in (loop_dir(run_dir) / "results.tsv", loop_dir(run_dir) / "state.json"):
        if path.is_file() and not (history / path.name).exists():
            shutil.copy2(path, history / path.name)
    write_json(folder / "round.json", {"base": marker["base"], "technical_retry": marker})
    save_state(run_dir, status="running", round=n, technical_retry=decision["input_hash"])
    return True
