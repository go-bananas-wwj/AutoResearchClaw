"""Recover a delegated job interrupted by an exhausted account, without model calls or retries."""
from __future__ import annotations

import os
from pathlib import Path

import requests

from researchclaw.pipeline.result_checks import scientific_stop
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs, review_state


def balance_available(config) -> bool:
    """Use only the configured first-party key, never log a response or follow redirects."""
    llm = config.llm
    if (llm.base_url.rstrip("/") not in {"https://api.deepseek.com/v1", "https://api.deepseek.com"}
            or llm.primary_model != "deepseek-flash" or llm.fallback_models):
        return False
    key = llm.api_key or os.environ.get(llm.api_key_env, "")
    if not key:
        return False
    try:
        response = requests.get("https://api.deepseek.com/user/balance", timeout=15,
                                allow_redirects=False, headers={"Authorization": f"Bearer {key}"})
        return response.status_code == 200 and response.json().get("is_available") is True
    except (requests.RequestException, AttributeError, ValueError):
        return False


def account_failure(job):
    return job.get("state") == "failed" and "HTTP 402" in str(job.get("reason", ""))


def resume_if_available(root: Path, job: dict, config) -> bool:
    """Restore the interrupted stage only. Never count account failures as scientific feedback."""
    if (not account_failure(job) or not job.get("paper_campaign") or not job.get("auto_approve")
            or not job.get("materialized") or not job.get("idempotency_key") or job.get("protocol_veto")
            or job.get("to_stage") or job.get("account_restored_at") or jobs.cancel_requested(root)
            or scientific_stop(root)):
        return False
    summary = read_json(root / "pipeline_summary.json", {})
    if not review_state.current_failure(root, job, summary):
        return False
    stage = summary.get("final_stage")
    if review_state.disposition(root,stage) not in ("","diagnostic_repair") or not balance_available(config):
        return False
    with jobs._locked(root):
        summary = read_json(root / "pipeline_summary.json", {})
        stage = summary.get("final_stage")
        if (jobs.read_job(root) != job or jobs.cancel_requested(root) or scientific_stop(root)
                or review_state.disposition(root,stage) not in ("","diagnostic_repair")
                or not review_state.current_failure(root, job, summary) or summary.get("final_status") != "failed"
                or type(stage) is not int or not 9 <= stage <= 23):
            return False
        history = jobs.archive_resume_outputs(root, stage)
        write_json(history / "job.json", job)
        updated = {key: val for key, val in job.items() if key not in
                   ("reason", "started_at", "finished_at", "stages_done", "stages_failed", "not_before")}
        # Commit the spent recovery with the queue entry. A watcher that dies
        # before saving its own counters must never grant a second recovery.
        jobs._write(root, {**updated, "state": "queued", "from_stage": stage, "pid": None,
                           "account_restored_at": jobs.now(),
                           "updated_at": jobs.now(), "queued_at": jobs.now()})
    jobs.append_event(root, "account_restored", stage=stage, history=str(history.relative_to(root)))
    return True
