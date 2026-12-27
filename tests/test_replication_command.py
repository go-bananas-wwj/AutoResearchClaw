"""The single-command replication path uses only fixture documents, responses and catalogue entries."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from researchclaw.data_acquisition import public_file
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.ideation import portfolio
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline import execution_contract as ec
from researchclaw.research_loop import preflight, protocol_review
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import catalogue, catalogue_gate as gate, jobs, replication as repl
from tests.test_protocol_check import project  # noqa: F401


def _files(root):
    return {p.relative_to(root): sha256_file(p) for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def case(project, monkeypatch):
    p = project
    root = p.run
    p.work = root.parent / "replications" / root.name
    p.review_path = root / "research_loop/rounds/round-01/review.json"
    quote = "Register a separate study only on new observations."
    write_json(root / "research_loop/state.json", {"status": "stop", "round": 1})
    write_json(root / "research_loop/rounds/round-01/round.json", {"done": True})
    write_json(p.review_path, {"decision": "stop", "next_task": quote, "assessment": "No support for the claim."})
    write_json(root / "research_loop/charter.json",
               {"confirmed": True, "primary_metric": {"key": "score", "direction": "minimize"}})
    jobs.update_job(root, state="failed", config_path="fixture", overrides={}, idempotency_key="survey:r1:card",
                    brief={"scientific_question": "earlier question", "experiment_scope": "frozen"})
    old, fresh = "https://example.invalid/old.csv", "https://example.invalid/independent.csv"
    text = root / "ideation_evidence/related work/p-1/fulltext.txt"
    evidence = "Independent held out records"
    body = text.read_text() + f"\n{evidence} {fresh}\n"
    document = {"pages": [{"location": "Appendix", "text": body}]}
    text.write_text("Appendix\n" + body)
    write_json(root / "ideation_evidence/fulltext/p-1.json", document)
    manifest_path = root / "ideation_evidence/manifest.json"
    manifest = read_json(manifest_path)
    manifest["papers"][0]["asset_document_hash"] = fingerprint(document)
    write_json(manifest_path, manifest)
    proposal = read_json(root / "stage-09/data_plan.json")
    proposal["acquisitions"] = [{"tool": "http_file", "target": "old", "params": {"url": old}}]
    material = protocol_review.materials(root, proposal)
    key = fingerprint([protocol_review.instructions_for(material), material])
    proposal["protocol_review"]["input_hash"] = key
    write_json(root / "protocol_reviews" / key / "review.json", proposal["protocol_review"])
    write_json(root / "stage-09/data_plan.json", proposal)
    store = Path(p.config.experiment.execution_check.data_base)
    file = store / "shared/old.csv"
    file.parent.mkdir(parents=True)
    file.write_text("earlier records")
    raw = store / "runs" / root.name
    ledger = Manifest(raw, files_root=store)
    ledger.add_file("raw-1", file, kind="http_file", source_url=old, license="fixture")
    ledger.save()
    plan_path = root / "stage-09/exp_plan.yaml"
    plan = yaml.safe_load(plan_path.read_text())
    plan.update(protocol_actions={"stop_rule": {"reject_if": "fewer than three independent units"}},
                protocol_review=proposal["protocol_review"])
    plan_path.write_text(yaml.safe_dump(plan))
    for name in ("stage-10/execution_acceptance.json", "stage-10/method_acceptance.json",
                 "stage-12/formal_data_receipts.json"):
        path = root / name
        write_json(path, {**read_json(path), "plan_hash": ec.digest(plan),
                          "source_hash": ec.digest(ec.confirmed_method(root, plan)),
                          "data_manifest_hashes": ec._manifest_hashes(plan, raw / "prepared")})
    p.baseline = _files(root)
    p.estimate = Mock(return_value={"gb": 0.0001, "credits": 0, "bytes": 100000})
    monkeypatch.setattr(public_file, "inspect_file", p.estimate)
    monkeypatch.setattr(public_file, "download", Mock(side_effect=AssertionError("unexpected download")))
    monkeypatch.setattr("researchclaw.data_acquisition.sources.earthdata_token",
                        Mock(side_effect=AssertionError("unexpected geographic service")))
    for module in (gate, repl, portfolio):
        monkeypatch.setattr(module, "load_job_config", lambda job: p.config)
    plan = {"targets": [{"id": "tabular", "name": "test records",
                         "reference": {"paper_id": "p-1", "quote": evidence}}],
            "acquisitions": [{"tool": "http_file", "target": "tabular", "params": {"url": fresh}}]}
    p.outputs = {
        "search": {"plans": [plan]},
        "qualify": {"decision": "authorize", "selection": "q0-0", "reason": "valid catalogue",
                    "independence": "distinct files", "advisor_quote": quote, "conditions": "verify member IDs"},
        "design": {"action": "register", "question": "same question?", "title": "new sample", "reason": "verify",
                   "scope": "preserve criteria", "historical_date_policy": "not_applicable", "advisor_quote": quote,
                   "verification": "independent audit", "publication_rules": "report both outcomes",
                   "stop_conditions": "not independent", "limitations": "sample size"},
        "review": {"decision": "approve", "issues": [], "assessment": "one study only"},
        "code": {"code": "def audit(catalogue, registration): pass"},
        "referee": {"decision": "acquire", "reason": "verified", "requirements": ["check unique rows"],
                    "code_quote": "def audit("}}
    p.audit = Mock(return_value={"eligible": True, "counts": {"files": 1}, "members": {"files": ["tabular"]},
                                 "gates": {"new_file": True}, "unmeasured": ["unique records"]})
    monkeypatch.setattr(gate, "run_code", p.audit)
    p.fail_once = None
    p.seen = []

    def ask(client, system, payload, **kwargs):
        name = "search" if system.startswith(catalogue.SEARCH) else {
            catalogue.QUALIFY: "qualify", repl.SYSTEM: "design", repl.REVIEW: "review",
            gate.AUTHOR: "code", gate.REFEREE: "referee"}[system]
        assert client not in p.clients
        p.clients.append(client)
        if name == p.fail_once:
            p.fail_once = None
            raise RuntimeError("test interruption")
        p.seen.append(name)
        if name == "qualify":
            assert payload["identity_checks"]["q0-0"]["historical_overlap"] is False
        if name == "design":
            assert "processing_record" not in payload["frozen"]
            assert payload["frozen"]["independent_catalogue"]["decision"]["decision"] == "authorize"
        return p.outputs[name]

    for module in (gate, repl, catalogue):
        monkeypatch.setattr(module, "ask_json", ask)
    p.go = lambda execute=False: repl.advance(root, execute=execute, client_factory=object)
    return p


def test_one_command_handles_coordinate_free_sources_without_corrections_or_supplement(case):
    p = case
    result = p.go()
    assert result["phase"] == "eligible" and p.go() == result
    child = p.run.parent / result["run_id"]
    assert not child.exists()
    assert p.seen == ["search", "qualify", "design", "review", "code", "referee"]
    queued = p.go(True)
    assert queued["job_state"] == "queued" and p.go(True) == queued
    assert p.estimate.call_count == p.audit.call_count == 1 and len(p.seen) == 6
    link = repl.verify_registration(child)
    assert link["parent_best"]["metric_key"] == "score"
    audit, identity = preflight._parent(child, link)
    assert not audit and identity["parent_diagnostic_hash"] == fingerprint(None)
    job = jobs.update_job(child, state="failed", reason="scientific stop")
    assert p.go(True)["job_state"] == "failed" and jobs.read_job(child) == job
    assert _files(p.run) == p.baseline


@pytest.mark.parametrize("phase", ["qualify", "design", "review", "code", "referee"])
def test_reconnect_reuses_completed_decisions_and_measurements(case, phase):
    p = case
    p.fail_once = phase
    with pytest.raises(RuntimeError, match="test interruption"):
        p.go()
    assert p.go()["phase"] == "eligible"
    assert p.seen == ["search", "qualify", "design", "review", "code", "referee"]
    assert p.estimate.call_count == p.audit.call_count == 1
    assert _files(p.run) == p.baseline


@pytest.mark.parametrize("phase", ["search", "qualify", "design", "review", "referee"])
def test_each_scientific_stop_is_final_even_when_requested_to_execute(case, phase):
    p = case
    p.outputs[phase] = {"search": {"plans": []}, "qualify": {"decision": "halt"},
                        "design": {"action": "halt"}, "review": {"decision": "stop"},
                        "referee": {"decision": "stop"}}[phase]
    result = p.go(True)
    assert result["phase"] == "stopped"
    previous = _files(p.work)
    assert p.go(True) == p.go() == result and _files(p.work) == previous
    assert p.seen[-1] == phase
    if phase != "referee":
        assert not (p.work / "registration.json").exists()
    assert list(p.run.parent.glob("rc-*/job.json")) == [p.run / "job.json"]
    assert _files(p.run) == p.baseline


def test_interrupted_concurrent_invocations_only_queue_one_registration(case):
    p = case
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(p.go, [True, True]))
    assert results[0] == results[1]
    assert len(p.seen) == 6 and p.audit.call_count == 1
    assert len(list(p.run.parent.glob("rc-*/job.json"))) == 2
    assert _files(p.run) == p.baseline


@pytest.mark.parametrize("issue", ["changed_review", "evidence", "correction", "catalogue", "source", "cancel"])
def test_stale_or_incomplete_records_cannot_authorize_submission(case, issue):
    p = case
    result = p.go()
    if issue == "changed_review":
        write_json(p.review_path, {**read_json(p.review_path), "decision": "continue"})
    elif issue == "evidence":
        write_json(p.work / "independent_decision.json", {"decision": "apply"})
    elif issue == "correction":
        write_json(p.run / f"research_loop/corrigenda/{p.node}/record.json", {"correction": {}})
    elif issue == "catalogue":
        write_json(next(p.work.glob("catalogue_checks/*/attempt-1/result.json")), {})
    elif issue == "source":
        write_json(p.run / "stage-09/data_plan.json", {})
    else:
        jobs.request_cancel(p.run)
    with pytest.raises(ValueError):
        p.go(True)
    assert not (p.run.parent / result["run_id"]).exists()
    assert p.audit.call_count == 1 and len(p.seen) == 6


def test_unbound_legacy_halt_is_never_reopened(case):
    p = case
    write_json(p.work / "design-1.json", {"action": "halt", "reason": "old stop"})
    original = _files(p.work)
    assert p.go(True)["phase"] == "stopped"
    assert original.items() <= _files(p.work).items() and not p.seen


def test_portfolio_without_replication_or_correction_requires_new_editor_decision(case, monkeypatch):
    p = case
    work = p.run.parent / "portfolios" / p.run.name
    session = {"run_id": p.run.name, "cards": [], "direction": "fixture direction"}
    monkeypatch.setattr("researchclaw.ideation.service.IdeationService",
                        lambda *a, **k: SimpleNamespace(snapshot=lambda sid: session))
    monkeypatch.setattr("researchclaw.ideation.availability.inventory", lambda *args: {})
    editor = Mock(return_value={"decision": "halt", "reason": "no independent question"})
    monkeypatch.setattr(portfolio, "ask_json", editor)
    reply = portfolio.propose(run_dir=work, parent=p.run, client_factory=object)
    assert reply == portfolio.propose(run_dir=work, parent=p.run, client_factory=object)
    assert editor.call_count == 1
    assert "official_correction" not in editor.call_args.args[2]
    assert editor.call_args.args[2]["cancelled_replication"] == []
    with pytest.raises(ValueError):
        portfolio.new_survey(work, p.config, reply)
    assert _files(p.run) == p.baseline and not p.seen


@pytest.mark.parametrize("damage", ["receipt", "qualification", "measurement", "observation", "parent"])
def test_registration_rechecks_offline_after_worker_handoff(case, damage):
    p = case
    result = p.go(True)
    child = p.run.parent / result["run_id"]
    link = repl.verify_registration(child)
    if damage == "parent":
        write_json(p.review_path, {**read_json(p.review_path), "assessment": "changed"})
        with pytest.raises(ValueError):
            preflight._parent(child, link)
    else:
        path = {"receipt": next(p.work.glob("catalogue_checks/*/receipt.json")),
                "measurement": next(p.work.glob("catalogue_checks/*/attempt-1/measurement.json")),
                "qualification": p.work / "qualification.json",
                "observation": p.work / "observations-q0-0.json"}[damage]
        path.unlink()
        with pytest.raises(ValueError):
            repl.verify_registration(child)
        with pytest.raises(ValueError):
            p.go(True)
    assert len(p.seen) == 6 and p.audit.call_count == 1


def test_old_response_branch_requires_matching_review_but_no_correction(case):
    p = case
    response = p.run / "research_loop/response"
    final = {**read_json(p.review_path), "input_hash": "final-mentor"}
    write_json(response / "review.json", final)
    write_json(p.run / "research_loop/state.json", {"status": "stop", "response_review": "final-mentor"})
    with pytest.raises(ValueError, match="补证后复核"):
        p.go()
    verified = repl.protocol_check.review(p.run, p.config)
    write_json(response / "after.json", verified)
    assert p.go()["phase"] == "eligible"
    assert read_json(p.work / "registration.json")["registered_protocol"]["parent_review"] == final
    assert not (p.run / "research_loop/corrigenda").exists()


def test_missing_invitation_stops_before_search(case):
    p = case
    write_json(p.review_path, {"decision": "stop", "assessment": "No further study."})
    assert p.go(True)["phase"] == "stopped"
    assert not p.seen and not p.estimate.called and not (p.work / "registration.json").exists()


def test_registration_without_independent_selection_is_refused(case):
    p = case
    with pytest.raises(ValueError, match="独立资格"):
        repl.preregister(run_dir=p.work, parent=p.run, config=p.config, client_factory=object)
    assert not p.seen and not (p.work / "registration.json").exists()


def test_projection_keeps_original_assessment_without_inventing_correction(case):
    from researchclaw.research_loop import replication_review as rr
    p = case
    child = p.run.parent / p.go(True)["run_id"]
    link = repl.verify_registration(child)
    parent = rr._parent(child, link)
    assert "correction" not in parent
    frozen = {"registration": link, "exploration": parent, "best": {**parent["best"], "metric": 15}}
    receipt = {"protocol_receipt": {"verdict": "stop", "checks": [], "assessment": "Insufficient coverage"},
               "reply": None, "input_hash": "fixture", "at": "fixture"}
    review, docs = rr._projection(frozen, {"evidence": {"O0": {}, "N0": {}}}, receipt)
    assert review["decision"] == "stop"
    assert review["comparison"]["exploration"]["conclusion"] == read_json(p.review_path)["assessment"]
    assert review["comparison"]["confirmation"]["conclusion"] == "Insufficient coverage"
    assert "correction" not in docs["research_loop/rounds/round-01/report.json"]
    assert _files(p.run) == p.baseline


def test_registration_review_cannot_disappear_after_approval(case):
    p = case
    child = p.run.parent / p.go(True)["run_id"]
    (p.work / "qualified-review-1.json").unlink()
    with pytest.raises(ValueError, match="审查记录"):
        repl.verify_registration(child)
    assert _files(p.run) == p.baseline
