"""论文独立审稿和双语稿件验收。仅以替身调用模型、编译与画图，其他步骤走真实代码。"""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from researchclaw.research_loop import paper as pp
from researchclaw.research_loop.common import read_json, write_json
from tests.test_research_paper import FakeLLM, _config, _run

ACCEPT = {"recommendation": "accept", "summary": "The conclusions reflect the available evidence.",
          "strengths": ["The comparison is explicit."], "issues": []}
ISSUE = {"section": "method", "severity": "major", "kind": "writing",
         "issue": "The notation is not defined.", "change": "Define the symbols explicitly."}
MAJOR = {**ACCEPT, "recommendation": "major", "issues": [ISSUE]}


class ReviewLLM(FakeLLM):
    def __init__(self, replies):
        super().__init__()
        self.replies = iter(replies)
        self.requests = []
        self.fix_requests = []
        self.translation_edit = lambda text: text
        self.unchanged = False

    def chat(self, messages, system=None, **kw):
        text = messages[0]["content"]
        if system == pp.REVIEW_SYSTEM:
            assert len(messages) == 1 and messages[0]["role"] == "user" and kw["json_mode"]
            self.requests.append(json.loads(text))
            return SimpleNamespace(content=json.dumps(next(self.replies)))
        if system == pp.FIX_SYSTEM:
            request = json.loads(text)
            self.fix_requests.append(request)
            revision = "" if self.unchanged else " The symbol is defined explicitly."
            return SimpleNamespace(content=request["current_latex"].strip() + revision)
        if system.startswith(pp.TRANSLATE_SYSTEM):
            return SimpleNamespace(content="中文 " + self.translation_edit(text))
        if system.startswith("按审稿意见修改这张图"):
            return SimpleNamespace(content=json.loads(text)["figure"]["caption"] + " Revised.")
        return super().chat(messages, system=system, **kw)


def make_writer(tmp_path, monkeypatch, replies=(ACCEPT,), *, missing=False, figure_errors=(), zh_failed=False):
    run, tree = _run(tmp_path)
    llm = ReviewLLM(replies)

    def plots(self, figs, out):
        if not missing:
            for fig in figs:
                (out / f"{fig['id']}.pdf").write_bytes(b"%PDF" + b"x" * 1500)
        return list(figure_errors)

    def compile_tex(directory, tex, *, engine="pdf"):
        if zh_failed and engine == "xelatex":
            return {"ok": False, "errors": ["XeLaTeX failed"], "pages": 0}
        (directory / tex.replace(".tex", ".pdf")).write_bytes(b"%PDF")
        return {"ok": True, "errors": [], "pages": 4}

    monkeypatch.setattr(pp.PaperWriter, "_data_figures", plots)
    monkeypatch.setattr(pp, "compile_tex", compile_tex)
    return pp.PaperWriter(run, _config(), llm, tree)


@pytest.mark.parametrize("reply", [
    None, {}, {"recommendation": "accept"}, {**ACCEPT, "summary": " "}, {**ACCEPT, "unexpected": 1},
    {**ACCEPT, "issues": None}, {**ACCEPT, "strengths": "ok"}, {**ACCEPT, "strengths": [True]},
    {**ACCEPT, "issues": [False]}, {**ACCEPT, "recommendation": "major"},
    {**MAJOR, "recommendation": "accept"}, {**MAJOR, "recommendation": "minor"},
    *[{**MAJOR, "issues": [{**ISSUE, field: value}]} for field, value in [
        ("section", "discussion"), ("section", []), ("severity", "low"), ("kind", "other"),
        ("issue", " "), ("change", None), ("change", []), ("extra", True)]],
])
def test_invalid_review_cannot_pass(reply):
    assert pp.validate_review(reply, {"method"})


def test_invalid_review_fails_with_attempt_record_and_no_author_history(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch, [{"recommendation": "accept"}] * 3)
    monkeypatch.setattr(pp, "research_history", lambda path: {"assessment": "DO_NOT_LEAK"})
    status = writer.run()
    assert not status["ok"] and status["review"] is None and any("审稿意见无效" in x for x in status["errors"])
    assert len(writer.llm.requests) == 3
    for request in writer.llm.requests:
        assert "DO_NOT_LEAK" not in json.dumps(request)
        assert not {"research_history", "previous_reply", "previous_sections", "paper_core_claim"} & request.keys()
        assert request["ledger"]["results"] and request["references"]
        assert all("plot" not in fig and fig["sha256"] for fig in request["figures"])
    assert writer.llm.requests[-1]["format_errors"]
    log = read_json(writer.dir / "review_1_attempts.json")
    assert len(log) == 3 and all(item["errors"] for item in log)
    assert pp.validate_paper_artifacts(writer.run_dir)


def test_revised_paper_gets_new_independent_review_and_resumes(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch, [MAJOR, ACCEPT])
    status = writer.run()
    assert status["ok"] and status["review_round"] == 2
    assert not pp.validate_paper_artifacts(writer.run_dir)
    assert len(writer.llm.fix_requests) == 1
    assert ISSUE["change"] in writer.llm.fix_requests[0]["problems"][0]
    before, after = writer.llm.requests
    assert before["sections"]["method"] != after["sections"]["method"]
    assert ISSUE["change"] not in json.dumps(after)
    assert read_json(writer.dir / "review_1.json") == MAJOR
    assert read_json(writer.dir / "review_2.json") == ACCEPT
    revision = read_json(writer.dir / "revision_1.json")
    assert revision["changed"] and revision["before_sha256"] != revision["after_sha256"]
    resumed = pp.PaperWriter(writer.run_dir, _config(), writer.llm, writer.tree).run()
    assert resumed["ok"] and resumed["review_round"] == 2 and len(writer.llm.requests) == 2


@pytest.mark.parametrize("unchanged", [False, True])
def test_major_writing_never_passes_on_retry_or_resume(tmp_path, monkeypatch, unchanged):
    writer = make_writer(tmp_path, monkeypatch, [MAJOR, MAJOR])
    writer.llm.unchanged = unchanged
    for _ in range(2):
        status = writer.run()
        assert not status["ok"] and status["needs_revision"] == [ISSUE] and status["needs_experiments"] == []
    assert len(writer.llm.requests) == (1 if unchanged else pp.MAX_REVIEW_ROUNDS)
    assert len(writer.llm.fix_requests) == 1
    assert read_json(writer.dir / "revision_1.json")["changed"] is not unchanged


def test_experiment_issue_cannot_be_overruled_by_rewriting(tmp_path, monkeypatch):
    issue = {**ISSUE, "kind": "experiment", "issue": "Missing control", "change": "Collect the control."}
    writer = make_writer(tmp_path, monkeypatch, [{**MAJOR, "issues": [ISSUE, issue]}])
    status = writer.run()
    assert not status["ok"] and status["needs_experiments"] == [issue]
    assert "Collect the control." in pp.review_feedback_note(status)
    assert not writer.llm.fix_requests and len(writer.llm.requests) == 1


def test_reject_is_terminal(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch, [{**MAJOR, "recommendation": "reject"}])
    status = writer.run()
    assert not status["ok"] and not writer.llm.fix_requests and len(writer.llm.requests) == 1


def test_figure_revision_regenerates_captions_and_is_reviewed(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch, [{**MAJOR, "issues": [{**ISSUE, "section": "figures"}]}, ACCEPT])
    status = writer.run()
    assert status["ok"] and status["review_round"] == 2 and not writer.llm.fix_requests
    assert "Revised." in writer.llm.requests[-1]["figures"][0]["caption"]


@pytest.mark.parametrize("kwargs,field", [
    ({"missing": True}, "figure_problems"),
    ({"figure_errors": ["missing axis label"]}, "figure_problems"),
    ({"zh_failed": True}, "zh_errors"),
])
def test_missing_figure_or_failed_translation_is_blocking(tmp_path, monkeypatch, kwargs, field):
    writer = make_writer(tmp_path, monkeypatch, **kwargs)
    status = writer.run()
    assert not status["ok"] and status[field]
    assert pp.validate_paper_status({**status, "ok": True})
    with pytest.raises(ValueError):
        pp.export_paper(writer.run_dir, writer.run_dir / "stage-22")
    assert not (writer.run_dir / "deliverables").exists()


def test_translation_detects_caption_and_section_mismatches_and_retries(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch)
    writer.llm.translation_edit = lambda text: text + "值为-1.2e-3"
    status = writer.run()
    assert not status["ok"] and not status["zh_ok"]
    for sid in ("abstract", "method", "figure:crps"):
        assert status["zh_number_mismatches"][sid]["added"] == ["-1.2e-3"]
    assert (writer.dir / "translation_method_2.json").exists()
    writer.llm.translation_edit = lambda text: text
    assert writer.run()["ok"]
    assert len(writer.llm.requests) == 1


def test_numbers_preserve_sign_exponents_percent_and_multiplicity():
    actual = pp._numbers(r"样本为-3.4e-5和-3.4e-5；比例为8\%；\cite{ref2020}\ref{fig:2}")
    assert actual == {"-3.4e-5": 2, "8%": 1}


def test_review_cache_binds_manuscript_evidence_model_and_response(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch, [ACCEPT] * 8)
    assert writer.run()["ok"]
    outline = read_json(writer.dir / "outline.json")
    assert writer.review(outline, 1) == ACCEPT and len(writer.llm.requests) == 1

    def recheck():
        calls = len(writer.llm.requests)
        assert writer.review(outline, 1) == ACCEPT
        assert len(writer.llm.requests) == calls + 1

    (writer.dir / "sections" / "method.tex").write_text("Revised method")
    recheck()
    (writer.dir / "figures" / "crps.pdf").write_bytes(b"%PDF modified")
    recheck()
    writer.ledger = deepcopy(writer.ledger)
    writer.ledger["entries"][0]["value"] = -0.0002
    recheck()
    writer.charter["scientific_question"] = "New question"
    recheck()
    writer.llm.config.primary_model = "another-test-model"
    recheck()
    write_json(writer.dir / "review_1.json", {**ACCEPT, "summary": "altered"})
    recheck()
    (writer.dir / "review_1_meta.json").unlink()
    recheck()
    writer.results_path.write_text("{}")
    with pytest.raises(pp.InvalidReview, match="证据已变更"):
        writer.review(outline, 1)


def test_changed_results_archive_previous_draft_and_rebuild_ledger(tmp_path, monkeypatch):
    writer = make_writer(tmp_path, monkeypatch, [ACCEPT, ACCEPT])
    first = writer.run()
    assert first["ok"]
    results = read_json(writer.results_path)
    results["metrics"]["secondary"] = 21.008
    write_json(writer.results_path, results)
    resumed = pp.PaperWriter(writer.run_dir, _config(), writer.llm, writer.tree)
    second = resumed.run()
    assert second["ok"] and first["review_input_sha256"] != second["review_input_sha256"]
    assert len(writer.llm.requests) == 2
    assert any(item["name"] == "metrics/secondary" for item in writer.llm.requests[-1]["ledger"]["results"])
    assert list(writer.dir.parent.glob("paper_superseded_*/review_1.json"))


@pytest.mark.parametrize("modified", [
    "sections/method.tex", "figures/sites.pdf", "review_1.json", "paper_zh.pdf", "results", "charter",
])
def test_export_checks_artifact_hashes_and_can_stage_without_publishing(tmp_path, monkeypatch, modified):
    writer = make_writer(tmp_path, monkeypatch)
    run = writer.run_dir
    status = writer.run()
    assert not pp.validate_paper_status(status)
    assert pp.validate_paper_status({"ok": True, "review": ACCEPT})
    (writer.dir / "figures" / "stale.pdf").write_bytes(b"%PDF")
    pp.export_paper(run, run / "stage-22", publish=False)
    assert (run / "stage-22" / "paper.pdf").is_file()
    assert not (run / "stage-22" / "figures" / "stale.pdf").exists()
    assert not (run / "deliverables").exists()
    path = {"results": writer.results_path, "charter": run / "research_loop" / "charter.json"}.get(modified, writer.dir / modified)
    path.write_text("changed")
    assert pp.validate_paper_artifacts(run)
    with pytest.raises(ValueError):
        pp.export_paper(run, run / "stage-22")
    assert not (run / "deliverables").exists()


def test_campaign_paper_evidence_tracks_full_protocol_and_verdict(tmp_path):
    from researchclaw.research_loop.paper import _evidence_hashes
    from researchclaw.worker.jobs import write_job

    paths = ["stage-09/data_plan.json", "stage-16/protocol_check.json"]
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir()
        path.write_text("{}")
    assert not set(paths).intersection(_evidence_hashes(tmp_path))
    write_job(tmp_path, {"paper_campaign": True})
    before = _evidence_hashes(tmp_path)
    for name in paths:
        (tmp_path / name).write_text('{"changed": true}')
        assert before[name] != _evidence_hashes(tmp_path)[name]
