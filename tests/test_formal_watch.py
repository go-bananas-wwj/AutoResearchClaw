"""The fake daemon only accepts inspect and explicit, ID-bound termination requests."""

from __future__ import annotations

import fcntl
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from researchclaw.experiment import formal
from researchclaw.research_loop.common import write_json
from researchclaw.worker import jobs, supervisor


@pytest.fixture
def orphan(tmp_path, monkeypatch):
    root = tmp_path / "rc-20260101-010000-aaaaaa"
    peer = tmp_path / "rc-20260101-010001-bbbbbb"
    key = "aaaaaa-n7"
    work = root / ".formal_runs"
    staging = work / key
    staging.mkdir(parents=True)
    path = work / f"{key}.state.json"
    binding = "a" * 64
    state = {"phase": "started", "started_at": time.time(), "timeout_sec": 120, "binding": binding,
             "id": "b" * 64, "name": f"rc-formal-{key}-{binding[:16]}", "prepared": {"main.py": "original"}}
    formal._save(path, state)
    write_json(root / "stage-10/execution_acceptance.json", {"ok": True, "node": "n7"})
    write_json(root / "checkpoint.json", {"last_completed_stage": 11})
    write_json(root / "stage-12/partial.json", {"preserve": True})
    jobs.write_job(root, {"state": "running", "run_id": root.name, "materialized": True, "from_stage": 10})
    jobs.write_job(peer, {"state": "queued", "run_id": peer.name, "from_stage": 9, "queued_at": jobs.now()})
    fake = SimpleNamespace(root=root, peer=peer, path=path, state=state, key=key, work=work,
                           cid=state["id"], status="running", label=binding, mount=str(staging),
                           name=state["name"], calls=[], launched=[], confirm=True)

    def command(cmd, **kwargs):
        fake.calls.append(cmd)
        if cmd[:3] == ["docker", "container", "inspect"]:
            if fake.status == "unknown":
                raise subprocess.TimeoutExpired(cmd, 10)
            if fake.status == "absent":
                return subprocess.CompletedProcess(cmd, 1, "", "Error: No such container: " + cmd[-1])
            row = f"{fake.cid} {fake.status} /{fake.name} {fake.label} {fake.mount}\n"
            return subprocess.CompletedProcess(cmd, 0, row, "")
        assert cmd in (["docker", "kill", state["id"]], ["docker", "rm", state["id"]])
        assert formal._load(path)["termination"] in ("cancel", "timeout")
        if fake.confirm:
            fake.status = "exited" if cmd[1] == "kill" else "absent"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def spawn(directory):
        fake.launched.append(directory)
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(formal, "_command", command)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("no external process allowed"))
    fake.supervisor = supervisor.Supervisor(tmp_path, spawn=spawn, backoff_base_sec=0)
    return fake


@pytest.mark.parametrize("stage", [12, 13, 16])
def test_live_orphan_transfers_its_slot_only_to_the_same_node(orphan, stage):
    f = orphan
    if stage != 12:
        write_json(f.root / "checkpoint.json", {"last_completed_stage": stage - 1})
        loop = f.root / "research_loop"
        write_json(loop / "state.json", {"round": 2})
        directory = loop / "rounds/round-02"
        write_json(directory / "round.json", {"pending_formal": {"node": "n7"}})
        write_json(directory / "execution_acceptance.json", {"ok": True, "node": "n7"})
    f.supervisor.backoff_base_sec = 300
    f.supervisor.scan_once()
    assert not f.launched and jobs.read_job(f.root)["from_stage"] == stage
    f.supervisor.scan_once()
    assert not f.launched
    jobs.update_job(f.root, not_before=jobs.now())
    f.supervisor.scan_once()
    assert f.launched == [f.root] and jobs.read_job(f.peer)["state"] == "queued"
    assert formal._load(f.path) == f.state
    assert all(call[1] == "container" and call[-1] == f.cid for call in f.calls)


def test_an_unrelated_stage_cannot_use_the_live_slot(orphan):
    f = orphan
    write_json(f.root / "stage-10/execution_acceptance.json", {"ok": True, "node": "n8"})
    f.supervisor.scan_once()
    assert not f.launched and not (f.root / "recovery_history").exists()
    f.supervisor.max_concurrent = 2
    f.supervisor.scan_once()
    assert f.launched == [f.peer]


@pytest.mark.parametrize("initial", ["stopping", "running", "stopped"])
def test_cancel_waits_for_exit_and_keeps_the_signed_evidence(orphan, initial):
    f = orphan
    jobs.request_cancel(f.root)
    jobs.update_job(f.root, state=initial)
    f.confirm = False
    f.supervisor.scan_once()
    assert not f.launched and jobs.cancel_requested(f.root)
    assert jobs.read_job(f.root)["state"] == "stopping"
    assert formal._load(f.path) == {**f.state, "termination": "cancel"}
    assert f.calls[1] == ["docker", "kill", f.cid] and f.calls[2][-1] == f.cid
    f.status = "exited"
    f.supervisor.scan_once()
    assert f.launched == [f.peer] and jobs.read_job(f.root)["state"] == "stopped"
    assert not jobs.cancel_requested(f.root)
    assert f.path.is_file() and (f.root / "stage-12/partial.json").is_file()
    assert not (f.root / "recovery_history").exists()


@pytest.mark.parametrize("fault", ["label", "name", "cid", "mount", "run_id", "digest", "unknown", "absent", "lock"])
def test_ambiguous_container_is_neither_killed_nor_assumed_gone(orphan, fault):
    f = orphan
    jobs.request_cancel(f.root)
    if fault in ("label", "name", "cid", "mount"):
        setattr(f, fault, "c" * 64)
    elif fault == "run_id":
        jobs.update_job(f.root, run_id=f.peer.name)
    elif fault == "digest":
        f.path.write_text(json.dumps({"record": f.state, "digest": "broken"}))
    elif fault in ("unknown", "absent"):
        f.status = fault
    before = f.path.read_bytes()
    with (f.work / f"{f.key}.lock").open("a") as handle:
        if fault == "lock":
            fcntl.flock(handle, fcntl.LOCK_EX)
        f.supervisor.scan_once()
    assert not f.launched and jobs.cancel_requested(f.root)
    assert all(cmd[1] == "container" for cmd in f.calls)
    assert f.path.read_bytes() == before and not (f.root / "recovery_history").exists()


@pytest.mark.parametrize("phase", ["creating", "preparing"])
def test_before_create_with_confirmed_absence_can_resume(orphan, phase):
    f = orphan
    pending = {**f.state, "phase": phase}
    del pending["id"], pending["started_at"]
    formal._save(f.path, pending)
    f.status = "absent"
    f.supervisor.backoff_base_sec = 300
    f.supervisor.scan_once()
    assert f.launched == [f.peer] and jobs.read_job(f.root)["from_stage"] == 12
    assert f.calls[0][-1] == pending["name"] and formal._load(f.path) == pending


def test_completed_receipt_survives_worker_loss_after_docker_cleanup(orphan):
    f = orphan
    f.status = "absent"
    formal._save(f.work / f"{f.key}.finished.json", {**f.state, "returncode": 0})
    f.supervisor.backoff_base_sec = 300
    f.supervisor.scan_once()
    assert f.launched == [f.peer] and jobs.read_job(f.root)["from_stage"] == 12
    assert formal._load(f.path) == f.state


def test_expired_orphan_without_a_remaining_resume_budget_is_reaped_by_id(orphan):
    f = orphan
    f.supervisor.max_auto_resumes = 0
    f.supervisor.scan_once()
    assert not f.launched and jobs.read_job(f.root)["state"] == "interrupted"
    formal._save(f.path, {**f.state, "started_at": time.time() - 150})
    f.supervisor.scan_once()
    assert f.launched == [f.peer] and formal._load(f.path)["termination"] == "timeout"
    assert f.calls[-2] == ["docker", "kill", f.cid]
    assert f.path.is_file() and not (f.root / "recovery_history").exists()


def test_surviving_child_controls_its_own_container(orphan):
    f = orphan
    jobs.request_cancel(f.root)
    with supervisor._execution_lease(f.root):
        f.supervisor.scan_once()
    assert not f.calls and not f.launched and jobs.cancel_requested(f.root)


def test_cancel_during_resume_backoff_survives_another_supervisor_restart(orphan):
    f = orphan
    f.supervisor.backoff_base_sec = 300
    f.supervisor.scan_once()
    assert jobs.read_job(f.root)["state"] == "queued"
    jobs.request_cancel(f.root)
    jobs.update_job(f.root, state="stopped")
    f.status = "unknown"
    f.supervisor.scan_once()
    assert jobs.read_job(f.root)["state"] == "stopping" and not f.launched
    f.status = "running"
    replacement = supervisor.Supervisor(f.root.parent, spawn=f.supervisor.spawn)
    replacement.scan_once()
    assert f.launched == [f.peer] and jobs.read_job(f.root)["state"] == "stopped"
    assert formal._load(f.path)["termination"] == "cancel" and f.status == "exited"


def test_cancel_after_start_intent_never_force_removes_a_running_container(orphan):
    f = orphan
    f.status = "created"
    formal._save(f.path, {**f.state, "phase": "starting"})
    jobs.request_cancel(f.root)
    f.supervisor.scan_once()
    assert f.calls[1] == ["docker", "rm", f.cid] and f.status == "absent"
    assert f.launched == [f.peer] and jobs.read_job(f.root)["state"] == "stopped"
    assert formal._load(f.path)["termination"] == "cancel"
    assert not supervisor.formal_watch.reservations(f.root, jobs.read_job(f.root))


def test_user_cancel_removing_an_unstarted_container_leaves_no_phantom_slot(orphan):
    f = orphan
    f.status = "absent"
    formal._save(f.path, {**f.state, "phase": "created"})
    jobs.request_cancel(f.root)
    f.supervisor.scan_once()
    assert f.launched == [f.peer] and jobs.read_job(f.root)["state"] == "stopped"
    assert all(cmd[1] == "container" for cmd in f.calls)


def test_two_inherited_slots_cannot_be_used_by_a_third_project(orphan):
    f = orphan
    f.supervisor.max_concurrent = 2
    other = f.root.parent / "rc-20260101-010002-cccccc"
    jobs.write_job(other, {"run_id": other.name, "state": "running"})
    with supervisor._execution_lease(other):
        f.supervisor.scan_once()
    assert f.launched == [f.root] and jobs.read_job(f.peer)["state"] == "queued"


@pytest.mark.parametrize("link", ["staging", "temporary", "lock"])
def test_orphan_reconciliation_cannot_follow_a_cross_project_link(orphan, link):
    f = orphan
    jobs.request_cancel(f.root)
    peer_record = f.peer / "job.json"
    original = peer_record.read_bytes()
    if link == "staging":
        staging = f.work / f.key
        staging.rmdir()
        staging.symlink_to(f.peer, target_is_directory=True)
    elif link == "temporary":
        f.path.with_suffix(".json.tmp").symlink_to(peer_record)
    else:
        (f.work / f"{f.key}.lock").symlink_to(peer_record)
    f.supervisor.scan_once()
    assert not f.calls and not f.launched and jobs.cancel_requested(f.root)
    assert peer_record.read_bytes() == original and formal._load(f.path) == f.state
