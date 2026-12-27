"""Offline direction-to-delivery replay, including two simulated process losses.

Only the model, source connectors, experimental design/implementation, sandbox,
research-loop decision and external publication tools use fixture responses.
Both supervisors use an in-process scheduler instead of Popen and wall-clock
polling. Session approval, IdeaSpark, handoff routes, queue writes, worker child,
stage contracts, result acceptance, analysis and publication run normally.
No fixture measurement, source or PDF represents a real research result.
"""
from __future__ import annotations

import io
import hashlib
import json
import re
import threading
from contextlib import redirect_stdout
from functools import partial
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from researchclaw import autopaper
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.experiment.sandbox import SandboxResult
from researchclaw.hardware import HardwareProfile
from researchclaw.ideation import idea_first
from researchclaw.ideation.prompts import PROMPTS
from researchclaw.ideation.sources import document_matches_paper, paper_record
from researchclaw.ideation.store import SessionStore
from researchclaw.literature import verify
from researchclaw.llm.client import LLMResponse
from researchclaw.pipeline import execution_contract as ec, executor, experiment_prep, result_checks
from researchclaw.pipeline.experiment_tree import result_path
from researchclaw.pipeline.stages import Stage, StageStatus
from researchclaw.research_loop import paper, protocol_check, protocol_review, result_analysis
from researchclaw.research_loop.common import read_json, save_state, write_json
from researchclaw.worker import campaign, campaign_supervisor as cs, child, jobs, supervisor
from tests.test_ideaspark_adapter import plain_card


TABLES, AUDIO = "tabular forecasting", "audio retrieval"
METRICS = {TABLES: ("error", "minimize"), AUDIO: ("recall", "maximize")}


class PowerLoss(BaseException):
    """Exit before the child can commit a success or failure."""


class Papers:
    validate_document = staticmethod(document_matches_paper)

    def search(self, query, period, source):
        domain = query.split()[0]
        return [paper_record({
            "title": f"{domain} fixture study {i}", "year": 2020 + i, "abstract": query,
            "doi": f"10.1234/{domain}{i}", "url": f"https://fixture.invalid/{domain}/{i}",
        }, query, source) for i in range(3)]

    def fulltext(self, paper, directory):
        text = paper["title"] + "\n" + "Methods: assess held-out independent observations. " * 50
        return {"pages": [{"location": "page 1", "text": text}], "source_url": paper["url"]}


class Model:
    config = SimpleNamespace(base_url="https://fixture.invalid", api_key=True, reasoning_max_tokens=32768)

    def chat(self, messages, *, system, **kwargs):
        text = messages[0]["content"]
        if system.startswith(paper.TRANSLATE_SYSTEM):
            answer = "对照稿 " + text
        elif "assess citation relevance" in system:
            answer = {key: 1.0 for key in re.findall(r"- \[([^\]]+)\]", text)}
        else:
            answer = self.reply(system, json.loads(text))
        return LLMResponse(answer if isinstance(answer, str) else json.dumps(answer), "fixture", finish_reason="stop")

    def reply(self, system, data):
        if system.startswith(ec._COVERAGE_SYSTEM) and data.get("classify_prerequisites"):
            # This fixture tests a formal-result veto. The before-training branch is
            # exercised independently in test_initial_readiness with a real Docker audit.
            return {"ok": True, "issues": [], "prerequisites": {
                "stop_rule": {"when": "later", "reason": "check the full invocation's observed inputs"}}}
        if system == PROMPTS["plan"]:
            return {"interpretation": data["direction"], "domain": data["direction"],
                    "queries": [{"query": f"{data['direction']} study {i}", "period": "all"} for i in range(4)]}
        if system == PROMPTS["screen"]:
            return {"papers": [{"paper_id": p["paper_id"], "relevance": "core", "reason": p["title"]}
                               for p in data["papers"]]}
        if system == PROMPTS["summarize"]:
            p, = data["papers"]
            passage = p["material"]["passages"][0]
            fields = "problem background innovation method data results strengths limitations".split()
            return {"papers": [{"paper_id": p["paper_id"], "summary_zh": "对照测量",
                                "overview": {k: p["title"] + k for k in fields},
                                "selection": {"decision": "include", "fit": "direct", "rigor": "adequate",
                                              "reason": "Methods and validation are described.",
                                              "evidence": [{"location": passage["location"],
                                                            "quote": passage["text"][:80]}]}}]}
        if system == PROMPTS["read"]:
            passage = data["passages"][0]
            return {"has_methods": True, "problem": "held-out evaluation", "method": "split", "data": "records",
                    "experiments": "comparison", "findings": "conditional", "strengths": "control",
                    "limitations": "selection", "evidence": [{"passage_id": passage["passage_id"],
                    "quote": passage["text"][:80], "claim": "held-out observations", "kind": "source", "role": "method"}]}
        if system == PROMPTS["synthesis"]:
            note = data["reading"][0]
            return {"landscape_zh": note["title"], "method_comparison": [
                {"paper_id": note["paper_id"], "method": note["method"], "boundary": "scope"}],
                "gaps": [{"gap_id": "gap", "description": "transfer", "inference": "unverified",
                          "evidence_refs": [note["evidence"][0]["passage_id"]]}]}
        if "papers" in data and "reading" in data:
            return {"papers": [{"paper_id": pid, "tags": ["test"]} for pid in data["reading"]]}
        if "import_manifest" in data:
            return {"state": "proceed"}
        if "focuses" in system:
            return {"focuses": [data["direction"]]}
        if system == idea_first.GENERATION:
            return {"title": data["direction"] + " candidate", "scientific_question": data["direction"] + "?",
                    "core_mechanism": "group comparison", "falsification_prediction": "no difference",
                    "collision_queries": [data["direction"] + " comparison"],
                    "differentiation_from_lit": [{"paper_id": data["reading"][0]["paper_id"], "difference": "split"}]}
        if system == idea_first.NEIGHBORS:
            return {"summary": "limited comparison", "comparisons": [
                {"paper_id": data["papers"][0]["paper_id"], "relationship": "similar", "difference": "split"}]}
        if system == PROMPTS["spark_card"]:
            idea, note = data["candidate"], data["reading"][0]
            return {"cards": [{**plain_card(), "title": idea["title"], "scientific_question": idea["scientific_question"],
                               "method": idea["core_mechanism"], "falsification": idea["falsification_prediction"],
                               "evidence_refs": [note["evidence"][0]["passage_id"]],
                               "closest_paper_ids": [note["paper_id"]]}]}
        if system == PROMPTS["paper_choice"]:
            key, direction = METRICS[data["direction"]]
            return {"card_id": data["cards"][0]["card_id"], "metric_key": key, "direction": direction,
                    "comparison": data["feedback"], "validation": "held-out evaluation", "risks": "sampling"}
        if system == protocol_review.ACQUISITION_GENERAL:
            return {"verdict": "proceed", "assessment": "measure coverage", "issues": [],
                    "stop_rule": "stop if no independent observations"}
        if system == ec._AUDIT_SYSTEM:
            return {"ok": True, "issues": [], "requirements": [{"id": "measure", "status": "implemented",
                    "code_evidence": [{"file": "main.py", "quote": "return x.mean()"}],
                    "test_evidence": [{"file": "method_checks.py", "quote": "assert measure(x) == 0.5"}]}]}
        if system == result_analysis.SYSTEM:
            return {key: [{"text": key, "refs": data["required_refs"]}] for key in result_analysis.SECTIONS}
        if system.startswith(protocol_check.SYSTEM):
            return {"verdict": "proceed", "assessment": "check recorded", "checks": [
                {"id": key, "status": "pass", "finding": "present", "test": "", "evidence": ["R1", "D1", "E1"]}
                for key in data["required_ids"]]}
        if "results_schema" in data:
            return _outline(data)
        if "section" in data:
            return "The fixture metric is 0.5 \\cite{" + data["literature"][0]["key"] + "}."
        if "section_titles" in data:
            return {"recommendation": "accept", "summary": "fixture", "strengths": [], "issues": []}
        if "abstract_plan" in data:
            return "The fixture metric is 0.5."
        raise AssertionError(f"Unexpected fixture model request: {system[:80]}")


def _outline(data):
    key = data["charter"]["primary_metric"]["key"]
    refs = ["result:metrics/" + key, "lit:" + data["literature"][0]["key"]]
    # A general manuscript may legitimately contain tables and no figures.
    figures = ("estimate", "comparison", "distribution") if key == "error" else ()
    return {"title": data["charter"]["topic"], "core_claim": "fixture",
            "abstract_plan": {k: k for k in ("context", "gap", "approach", "result", "significance")},
            "index_terms": ["data", "split", "evaluation", key],
            "sections": [{"id": s, "title": s.title(), "purpose": s, "target_words": 500,
                          "claims": [{"text": "measurement", "evidence": refs}]}
                         for s in ("introduction", "method", "results", "conclusion")],
            "figures": [{"id": name, "kind": "data", "data_keys": ["metrics"], "section": "results",
                         "caption": name} for name in figures]}


def _verify_citations(bib, *, expected, **kwargs):
    entries = verify.parse_bibtex_entries(bib)
    assert entries and all(e["title"].startswith(expected.split()[0]) for e in entries)
    results = [verify.CitationResult(e["key"], e["title"], verify.VerifyStatus.VERIFIED, 1.0, "fixture")
               for e in entries]
    return verify.VerificationReport(total=len(entries), verified=len(entries), results=results)


def _compile(workdir, tex="paper.tex", **kwargs):
    (workdir / tex).with_suffix(".pdf").write_bytes(b"%PDF fixture")
    return {"ok": True, "pages": 4, "errors": [], "log_tail": ""}


def _figures(self, figs, out):
    for fig in figs:
        (out / f"{fig['id']}.pdf").write_bytes(b"%PDF fixture")
    return []


def _design(stage, run, config, adapters, *, success_direction, **kwargs):
    """Fixture experimental plan and data, using the exported full text and real pre-review."""
    survey = read_json(run / "ideation_evidence/manifest.json")
    direction = survey["direction"]
    key, goal = METRICS[direction]
    assert config.research.topic == direction + " candidate"
    assert (config.experiment.metric_key, config.experiment.metric_direction) == (key, goal)
    assert config.experiment.research_loop.enabled and adapters.hitl is None
    assert config.experiment.research_loop.venue == "general" and config.export.target_conference == "generic"
    assert not config.research.domains
    evidence = next(iter(survey["reading"]))
    proposal = {"review_scope": "acquisition_v3", "targets": [{"reference": {"paper_id": evidence}}],
                "benchmark_protocol": {"condition": "independent records"}}
    receipt = protocol_review.review(run_dir=run, client_factory=Model, plan=proposal)
    write_json(stage / "data_plan.json", {**proposal, "protocol_review": receipt})
    root = experiment_prep.prepared_root(config, run).parent
    root.mkdir(parents=True)
    samples = root / "samples.csv"
    samples.write_text("0\n1\n" if direction == success_direction else "1\n1\n")
    manifest = Manifest(root)
    raw = manifest.add_file("input", samples, kind="fixture", dataset_id=key,
                            source_url="https://fixture.invalid/sample", license="test")
    manifest.save()
    dataset = {"kind": "local", "path": str(root), "id": key}
    plan = {"execution": {"datasets": [dataset], "validation_level": "full"},
            "method_requirements": [{"id": "measure"}], "protocol_review": receipt,
            "benchmark_protocol": proposal["benchmark_protocol"], "result_contract": result_checks.VERSION,
            "protocol_actions": {"stop_rule": {"result_key": "checks/independent"}}}
    (stage / "exp_plan.yaml").write_text(yaml.safe_dump(plan))
    from researchclaw.research_loop import readiness
    source = ec.confirmed_method(run, plan)
    assert readiness.requested(run, source)
    path = stage / "execution_coverage_0.json"
    assert not ec._review_coverage(Model(), config.llm.primary_model,
                                   {"plan": plan, "classify_prerequisites": True}, path, {})
    timing = readiness.schedule_receipt(path, plan)
    readiness.freeze(run, timing, plan)
    write_json(stage / "execution_contract.json", {"source_hash": ec.digest(source),
               "plan_hash": ec.digest(plan), "readiness": timing})
    staged = run / "prep/staged"
    staged.mkdir(parents=True)
    np.save(staged / "values.npy", np.loadtxt(samples))
    write_json(staged / "index.json", [{"dataset_id": key, "file": "values.npy", "units": "scalar",
                                        "description": "test fixture", "sources": ["input"]}])
    errors, rows = experiment_prep.check_prepared(staged, {"datasets": [dataset]}, {"input": raw})
    assert not errors
    card = experiment_prep._publish(staged, root / "prepared", rows, "fixture")
    write_json(run / "prep/dataset_card.json", card)
    write_json(run / "prep/record.json", {"ok": True})
    return executor.StageResult(stage=Stage.EXPERIMENT_DESIGN, status=StageStatus.DONE, artifacts=("exp_plan.yaml",))


def _implement(stage, run, config, adapters, *, llm, **kwargs):
    plan = yaml.safe_load((run / "stage-09/exp_plan.yaml").read_text())
    files = {"main.py": "def measure(x):\n    return x.mean()\n",
             "method_checks.py": "import numpy as np\nfrom main import measure\nx = np.array([0,1])\n"
                                 "assert measure(x) == 0.5\nprint('RC_METHOD_CHECKS_OK')\n"}
    (stage / "experiment").mkdir()
    for name, content in files.items():
        (stage / "experiment" / name).write_text(content)
    (stage / "experiment_spec.md").write_text(config.research.topic)
    ec.accept_final_code(files, plan, config, run, stage, llm)
    return executor.StageResult(stage=Stage.CODE_GENERATION, status=StageStatus.DONE,
                                artifacts=("experiment/", "experiment_spec.md"))


class Sandbox:
    """Produce the same files as a sandbox. Only the second project's full run hits the stop rule."""
    def __init__(self, experiment, workdir):
        self.workdir, self._run_counter = workdir, 0
        self.metric = experiment.metric_key

    def run_project(self, workspace, *, entry_point="main.py", **kwargs):
        self._run_counter += 1
        if entry_point == "method_checks.py":
            return SandboxResult(0, "RC_METHOD_CHECKS_OK", "", 1, {})
        return self._record(workspace, ec.sandbox_project(self, "docker"), validation=True)

    def run_project_detached(self, workspace, *, run_key, state_root, **kwargs):
        dest = state_root / run_key
        assert not dest.exists(), "resuming must not repeat the formal run"
        return self._record(workspace, dest, validation=False)

    def _record(self, workspace, dest, *, validation):
        row, = read_json(workspace.parent.parent / "prep/dataset_card.json")["files"]
        assert row["dataset_id"] == self.metric
        values = np.load(row["path"], allow_pickle=False)
        passed = validation or np.unique(values).size > 1
        check = {"passed": passed, "observed": int(np.unique(values).size), "reason": "independence test"}
        report = {"checks": {"independent": check}, "rc_validation_mode": validation}
        if passed:
            report["metrics"] = {self.metric: float(values.mean())}
        write_json(dest / "results.json", report)
        write_json(dest / "data_manifest.json", [{"id": self.metric, "path": row["path"]}])
        return SandboxResult(0, "", "", 6, {})


def _research_loop(run, stage, config, llm, **kwargs):
    job = jobs.read_job(run)
    if not job["auto_resumes"]:
        write_json(stage / "partial.json", {"run": run.name})
        raise PowerLoss
    assert not (stage / "partial.json").exists()
    brief = read_json(run / "research_brief.json")
    write_json(run / "research_loop/charter.json", {
        "topic": brief["topic"], "scientific_question": brief["scientific_question"],
        "primary_metric": {"key": config.experiment.metric_key, "direction": config.experiment.metric_direction}})
    write_json(stage / "refinement_log.json", {"decision": "write"})
    (stage / "experiment_final").mkdir()
    (stage / "experiment_final/main.py").write_bytes((run / "stage-10/experiment/main.py").read_bytes())
    return save_state(run, status="write", round=1)


@pytest.fixture
def offline(tmp_path, monkeypatch, success_direction):
    from researchclaw.server import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app, "_app_state", {})
    monkeypatch.setattr("researchclaw.ideation.service.Sources", lambda config: Papers())
    monkeypatch.setattr(executor.LLMClient, "from_rc_config", lambda config: Model())
    monkeypatch.setattr("researchclaw.hardware.detect_hardware",
                        lambda: HardwareProfile(False, "cpu", "CPU", None, "limited", ""))
    monkeypatch.setitem(executor._STAGE_EXECUTORS, Stage.EXPERIMENT_DESIGN,
                        partial(_design, success_direction=success_direction))
    monkeypatch.setitem(executor._STAGE_EXECUTORS, Stage.CODE_GENERATION, _implement)
    monkeypatch.setattr("researchclaw.experiment.factory.create_sandbox", Sandbox)
    monkeypatch.setattr("researchclaw.research_loop.run_research_loop", _research_loop)
    monkeypatch.setattr(paper.PaperWriter, "_data_figures", _figures)
    monkeypatch.setattr(paper, "compile_tex", _compile)
    monkeypatch.setattr(verify, "verify_citations", partial(_verify_citations, expected=success_direction))
    monkeypatch.setattr("researchclaw.overleaf.run_sync.maybe_sync_run", lambda *args: None)
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: pytest.fail("offline replay attempted DNS"))
    store = tmp_path / "data"
    store.mkdir()
    cfg = tmp_path / "fixture.yaml"
    cfg.write_text(yaml.safe_dump({
        "project": {"name": "fixture"}, "research": {"topic": "unused", "domains": ["unrelated"]},
        "runtime": {"timezone": "UTC"}, "notifications": {"channel": "console"},
        "knowledge_base": {"root": str(tmp_path / "kb")}, "literature_search": {"sources": ["openalex"]},
        "server": {"executor": "worker", "results_first": True},
        "llm": {"base_url": "https://fixture.invalid", "api_key_env": "OFFLINE_ONLY", "primary_model": "deepseek-flash",
                "fallback_models": [], "context_window_tokens": 1000000,
                "ideation_backend": "ideaspark", "ideation_card_target": 1, "ideation_workers": 1},
        "experiment": {"mode": "docker", "docker": {"data_mounts": [str(store)]},
                       "execution_check": {"enabled": True, "prepare_data": True, "data_base": str(store)}},
    }))
    return tmp_path / "artifacts", str(cfg)


def _events(directory):
    return [json.loads(line)["kind"] for line in (directory / "worker_events.jsonl").read_text().splitlines()]


def _delegate(artifacts, cfg, direction, request_id):
    output = io.StringIO()
    with redirect_stdout(output):
        assert autopaper.main(["--config", cfg, "--delegate-through-paper", "--request-id", request_id,
                               "--feedback", request_id + "-only", direction]) == 0
    view = json.loads(output.getvalue())
    directory = cs.path_for(artifacts, view["campaign_id"])
    assert view == cs.status(directory)
    return directory, jobs.read_job(directory)


@pytest.mark.parametrize("success_direction,stop_direction", [(TABLES, AUDIO), (AUDIO, TABLES)])
def test_two_delegations_recover_without_reselection_or_resampling(
        offline, monkeypatch, success_direction, stop_direction):
    artifacts, cfg = offline
    store = SessionStore(artifacts / "ideation")
    owner, first = _delegate(artifacts, cfg, success_direction, "first")
    assert not store.list() and not list(artifacts.glob("rc-*"))

    # The real enqueue has committed. Neither the session nor its coordinator
    # has received the run id yet. An executor can already see that job.
    append = jobs.append_event

    def interrupt_after_queue(root, kind, **fields):
        append(root, kind, **fields)
        if kind == "queued":
            raise PowerLoss

    def controller(directory, lease):
        cs.run_child(directory)
        return SimpleNamespace(pid=100, poll=lambda: 0)

    with monkeypatch.context() as cut:
        cut.setattr(jobs, "append_event", interrupt_after_queue)
        cut.setattr(campaign, "time", SimpleNamespace(sleep=lambda _: pytest.fail("missed queue interruption")))
        with pytest.raises(PowerLoss):
            cs.CampaignSupervisor(artifacts, spawn=controller).scan_once()
            pytest.fail(f"Queue not reached: {cs.status(owner)} {store.load(first['session_id'])['missing']}")
    run, = artifacts.glob("rc-*")
    queued = jobs.read_job(run)
    assert queued["state"] == "queued" and queued["from_stage"] == 9
    assert store.load(first["session_id"])["status"] == "handoff"
    assert cs.status(owner)["phase"] == "handoff" and not cs.status(owner).get("run_id")

    # Run a worker only after its supervisor has recorded the launch. One poll
    # of the real watcher advances the single shared experiment slot once.
    pending = []

    def spawn(root):
        pending.append(root)
        return SimpleNamespace(pid=101, poll=lambda: 0)

    worker = supervisor.Supervisor(artifacts, spawn=spawn, backoff_base_sec=0)
    launches = []

    def tick(_):
        worker.scan_once()
        assert len(pending) == 1 and len(launches) < 3
        root = pending.pop()
        launches.append((root.name, jobs.read_job(root)["from_stage"]))
        done = threading.Event()
        with monkeypatch.context() as process:
            # The child normally exits with its daemon cancellation watcher.
            process.setattr(child, "threading", SimpleNamespace(Thread=threading.Thread, Event=lambda: done))
            try:
                assert child.main([str(root)]) == 0
            except PowerLoss:
                assert read_json(root / "checkpoint.json")["last_completed_stage"] == 12
            finally:
                done.set()

    monkeypatch.setattr(campaign, "time", SimpleNamespace(sleep=tick))
    other, second = _delegate(artifacts, cfg, stop_direction, "second")
    restarted = cs.CampaignSupervisor(artifacts, spawn=controller, backoff_base_sec=0)
    for _ in range(3):
        restarted.scan_once()
    worker.scan_once()
    assert not pending
    assert _delegate(artifacts, cfg, success_direction, "first") == (owner, jobs.read_job(owner))
    assert cs.status(owner)["state"] == "completed", (cs.status(owner), jobs.read_job(run).get("reason"))
    assert cs.status(other)["state"] == "scientific_stop", cs.status(other)
    assert cs.status(owner)["auto_resumes"] == 1 and cs.status(owner)["attempts"] == 2
    assert cs.status(owner)["run_id"] == run.name
    stopped = artifacts / cs.status(other)["run_id"]
    assert stopped != run and set(artifacts.glob("rc-*")) == {run, stopped}
    assert len(store.list()) == 2
    assert sorted(launches) == sorted([(run.name, 9), (run.name, 13), (stopped.name, 9)])
    for record, root in ((first, run), (second, stopped)):
        direction = record["request"]["direction"]
        metric, goal = METRICS[direction]
        job = jobs.read_job(root)
        sid = record["session_id"]
        data = store.load(sid)
        assert data["phase"] == "handed_off" and data["run_id"] == root.name
        assert data["direction"] == direction and data["approved_revision"] == data["revision"] == 2
        assert data["confirmed_card_id"] == "r2-spark-1"
        assert data["cards"][0]["neighbor_check"]["status"] == "checked"
        assert len([u for u in data["usage"] if u["stage"] == "paper_choice"]) == 1
        assert [r["run_id"] for r in data["reviews"] if r.get("run_id")] == [root.name]
        assert job["campaign_id"] == record["campaign_id"] and _events(root).count("queued") == 1
        assert job["auto_approve"] and job["paper_campaign"] and not job.get("to_stage")
        assert job["idempotency_key"] == read_json(root / "ideation_origin.json")["key"] == f"{sid}:2:r2-spark-1"
        brief = read_json(root / "research_brief.json")
        assert brief["topic"] == direction + " candidate"
        assert brief["metrics"] == [{"metric_key": metric, "direction": goal}]
        assert record["request"]["feedback"] in brief["experiment_scope"]
        manifest = read_json(root / "ideation_evidence/manifest.json")
        assert manifest["session_id"] == sid and len(manifest["reading"]) == 3
        assert all(p["title"].startswith(direction.split()[0]) for p in manifest["papers"])
        assert read_json(root / "stage-09/data_plan.json")["targets"][0]["reference"]["paper_id"] in data["reading"]
        assert not job.get("campaign_repairs")

    assert jobs.read_job(run)["brief"] == queued["brief"]
    assert jobs.read_job(run)["auto_resumes"] == 1 and _events(run).count("auto_resume") == 1
    partial, = run.glob("recovery_history/*/stage-13/partial.json")
    assert read_json(partial)["run"] == run.name
    assert cs.status(owner)["last_completed_stage"] == 23 and cs.status(owner)["project_state"] == "completed"
    assert read_json(run / "stage-14/analysis_binding.json")["winner"] == read_json(run / "experiment_tree/best.json")
    assert read_json(run / "stage-16/protocol_check.json")["verdict"] == "proceed"
    delivered = run / "deliverables"
    manuscript = (delivered / "paper.tex").read_text()
    assert success_direction in manuscript and stop_direction not in manuscript
    assert "{article}" in manuscript.splitlines()[0]
    assert read_json(delivered / "verification_report.json")["ok"] is True
    claims = read_json(delivered / "claim_check.json")
    assert claims["unsupported"] == claims["translation"]["unsupported"] == []
    files = read_json(delivered / "paper_manifest.json")["files"]
    assert {"paper.tex", "paper.pdf", "paper_zh.tex", "paper_zh.pdf", "references.bib"} <= files.keys()
    assert any(name.startswith("figures/") for name in files) == (success_direction == TABLES)
    for filename, digest in files.items():
        assert sha256_file(delivered / filename) == digest
    assert cs.status(other)["last_completed_stage"] == 11 and cs.status(other)["project_state"] == "failed"
    marker = read_json(stopped / "scientific_stop.json")
    assert marker["results_sha256"] == sha256_file(result_path(stopped, marker["node"]))
    assert "checks/independent" in marker["reason"] and jobs.read_job(stopped)["auto_resumes"] == 0
    with pytest.raises(ValueError):
        autopaper.resume(other)
    assert cs.status(other)["state"] == "scientific_stop"
    for name in ("stage-13", "experiment_tree/best.json", "deliverables", "failure_reviews"):
        assert not (stopped / name).exists()
    # Post-delivery verification must find later material changes, never restart a model.
    from researchclaw.worker.outcome import verify
    assert verify(owner)["project"]["delivery"]["files"]["paper.tex"] == files["paper.tex"]
    assert verify(other)["project"]["stop"]["results_sha256"] == marker["results_sha256"]
    from researchclaw.worker.summary import summarize
    aggregate=summarize(artifacts)
    assert aggregate["campaigns"]==2 and aggregate["verified_manuscripts"]==1
    assert aggregate["states"]=={"verified_delivery":1,"scientific_stop":1}
    assert aggregate["delivery_time"]["count"]==1
    assert read_json(delivered / "paper_manifest.json")["execution_sha256"]
    # A delivered PDF is not a substitute for the validation result that allowed the experiment to run.
    dry = run / "stage-10/experiment/.rc-validation/validation_result.json"
    saved = dry.read_bytes()
    write_json(dry, {"checks":{"independent":{"passed":False}}, "score":1})
    with pytest.raises(ValueError):
        verify(owner)
    assert summarize(artifacts)["verified_manuscripts"] == 0
    dry.write_bytes(saved)
    assert verify(owner)["state"] == "completed"
    # Crash after final checkpoint, before child.main persists the outcome.
    # Recover the verified files in place, even with no further restart budget.
    jobs.update_job(run,state="running",pid=8921,finished_at=None)
    supervisor.Supervisor(artifacts,max_auto_resumes=0,spawn=lambda *_:pytest.fail("paid rerun")).scan_once()
    assert jobs.read_job(run)["state"]=="completed"
    assert _events(run)[-1]=="recovered_completion"
    assert verify(owner)["project"]["delivery"]["files"]["paper.pdf"]==files["paper.pdf"]
    from researchclaw.worker import bundle, snapshot
    from zipfile import ZipFile
    for project in (run,stopped):
        destination = artifacts / "reports" / project.name
        destination.mkdir(parents=True)
        bound = {}
        data = snapshot.snapshot(project,verified=bound)
        (destination/"index.html").write_text(snapshot.render(data))
        write_json(destination/"snapshot.json",data)
        bundle.export_bundle(project,destination,**bound)
        with ZipFile(destination/"evidence.zip") as arc:
            assert "snapshot.json" in arc.namelist()
            assert ("experiment/results.json" in arc.namelist()) == (project == run)
            assert ("diagnostic/results.json" in arc.namelist()) == (project == stopped)
            assert not any(name.endswith((".npy",".csv",".env")) for name in arc.namelist())
            for line in arc.read("SHA256SUMS").decode().splitlines():
                digest, name = line.split("  ",1)
                assert hashlib.sha256(arc.read(name)).hexdigest() == digest
    (delivered / "paper_zh.tex").write_text("changed after publication")
    with pytest.raises(ValueError, match="交付文件"):
        verify(owner)
    assert summarize(artifacts)["states"]=={"invalid_delivery":1,"scientific_stop":1}
    jobs.update_job(run,state="running",pid=8922,finished_at=None)
    supervisor.Supervisor(artifacts,spawn=lambda *_:pytest.fail("rerun after tampering")).scan_once()
    assert jobs.read_job(run)["state"]=="interrupted" and (delivered/"paper_zh.tex").exists()
    result_path(stopped,marker["node"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="停止回执"):
        verify(other)
    assert not (stopped / "deliverables").exists()


FIRST = "rc-20260101-000000-aaaaaa"
SECOND = "rc-20260101-000001-bbbbbb"


@pytest.mark.parametrize("state,fields,checkpoint", [
    pytest.param("running", {}, {"run_id": SECOND, "last_completed_stage": 12}, id="foreign-project"),
    pytest.param("running", {}, {"last_completed_stage": True}, id="boolean"),
    pytest.param("running", {}, {"last_completed_stage": "invalid"}, id="non-number"),
    pytest.param("running", {}, {"last_completed_stage": -2}, id="negative"),
    pytest.param("running", {}, {"last_completed_stage": 24}, id="past-end"),
    pytest.param("running", {}, {"last_completed_stage": 4}, id="before-brief"),
    pytest.param("running", {}, [], id="not-object"),
    pytest.param("running", {}, None, id="truncated"),
    pytest.param("running", {"auto_resumes": "x"}, {"last_completed_stage": 9}, id="resume-count"),
    pytest.param("queued", {"not_before": "broken"}, {"last_completed_stage": 8}, id="invalid-retry-time"),
    pytest.param("queued", {"queued_at": 42}, {"last_completed_stage": 8}, id="invalid-queue-time"),
    pytest.param("queued", {"attempts": "x"}, {"last_completed_stage": 8}, id="launch-count"),
])
def test_unusable_worker_record_preserves_evidence_and_does_not_block_peer(tmp_path, state, fields, checkpoint):
    broken, ready = tmp_path / FIRST, tmp_path / SECOND
    jobs.write_job(broken, {"run_id": FIRST, "state": state, "materialized": True, "paper_campaign": True,
                            "from_stage": 9, "queued_at": jobs.now(), **fields})
    original = b'{"last_completed_stage":' if checkpoint is None else json.dumps(checkpoint).encode()
    (broken / "checkpoint.json").write_bytes(original)
    write_json(broken / "stage-13/partial.json", {"run": FIRST})
    jobs.write_job(ready, {"run_id": SECOND, "state": "queued", "from_stage": 9, "queued_at": jobs.now()})
    launched = []

    def spawn(directory):
        launched.append(directory)
        return SimpleNamespace(pid=102, poll=lambda: None)

    supervisor.Supervisor(tmp_path, max_concurrent=2, spawn=spawn, backoff_base_sec=0).scan_once()
    assert launched == [ready] and jobs.read_job(ready)["state"] == "running"
    held = jobs.read_job(broken)
    assert held["state"] == "interrupted" and held["invalid_record"] and held["reason"]
    assert (broken / "checkpoint.json").read_bytes() == original
    assert read_json(broken / "stage-13/partial.json") == {"run": FIRST}
    assert not (broken / "recovery_history").exists()


@pytest.mark.parametrize("checkpoint", [
    [], {"last_completed_stage": True}, {"last_completed_stage": -2}, {"last_completed_stage": 4},
    {"run_id": SECOND, "last_completed_stage": 12},
    {"last_completed_stage": 12, "last_completed_name": "CITATION_VERIFY"},
])
def test_status_exposes_project_failure_without_claiming_other_progress(tmp_path, checkpoint):
    record = cs.submit(tmp_path, "fixture.yaml", TABLES, delegated=True)
    directory = cs.path_for(tmp_path, record["campaign_id"])
    jobs.update_job(directory, state="interrupted", run_id=FIRST)
    jobs.write_job(tmp_path / FIRST, {"campaign_id": directory.name, "state": "interrupted",
                                     "from_stage": 9, "reason": "invalid project progress"})
    write_json(directory / "watch.json", [])
    write_json(tmp_path / FIRST / "checkpoint.json", checkpoint)
    view = cs.status(directory)
    assert view["run_id"] == FIRST and view["project_state"] == "interrupted"
    assert view["project_reason"] == "invalid project progress"
    assert view["last_completed_stage"] is None and view["checkpoint_error"] and view["watch_error"]


@pytest.mark.parametrize("checkpoint,expected", [(None, 9), ({"last_completed_stage": 12}, 13)])
def test_missing_initial_and_legacy_checkpoints_still_resume(tmp_path, checkpoint, expected):
    root = tmp_path / FIRST
    jobs.write_job(root, {"run_id": FIRST, "state": "running", "materialized": True,
                          "paper_campaign": True, "from_stage": 9})
    if checkpoint is not None:
        write_json(root / "checkpoint.json", checkpoint)
    supervisor.Supervisor(tmp_path, max_concurrent=0).scan_once()
    job = jobs.read_job(root)
    assert job["state"] == "queued" and job["from_stage"] == expected and job["auto_resumes"] == 1
    assert read_json(root / "checkpoint.json")["last_completed_stage"] == expected - 1


@pytest.mark.parametrize("fields", [
    {"not_before": "broken"}, {"attempts": "x"}, {"state": "running", "auto_resumes": "x"},
])
def test_broken_campaign_schedule_does_not_block_other_direction(tmp_path, fields):
    first = cs.submit(tmp_path, "fixture.yaml", TABLES, delegated=True)
    broken = cs.path_for(tmp_path, first["campaign_id"])
    jobs.update_job(broken, **fields)
    second = cs.submit(tmp_path, "fixture.yaml", AUDIO, delegated=True)
    ready = cs.path_for(tmp_path, second["campaign_id"])
    launched = []

    def spawn(directory, lease):
        launched.append(directory)
        return SimpleNamespace(pid=103, poll=lambda: None)

    cs.CampaignSupervisor(tmp_path, max_concurrent=2, spawn=spawn, backoff_base_sec=0).scan_once()
    assert launched == [ready] and jobs.read_job(ready)["state"] == "running"
    held = jobs.read_job(broken)
    assert held["state"] == "interrupted" and held["invalid_record"] and held["reason"]
    assert held["session_id"] == first["session_id"] and held["request"] == first["request"]
