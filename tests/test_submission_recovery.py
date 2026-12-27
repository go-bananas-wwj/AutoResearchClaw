"""A billing intent is durable before a provider can accept it. No real provider requests."""

from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from researchclaw.data_acquisition import sources
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.data_acquisition.submissions import Submissions, request_key


def test_payment_intent_is_unique_across_simultaneous_workers(tmp_path):
    journal = Submissions(tmp_path)
    key = request_key("example", {"item": "a", "version": "1"})
    assert key != request_key("example", {"item": "a", "version": "2"})
    assert key != request_key("another", {"item": "a", "version": "1"})
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: journal.reserve([key]), range(12)))
    assert sum(len(keys) for attempt, keys in claims) == 1
    attempt = next(a for a, keys in claims if keys)
    journal.finish(attempt, accepted=True)
    journal.finish(attempt, accepted=False)
    assert not Submissions(tmp_path).reserve([key])[1]


@pytest.mark.parametrize("status", ["RUNNING", "FAILED"])
def test_old_receipt_prevents_cross_project_rebilling_even_if_listing_is_delayed(tmp_path, monkeypatch, status):
    pairs = [("a", "b"), ("c", "d"), ("e", "f")]
    receipt = tmp_path / "runs/rc-older/hyp3_submissions.jsonl"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"looks": "10x2", "pairs": pairs[:1]}) + "\n")
    tool = sources.AsfInsarBurst()
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": pairs}})
    monkeypatch.setattr(sources, "earthdata_token", lambda: "fixture")
    remote = sources.Hyp3("fixture")
    monkeypatch.setattr(sources, "Hyp3", lambda token: remote)
    monkeypatch.setattr(remote, "credits", lambda: 10)
    post = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(remote.http, "post", post)
    visible = [{"job_parameters": {"granules": list(pairs[1]), "looks": "10x2"}, "status_code": status}]
    monkeypatch.setattr(remote, "all_jobs", lambda: visible)

    def submit(name, looks="10x2"):
        manifest = Manifest(tmp_path / "runs" / name, files_root=tmp_path)
        tool.submit({"looks": looks}, sources.Context(tmp_path, manifest, {}, lambda: False, Mock()))

    submit("rc-next")
    post.assert_called_once()
    assert [j["job_parameters"]["granules"] for j in post.call_args.kwargs["json"]["jobs"]] == [list(pairs[2])]
    # Both the historical receipt and the observed remote job are now durable.
    receipt.unlink()
    visible.clear()
    submit("rc-third")
    post.assert_called_once()
    submit("rc-distinct", "20x4")
    assert post.call_count == 2 and len(post.call_args.kwargs["json"]["jobs"]) == len(pairs)


@pytest.mark.parametrize("body", ["{", '{"looks":"10x2","pairs":[["first"]]}'])
def test_unknown_historical_receipt_never_authorizes_a_purchase(tmp_path, monkeypatch, body):
    receipt = tmp_path / "runs/rc-older/hyp3_submissions.jsonl"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(body)
    tool = sources.AsfInsarBurst()
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": [("first", "second")]}})
    monkeypatch.setattr(sources, "earthdata_token", lambda: "fixture")
    remote = Mock()
    remote.all_jobs.return_value = []
    monkeypatch.setattr(sources, "Hyp3", lambda token: remote)
    manifest = Manifest(tmp_path / "runs/rc-next", files_root=tmp_path)
    with pytest.raises(ValueError):
        tool.submit({}, sources.Context(tmp_path, manifest, {}, lambda: False, Mock()))
    remote.submit.assert_not_called()


@pytest.mark.parametrize("failure", ["timeout", "ack_write", "server", "denied"])
def test_lost_acknowledgment_reconciles_without_second_charge(tmp_path, monkeypatch, failure):
    tool = sources.AsfInsarBurst()
    pair = ("a", "b")
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": [pair]}})
    monkeypatch.setattr(sources, "earthdata_token", lambda: "fixture")
    remote = sources.Hyp3("fixture")
    monkeypatch.setattr(sources, "Hyp3", lambda token: remote)
    monkeypatch.setattr(remote, "credits", lambda: 10)
    post = Mock()
    if failure == "timeout":
        post.side_effect = requests.Timeout("response lost")
    elif failure in ("denied", "server"):
        post.return_value = SimpleNamespace(status_code=401 if failure == "denied" else 503)
    else:
        post.return_value = SimpleNamespace(status_code=200)
    monkeypatch.setattr(remote.http, "post", post)
    monkeypatch.setattr(remote, "all_jobs", lambda refresh=False: [])

    def context(name):
        return sources.Context(tmp_path, Manifest(tmp_path / "runs" / name), {}, lambda: False, Mock(), 0)

    with monkeypatch.context() as event:
        if failure == "ack_write":
            event.setattr(Submissions, "finish", Mock(side_effect=OSError("lost local acknowledgment")))
        with pytest.raises((requests.Timeout, RuntimeError, OSError)):
            tool.submit({}, context("first"))
    assert post.call_count == 1
    post.side_effect = None
    post.return_value = SimpleNamespace(status_code=200)
    # Another scientific project asks for the same inputs while the remote
    # catalogue is still empty. Only a confirmed rejection may be re-issued.
    ctx = context("second")
    tool.submit({}, ctx)
    tool.submit({}, context("first"))
    assert post.call_count == (2 if failure == "denied" else 1)
    row = {"job_parameters": {"granules": list(pair), "looks": "10x2"}, "status_code": "SUCCEEDED"}
    replies = iter([[], [], [], [], [row]])
    monkeypatch.setattr(remote, "all_jobs", lambda refresh=False: next(replies))
    monkeypatch.setattr(tool, "_collect", lambda *args: True)
    assert tool.acquire({}, ctx)["pairs"] == 1
    assert post.call_count == (2 if failure == "denied" else 1)
    assert post.call_args.kwargs["allow_redirects"] is False
