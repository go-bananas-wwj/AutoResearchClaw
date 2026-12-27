"""Evidence-based eligibility for a replication on unseen observations.

Compare the full selection before acquisition and actual measurement hashes
afterwards. Scope is the entire configured raw-data store, including old and
failed runs, never the current attempt's own resumable files. Product count is
not a count of independent statistical units.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import shutil
from urllib.parse import parse_qsl, unquote, urlsplit

from researchclaw.data_acquisition import sources
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.worker import jobs
from researchclaw.worker.execution import load_job_config

_ID = re.compile(r"rc-[A-Za-z0-9_-]{1,96}")
_HASH = re.compile("[a-f0-9]{64}")
_AUX = ("_dem.tif", "_lv_theta.tif", "_lv_phi.tif", "_conncomp.tif", ".txt", ".md")
_SIGNED = re.compile(r"x-(?:amz|goog)-|token|key|sig|auth|credential|expires|^(?:se|sv|sp|st|sr|spr|skt|ske|sks|skv)$", re.I)


class _Invalid(ValueError):
    """Only sanitized, host-authored errors may be returned to the model."""


def _require(ok, reason):
    if not ok:
        raise _Invalid(reason)


def _read(path):
    _require(path.is_file() and path.resolve() == path, "缺少可信的历史清单或目录凭证")
    data = json.loads(path.read_bytes())
    _require(isinstance(data, dict), "历史清单或目录凭证格式无效")
    return data


def _parent(folder):
    link = folder / "replication.json"
    if link.exists() or link.is_symlink():
        rid = _read(link).get("parent_run_id")
    else:
        evidence = folder / "ideation_evidence/manifest.json"
        if not evidence.is_file():
            return None
        parent = _read(evidence).get("parent_campaign")
        if not parent:
            return None
        rid = parent.get("run_id")
    _require(isinstance(rid, str) and _ID.fullmatch(rid), "复验来源项目编号无效")
    return rid


def _chain(folder):
    lineage = [folder.name]
    while parent := _parent(folder.parent / lineage[-1]):
        _require(parent not in lineage, "复验来源项目链存在循环")
        lineage.append(parent)
    return lineage


def _url(value):
    """Compare public resource identity, excluding volatile access parameters."""
    parts = urlsplit(value)
    _require(parts.scheme in ("https", "http") and parts.hostname, "原始文件缺少有效来源")
    params = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _SIGNED.search(k))
    resource = [parts.hostname.casefold(), unquote(parts.path), params]
    return hashlib.sha256(json.dumps(resource, ensure_ascii=False).encode()).hexdigest()


def _pair(granules):
    _require(isinstance(granules, (list, tuple)) and len(granules) == 2
             and all(isinstance(g, str) and g.strip() for g in granules), "影像对缺少原始观测标识")
    pair = tuple(sorted(g.strip().upper() for g in granules))
    _require(pair[0] != pair[1], "同一原始观测不能与自身组对")
    return pair


def _day(granule):
    stamp = re.search(r"(?:^|_)(\d{8})T\d{6}", granule)
    if stamp:
        try:
            return date(int(stamp[1][:4]), int(stamp[1][4:6]), int(stamp[1][6:8])).isoformat()
        except ValueError:
            pass
    return None


@dataclass
class _Products:
    products: set = field(default_factory=set)
    granules: set = field(default_factory=set)
    runs: set = field(default_factory=set)
    job_ids: set = field(default_factory=set)
    files: set = field(default_factory=set)
    paths: set = field(default_factory=set)
    urls: set = field(default_factory=set)
    bursts: dict = field(default_factory=lambda: defaultdict(set))
    requests: set = field(default_factory=set)

    def add_pair(self, burst, granules, looks):
        pair = _pair(granules)
        self.products.add(("pair", *pair))
        self.granules.update(pair)
        self.bursts[burst].add(pair)
        # Scientific identity ignores order and processing variants. A remote
        # job can only be reattached by its exact ordered request.
        self.requests.add((looks, *granules))

    def merge(self, other):
        for k in ("products", "granules", "runs", "job_ids", "files", "paths", "urls", "requests"):
            getattr(self, k).update(getattr(other, k))
        for burst, pairs in other.bursts.items():
            self.bursts[burst].update(pairs)

    def summary(self):
        groups = []
        for burst, pairs in sorted(self.bursts.items()):
            scenes = {g for p in pairs for g in p}
            dates = sorted({d for g in scenes if (d := _day(g))})
            groups.append({"burst": burst if re.fullmatch(r"[A-Za-z0-9_-]{1,48}", burst) else "unknown",
                           "unique_pairs": len(pairs), "unique_granules": len(scenes),
                           "first_observation": dates[0] if dates else None,
                           "last_observation": dates[-1] if dates else None})
        return {"runs_with_measurements": len(self.runs), "unique_products": len(self.products),
                "unique_granules": len(self.granules), "unique_jobs": len(self.job_ids),
                "unique_measurement_hashes": len(self.files), "groups": groups[:32],
                "groups_omitted": max(0, len(groups) - 32)}


def _registered(base, path, *, verify=False):
    data = _read(path)
    _require(Path(data.get("files_root") or path.parent).resolve() == base, "原始数据清单不属于当前共享数据根")
    result = _Products()
    for entry in data["entries"]:
        kind = entry["kind"]
        if kind == "reference":
            continue
        name = entry.get("path")
        _require(isinstance(name, str) and name and not Path(name).is_absolute() and ".." not in Path(name).parts,
                 "原始清单文件路径不合规")
        if kind == "insar_product" and name.lower().endswith(_AUX):
            continue  # auxiliary elevation, geometry, masks and product descriptions may be shared
        sha = entry.get("sha256", "")
        _require(_HASH.fullmatch(sha) and entry.get("bytes", 0) > 0, "原始清单测量文件为空或缺少完整哈希")
        if verify:
            file = base / name
            _require(file.resolve() == file and file.is_file() and file.stat().st_size == entry["bytes"]
                     and sha256_file(file) == sha, "复验测量文件不存在、大小或内容与登记不符")
        result.files.add(sha)
        result.paths.add(str(Path(name)))
        if entry.get("source_url"):
            result.urls.add(_url(entry["source_url"]))
        if kind == "insar_product":
            result.add_pair(entry.get("burst") or "unknown", entry.get("granules"), entry.get("looks"))
            if entry.get("hyp3_job_id"):
                result.job_ids.add(entry["hyp3_job_id"])
        elif kind == "stac_asset":
            _require(entry.get("collection") and entry.get("item"), "STAC 测量缺少产品标识")
            result.products.add(("stac", entry["collection"], entry["item"]))
        elif kind == "http_file":
            _require(entry.get("source_url"), "直链文件缺少原始来源")
            result.products.add(("http", _url(entry["source_url"])))
        elif kind == "zenodo_record":
            _require(entry.get("collection") and entry.get("source_url"), "归档来源缺少数据集系列或文件地址")
            result.products.add(("zenodo",entry["collection"]))
        else:
            raise _Invalid("存在尚无法核对独立性的原始数据类型")
    if result.products:
        result.runs.add(path.parent.name)
    return result


def _submitted(path):
    if not path.exists():
        return set()
    _require(path.is_file() and path.resolve() == path, "处理回执路径无效")
    result = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        for pair in row["pairs"]:
            _pair(pair)
            result.add((row["looks"], *pair))
    return result


def _history(root, config):
    settings = config.experiment.execution_check
    _require(settings.data_base, "独立复验必须使用已登记的原始数据清单")
    base = Path(settings.data_base).resolve()
    _require((base / "runs").is_dir(), "共享数据清单不可用")
    chain = _chain(root)
    _require(len(chain) > 1, "缺少复验来源项目")
    all_runs, family = _Products(), _Products()
    previous_requests = set()
    for folder in sorted((base / "runs").iterdir()):
        if folder.name == root.name or not folder.is_dir():
            continue
        previous_requests.update(_submitted(folder / "hyp3_submissions.jsonl"))
        path = folder / "data_manifest.json"
        if not path.exists():
            continue
        registered = _registered(base, path)
        all_runs.merge(registered)
        if registered.products and set(_chain(root.parent / folder.name)).intersection(chain):
            family.merge(registered)
    _require(chain[1] in all_runs.runs, "复验直接来源缺少已登记的原始测量，无法证明独立性")
    current = _submitted(base / "runs" / root.name / "hyp3_submissions.jsonl")
    return base, family, all_runs, previous_requests, current


def _replication(root):
    marker = root / "replication.json"
    return marker.exists() or marker.is_symlink()


def _reason(exc):
    return str(exc) if isinstance(exc, _Invalid) else "复验来源或清单无法核验（" + type(exc).__name__ + "）"


def inventory(run_dir, config) -> dict:
    """Compact family and shared-store history. Expose no signed URLs or account metadata."""
    root = Path(run_dir).resolve()
    if not _replication(root):
        return {}
    try:
        base, family, history, pending, used = _history(root, config)
        settings = config.experiment.execution_check
        available = {"max_credits_per_run": settings.data_max_credits,
                     "already_submitted_this_run": len(used),
                     "remaining_run_credits": max(0, settings.data_max_credits - len(used)),
                     "max_gb_per_run": settings.data_max_gb,
                     "free_disk_gb": round(shutil.disk_usage(base).free / 1e9, 1),
                     "hyp3_remaining_credits": None}
        if history.granules and not jobs.cancel_requested(root):
            try:
                available["hyp3_remaining_credits"] = sources.Hyp3(sources.earthdata_token()).credits()
            except Exception as exc:
                available["balance_unavailable"] = type(exc).__name__
        return {"ok": True, "family": family.summary(), "shared_store": history.summary(),
                "resources": available, "prior_acknowledged_pairs": len(pending),
                "exclusion_rules": "排除共享库所有历史项目已登记的原始观测、影像对、产品和测量文件。"
                "任一景复用即重叠，修改目标名、配对、处理参数或重命名文件不产生新观测。"
                "时间范围仅描述已用样本的首尾，范围内仍须逐景核对。"
                "产品数不代表独立样本数，文件相同的辅助几何、DEM 和说明不单独构成测量重叠。"
                "已处理但从未登记使用的产品可按来源核验后复用，不得重复付费。余额未知时不能推断有额度。"}
    except Exception as exc:
        return {"ok": False, "error": _reason(exc)}


def _selection(root, req, target, receipt):
    from researchclaw.data_acquisition.planner import _selection_hash, _selection_summary

    key = receipt.get("selection_sha256", "")
    _require(_HASH.fullmatch(key), "缺少真实目录检索凭证")
    if req["tool"] == "http_file":
        selected = {k: v for k, v in receipt.items() if k != "selection_sha256"}
    else:
        selected = _read(root / "stage-09/catalogue" / f"{key}.json")
    _require(_selection_hash(req, target, selected) == key and _selection_summary(selected, key) == receipt,
             "候选与检索凭证不一致，请重新检索")
    return selected


def _candidate(root, plan, estimates):
    targets = {t["id"]: t for t in plan["targets"]}
    products = _Products()
    for i, req in enumerate(plan["acquisitions"]):
        target = targets[req["target"]]
        selected = _selection(root, req, target, estimates[str(i)])
        tool = req["tool"]
        if tool == "asf_insar_burst":
            count = 0
            for burst, group in selected["bursts"].items():
                for granules in group["granule_pairs"]:
                    pair = _pair(granules)
                    _require(("pair", *pair) not in products.products, "方案中同一影像对重复列入，须按原始产品去重")
                    products.add_pair(burst, granules, selected["looks"])
                    count += 1
            _require(count and count == selected["credits"], "影像对清单为空或与处理估算不一致")
        elif tool == "planetary_computer":
            items = selected.get("assets")
            _require(items and len(items) == selected["items"], "STAC 检索没有可用资产")
            for item, href in items.items():
                products.products.add(("stac", selected["collection"], item))
                products.urls.add(_url(href))
        elif tool == "http_file":
            url = _url(req["params"]["url"])
            products.products.add(("http", url))
            products.urls.add(url)
        elif tool == "zenodo_record":
            _require(selected.get("collection") and selected.get("assets"), "归档记录缺少具体版本文件")
            products.products.add(("zenodo",selected["collection"]))
            products.urls.update(_url(item["url"]) for item in selected["assets"].values())
        else:
            raise _Invalid("所选来源尚无法证明观测独立性")
    _require(products.products, "新的独立观测不能为空")
    return products


def _overlap(history, current):
    labels = {"granules": "原始影像 granules", "products": "影像对或产品", "job_ids": "已处理产品编号",
              "paths": "已登记文件路径", "urls": "原始文件来源", "files": "测量文件 SHA-256"}
    errors = []
    for attr, name in labels.items():
        count = len(getattr(history, attr).intersection(getattr(current, attr)))
        if count:
            errors.append(f"独立复验不通过：{count} 个{name}与历史测量重叠，不得重复提交、换名或改参数后复用。")
    return errors


def calendar_evidence(history, candidate):
    def dates(products):
        return {d for g in products.granules if (d := _day(g))}
    used, requested = dates(history), dates(candidate)
    days = used & requested
    return {"history_days": len(used), "requested_days": len(requested),
            "shared_days": sorted(days),
            "unknown_dates": sum(_day(g) is None for g in history.granules | candidate.granules)}


def calendar_checks(history, candidate, registration):
    design = registration.get("registered_protocol", {}).get("design", {})
    if not design:
        return []
    # Old registrations have a prose-only scope. An explicit exclusion
    # overrides a contradictory or missing flag; do not guess missing dates.
    scope = str(design.get("scope", ""))
    legacy = re.search(r"(?:排除|禁止|不得|不允许)[^。；\n]{0,140}(?:历史|既有)[^。；\n]{0,35}(?:采集日期|观测日期)[^。；\n]{0,16}(?:共享|重叠|重复)", scope)
    if not legacy and design.get("historical_date_policy") != "exclude":
        return []
    if not candidate.granules:
        return ["登记要求排除历史日期，但无可核验的观测日期"]
    audit = calendar_evidence(history, candidate)
    errors = []
    if audit["unknown_dates"]:
        errors.append("历史日期排除要求无法逐景验证")
    if audit["shared_days"]:
        errors.append(f"登记排除历史采集日期，但与历史库仍共享 {len(audit['shared_days'])} 个日历日")
    return errors


def check_candidate(run_dir, plan, estimates, *, config=None) -> list[str]:
    """Read only host-pinned selections, before any new processing request."""
    root = Path(run_dir).resolve()
    if not _replication(root):
        return []
    try:
        if config is None:
            config = load_job_config(jobs.read_job(root))
        _, _, history, previously_submitted, current = _history(root, config)
        candidate = _candidate(root, plan, estimates)
        errors = _overlap(history, candidate)
        errors += calendar_checks(history, candidate, _read(root / "replication.json"))
        if errors:
            return errors
        billed = {(key[0], *_pair(key[1:])) for key in previously_submitted | current}
        pending = candidate.requests - current
        unaccounted = {key for key in pending if (key[0], *_pair(key[1:])) in billed}
        limit = config.experiment.execution_check.data_max_credits
        if unaccounted or (pending and len(current) + len(pending) > limit):
            # Older processing may be reused only when the remote listing can
            # confirm it. A missing acknowledgement never authorizes repayment.
            remote = sources.Hyp3(sources.earthdata_token()).all_jobs()
            reusable = {(j["job_parameters"].get("looks", "20x4"), *j["job_parameters"]["granules"])
                        for j in remote if (j.get("status_code") in ("PENDING", "RUNNING")
                        or j.get("status_code") == "SUCCEEDED" and j.get("files")) and not sources.product_expired(j)}
            if unaccounted - reusable:
                errors.append("存在历史已提交但未核实可复用的影像对，不能重复付费。")
            pending -= reusable
        if len(current) + len(pending) > limit:
            errors.append("本项目已提交和拟处理影像对去重后仍超出单次运行额度上限。")
        return errors
    except Exception as exc:
        return [_reason(exc)]


def check_acquired(run_dir, config) -> list[str]:
    """Recheck real bytes and product identities after downloads, before any analysis."""
    root = Path(run_dir).resolve()
    if not _replication(root):
        return []
    try:
        base, _, history, _, _ = _history(root, config)
        actual = _registered(base, base / "runs" / root.name / "data_manifest.json", verify=True)
        _require(actual.products, "复验没有已登记的有效测量，不能仅凭参考条目或辅助文件通过")
        errors = _overlap(history, actual)
        errors += calendar_checks(history, actual, _read(root / "replication.json"))
        saved = root / "stage-09/data_plan.json"
        if saved.is_file():
            plan = _read(saved)
            selected = _candidate(root, plan, plan["estimates"])
            if (actual.products != selected.products or actual.requests != selected.requests
                    or not selected.urls <= actual.urls):
                errors.append("实际登记产品与预审的原始选择不一致，须保留真实缺失并重新核验。")
        return errors
    except Exception as exc:
        return [_reason(exc)]
