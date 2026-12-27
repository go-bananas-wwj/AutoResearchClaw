from copy import deepcopy

import pytest

from researchclaw.pipeline.plan_revision import apply_updates, bind_quotes, excerpts


def test_model_selected_source_is_exact_and_unrelated_fields_are_preserved():
    source = {"sample": "first sentence。second sentence"}
    bank = excerpts(source)
    original = {"method_requirements": [{"source_quote": "bad"}], "keep": {"nested": 1}}
    plan = apply_updates(
        original, {"updates": [{"path": ["method_requirements", 0, "source_quote"], "value": "Q2"}]}
    )
    bind_quotes(plan, bank)
    assert plan["method_requirements"][0]["source_quote"] == "second sentence"
    assert original["method_requirements"][0]["source_quote"] == "bad"
    assert original["keep"] == plan["keep"]


@pytest.mark.parametrize(
    "path",
    [
        ["protocol_review"],
        ["benchmark_protocol", "x"],
        [],
        ["array", -1],
        ["array", True],
        ["not_found", "x"],
    ],
)
def test_atomic_patch_refuses_unbound_or_immutable_paths(path):
    plan = {"array": [1], "benchmark_protocol": {"x": "original"}}
    before = deepcopy(plan)
    with pytest.raises(ValueError):
        apply_updates(plan, {"updates": [{"path": ["array", 0], "value": 2}, {"path": path, "value": 3}]})
    assert plan == before


def test_identical_envelope_prefix_is_normalized_once_without_mutating_either_input():
    original = {"methods": [{"value": i} for i in range(15)]}
    request = {
        "updates": [{"path": ["current_plan", "methods", i, "value"], "value": i + 1} for i in range(15)]
    }
    before = deepcopy([original, request])
    plan = apply_updates(original, request)
    assert [r["value"] for r in plan["methods"]] == list(range(1, 16))
    assert [original, request] == before


@pytest.mark.parametrize(
    "path",
    [
        [],
        ["current_plan", "methods"],
        ["result_contract"],
        ["protocol_review", "verdict"],
        ["benchmark_protocol", "x"],
        ["methods", True],
        ["methods", 3],
    ],
)
def test_envelope_prefix_cannot_relax_frozen_fields_or_bad_indexes(path):
    original = {
        "methods": [0],
        "benchmark_protocol": {"x": 2},
        "result_contract": "frozen",
        "protocol_review": {"verdict": "stop"},
    }
    before = deepcopy(original)
    request = {
        "updates": [
            {"path": ["current_plan", "methods", 0], "value": 1},
            {"path": ["current_plan", *path], "value": 2},
        ]
    }
    with pytest.raises(ValueError):
        apply_updates(original, request)
    assert original == before


def test_mixed_envelopes_are_ambiguous_and_not_partially_applied():
    original = {"a": 0, "b": 1}
    with pytest.raises(ValueError):
        apply_updates(
            original, {"updates": [{"path": ["current_plan", "a"], "value": 1}, {"path": ["b"], "value": 2}]}
        )
    assert original == {"a": 0, "b": 1}


def test_invalid_response_does_not_discard_last_independent_coverage_findings(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import json
    from researchclaw.config import ExperimentConfig
    from researchclaw.pipeline import execution_contract as ec
    from tests.test_execution_contract import plan_fixture

    plan, resources, source = plan_fixture()
    plan["protocol_actions"] = {
        "stop_rule": {"result_key": "check", "procedure": "test", "reject_if": "unclear"}
    }
    source.update(
        required_protocol_actions={"stop_rule": "measured condition"},
        benchmark_protocol={"metric": "score"},
        protocol_review={"verdict": "proceed"},
    )
    config = SimpleNamespace(
        experiment=ExperimentConfig(metric_key="score", metric_direction="minimize"),
        llm=SimpleNamespace(primary_model="fake"),
    )
    monkeypatch.setattr(ec, "ensure_real_data", lambda *args: None)
    monkeypatch.setattr(ec, "measure_resources", lambda *args: resources)
    monkeypatch.setattr(ec, "confirmed_method", lambda *args: source)
    issue = "missing concrete decision rule"
    outputs = iter(
        [
            json.dumps(plan),
            json.dumps({"ok": False, "issues": [issue]}),
            '{"updates":[bad-json',
            json.dumps(
                {
                    "updates": [
                        {
                            "path": ["current_plan", "protocol_actions", "stop_rule", "reject_if"],
                            "value": "fixed by the model",
                        }
                    ]
                }
            ),
            json.dumps({"ok": True, "issues": []}),
        ]
    )
    prompts = []

    def reply(llm, system, user, *args, **kwargs):
        prompts.append(json.loads(user))
        return SimpleNamespace(content=next(outputs), truncated=False)

    monkeypatch.setattr(ec, "_plan_chat", reply)
    result = ec.ground_plan({}, config, tmp_path, object())
    assert issue in prompts[3]["previous_errors"]
    assert any("格式" in s for s in prompts[3]["previous_errors"])
    assert result["protocol_actions"]["stop_rule"]["reject_if"] == "fixed by the model"
    assert result["protocol_review"] == source["protocol_review"]


@pytest.mark.parametrize(
    "scenario", ["before_review", "after_review", "bad_review", "changed_source", "changed_plan"]
)
def test_paid_planning_resumes_at_the_current_role_only(tmp_path, monkeypatch, scenario):
    from types import SimpleNamespace
    import json
    from researchclaw.config import ExperimentConfig
    from researchclaw.pipeline import execution_contract as ec, experiment_spec
    from tests.test_execution_contract import plan_fixture

    plan, resources, source = plan_fixture()
    cfg = SimpleNamespace(
        experiment=ExperimentConfig(metric_key="score", metric_direction="minimize"),
        llm=SimpleNamespace(primary_model="test"),
    )
    monkeypatch.setattr(ec, "ensure_real_data", lambda *a: None)
    monkeypatch.setattr(ec, "measure_resources", lambda *a: resources)
    monkeypatch.setattr(ec, "confirmed_method", lambda *a: source)
    calls = []

    def chat(client, system, prompt, limit):
        data = json.loads(prompt)
        role = "author" if "current_plan" in data else "review"
        calls.append(role)
        if role == "review":
            assert "previous_errors" not in data and "review_history" not in data
            if scenario == "bad_review" and len(calls) == 2:
                return SimpleNamespace(content="not JSON")
            if scenario != "bad_review" and scenario != "after_review" and len(calls) == 2:
                raise InterruptedError()
            return SimpleNamespace(content='{"ok":true,"issues":[]}')
        return SimpleNamespace(content=json.dumps(plan))

    monkeypatch.setattr(ec, "_plan_chat", chat)

    def start():
        return ec.ground_plan({}, cfg, tmp_path, object())

    if scenario == "bad_review":
        assert start() == plan and calls == ["author", "review", "review"]
        return
    if scenario == "after_review":
        with monkeypatch.context() as crash:

            def interrupted(*args):
                raise InterruptedError()

            crash.setattr(experiment_spec, "write_spec", interrupted)
            with pytest.raises(InterruptedError):
                start()
    else:
        with pytest.raises(InterruptedError):
            start()
    if scenario == "changed_source":
        source["new_material"] = "new finding"
    if scenario == "changed_plan":
        path = tmp_path / "stage-09/execution_plan_review_0.json"
        record = json.loads(path.read_text())
        record["plan"]["topic"] = "silently replaced"
        path.write_text(json.dumps(record))
    assert start() == plan
    if scenario == "after_review":
        assert calls == ["author", "review"]
    elif scenario in ("changed_source", "changed_plan"):
        assert calls == ["author", "review", "author", "review"]
    else:
        assert calls == ["author", "review", "review"]


def test_repeated_unchanged_plan_cannot_receive_another_vote(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from researchclaw.pipeline import execution_contract as ec
    import json

    choices = [{"ok": False, "issues": ["evidence gap"]}, {"ok": True, "issues": []}]

    def chat(*args):
        return SimpleNamespace(content=json.dumps(choices.pop(0)))

    monkeypatch.setattr(ec, "_plan_chat", chat)
    folder = tmp_path / "stage-09"
    payload = {"plan": {"version": 1}}
    for i in range(2):
        assert ec._review_coverage(None, "test", payload, folder / f"coverage_{i}.json", {}) == [
            "evidence gap"
        ]
    assert len(choices) == 1
    payload["plan"]["version"] = 2
    assert ec._review_coverage(None, "test", payload, folder / "coverage_2.json", {}) == []
    assert not choices


def test_author_and_reviewer_receive_only_the_approved_sources(tmp_path):
    from researchclaw.pipeline.plan_revision import implementation_evidence
    from researchclaw.research_loop import protocol_review
    from researchclaw.ideation.store import fingerprint
    from researchclaw.research_loop.common import write_json
    from tests.test_public_data_projects import project

    root = tmp_path.resolve()
    proposal = project(root)
    proposal.update(review_scope="acquisition_v3", benchmark_protocol={"minimum": "fixture"})
    payload = protocol_review.materials(root, proposal)
    key = fingerprint([protocol_review.instructions_for(payload), payload])
    receipt = {
        "input_hash": key,
        "verdict": "proceed",
        "assessment": "fixture",
        "issues": [],
        "stop_rule": "stop if empty",
    }
    write_json(root / "protocol_reviews" / key / "review.json", receipt)
    write_json(root / "stage-09/data_plan.json", {**proposal, "protocol_review": receipt})
    source = {"result_contract": "protocol_checks_v1", "protocol_review": receipt}
    context = implementation_evidence(root, source)
    assert context["approved_acquisition"]["targets"] == proposal["targets"]
    assert context["approved_originals"]["p-1"]["fulltext"] == payload["original_sources"]["p-1"]
    assert implementation_evidence(root, source, text_budget=10)["approved_originals"]["p-1"]["excerpted"]
    assert not implementation_evidence(root, {})
    write_json(
        root / "stage-09/data_plan.json", {**proposal, "protocol_review": receipt, "limitations": ["changed"]}
    )
    with pytest.raises(ValueError):
        implementation_evidence(root, source)
