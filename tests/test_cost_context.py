"""A cost query, budget warning or model event belongs to exactly one run."""

import pytest

from researchclaw.cost_tracker import CostTracker, get_global_tracker, tracked_run
from researchclaw.hitl.cost_guard import CostGuard
from researchclaw.llm.client import LLMResponse
from researchclaw.pipeline.activity import emit, observed_run, read_activity


def _charge(tracker, tokens):
    tracker.record(LLMResponse(content="ok", model="fixture", prompt_tokens=tokens,
                               completion_tokens=tokens), [])


def test_explicit_run_wins_over_current_budget_context(tmp_path):
    other = tmp_path / "other"
    _charge(CostTracker(other), 200)
    guard = CostGuard(budget_usd=0.005)

    @tracked_run
    def check(*, run_dir):
        current = get_global_tracker()
        assert get_global_tracker(run_dir) is current
        _charge(current, 100)
        assert guard.check().total_usd == pytest.approx(0.003)
        assert guard.check(other).over_budget
        assert get_global_tracker() is current
        assert guard.check(tmp_path / "empty").total_usd == 0
        assert guard.check(run_dir).total_usd == pytest.approx(0.003)
        unlimited = CostGuard(budget_usd=0).check(other)
        assert unlimited.total_usd == pytest.approx(0.006)
        assert not unlimited.over_budget

    check(run_dir=tmp_path / "current")


def test_budget_warning_deduplicates_per_project(tmp_path):
    guard = CostGuard(budget_usd=0.005, thresholds=(0.5,))

    @tracked_run
    def check(*, run_dir):
        _charge(get_global_tracker(), 100)
        assert guard.should_pause()
        assert not guard.should_pause(run_dir)

    check(run_dir=tmp_path / "a")
    check(run_dir=tmp_path / "b")


def test_nested_tracked_work_restores_activity_and_cost_even_on_error(tmp_path):
    @tracked_run
    def child(*, run_dir):
        _charge(get_global_tracker(), 200)
        emit("model", "child")
        raise RuntimeError("fixture")

    @tracked_run
    @observed_run
    def parent(*, run_dir):
        before = get_global_tracker()
        with pytest.raises(RuntimeError, match="fixture"):
            child(run_dir=tmp_path / "child")
        assert get_global_tracker() is before
        _charge(before, 100)
        emit("model", "parent")

    parent(run_dir=tmp_path / "parent")
    assert get_global_tracker().path is None
    emit("model", "outside")
    for project, amount in (("parent", 0.003), ("child", 0.006)):
        root = tmp_path / project
        assert CostTracker(root).total_cost_usd == pytest.approx(amount)
        events = read_activity(root)["events"]
        assert [e["title"] for e in events if e["kind"] == "model"] == [project]
        assert sum(e["kind"] == "run" for e in events) == (2 if project == "parent" else 0)
