"""Offline checks for data acquisition between protocol review and execution."""

from __future__ import annotations

import json
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from researchclaw.data_acquisition import planner, sources
from researchclaw.data_acquisition.manifest import Manifest


def _request(tool, **params):
    return {"tool": tool, "target": "unit", "params": params}


def _review(tmp_path, *acquisitions):
    run = tmp_path / "rc-fixture"
    folder = run / "ideation_evidence" / "related work" / "sample"
    folder.mkdir(parents=True, exist_ok=True)
    quote = "test evidence for a fixture"
    (folder / "fulltext.txt").write_text(quote)
    target = {"id": "unit", "lat": 0, "lon": 0, "reference": {"paper_id": "sample", "quote": quote}}
    plan = {"targets": [target], "acquisitions": list(acquisitions)}
    errors, estimates = planner.validate(plan, run, {"max_credits": 5, "max_gb": 5})
    assert not errors
    return run, json.loads(json.dumps({**plan, "estimates": estimates}))


def _execute(tmp_path, run, plan, stop=lambda: False):
    return planner.execute(plan, run, tmp_path / "data", should_stop=stop, poll_sec=0)


def test_cancel_before_submission_and_between_paid_batches(tmp_path, monkeypatch):
    auth = Mock(side_effect=AssertionError("cancelled requests must not authenticate"))
    monkeypatch.setattr(sources, "earthdata_token", auth)
    tool = sources.AsfInsarBurst()
    ctx = sources.Context(tmp_path, Manifest(tmp_path), {}, lambda: True, Mock())
    with pytest.raises(InterruptedError):
        tool.submit({}, ctx)
    with pytest.raises(InterruptedError):
        _execute(tmp_path, tmp_path / "rc-test", {}, stop=lambda: True)
    auth.assert_not_called()

    remote = sources.Hyp3("fixture")
    post = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(remote.http, "post", post)
    with pytest.raises(InterruptedError):
        remote.submit("fixture", [(str(n), str(n + 1)) for n in range(101)], "10x2",
                      should_stop=lambda: post.called)
    assert post.call_count == 1
    assert len(post.call_args.kwargs["json"]["jobs"]) == 100


def test_resume_after_batch_cancellation_submits_only_unacknowledged_pairs(tmp_path, monkeypatch):
    pairs = [(str(n), str(n + 1)) for n in range(101)]
    tool = sources.AsfInsarBurst()
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": pairs}})
    monkeypatch.setattr(sources, "earthdata_token", lambda: "fixture")
    remote = sources.Hyp3("fixture")
    monkeypatch.setattr(remote, "credits", lambda: 200)
    monkeypatch.setattr(remote, "all_jobs", lambda: [])
    post = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(remote.http, "post", post)
    monkeypatch.setattr(sources, "Hyp3", lambda token: remote)
    ctx = sources.Context(tmp_path, Manifest(tmp_path), {}, lambda: post.called, Mock())
    with pytest.raises(InterruptedError):
        tool.submit({}, ctx)
    restored = sources.Context(tmp_path, Manifest(tmp_path), {}, lambda: False, Mock())
    tool.submit({}, restored)
    assert [len(c.kwargs["json"]["jobs"]) for c in post.call_args_list] == [100, 1]
    assert post.call_args.kwargs["json"]["jobs"][0]["job_parameters"]["granules"] == list(pairs[-1])


def test_submit_once_for_two_requests_and_collect_from_frozen_pairs(tmp_path, monkeypatch):
    pair = ("a" * 14 + "00000001", "b" * 14 + "00000002")
    tool = sources.AsfInsarBurst()
    monkeypatch.setitem(sources.REGISTRY, tool.name, tool)
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": [pair]}})
    request = _request(tool.name)
    run, plan = _review(tmp_path, request, request)
    monkeypatch.setattr(tool, "plan", lambda *a: pytest.fail("catalogue queried again after preflight"))
    monkeypatch.setattr(sources, "earthdata_token", lambda: "fixture")
    remote = sources.Hyp3("fixture")
    monkeypatch.setattr(remote, "credits", lambda: 5)
    post = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(remote.http, "post", post)
    job = {"job_id": "j", "job_parameters": {"granules": pair, "looks": "10x2"},
           "status_code": "SUCCEEDED",
           "files": [{"filename": "fixture.zip", "size": 12, "url": "https://example.invalid/file"}]}
    # Newly submitted jobs do not appear immediately. Collection must not pay again.
    monkeypatch.setattr(remote, "all_jobs", lambda refresh=False: [job] if refresh else [])
    monkeypatch.setattr(sources, "Hyp3", lambda token: remote)

    def archive(url, path, **_):
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("test_corr.tif", b"raster")

    monkeypatch.setattr(sources, "fetch", archive)
    root = _execute(tmp_path, run, plan)
    _execute(tmp_path, run, plan)  # a fresh worker should see the prior acknowledgement
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["jobs"][0]["job_parameters"]["granules"] == list(pair)
    saved = json.loads((root / "hyp3_submissions.jsonl").read_text())
    assert saved["pairs"] == [list(pair)]
    assert Manifest(root).verify()["files"] == 1


@pytest.mark.parametrize("mutation", ["target", "params", "pairs", "credits", "missing"])
def test_reject_changed_or_missing_selection_before_billing(tmp_path, monkeypatch, mutation):
    tool = sources.AsfInsarBurst()
    monkeypatch.setitem(sources.REGISTRY, tool.name, tool)
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": [("a", "b")]}})
    run, plan = _review(tmp_path, _request(tool.name))
    monkeypatch.setattr(sources, "earthdata_token", lambda: pytest.fail("authenticated before verification"))
    if mutation == "target":
        plan["targets"][0]["lat"] = 1
    elif mutation == "params":
        plan["acquisitions"][0]["params"]["looks"] = "5x1"
    elif mutation == "pairs":
        path = next((run / "stage-09" / "catalogue").glob("*.json"))
        saved = json.loads(path.read_text())
        saved["bursts"]["unit"]["granule_pairs"] = [["c", "d"]]
        path.write_text(json.dumps(saved))
    elif mutation == "credits":
        plan["estimates"]["0"]["credits"] = 0
    else:
        del plan["estimates"]
    with pytest.raises(ValueError, match="检索凭证"):
        _execute(tmp_path, run, plan)


def test_poll_limit_is_not_reset_by_oscillating_remote_status(tmp_path, monkeypatch):
    from itertools import cycle

    tool = sources.AsfInsarBurst()
    monkeypatch.setattr(tool, "plan", lambda *a: {"unit": {"pairs": [("a", "b")]}})
    monkeypatch.setattr(sources, "earthdata_token", lambda: "fixture")
    remote = Mock()
    states = cycle(["PENDING", "RUNNING"])

    def poll(refresh):
        assert remote.all_jobs.call_count < 40
        return [{"job_parameters": {"granules": ["a", "b"], "looks": "10x2"},
                 "status_code": next(states)}]

    remote.all_jobs.side_effect = poll
    monkeypatch.setattr(sources, "Hyp3", lambda token: remote)
    ctx = sources.Context(tmp_path, Manifest(tmp_path), {}, lambda: False, Mock(), 0)
    with pytest.raises(RuntimeError, match="未收齐"):
        tool.acquire({}, ctx)
    remote.submit.assert_not_called()


def _stac(monkeypatch, items):
    tool = sources.PlanetaryComputer()
    monkeypatch.setitem(sources.REGISTRY, tool.name, tool)
    monkeypatch.setattr(tool, "_items", lambda *args: items)

    def api(url, **_):
        body = {"collections": [{"id": "fixture"}]} if url.endswith("collections") else {"token": "fixture"}
        return SimpleNamespace(json=lambda: body)

    monkeypatch.setattr(sources.requests, "get", api)
    return tool


@pytest.mark.parametrize("items", [[], [{"id": "a", "assets": {}}],
                                   [{"id": "b", "assets": {"data": {"href": ""}}}]])
def test_stac_rejects_empty_search_or_unavailable_asset_before_review(monkeypatch, items):
    tool = _stac(monkeypatch, items)
    with pytest.raises(ValueError, match="STAC"):
        tool.estimate({"collection": "fixture"}, {})


def test_stac_pins_item_and_asset_and_prunes_obsolete_files(tmp_path, monkeypatch):
    items = [{"id": i, "assets": {key: {"href": f"https://example.invalid/{i}/{key}/file.tif"}
                                  for key in ("x", "y")}} for i in ("a", "b")]
    tool = _stac(monkeypatch, items)
    requests = [_request(tool.name, collection="fixture", asset=key) for key in ("x", "y")]
    run, plan = _review(tmp_path, *requests)
    _, smaller = _review(tmp_path, requests[0])
    monkeypatch.setattr(tool, "_items", lambda *a: pytest.fail("queried catalogue again"))
    downloads = []

    def fetch(url, dest):
        downloads.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(url.partition("?")[0].encode())

    monkeypatch.setattr(sources, "fetch", fetch)
    root = _execute(tmp_path, run, plan)
    entries = [e for e in Manifest(root).data["entries"] if e.get("path")]
    assert len({e["path"] for e in entries}) == 4
    assert all("?" not in e["source_url"] for e in entries)
    _execute(tmp_path, run, smaller)
    after = Manifest(root)
    assert len(downloads) == 4 and after.verify()["files"] == 2
    assert {e["asset"] for e in after.data["entries"] if e.get("path")} == {"x"}
    current = next(e for e in after.data["entries"] if e.get("path"))
    (after.root / current["path"]).write_bytes(b"tamper")
    with pytest.raises(RuntimeError, match="哈希不符"):
        _execute(tmp_path, run, smaller)


def test_missing_snapshot_can_only_be_recovered_with_identical_catalogue(tmp_path, monkeypatch):
    tool = sources.AsfInsarBurst()
    monkeypatch.setitem(sources.REGISTRY, tool.name, tool)
    search = Mock(return_value={"test": {"pairs": [("a", "b")]}})
    monkeypatch.setattr(tool, "plan", search)
    run, plan = _review(tmp_path, _request(tool.name))
    receipt = plan["estimates"]["0"]
    snapshot = run / "stage-09" / "catalogue" / (receipt["selection_sha256"] + ".json")
    assert "granule_pairs" not in json.dumps(receipt)
    contents = json.loads(snapshot.read_text())
    snapshot.unlink()
    assert planner._load_selection(run, plan["acquisitions"][0], plan["targets"][0], receipt) == contents
    assert search.call_count == 2 and snapshot.is_file()
    snapshot.unlink()
    search.return_value = {"test": {"pairs": [("a", "c")]}}
    monkeypatch.setattr(sources, "earthdata_token", lambda: pytest.fail("billed a different pair"))
    with pytest.raises(ValueError, match="检索凭证"):
        _execute(tmp_path, run, plan)
    assert search.call_count == 3 and not snapshot.exists()


def test_each_acquisition_requires_nonempty_files_even_on_resume(tmp_path, monkeypatch):
    tool = Mock()
    tool.estimate.return_value = {"credits": 0, "gb": 0}
    monkeypatch.setitem(sources.REGISTRY, "test", tool)
    run, plan = _review(tmp_path, _request("test"), _request("test"))
    previous = Manifest(tmp_path / "data" / "runs" / run.name, files_root=tmp_path / "data")
    old = previous.root / "old"
    old.parent.mkdir()
    old.write_bytes(b"old")
    previous.add_file("old", old, kind="fixture", target="unit", source_url="", license="")
    previous.save()

    def acquire(params, ctx):
        if tool.acquire.call_count == 1:
            ctx.register("cached", old, source_url="", license="", kind="fixture", target="unit")

    tool.acquire.side_effect = acquire
    with pytest.raises(RuntimeError, match=r"acquisitions\[1\].*未取得有效"):
        _execute(tmp_path, run, plan)
    tool.acquire.reset_mock()
    tool.acquire.side_effect = None
    with pytest.raises(RuntimeError, match=r"acquisitions\[0\].*未取得有效"):
        _execute(tmp_path, run, plan)


def test_calendar_binds_actual_dates_and_tracks():
    group = {"pairs": [("one", "two")], "scenes": [
        {"time": "2020-01-29T00:00", "granule": "one", "direction": "ASCENDING", "path": 33},
        {"time": "2020-02-10T00:00", "granule": "two", "direction": "ASCENDING", "path": 33}]}
    assert sources._acquisition_calendar(group) == {
        "flight_directions": ["ASCENDING"], "orbit_paths": ["33"],
        "pair_dates": [["2020-01-29", "2020-02-10"]]}


def test_preview_reads_zip_directory_only(monkeypatch):
    import io
    from contextlib import nullcontext
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr("example_corr.tif", b"x" * 100000)
        z.writestr("unrelated_data", b"data")
        z.writestr("empty_conncomp.tif", b"")
    size = len(body.getvalue())
    resp = SimpleNamespace(status_code=206, raw=io.BytesIO(body.getvalue()[-65536:]),
                           headers={"Content-Range": f"bytes {size-65536}-{size-1}/{size}"})
    call = Mock(return_value=nullcontext(resp))
    monkeypatch.setattr(sources.requests, "get", call)
    schema = sources.product_schema({"size": size, "url": "https://example.invalid/product"})
    assert schema["sample_fields"] == ["_corr.tif"]
    assert call.call_args.kwargs["headers"]["Range"] == f"bytes={size-65536}-{size-1}"
    resp.status_code = 200
    with pytest.raises(ValueError, match="Range"):
        sources.product_schema({"size": size, "url": "https://example.invalid/product"})


def test_hyp3_expired_products_do_not_shadow_accessible_look_variants(monkeypatch):
    def job(look, age):
        return {"job_parameters": {"granules": ["a", "b"], "looks": look},
                "job_id": look + age, "expiration_time": age + "-01-01T00:00:00Z",
                "status_code": "SUCCEEDED", "files": [{}]}
    jobs = [job("20x4", "2099"), job("10x2", "2001"), job("20x4", "2001")]
    monkeypatch.setattr(sources, "Hyp3", lambda t: SimpleNamespace(all_jobs=lambda: jobs))
    monkeypatch.setattr(sources, "earthdata_token", lambda: None)
    monkeypatch.setattr(sources, "product_schema", lambda f: {"sample_fields": ["_corr.tif"]})
    groups = {"burst": {"granule_pairs": [["a", "b"]]}}
    cache = {}
    preview = sources.preview_processed({"looks": "10x2", "bursts": groups}, cache)["burst"]
    assert preview["expired_only"] == 1 and preview["completed_pairs"] == 0
    assert preview["other_looks_completed"] == {"20x4": 1}
    current = sources.preview_processed({"looks": "20x4", "bursts": groups}, cache)["burst"]
    assert current["expired_only"] == 0 and current["sample_job_id"] == "20x42099"


def test_failed_job_filter_respects_observed_status_and_look(monkeypatch):
    def row(a, b, status, looks="10x2"):
        return {"job_parameters": {"granules": [a, b], "looks": looks},
                "status_code": status, "job_id": a+b+status}
    listing = [row("a", "b", "FAILED"), row("b", "c", "FAILED"), row("b", "c", "RUNNING"),
               row("c", "d", "FAILED"), row("c", "d", "SUCCEEDED"), row("d", "e", "FAILED", "20x4")]
    monkeypatch.setattr(sources, "earthdata_token", lambda: None)
    monkeypatch.setattr(sources, "Hyp3", lambda t: SimpleNamespace(all_jobs=lambda: listing))
    tool = sources.AsfInsarBurst()
    pairs = [("a", "b"), ("b", "c"), ("c", "d"), ("d", "e"), ("e", "f")]
    monkeypatch.setattr(tool, "plan", lambda *args: {"burst": {"pairs": list(pairs)}})
    assert tool.estimate({}, {})["credits"] == 5
    est = tool.estimate({"missing_policy": "exclude_terminal_failures"}, {})
    assert est["credits"] == 4 and est["original_pairs"] == 5
    assert est["bursts"]["burst"]["granule_pairs"] == [list(p) for p in pairs[1:]]
    assert est["excluded_failures"] == [{"burst": "burst", "looks": "10x2", "job_id": "abFAILED",
                                         "granules": ["a", "b"], "status": "FAILED"}]
