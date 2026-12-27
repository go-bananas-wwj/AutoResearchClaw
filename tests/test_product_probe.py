"""Only synthetic metadata and fixtures. No HyP3 account or external network."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest

from researchclaw.config import DockerSandboxConfig, ExecutionCheckConfig
from researchclaw.data_acquisition import planner, probe, sources

_IMAGE = "researchclaw/sandbox-rs:latest"
# Synthetic 2x2 EPSG:3857 uint8 TIFF, 10 m grid, pixels [[0,1],[1,1]], nodata=0.
_TIFF = base64.b64decode(
    "SUkqAAgAAAAQAAABAwABAAAAAgAAAAEBAwABAAAAAgAAAAIBAwABAAAACAAAAAMBAwABAAAAAQAAAAYBAwABAAAA"
    "AQAAABEBBAABAAAAdwEAABUBAwABAAAAAQAAABYBAwABAAAAAgAAABcBBAABAAAABAAAABwBAwABAAAAAQAAAFMB"
    "AwABAAAAAQAAAA6DDAADAAAAzgAAAIKEDAAGAAAA5gAAAK+HAwAgAAAAFgEAALGHAgAhAAAAVgEAAIGkAgACAAAA"
    "MAAAAAAAAAAAAAAAAAAkQAAAAAAAACRAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "ADRAAAAAAAAAAAABAAEAAAAHAAAEAAABAAEAAQQAAAEAAQACBLGHGQAAAAEIsYcHABkABggAAAEAjiMADAAAAQARD"
    "wQMAAABACkjV0dTIDg0IC8gUHNldWRvLU1lcmNhdG9yfFdHUyA4NHwAAAEBAQ==")


def _archive():
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr(zipfile.ZipInfo("folder/example_corr.tif"), _TIFF)
        z.writestr(zipfile.ZipInfo("ignored.txt"), b"not metadata")
    return raw.getvalue()


def _case(tmp_path, count=1):
    run = tmp_path / "rc-probe"
    config = SimpleNamespace(experiment=SimpleNamespace(
        execution_check=ExecutionCheckConfig(data_base=str(tmp_path / "data")),
        docker=DockerSandboxConfig(image=_IMAGE)))
    target = {"id": "unit"}
    request = {"target": target["id"], "tool": sources.AsfInsarBurst.name, "params": {"looks": "10x2"}}
    plan = {"targets": [target], "acquisitions": [request]}
    lookup = {"jobs": {}}
    groups = {}
    for i in range(count):
        pair = ["a" * 14 + f"{i:08d}", "b" * 14 + f"{i+1:08d}"]
        groups[f"burst{i}"] = {"pairs": 1, "scenes": 2, "granule_pairs": [pair]}
        job_id = f"fixture{i}"
        lookup["jobs"][("10x2", *pair)] = {
            "job_id": job_id, "job_parameters": {"looks": "10x2", "granules": pair},
            "expiration_time": "2099-01-01T00:00:00Z", "status_code": "SUCCEEDED",
            "files": [{"size": len(_archive()), "filename": job_id + ".zip",
                       "url": "https://example.invalid/archive?ticket=private"}]}
    selection = {"looks": "10x2", "bursts": groups, "credits": count, "gb": 0.03 * count}
    estimates = {"0": planner._selection_receipt(run, request, target, selection),
                 "total": {"gb": 0.03 * count, "credits": count}}
    return run, config, plan, estimates, lookup


def _product_paths(case):
    settings = case[1].experiment.execution_check
    job = next(iter(case[-1]["jobs"].values()))
    params = job["job_parameters"]
    return sources.product_paths(Path(settings.data_base) / "shared/hyp3", params["looks"],
                                 "burst0", params["granules"], job["job_id"])


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def blocked(*a, **kw):
        pytest.fail("unexpected network or account access")
    monkeypatch.setattr(probe.requests, "get", blocked)
    monkeypatch.setattr(sources, "earthdata_token", blocked)
    monkeypatch.setattr(sources.AsfInsarBurst, "submit", blocked)
    monkeypatch.setattr(sources.AsfInsarBurst, "acquire", blocked)


def _read(*args):
    return {"rasters": [{"field": "_corr.tif", "valid_ratio": 0.75}], "failures": []}


@pytest.mark.parametrize("fault", ["expired", "pending", "different_pair", "different_looks", "unlisted",
                                   "unknown_expiry", "different_request", "budget", "tampered", "missing"])
def test_ineligible_product_cannot_be_opened(tmp_path, monkeypatch, fault):
    run, config, plan, estimates, lookup = _case(tmp_path)
    remote = next(iter(lookup["jobs"].values()))
    if fault == "expired":
        remote["expiration_time"] = "2000-01-01T00:00:00Z"
    elif fault == "pending":
        remote["status_code"] = "RUNNING"
    elif fault == "different_pair":
        remote["job_parameters"]["granules"] = ["unrelated", "pair"]
    elif fault == "different_looks":
        remote["job_parameters"]["looks"] = "20x4"
    elif fault == "unlisted":
        lookup.clear()
    elif fault == "unknown_expiry":
        remote.pop("expiration_time")
    elif fault == "different_request":
        plan["acquisitions"][0]["target"] = "other"
    elif fault == "budget":
        estimates["total"]["credits"] += 100000
    elif fault == "tampered":
        path = next((run / "stage-09/catalogue").glob("*.json"))
        path.write_text("{}")
    elif fault == "missing":
        next((run / "stage-09/catalogue").glob("*.json")).unlink()
    monkeypatch.setattr(probe, "_inspect", lambda *a: pytest.fail("opened ineligible product"))
    report = probe.probe_products(run, config, plan, estimates, lookup, lambda: False)
    assert not report["samples"] and report["failures"]


def test_bounded_selection_ignores_other_jobs_and_keeps_partial_failures(tmp_path, monkeypatch):
    case = _case(tmp_path, count=6)
    inspect = Mock(side_effect=[RuntimeError("never log a request URL?ticket=private"), _read(), _read()])
    monkeypatch.setattr(probe, "_inspect", inspect)
    report = probe.probe_products(*case, lambda: False)
    assert inspect.call_count == report["limits"]["samples"] == 3
    assert len(report["samples"]) == 2
    assert report["failures"][0]["reason"] == "RuntimeError"
    assert "private" not in json.dumps(report)
    assert not (tmp_path / "data/runs").exists()


def test_never_exceeds_byte_budget_or_continues_after_cancellation(tmp_path, monkeypatch):
    case = _case(tmp_path, count=3)
    inspect = Mock(return_value=_read())
    monkeypatch.setattr(probe, "_inspect", inspect)
    monkeypatch.setattr(probe, "_MAX_BYTES", len(_archive()))
    report = probe.probe_products(*case, lambda: False)
    assert inspect.call_count == 1
    assert len(report["failures"]) == 2
    with pytest.raises(InterruptedError):
        probe.probe_products(*case, lambda: True)
    assert inspect.call_count == 1


def test_download_reuses_only_verified_archive_without_formal_manifest(tmp_path, monkeypatch):
    case = _case(tmp_path)
    case[-1]["fixture0"] = {"directory_sha256": hashlib.sha256(_archive()).hexdigest()}
    raw = _archive()
    response = Mock(status_code=200, headers={"Content-Length": str(len(raw))}, raw=io.BytesIO(raw))
    from contextlib import nullcontext
    get = Mock(return_value=nullcontext(response))
    monkeypatch.setattr(probe.requests, "get", get)
    reader = Mock(return_value=_read())
    monkeypatch.setattr(probe, "_sandbox", reader)
    first = probe.probe_products(*case, lambda: False)
    _, archive = _product_paths(case)
    assert first["samples"] and archive.read_bytes() == raw
    assert first == probe.probe_products(*case, lambda: False)
    get.assert_called_once()
    assert get.call_args.kwargs["allow_redirects"] is False
    assert "ticket" not in json.dumps(first)
    assert not list(tmp_path.rglob("data_manifest.json"))
    assert not list(archive.parent.glob(".probe-*"))
    archive.write_bytes(b"x" * len(raw))
    bad = probe.probe_products(*case, lambda: False)
    assert not bad["samples"] and bad["failures"][0]["reason"] == "archive_directory_changed"


def test_same_archive_filename_cannot_substitute_for_another_job(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _, original = _product_paths(case)
    original.parent.mkdir(parents=True)
    original.write_bytes(_archive())
    unbound = original.parent / "fixture0.zip"
    unbound.write_bytes(_archive())
    job = next(iter(case[-1]["jobs"].values()))
    job["job_id"] = "another"
    _, other = _product_paths(case)
    assert original != other
    download = Mock(side_effect=lambda url, size, path, check: path.write_bytes(_archive()))
    monkeypatch.setattr(probe, "_download", download)
    monkeypatch.setattr(probe, "_sandbox", _read)
    assert probe.probe_products(*case, lambda: False)["samples"]
    download.assert_called_once()
    assert other.read_bytes() == original.read_bytes() == unbound.read_bytes() == _archive()


def test_cancel_during_read_removes_temporary_product(tmp_path, monkeypatch):
    from contextlib import nullcontext
    case = _case(tmp_path)
    get = Mock(return_value=nullcontext(Mock(status_code=200, headers={}, raw=io.BytesIO(_archive()))))
    monkeypatch.setattr(probe.requests, "get", get)
    with pytest.raises(InterruptedError):
        probe.probe_products(*case, lambda: get.called)
    assert not list(tmp_path.rglob("*.zip")) and not list(tmp_path.rglob(".probe-*"))


def test_archive_or_extracted_raster_mounted_alone_read_only(tmp_path, monkeypatch):
    case = _case(tmp_path)
    folder = tmp_path / "data/shared/hyp3/10x2/burst0/00000000_00000001"
    folder.mkdir(parents=True)
    (folder / ".complete").write_text("fixture0")
    (folder / "example_corr.tif").write_bytes(_TIFF)
    host = Mock(return_value=Path("/host/test-data"))
    monkeypatch.setattr(probe.DockerSandbox, "_host_visible", host)
    proc = Mock(returncode=0)
    proc.communicate.return_value = (json.dumps(_read()).encode(), None)
    launch = Mock(return_value=proc)
    monkeypatch.setattr(probe.subprocess, "Popen", launch)
    assert probe.probe_products(*case, lambda: False)["samples"]
    host.assert_called_once_with(folder)
    args = launch.call_args.args[0]
    assert args[args.index("--network") + 1] == "none"
    assert "--read-only" in args and "--pull=never" in args
    assert [s for s in args if "type=bind" in s] == ["type=bind,src=/host/test-data,dst=/probe/data,readonly"]
    assert "ticket" not in str(args)


def test_docker_sibling_reads_real_geotiff_mask_and_geometry():
    if not shutil.which("docker") or subprocess.run(
            ["docker", "image", "inspect", _IMAGE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        pytest.skip("offline rasterio sibling image is absent")
    # /app is mounted from the host repo. /tmp inside rc-worker is not.
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".probe-test-") as tmp:
        root = Path(tmp)
        case = _case(root)
        _, archive = _product_paths(case)
        archive.parent.mkdir(parents=True)
        archive.write_bytes(_archive())
        zipped = probe.probe_products(*case, lambda: False)
        assert not zipped["failures"], zipped
        row = zipped["samples"][0]["rasters"][0]
        assert row["field"] == "_corr.tif" and row["crs"] == "EPSG:3857"
        assert row["bounds"] == [0, 0, 20, 20] and row["width"] == row["height"] == 2
        assert row["pixel_size_m"] == pytest.approx([10, 10], abs=0.1)
        assert row["valid_ratio"] == 0.75 and row["nodata_ratio"] == 0.25
        assert not {"mean", "values", "histogram"}.intersection(row)
        folder = root / "data/shared/hyp3/10x2/burst0/00000000_00000001"
        folder.mkdir(parents=True)
        (folder / ".complete").write_text("fixture0")
        (folder / "example_corr.tif").write_bytes(_TIFF)
        archive.unlink()
        assert probe.probe_products(*case, lambda: False) == zipped
        assert not list(root.rglob("data_manifest.json"))


def test_probe_budget_is_checked_against_each_receipt_before_rounding(tmp_path):
    run, config, plan, estimates, lookup = _case(tmp_path)
    config.experiment.execution_check = ExecutionCheckConfig(data_base=str(tmp_path), data_max_gb=0.03)
    estimates["0"]["gb"] = 0.034
    report = probe.probe_products(run, config, plan, estimates, lookup, lambda: False)
    assert report["failures"] == [{"reason": "missing_or_over_budget_estimate"}]


@pytest.mark.parametrize("tool", ["http_file", "zenodo_record"])
def test_probe_uses_the_same_byte_precision_as_a_mixed_data_plan(tmp_path, monkeypatch, tool):
    run, config, plan, estimates, lookup = _case(tmp_path)
    plan["acquisitions"].append({"target": "unit", "tool": tool})
    estimates["1"] = {"credits": 0, "bytes": 27, "gb": 27 / 1e9}
    estimates["total"]["gb"] = 0.030000027
    inspect = Mock(return_value=_read())
    monkeypatch.setattr(probe, "_inspect", inspect)
    assert probe.probe_products(run, config, plan, estimates, lookup, lambda: False)["samples"]
    config.experiment.execution_check = ExecutionCheckConfig(data_base=str(tmp_path), data_max_gb=0.03)
    for total in (0.030000027, 0.03):
        estimates["total"]["gb"] = total
        result = probe.probe_products(run, config, plan, estimates, lookup, lambda: False)
        assert result["failures"] == [{"reason": "missing_or_over_budget_estimate"}]
    inspect.assert_called_once()


def test_probe_deadline_is_returned_as_diagnostic_before_io(tmp_path, monkeypatch):
    case = _case(tmp_path)
    monkeypatch.setattr(probe, "_MAX_SECONDS", 0)
    report = probe.probe_products(*case, lambda: False)
    assert not report["samples"] and report["failures"][0]["reason"] == "probe_deadline"


def test_stopping_sandbox_cleans_up_only_its_own_sibling(tmp_path, monkeypatch):
    proc = Mock()
    proc.poll.return_value = None
    launch = Mock(return_value=proc)
    cleanup = Mock(side_effect=subprocess.TimeoutExpired("docker", 5))
    monkeypatch.setattr(probe.subprocess, "Popen", launch)
    monkeypatch.setattr(probe.subprocess, "run", cleanup)

    def check():
        if launch.called:
            raise InterruptedError("cancelled")
        return 1

    with pytest.raises(InterruptedError, match="cancelled"):
        probe._sandbox(tmp_path, DockerSandboxConfig(image=_IMAGE), check)
    args = launch.call_args.args[0]
    name = args[args.index("--name") + 1]
    assert name.startswith("rc-probe-") and cleanup.call_args.args[0] == ["docker", "rm", "-f", name]
    proc.kill.assert_called_once()


@pytest.mark.parametrize("fault", ["short", "oversize", "redirect", "malformed"])
def test_incomplete_download_is_not_promoted_to_shared_cache(tmp_path, monkeypatch, fault):
    from contextlib import nullcontext
    case = _case(tmp_path)
    raw = _archive()
    response = Mock(status_code=302 if fault == "redirect" else 200,
                    headers={"Content-Length": str(len(raw) + int(fault == "oversize"))},
                    raw=io.BytesIO(raw[:10] if fault == "short" else raw))
    monkeypatch.setattr(probe.requests, "get", lambda *a, **kw: nullcontext(response))
    reader = Mock(return_value={"rasters": [], "failures": [{"reason": "bad_archive"}]})
    monkeypatch.setattr(probe, "_sandbox", reader)
    report = probe.probe_products(*case, lambda: False)
    assert not report["samples"] and report["failures"]
    assert reader.called == (fault == "malformed")
    assert not list(tmp_path.rglob("*.zip")) and not list(tmp_path.rglob(".probe-*"))
