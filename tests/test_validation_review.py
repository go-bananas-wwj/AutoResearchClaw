"""Dry-run eligibility is not a success, a formal negative, or a request to invent a scalar."""

from __future__ import annotations

import hashlib

import pytest
import yaml

from researchclaw.experiment.sandbox import SandboxResult
from researchclaw.pipeline import execution_contract as ec, validation_review as review
from researchclaw.pipeline.experiment_tree import result_path
from researchclaw.pipeline.result_checks import VERSION, observed_checks, scientific_stop
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import outcome, review_state
from tests.test_formal_execution_evidence import _fixture


def _protocol(plan=None):
    return {
        **(plan or {}),
        "result_contract": VERSION,
        "protocol_review": {"frozen": True},
        "protocol_actions": {"independence": {"result_key": "eligible"}},
    }


def _result(passed):
    return {"observed": 3 if passed else 1, "passed": passed, "reason": "fixed minimum group count"}


def _candidate(tmp_path, monkeypatch):
    root, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch, campaign=True)
    stage = root / "stage-10"
    files = {"method_checks.py": (stage / "experiment/method_checks.py").read_text()}
    files["main.py"] = f"""import json
from pathlib import Path
p = Path({str(sample)!r})
assert p.read_bytes()
values = list(range(3))
count = len(values[:1])
Path('data_manifest.json').write_text(json.dumps([{{'id': 'D', 'path': str(p)}}]))
if count < 2:
    Path('outputs').mkdir(exist_ok=True)
    Path('outputs/results.json').write_text(json.dumps({{'checks': {{'eligible': {_result(False)!r}}}}}))
else:
    print('score: 2')
    Path('results.json').write_text(json.dumps({{'score': 2, 'eligible': {_result(True)!r}, 'hypothesis_supported': False}}))
"""
    (stage / "experiment/main.py").write_text(files["main.py"])
    return root, cfg, _protocol(plan), stage, files


def _repair(**extra):
    return {
        "action": "repair",
        "cause": "unintended slice",
        "file": "main.py",
        "quote": "count = len(values[:1])",
        "correction": "read the registered population",
        "verification": "unchanged minimum",
        **extra,
    }


@pytest.mark.parametrize(
    "reply",
    [
        {"action": "hold", "cause": "insufficient"},
        _repair(quote="unverified line"),
        _repair(file="method_checks.py"),
        {},
    ],
)
def test_misplaced_veto_cannot_be_treated_as_missing_print_or_formal_stop(tmp_path, monkeypatch, reply):
    root, cfg, plan, stage, files = _candidate(tmp_path, monkeypatch)
    calls = []

    def assess(llm, system, payload, **kw):
        calls.append(payload)
        return reply

    monkeypatch.setattr(review, "ask_json", assess)
    with pytest.raises(review.ValidationHold, match="试跑准入停止"):
        ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert calls[0]["report_path"] == "outputs/results.json"
    assert calls[0]["report"]["checks"]["eligible"]["passed"] is False
    execution = read_json(stage / "experiment/.rc-validation/execution.json")
    assert "没有有限" not in execution["failure"] and "禁止" in execution["failure"]
    assert not scientific_stop(root)
    assert review_state.disposition(root, 10) == "awaiting_new_evidence"
    assert not (stage / "execution_acceptance.json").exists()
    assert not ec._tree(root, cfg).best()
    with pytest.raises(review.ValidationHold):
        ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert len(calls) == 1
    (path,) = (root / "validation_reviews").glob("*/report.json")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == execution["validation_stop"]["sha256"]
    path.write_text("{}")
    assert review_state.disposition(root, 10) == "invalid_review"


def test_evidence_bound_repair_cannot_replace_the_next_full_acceptance(tmp_path, monkeypatch):
    root, cfg, plan, stage, files = _candidate(tmp_path, monkeypatch)
    asked, audited = [], []

    def assess(*args, **kw):
        asked.append(args)
        return _repair()

    def audit(files, plan, source, llm, *, observations):
        audited.append(observations)
        return {"ok": True, "issues": [], "code_hash": ec.digest(files), "source_hash": ec.digest(source)}

    monkeypatch.setattr(review, "ask_json", assess)
    monkeypatch.setattr(ec, "audit_implementation", audit)
    for _ in range(2):
        with pytest.raises(ec.ExecutionContractError, match="read the registered population"):
            ec.accept_final_code(files, plan, cfg, root, stage, object())
        assert not (stage / "execution_acceptance.json").exists()
    assert len(asked) == 1 and len(review.records(root)) == 1
    assert not audited and not review_state.disposition(root, 10)
    files["main.py"] = files["main.py"].replace("values[:1]", "values")
    (stage / "experiment/main.py").write_text(files["main.py"])
    (root / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan))
    node = ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert node and len(audited) == 1
    assert audited[0]["prior_validation_repairs"][0]["quote"] == _repair()["quote"]
    assert read_json(stage / "experiment/.rc-validation/execution.json")["failure"] == ""
    assert not ec._tree(root, cfg).best()  # still requires a formal execution
    workspace = stage / "experiment"
    assert ec.verify_accepted_code(workspace, root) == plan
    for name in ("validation_result.json", "method_tests.json", "execution.json", "data_receipts.json"):
        original = workspace / ".rc-validation" / name
        data = original.read_bytes()
        original.write_text("{}")
        with pytest.raises(ec.ExecutionContractError, match="试跑"):
            ec.verify_accepted_code(workspace, root)
        original.write_bytes(data)
    (receipt,) = (root / "validation_reviews").glob("*/decision.json")
    receipt.unlink()
    with pytest.raises(ec.ExecutionContractError, match="试跑"):
        ec.verify_accepted_code(workspace, root)


@pytest.mark.parametrize("nested", [True, False])
def test_explicit_negative_beats_conflicting_success_and_survives_formal_failure(
    tmp_path, monkeypatch, nested
):
    root, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch, campaign=True)
    project = result_path(root, node).parent
    value = {"eligible": _result(True), "score": 2}
    target = project / "results.json"
    if nested:
        write_json(target, value)
        target = project / "outputs/results.json"
    write_json(target, {**value, "checks": {"eligible": _result(False)}})
    _, failure, raw = ec.accept_formal_result(
        SandboxResult(1, "score: 2", "failure", 1.0, {}),
        project,
        config=cfg,
        run_dir=root,
        plan=_protocol(plan),
        metric_key="score",
        tree=ec._tree(root, cfg),
        node=node,
        accepted_dir=root / "stage-10",
        output_dir=root / "stage-12",
    )
    assert "停止" in failure and raw == target.read_bytes() and scientific_stop(root)
    assert outcome._stop_receipt(root)["results_sha256"] == hashlib.sha256(raw).hexdigest()
    assert not ec._tree(root, cfg).best()


def test_wrong_place_never_authorizes_a_positive_or_reads_a_link(tmp_path):
    root = tmp_path / "root"
    target = root / "outputs/results.json"
    write_json(target, {"eligible": _result(True), "score": 2})
    report, reason, problems = ec.inspect_reports(root, root, _protocol(), full=True)
    assert not report and not reason and problems
    target.rename(tmp_path / "other.json")
    target.symlink_to(tmp_path / "other.json")
    report, reason, problems = ec.inspect_reports(root, root, _protocol(), full=False)
    assert not report and not reason and problems
    assert observed_checks({"checks": {"eligible": _result(True)}}, _protocol(), full=True)[1]
    assert observed_checks(
        {"eligible": _result(True), "hypothesis_supported": False}, _protocol(), full=True
    ) == ("", [])


@pytest.mark.parametrize("alias", ["literal", "dot", "duplicate", "dotted_parent", "mixed"])
def test_registered_negative_alias_always_precedes_a_success(alias):
    plan = _protocol()
    plan["protocol_actions"]["independence"]["result_key"] = "checks/eligible"
    value = {"checks": {"eligible": _result(True)}}
    negative = _result(False)
    if alias == "literal":
        value["checks/eligible"] = negative
    elif alias == "dot":
        value["checks.eligible"] = negative
    elif alias == "duplicate":
        value["checks"]["checks"] = {"eligible": negative}
    elif alias == "dotted_parent":
        value["checks.checks.eligible"] = negative
    elif alias == "mixed":
        value["checks"]["checks/eligible"] = negative
    for full in (True, False):
        stopped, problems = observed_checks(value, plan, full=full)
        assert stopped and problems


@pytest.mark.parametrize("approval", [True, False])
def test_lost_review_cannot_resample_or_change_the_cited_source_by_comment(tmp_path, monkeypatch, approval):
    root, cfg, plan, stage, files = _candidate(tmp_path, monkeypatch)

    def lost(*args, **kwargs):
        raise RuntimeError("transport lost")

    monkeypatch.setattr(review, "ask_json", lost)
    with pytest.raises(RuntimeError, match="transport lost"):
        ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert review_state.disposition(root, 10) == "diagnostic_repair"
    monkeypatch.setattr(ec, "validate_workspace", lambda *a, **k: pytest.fail("repeated measurement"))
    files["main.py"] += "# unrelated changes\n"
    files["other.py"] = "x = 123\n"
    responses = []

    def completed(llm, system, payload, **kwargs):
        responses.append(payload)
        return _repair() if approval else {"action": "hold", "cause": "no data"}

    monkeypatch.setattr(review, "ask_json", completed)
    for _ in range(2):
        with pytest.raises(ec.ExecutionContractError if approval else review.ValidationHold):
            ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert len(responses) == 1 and "other.py" not in responses[0]["files"]
    assert responses[0]["report"]["checks"]["eligible"]["passed"] is False


def test_crash_after_review_reply_uses_exact_veto_once(tmp_path, monkeypatch):
    root, cfg, plan, stage, files = _candidate(tmp_path, monkeypatch)

    class Exit(BaseException):
        pass

    def interrupt(path, value):
        write_json(path, value)
        if path.name == "reply.json":
            raise Exit()

    with monkeypatch.context() as m:
        m.setattr(review, "write_json", interrupt)
        m.setattr(review, "ask_json", lambda *a, **k: {"action": "hold", "cause": "veto"})
        with pytest.raises(Exit):
            ec.accept_final_code(files, plan, cfg, root, stage, object())
    monkeypatch.setattr(ec, "validate_workspace", lambda *a, **k: pytest.fail("reran after veto"))
    monkeypatch.setattr(review, "ask_json", lambda *a, **k: pytest.fail("revoted after veto"))
    with pytest.raises(review.ValidationHold, match="veto"):
        ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert review_state.disposition(root, 10) == "awaiting_new_evidence"


@pytest.mark.parametrize("source", ["results.json", "outputs/results.json"])
@pytest.mark.parametrize("delegated", [False, True])
def test_registered_foreground_stop_preserves_exact_original_after_teardown(
    tmp_path, monkeypatch, source, delegated
):
    root, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch, campaign=delegated)
    project = root / "temporary"
    write_json(project / source, {"eligible": _result(False), "score": 2})
    raw = (project / source).read_bytes()
    _, failure, _ = ec.accept_formal_result(
        SandboxResult(0, "score: 2", "", 1.0, {}),
        project,
        config=cfg,
        run_dir=root,
        plan=_protocol(plan),
        metric_key="score",
        tree=ec._tree(root, cfg),
        node=node,
        accepted_dir=root / "stage-10",
        output_dir=root / "stage-12",
    )
    (project / source).unlink()
    assert "停止" in failure and not ec._tree(root, cfg).best()
    assert outcome._stop_receipt(root)["results_sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("fail_at", ["dry", "formal", "pass"])
def test_registered_linear_path_checks_before_full_execution_and_keeps_negative_results(
    tmp_path, monkeypatch, fail_at
):
    from researchclaw.pipeline.stage_impls._execution import _registered_candidate

    root, sample, cfg, plan, _ = _fixture(tmp_path, monkeypatch, campaign=False)
    plan = _protocol(plan)
    (root / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan))
    stage = root / "stage-13"
    workspace = stage / "experiment_v1"
    workspace.mkdir(parents=True)
    files = {
        "method_checks.py": "assert 1 == 1\nprint('RC_METHOD_CHECKS_OK')\n",
        "main.py": f"""import os, json
from pathlib import Path
p = Path({str(sample)!r})
assert p.read_bytes()
Path('data_manifest.json').write_text(json.dumps([{{'id': 'D', 'path': str(p)}}]))
mode = 'dry' if os.getenv('RC_VALIDATION') == '1' else 'formal'
value = {_result(True)!r} if mode != {fail_at!r} else {_result(False)!r}
report = {{'eligible': value, 'hypothesis_supported': False}}
if value['passed']:
    print('score: 2')
    report['score'] = 2
Path('results.json').write_text(json.dumps(report))
""",
    }
    for name, body in files.items():
        (workspace / name).write_text(body)
    monkeypatch.setattr(
        review, "ask_json", lambda *a, **k: {"action": "hold", "cause": "not enough observations"}
    )
    monkeypatch.setattr(
        ec,
        "audit_implementation",
        lambda files, plan, source, llm, **kw: {"ok": True, "issues": [], "source_hash": ec.digest(source)},
    )
    record = {"iteration": 1}

    def execute():
        return _registered_candidate(
            files=files,
            workspace=workspace,
            stage_dir=stage,
            run_dir=root,
            config=cfg,
            llm=object(),
            plan=plan,
            record=record,
        )

    if fail_at == "pass":
        assert execute() == 2 and not record["ratchet_blocked"]
        tree = ec._tree(root, cfg)
        assert tree.best()["node"] == record["node"]
        target = result_path(root, record["node"])
        assert read_json(target)["hypothesis_supported"] is False
        write_json(target.parent / "outputs/results.json", {"eligible": _result(False)})
        assert tree.best() is None
        return
    with pytest.raises(review.ValidationHold):
        execute()
    if fail_at == "dry":
        assert not (stage / "acceptance_v1/sandbox").exists()
        assert review_state.disposition(root, 13) == "awaiting_new_evidence"
    else:
        assert record["method_accepted"] and outcome._stop_receipt(root)
        assert review_state.disposition(root, 13) == "scientific_stop"
    assert not ec._tree(root, cfg).best()


@pytest.mark.parametrize("bad", ["NaN", "1e999", '0,"score":2'])
@pytest.mark.parametrize("phase", ["dry", "formal"])
def test_invalid_number_or_duplicate_key_cannot_remove_an_explicit_veto(tmp_path, monkeypatch, bad, phase):
    raw = ('{"eligible":{"passed":false,"observed":1,"reason":"low"},"score":' + bad + "}").encode()
    root, sample, cfg, base, node = _fixture(tmp_path, monkeypatch, campaign=True)
    plan = _protocol(base)
    if phase == "formal":
        project = root / "temporary"
        project.mkdir()
        (project / "results.json").write_bytes(raw)
        _, failure, _ = ec.accept_formal_result(
            SandboxResult(0, "score: 2", "", 1.0, {}),
            project,
            config=cfg,
            run_dir=root,
            plan=plan,
            metric_key="score",
            tree=ec._tree(root, cfg),
            node=node,
            accepted_dir=root / "stage-10",
            output_dir=root / "stage-12",
        )
        assert "停止信号" in failure
        assert (root / "formal_holds" / (hashlib.sha256(raw).hexdigest() + ".json")).read_bytes() == raw
    else:
        stage = root / "stage-10"
        files = {
            "main.py": f"from pathlib import Path\nPath('results.json').write_bytes({raw!r})\nprint('score: 2')\n",
            "method_checks.py": (stage / "experiment/method_checks.py").read_text(),
        }
        (stage / "experiment/main.py").write_text(files["main.py"])
        monkeypatch.setattr(
            review, "ask_json", lambda *a, **k: pytest.fail("ambiguous veto cannot be voted away")
        )
        with pytest.raises(review.ValidationHold):
            ec.accept_final_code(files, plan, cfg, root, stage, object())
        (original,) = (root / "validation_reviews").glob("*/report.json")
        assert original.read_bytes() == raw
    assert review_state.disposition(root, 12) == "awaiting_new_evidence"
    assert not scientific_stop(root)
    assert not ec._tree(root, cfg).best()
    assert not ec.inspect_reports(root / "absent", root, plan, full=True)[0]


@pytest.mark.parametrize("fault", ["manifest", "content", "node"])
def test_stage12_rechecks_accepted_inputs_before_any_full_invocation(tmp_path, monkeypatch, fault):
    from researchclaw.pipeline.stage_impls import _execution
    from researchclaw.adapters import AdapterBundle
    from researchclaw.pipeline.stages import StageStatus

    root, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch, campaign=True)
    stage = root / "stage-12"
    stage.mkdir()
    if fault == "manifest":
        with (sample.parent / "data_manifest.json").open("a") as f:
            f.write(" ")
    elif fault == "content":
        sample.write_bytes(b"unexpected change")
    else:
        path = root / "stage-10/execution_acceptance.json"
        write_json(path, {**read_json(path), "node": "n999"})
    monkeypatch.setattr(
        "researchclaw.experiment.factory.create_sandbox",
        lambda *a, **k: pytest.fail("must not launch or consume a formal observation"),
    )
    result = _execution._execute_experiment_run(stage, root, cfg, AdapterBundle())
    assert result.status == StageStatus.FAILED and "正式执行前" in result.error
    assert review_state.disposition(root, 12) == "awaiting_new_evidence" and not scientific_stop(root)
    assert not ec._tree(root, cfg).best()


@pytest.mark.parametrize("cut", ["before", "after", "missing", "foreign"])
def test_interruption_before_sealing_reopens_only_the_original_measurement(tmp_path, monkeypatch, cut):
    from researchclaw.worker import jobs

    root, cfg, plan, stage, files = _candidate(tmp_path, monkeypatch)

    class LostProcess(BaseException):
        pass

    original = review.seal

    def interrupted(*args):
        if cut == "after":
            original(*args)
        raise LostProcess()

    with monkeypatch.context() as m:
        m.setattr(review, "seal", interrupted)
        with pytest.raises(LostProcess):
            ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert review_state.disposition(root, 10) == "diagnostic_repair"
    assert review_state.disposition(root, 14) == "invalid_review"
    active = root / ".validation_trials/pending.json"
    stored = read_json(active)
    item = stored["trial"]
    target = active.parent / item["node"] / item["project"] / "outputs/results.json"
    original_bytes = target.read_bytes()

    # A worker always archives the old stage directory after losing its child.
    history = jobs.archive_resume_outputs(root, 10)
    assert (
        history / "stage-10/experiment/.rc-validation/validation_stop.json"
    ).read_bytes() == original_bytes
    (stage / "experiment").mkdir(parents=True)
    for path, body in files.items():
        (stage / "experiment" / path).write_text(body)
    if cut == "missing":
        target.unlink()
    if cut == "foreign":
        item["run_id"] = "foreign"
        write_json(active, stored)
    calls = []

    def decide(llm, system, request, **kw):
        calls.append(request)
        return {"action": "hold", "cause": "insufficient inputs"}

    monkeypatch.setattr(review, "ask_json", decide)
    monkeypatch.setattr(ec, "validate_workspace", lambda *a, **k: pytest.fail("no resampling"))
    with pytest.raises(review.ValidationHold):
        ec.accept_final_code(files, plan, cfg, root, stage, object())
    if cut in ("before", "after"):
        assert len(calls) == 1 and calls[0]["report_hash"] == hashlib.sha256(original_bytes).hexdigest()
        assert not active.exists()
    else:
        assert not calls
    assert review_state.disposition(root, 10) in ("invalid_review", "awaiting_new_evidence")


def test_timeout_keeps_both_budgets_and_required_comparisons(tmp_path, monkeypatch):
    from types import SimpleNamespace

    root, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch)
    workspace = root / "stage-10/experiment"
    sandbox = SimpleNamespace(_run_counter=0, workdir=tmp_path / "sandbox")

    def fake(*args, **kwargs):
        sandbox._run_counter += 1
        if sandbox._run_counter == 1:
            return SandboxResult(0, "RC_METHOD_CHECKS_OK", "", 0.1, {})
        return SandboxResult(-1, "", "", 2.0, {}, timed_out=True)

    sandbox.run_project = fake
    monkeypatch.setattr("researchclaw.experiment.factory.create_sandbox", lambda *a: sandbox)
    assert ec.validate_workspace(workspace, timeout=2, plan=plan) == 1
    detail = read_json(workspace / ".rc-validation/execution.json")
    assert detail["timeout_sec"] == 2 and detail["timed_out"] is True
    assert "试跑在 2 秒" in detail["failure"] and "不能移除对照" in detail["failure"]


@pytest.mark.parametrize("input_kind", ["unmanaged", "symlink", "identical_bytes"])
def test_trial_path_keeps_the_same_target_and_bytes_before_and_after_execution(
    tmp_path, monkeypatch, input_kind
):
    from dataclasses import replace
    from researchclaw.data_acquisition.manifest import Manifest
    from tests.test_formal_execution_evidence import _entry

    root, sample, cfg, plan, _ = _fixture(tmp_path, monkeypatch, campaign=True)
    stage = root / "stage-10"
    if input_kind == "unmanaged":
        actual = sample
        (sample.parent / "data_manifest.json").unlink()
        cfg.experiment = replace(
            cfg.experiment, execution_check=replace(cfg.experiment.execution_check, data_base="")
        )
    else:
        other = sample.with_name("second.bin")
        other.write_bytes(sample.read_bytes() if input_kind == "identical_bytes" else b"second")
        registry = Manifest(sample.parent)
        registry.add_file("second", other, kind="test", source_url="fixture", license="test")
        registry.save()
        actual = sample.with_name("latest")
        actual.symlink_to(sample)
    files = {
        "main.py": _entry(actual),
        "method_checks.py": (stage / "experiment/method_checks.py").read_text(),
    }
    (stage / "experiment/main.py").write_text(files["main.py"])
    node = ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert ec.verify_formal_inputs(root, cfg, plan, stage, node=node) == node
    assert read_json(stage / "execution_acceptance.json")["trial_inputs"][0]["resolved_path"] == str(sample)
    if input_kind == "unmanaged":
        sample.write_bytes(b"registered Input")
    else:
        actual.unlink()
        actual.symlink_to(other)
    project = root / "full"
    write_json(project / "data_manifest.json", [{"id": "D", "path": str(actual)}])
    error = ec.formal_data_failure(project, plan, cfg, root, stage, root / "stage-12", node)
    assert "试跑" in error and read_json(root / "stage-12/formal_data_receipts.json")["ok"] is False
    with pytest.raises(ec.ExecutionContractError, match="试跑"):
        ec.verify_formal_inputs(root, cfg, plan, stage, node=node)
    assert not scientific_stop(root) and review_state.disposition(root, 12) == "awaiting_new_evidence"


def test_input_change_during_formal_run_does_not_create_a_scientific_conclusion(tmp_path, monkeypatch):
    root, sample, cfg, plan, node = _fixture(tmp_path, monkeypatch, campaign=True)
    project = root / "full"
    write_json(project / "results.json", {"eligible": _result(False)})
    sample.write_bytes(b"modified")
    _, failure, _ = ec.accept_formal_result(
        SandboxResult(0, "", "", 2.0, {}),
        project,
        config=cfg,
        run_dir=root,
        plan=_protocol(plan),
        metric_key="score",
        tree=ec._tree(root, cfg),
        node=node,
        accepted_dir=root / "stage-10",
        output_dir=root / "stage-12",
    )
    assert "输入" in failure and not scientific_stop(root)
    assert review_state.disposition(root, 12) == "awaiting_new_evidence"


@pytest.mark.parametrize("change", ["full_only", "approval_missing", "intact"])
def test_veto_rechecks_registered_inputs_not_read_in_the_trial(tmp_path, monkeypatch, change):
    from researchclaw.data_acquisition.manifest import Manifest
    from tests.test_formal_execution_evidence import _entry

    root, sample, cfg, plan, _ = _fixture(tmp_path, monkeypatch, campaign=True)
    second = sample.with_name("full-only.bin")
    second.write_bytes(b"registered but read only during formal execution")
    registry = Manifest(sample.parent)
    registry.add_file("extra", second, kind="test", source_url="fixture", license="test", dataset_id="D")
    registry.save()
    stage = root / "stage-10"
    files = {
        "main.py": _entry(sample),
        "method_checks.py": (stage / "experiment/method_checks.py").read_text(),
    }
    node = ec.accept_final_code(files, plan, cfg, root, stage, object())
    assert ec.verify_formal_inputs(root, cfg, plan, stage, node=node) == node
    receipt = stage / "execution_acceptance.json"
    assert [r["resolved_path"] for r in read_json(receipt)["trial_inputs"]] == [str(sample)]
    if change == "full_only":
        second.write_bytes(b"replaced after launch")
    elif change == "approval_missing":
        receipt.unlink()
        sample.write_bytes(b"modified")
    project = root / "full"
    write_json(project / "results.json", {"first_check": {"passed": False, "reason": "not enough evidence"}})
    _, failure, _ = ec.accept_formal_result(
        SandboxResult(1, "", "stopped", 1.0, {}),
        project,
        config=cfg,
        run_dir=root,
        plan=plan,
        metric_key="score",
        tree=ec._tree(root, cfg),
        node=node,
        accepted_dir=stage,
        output_dir=root / "stage-12",
    )
    assert failure and not ec._tree(root, cfg).best()
    if change == "intact":
        assert scientific_stop(root) and outcome._stop_receipt(root)["node"] == node
    else:
        assert not scientific_stop(root)
        assert review_state.disposition(root, 12) == "awaiting_new_evidence"
        hold = read_json(root / "formal_recovery_hold.json")
        assert hold["report_sha256"] == hashlib.sha256((project / "results.json").read_bytes()).hexdigest()
