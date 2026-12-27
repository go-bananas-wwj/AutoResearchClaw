"""Frozen, read-only prerequisites for first-stage data screening. No scientific project is used."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace

import pytest
import yaml

from researchclaw.ideation import availability, campaign as selection, redirect
from researchclaw.ideation.service import IdeationService
from researchclaw.ideation.store import SessionStore, fingerprint
from researchclaw.pipeline import execution_contract as ec, experiment_prep as prep
from researchclaw.pipeline.experiment_spec import build_spec, manifest_summary
from researchclaw.pipeline.result_checks import VERSION
from researchclaw.research_loop import readiness as ready, diagnostic as diag, preflight as pf
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import campaign, jobs, review_state, campaign_supervisor as cs, execution
from tests.test_replication_preflight import _fixture, _CODE, _RULES
from tests.test_research_diagnostic import _image

TIMING = {"stop_rule": {"when": "before", "reason": "Count distinct records before building any model."}}


def case(tmp, monkeypatch, *, passed=False, docker=False, schedule=TIMING, freeze=True):
    # Reuse the small data and isolated audit environment from the replication tests.
    p = _fixture(tmp, monkeypatch, passed=passed, docker=docker)
    root = p.root
    (root / "replication.json").unlink()
    owner = cs.submit(root.parent, "fixture.yaml", "fixture direction", delegated=True)
    p.directory = cs.path_for(root.parent, owner["campaign_id"])
    jobs.update_job(p.directory, phase="pipeline", state="running", root_run_id=root.name, run_id=root.name)
    sid = owner["session_id"]
    job = jobs.write_job(
        root,
        {
            "state": "failed",
            "paper_campaign": True,
            "auto_approve": True,
            "run_id": root.name,
            "materialized": True,
            "from_stage": 9,
            "config_path": "fixture.yaml",
            "idempotency_key": f"{sid}:1:r1-c1",
            "campaign_id": owner["campaign_id"],
            "finished_at": "2026-01-02",
            "reason": "pre-implementation inputs insufficient",
        },
    )
    write_json(
        root / "pipeline_summary.json", {"run_id": root.name, "final_status": "failed", "final_stage": 10}
    )
    write_json(root / "checkpoint.json", {"run_id": root.name, "last_completed_stage": 9})
    write_json(
        p.directory / "watch.json",
        {"root_run_id": root.name, "run_id": root.name, "max_redesigns": 1, "restored": [], "redesigns": []},
    )
    folder = root / "stage-09"
    plan = yaml.safe_load((folder / "exp_plan.yaml").read_text())
    plan.update(
        protocol_actions={
            "stop_rule": {
                "procedure": "Count every unique entry.",
                "reject_if": _RULES["enough"]["quote"],
                "result_key": "checks/independence",
            }
        },
        result_contract=VERSION,
        benchmark_protocol={"scope": "all provided inputs"},
        protocol_review={"verdict": "proceed", "stop_rule": _RULES["enough"]["quote"], "issues": []},
    )
    write_json(
        folder / "data_plan.json",
        {
            "review_scope": "acquisition_v3",
            "benchmark_protocol": plan["benchmark_protocol"],
            "protocol_review": plan["protocol_review"],
        },
    )
    text = yaml.safe_dump(plan, allow_unicode=True)
    (folder / "exp_plan.yaml").write_text(text)
    source = ec.confirmed_method(root, plan)
    assert ready.requested(root, source)
    raw = Path(plan["execution"]["datasets"][0]["path"])
    spec = build_spec(
        plan, source, {"real_data": [manifest_summary(raw)]}, metric_key="score", metric_direction="minimize"
    )
    write_json(folder / "experiment_spec.json", spec)
    write_json(
        root / "prep/record.json",
        {
            "ok": True,
            "key": prep._input_key(spec, text),
            "files": 1,
            "card_sha256": fingerprint(read_json(root / "prep/dataset_card.json")),
        },
    )
    path = folder / "execution_coverage_0.json"

    def classify(llm, system, payload, *args):
        assert ready.CLASSIFY in system and json.loads(payload)["classify_prerequisites"]
        return SimpleNamespace(content=json.dumps({"ok": True, "issues": [], "prerequisites": schedule}))

    with monkeypatch.context() as m:
        m.setattr(ec, "_plan_chat", classify)
        assert (
            ec._review_coverage(
                object(), "deepseek-flash", {"plan": plan, "classify_prerequisites": True}, path, {}
            )
            == []
        )
    write_json(
        folder / "execution_contract.json",
        {
            "source_hash": fingerprint(source),
            "plan_hash": fingerprint(plan),
            "readiness": ready.schedule_receipt(path, plan),
        },
    )
    if freeze:
        ready.freeze(root, ready.schedule_receipt(path, plan), plan)
    p.issued = []

    def ask(client, system, payload, **kw):
        p.issued.append((client, system))
        if system == ready.AUTHOR + pf._AUDIT_BODY:
            assert client is p.author and payload["parent_audit"] is None
            return {"code": _CODE, "rules": {"stop_rule#1": _RULES["enough"]}}
        assert client is not p.author and ready.REVIEW in system
        result = {
            "ok": True,
            "audit_only": True,
            "no_training": True,
            "no_effect_metrics": True,
            "frozen_rules": True,
            "counts_grounded": True,
            "rules_checked": ["stop_rule#1"],
            "scope_unchanged": True,
            "thresholds_unchanged": True,
            "adaptation_only": True,
            "assessment": "verified original input counts",
            "plan_quote": "Count every unique entry.",
            "code_quote": "def audit():",
        }
        if system == diag._PRE + ready.REVIEW:
            return {**result, "forbidden_calls": []}
        assert system == diag._POST + ready.REVIEW
        ok = payload["output"]["summary"]["gates_passed"]
        return {
            **result,
            "stop_checked": True,
            "verdict": "proceed" if ok else "stop",
            "output_quote": '"gates_passed": ' + str(ok).lower(),
        }

    monkeypatch.setattr(diag, "ask_json", ask)
    p.area = root / ready.AREA
    p.plan, p.job, p.sid = plan, job, sid
    p.run = lambda: ready.ensure(root, p.config, p.author, plan)
    p.diagnose = lambda: campaign.diagnose(run_dir=root, job=job, client_factory=object)

    def diagnose(_, system, payload, **kw):
        assert payload["input_refusal"]["scope"] == ready.PROFILE
        return {
            "action": "redesign",
            "cause": "fixed criterion failed",
            "correction": "select an identifiable alternative",
            "verification": "fresh approval",
            "evidence": _RULES["enough"]["quote"],
        }

    monkeypatch.setattr(campaign, "ask_json", diagnose)
    return p


@pytest.mark.parametrize("passed", [True, False])
def test_preimplementation_screen_reads_all_without_training_or_retry(tmp_path, monkeypatch, passed):
    p = case(tmp_path, monkeypatch, passed=passed)
    item = p.run()
    assert item["ok"] is passed and item["summary"]["model_trained"] is False
    assert item["summary"]["primary_metric_computed"] is False
    assert p.run() == item and len(p.issued) == 3 and len({id(client) for client, _ in p.issued}) == 3
    assert p.sandbox.call_count == 1
    assert not (p.root / "experiment_tree").exists() and not (p.root / "scientific_stop.json").exists()
    assert ready.verify(p.root) == item
    if passed:
        assert ready.binding(p.root, p.plan) == fingerprint(item)
        assert not ready.refusal(p.root, p.job)
    else:
        with pytest.raises(ValueError):
            ready.binding(p.root, p.plan)
        assert not campaign.repair_available(p.root, [], 10)
        decision = p.diagnose()
        assert ready.approved_redirect(p.root, p.job, decision)
        assert review_state.disposition(p.root, 12) == "awaiting_new_evidence"


@pytest.mark.parametrize("passed", [True, False])
def test_docker_preimplementation_gate_without_full_model(monkeypatch, passed):
    _image()
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".readiness-test-") as tmp:
        p = case(Path(tmp), monkeypatch, passed=passed, docker=True)
        result = p.run()
        assert result["ok"] is passed
        assert result["summary"]["counts"]["total"] == len(p.ids)
        assert ready.verify(p.root) == result and len(p.issued) == 3
        assert not (p.root / ".formal_runs").exists()


def test_approved_later_checks_do_not_trigger_a_data_only_benchmark(tmp_path, monkeypatch):
    p = case(
        tmp_path, monkeypatch, schedule={"stop_rule": {"when": "later", "reason": "requires a fitted model"}}
    )
    assert p.run() is None and not p.issued and not p.sandbox.called
    assert ready.binding(p.root, p.plan)
    assert not ready.refusal(p.root, p.job)


@pytest.mark.parametrize(
    "fault",
    [
        "scientific_stop",
        "stopped",
        "trial",
        "old_trial",
        "experiment",
        "replication",
        "other",
        "owner",
        "approval",
        "edited",
        "unmeasured",
    ],
)
def test_no_redirect_after_seeing_outcomes_or_losing_authority(tmp_path, monkeypatch, fault):
    p = case(tmp_path, monkeypatch)
    p.run()
    decision = p.diagnose()
    if fault == "stopped":
        jobs.request_cancel(p.root)
    elif fault == "trial":
        (p.root / ".validation_trials").mkdir()
    elif fault == "old_trial":
        (p.root / "recovery_history/old/stage-10/experiment").mkdir(parents=True)
    elif fault == "experiment":
        (p.root / "experiment_tree").mkdir()
    elif fault == "other":
        decision = {**decision, "input_hash": "0" * 64}
    elif fault == "owner":
        jobs.update_job(p.directory, state="failed")
    elif fault == "approval":
        (p.area / "attempt-01/review.json").write_text("{}")
    elif fault == "edited":
        (p.root / "stage-09/exp_plan.yaml").write_text("changed: true")
    elif fault == "unmeasured":
        (p.area / "receipt.json").unlink()
    else:
        write_json(p.root / (fault + ".json"), {"reason": "stop"})
    try:
        authorized = ready.approved_redirect(p.root, p.job, decision)
    except (ValueError, KeyError):
        authorized = False
    assert not authorized
    assert not (p.root / "protocol_redirect.json").exists()


def test_lost_measurement_cannot_be_retried_for_a_different_precondition(tmp_path, monkeypatch):
    p = case(tmp_path, monkeypatch)

    class Gone(BaseException):
        pass

    p.sandbox.side_effect = Gone()
    with pytest.raises(Gone):
        p.run()
    with pytest.raises(ValueError, match="回执丢失"):
        p.run()
    assert p.sandbox.call_count == 1
    assert not ready.refusal(p.root, p.job)


def test_coverage_classification_and_rules_cannot_add_or_remove_conditions():
    plan = {"protocol_actions": {"a": {}, "b": {}}}
    with pytest.raises(ValueError):
        ready.validate_schedule({"a": {"when": "before", "reason": "test"}}, plan)
    for key in ("wrong", "a"):
        with pytest.raises(ValueError):
            ready.check_action_rules({key: _RULES["enough"]}, {"a": {"procedure": "unrelated text"}})
    with pytest.raises(ValueError):
        ready.check_action_rules(
            {"a": _RULES["enough"]}, {"a": {"procedure": _RULES["enough"]["quote"]}, "b": {}}
        )


def test_reviewed_implementation_plan_materializes_the_schedule(tmp_path, monkeypatch):
    p = case(tmp_path, monkeypatch, freeze=False)
    root = p.root
    from researchclaw.pipeline import plan_revision

    p.config.experiment.execution_check.max_plan_repairs = 0
    design = deepcopy(p.plan)
    design["execution"].update(gpu_count=0, memory_mb=1, estimated_runtime_sec=2)
    design["method_requirements"] = [
        {"id": "R1", "description": "check count", "acceptance_test": "test count", "source_quote": "fixture"}
    ]
    raw = Path(design["execution"]["datasets"][0]["path"])
    monkeypatch.setattr(ec, "ensure_real_data", lambda *a: None)
    monkeypatch.setattr(
        ec,
        "measure_resources",
        lambda *_: {
            "gpu_count": 0,
            "datasets": [],
            "memory_limit_mb": 64,
            "time_budget_sec": 30,
            "real_data": [manifest_summary(raw)],
        },
    )
    monkeypatch.setattr(plan_revision, "implementation_evidence", lambda *args: {})
    seen = []

    def step(client, system, data, budget):
        seen.append((system, json.loads(data)))
        if system.startswith(ec._PLAN_SYSTEM):
            return SimpleNamespace(content=json.dumps(design), truncated=False)
        assert system == ec._COVERAGE_SYSTEM + ready.CLASSIFY
        return SimpleNamespace(
            content=json.dumps({"ok": True, "issues": [], "prerequisites": TIMING}), truncated=False
        )

    monkeypatch.setattr(ec, "_plan_chat", step)
    plan = ec.ground_plan({}, p.config, root, object())
    assert len(seen) == 2 and seen[-1][1]["classify_prerequisites"] is True
    schedule = ready.schedule(root, plan)
    assert schedule["before"] == ["stop_rule"]
    assert not p.sandbox.called
    coverage = root / "stage-09" / schedule["coverage"]
    write_json(coverage, {**read_json(coverage), "raw_response": "{}"})
    with pytest.raises(ValueError):
        ready.schedule(root, plan)


@pytest.mark.parametrize("stop", ["changed", "cancel", "resumed", "cap"])
def test_screened_redesign_is_a_new_project_not_another_vote(tmp_path, monkeypatch, stop):
    from researchclaw.config import RCConfig

    p = case(tmp_path, monkeypatch)
    p.run()
    cfg = RCConfig.from_dict(
        {
            "project": {"name": "fixture"},
            "research": {"topic": "fixture"},
            "runtime": {"timezone": "UTC"},
            "notifications": {"channel": "console"},
            "knowledge_base": {"root": str(tmp_path / "kb")},
            "llm": {"base_url": "https://example.invalid", "api_key_env": "TEST"},
        },
        check_paths=False,
    )
    store = SessionStore(tmp_path / "ideation")
    parent = store.create("fixture direction", 0, campaign_id=p.directory.name, session_id=p.sid)
    parent.update(
        run_id=p.root.name,
        phase="handed_off",
        confirmed_card_id="r1-c1",
        approved_revision=1,
        status="completed",
        reviews=[{"type": "delegated_choice"}],
    )
    store.save(parent)
    write_json(store.directory(p.sid) / "fulltext/a.json", {"text": "fixture"})
    monkeypatch.setattr(redirect, "load_job_config", lambda _: cfg)
    monkeypatch.setattr(execution, "load_job_config", lambda _: cfg)
    monkeypatch.setattr(availability, "inventory", lambda *args: {})
    monkeypatch.setattr(
        IdeationService,
        "launch",
        lambda self, child: self.jobs.update({child: (SimpleNamespace(join=lambda: None),)}),
    )
    launches = []

    class LostCoordinator(BaseException):
        pass

    successor = "rc-20260101-010203-deed01"

    async def start(config, sid, rev, *, campaign_dir):
        assert campaign_dir == p.directory
        launches.append(sid)
        child = store.load(sid)
        assert child["direction"] == "fixture direction" and child["parent_campaign"]["run_id"] == p.root.name
        assert read_json(store.directory(sid) / "fulltext/a.json") == {"text": "fixture"}
        card = f"r{rev}-c1"
        child.update(run_id=successor, phase="handed_off", status="completed", confirmed_card_id=card)
        store.save(child)
        jobs.write_job(
            tmp_path / successor,
            {
                "state": "completed",
                "campaign_id": p.directory.name,
                "paper_campaign": True,
                "auto_approve": True,
                "idempotency_key": f"{sid}:{rev}:{card}",
            },
        )
        raise LostCoordinator()

    monkeypatch.setattr(selection, "launch", start)
    before = (p.root / "research_brief.json").read_bytes()
    if stop == "cap":
        assert (
            campaign.watch(p.root, poll=0, max_redesigns=0, campaign_dir=p.directory)[1]
            == "awaiting_new_evidence"
        )
        assert not launches
        return
    if stop == "cancel":
        jobs.request_cancel(p.directory)
        assert campaign.watch(p.root, poll=0, campaign_dir=p.directory)[1] == "stopped"
        assert not launches
        return
    if stop == "changed":
        (p.root / ".formal_runs").mkdir()
        with pytest.raises(ValueError):
            campaign.watch(p.root, poll=0, campaign_dir=p.directory)
        assert not launches
        return
    with pytest.raises(LostCoordinator):
        campaign.watch(p.root, poll=0, campaign_dir=p.directory)
    assert campaign.watch(p.root, poll=0, max_redesigns=9, campaign_dir=p.directory) == (
        tmp_path / successor,
        "completed",
    )
    watch = read_json(p.directory / "watch.json")
    assert len(launches) == len(watch["redesigns"]) == watch["max_redesigns"] == 1
    assert (
        jobs.read_job(p.root)["state"] == "failed" and (p.root / "research_brief.json").read_bytes() == before
    )
    assert store.load(p.sid)["run_id"] == p.root.name and len(store.list()) == 2
    assert p.sandbox.call_count == 1


@pytest.mark.parametrize("mode", ["timeout", "error", "recorded_failure"])
def test_measurement_start_has_priority_over_technical_retry_budget(tmp_path, monkeypatch, mode):
    p = case(tmp_path, monkeypatch)
    p.config.experiment.research_loop.max_fix_attempts = 5
    p.sandbox.side_effect = ValueError("deadline" if mode == "timeout" else "invalid sandbox output")
    with pytest.raises(ValueError, match="禁止新测量"):
        p.run()
    if mode == "recorded_failure":
        write_json(p.area / "attempt-01/failure.json", {"error": "unverified output"})
    with pytest.raises(ValueError, match="回执丢失"):
        p.run()
    assert p.sandbox.call_count == 1 and not (p.area / "attempt-02").exists()
    assert review_state.disposition(p.root, 10) == "awaiting_new_evidence"


@pytest.mark.parametrize("reject", [True, False])
def test_adverse_or_positive_reply_survives_interruption_before_projection(tmp_path, monkeypatch, reject):
    p = case(tmp_path, monkeypatch, passed=True)

    class PowerFailure(BaseException):
        pass

    actual = diag.ask_json

    def service(client, system, payload, **kw):
        row = actual(client, system, payload, **kw)
        if reject and system == diag._POST + ready.REVIEW:
            return dict(row, ok=False, assessment="conclusive source rejection")
        return row

    def cut(path, body):
        write_json(path, body)
        if path.name == "review-1.json":
            raise PowerFailure()

    with monkeypatch.context() as m:
        m.setattr(diag, "ask_json", service)
        m.setattr(pf, "write_json", cut)
        with pytest.raises(PowerFailure):
            p.run()
    monkeypatch.setattr(diag, "ask_json", lambda *a, **kw: pytest.fail("second paid review"))
    if reject:
        with pytest.raises(ValueError, match="conclusive source rejection"):
            p.run()
        assert review_state.disposition(p.root, 10) == "awaiting_new_evidence"
    else:
        assert p.run()["ok"]
    assert p.sandbox.call_count == 1 and len(p.issued) == 3


@pytest.mark.parametrize(
    "artifact",
    [
        "results.json",
        "research_loop/results.tsv",
        "stage-10_v2/experiment",
        "recovery_history/old/stage-10_v3/experiment",
        "recovery_history/old/experiment_summary_best.json",
        "stage-13_v2/experiment_final",
        "recovery_history/old/.tower/missions.json",
    ],
)
def test_history_and_current_outputs_exclude_redesign(tmp_path, monkeypatch, artifact):
    p = case(tmp_path, monkeypatch)
    target = p.root / artifact
    write_json(target, {"observed": True})
    with pytest.raises(ValueError, match="追溯"):
        p.run()
    target.unlink()
    for directory in target.parents:
        if directory == p.root:
            break
        if not any(directory.iterdir()):
            directory.rmdir()
        else:
            break
    assert not p.run()["ok"]
    decision = p.diagnose()
    write_json(target, {"observed": True})
    assert not ready.approved_redirect(p.root, p.job, decision)


@pytest.mark.parametrize(
    "mode", ["actual_vote", "timestamp", "quote", "plan", "receipt", "lock", "classification"]
)
def test_redirect_needs_original_vote_and_full_frozen_input(tmp_path, monkeypatch, mode):
    p = case(tmp_path, monkeypatch)
    assert not p.run()["ok"]
    decision = p.diagnose()
    assert ready.approved_redirect(p.root, p.job, decision)
    assert decision["input_refusal"]["failed_rules"]["stop_rule#1"] == {**_RULES["enough"], "observed": 2}
    folder = p.root / "failure_reviews" / decision["input_hash"]
    if mode == "actual_vote":
        write_json(folder / "attempt-0.json", {"action": "halt"})
    if mode == "timestamp":
        p.job = jobs.update_job(p.root, finished_at="another attempt")
    if mode == "quote":
        decision["evidence"] = "generic unrelated job message"
        write_json(folder / "decision.json", decision)
    if mode in ("actual_vote", "timestamp", "quote"):
        assert not ready.approved_redirect(p.root, p.job, decision)
        return
    if mode == "receipt":
        path = p.area / "receipt.json"
        item = read_json(path)
        item.update(ok=True, verdict="proceed", hashes={})
        item["summary"]["gates_passed"] = True
        write_json(path, item)
    elif mode == "lock":
        (p.root / ".control/readiness.json").unlink()
    elif mode == "plan":
        path = p.root / "stage-09/execution_contract.json"
        entry = read_json(path)
        entry.pop("readiness")
        write_json(path, entry)
    else:
        task = ready.schedule(p.root, p.plan)
        with pytest.raises(ValueError):
            ready.freeze(p.root, dict(task, before=[]), p.plan)
        return
    with pytest.raises(ValueError):
        ready.binding(p.root, p.plan)


def test_old_controller_does_not_gain_new_paid_scope_on_code_upgrade(tmp_path, monkeypatch):
    p = case(tmp_path, monkeypatch)
    owner = jobs.read_job(p.directory)
    request = owner["request"]
    request.pop("input_review_profile")
    jobs.update_job(p.directory, request=request, authorization_hash=fingerprint(request))
    assert not ready.requested(p.root, ec.confirmed_method(p.root, p.plan))
    with pytest.raises(ValueError):
        p.run()
    assert not p.issued and not p.sandbox.called


def test_stage10_must_check_evidence_before_selecting_an_implementation_backend(tmp_path, monkeypatch):
    from researchclaw.pipeline.stage_impls import _code_generation as code
    from researchclaw.pipeline.stages import StageStatus
    from researchclaw.adapters import AdapterBundle

    p = case(tmp_path, monkeypatch)
    p.config.experiment.execution_check.enabled = True
    monkeypatch.setattr(ec, "measure_resources", lambda *a: {})
    monkeypatch.setattr(ec, "ground_plan", lambda *a: p.plan)
    monkeypatch.setattr(prep, "ensure_prepared", lambda *a: read_json(p.root / "prep/dataset_card.json"))
    monkeypatch.setattr(code, "_tower", lambda *a, **k: pytest.fail("implementation started"))
    stage = p.root / "stage-10"
    stage.mkdir()
    result = code._execute_code_generation(stage, p.root, p.config, AdapterBundle(), llm=p.author)
    assert result.status == StageStatus.FAILED and "实施前全域数据核对未通过" in result.error
    assert p.sandbox.call_count == 1 and ready.verify(p.root)["verdict"] == "stop"
    assert not (p.root / ".tower").exists() and not (p.root / "experiment_tree").exists()


@pytest.mark.parametrize(
    "name", ["measurement_started.json", "source_review-1.json", "review-1.json", "post_rejected.json"]
)
@pytest.mark.parametrize("passed", [True, False])
def test_original_measurement_marker_and_model_votes_are_part_of_the_gate(
    tmp_path, monkeypatch, name, passed
):
    p = case(tmp_path, monkeypatch, passed=passed)
    receipt = p.run()
    if not passed:
        decision = p.diagnose()
    folder = p.area / receipt["attempt"]
    write_json(folder / name, {"ok": False})
    with pytest.raises(ValueError):
        ready.verify(p.root)
    with pytest.raises(ValueError):
        if passed:
            ready.binding(p.root, p.plan)
        else:
            ready.approved_redirect(p.root, p.job, decision)
    assert p.sandbox.call_count == 1


def test_missing_scope_cannot_skip_initial_validation(tmp_path, monkeypatch):
    p = case(tmp_path, monkeypatch)
    (p.root / "stage-09/execution_contract.json").unlink()
    (p.root / ".control/readiness.json").unlink()
    with pytest.raises(ValueError, match="安排缺失"):
        ready.binding(p.root, p.plan)


def test_saved_stage9_link_cannot_be_followed_after_a_comparison(tmp_path, monkeypatch):
    p = case(tmp_path, monkeypatch)
    hop = {
        "run_id": p.root.name,
        "job_hash": fingerprint(p.job),
        "decision": {"stage": 9, "action": "redesign", "input_hash": "old"},
    }
    write_json(
        p.root / "protocol_redirect.json",
        {"source": {"review": "old", "run_id": p.root.name}, "session_id": p.sid, "revision": 1},
    )
    write_json(p.root / "results.json", {"value": 1})
    monkeypatch.setattr(selection, "launch", lambda *a, **k: pytest.fail("stale approval launched"))
    with pytest.raises(ValueError, match="不能恢复旧转向"):
        campaign._follow(p.root, p.job, hop, p.directory, p.directory / "watch.json", {})
