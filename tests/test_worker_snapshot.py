from researchclaw.worker.snapshot import render


def test_snapshot_escapes_text_and_does_not_count_repeated_comparisons():
    data = {
        "best": {
            "metric_key": "loss",
            "node": "n1",
            "metric": 0.1,
            "direction": "minimize",
            "results_sha256": "a" * 64,
        },
        "supplement": [
            {"id": "A", "values": {"full_model_loss": 0.1, "baseline_loss": 0.2}, "limitations": "<b>text"},
            {"id": "B", "values": {"same_baseline_loss": 0.2}, "limitations": ""},
        ],
        "files": 9,
        "products": 1,
        "excluded": 0,
        "bytes": 5,
        "diagnostic": {},
        "state": "failed",
        "stage": 16,
        "reason": "HTTP 402",
        "run_id": "demo",
        "topic": "<script>x</script>",
        "question": "A&B",
        "metric_table": {},
        "limitations": ["scope"],
        "usage": {"records": 0, "prompt_tokens": 0, "completion_tokens": 0},
        "created": "date",
    }
    report = render(data)
    assert "<script>" not in report and "A&amp;B" in report
    assert report.count('class="bar"') == 2
    assert "HTTP 402" not in report and "余额不足" in report
    assert "same_baseline_loss" in report


def test_local_package_rejects_sensitive_and_unsafe_members(monkeypatch):
    import pytest
    from researchclaw.worker.bundle import safe_member

    monkeypatch.setenv("FIXTURE_API_KEY", "only-a-dummy-fixture")
    for name in ("../private", "/absolute", ".env", "folder/.config", "data/../config", "folder\\file"):
        with pytest.raises(ValueError):
            safe_member(name, b"plain")
    with pytest.raises(ValueError):
        safe_member("sample.py", b"only-a-dummy-fixture")
    safe_member("code/entry.py", b"print('hello')")


def test_failure_snapshot_keeps_final_model_advice_separate_from_a_measured_stop(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from zipfile import ZipFile
    import pytest
    from researchclaw.research_loop.common import write_json
    from researchclaw.worker import jobs, snapshot, bundle

    root = tmp_path / "rc-20260101-000000-000001"
    folder = tmp_path / "reports"
    cfg = SimpleNamespace(
        experiment=SimpleNamespace(execution_check=SimpleNamespace(data_base=str(tmp_path / "store"))),
        research=SimpleNamespace(topic="fixture"),
    )
    monkeypatch.setattr(snapshot, "load_job_config", lambda _: cfg)
    jobs.write_job(
        root,
        {
            "run_id": root.name,
            "state": "failed",
            "paper_campaign": True,
            "finished_at": "2026-01-01T00:00:00+00:00",
            "attempts": 3,
        },
    )
    write_json(
        root / "pipeline_summary.json", {"run_id": root.name, "final_status": "failed", "final_stage": 10}
    )
    write_json(
        root / "stage-09/exp_plan.yaml",
        {"result_contract": "protocol_checks_v1", "protocol_actions": {"input": {"result_key": "actual"}}},
    )
    trial = root / "stage-10/experiment/.rc-validation"
    write_json(trial / "execution.json", {"returncode": 0, "metrics": {"score": 1}})
    write_json(trial / "sandbox/_project_2/outputs/results.json", {"checks": {"actual": {"passed": False}}})
    vote = {
        "action": "redesign",
        "cause": "input rejected <tag>",
        "evidence": "insufficient",
        "correction": "plan",
        "verification": "verify",
    }
    for name, when in [("a" * 64, "2025-12-31T23:50:00+00:00"), ("b" * 64, "2026-01-01T00:00:10+00:00")]:
        path = root / "failure_reviews" / name
        write_json(path / "attempt-0.json", vote)
        write_json(path / "decision.json", {**vote, "stage": 10, "input_hash": name, "at": when})
    verified = {}
    data = snapshot.snapshot(root, verified=verified)
    assert data["implementation_record"]["trial_veto"]
    assert data["implementation_record"]["diagnosis"]["action"] == "redesign"
    assert not data["delivery"] and not data["stop"] and not data["metric_table"]
    write_json(folder / "snapshot.json", data)
    timed = {**data, "started": "2026-01-01T00:00:00+00:00", "finished": "2026-01-01T01:23:45+00:00"}
    assert "1 小时 23 分钟" in snapshot.render(timed) and "不代表 GPU 用时" in snapshot.render(timed)
    html = snapshot.render(data)
    assert "模型建议重新设计" in html and "准入停止信号" in html and "&lt;tag&gt;" in html
    (folder / "index.html").write_text(html)
    bundle.export_bundle(root, folder, **verified)
    with ZipFile(folder / "evidence.zip") as z:
        assert "diagnostic/validation_stop.json" in z.namelist()
        assert not any("a" * 64 in k for k in z.namelist())
        assert json.loads(z.read("diagnostic/validation_stop.json"))["checks"]["actual"]["passed"] is False
    (path / "decision.json").unlink()
    with pytest.raises(ValueError, match="失败记录"):
        bundle.export_bundle(root, folder, **verified)


def test_stopped_bundle_checks_the_original_alternate_location(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from zipfile import ZipFile
    from researchclaw.pipeline.experiment_tree import result_path
    from researchclaw.pipeline.result_checks import preserve_stop
    from researchclaw.research_loop.common import write_json
    from researchclaw.worker import jobs, snapshot, bundle

    root = tmp_path / "rc-20260101-000000-000002"
    folder = tmp_path / "reports"
    cfg = SimpleNamespace(
        experiment=SimpleNamespace(execution_check=SimpleNamespace(data_base=str(tmp_path / "data"))),
        research=SimpleNamespace(topic="fixture"),
    )
    monkeypatch.setattr(snapshot, "load_job_config", lambda _: cfg)
    jobs.write_job(root, {"paper_campaign": True, "state": "failed"})
    original = b'{"stopped":true}'
    write_json(result_path(root, "n1"), {"score": 1})
    preserve_stop(root, "n1", "gate", original, {}, source="outputs/results.json")
    bound = {}
    report = snapshot.snapshot(root, verified=bound)
    write_json(folder / "snapshot.json", report)
    (folder / "index.html").write_text(snapshot.render(report))
    bundle.export_bundle(root, folder, **bound)
    with ZipFile(folder / "evidence.zip") as z:
        assert z.read("diagnostic/results.json") == original
