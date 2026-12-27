"""Process-loss tests for the handoff between terminal evidence and the next queue entry."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import campaign, jobs, requeue
from tests.test_worker_durability import PowerLoss, failed_run


def failed(root):
    original = failed_run(root, stage=10, from_stage=9, attempts=2)
    write_json(root / "stage-10/decision.json", {"run_id": root.name, "status": "failed"})
    write_json(root / "stage-10/experiment/output.json", {"score": -17})
    write_json(root / "checkpoint.json", {"run_id": root.name, "last_completed_stage": 9})
    return original


DECISION = {
    "input_hash": "fixture",
    "stage": 10,
    "action": "repair",
    "cause": "syntax",
    "correction": "correct syntax",
    "verification": "compile",
}


def interrupt(root, monkeypatch, at):
    original = failed(root)
    rename = Path.rename
    save = jobs._write
    record = requeue.write_json

    def move(path, target):
        result = rename(path, target)
        if path.name == at:
            raise PowerLoss()
        return result

    def store(folder, job):
        save(folder, job)
        if (at == "marker" and requeue.PENDING in job) or (at == "queued" and job.get("state") == "queued"):
            raise PowerLoss()

    def log(path, data):
        record(path, data)
        if path.name == at:
            raise PowerLoss()

    with monkeypatch.context() as m:
        m.setattr(Path, "rename", move)
        m.setattr(jobs, "_write", store)
        m.setattr(requeue, "write_json", log)
        with pytest.raises(PowerLoss):
            campaign.recover(root, original, DECISION)
    return original


@pytest.mark.parametrize(
    "at", ["marker", "stage-10", "pipeline_summary.json", "repair_context.json", "queued"]
)
def test_project_watch_finishes_same_repair_after_any_handoff_cut(tmp_path, monkeypatch, at):
    root = tmp_path
    original = interrupt(root, monkeypatch, at)
    monkeypatch.setattr(campaign, "diagnose", lambda **kw: pytest.fail("second review"))
    runs = []

    def tick(*a):
        assert jobs.read_job(root)["state"] == "queued"
        runs.append("queued")
        jobs.update_job(root, state="completed")

    monkeypatch.setattr(campaign, "time", SimpleNamespace(sleep=tick))
    assert campaign.watch(root) == (root, "completed")
    current = jobs.read_job(root)
    assert runs == ["queued"] and current["attempts"] == 2
    assert requeue.PENDING not in current and len(current["campaign_repairs"]) == 1
    (archive,) = (root / "recovery_history").iterdir()
    assert root / current["campaign_repairs"][0]["archive"] == archive
    assert read_json(archive / "job.json") == original
    assert read_json(archive / "stage-10/experiment/output.json") == {"score": -17}
    assert read_json(archive / "pipeline_summary.json")["final_stage"] == 10
    assert read_json(archive / "checkpoint.json") == {"run_id": root.name, "last_completed_stage": 9}
    assert read_json(root / "repair_context.json") == current["campaign_repairs"][0]
    assert not (root / "stage-10").exists()


@pytest.mark.parametrize(
    "change", ["intent", "job", "summary", "stop", "cancel", "archived_stop", "existing"]
)
def test_corrupt_or_revoked_intent_never_requeues(tmp_path, monkeypatch, change):
    interrupt(tmp_path, monkeypatch, "marker")
    (archive,) = (tmp_path / "recovery_history").iterdir()
    if change == "intent":
        write_json(archive / "intent.json", {"action": "account_restored_at"})
    if change == "job":
        jobs.update_job(tmp_path, attempts=1)
    if change == "summary":
        write_json(tmp_path / "pipeline_summary.json", {"final_stage": 15})
    if change == "stop":
        write_json(tmp_path / "scientific_stop.json", {"reason": "negative"})
    if change == "cancel":
        jobs.request_cancel(tmp_path)
    if change == "archived_stop":
        write_json(archive / "stage-16/protocol_check.json", {"verdict": "stop"})
    if change == "existing":
        write_json(archive / "stage-10/decision.json", {"status": "done"})
    if change in ("cancel", "stop", "archived_stop"):
        assert not requeue.resume(tmp_path, jobs.read_job(tmp_path))
    else:
        with pytest.raises(ValueError):
            requeue.resume(tmp_path, jobs.read_job(tmp_path))
    assert jobs.read_job(tmp_path)["state"] == "failed"
    assert read_json(tmp_path / "stage-10/experiment/output.json") == {"score": -17}


@pytest.mark.parametrize("action", ["account_restored_at", "response_review", "processing_checked"])
def test_other_authorizations_survive_loss_after_archival(tmp_path, monkeypatch, action):
    original = failed_run(tmp_path, stage=16, from_stage=16)
    actual = jobs.archive_resume_outputs

    def cut(*a, **kw):
        actual(*a, **kw)
        raise PowerLoss()

    with monkeypatch.context() as m:
        m.setattr(jobs, "archive_resume_outputs", cut)
        with pytest.raises(PowerLoss), jobs._locked(tmp_path):
            requeue.begin(tmp_path, original, 16, action=action, value="original-approval")
    assert requeue.resume(tmp_path, jobs.read_job(tmp_path))
    assert jobs.read_job(tmp_path)[action] == "original-approval"
    assert not jobs.read_job(tmp_path).get("campaign_repairs")


def test_only_matching_preparation_trace_is_available_to_diagnosis(tmp_path):
    from researchclaw.pipeline.execution_contract import digest
    from researchclaw.worker.implementation_recovery import preparation_error

    job = failed(tmp_path)
    script = tmp_path / "prep/workspace/prepare.py"
    script.parent.mkdir(parents=True)
    script.write_text("raise RuntimeError('mismatch')")
    write_json(tmp_path / "prep/record.json", {"key": "input-key", "ok": False})
    file = tmp_path / "prep/attempt.json"
    attempt = {
        "key": "old-key",
        "errors": ["mismatch"],
        "prepare_script_sha256": digest(script.read_text()),
        "output_tail": "mismatch\npassword=mock_long_credential",
    }
    write_json(file, attempt)
    assert not preparation_error(tmp_path)
    write_json(file, {**attempt, "key": "input-key"})
    evidence = campaign.failure_material(tmp_path, job)["evidence"]
    assert "mismatch" in evidence["output_tail"] and "mock_long_credential" not in evidence["output_tail"]
    assert campaign.recover(tmp_path, job, DECISION)
    (archive,) = (tmp_path / "recovery_history").iterdir()
    script.write_text("pass")
    assert not preparation_error(tmp_path)
    assert "mismatch" in read_json(archive / "preparation_error.json")["script"]
