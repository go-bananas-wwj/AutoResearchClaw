"""Bounded read-only raster checks on already processed, selected HyP3 products.

The control plane can fetch an existing archive, but never submits work or
registers an experimental input. Only the isolated sibling decodes its contents.
"""
from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import requests

from researchclaw.data_acquisition import sources
from researchclaw.data_acquisition.planner import _selection_hash, _selection_summary
from researchclaw.experiment.docker_sandbox import DockerSandbox

_MAX_SAMPLES = 3
_MAX_BYTES = 96 * 1024**2
_MAX_SECONDS = 90
_RASTER_FIELDS = [s for s in sources.INSAR_KEEP if s.endswith(".tif")]

# Fixed code only. No request text, credentials, source URLs or experiment code
# enter the sandbox. Limit decoded data as well as compressed transfer bytes.
_READER = r"""
import hashlib, json, math, signal, sys, zipfile
from pathlib import Path
signal.alarm(30)
import numpy as np
from pyproj import Transformer, Geod
import rasterio
from rasterio.io import MemoryFile

fields = json.loads(sys.argv[1])
root = Path("/probe/data")
rows, failures = [], []

def pixel_size(src):
    if not src.crs:
        return None
    try:
        project = Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True)
        def at(dx, dy):
            return project.transform(*(src.transform * (src.width / 2 + dx, src.height / 2 + dy)))
        center = at(0, 0)
        geod = Geod(ellps="WGS84")
        size = [geod.inv(*center, *at(dx, dy))[2] for dx, dy in ((1, 0), (0, 1))]
        return size if all(math.isfinite(n) and n > 0 for n in size) else None
    except Exception:
        return None

def inspect(field, raw):
    with MemoryFile(raw) as mem, mem.open(driver="GTiff") as src:
        count = src.width * src.height
        if not 0 < count <= 64 * 1024**2 or src.driver != "GTiff":
            raise ValueError("raster_limit_or_format")
        valid = nodata = 0
        for _, window in src.block_windows(1):
            block = src.read(1, window=window, masked=True)
            mask = np.ma.getmaskarray(block)
            valid += int(np.count_nonzero(~mask & np.isfinite(block.data)))
            nodata += int(np.count_nonzero(mask))
        return dict(field=field, sha256=hashlib.sha256(raw).hexdigest(), width=src.width, height=src.height,
                    dtype=src.dtypes[0], band=1, band_count=src.count,
                    crs=src.crs.to_string() if src.crs else None, bounds=list(src.bounds),
                    pixel_size_m=pixel_size(src), valid_ratio=valid/count, nodata_ratio=nodata/count)

archive = None if root.is_dir() else zipfile.ZipFile("/probe/archive.zip")
entries = ([(p.name, p.stat().st_size, p) for p in root.iterdir() if p.is_file() and not p.is_symlink()]
           if not archive else [(i.filename, i.file_size, i) for i in archive.infolist()])
total = 0
for name, size, entry in entries:
    field = next((f for f in fields if name.endswith(f)), None)
    if not field:
        continue
    total += size
    if len(rows) + len(failures) >= 16 or total > 384 * 1024**2 or not 0 < size <= 128 * 1024**2:
        failures.append(dict(field=field, reason="decoded_size_or_count_limit"))
        break
    try:
        row = inspect(field, archive.read(entry) if archive else entry.read_bytes())
        json.dumps(row, allow_nan=False)
        rows.append(row)
    except Exception as exc:
        failures.append(dict(field=field, reason=type(exc).__name__))
if not rows and not failures:
    failures.append(dict(reason="no_supported_raster"))
print(json.dumps(dict(rasters=rows, failures=failures), allow_nan=False))
"""


class _Unavailable(Exception):
    """Public reason only. Never expose request exceptions containing signed URLs."""


def _sandbox(path, docker, check):
    is_dir = path.is_dir()
    mount = "/probe/data" if is_dir else "/probe/archive.zip"
    name = "rc-probe-" + uuid.uuid4().hex
    cmd = ["docker", "run", "--name", name, "--rm", "--pull=never", "--network", "none",
           "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--cpus=1",
           "--memory=768m", "--pids-limit=64", "--user", f"{os.getuid()}:{os.getgid()}",
           "-e", "OPENBLAS_NUM_THREADS=1", "-e", "GDAL_PAM_ENABLED=NO", "-e", "PROJ_NETWORK=OFF",
           "--mount", f"type=bind,src={DockerSandbox._host_visible(path)},dst={mount},readonly",
           "--entrypoint", docker.container_python, docker.image, "-IB", "-c", _READER, json.dumps(_RASTER_FIELDS)]
    check()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            try:
                raw, _ = proc.communicate(timeout=min(1, check()))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
            # Preserve the original cancellation or timeout if the daemon is
            # unavailable. The probe process also has a hard in-container alarm.
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["docker", "rm", "-f", name], timeout=5, check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    check()
    if proc.returncode:
        raise _Unavailable(f"raster_probe_exit_{proc.returncode}")
    return json.loads(raw)


def _selection(run_dir, request, target, receipt):
    """Read the receipt locally. Never search for new products during a probe."""
    key = receipt.get("selection_sha256", "")
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise _Unavailable("missing_selection_receipt")
    path = run_dir / "stage-09" / "catalogue" / f"{key}.json"
    selection = json.loads(path.read_text(encoding="utf-8"))
    if (_selection_hash(request, target, selection) != key
            or _selection_summary(selection, key) != receipt):
        raise _Unavailable("selection_changed")
    return selection


def _checked_path(root, *parts):
    if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in parts):
        raise _Unavailable("invalid_product_identity")
    path = root.joinpath(*parts)
    if path.resolve() != path:
        raise _Unavailable("invalid_cache_path")
    return path


def _download(url, size, path, check):
    """One bounded GET, no redirects, no untrusted URLs in diagnostic output."""
    if not url.startswith("https://"):
        raise _Unavailable("invalid_product_url")
    with requests.get(url, stream=True, timeout=min(5, check()), allow_redirects=False,
                      headers={"Accept-Encoding": "identity"}) as response:
        if response.status_code != 200:
            raise _Unavailable(f"archive_http_{response.status_code}")
        if int(response.headers.get("Content-Length", size)) != size:
            raise _Unavailable("archive_length_mismatch")
        read = getattr(response.raw, "read1", response.raw.read)
        with path.open("wb") as out:
            while out.tell() < size:
                check()
                block = read(min(size - out.tell(), 128 * 1024))
                if not block:
                    raise _Unavailable("archive_truncated")
                out.write(block)


def _inspect(base, docker, row, job, lookup, check):
    info = job["files"][0]
    pair = row["granules"]
    pair_id = f"{pair[0][14:22]}_{pair[1][14:22]}"
    local = _checked_path(base, row["looks"], row["burst"], pair_id)
    marker = local / ".complete"
    if marker.is_file() and not marker.is_symlink() and marker.read_text().strip() == job["job_id"]:
        return _sandbox(local, docker, check)
    archive = _checked_path(base, "_downloads", info["filename"])
    if not archive.name.lower().endswith(".zip"):
        raise _Unavailable("not_a_zip_product")
    size = int(info["size"])
    expected = lookup.get(job["job_id"], {}).get("directory_sha256")

    def inspect(path):
        check()
        if path.stat().st_size != size:
            raise _Unavailable("archive_length_mismatch")
        if expected:
            with path.open("rb") as stream:
                stream.seek(max(0, size - 65536))
                if hashlib.sha256(stream.read(65536)).hexdigest() != expected:
                    raise _Unavailable("archive_directory_changed")
        return _sandbox(path, docker, check)

    if archive.is_file():
        return inspect(archive)
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".probe-") as tmp:
        path = Path(tmp) / "sample.zip"
        _download(info["url"], size, path, check)
        data = inspect(path)
        if data["rasters"] and not data["failures"]:
            # The formal collector already knows how to reuse this exact archive.
            try:
                os.link(path, archive)
            except FileExistsError:
                pass
        return data


def _within_budget(plan, estimates, limits):
    """Match the catalogue check's unrounded sums before reading any data."""
    totals = estimates.get("total", {})
    for key, limit in (("gb", limits.data_max_gb), ("credits", limits.data_max_credits)):
        values = [estimates.get(str(i), {}).get(key) for i in range(len(plan["acquisitions"]))]
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
            return False
        amount = sum(values)
        if amount > limit or totals.get(key) != (round(amount, 2) if key == "gb" else amount):
            return False
    return True


def probe_products(run_dir, config, plan, estimates, lookup, should_stop) -> dict:
    """Sample at most one existing product per selected group, with no scientific verdict."""
    deadline = time.monotonic() + _MAX_SECONDS
    result = {"samples": [], "failures": [],
              "scope": "仅抽查已完成产品的第一波段。有效比例为掩膜有效且有限的像元比例，"
                       "nodata 比例按掩膜计算。像元尺寸为中心处横纵向测地距离（米）。不代表全量覆盖或科学质量。",
              "limits": {"samples": _MAX_SAMPLES, "seconds": _MAX_SECONDS, "bytes": _MAX_BYTES}}

    def check():
        if should_stop():
            raise InterruptedError("运行已被停止")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Unavailable("probe_deadline")
        return remaining

    if should_stop():
        raise InterruptedError("运行已被停止")
    exp = config.experiment
    limits = exp.execution_check
    if not limits.data_base or not _within_budget(plan, estimates, limits):
        result["failures"].append({"reason": "missing_or_over_budget_estimate"})
        return result
    root = Path(limits.data_base).resolve() / "shared" / "hyp3"
    remaining = min(_MAX_BYTES, int(limits.data_max_gb * 1e9))
    result["limits"]["bytes"] = remaining
    seen = set()
    targets = {t["id"]: t for t in plan["targets"]}
    jobs = lookup.get("jobs", {})
    for idx, request in enumerate(plan["acquisitions"]):
        if request.get("tool") != "asf_insar_burst":
            continue
        row = {"acquisition": idx, "target": request["target"]}
        try:
            check()
            selection = _selection(Path(run_dir), request, targets[request["target"]], estimates[str(idx)])
            looks = selection["looks"]
        except InterruptedError:
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, _Unavailable) else type(exc).__name__
            result["failures"].append({**row, "reason": reason})
            if reason == "probe_deadline":
                return result
            continue
        for burst, group in selection["bursts"].items():
            if len(seen) >= _MAX_SAMPLES:
                return result
            row = {"acquisition": idx, "target": request["target"], "looks": looks, "burst": burst}
            try:
                check()
                for pair in group["granule_pairs"]:
                    job = jobs.get((looks, *pair))
                    params = (job or {}).get("job_parameters", {})
                    if (job and job.get("status_code") == "SUCCEEDED" and job.get("expiration_time")
                            and not sources.product_expired(job) and job.get("files") and job.get("job_id")
                            and params.get("looks", "20x4") == looks and list(params.get("granules", [])) == pair):
                        break
                else:
                    result["failures"].append({**row, "reason": "no_completed_unexpired_match"})
                    continue
                if job["job_id"] in seen:
                    continue
                row.update(job_id=job["job_id"], granules=pair)
                seen.add(job["job_id"])
                size = int(job["files"][0]["size"])
                if not 0 < size <= remaining:
                    result["failures"].append({**row, "reason": "archive_byte_limit"})
                    continue
                remaining -= size
                data = _inspect(root, exp.docker, row, job, lookup, check)
                if data["rasters"]:
                    result["samples"].append({**row, "rasters": data["rasters"]})
                result["failures"].extend({**row, **issue} for issue in data["failures"])
            except InterruptedError:
                raise
            except Exception as exc:
                reason = str(exc) if isinstance(exc, _Unavailable) else type(exc).__name__
                result["failures"].append({**row, "reason": reason})
                if reason == "probe_deadline":
                    return result
    return result
