"""Bind model-selected quotes to source text and revise failed plans without regenerating intact parts."""
from __future__ import annotations

from copy import deepcopy
import re


def excerpts(source):
    rows = {}
    seen = set()

    def visit(value):
        if isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, str):
            for sentence in re.split(r"[\n。；]", value):
                sentence = sentence.strip()
                for start in range(0, len(sentence), 160):
                    piece = sentence[start:start+160]
                    if len(piece) >= 4 and piece not in seen:
                        seen.add(piece)
                        rows[f"Q{len(rows)+1}"] = piece
    visit(source)
    return rows


def bind_quotes(plan, sources):
    requirements = plan.get("method_requirements")
    if not isinstance(requirements, list):
        return
    for item in requirements:
        if not isinstance(item, dict):
            continue
        key = item.get("source_quote")
        if isinstance(key, str) and key in sources:
            item["source_quote"] = sources[key]


def apply_updates(plan, reply):
    """Atomic changes to explicitly named fields. Never interpret a path as code or a filename."""
    changes = reply.get("updates") if isinstance(reply, dict) else None
    if not isinstance(changes, list) or not changes or len(changes) > 128:
        raise ValueError("修订必须返回 1–128 个 updates，不要整份重写")
    revised = deepcopy(plan)
    for i, update in enumerate(changes):
        path = update.get("path") if isinstance(update, dict) else None
        if not isinstance(path, list) or not path or path[0] in ("protocol_review", "benchmark_protocol"):
            raise ValueError(f"updates[{i}] 不能替换根计划、预审记录或已冻结方案")
        parent = revised
        for key in path[:-1]:
            if isinstance(parent, dict) and isinstance(key, str) and key in parent:
                parent = parent[key]
            elif isinstance(parent, list) and type(key) is int and 0 <= key < len(parent):
                parent = parent[key]
            else:
                raise ValueError(f"updates[{i}] 不存在的父路径：{path}")
        last = path[-1]
        if isinstance(parent, list) and type(last) is int and 0 <= last < len(parent):
            if "value" not in update:
                raise ValueError("不可删除数组元素，可整体更新数组")
            parent[last] = update["value"]
        elif isinstance(parent, dict) and isinstance(last, str) and last:
            if "value" in update:
                parent[last] = update["value"]
            elif update.get("remove") is True and last in parent:
                del parent[last]
            else:
                raise ValueError(f"updates[{i}] 缺少 value 或删除了不存在的字段")
        else:
            raise ValueError(f"updates[{i}] 路径无效：{path}")
    return revised


PATCH = """
现在只修订 current_plan。仅返回 JSON {"updates":[{"path":["字段名",0,"子字段"],"value":"新值"}]}。
path 为从根开始的键或从0起算的数组下标，父路径必须存在。可整体更新某一字段的值（列表、对象或标量）。
移除冗余字典字段用 {"path":["父字段","冗余键"],"remove":true}。不要替换整个计划。
不要输出 benchmark_protocol 或 protocol_review 的修改。只处理报错和相关联的矛盾，不改已正确的字段。
如果只报引文错误，仅用对应 method_requirements 的 source_quote 路径和给定 Q 编号修复。
"""
