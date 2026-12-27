"""ExperimentSpec: the single machine-checkable source of truth for an experiment.

Stage 9 writes ``stage-09/experiment_spec.json`` from the accepted plan, the
confirmed brief and the measured resources/data.  Later stages read the
primary metric and its direction, the data inventory and the method checklist
from here instead of re-deriving them from prose (docs/AUTORESEARCH_ARCHITECTURE_CN.md §3.2).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from researchclaw.pipeline.execution_contract import digest, write_json

SPEC_FILE = "experiment_spec.json"
SCHEMA_VERSION = 1
_MINIMIZE = {"minimize", "min", "lower", "lower_better", "lower_is_better"}
_MAXIMIZE = {"maximize", "max", "higher", "higher_better", "higher_is_better"}


def normalize_direction(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if text in _MINIMIZE:
        return "minimize"
    if text in _MAXIMIZE:
        return "maximize"
    return None


def manifest_file(root: Path, files_root: Path, relative: str) -> Path:
    """Only a local file or a file in this run's sibling shared store."""
    if (not isinstance(relative, str) or not relative or "\\" in relative
            or "\x00" in relative or any(p in ("", ".", "..") for p in relative.split("/"))):
        raise ValueError("原始清单文件路径须为安全的相对路径")
    base = files_root.resolve()
    if root.resolve() != base and (root.resolve() != base / "runs" / root.name
                                   or not relative.startswith("shared/")):
        raise ValueError("原始清单文件不属于当前数据根或共享库")
    path = base / relative
    if path.resolve() != path:
        raise ValueError("原始清单文件路径包含符号链接")
    return path


def manifest_summary(root: Path) -> dict[str, Any] | None:
    """Summarize a data_manifest.json written by researchclaw.data_acquisition."""
    path = root / "data_manifest.json"
    if path.is_symlink():
        raise ValueError("拒绝读取符号链接指向的数据清单")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("acquisition_in_progress"):
        return None
    entries = data.get("entries", []) if isinstance(data, dict) else []
    kinds: dict[str, int] = {}
    total = 0
    for entry in entries:
        kinds[entry.get("kind", "?")] = kinds.get(entry.get("kind", "?"), 0) + 1
        total += int(entry.get("bytes") or 0)
    files_root = str(data.get("files_root") or root) if isinstance(data, dict) else str(root)
    # 代码要能据此定位文件：给出路径规则、各 kind 的扩展名与示例条目（模型看不到清单原文）
    examples: dict[str, list[dict]] = {}
    extensions: dict[str, dict[str, int]] = {}
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        kind = entry.get("kind", "?")
        name = manifest_file(root, Path(files_root), entry["path"]).name if entry.get("path") else ""
        # 文件"类型"按扩展名与文件名末段（如 _wrapped_phase.tif / _corr.tif）区分，每类给一个示例
        ext = name.split(".", 1)[-1] if "." in name else ""
        tail = []
        for token in reversed(name.split(".", 1)[0].split("_")):
            if not (token.isalpha() and token.islower()):
                break
            tail.insert(0, token)
        variant = ("_".join(tail) + "." if tail else "") + ext if name else ""
        extensions.setdefault(kind, {})[variant] = extensions.get(kind, {}).get(variant, 0) + 1
        if (kind, variant) not in seen and len(examples.setdefault(kind, [])) < 12:
            seen.add((kind, variant))
            examples[kind].append(entry)
    # 内容哈希排除登记时间戳：重新登记同样的文件不应让"数据变了"（真实运行中每次恢复都因此重新规划）
    stable = [{k: v for k, v in e.items() if k not in ("downloaded_at", "recorded_at")} for e in entries]
    successful_jobs = {entry["hyp3_job_id"] for entry in entries if entry.get("hyp3_job_id")}
    failed_jobs = {row["job_id"] for row in data.get("excluded_failures", []) if row.get("job_id")}
    counts = {"downloaded_products": len(successful_jobs), "excluded_terminal_failures": len(failed_jobs),
              "original_products": len(successful_jobs | failed_jobs)}
    return {"root": str(root), "manifest": str(path),
            **({"remote_product_counts": counts} if successful_jobs else {}),
            "manifest_sha256": digest([stable, data["excluded_failures"]] if data.get("excluded_failures") else stable),
            **({"excluded_failures": data["excluded_failures"]} if data.get("excluded_failures") else {}),
            "files_root": files_root,
            "path_rule": f"文件绝对路径 = files_root + '/' + entry['path']（entry['path'] 相对 {files_root}，"
                         "不是相对清单目录）；清单顶层为 {'files_root':..., 'entries':[...]}",
            "file_variants": extensions, "entry_examples": examples,
            "file_samples": _text_samples(examples, files_root, root),
            "entries": len(entries), "by_kind": kinds, "bytes": total,
            "sites": sorted({e["site"] for e in entries if e.get("site")}),
            "references": [{k: e[k] for k in ("id", "source_url", "failure_date", "site", "target", "location",
                                              "event_date", "claim", "quote") if k in e}
                           for e in entries if e.get("kind") == "reference"]}


_TEXT_SUFFIXES = (".txt", ".md", ".json", ".csv", ".tsv", ".jsonl", ".ndjson", ".xml", ".yaml", ".yml", ".ann", ".log")


def _text_samples(examples: dict[str, list[dict]], files_root: str, root: Path, *, chars: int = 2500) -> dict[str, str]:
    """每种文本类文件给一份真实内容的开头：模型要解析元数据，必须先看到它的实际格式
    （真实运行中 prepare.py 没见过 HyP3 的 `Baseline: -18.52` 写法，把垂直基线判成缺失）。"""
    samples: dict[str, str] = {}
    for rows in examples.values():
        for entry in rows:
            path = entry.get("path")
            if not path or not str(path).lower().endswith(_TEXT_SUFFIXES):
                continue
            try:
                source = manifest_file(root, Path(files_root), path)
                if not source.is_file():
                    continue
                with source.open(encoding="utf-8", errors="replace") as fh:
                    samples[str(path)] = fh.read(chars)
            except OSError:
                continue
    return samples


def real_data_roots(data_roots: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
    return [s for root in data_roots if (s := manifest_summary(Path(root)))]


def build_spec(plan: dict, brief: dict, resources: dict, *, metric_key: str, metric_direction: str) -> dict:
    direction = normalize_direction(metric_direction)
    requirements = [{"id": r.get("id"), "description": r.get("description"),
                     "acceptance_test": r.get("acceptance_test"), "source_quote": r.get("source_quote"),
                     "passes": False, "evidence": ""}
                    for r in plan.get("method_requirements") or [] if isinstance(r, dict)]
    execution = plan.get("execution") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "topic": brief.get("topic") or plan.get("topic"),
        "scientific_question": brief.get("scientific_question") or plan.get("scientific_question"),
        "primary_metric": {"key": metric_key, "direction": direction},
        "secondary_metrics": [m for m in plan.get("metrics") or [] if isinstance(m, dict)
                              and m.get("metric_key") != metric_key],
        "validation_level": execution.get("validation_level"),
        "datasets": execution.get("datasets") or [],
        "real_data": [d for d in resources.get("real_data", [])],
        "method_requirements": requirements,
        **{k: plan[k] for k in ("benchmark_protocol", "protocol_review", "protocol_actions", "result_contract") if k in plan},
        "baselines": plan.get("baselines"),
        "ablations": plan.get("ablations"),
        "entrypoint": plan.get("entrypoint") or "main.py",
        "resources": {**{k: resources.get(k) for k in ("gpu_count", "gpus", "memory_limit_mb", "time_budget_sec")},
                      **{k: resources[k] for k in ("method_checks_timeout_sec", "dry_run_timeout_sec",
                         "planning_limit_sec") if k in resources}},
        "deferred_validation": execution.get("deferred_validation") or [],
        "hashes": {"plan": digest(plan), "brief": digest(brief)},
    }


def validate_spec(spec: dict, plan: dict, *, metric_key=None, metric_direction=None) -> list[str]:
    """Static checks that must pass before any code is written."""
    errors: list[str] = []
    primary = spec.get("primary_metric") or {}
    if not isinstance(primary,dict):
        return ["ExperimentSpec 主指标格式无效"]
    key, direction = primary.get("key"), primary.get("direction")
    if ((metric_key is not None and metric_key != key) or
            (metric_direction is not None and normalize_direction(metric_direction) != direction)):
        errors.append("ExperimentSpec 主指标与当前任务书不一致")
    if not isinstance(spec.get("hashes"),dict) or spec["hashes"].get("plan") != digest(plan):
        errors.append("ExperimentSpec 的计划摘要与本轮实施计划不符")
    if not key:
        errors.append("ExperimentSpec 缺少主指标")
    if direction not in ("minimize", "maximize"):
        errors.append(f"主指标 {key} 的优化方向未确定（须为 minimize/maximize）")
    # Every place the plan mentions the primary metric must agree on its direction.
    mentions = []
    target = plan.get("execution_target") or {}
    if not isinstance(target,dict):
        return errors + ["execution_target 格式无效"]
    if target.get("metric_key") and target["metric_key"] != key:
        errors.append("execution_target.metric_key 与主指标不一致")
    if target.get("metric_key") == key:
        mentions.append(("execution_target.direction", target.get("direction")))
    for metric in plan.get("metrics") or []:
        if isinstance(metric, dict) and metric.get("metric_key") == key:
            for field in ("direction", "scoring_direction", "semantic_direction"):
                if metric.get(field):
                    mentions.append((f"metrics[{key}].{field}", metric[field]))
    for where, value in mentions:
        norm = normalize_direction(value)
        if norm and direction and norm != direction:
            errors.append(f"主指标方向矛盾：{where}={value!r} 与规格方向 {direction} 不一致")
    if not isinstance(spec.get("method_requirements"),list) or not spec["method_requirements"]:
        errors.append("ExperimentSpec 缺少方法要求清单")
    else:
        def requirements(rows):
            return [[row.get(k) for k in ("id","description","acceptance_test","source_quote")]
                    for row in rows if isinstance(row,dict)]
        expected = plan.get("method_requirements") or []
        if (not isinstance(expected,list) or requirements(spec["method_requirements"]) != requirements(expected)
                or len(spec["method_requirements"]) != len(expected)):
            errors.append("方法要求与本轮计划不符")
        for req in spec["method_requirements"]:
            if not isinstance(req,dict) or not req.get("id") or not req.get("acceptance_test"):
                errors.append("方法要求缺少可执行验收")
    datasets = spec.get("datasets") or []
    execution = plan.get("execution") or {}
    if (not isinstance(execution, dict) or not isinstance(datasets,list) or not datasets
            or datasets != execution.get("datasets")
            or spec.get("validation_level") != execution.get("validation_level")):
        return errors + ["数据清单或验证层级缺失，或与本轮计划不符"]
    for field in ("result_contract","benchmark_protocol","protocol_review","protocol_actions","baselines","ablations"):
        if spec.get(field) != plan.get(field):
            errors.append(f"ExperimentSpec.{field} 与本轮计划不符")
    kinds = {d.get("kind") for d in datasets if isinstance(d, dict) and isinstance(d.get("kind"),str)}
    if spec.get("real_data") and kinds <= {"synthetic"}:
        errors.append("已盘点到真实数据清单（" + ", ".join(r["root"] for r in spec["real_data"])
                      + "），计划却只使用合成数据；须使用真实数据，或说明无法使用的具体原因")
    for data in datasets:
        if isinstance(data, dict) and data.get("kind") == "local":
            path = data.get("path")
            if not isinstance(path,str) or not path.strip() or not Path(path).exists():
                errors.append(f"数据路径不存在：{path}")
    return errors


def write_spec(run_dir: Path, spec: dict) -> Path:
    path = run_dir / "stage-09" / SPEC_FILE
    write_json(path, spec)
    return path


def load_spec(run_dir: Path) -> dict | None:
    try:
        spec = json.loads((run_dir / "stage-09" / SPEC_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Old specs can gain richer samples, but a refreshed summary cannot authorize changed files.
    if isinstance(spec, dict) and isinstance(spec.get("real_data"), list):
        for i, saved in enumerate(spec["real_data"]):
            if not isinstance(saved, dict) or not saved.get("root"):
                continue
            current = manifest_summary(Path(saved["root"]))
            if (current and saved.get("manifest_sha256") == current["manifest_sha256"]
                    and saved.get("files_root", current["files_root"]) == current["files_root"]):
                spec["real_data"][i] = current
    return spec


def primary_direction(run_dir: Path, fallback: str) -> str:
    spec = load_spec(run_dir)
    direction = ((spec or {}).get("primary_metric") or {}).get("direction")
    return direction if direction in ("minimize", "maximize") else fallback
