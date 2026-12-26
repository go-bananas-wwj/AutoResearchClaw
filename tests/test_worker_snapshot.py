from researchclaw.worker.snapshot import render


def test_snapshot_escapes_text_and_does_not_count_repeated_comparisons():
    data = {"best": {"metric_key": "loss", "node": "n1", "metric": 0.1, "direction": "minimize",
                     "results_sha256": "a"*64}, "supplement": [
        {"id": "A", "values": {"full_model_loss": 0.1, "baseline_loss": 0.2}, "limitations": "<b>text"},
        {"id": "B", "values": {"same_baseline_loss": 0.2}, "limitations": ""}],
        "files": 9, "products": 1, "excluded": 0, "bytes": 5, "diagnostic": {},
        "state": "failed", "stage": 16, "reason": "HTTP 402", "run_id": "demo",
        "topic": "<script>x</script>", "question": "A&B", "metric_table": {},
        "limitations": ["scope"], "usage": {"records": 0, "prompt_tokens": 0, "completion_tokens": 0},
        "created": "date"}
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
