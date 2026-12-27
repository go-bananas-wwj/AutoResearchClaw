"""Generic data-source tools.  They execute parameters; they make no research choices.

Which targets, places, time windows and sources an experiment needs is decided
by the pipeline model in ``data_plan.json`` (see :mod:`.planner`).  Each tool
here offers ``estimate(params)`` (real catalogue queries, no downloads) and
``acquire(params, ctx)`` (resumable, hash-registered downloads).

Shared storage under ``<base>/shared/`` is keyed by source identifiers
(burst pair, STAC item, URL hash), so different runs reuse files and HyP3
jobs instead of paying twice.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from researchclaw.data_acquisition import public_file
from researchclaw.data_acquisition.download import fetch
from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.data_acquisition.submissions import Submissions, request_key
from researchclaw.data_acquisition.zenodo import ZenodoRecord

logger = logging.getLogger(__name__)

ASF_SEARCH = "https://api.daac.asf.alaska.edu/services/search/param"
HYP3 = "https://hyp3-api.asf.alaska.edu"
EDL_TOKEN = "https://urs.earthdata.nasa.gov/api/users/find_or_create_token"
PC_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
PC_SAS = "https://planetarycomputer.microsoft.com/api/sas/v1/token"
INSAR_KEEP = ("_wrapped_phase.tif", "_corr.tif", "_unw_phase.tif", "_conncomp.tif",
              "_lv_theta.tif", "_lv_phi.tif", "_dem.tif", ".txt", ".md")
_JOB_PRIORITY = {"SUCCEEDED": 3, "RUNNING": 2, "PENDING": 1}


def _component(value: str) -> str:
    if (not isinstance(value, str) or not value or value in (".", "..")
            or re.search(r"[/\\\x00-\x1f]", value)):
        raise ValueError("产品标识或文件名不是有效的单个路径段")
    return value


def _shared(ctx, *parts: str) -> Path:
    path = ctx.base / "shared"
    for part in parts:
        path /= _component(part)
    if path.resolve() != ctx.base.resolve() / "shared" / Path(*parts):
        raise ValueError("共享数据路径包含符号链接")
    return path


@dataclass
class Context:
    base: Path               # data base dir (shared store + per-run manifests)
    manifest: Manifest       # this run's manifest (paths relative to base)
    target: dict[str, Any]   # the plan target this acquisition serves
    should_stop: Callable[[], bool]
    emit: Callable[[str, str], None]
    poll_sec: float = 300.0
    estimate: dict[str, Any] | None = None
    submitted_pairs: set[tuple[str, str, str]] = field(default_factory=set)
    file_ids: set[str] = field(default_factory=set)

    def check_stop(self) -> None:
        if self.should_stop():
            raise InterruptedError("运行已被停止")

    def register(self, entry_id: str, path: Path, **metadata: Any) -> None:
        """Count only files associated with this request, including verified cache hits."""
        if (path.resolve() != self.manifest.root.resolve() / path.relative_to(self.manifest.root)
                or not path.is_file() or not path.stat().st_size):
            raise ValueError(f"数据文件缺失或为空：{entry_id}")
        previous = self.manifest.get(entry_id)
        if not previous or previous.get("path") != str(path.relative_to(self.manifest.root)):
            self.manifest.add_file(entry_id, path, **metadata)
        elif metadata.get("kind") in ("http_file", "zenodo_record"):
            # A new validator or license can describe the same physical bytes.
            previous.update(metadata)
        elif metadata.get("kind") == "insar_product":
            for key in ("kind", "hyp3_job_id", "looks", "burst", "granules", "target"):
                if key in previous and previous[key] != metadata[key]:
                    raise ValueError("HyP3 清单中的产品标识与实际作业不一致")
                previous.setdefault(key, metadata[key])
        # Preserve the recorded hash on reuse. Manifest.verify checks it again.
        self.file_ids.add(entry_id)


def _sleep(ctx: Context, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if ctx.should_stop():
            raise InterruptedError("运行已被停止")
        time.sleep(min(5.0, end - time.time()))


# ------------------------------------------------------------------ ASF burst InSAR via HyP3
def earthdata_token() -> str:
    user, password = os.environ.get("EARTHDATA_USERNAME"), os.environ.get("EARTHDATA_PASSWORD")
    if not user or not password:
        raise RuntimeError("缺少 EARTHDATA_USERNAME/EARTHDATA_PASSWORD 环境变量")
    resp = requests.post(EDL_TOKEN, auth=(user, password), timeout=60)
    resp.raise_for_status()
    return resp.json()["access_token"]


def _bursts(params: dict[str, Any], target: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Scenes per full burst ID at the target point; one burst per requested flight direction."""
    query = {"dataset": "SLC-BURST", "polarization": "VV", "start": params["start"], "end": params["end"],
             "output": "geojson", "maxResults": 5000}
    if params.get("full_burst_ids"):
        groups: dict[str, list] = {}
        for fid in params["full_burst_ids"]:
            groups[fid] = _search({**query, "fullBurstID": fid})
        return groups
    query["intersectsWith"] = f"POINT({target['lon']} {target['lat']})"
    by_burst: dict[tuple[str, str], list] = {}
    for scene in _search(query):
        by_burst.setdefault((scene["direction"], scene["burst"]), []).append(scene)
    chosen: dict[str, list] = {}
    for direction in params.get("directions") or ["ASCENDING", "DESCENDING"]:
        options = [(len(v), k[1]) for k, v in by_burst.items() if k[0] == direction]
        if options:  # deterministic host rule: the burst over the point with most acquisitions
            burst = max(options)[1]
            chosen[burst] = by_burst[(direction, burst)]
    return chosen


def _search(query: dict[str, Any]) -> list[dict[str, Any]]:
    resp = requests.get(ASF_SEARCH, params=query, timeout=180)
    resp.raise_for_status()
    by_day: dict[tuple[str, str], dict[str, Any]] = {}
    for feature in resp.json().get("features", []):
        p = feature["properties"]
        burst = p["burst"]["fullBurstID"]
        by_day.setdefault((burst, p["startTime"][:10]), {
            "granule": p["sceneName"], "time": p["startTime"], "burst": burst,
            "direction": p.get("flightDirection"), "path": p.get("pathNumber")})
    return [by_day[k] for k in sorted(by_day)]


def _pairs(scenes: list[dict[str, Any]], neighbours: int) -> list[tuple[str, str]]:
    scenes = sorted(scenes, key=lambda s: s["time"])
    return [(a["granule"], scenes[j]["granule"]) for i, a in enumerate(scenes)
            for j in range(i + 1, min(len(scenes), i + 1 + neighbours))]


def _pair_key(looks, pair):
    return request_key("hyp3/INSAR_ISCE_BURST", {"granules": list(pair), "looks": looks})


def _matches_job(directory: Path, job_id: str) -> bool:
    marker = directory / ".complete"
    return marker.is_file() and not marker.is_symlink() and marker.read_text().strip() == job_id


def product_paths(root: Path, looks: str, burst: str, pair, job_id: str) -> tuple[Path, Path]:
    """Keep old exact matches readable. Never share a filename or date alone across jobs."""
    if not isinstance(job_id, str) or not job_id.strip() or job_id.strip() != job_id:
        raise ValueError("HyP3 产品缺少有效的作业编号")
    dates = _component(f"{pair[0][14:22]}_{pair[1][14:22]}")
    key = request_key("hyp3/product", [job_id, burst, looks, list(pair)])
    folder = root / _component(looks) / _component(burst)
    legacy, current = folder / dates, folder / f"{dates}-{key}"
    archive = root / "_downloads" / f"{key}.zip"
    for path in (legacy, current, archive, archive.with_suffix(".zip.part"), archive.with_suffix(".lock")):
        if path.resolve() != path.absolute():
            raise ValueError("HyP3 缓存路径包含符号链接")
    return (legacy if _matches_job(legacy, job_id) else current), archive


def cached_product(root: Path, looks: str, burst: str, pair, job_id: str) -> bool:
    if not job_id:
        return False
    directory, _ = product_paths(root, looks, burst, pair, job_id)
    return _matches_job(directory, job_id) and any(
        p.is_file() and not p.is_symlink() and p.stat().st_size > 0 for p in directory.glob("*.tif")
    )


def _receipt_pairs(path: Path) -> set[tuple[str, str, str]]:
    """Read acknowledged jobs only. An unreadable receipt must not authorize payment."""
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("HyP3 提交回执路径无效")
    if not path.exists():
        return set()
    result = set()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if (not isinstance(row, dict) or not isinstance(row.get("looks"), str) or not row["looks"]
                    or not isinstance(row.get("pairs"), list)):
                raise ValueError("HyP3 提交回执格式无效，无法核对历史付费")
            for pair in row["pairs"]:
                if (not isinstance(pair, list) or len(pair) != 2
                        or not all(isinstance(g, str) and g for g in pair)):
                    raise ValueError("HyP3 提交回执缺少完整影像对，无法核对历史付费")
                result.add((row["looks"], *pair))
    return result


class Hyp3:
    def __init__(self, token: str) -> None:
        self.http = requests.Session()
        self.http.headers["Authorization"] = f"Bearer {token}"
        self._all: list[dict[str, Any]] | None = None

    def all_jobs(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._all is None or refresh:
            found, url, params = [], f"{HYP3}/jobs", {"job_type": "INSAR_ISCE_BURST"}
            while url:
                resp = self.http.get(url, params=params, timeout=180)
                resp.raise_for_status()
                body = resp.json()
                found.extend(body.get("jobs", []))
                url, params = body.get("next"), None
            self._all = found
        return self._all

    def submit(self, name: str, pairs: list[tuple[str, str]], looks: str,
               *, should_stop: Callable[[], bool],
               on_submitted: Callable[[list[tuple[str, str]]], None] | None = None,
               journal: Submissions | None = None) -> None:
        for start in range(0, len(pairs), 100):
            chunk = pairs[start:start + 100]
            if should_stop():
                raise InterruptedError("运行已被停止")
            if journal is not None:
                indexed = {_pair_key(looks,p):p for p in chunk}
                attempt, fresh = journal.reserve(indexed)
                chunk = [p for key,p in indexed.items() if key in fresh]
                if not chunk:
                    continue
            batch = [{"job_type": "INSAR_ISCE_BURST", "name": name,
                      "job_parameters": {"granules": list(p), "looks": looks}} for p in chunk]
            if should_stop():
                if journal is not None:
                    journal.finish(attempt,accepted=False)
                raise InterruptedError("运行已被停止")
            resp = self.http.post(f"{HYP3}/jobs", json={"jobs": batch}, timeout=300, allow_redirects=False)
            if not 200 <= resp.status_code < 300:
                # Never clear the intent on timeout or 5xx. A server may have
                # accepted the batch before losing its response.
                if journal is not None and resp.status_code in (400,401,403,422):
                    journal.finish(attempt,accepted=False)
                raise RuntimeError(f"HyP3 提交失败 HTTP {resp.status_code}")
            if journal is not None:
                journal.finish(attempt,accepted=True)
            if on_submitted:
                on_submitted(chunk)

    def credits(self) -> int:
        resp = self.http.get(f"{HYP3}/user", timeout=60)
        resp.raise_for_status()
        return int(resp.json().get("remaining_credits") or 0)


def _acquisition_calendar(item: dict) -> dict:
    """Expose real temporal support, without deciding the study's evaluation windows."""
    scenes = item.get("scenes") or []
    dates = {s["granule"]: s["time"][:10] for s in scenes if s.get("time") and s.get("granule")}
    return {
        "flight_directions": sorted({s["direction"] for s in scenes if s.get("direction")}),
        "orbit_paths": sorted({str(s["path"]) for s in scenes if s.get("path") is not None}),
        "pair_dates": [[dates[a], dates[b]] for a, b in item["pairs"] if a in dates and b in dates],
    }


def product_schema(info: dict) -> dict:
    """Read only the ZIP directory of a completed product; never submit or extract."""
    size = int(info["size"])
    start = max(0, size - 65536)
    if size <= 0 or not str(info["url"]).startswith("https://"):
        raise ValueError("Invalid product metadata")
    with requests.get(info["url"], headers={"Range": f"bytes={start}-{size-1}"},
                      stream=True, timeout=20) as response:
        if response.status_code == 206:
            if response.headers.get("Content-Range") != f"bytes {start}-{size-1}/{size}":
                raise ValueError("Product byte range mismatch")
        elif response.status_code != 200 or start:
            raise ValueError("Range preview unavailable")
        tail = response.raw.read(size - start + 1)
    if len(tail) != size - start:
        raise ValueError("Product length mismatch")
    with zipfile.ZipFile(io.BytesIO(tail)) as archive:
        fields = sorted({suffix for name in archive.namelist() for suffix in INSAR_KEEP
                         if name.endswith(suffix) and archive.getinfo(name).file_size > 0})
    return {"sample_fields": fields, "directory_sha256": hashlib.sha256(tail).hexdigest()}


def product_expired(job: dict) -> bool:
    from datetime import datetime, timezone
    when = job.get("expiration_time")
    if not when:
        return False
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    except (TypeError, ValueError, AttributeError):
        return True


def _matching_jobs(ctx, looks, wanted, listing):
    """Submission and collection must agree about duplicate jobs, even if their listing order changes."""
    def rank(pair, job):
        expired = product_expired(job)
        status = job.get("status_code")
        cached = expired and status == "SUCCEEDED" and cached_product(
            _shared(ctx, "hyp3"), looks, wanted[pair], pair, job.get("job_id"))
        return (status != "FAILED", not expired, _JOB_PRIORITY.get(status, 0), bool(job.get("files")), cached)

    matches = {}
    for job in listing:
        params = job["job_parameters"]
        pair = tuple(params["granules"])
        if pair not in wanted or params.get("looks", "20x4") != looks:
            continue
        if pair not in matches or rank(pair, job) > rank(pair, matches[pair]):
            matches[pair] = job
    return matches


def terminal_failures(jobs):
    """Only explicit failed pairs with no viable or in-flight duplicate."""
    failed, others = {}, set()
    for job in jobs:
        params = job["job_parameters"]
        key = (params.get("looks", "20x4"), *params["granules"])
        if job.get("status_code") == "FAILED" and job.get("job_id"):
            failed[key] = job["job_id"]
        else:
            others.add(key)
    return {key: value for key, value in failed.items() if key not in others}


def preview_processed(estimates: dict, lookup: dict) -> dict:
    """Sample a matching product per group. Catalogue counts do not imply valid pixels."""
    if "jobs" not in lookup:
        lookup["jobs"] = {}
        lookup["expired"] = set()
        lookup["expired_ids"] = {}
        try:
            remote = Hyp3(earthdata_token()).all_jobs()
            lookup["terminal_failures"] = terminal_failures(remote)
            for job in remote:
                params = job["job_parameters"]
                key = (params.get("looks", "20x4"), *params["granules"])
                if product_expired(job):
                    lookup["expired"].add(key)
                    if job.get("status_code") == "SUCCEEDED" and job.get("job_id") and job.get("files"):
                        lookup["expired_ids"].setdefault(key, set()).add(job["job_id"])
                elif job.get("status_code") == "SUCCEEDED" and job.get("files"):
                    lookup["jobs"].setdefault(key, job)
        except Exception as exc:
            lookup["error"] = type(exc).__name__
    result = {}
    for name, row in estimates["bursts"].items():
        matches = [lookup["jobs"].get((estimates["looks"], *pair)) for pair in row["granule_pairs"]]
        available = [job for job in matches if job]
        variants = {key[0] for key in lookup["jobs"]}
        alternatives = {v: sum((v, *pair) in lookup["jobs"] for pair in row["granule_pairs"])
                        for v in sorted(variants) if v != estimates["looks"]}
        result[name] = {
            "completed_pairs": len(available),
            "terminal_failed_pairs": [{"granules": p, "job_id": lookup["terminal_failures"][key]}
                                      for p in row["granule_pairs"] if
                                      (key := (estimates["looks"], *p)) in lookup.get("terminal_failures", {})],
            "expired_only": sum((estimates["looks"], *p) in lookup["expired"] and not j
                                for p, j in zip(row["granule_pairs"], matches)),
            "other_looks_completed": {k: n for k, n in alternatives.items() if n},
        }
        if not available:
            result[name]["unavailable"] = lookup.get("error", "no_completed_match")
            continue
        sample = available[0]
        key = sample["job_id"]
        if key not in lookup:
            try:
                lookup[key] = product_schema(sample["files"][0])
            except Exception as exc:
                lookup[key] = {"unavailable": type(exc).__name__}
        result[name].update(sample_job_id=key, expires=sample.get("expiration_time"), **lookup[key])
    return result


class AsfInsarBurst:
    """Sentinel-1 burst interferograms (wrapped phase, coherence, geometry) via ASF HyP3."""

    name = "asf_insar_burst"
    requires_location = True
    progress_file = "hyp3_submissions.jsonl"

    def progress(self, directory, entries):
        received = {e["hyp3_job_id"] for e in entries if e.get("hyp3_job_id")}
        receipts = directory / self.progress_file
        if not receipts.is_file() and not received:
            return {}
        submitted = _receipt_pairs(receipts)
        return {"submitted_jobs":len(submitted),"registered_products":len(received)}

    describe = ("Sentinel-1 IW 突发（burst）干涉对，按所属 target 的 lat/lon 自动检索覆盖该点的 burst（每个飞行方向取影像最多者），"
                "经 ASF HyP3 INSAR_ISCE_BURST 生成地理编码的缠绕相位、"
                "相干性、解缠相位、连通分量、入射/方位角与 DEM（约 40 m@10x2）。参数：start,end(YYYY-MM-DD，"
                "2014-10 之后)，directions(ASCENDING/DESCENDING 列表，可选)，full_burst_ids(可选)，"
                "neighbours(每景与后续 1–3 景组对)，looks('10x2'|'20x4'|'5x1')。每对消耗 1 credit。"
                "仅远端确报 FAILED 时可申请 missing_policy=exclude_terminal_failures，须说明缺失偏差、报告分母、"
                "重新校验既定独立性与样本门槛。不得按效果选择性删除、把失败当作阴性或放宽原停止条件。")

    def plan(self, params: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        if date.fromisoformat(params["start"]) > date.fromisoformat(params["end"]):
            raise ValueError("检索时间窗起止顺序错误")
        if params.get("looks", "10x2") not in ("10x2", "20x4", "5x1"):
            raise ValueError("无效的 HyP3 looks 处理规格")
        ids = params.get("full_burst_ids", [])
        if not isinstance(ids, list):
            raise ValueError("full_burst_ids 必须是有效标识的列表")
        for fid in ids:
            _component(fid)
        neighbours = int(params.get("neighbours", 2))
        if not 1 <= neighbours <= 3:
            raise ValueError("neighbours 须在 1 到 3 之间")
        groups = _bursts(params, target)
        return {burst: {"scenes": scenes, "pairs": _pairs(scenes, neighbours)} for burst, scenes in groups.items()}

    def estimate(self, params: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        plan = self.plan(params, target)
        exclusions = []
        if params.get("missing_policy") == "exclude_terminal_failures":
            failures = terminal_failures(Hyp3(earthdata_token()).all_jobs())
            for burst, item in plan.items():
                retained = []
                for pair in item["pairs"]:
                    key = (params.get("looks", "10x2"), *pair)
                    if key in failures:
                        exclusions.append({"job_id": failures[key], "granules": list(pair),
                                           "burst": burst, "status": "FAILED", "looks": key[0]})
                    else:
                        retained.append(pair)
                item["pairs"] = retained
        pairs = sum(len(v["pairs"]) for v in plan.values())
        return {"bursts": {b: {"scenes": len(v.get("scenes", [])), "pairs": len(v["pairs"]),
                               **_acquisition_calendar(v), "granule_pairs": [list(p) for p in v["pairs"]]} for b, v in plan.items()},
                "looks": params.get("looks", "10x2"),
                **({"excluded_failures": exclusions, "original_pairs": pairs + len(exclusions)}
                   if exclusions else {}),
                "credits": pairs, "gb": round(pairs * 0.025, 2)}

    def _selection(self, params: dict[str, Any], ctx: Context) -> dict[tuple[str, str], str]:
        # Standalone callers may prepare a context directly. The planner always
        # supplies its validated estimate, including on a resumed execution.
        if ctx.estimate is None:
            ctx.estimate = self.estimate(params, ctx.target)
        if ctx.estimate.get("looks") != params.get("looks", "10x2"):
            raise ValueError("HyP3 处理参数与检索估算不一致，请重新预审")
        wanted = {}
        for burst, item in ctx.estimate.get("bursts", {}).items():
            pairs = item.get("granule_pairs") or []
            if len(pairs) != item.get("pairs"):
                raise ValueError("HyP3 缺少已估算的完整影像对清单，请重新预审")
            for pair in pairs:
                if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(g, str) and g for g in pair):
                    raise ValueError("HyP3 影像对格式无效")
                wanted[tuple(pair)] = burst
        if not wanted or len(wanted) != ctx.estimate.get("credits"):
            raise ValueError("HyP3 影像对清单为空或与预审预算不一致")
        return wanted

    def submit(self, params: dict[str, Any], ctx: Context) -> None:
        """Phase 1 (all targets before any waiting): submit missing HyP3 jobs."""
        ctx.check_stop()
        looks = params.get("looks", "10x2")
        wanted = self._selection(params, ctx)
        # Acknowledged submissions survive a stage archive. A temporary hole
        # in the remote list is not authorization to pay for the pair again.
        receipts = ctx.manifest.manifest_dir / self.progress_file
        if not ctx.submitted_pairs:
            ctx.submitted_pairs.update(_receipt_pairs(receipts))

        def record(chunk: list[tuple[str, str]]) -> None:
            receipts.parent.mkdir(parents=True, exist_ok=True)
            with receipts.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"looks": looks, "pairs": chunk, "at": time.time()}) + "\n")
            ctx.submitted_pairs.update((looks, *pair) for pair in chunk)
            ctx.emit("提交 HyP3 处理", f"{wanted[chunk[0]]}：{len(chunk)} 对")

        if all((looks, *pair) in ctx.submitted_pairs for pair in wanted):
            return
        journal = Submissions(_shared(ctx, "requests"))
        hyp3 = Hyp3(earthdata_token())
        known = _matching_jobs(ctx, looks, wanted, hyp3.all_jobs())
        # A processing failure is still an accepted job, unlike a rejected POST.
        journal.observed(_pair_key(looks, pair) for pair in wanted if pair in known)
        unknown = {_pair_key(looks, pair) for pair in wanted if pair not in known}
        reserved = journal.existing(unknown)
        # Older workers wrote only per-project receipts. Import them before
        # authorizing any new payment, including after a shared DB restore.
        runs = ctx.base / "runs"
        if unknown - reserved and runs.exists():
            if runs.resolve() != ctx.base.resolve() / "runs":
                raise ValueError("HyP3 历史回执目录无效")
            for folder in runs.iterdir():
                ctx.check_stop()
                if folder.is_dir():
                    rows = _receipt_pairs(folder / self.progress_file)
                    if rows:
                        journal.observed(_pair_key(spec, pair) for spec, *pair in rows)
            reserved = journal.existing(unknown)
        if reserved:
            ctx.emit("等待远端提交回执", f"{len(reserved)} 项已登记，先查询状态，不重复提交")
        pending: dict[str, list[tuple[str, str]]] = {}
        for pair, burst in wanted.items():
            if pair in known and product_expired(known[pair]):
                if not cached_product(_shared(ctx, "hyp3"), looks, burst, pair, known[pair].get("job_id")):
                    raise RuntimeError(f"HyP3 {burst} {looks} 产物过期且未缓存；需重新规划，不自动重复付费")
            if (pair not in known and (looks, *pair) not in ctx.submitted_pairs
                    and _pair_key(looks, pair) not in reserved):
                pending.setdefault(burst, []).append(pair)
        for burst, missing in pending.items():
            ctx.check_stop()
            if hyp3.credits() < len(missing):
                raise RuntimeError(f"HyP3 credits 不足：{burst} 需要 {len(missing)}")
            ctx.check_stop()
            hyp3.submit(f"rc-{burst}", missing, looks, should_stop=ctx.should_stop, on_submitted=record,
                        journal=journal)

    def acquire(self, params: dict[str, Any], ctx: Context) -> dict[str, Any]:
        """Phase 2 only collects the reviewed pairs. Delayed listings cannot trigger another purchase."""
        ctx.check_stop()
        looks = params.get("looks", "10x2")
        wanted = self._selection(params, ctx)
        hyp3 = Hyp3(earthdata_token())
        collected = set()
        stalled = 0
        high_water = {}
        journal = Submissions(_shared(ctx, "requests"))
        waiting = {pair: _pair_key(looks, pair) for pair in wanted}
        reserved = journal.existing(waiting.values())
        waiting = {pair: key for pair, key in waiting.items() if key in reserved}
        while True:
            ctx.check_stop()
            jobs = _matching_jobs(ctx, looks, wanted, hyp3.all_jobs(refresh=True))
            visible = waiting.keys() & jobs.keys()
            if visible:
                journal.observed(waiting[pair] for pair in visible)
                for pair in visible:
                    waiting.pop(pair)
            counts: dict[str, int] = {}
            progressed = False
            for pair in wanted:
                ctx.check_stop()
                job = jobs.get(pair)
                status = job["status_code"] if job else "UNLISTED"
                if status == "SUCCEEDED" and pair not in collected:
                    if self._collect(pair, wanted[pair], job, ctx, looks):
                        collected.add(pair)
                        if len(collected) % 10 == 0:
                            ctx.manifest.save()
                    else:
                        status = "INCOMPLETE"
                counts[status] = counts.get(status, 0) + 1
                rank = _JOB_PRIORITY.get(status, 0)
                if rank > high_water.get(pair, -1):
                    high_water[pair] = rank
                    progressed = True
            ctx.manifest.save()
            ctx.emit("HyP3 进度", str(counts))
            if len(collected) == len(wanted):
                return {"pairs": len(wanted), "counts": counts}
            stalled = 0 if progressed else stalled + 1
            if stalled >= 36 or (stalled >= 2 and not waiting
                                 and not any(k in counts for k in ("PENDING", "RUNNING"))):
                raise RuntimeError(f"HyP3 影像对未收齐：{len(collected)}/{len(wanted)}，{counts}")
            _sleep(ctx, min(ctx.poll_sec, 60))

    def _collect(self, pair: tuple[str, str], burst: str, job: dict[str, Any], ctx: Context, looks: str) -> bool:
        if not job.get("files"):
            return False
        job_id = job["job_id"]
        product_dir, zpath = product_paths(_shared(ctx, "hyp3"), looks, burst, pair, job_id)
        info = job["files"][0]
        if not _matches_job(product_dir, job_id):
            if product_expired(job):
                raise RuntimeError("HyP3 产品已过期，缺少同一作业的有效缓存")
            zpath.parent.mkdir(parents=True, exist_ok=True)
            # Two projects may collect the same job while a download is in progress.
            # Serialize its resumable .part file and publish only complete directories.
            with zpath.with_suffix(".lock").open("a") as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        _sleep(ctx, 0.25)
                ctx.check_stop()
                if not _matches_job(product_dir, job_id):
                    if product_dir.exists():
                        raise ValueError("HyP3 现有缓存与作业编号不一致，拒绝覆盖")
                    fetch(info["url"], zpath, expected_size=int(info["size"]))
                    try:
                        self._unpack(zpath, product_dir, job_id)
                    except (zipfile.BadZipFile, OSError) as exc:
                        logger.warning("product %s corrupt, will re-download: %s", product_dir.name, exc)
                        zpath.unlink(missing_ok=True)
                        return False
                    zpath.unlink(missing_ok=True)
        for path in sorted(product_dir.iterdir()):
            if path.name.endswith(INSAR_KEEP):
                entry_id = f"{ctx.target['id']}/{burst}/{product_dir.name}/{path.name}"
                previous = ctx.manifest.get(entry_id)
                # Different looks can share legacy dates and filenames. Keep the
                # disambiguated ID stable after the other selection is retired.
                alternate = f"{ctx.target['id']}/{burst}/{zpath.stem}/{path.name}"
                if alternate in ctx.manifest or (
                        previous and previous.get("path") != str(path.relative_to(ctx.manifest.root))):
                    entry_id = alternate
                ctx.register(entry_id, path, source_url=info["url"].split("?")[0], kind="insar_product",
                             license="Contains modified Copernicus Sentinel data; ASF HyP3",
                             target=ctx.target["id"], burst=burst, granules=list(pair),
                             hyp3_job_id=job_id, looks=looks)
        return any(p.stat().st_size > 0 for p in product_dir.glob("*.tif"))

    @staticmethod
    def _unpack(zpath: Path, product_dir: Path, job_id: str) -> None:
        product_dir.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=product_dir.parent) as working:
            staged = Path(working) / "product"
            staged.mkdir()
            with zipfile.ZipFile(zpath) as archive:
                if archive.testzip():
                    raise zipfile.BadZipFile("CRC 校验失败")
                for member in archive.infolist():
                    if member.filename.endswith(INSAR_KEEP):
                        output = staged / _component(Path(member.filename).name)
                        with archive.open(member) as src, output.open("xb") as dst:
                            dst.write(src.read())
            if not any(p.stat().st_size > 0 for p in staged.glob("*.tif")):
                raise zipfile.BadZipFile("缺少栅格产品")
            (staged / ".complete").write_text(job_id)
            staged.rename(product_dir)


# ------------------------------------------------------------------ Planetary Computer STAC
class PlanetaryComputer:
    name = "planetary_computer"
    requires_location = True
    describe = ("Microsoft Planetary Computer STAC 集合（匿名，SAS 签名下载，target 须有 lat/lon）。参数：collection(须为目录中真实存在的 id)，"
                "asset(资产键，默认 data)，pad_deg(以目标点为中心的边长一半，度)，datetime(可选 'A/B')，max_items。"
                "注意：该平台不提供 Sentinel-1 SLC/干涉图。")

    def _items(self, params: dict[str, Any], target: dict[str, Any]) -> list[dict[str, Any]]:
        pad = float(params.get("pad_deg", 0.1))
        body = {"collections": [params["collection"]], "limit": int(params.get("max_items", 20)),
                "bbox": [target["lon"] - pad, target["lat"] - pad, target["lon"] + pad, target["lat"] + pad]}
        if params.get("datetime"):
            body["datetime"] = params["datetime"]
        resp = requests.post(f"{PC_STAC}/search", json=body, timeout=120)
        resp.raise_for_status()
        return resp.json().get("features", [])

    def estimate(self, params: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        collections = {c["id"] for c in requests.get(f"{PC_STAC}/collections", timeout=120).json()["collections"]}
        if params.get("collection") not in collections:
            raise ValueError(f"Planetary Computer 不存在集合 {params.get('collection')!r}")
        items = self._items(params, target)
        if not items:
            raise ValueError("STAC 未检索到符合条件的条目")
        asset = params.get("asset", "data")
        selected = {}
        for item in items:
            key = item.get("id")
            href = (item.get("assets", {}).get(asset) or {}).get("href")
            if (not key or key in selected or item.get("collection", params["collection"]) != params["collection"]
                    or not isinstance(href, str) or not href.startswith("https://")):
                raise ValueError(f"STAC 条目 {key!r} 重复、集合不符或缺少有效资产 {asset!r}")
            # Only the public asset identity belongs in proposals and receipts.
            selected[key] = href.partition("?")[0]
        return {"items": len(selected), "credits": 0, "gb": round(len(selected) * 0.05, 2),
                "collection": params["collection"], "asset": asset, "assets": selected}

    def acquire(self, params: dict[str, Any], ctx: Context) -> dict[str, Any]:
        ctx.check_stop()
        collection, asset = params["collection"], params.get("asset", "data")
        if ctx.estimate is None:
            ctx.estimate = self.estimate(params, ctx.target)
        items = ctx.estimate.get("assets")
        if (not items or len(items) != ctx.estimate.get("items") or ctx.estimate.get("asset") != asset
                or ctx.estimate.get("collection") != collection):
            raise ValueError("STAC 资产清单为空或与检索估算不一致，请重新预审")
        token = None
        for item_id, href in items.items():
            ctx.check_stop()
            # Different assets and items can share a basename. Never let one stand in for another.
            identity = hashlib.sha256(f"{item_id}\0{asset}\0{href}".encode()).hexdigest()
            dest = _shared(ctx, "stac", collection, identity, urlsplit(href).path.rsplit("/", 1)[-1])
            entry_id = f"{ctx.target['id']}/{collection}/{item_id}/{asset}"
            if not dest.is_file():
                if token is None:
                    token = requests.get(f"{PC_SAS}/{collection}", timeout=60).json()["token"]
                ctx.check_stop()
                fetch(f"{href}?{token}", dest)
            ctx.register(entry_id, dest, source_url=href, kind="stac_asset", target=ctx.target["id"],
                         license=f"see Planetary Computer collection {collection}", collection=collection,
                         item=item_id, asset=asset)
            ctx.manifest.save()
        return {"items": len(items)}


# ------------------------------------------------------------------ plain public URL
class HttpFile:
    name = "http_file"
    requires_published_url = True
    describe = ("公开数据文件直链（表格、文本、压缩包、数组等），不要求地理坐标和时间。参数：url（完整直链须逐字见于"
                "该 target 引用的入选论文全文，HTTPS 443、无需凭据或跳转、可取得非零文件大小），"
                "license（按原文，无信息写 unspecified），filename（可选，只填单个文件名）。")

    def estimate(self, params: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        return public_file.inspect_file(params)

    def acquire(self, params: dict[str, Any], ctx: Context) -> dict[str, Any]:
        ctx.check_stop()
        dest, entry_id = public_file.download(params, ctx)
        ctx.register(entry_id, dest, source_url=params["url"], kind="http_file", target=ctx.target["id"],
                     etag=ctx.estimate.get("etag"),
                     license=params.get("license", "unspecified"))
        ctx.manifest.save()
        return {"files": 1}


REGISTRY = {tool.name: tool for tool in (AsfInsarBurst(), PlanetaryComputer(), HttpFile(), ZenodoRecord())}
