"""Read-only stage 10 progress shared by CLI and project pages. No code or model text is returned."""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re

import yaml

from researchclaw.ideation.store import fingerprint


def _signature(path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("实施进度目录无效")
    if not path.is_file():
        return None
    meta = path.stat()
    return meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns


@lru_cache(maxsize=64)
def _expected(paths, signatures):
    from researchclaw.pipeline.tower import implementation_key

    plan_file, spec_file, record_file, card_file = paths
    plan = yaml.safe_load(plan_file.read_text())
    spec = json.loads(spec_file.read_text())
    if spec["hashes"]["plan"] != fingerprint(plan):
        return None
    if signatures[2] or signatures[3]:
        record = json.loads(record_file.read_text())
        card = json.loads(card_file.read_text())
        if (
            record.get("ok") is not True
            or record.get("card_sha256") != fingerprint(card)
            or record.get("files") != len(card["files"])
        ):
            return None
        spec["prepared_data"] = card
    names = tuple(row["id"] for row in spec["method_requirements"])
    if not names or len(names) != len(set(names)):
        return None
    return names, implementation_key(spec, yaml.safe_dump(plan, allow_unicode=True))


def progress(root: Path) -> dict | None:
    path = root / ".tower/missions.json"
    paths = tuple(
        root / p
        for p in (
            "stage-09/exp_plan.yaml",
            "stage-09/experiment_spec.json",
            "prep/record.json",
            "prep/dataset_card.json",
        )
    )
    try:
        start = _signature(path)
        if not start:
            return None
        signatures = tuple(map(_signature, paths))
        expected = _expected(paths, signatures)
        if not expected:
            return None
        names, key = expected
        state = json.loads(path.read_text())
        if (
            state.get("key") != key
            or start != _signature(path)
            or tuple(map(_signature, paths)) != signatures
        ):
            return None
        rows = state["missions"]
        by_id = {row["id"]: row for row in rows}
        if len(by_id) != len(rows) or set(names) != {row["id"] for row in rows if row["kind"] == "req"}:
            return None
        for row in rows:
            name, kind, status = row["id"], row["kind"], row["status"]
            if (
                status not in ("planned", "running", "merged", "failed", "abandoned")
                or (status == "abandoned" and kind != "repair")
                or not (
                    (name == kind and kind in ("layout", "wire"))
                    or (kind == "req" and name in names)
                    or (kind == "repair" and re.fullmatch(r"repair-[1-9][0-9]*", name))
                )
            ):
                return None
        if by_id["wire"]["kind"] != "wire" or by_id["layout"]["kind"] != "layout":
            return None
        merged = sum(by_id[name]["status"] == "merged" for name in names)
        repairs = [row for row in rows if row["kind"] == "repair"]
        if any(row["status"] == "failed" for row in rows):
            phase = "failure"
        elif by_id["layout"]["status"] != "merged":
            phase = "layout"
        elif by_id["wire"]["status"] == "merged":
            active = any(row["status"] not in ("merged", "abandoned") for row in repairs)
            phase = "repair" if active or merged < len(names) else "validation"
        else:
            phase = "methods" if merged < len(names) else "integration"
        return {
            "phase": phase,
            "methods": len(names),
            "merged": merged,
            "active_tasks": sum(row["status"] == "running" for row in rows),
            "integration_repairs": len(repairs),
        }
    except (OSError, KeyError, ValueError, AttributeError, TypeError, RecursionError, yaml.YAMLError):
        return None
