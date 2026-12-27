from types import SimpleNamespace

import pytest

from researchclaw.research_loop.common import read_json
from researchclaw.worker import closeout, report_pdf


def test_failure_record_requires_another_context_and_rejects_unverified_output(tmp_path, monkeypatch):
    payload = {"fixture": "verified"}
    monkeypatch.setattr(closeout, "closure_evidence", lambda *a: payload)
    calls = []

    def ask(client, system, data, **kwargs):
        calls.append((client, system))
        if system == closeout.REPORT:
            return {key: "reported" for key in closeout.FIELDS}
        return {"ok": False, "issues": ["unsupported"], "assessment": "not yet"}

    monkeypatch.setattr(closeout, "ask_json", ask)
    with pytest.raises(ValueError, match="未通过"):
        closeout.create(run_dir=tmp_path, source=tmp_path, config=None, factory=object)
    assert not (tmp_path / "closeout.json").exists()
    assert len({id(item[0]) for item in calls}) == len(calls)
    assert {item[1] for item in calls} == {closeout.REPORT, closeout.REVIEW}


def test_verified_report_has_a_bound_source_and_static_tex(tmp_path, monkeypatch):
    evidence = {"fixture": "A"}
    monkeypatch.setattr(closeout, "closure_evidence", lambda *a: evidence)

    def ask(client, system, data, **kwargs):
        if system == closeout.REVIEW:
            return {"ok": True, "issues": [], "assessment": "checked"}
        return {key: "text" for key in closeout.FIELDS}

    monkeypatch.setattr(closeout, "ask_json", ask)
    record = closeout.create(run_dir=tmp_path, source=tmp_path, config=None, factory=object)
    assert read_json(tmp_path / "closeout.json") == record and record["status"] == "stopped"
    assert record["input_hash"] == closeout.fingerprint([closeout.REPORT, closeout.REVIEW, evidence])
    escaped = report_pdf.escaped(r"\input{a}&%")
    assert r"\input{" not in escaped and r"\%" in escaped and r"\&" in escaped


def test_project_stopped_before_data_can_be_documented_without_a_winner(tmp_path, monkeypatch):
    import json
    from zipfile import ZipFile
    from researchclaw.worker import jobs, snapshot, bundle
    from researchclaw.research_loop.common import write_json

    root = tmp_path / "rc-20260102-000000-abbccc"
    destination = tmp_path / "out"
    destination.mkdir()
    conf = SimpleNamespace(
        experiment=SimpleNamespace(execution_check=SimpleNamespace(data_base=str(tmp_path / "store"))),
        research=SimpleNamespace(topic="default"),
        llm=SimpleNamespace(primary_model="fixture"),
    )
    monkeypatch.setattr(snapshot, "load_job_config", lambda _: conf)
    jobs.write_job(
        root,
        dict(
            paper_campaign=True,
            state="failed",
            run_id=root.name,
            brief={"topic": "Early failure", "scientific_question": "Test"},
            reason="data unavailable",
        ),
    )
    write_json(root / "pipeline_summary.json", {"final_stage": 9, "final_status": "failed"})
    verified = {}
    data = snapshot.snapshot(root, verified=verified)
    assert data["best"] is None and not data["metric_table"] and data["files"] == 0
    assert "data unavailable" in snapshot.render(data) and "暂无已核验" not in snapshot.render(data)
    write_json(destination / "snapshot.json", data)
    (destination / "index.html").write_text(snapshot.render(data))

    def ask(client, system, data, **kwargs):
        if system == closeout.REVIEW:
            return {"ok": True, "issues": [], "assessment": "checked"}
        return {k: "test" for k in closeout.FIELDS}

    monkeypatch.setattr(closeout, "ask_json", ask)
    first = closeout.create(run_dir=destination, source=root, config=conf, factory=object)
    record, inputs = closeout.verified_record(destination, data)
    assert first == record and inputs["primary_metric"] is None
    assert "test" in report_pdf.document(data, record)

    def compile(workdir, **kwargs):
        (workdir / "report.pdf").write_bytes(b"%PDF fixture")
        return {"ok": True, "pages": 1}

    monkeypatch.setattr(report_pdf, "compile_tex", compile)
    report_pdf.export(destination)
    bundle.export_bundle(root, destination, **verified)
    with ZipFile(destination / "evidence.zip") as archive:
        assert "report.pdf" in archive.namelist() and "experiment/results.json" not in archive.namelist()
        assert json.loads(archive.read("review/evidence.json"))["stage"] == 9
    (destination / "report.pdf").write_bytes(b"changed")
    with pytest.raises(ValueError, match="PDF"):
        bundle.export_bundle(root, destination, **verified)
    with pytest.raises(ValueError):
        closeout.verified_record(destination, {**data, "topic": "different"})
    assert not (root / "deliverables").exists()
