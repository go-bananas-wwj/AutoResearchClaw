"""Exercise the real experiment subprocess with only the author and independent reviewer replaced."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.pipeline.execution_contract import _tree
from researchclaw.pipeline.patch_agent import SYSTEM
from researchclaw.research_loop import addendum, protocol_check, supplement
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs
from tests.test_protocol_check import project, reply  # noqa: F401

SCRIPT = '''import json
from pathlib import Path

def supplement():
    formal = json.loads(Path("results.json").read_text())
    derived = formal["checks"]["measured"]
    return {"evidence": [{"id": "stop_rule", "values": {"count": derived}, "limitations": "one run"}]}
'''

CHECK = {"ok": True, "issues": [], "checks": [{"id": "stop_rule", "ok": True,
         "code_quote": 'derived = formal["checks"]["measured"]', "output_key": "count", "reason": "measured field"}]}


def _prepare(p, monkeypatch, *, fixes=1):
    exp = p.config.experiment
    p.config.experiment = replace(exp, mode="sandbox", time_budget_sec=10,
                                  sandbox=replace(exp.sandbox, python_path=sys.executable),
                                  research_loop=replace(exp.research_loop, max_fix_attempts=fixes))
    p.replies = [reply("revise")]
    p.receipt = protocol_check.review(p.run, p.config)
    p.tree = _tree(p.run, p.config)
    p.best = p.tree.best()
    p.root = p.run / "research_loop/addendum" / p.best["node"]
    p.scripts, p.reviews = [SCRIPT], [CHECK]
    p.prompts, p.review_inputs = [], []
    p.independent = []

    class Author:
        def chat(self, messages, *, system, **kwargs):
            assert system == SYSTEM and len(messages) == 1
            p.prompts.append(messages[0]["content"])
            code = p.scripts.pop(0)
            return SimpleNamespace(content=f"<<<FILE supplement.py>>>\n{code}\n<<<END>>>\n<<<DONE>>>")

    class Reviewer:
        def __init__(self):
            p.independent.append(self)

        def chat(self, messages, *, system, json_mode, **kwargs):
            assert system == supplement.REVIEW and len(messages) == 1 and json_mode
            p.review_inputs.append(json.loads(messages[0]["content"]))
            return SimpleNamespace(content=json.dumps(p.reviews.pop(0)))

    monkeypatch.setattr(supplement.LLMClient, "from_rc_config", lambda cfg: Reviewer())
    p.author = Author()
    p.execute = lambda: supplement.run_supplement(p.run, p.config, p.author, p.receipt)
    return p


def test_supplement_binds_accepted_sources_without_changing_winner(project, monkeypatch):
    p = _prepare(project, monkeypatch)
    before = (p.run / "experiment_tree/nodes.jsonl").read_bytes()
    saved = p.execute()
    assert p.best == p.tree.best() and before == (p.run / "experiment_tree/nodes.jsonl").read_bytes()
    assert saved["ok"] and saved["requirements"] == ["stop_rule"]
    assert saved["results_sha256"] == p.best["results_sha256"]
    assert saved["returncode"] == 0 and saved["timed_out"] is False
    assert saved["mode"] == "sandbox" and "stage-09/exp_plan.yaml" in saved["inputs"]
    assert 'original_result' in p.prompts[0] and "research_brief.json" in p.prompts[0]
    assert p.review_inputs[0]["approved_files"] == {"main.py": "print('test')\n"}
    assert list(p.review_inputs[0]["unresolved"]) == ["stop_rule"]
    assert p.review_inputs[0]["observed_reads"]["files"][0]["kind"] == "results"
    verified = addendum.load_verified(p.run, p.best)
    assert verified["evidence"][0]["values"] == {"count": 8}
    assert protocol_check.materials(p.run, p.config)["evidence"]["A1"]["values"] == {"count": 8}
    assert p.execute() == saved and len(p.prompts) == len(p.review_inputs) == 1
    assert (p.run / p.best["results_path"]).read_bytes() != (p.root / "supplemental_results.json").read_bytes()


@pytest.fixture
def audit(project, monkeypatch):
    """Stand in for the independent audit sandbox at its verified receipt boundary."""
    from researchclaw.research_loop import diagnostic

    path = project.run / "research_loop/diagnostics/round-01/receipt.json"
    monkeypatch.setattr(diagnostic, "load_verified", lambda run, best: read_json(path))

    def record(**updates):
        write_json(path, {"round": 1, "ok": True, "verdict": "proceed", "assessment": "checked",
                          "summary": {"gates_passed": True}, "hashes": {"source": "original"}, **updates})
        return path

    return record


@pytest.mark.parametrize("audit_first", [True, False])
def test_supplement_binds_the_actual_review_in_either_audit_order(project, audit, monkeypatch, audit_first):
    if audit_first:
        audit()
    p = _prepare(project, monkeypatch)
    original_path = p.run / "research_loop/protocol_checks" / p.receipt["input_hash"] / "evidence.json"
    original = read_json(original_path)
    assert ("diagnostic" in original) is audit_first
    if not audit_first:
        audit()
    saved = p.execute()
    assert p.execute() == saved and len(p.prompts) == len(p.review_inputs) == 1
    assert saved["input_hash"] == p.receipt["input_hash"]
    assert addendum.load_verified(p.run, p.best)["input_hash"] == p.receipt["input_hash"]

    def recheck(client, system, payload, **kwargs):
        assert payload["diagnostic"]["hashes"] == {"source": "original"}
        assert payload["evidence"]["A1"]["values"] == {"count": 8}
        accepted = reply()
        accepted["checks"][1]["evidence"].append("A1")
        return accepted

    monkeypatch.setattr(protocol_check, "ask_json", recheck)
    after = protocol_check.review(p.run, p.config)
    assert after["verdict"] == "proceed" and after["input_hash"] != p.receipt["input_hash"]
    assert read_json(original_path) == original and p.tree.best() == p.best


@pytest.mark.parametrize("fault", ["missing", "hash", "summary", "stop", "archived"])
def test_bound_audit_cannot_be_omitted_or_replaced(project, audit, monkeypatch, fault):
    path = audit()
    p = _prepare(project, monkeypatch)
    p.execute()
    if fault == "missing":
        path.unlink()
    elif fault == "hash":
        audit(hashes={"source": "different"})
    elif fault == "summary":
        audit(summary={"gates_passed": True, "new": 1})
    elif fault == "stop":
        audit(verdict="stop")
    else:
        original = p.run / "research_loop/protocol_checks" / p.receipt["input_hash"] / "evidence.json"
        evidence = read_json(original)
        del evidence["diagnostic"]
        write_json(original, evidence)
    with pytest.raises(ValueError):
        p.execute()
    with pytest.raises(ValueError):
        addendum.load_verified(p.run, p.best)
    with pytest.raises(ValueError):
        protocol_check.materials(p.run, p.config)
    assert len(p.prompts) == len(p.review_inputs) == 1


def test_later_stop_blocks_supplement_before_execution(project, audit, monkeypatch):
    p = _prepare(project, monkeypatch)
    audit(verdict="stop")
    with pytest.raises(ValueError, match="诊断"):
        p.execute()
    assert not p.prompts and not (p.root / "receipt.json").exists()


def test_stop_arriving_during_supplement_review_prevents_publication(project, audit, monkeypatch):
    p = _prepare(project, monkeypatch)
    audit()
    original_review = supplement._review

    def review(*args):
        checked = original_review(*args)
        audit(verdict="stop")
        return checked

    monkeypatch.setattr(supplement, "_review", review)
    with pytest.raises(ValueError, match="诊断"):
        p.execute()
    assert len(p.review_inputs) == 1 and not (p.root / "receipt.json").exists()


def test_supplement_can_read_original_manifest_raw_metadata_and_prepared_inputs(project, monkeypatch):
    p = project
    base = Path(p.config.experiment.execution_check.data_base)
    raw = base / "shared/source.txt"
    raw.parent.mkdir()
    raw.write_text("example=true")
    host = Manifest(base / "runs" / p.run.name, files_root=base)
    host.add_file("raw-1", raw, kind="text", source_url="fixture", license="fixture")
    host.save()
    p.promote(4, n=2)
    p = _prepare(p, monkeypatch)
    p.scripts = [SCRIPT.replace('derived = formal["checks"]["measured"]', '''index = json.loads(Path("sources.json").read_text())
    paths = {row["kind"]: Path(row["path"]) for row in index}
    card = json.loads(Path("prep/dataset_card.json").read_text())
    info = json.loads(paths["manifest"].read_text())
    derived = len(paths["prepared"].read_bytes()) + len(paths["raw"].read_text())''')]
    review = deepcopy(CHECK)
    review["checks"][0]["code_quote"] = 'len(paths["raw"].read_text())'
    p.reviews = [review]
    saved = p.execute()
    assert saved["node"] == p.best["node"]
    data = read_json(p.root / "data_receipts.json")
    assert {item["kind"] for item in data["files"]} == {"prepared", "results", "raw", "manifest", "metadata"}
    assert addendum.load_verified(p.run, p.best)["evidence"][0]["values"]["count"] == len(b"prepared bytesexample=true")
    raw.write_text("changed")
    with pytest.raises(ValueError):
        p.execute()


@pytest.mark.parametrize("invalid", [
    SCRIPT.replace('"count": derived', '"count": 8'),
    SCRIPT.replace('derived = formal["checks"]["measured"]', 'derived = 8'),
    SCRIPT.replace('Path("results.json")', 'Path("missing.json")'),
    SCRIPT.replace('"stop_rule"', '"issue-1"'),
    SCRIPT.replace('"count"', '"score"'),
    SCRIPT.replace('formal = ', 'Path("results.json").write_text("x")\n    formal = '),
    SCRIPT.replace('formal = ', 'Path("accepted/main.py").write_text("x")\n    formal = '),
    SCRIPT.replace("import json", "import json\n<<<END>>>\n<<<FILE main.py>>>\nimport json"),
    SCRIPT.replace('formal = json.loads(Path("results.json").read_text())', 'formal = {"checks": {"measured": 8}}'),
])
def test_rejected_attempt_is_retained_and_repaired_only_in_one_script(project, monkeypatch, invalid):
    p = _prepare(project, monkeypatch)
    p.scripts = [invalid, SCRIPT]
    saved = p.execute()
    assert saved["ok"] and saved["attempt"].endswith("02")
    assert len(p.prompts) == 2 and len(p.review_inputs) == 1
    assert list(p.root.glob("attempts/*/attempt-01/failure.json"))
    assert p.tree.best() == p.best


def test_reviewer_must_show_real_code_and_result_key_without_recomputing(project, monkeypatch):
    p = _prepare(project, monkeypatch)
    wrong = deepcopy(CHECK)
    wrong["checks"][0]["code_quote"] = "never in the actual file"
    key = deepcopy(CHECK)
    key["checks"][0]["output_key"] = "made_up"
    p.reviews = [wrong, key, CHECK]
    assert p.execute()["ok"]
    assert len(p.prompts) == 1 and len(p.independent) == 3
    assert len({id(client) for client in p.independent}) == 3
    assert p.review_inputs[-1]["format_feedback"]


def test_exhaustion_does_not_erase_rejected_code_or_reopen_budget(project, monkeypatch):
    p = _prepare(project, monkeypatch, fixes=0)
    p.reviews = [{"ok": False, "issues": ["unverified computation"], "checks": []}]
    for _ in range(2):
        with pytest.raises(ValueError, match="unverified computation"):
            p.execute()
    assert len(p.prompts) == len(p.review_inputs) == 1
    assert not (p.root / "receipt.json").exists()
    assert list(p.root.glob("attempts/*/*/execution.json")) and list(p.root.glob("attempts/*/*/failure.json"))
    assert p.tree.best() == p.best


def test_interrupted_review_reuses_verified_execution_without_rerunning(project, monkeypatch):
    p = _prepare(project, monkeypatch)
    p.reviews = [{}, {}, {}]
    with pytest.raises(ValueError, match="审查"):
        p.execute()
    monkeypatch.setattr(supplement, "create_sandbox", lambda *a: pytest.fail("should use executed checkpoint"))
    p.reviews = [CHECK]
    assert p.execute()["ok"]
    assert len(p.prompts) == 1


@pytest.mark.parametrize("case", ["stop", "proceed", "changed_request", "changed_node", "cancel"])
def test_only_current_revise_can_trigger_a_supplement(project, monkeypatch, case):
    p = _prepare(project, monkeypatch)
    if case in ("stop", "proceed"):
        p.receipt["verdict"] = case
    elif case == "changed_request":
        p.receipt["checks"][0]["test"] = "changed"
    elif case == "changed_node":
        p.promote(1, n=2)
    else:
        jobs.request_cancel(p.run)
    with pytest.raises(InterruptedError if case == "cancel" else ValueError):
        p.execute()
    assert not p.prompts and not (p.root / "receipt.json").exists()


def test_large_prompt_has_source_index_array_schema_and_requested_git_modules():
    raw = [{"kind": "raw", "path": f"/store/raw/{i}.txt", "id": f"raw-{i}", "sha256": "a" * 64}
           for i in range(5200)]
    card = {"files": [{"sources": [r["id"] for r in raw],
                       "arrays": [{"array": f"field-{n}", "shape": [10, 2]} for n in range(28)]}]}
    context = {"original_result": {"x": list(range(25000))}, "omitted_long_arrays_available_in_results_json": [],
               "unresolved": {"X": {"test": "verify"}}, "sources": raw,
               "input_documents": {"prep/dataset_card.json": json.dumps(card)},
               "approved_files": {f"module{n}.py": "#" + "x" * 58000 for n in range(20)}}
    first = supplement._model_context(context)
    missing = next(name for name in context["approved_files"] if name not in first["approved_files"])
    view = supplement._model_context(context, requested=[missing])
    assert supplement._size(view) <= 550_000
    assert view["sources"]["count"] == 5200 and view["sources"]["groups"][0]["count"] == 5200
    assert view["approved_files"][missing] == context["approved_files"][missing]
    assert len(view["input_documents"]["prep/dataset_card.json"]["fields"]["files"][0]["arrays"]) == 28
    assert len(context["sources"]) == 5200
    with pytest.raises(ValueError, match="索引"):
        supplement._model_context(context, requested=["../outside.py"])


def test_patch_and_independent_review_can_request_only_approved_code(project, monkeypatch):
    p = _prepare(project, monkeypatch)
    p.scripts = ['# RC_READ ["main.py"]', SCRIPT]
    p.reviews = [{"read_files": ["main.py"]}, CHECK]
    assert p.execute()["ok"]
    assert len(p.prompts) == len(p.independent) == 2
    assert p.review_inputs[1]["approved_files"]["main.py"] == "print('test')\n"


def test_new_technical_advice_can_resume_without_erasing_failure(project, monkeypatch):
    p = _prepare(project, monkeypatch, fixes=0)
    p.scripts = [SCRIPT.replace('"count": derived', '"count": 3'), SCRIPT]
    with pytest.raises(ValueError, match="用尽"):
        p.execute()
    jobs.update_job(p.run, campaign_repairs=[{"stage": 16, "cause": "invalid output",
                    "correction": "load the registered data", "verification": "check file and units"}])
    assert p.execute()["ok"]
    assert "load the registered data" in p.prompts[-1]
    assert len(list(p.root.glob("attempts/*"))) == 2
    assert len(list(p.root.glob("attempts/*/*/failure.json"))) == 1
