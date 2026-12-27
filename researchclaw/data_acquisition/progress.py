"""Safe project counters for the CLI and project home. No remote calls or claims of validation."""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path

import yaml


def _stamp(path):
    if path.is_symlink():
        raise ValueError("登记路径无效")
    if not path.is_file():
        return None
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=32)
def _data_base(config, stamp):
    from researchclaw.config import RCConfig

    if not stamp:
        return ""
    return RCConfig.load(str(config), check_paths=False).experiment.execution_check.data_base


@lru_cache(maxsize=64)
def _counts(directory, plan, raw_stamp, plan_stamp, prepared_stamp, receipt_stamps):
    from researchclaw.data_acquisition.sources import REGISTRY

    data = json.loads((directory / "data_manifest.json").read_text())
    raw = data["entries"]
    targets = {t["id"] for t in json.loads(plan.read_text())["targets"]}
    entries = [r for r in raw if r.get("path") and (not r.get("target") or r["target"] in targets)]
    files = {entry["path"]: int(entry["bytes"]) for entry in entries}
    result = {
        "registered_files": len(files),
        "registered_bytes": sum(files.values()),
        "acquiring": bool(data.get("acquisition_in_progress")),
    }
    if prepared_stamp and not result["acquiring"]:
        card = json.loads((directory / "prepared/data_manifest.json").read_text())
        result["prepared_files"] = sum(bool(e.get("path")) for e in card["entries"])
    providers = {}
    for name, _ in receipt_stamps:
        value = REGISTRY[name].progress(directory, entries)
        if value:
            providers[name] = value
    if providers:
        result["providers"] = providers
    return result


def project_progress(root: Path):
    """Read counts only from this job's data base and its current stage-09 plan."""
    from researchclaw.worker.jobs import read_job
    from researchclaw.data_acquisition.sources import REGISTRY

    try:
        plan = root / "stage-09/data_plan.json"
        if not plan.is_file() or root.is_symlink() or plan.resolve().parent != root.resolve() / "stage-09":
            return None
        job = read_job(root) or {}
        if job.get("run_id") != root.name or not job.get("config_path"):
            return None
        config = Path(job["config_path"])
        value = _data_base(config, _stamp(config))
        if not value or not Path(value).is_absolute():
            return None
        base = Path(value).resolve()
        directory = base / "runs" / root.name
        if directory.resolve() != directory or (directory / "prepared").is_symlink():
            return None
        raw = _stamp(directory / "data_manifest.json")
        if not raw:
            return None
        providers = tuple(
            (k, _stamp(directory / tool.progress_file))
            for k, tool in REGISTRY.items()
            if isinstance(getattr(tool, "progress_file", None), str)
        )
        return _counts(
            directory,
            plan.resolve(),
            raw,
            _stamp(plan),
            _stamp(directory / "prepared/data_manifest.json"),
            providers,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, yaml.YAMLError):
        # An incomplete log line must not make a campaign unobservable.
        return None
