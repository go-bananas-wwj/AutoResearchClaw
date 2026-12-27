"""Delegated stages 14/15 must use a single currently accepted experiment."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from researchclaw.adapters import AdapterBundle
from researchclaw.pipeline import execution_contract as contract
from researchclaw.pipeline.experiment_tree import result_path
from researchclaw.pipeline.stage_impls import _analysis
from researchclaw.pipeline.stages import StageStatus
from researchclaw.research_loop import result_analysis as analysis
from researchclaw.research_loop.common import read_json, write_json
from researchclaw.worker import jobs
from tests.test_addendum import supplement  # noqa: F401
from tests.test_protocol_check import project  # noqa: F401


def valid(payload):
    return {
        "findings": [{"text": "当前结果与目标的关系仍需要结合方向解读。", "refs": ["R0"]}],
        "comparisons": [{"text": "分别核对基线和消融。", "refs": list(payload["evidence"])}],
        "limitations": [{"text": "不能外推。", "refs": ["R0"]}],
    }


class Reviewer:
    def __init__(self, generate=valid):
        self.requests = []
        self.generate = generate

    def chat(self, messages, *, system, json_mode, **kw):
        assert len(messages) == 1 and messages[0]["role"] == "user" and json_mode
        assert system == analysis.SYSTEM
        payload = json.loads(messages[0]["content"])
        self.requests.append(payload)
        return SimpleNamespace(content=json.dumps(self.generate(payload)))


def stage14(project, llm):
    return _analysis._execute_result_analysis(project.run / "stage-14", project.run, project.config,
                                              AdapterBundle(), llm=llm)


def decision(project):
    target = project.run / "stage-15"
    target.mkdir(exist_ok=True)
    return _analysis._execute_research_decision(target, project.run, project.config, AdapterBundle())


def test_formal_winner_replaces_legacy_summary_context_and_charts(project, monkeypatch):
    p = project
    node = p.promote(4, 2)
    write_json(p.run / "stage-12/runs/run-1.json", {"node": p.node, "metrics": {"score": 77.88888}})
    write_json(p.run / "stage-13/refinement_log.json", {"best_metric": 77.88888})
    write_json(p.run / "stage-14/experiment_summary.json", {"best_run": {"node": p.node}})
    (p.run / "stage-14/analysis.md").write_text("previous prose 77.88888")
    (p.run / "stage-14/results_table.tex").write_text("previous table")
    (p.run / "analysis_best.md").write_text("previous promotion")
    write_json(p.run / "stage-14_v1/experiment_summary.json", {"obsolete": 77.88888})
    monkeypatch.setattr(_analysis, "_collect_experiment_results", lambda *a, **k: pytest.fail("legacy collector"))
    assert decision(p).status == StageStatus.FAILED
    reviewer = Reviewer()
    result = stage14(p, reviewer)
    assert result.status == StageStatus.DONE, result
    assert set(result.artifacts) == set(analysis.ARTIFACTS)
    text = analysis.verified_analysis(p.run, p.config)
    request = reviewer.requests[0]
    assert "77.88888" not in text + json.dumps(request) and "previous" not in text
    assert request["winner"]["node"] == node and request["formal_results"]["score"] == 4
    assert request["winner"]["results_sha256"] in text and "模型解读" in text
    summary = read_json(p.run / "stage-14/experiment_summary.json")
    assert summary["winner"] == request["winner"]
    assert summary["best_run"]["node"] == node and summary["best_run"]["metrics"]["score"] == 4
    assert summary["metrics_summary"]["score"] == {"mean": 4, "min": 4, "max": 4, "count": 1}
    assert not (p.run / "stage-14/results_table.tex").exists() and not (p.run / "analysis_best.md").exists()
    assert len(list(p.run.glob("recovery_history/*/stage-14/results_table.tex"))) == 1
    assert decision(p).status == StageStatus.DONE
    assert analysis.ensure_current(p.run, p.config, reviewer) == text and len(reviewer.requests) == 1


@pytest.mark.parametrize("name", analysis.ARTIFACTS)
def test_old_or_edited_analysis_is_not_a_write_decision(project, name):
    p = project
    reviewer = Reviewer()
    analysis.ensure_current(p.run, p.config, reviewer)
    (p.run / "stage-14" / name).write_text("stale")
    assert decision(p).status == StageStatus.FAILED
    with pytest.raises(ValueError, match="过期"):
        analysis.ensure_current(p.run, p.config, None)
    assert analysis.ensure_current(p.run, p.config, reviewer) and len(reviewer.requests) == 2
    assert decision(p).status == StageStatus.DONE


@pytest.mark.parametrize("change", ["best", "result", "gate", "code", "plan", "direction", "metric"])
def test_rejects_stale_or_unverified_winner(project, change):
    p, llm = project, Reviewer()
    assert stage14(p, llm).status == StageStatus.DONE
    if change == "best":
        p.promote(3, 2)
    elif change == "result":
        write_json(result_path(p.run, p.node), {"score": 4})
    elif change == "gate":
        contract._tree(p.run, p.config).gate(p.node, "formal", False, "changed")
    elif change == "code":
        write_json(p.run / "stage-10/method_acceptance.json", {"ok": True, "code_hash": "modified"})
    elif change == "plan":
        (p.run / "stage-09/exp_plan.yaml").write_text("changed: true")
    else:
        from dataclasses import replace
        p.config.experiment = replace(p.config.experiment, **(
            {"metric_key": "other"} if change == "metric" else {"metric_direction": "maximize"}))
    assert decision(p).status == StageStatus.FAILED
    result = stage14(p, llm)
    if change == "best":
        assert result.status == StageStatus.DONE and len(llm.requests) == 2
        assert read_json(p.run / "stage-14/analysis_binding.json")["winner"]["metric"] == 3
    else:
        assert result.status == StageStatus.FAILED and len(llm.requests) == 1


@pytest.mark.parametrize("fault", ["bare_number", "imaginary_reference", "missing_comparison", "extra_prose"])
def test_invented_numbers_or_omitted_controls_cannot_enter_analysis(supplement, fault):
    p = supplement

    def invalid(payload):
        result = valid(payload)
        if fault == "bare_number":
            result["findings"][0]["text"] = "先前主指标为 77.88888。"
        elif fault == "imaginary_reference":
            result["findings"][0]["refs"].append("R999")
        elif fault == "missing_comparison":
            result["comparisons"][0]["refs"] = ["R0"]
        else:
            result["comment"] = "unverified"
        return result

    llm = Reviewer(invalid)
    result = stage14(p, llm)
    assert result.status == StageStatus.FAILED and len(llm.requests) == 3
    assert llm.requests[-1]["format_feedback"] and "previous_reply" not in llm.requests[-1]
    assert not (p.run / "stage-14/analysis_binding.json").exists()


def test_supplement_is_disclosed_but_never_merged_into_formal_metrics(supplement):
    p, llm = supplement, Reviewer()
    text = analysis.ensure_current(p.run, p.config, llm)
    assert "事后补充验证" in text and "87.1234" in text
    assert "supplement" in llm.requests[0]
    assert "87.1234" not in (p.run / "stage-14/experiment_summary.json").read_text()
    assert p.tree.best() == p.best
    (p.folder / "supplement.py").write_text("changed")
    assert decision(p).status == StageStatus.FAILED


def test_cherry_picking_adverse_results_fails_even_without_supplement(project):
    p = project
    tree = contract._tree(p.run, p.config)
    path = result_path(p.run, p.node)
    report = {"score": 9, "controls": {"baseline": {"score": 4}, "ablation": {"score": 5}},
              "falsified": True, "claim_status": "positive"}
    write_json(path, report)
    from researchclaw.data_acquisition.download import sha256_file
    tree.set_metric(p.node, 9, metric_key="score", results_sha256=sha256_file(path))
    assert tree.promote(p.node)[0]

    def cherry_pick(payload):
        result = valid(payload)
        result["comparisons"][0]["refs"] = ["R0"]
        return result

    assert stage14(p, Reviewer(cherry_pick)).status == StageStatus.FAILED
    text = analysis.ensure_current(p.run, p.config, Reviewer())
    assert "controls/baseline/score" in text and "controls/ablation/score" in text and "falsified" in text


def test_changed_winner_during_analysis_is_not_published(project):
    def swap(payload):
        project.promote(4, 2)
        return valid(payload)

    result = stage14(project, Reviewer(swap))
    assert result.status == StageStatus.FAILED and not (project.run / "stage-14/analysis.md").exists()


def test_legacy_jobs_and_cancellation(project):
    p, llm = project, Reviewer()
    jobs.request_cancel(p.run)
    assert stage14(p, llm).status == StageStatus.FAILED and not llm.requests
    jobs.update_job(p.run, paper_campaign=False)
    assert analysis.ensure_current(p.run, p.config, llm) is None
    assert analysis.verified_analysis(p.run, p.config) is None
    assert not llm.requests


def test_posthoc_processing_records_remain_separate_and_invalidate_old_analysis(supplement, monkeypatch):
    p, llm = supplement, Reviewer()
    assert analysis.ensure_current(p.run, p.config, llm)
    receipt = {"receipt_hash": "new-evidence", "report": {"limitations": "default only", "findings": [
        {"id": "stop_rule", "basis": "versioned_code", "finding": "setting not recorded", "limits": "unknown",
         "sources": ["S1"]}]}, "excerpts": {"S1": {"path": "source.txt", "start": 1, "end": 3}}}
    monkeypatch.setattr("researchclaw.research_loop.processing_review.load_verified", lambda *args: receipt)
    assert decision(p).status == StageStatus.FAILED
    text = analysis.ensure_current(p.run, p.config, llm)
    assert len(llm.requests) == 2 and "事后处理版本" in text and "setting not recorded" in text
    assert "setting not recorded" not in (p.run / "stage-14/experiment_summary.json").read_text()
    assert any(i.startswith("P") for i in llm.requests[-1]["required_refs"])


def test_quoted_instrument_name_is_allowed_but_free_numeric_result_fails():
    payload = {"evidence": {"R0": {"value": 4}}, "formal_results": {"instrument": "Instrument7"},
               "required_refs": ["R0"]}
    record = valid(payload)
    record["findings"][0]["text"] = "Instrument7 的实测结果。"
    analysis._validate(record, payload)
    record["findings"][0]["text"] = "Instrument7 的结果为 0.32。"
    with pytest.raises(ValueError):
        analysis._validate(record, payload)


def test_truncated_or_interrupted_analysis_is_never_published(project):
    llm = Reviewer()
    normal = llm.chat

    def interrupted(*args, **kwargs):
        response = normal(*args, **kwargs)
        response.truncated = True
        return response

    llm.chat = interrupted
    assert stage14(project, llm).status == StageStatus.FAILED
    assert len(llm.requests) == 3
    assert not (project.run / "stage-14/analysis_binding.json").exists()
