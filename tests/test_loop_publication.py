"""Run the v2 writer through real stage contracts, verification and publication."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from researchclaw.adapters import AdapterBundle
from researchclaw.config import RCConfig
from researchclaw.literature import verify
from researchclaw.pipeline import executor, runner
from researchclaw.pipeline.stages import Stage, StageStatus
from researchclaw.research_loop import paper
from researchclaw.research_loop.common import read_json, save_state, state, write_json
from tests.test_research_paper import FakeLLM, KEY, _run


@pytest.fixture
def project(tmp_path, monkeypatch):
    run, _ = _run(tmp_path)
    for num, name in [(14, "analysis.md"), (15, "decision.md")]:
        root = run / f"stage-{num}"
        root.mkdir()
        (root / name).write_text("current", encoding="utf-8")
    save_state(run, status="write", round=1)
    config = RCConfig.from_dict({
        "project": {"name": "publication", "mode": "docs-first"},
        "research": {"topic": "test"}, "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "local"}, "openclaw_bridge": {},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "experiment": {"metric_key": KEY, "metric_direction": "minimize",
                       "research_loop": {"enabled": True, "max_rounds": 3}},
        "llm": {"provider": "openai-compatible", "base_url": "http://test.invalid",
                "api_key_env": "RC_OFFLINE_TEST"},
    }, project_root=tmp_path, check_paths=False)
    llm = FakeLLM()
    llm.config.base_url, llm.config.api_key = "http://test.invalid", True
    original = llm.chat
    llm.review = {"recommendation": "accept", "issues": [], "summary": "OK", "strengths": ["Test"]}

    def chat(messages, system=None, **kwargs):
        if "独立审稿人" in (system or ""):
            return SimpleNamespace(content=json.dumps(llm.review))
        if "assess citation relevance" in (system or ""):
            return SimpleNamespace(content='{"smith2020": 1.0}')
        return original(messages, system=system, **kwargs)

    def figures(self, figs, out):
        for item in figs:
            (out / f"{item['id']}.pdf").write_bytes(b"%PDF" + b"0" * 2000)
        return []

    def compile_tex(workdir, tex="paper.tex", **kwargs):
        (workdir / tex.replace(".tex", ".pdf")).write_bytes(b"%PDF")
        return {"ok": True, "pages": 4, "errors": [], "log_tail": ""}

    def verify_citations(bib, **kwargs):
        project.lookups.append(bib)
        verdict = project.verdict
        report = verify.VerificationReport(total=1)
        setattr(report, verdict.value, 1)
        report.results = [verify.CitationResult("smith2020", "test", verdict, 1.0, "doi")]
        return report

    def pipeline(start=16, end=None):
        return runner.execute_pipeline(
            run_dir=run, run_id=run.name, config=config, adapters=AdapterBundle(),
            auto_approve_gates=True, from_stage=Stage(start), to_stage=Stage(end) if end else None,
        )

    project = SimpleNamespace(run=run, config=config, llm=llm, sync=[], lookups=[],
                              verdict=verify.VerifyStatus.VERIFIED, pipeline=pipeline)
    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setattr(executor.LLMClient, "from_rc_config", lambda config: llm)
    monkeypatch.setattr(paper.PaperWriter, "_data_figures", figures)
    monkeypatch.setattr(paper, "compile_tex", compile_tex)
    monkeypatch.setattr(verify, "verify_citations", verify_citations)
    monkeypatch.setattr("researchclaw.overleaf.run_sync.maybe_sync_run", lambda *args: project.sync.append(args))
    return project


def test_stages_16_to_23_publish_only_after_verification(project):
    run = project.run
    results = project.pipeline(end=22)
    assert [int(r.stage) for r in results] == list(range(16, 23)), results[-1]
    assert all(r.status == StageStatus.DONE for r in results), results[-1]
    assert not (run / "stage-16/outline.md").exists()
    assert not (run / "stage-22/paper_final.md").exists()
    assert not (run / "deliverables").exists() and not project.sync
    assert not project.lookups
    result = project.pipeline(start=23)[-1]
    assert result.status == StageStatus.DONE, result
    assert len(project.sync) == 1 and len(project.lookups) == 1
    delivered = run / "deliverables"
    for name in ("paper.tex", "paper_zh.tex", "paper.pdf", "paper_zh.pdf", "references.bib",
                 "figures/crps.pdf", "figures/flow.tex"):
        assert (delivered / name).read_bytes() == (run / "stage-22" / name).read_bytes()
    assert (delivered / "paper_en.tex").read_bytes() == (delivered / "paper.tex").read_bytes()
    assert r"\input{sections/" not in (delivered / "paper.tex").read_text()
    claims = read_json(delivered / "claim_check.json")
    assert claims["checked"] and claims["citations_checked"] and claims["translation"]["citations_checked"]
    assert read_json(delivered / "verification_report.json")["ok"] is True


@pytest.mark.parametrize("verdict", [verify.VerifyStatus.SKIPPED, verify.VerifyStatus.SUSPICIOUS,
                                     verify.VerifyStatus.HALLUCINATED])
def test_unverified_citations_cannot_authorize_themselves_or_publish(project, verdict):
    project.verdict = verdict
    run = project.run
    result = project.pipeline()[-1]
    assert result.stage == Stage.CITATION_VERIFY and result.status == StageStatus.FAILED, result
    assert not project.sync and not (run / "deliverables").exists()
    assert len(project.lookups) == (2 if verdict == verify.VerifyStatus.SKIPPED else 1)
    report = read_json(run / "stage-23/verification_report.json")
    assert not report["ok"] and report["summary"][verdict.value] == 1
    assert not (run / "stage-23/references_verified.bib").exists()
    assert any(c["value"] == "smith2020" for c in read_json(run / "stage-23/claim_check.json")["unsupported"])
    assert (run / "stage-22/paper.tex").is_file()


@pytest.mark.parametrize("changed", ["stage-22/paper.tex", "stage-22/references.bib", "stage-22/figures/crps.pdf",
                                     "research_loop/paper/sections/method.tex"])
def test_resume_refuses_changed_manuscript_before_lookups(project, changed):
    assert project.pipeline(end=22)[-1].status == StageStatus.DONE
    (project.run / changed).write_text("edited", encoding="utf-8")
    result = project.pipeline(start=23)[-1]
    assert result.status == StageStatus.FAILED
    assert not project.sync and not project.lookups and not (project.run / "deliverables").exists()


def test_rejected_review_does_not_publish_or_reopen_for_experiments(project):
    project.llm.review.update(recommendation="reject", issues=[{
        "kind": "experiment", "severity": "major", "issue": "test", "change": "fix", "section": "results"}])
    result = project.pipeline()[-1]
    assert result.stage == Stage.PAPER_OUTLINE and result.status == StageStatus.FAILED, result
    assert not state(project.run).get("review_reopened")
    assert not project.sync and not (project.run / "deliverables").exists()
    assert not (project.run / "stage-22").exists()
    assert (project.run / "research_loop/paper/paper.tex").is_file()
    for stage in [17, 22, 23]:
        assert project.pipeline(start=stage)[-1].status == StageStatus.FAILED
    assert not project.sync and not (project.run / "deliverables").exists()


def test_resuming_interrupted_experiments_requires_new_write_decision(project, monkeypatch):
    save_state(project.run, status="running", review_pending_round=2, review_reopened=True, round=2)
    calls = []

    def finish(run_dir, *args, **kwargs):
        calls.append(run_dir)
        save_state(run_dir, status="write", round=2)
        return {"status": "write", "round": 2}

    monkeypatch.setattr("researchclaw.research_loop.run_research_loop", finish)
    result = project.pipeline()[-1]
    assert result.stage == Stage.CITATION_VERIFY and result.status == StageStatus.DONE, result
    assert calls == [project.run] and state(project.run)["review_pending_round"] is None


def test_cannot_claim_review_from_legacy_or_archived_artifacts(project):
    run = project.run
    (run / "stage-14").rename(run / "stage-14_v1")
    assert project.pipeline()[-1].status == StageStatus.FAILED
    write_json(run / "stage-16/paper_status.json", {"ok": True, "review": {"recommendation": "major"}})
    assert project.pipeline(start=22)[-1].status == StageStatus.FAILED
    assert not project.sync and not (run / "deliverables").exists()


def test_change_during_final_gate_blocks_delivery_and_checkpoint(project, monkeypatch):
    def change_during_review(stage, result, run_dir, adapters, **kwargs):
        if stage == Stage.CITATION_VERIFY:
            (run_dir / "stage-22/paper.tex").write_text("changed after verification", encoding="utf-8")
        return result

    monkeypatch.setattr(executor, "_run_hitl_post_stage", change_during_review)
    result = project.pipeline()[-1]
    assert result.status == StageStatus.FAILED and result.stage == Stage.CITATION_VERIFY
    assert not (project.run / "deliverables").exists() and not project.sync
    assert read_json(project.run / "checkpoint.json")["last_completed_stage"] == 22
    for name in ("stage_health.json", "decision.json"):
        assert read_json(project.run / "stage-23" / name)["status"] == "failed"


def test_exhausted_experiment_budget_preserves_failure_and_stops(project):
    save_state(project.run, status="write", round=3)
    project.llm.review.update(recommendation="major", issues=[{
        "kind": "experiment", "severity": "major", "issue": "test", "change": "fix", "section": "results"}])
    result = project.pipeline()[-1]
    assert result.stage == Stage.PAPER_OUTLINE and result.status == StageStatus.FAILED
    assert read_json(project.run / "stage-16/paper_status.json")["needs_experiments"]
    assert not state(project.run).get("review_reopened")
    assert not (project.run / "research_loop/rounds/round-04").exists()
    assert not (project.run / "deliverables").exists() and not project.sync


def test_unregistered_fraction_cannot_reach_delivery(project,monkeypatch):
    initial = project.llm.chat
    def unverified(messages,system=None,**kwargs):
        if system in (paper.SECTION_SYSTEM,paper.FIX_SYSTEM):
            return SimpleNamespace(content=r"The measured value is .987654 units \cite{smith2020}.")
        return initial(messages,system=system,**kwargs)
    monkeypatch.setattr(project.llm,"chat",unverified)
    result=project.pipeline()[-1]
    assert result.stage == Stage.PAPER_OUTLINE and result.status == StageStatus.FAILED
    status=read_json(project.run/"stage-16/paper_status.json")
    assert any(v["value"]==".987654" for v in status["unsupported"])
    assert not (project.run/"deliverables").exists() and not project.sync
