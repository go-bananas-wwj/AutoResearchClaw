import hashlib

from researchclaw.research_loop.interface_review import grounded
from researchclaw.research_loop.round import _user_notes
from researchclaw.research_loop.common import round_dir
from researchclaw.research_loop.journal import journal
from researchclaw.pipeline.experiment_tree import ExperimentTree, GATES, result_path


def test_review_needs_two_distinct_exact_sources():
    reply = {"verdict": "implementation_error", "finding": "check", "test": "test",
             "evidence": [{"file": "a", "quote": "exact source"}, {"file": "b", "quote": "other quote"}]}
    assert grounded(reply, {"a": "exact source", "b": "other quote"})
    assert not grounded(reply, {"a": "exact source", "b": "missing"})
    reply["evidence"][1] = reply["evidence"][0]
    assert not grounded(reply, {"a": "exact source"})


def test_ai_advice_is_not_user_input(tmp_path):
    directory = round_dir(tmp_path, 2)
    (directory / "advisor_note_independent_abcd.md").write_text("reviewer input")
    (directory / "advisor_note_user_123.md").write_text("person")
    assert len(_user_notes(tmp_path, 2)) == 1
    assert "person" in _user_notes(tmp_path, 2)[0]
    assert "reviewer input" in _user_notes(tmp_path, 2, independent=True)[0]
    assert journal(tmp_path)["rounds"][-1]["user_notes"] == ["person"]


def test_stopped_formal_node_is_not_eligible_even_with_positive_score(tmp_path):
    tree = ExperimentTree(tmp_path, "maximize")
    node = tree.add({"main.py": "pass"}, action="implement", parent=None, stage=10)["id"]
    for gate in GATES:
        tree.gate(node, gate, True)
    path = result_path(tmp_path, node)
    path.parent.mkdir(parents=True)
    path.write_text('{"score":1,"stopped":true,"audit_only":true}')
    tree.set_metric(node, 1, metric_key="score", results_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    assert tree.results_intact(tree.node(node))
    assert not tree.promote(node)[0]
    assert tree.best() is None
