"""Map a plan's evidence paths to measured checks. Scientific thresholds belong to the registered plan."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

VERSION = "protocol_checks_v1"
INSTRUCTIONS = """
对每项 protocol_actions 指定唯一 result_key，使用 results.json 中与该项对应的对象路径（例如 checks/q1）。
对象必须含 passed 布尔、observed（实测值或非空的实测表）、reason（解释字符串）。结果须使用完全相同的路径。
工作区根目录的 results.json 是唯一结果入口，不得放到 outputs 等子目录。result_key 若为 q1，直接写根键 q1。
若为 checks/q1，请在 checks 对象内写 q1。不要把完整路径再包一层 checks。
passed 指数据和协议是否允许继续，不代表研究假设是否成立，不能因效果不佳写 false 或重新选优。
试跑可缩减计算量，涉及完整数据范围的准入检查仍须读取规定范围。记录测量范围、分母和实际判据。
试跑或正式运行任一停止条件触发应保存诊断记录并停止，不能生成占位主指标。非确认性的纯审计入口单独执行。
"""


def resolve(report: dict, key: str) -> Any:
    """Support exact keys and explicit nested paths. Reject conflicting aliases."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("空的结果路径")
    found = []
    if key in report:
        found.append(report[key])
    for sep in ("/", "."):
        if sep not in key:
            continue
        current = report
        for part in key.split(sep):
            if not part or not isinstance(current, dict) or part not in current:
                break
            current = current[part]
        else:
            found.append(current)
    if len({json.dumps(item, sort_keys=True) for item in found}) > 1:
        raise ValueError(f"结果路径 {key} 存在不同取值")
    return found[0] if found else None


def canonical_path(key: str) -> tuple[str, ...]:
    """Dotted and slash paths can name the same evidence. Reserve each path once."""
    if not isinstance(key, str) or not key or ("." in key and "/" in key):
        raise ValueError("结果路径必须使用一致的分隔符")
    parts = tuple(re.split(r"[./]", key))
    if any(not part or part.strip() != part for part in parts):
        raise ValueError("结果路径不能含空白或空段")
    return parts


def _negative(block):
    return isinstance(block, dict) and (block.get("stopped") is True or block.get("audit_only") is True
            or block.get("status") in ("stop", "stopped", "audit_only") or block.get("passed") is False)


def ambiguous_stop(raw: bytes, plan: dict) -> bool:
    """Veto-only inspection when strict JSON fails. Never turn malformed input into evidence of success."""
    class Pairs(list):
        pass

    try:
        tree = json.loads(raw, object_pairs_hook=Pairs, parse_constant=lambda _: None,
                          parse_int=str, parse_float=str)
    except (ValueError, RecursionError):
        return False
    paths = {(k,) for k in ("first_check", "data_gate", "readiness_gate", "stop_rule")}
    actions = plan.get("protocol_actions")
    for item in actions.values() if isinstance(actions, dict) else ():
        try:
            key = canonical_path(item["result_key"])
        except (ValueError, KeyError, TypeError):
            continue
        paths.update((key, ("checks", *key)))
    queue = [((), tree)]
    while queue:
        position, pairs = queue.pop()
        if not isinstance(pairs, Pairs):
            continue
        for name, value in pairs:
            if (not position or position in paths) and (position or name != "passed") and _negative({name: value}):
                return True
            child = position + tuple(re.split(r"[./]", name))
            if any(path[:len(child)] == child for path in paths):
                queue.append((child, value))
    return False


def _related(report, path):
    """Collect vetoes across equivalent spellings. Only resolve() may grant a pass."""
    for aliases in (path, ("checks", *path)):
        queue = [(report, aliases)]
        while queue:
            obj, rest = queue.pop()
            if not rest:
                yield obj
            elif isinstance(obj, dict):
                for name, value in obj.items():
                    parts = tuple(re.split(r"[./]", str(name)))
                    if parts == rest[:len(parts)]:
                        queue.append((value, rest[len(parts):]))


def observed_checks(report: dict, plan: dict | None, *, full: bool) -> tuple[str, list[str]]:
    plan = plan or {}
    strict = plan.get("result_contract") == VERSION
    problems = []
    actions = plan.get("protocol_actions") or {}
    if strict and not actions:
        return "", ["未提供冻结的 protocol_actions"]
    if not isinstance(actions, dict):
        return "", ["protocol_actions 必须是对象"] if strict else []
    seen = set()
    for identity, spec in actions.items():
        path = spec.get("result_key") if isinstance(spec, dict) else None
        if not isinstance(path, str) or not path:
            if strict:
                problems.append(f"{identity} 缺少 result_key")
            continue
        try:
            if strict:
                canonical = canonical_path(path)
                variants = list(_related(report, canonical))
                if len({json.dumps(item, sort_keys=True) for item in variants}) > 1:
                    problems.append(f"{identity} 的 {path} 存在相冲突的结果记录")
                for item in variants:
                    if _negative(item):
                        return f"登记条件 {identity} ({path}) 要求停止：" + str(item.get("reason", ""))[:600], problems
                if canonical in seen:
                    problems.append(f"{identity} 重用了其他要求的结果路径")
                seen.add(canonical)
            block = resolve(report, path)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if _negative(block):
            return f"登记条件 {identity} ({path}) 要求停止：" + str(block.get("reason", ""))[:600], problems
        if strict and variants and block is None:
            problems.append(f"{identity} 应严格写入 {path}，不能在登记路径前再加 checks 或改用其他路径")
        if not strict or not full:
            continue
        if not isinstance(block, dict) or block.get("passed") is not True:
            problems.append(f"{identity} 缺少 {path} 的明确通过或停止判定")
            continue
        value = block.get("observed")
        if value is None or value == [] or value == {} or (isinstance(value, str) and not value.strip()):
            problems.append(f"{identity} 缺少 {path}.observed 实测依据")
        if not isinstance(block.get("reason"), str) or not block["reason"].strip():
            problems.append(f"{identity} 缺少 {path}.reason 说明")
    return "", problems


def scientific_stop(run_dir: Path) -> bool:
    return (run_dir / "scientific_stop.json").is_file()


def preserve_stop(run_dir, node, reason, raw, plan, *, source="results.json"):
    from researchclaw.pipeline.activity import clean
    from researchclaw.research_loop.common import write_json, now
    import hashlib
    from researchclaw.pipeline.experiment_tree import result_path
    from researchclaw.worker.jobs import _locked
    with _locked(run_dir):
        if not scientific_stop(run_dir):
            if source not in ("results.json", "outputs/results.json"):
                raise ValueError("停止证据路径无效")
            digest = hashlib.sha256(raw).hexdigest()
            if isinstance(node, str) and re.fullmatch(r"n[0-9]+", node):
                target = result_path(run_dir, node).parent / source
                # A foreground sandbox is temporary. Keep the original bytes even
                # if a conflicting artifact already exists at the canonical path.
                if (target.is_symlink() or target.parent.is_symlink()
                        or not target.resolve().is_relative_to(run_dir.resolve())
                        or (target.exists() and (not target.is_file() or target.read_bytes() != raw))):
                    source = "refusal-" + digest + ".json"
                    target = result_path(run_dir, node).parent / source
                if (target.is_symlink() or target.parent.is_symlink()
                        or not target.resolve().is_relative_to(run_dir.resolve())):
                    raise ValueError("停止证据目录异常")
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    with target.open("xb") as handle:
                        handle.write(raw)
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise ValueError("停止证据归档不一致")
            write_json(run_dir / "scientific_stop.json", {
                "node": node, "at": now(), "reason": clean(reason, 1000),
                "results_sha256": digest, "contract": plan.get("result_contract"),
                **({"source": source} if source != "results.json" else {})})
