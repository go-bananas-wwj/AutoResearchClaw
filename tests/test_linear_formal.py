"""A cooperative project must resume the original admitted candidate before any new proposal."""

from types import SimpleNamespace

import pytest
import yaml

from researchclaw.experiment.sandbox import SandboxResult
from researchclaw.pipeline import execution_contract as contract, linear_formal
from researchclaw.pipeline.validation_review import ValidationHold
from researchclaw.research_loop.common import write_json
from researchclaw.worker import formal_watch, jobs, outcome, review_state
from tests.test_formal_execution_evidence import _fixture, _entry
from tests.test_validation_review import _protocol, _result


class Exit(BaseException):
    pass


def _admitted(tmp_path, monkeypatch, stop, at):
    import researchclaw.experiment.factory as factory

    root, sample, config, plan, _ = _fixture(tmp_path, monkeypatch)
    plan = _protocol(plan)
    (root / "stage-09/exp_plan.yaml").write_text(yaml.safe_dump(plan))
    stage = root / "stage-13"
    workspace = stage / "experiment_v1"
    workspace.mkdir(parents=True)
    files = {
        "main.py": _entry(sample)
        + f"Path('results.json').write_text(json.dumps({{'eligible': {_result(True)!r},'score':2}}))\n",
        "method_checks.py": "assert 3 > 2\nprint('RC_METHOD_CHECKS_OK')\n",
    }
    for name, text in files.items():
        (workspace / name).write_text(text)
    monkeypatch.setattr(
        contract,
        "audit_implementation",
        lambda files, plan, source, llm, **kw: {
            "ok": True,
            "issues": [],
            "source_hash": contract.digest(source),
        },
    )
    actual = factory.create_sandbox
    launches = []

    def execute(source, *, run_key, state_root, timeout_sec):
        launches.append(run_key)
        path = state_root / run_key
        path.mkdir(parents=True)
        write_json(path / "results.json", {"eligible": _result(not stop), "score": 2})
        write_json(path / "data_manifest.json", [{"id": "D", "path": str(sample)}])
        return SandboxResult(0, "score: 2", "", 1.0, {})

    def sandbox(exp, directory):
        if directory.name == "sandbox" and ".linear_formal" in directory.parts:
            return SimpleNamespace(run_project_detached=execute)
        return actual(exp, directory)

    monkeypatch.setattr(factory, "create_sandbox", sandbox)
    record = {"iteration": 1}
    accept = contract.accept_formal_result

    def interrupt(*args, **kwargs):
        if at == "accepted":
            accept(*args, **kwargs)
        raise Exit()

    with monkeypatch.context() as m:
        m.setattr(contract, "accept_formal_result", interrupt)
        with pytest.raises(Exit):
            linear_formal.candidate(
                files=files,
                workspace=workspace,
                stage_dir=stage,
                run_dir=root,
                config=config,
                llm=object(),
                plan=plan,
                record=record,
            )
    (key,) = launches
    assert key.endswith(record["node"]) and formal_watch.matches_resume(root, key, 13)
    assert not formal_watch.matches_resume(root, key, 12)
    assert review_state.disposition(root, 14) == "invalid_review"
    jobs.archive_resume_outputs(root, 13)
    assert not stage.exists()
    monkeypatch.setattr(contract, "accept_final_code", lambda *a, **kw: pytest.fail("accepted twice"))
    monkeypatch.setattr(factory, "create_sandbox", lambda *a: pytest.fail("computed twice"))
    return root, stage, config, plan, key, record["node"]


@pytest.mark.parametrize("stop,at", [(True, "returned"), (False, "returned"), (False, "accepted")])
def test_linear_candidate_replay_after_result_does_not_resample(tmp_path, monkeypatch, stop, at):
    root, stage, config, plan, key, node = _admitted(tmp_path, monkeypatch, stop, at)
    tree = contract._tree(root, config)
    nodes = len(tree.nodes())
    if stop:
        with pytest.raises(ValidationHold):
            linear_formal.replay(root, stage, config, plan)
        assert outcome._stop_receipt(root)["node"] == node and tree.best() is None
    else:
        records = linear_formal.replay(root, stage, config, plan)
        assert records[0]["node"] == node and records[0]["metric"] == 2
        assert tree.best()["node"] == node
        assert not formal_watch.matches_resume(root, key, 13)
        jobs.archive_resume_outputs(root, 13)
        assert linear_formal.replay(root, stage, config, plan) == records
    assert len(tree.nodes()) == nodes


@pytest.mark.parametrize("tamper", ["result", "plan", "return", "intent"])
def test_linear_candidate_drift_never_creates_fresh_node(tmp_path, monkeypatch, tamper):
    root, stage, config, plan, key, node = _admitted(tmp_path, monkeypatch, True, "returned")
    step = root / ".linear_formal/step-0001"
    if tamper == "result":
        write_json(root / ".formal_runs" / key / "results.json", {"eligible": _result(True), "score": 3})
    elif tamper == "plan":
        plan["protocol_actions"] = {}
    elif tamper == "return":
        (step / "returned.json").unlink()
    else:
        write_json(step / "intent.json", {"node": "wrong"})
    with pytest.raises(ValidationHold):
        linear_formal.replay(root, stage, config, plan)
    assert (root / "formal_recovery_hold.json").exists() and not contract._tree(root, config).best()
