from copy import deepcopy

import pytest

from researchclaw.pipeline.plan_revision import apply_updates, bind_quotes, excerpts


def test_model_selected_source_is_exact_and_unrelated_fields_are_preserved():
    source = {"sample": "first sentence。second sentence"}
    bank = excerpts(source)
    original = {"method_requirements": [{"source_quote": "bad"}], "keep": {"nested": 1}}
    plan = apply_updates(original, {"updates": [
        {"path": ["method_requirements", 0, "source_quote"], "value": "Q2"}]})
    bind_quotes(plan, bank)
    assert plan["method_requirements"][0]["source_quote"] == "second sentence"
    assert original["method_requirements"][0]["source_quote"] == "bad"
    assert original["keep"] == plan["keep"]


@pytest.mark.parametrize("path", [["protocol_review"], ["benchmark_protocol", "x"], [],
                                  ["array", -1], ["array", True], ["not_found", "x"]])
def test_atomic_patch_refuses_unbound_or_immutable_paths(path):
    plan = {"array": [1], "benchmark_protocol": {"x": "original"}}
    before = deepcopy(plan)
    with pytest.raises(ValueError):
        apply_updates(plan, {"updates": [{"path": ["array", 0], "value": 2}, {"path": path, "value": 3}]})
    assert plan == before
