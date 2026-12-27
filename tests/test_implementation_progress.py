"""Automatic controllers and Web clients share one current and public stage-10 view."""

import json
import pytest
import yaml

from researchclaw.autopaper import list_campaigns
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline.tower import implementation_key
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.server.routes.ideation import _campaign_view
from researchclaw.worker import campaign_supervisor as cs, jobs

RID = "rc-20261226-000000-ffffff"


@pytest.fixture
def project(tmp_path):
    campaign = cs.submit(tmp_path, "test.yaml", "domain agnostic", delegated=True)
    direction = cs.path_for(tmp_path, campaign["campaign_id"])
    jobs.update_job(direction, state="running", run_id=RID)
    root = tmp_path / RID
    jobs.write_job(
        root,
        {
            "run_id": RID,
            "campaign_id": direction.name,
            "paper_campaign": True,
            "from_stage": 9,
            "state": "running",
        },
    )
    write_json(root / "heartbeat.json", {"last_stage": 10, "run_id": RID})
    write_json(root / "checkpoint.json", {"last_completed_stage": 9, "run_id": RID})
    plan = {"method_requirements": [{"id": "stageA"}, {"id": "stageB"}]}
    spec = {**plan, "hashes": {"plan": fingerprint(plan)}}
    write_json(root / "stage-09/experiment_spec.json", spec)
    write_json(root / "stage-09/exp_plan.yaml", plan)
    card = {"files": [{"dataset_id": "sample", "path": "/private/file", "arrays": []}]}
    write_json(root / "prep/record.json", {"ok": True, "card_sha256": fingerprint(card), "files": 1})
    write_json(root / "prep/dataset_card.json", card)
    state = {
        "key": implementation_key({**spec, "prepared_data": card}, yaml.safe_dump(plan, allow_unicode=True)),
        "missions": [
            {"id": name, "kind": kind, "status": status, "feedback": ["private error"]}
            for name, kind, status in [
                ("layout", "layout", "merged"),
                ("stageA", "req", "merged"),
                ("stageB", "req", "running"),
                ("wire", "wire", "planned"),
            ]
        ],
    }
    write_json(root / ".tower/missions.json", state)
    return root, direction


def test_progress_follows_reopen_without_leaking_reviewer_text_or_inventing_pass(project):
    root, owner = project
    path = root / ".tower/missions.json"
    state = read_json(path)

    def visible(phase, merged, active, repairs):
        write_json(path, state)
        expected = {
            "methods": 2,
            "merged": merged,
            "active_tasks": active,
            "phase": phase,
            "integration_repairs": repairs,
        }
        public = _campaign_view(root.parent, owner.name)
        assert public["implementation"] == cs.status(owner)["implementation"] == expected
        assert "private" not in json.dumps(public)
        assert list_campaigns(root.parent)[0]["implementation"] == expected
        assert public["state"] == "running" and public["last_completed_stage"] == 9

    visible("methods", 1, 1, 0)
    state["missions"][2]["status"] = "merged"
    visible("integration", 2, 0, 0)
    state["missions"][3]["status"] = "merged"
    visible("validation", 2, 0, 0)
    state["missions"][2]["status"] = "running"
    visible("repair", 1, 1, 0)
    state["missions"][2]["status"] = "merged"
    state["missions"].append({"id": "repair-1", "kind": "repair", "status": "running"})
    visible("repair", 2, 1, 1)
    state["missions"][-1]["status"] = "failed"
    visible("failure", 2, 0, 1)


@pytest.mark.parametrize(
    "fault",
    [
        "key",
        "stale",
        "card",
        "spec",
        "duplicate",
        "gone",
        "link",
        "names",
        "project",
        "wrong_heartbeat",
        "complete",
    ],
)
def test_progress_rejects_other_attempts_and_invalid_snapshots(project, fault):
    root, owner = project
    path = root / ".tower/missions.json"
    assert cs.status(owner).get("implementation")
    state = read_json(path)
    if fault == "key":
        state["key"] = "old"
    if fault == "stale":
        write_json(root / "stage-09/exp_plan.yaml", {"method_requirements": [{"id": "other"}]})
    if fault == "card":
        write_json(root / "prep/dataset_card.json", {"files": []})
    if fault == "spec":
        write_json(root / "stage-09/experiment_spec.json", {})
    if fault == "duplicate":
        state["missions"].append(state["missions"][1])
    if fault == "names":
        state["missions"][1]["id"] = "unrelated"
    if fault == "project":
        jobs.update_job(root, state="queued")
    if fault == "wrong_heartbeat":
        write_json(root / "heartbeat.json", {"last_stage": 10, "run_id": "other"})
    if fault == "complete":
        write_json(root / "checkpoint.json", {"run_id": RID, "last_completed_stage": 10})
    write_json(path, state)
    if fault == "gone":
        path.unlink()
    if fault == "link":
        other = path.with_name("other.json")
        path.rename(other)
        path.symlink_to(other)
    assert "implementation" not in cs.status(owner)
    assert _campaign_view(root.parent, owner.name)["state"] == "running"
