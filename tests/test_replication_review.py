"""One-shot review, with real statements, receipt binding, journal and stage transitions."""
from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest
import yaml

from researchclaw.adapters import AdapterBundle
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline import execution_contract as ec
from researchclaw.pipeline.experiment_tree import ExperimentTree, GATES, result_path
from researchclaw.pipeline.stage_impls import _analysis
from researchclaw.pipeline.stages import StageStatus
from researchclaw.research_loop import paper, protocol_check, replication_review as rr
from researchclaw.research_loop.common import read_json, results_rows, state, write_json
from researchclaw.worker import jobs
from tests.test_protocol_check import project, reply  # noqa: F401


def _mentor_answer(payload, decision="write"):
    return {"decision": decision, "assessment": "New evidence assessed separately", "hypothesis_status": "refuted",
            "exploration": "Exploratory result remained negative", "confirmation": "Negative replication",
            "paper_core_claim": "The registered method showed no improvement.",
            "must_report_limitations": ["No performance benefit"],
            "checks": [{"id": k, "status": "pass", "finding": "checked against evidence",
                        "evidence": {"outcomes": ["O0", "N0"], "method": ["M0"],
                                     "independence": ["F0", "D1"]}.get(k, ["R1", "N0"])}
                       for k in payload["requirements"]]}


def _snapshot(folder):
    return {str(p.relative_to(folder)): sha256_file(p) for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def study(project, monkeypatch):
    p = project
    run = p.run
    shutil.rmtree(run / "research_loop")
    p.parent = run.parent / "rc-20261201-101010-abc123"
    prior = ExperimentTree(p.parent, "minimize")
    code = {"main.py": "print('earlier')\n"}
    node = prior.add(code, action="implement", parent=None, stage=10)["id"]
    path = result_path(p.parent, node)
    write_json(path, {"score": 7, "prior_only": True})
    for gate in GATES:
        prior.gate(node, gate, True)
    prior.set_metric(node, 7, metric_key="score", results_sha256=sha256_file(path))
    assert prior.promote(node)[0]
    best = prior.best()
    metric = {"key": "score", "direction": "minimize"}
    charter = {"confirmed": True, "max_rounds": 6, "primary_metric": metric,
               "success_criteria": [{"metric": "score", "threshold": 5}], "hypotheses": ["registered claim"]}
    old = {"decision": "stop", "next_task": "Seek independent observations without changes.",
           "assessment": "must not leak mentor history", "must_report_limitations": ["exploration only"]}
    correction = {"prospective": False, "conclusion": "original correction", "scope": "exploratory"}
    frozen = {"primary_metric": metric, "charter": charter, "parent_review": old,
              "processing_record": correction, "benchmark_protocol": {"test": "original gate"},
              "protocol_actions": {"controls": "unchanged"},
              "frozen_implementation": {"node": node, "commit": best["commit"], "code_hash": ec.digest(code),
                                        "results_sha256": best["results_sha256"]},
              "design": {"action": "register", "title": "Replication", "question": "New observations?",
                         "scope": "independent data", "advisor_quote": old["next_task"], "reason": "test",
                         "verification": "no model change", "publication_rules": "accept valid negative finding",
                         "stop_conditions": "missing", "limitations": "scope is limited"}}
    write_json(p.parent / "research_loop/charter.json", charter)
    write_json(p.parent / "research_loop/response/review.json", old)
    write_json(p.parent / f"research_loop/corrigenda/{node}/record.json", {"best": best, "correction": correction})
    write_json(p.parent / "stage-09/data_plan.json", {"benchmark_protocol": frozen["benchmark_protocol"]})
    (p.parent / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump({"protocol_actions": frozen["protocol_actions"]}))
    link = {"parent_run_id": p.parent.name, "run_id": run.name, "parent_best": best, "registered_protocol": frozen,
            "protocol_hash": fingerprint(frozen), "approval": {"decision": "approve", "issues": []}}
    write_json(run / "replication.json", link)
    jobs.update_job(run, replication_hash=fingerprint(link))
    plan = yaml.safe_load((run / "stage-09/exp_plan.yaml").read_text())
    for name in ("execution_acceptance.json", "method_acceptance.json"):
        path = run / "stage-10" / name
        write_json(path, {**read_json(path), "source_hash": ec.digest(ec.confirmed_method(run, plan))})
    p.tree = ec._tree(run, p.config)
    current = p.tree.best()
    raw = (run / current["results_path"]).read_bytes()
    (run / "stage-12/runs/results.json").write_bytes(raw)
    write_json(run / "stage-12/runs/run-1.json", {"status": "completed", "node": p.node, "timed_out": False,
               "structured_results": json.loads(raw), "results_sha256": current["results_sha256"]})
    p.pre = {"ok": True, "verdict": "proceed", "parent_run_id": p.parent.name, "protocol_hash": link["protocol_hash"],
             "summary": {"model_trained": False, "primary_metric_computed": False, "audit_only": True,
                         "gates_passed": True, "gates": {"valid": True}}}
    binding = {"node": p.node, "preflight_hash": fingerprint(p.pre), "protocol_hash": link["protocol_hash"],
               "code_hash": read_json(run / "stage-10/execution_acceptance.json")["code_hash"]}
    write_json(run / "replication_execution.json", {**binding, "status": "completed",
                                                     "results_sha256": current["results_sha256"]})
    write_json(run / "stage-10/replication_implementation.json", {**binding, "ok": True, "issues": [],
               "parent_code_hash": ec.digest(code), "assessment": "approved interface adjustments"})
    p.parent_snapshot = _snapshot(p.parent)
    p.overlaps = []
    p.mentor_calls, p.mentor_replies = [], [_mentor_answer]
    p.stage_dir = run / "stage-13"
    p.stage_dir.mkdir()
    monkeypatch.setattr(rr, "_verify_preflight", lambda root: p.pre)
    monkeypatch.setattr("researchclaw.data_acquisition.independence.check_acquired", lambda *args: p.overlaps)

    class Client:
        def __init__(self):
            p.clients.append(self)

        def chat(self, messages, *, system, json_mode, **kw):
            assert len(messages) == 1 and messages[0]["role"] == "user" and json_mode
            data = json.loads(messages[0]["content"])
            if system.startswith(protocol_check.SYSTEM):
                p.calls.append(data)
                output = p.replies.pop(0)
            else:
                assert system == rr.SYSTEM
                p.mentor_calls.append(data)
                output = p.mentor_replies.pop(0)(data)
            return SimpleNamespace(content=json.dumps(output))

    monkeypatch.setattr("researchclaw.llm.client.LLMClient.from_rc_config", lambda cfg: Client())
    p.go = lambda: rr.adjudicate(run, p.stage_dir, p.config, object(), p.tree)
    p.verify = lambda: rr.verified_review(run, p.config)
    return p


def test_one_shot_negative_can_be_reported_with_independent_checks(study):
    p = study
    original_nodes = (p.run / "experiment_tree/nodes.jsonl").read_bytes()
    result = p.go()
    review = p.verify()
    assert result["status"] == "write" and result["round"] == 1 and review["hypothesis_status"] == "refuted"
    assert result["review"] == review and p.go() == result
    assert len(p.calls) == len(p.mentor_calls) == 1 and len(set(p.clients)) == 2
    request = p.mentor_calls[0]
    assert "must not leak mentor history" not in json.dumps(request)
    assert request["requirements"]["benchmark_protocol-1"] == {"test": "original gate"}
    assert request["requirements"]["publication_rules-1"] == "accept valid negative finding"
    assert request["evidence"]["O0"]["metric"] == 7 and request["evidence"]["N0"]["metric"] == 9
    assert review["comparison"]["exploration"]["conclusion"] == "original correction"
    assert review["comparison"]["confirmation"]["metric"] == 9
    assert review["protocol_receipt"]["verdict"] == "proceed"
    assert _snapshot(p.parent) == p.parent_snapshot
    assert (p.run / "experiment_tree/nodes.jsonl").read_bytes() == original_nodes
    assert float(results_rows(p.run)[0]["primary_metric"]) == 9 and len(results_rows(p.run)) == 1
    assert read_json(p.run / "research_loop/charter.json")["max_rounds"] == 1
    assert state(p.run)["status"] == "write" and not (p.run / "research_loop/rounds/round-02").exists()
    history = paper.research_history(p.run)
    assert history["paper_core_claim"] == review["paper_core_claim"] and len(history["rounds"]) == 1
    assert review["exploration"] in history["rounds"][0]["summary"]
    assert review["confirmation"] in history["rounds"][0]["summary"]
    assert "scope is limited" in history["must_report_limitations"]
    assert "original correction" not in (p.run / "research_loop/results.tsv").read_text()


def test_stages_14_15_and_16_verify_exact_confirmation(study):
    p = study
    p.go()
    from tests.test_delegated_result_analysis import Reviewer
    from researchclaw.research_loop.result_analysis import ensure_current
    ensure_current(p.run, p.config, Reviewer())
    stage = p.run / "stage-15"
    stage.mkdir()
    result = _analysis._execute_research_decision(stage, p.run, p.config, AdapterBundle())
    assert result.status == StageStatus.DONE
    review = p.verify()
    write_json(p.run / "stage-16/protocol_check.json", review["protocol_receipt"])
    protocol_check.assert_current(p.run, p.config, review["protocol_receipt"])
    writer = paper.PaperWriter(p.run, p.config, None, p.tree)
    assert writer.materials()["research_history"]["paper_core_claim"] == review["paper_core_claim"]
    assert len(p.mentor_calls) == 1


@pytest.mark.parametrize("verdict", ["revise", "stop"])
def test_failed_empirical_gate_is_terminal_and_never_reopens(study, verdict):
    p = study
    p.replies = [reply(verdict)]
    result = p.go()
    assert result["status"] == "stop" and p.go() == result
    assert not p.mentor_calls and len(p.calls) == 1
    with pytest.raises(ValueError):
        p.verify()
    assert not (p.run / "research_loop/rounds/round-02").exists()


def test_scientific_stop_is_not_a_request_for_more_experiments(study):
    p = study
    p.mentor_replies = [lambda data: _mentor_answer(data, "stop")]
    result = p.go()
    assert result["status"] == "stop" and p.go() == result
    assert len(p.mentor_calls) == 1 and state(p.run)["status"] == "stop"
    with pytest.raises(ValueError):
        p.verify()


@pytest.mark.parametrize("bad", ["preflight", "trained", "overlap", "registration", "parent", "parent_result",
                                 "execution", "implementation", "wrong_result", "other_run", "other_node"])
def test_missing_or_nonunique_evidence_fails_before_any_model(study, bad):
    p = study
    if bad == "preflight":
        p.pre["verdict"] = "stop"
    elif bad == "trained":
        p.pre["summary"]["model_trained"] = True
    elif bad == "overlap":
        p.overlaps.append("overlap")
    elif bad == "registration":
        record = read_json(p.run / "replication.json")
        record["registered_protocol"]["design"]["publication_rules"] = "new rules"
        write_json(p.run / "replication.json", record)
    elif bad == "parent":
        write_json(p.parent / "research_loop/charter.json", {"confirmed": False})
    elif bad == "parent_result":
        (p.parent / read_json(p.run / "replication.json")["parent_best"]["results_path"]).write_text("{}")
    elif bad == "execution":
        data = read_json(p.run / "replication_execution.json")
        write_json(p.run / "replication_execution.json", {**data, "preflight_hash": "other"})
    elif bad == "implementation":
        data = read_json(p.run / "stage-10/replication_implementation.json")
        write_json(p.run / "stage-10/replication_implementation.json", {**data, "ok": False})
    elif bad == "wrong_result":
        (p.run / "stage-12/runs/results.json").write_text("{}")
    elif bad == "other_run":
        write_json(p.run / "stage-12/runs/run-2.json", {})
    else:
        p.promote(1, 2)
    with pytest.raises(ValueError):
        p.go()
    assert not p.calls and not p.mentor_calls


@pytest.mark.parametrize("bad", ["missing", "contradiction", "unknown_ref", "pivot", "empty", "not_covered"])
def test_bad_mentor_answer_cannot_open_gate_or_reset_attempts(study, bad):
    p = study

    def broken(payload):
        answer = _mentor_answer(payload)
        if bad == "missing":
            answer["checks"].pop()
        elif bad == "contradiction":
            answer["checks"][0]["status"] = "fail"
        elif bad == "unknown_ref":
            answer["checks"][0]["evidence"] = ["invented"]
        elif bad == "pivot":
            answer["decision"] = "pivot"
        elif bad == "empty":
            answer["checks"] = None
        else:
            answer["checks"][0]["evidence"] = ["O0"]
        return answer

    p.mentor_replies = [broken, broken, broken]
    for _ in range(2):
        with pytest.raises(ValueError):
            p.go()
    assert len(p.mentor_calls) == 3 and len(p.calls) == 1 and not state(p.run).get("status")


def test_no_revote_after_adverse_finding_even_with_incomplete_format(study):
    p = study

    def incomplete(payload):
        answer = _mentor_answer(payload)
        answer["checks"][0]["status"] = "unknown"
        return answer

    p.mentor_replies = [incomplete, _mentor_answer, lambda data: _mentor_answer(data, "stop")]
    assert p.go()["status"] == "stop"
    assert "停止" in p.mentor_calls[1]["format_feedback"]


@pytest.mark.parametrize("file", ["research_loop/rounds/round-01/review.json",
                                  "research_loop/replication_review/comparison.json", "research_loop/state.json",
                                  "stage-10/replication_implementation.json", "replication_execution.json"])
def test_tamper_cannot_trigger_another_vote(study, file):
    p = study
    p.go()
    write_json(p.run / file, {"decision": "stop"})
    with pytest.raises(ValueError):
        p.verify()
    with pytest.raises(ValueError):
        p.go()
    assert len(p.calls) == len(p.mentor_calls) == 1


def test_cancel_prevents_approval(study):
    jobs.request_cancel(study.run)
    with pytest.raises(InterruptedError):
        study.go()
    assert not study.calls and not study.mentor_calls


def test_interruption_before_journal_view_recovers_same_verdict(study, monkeypatch):
    original = rr._publish
    monkeypatch.setattr(rr, "_publish", lambda *a, **kw: (_ for _ in ()).throw(InterruptedError("simulated")))
    with pytest.raises(InterruptedError):
        study.go()
    assert (study.run / rr.BASE / "receipt.json").is_file()
    monkeypatch.setattr(rr, "_publish", original)
    assert study.go()["status"] == "write" and study.verify()["decision"] == "write"
    assert len(study.mentor_calls) == len(study.calls) == 1


def test_simultaneous_replays_cannot_cast_two_votes(study):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: study.go(), [1, 2]))
    assert results[0] == results[1]
    assert len(study.mentor_calls) == len(study.calls) == 1


def test_changed_input_while_mentor_is_reading_cannot_be_approved(study):
    def change(payload):
        write_json(study.run / "replication_execution.json", {"status": "interrupted"})
        return _mentor_answer(payload)

    study.mentor_replies = [change]
    with pytest.raises(ValueError):
        study.go()
    assert not (study.run / rr.BASE / "receipt.json").exists()
    assert not (study.run / "research_loop/state.json").exists()


def test_unrelated_round_cannot_shadow_the_replication_decision(study):
    study.go()
    write_json(study.run / "research_loop/rounds/round-02/review.json", {"decision": "write"})
    with pytest.raises(ValueError):
        study.verify()


def test_registration_requirements_expand_without_loss():
    protocol = {"benchmark_protocol": {"one": "preserve", "two": "preserve too"},
                "protocol_actions": ["do not weaken"], "design": {
                    "verification": "verify", "publication_rules": ["positive", "negative"],
                    "stop_conditions": {"first": "a", "second": "b"}}}
    conditions = rr._conditions(protocol)
    assert conditions["benchmark_protocol-2"] == {"two": "preserve too"}
    assert conditions["publication_rules-2"] == "negative" and conditions["stop_conditions-2"] == {"second": "b"}


def test_large_replication_sends_group_metadata_and_preserves_all_journal_evidence(study, monkeypatch):
    p = study
    original = protocol_check.materials
    def long_inventory(*args, **kwargs):
        material = original(*args, **kwargs)
        for i in range(2, 802):
            material["evidence"][f"D{i}"] = {"file": f"{i}.npz", "dataset_id": "test",
                "sha256":f"{i:064x}", "arrays": [{"array":"feature", "shape":[i, 4]}]}
        return material
    monkeypatch.setattr(protocol_check, "materials", long_inventory)
    p.go()
    review = p.verify()
    request, = p.mentor_calls
    assert request["input_inventory"]["file_count"] >= 800 and "scope" in request["input_inventory"]
    assert "D799" in request["evidence"] and "arrays" not in request["evidence"]["D799"]
    archive = p.run / rr.BASE
    saved = read_json(archive / "requests/attempt-1.json")
    assert saved["request"] == request and saved["input_hash"] == review["input_hash"]
    evidence = [json.loads(x) for x in (archive / "evidence.jsonl").read_text().splitlines()]
    assert next(r for r in evidence if "D799" in r)["D799"]["arrays"][0]["shape"] == [799, 4]
