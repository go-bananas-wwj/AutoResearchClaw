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
                    piece = sentence[start : start + 160]
                    if len(piece) >= 4 and piece not in seen:
                        seen.add(piece)
                        rows[f"Q{len(rows) + 1}"] = piece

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


def revision_error(issues, failure):
    """A malformed patch did not fix the problems in the previous plan."""
    prefix = "修订格式错误："
    return [prefix + str(failure), *(issue for issue in issues if not str(issue).startswith(prefix))]


def implementation_evidence(run_dir, source, *, text_budget=360000):
    """Pass the already approved acquisition inputs to both independent roles.

    Do not add their text to the method quote bank or turn availability claims
    into measured results. Include exact marked excerpts for long documents.
    """
    from researchclaw.data_acquisition.planner import _prompt_metadata
    from researchclaw.data_acquisition.public_file import prompt_text
    from researchclaw.ideation.store import fingerprint
    from researchclaw.research_loop import protocol_review
    from researchclaw.research_loop.common import read_json

    if not source.get("result_contract"):
        return {}
    data = read_json(run_dir / "stage-09/data_plan.json")
    payload = protocol_review.materials(run_dir, data)
    receipt = source.get("protocol_review", {})
    key = fingerprint([protocol_review.instructions_for(payload), payload])
    if (
        not isinstance(data, dict)
        or receipt.get("input_hash") != key
        or receipt.get("verdict") != "proceed"
        or data.get("protocol_review") != receipt
        or receipt != read_json(run_dir / "protocol_reviews" / key / "review.json")
        or protocol_review.validate(receipt, payload)
    ):
        raise ValueError("实施规划的依据与下载前核准材料不符")
    protocol = payload["protocol"]
    docs = payload["original_sources"]
    max_bytes = text_budget // max(1, len(docs))
    originals = {}
    for pid, text in docs.items():
        raw = prompt_text(text)
        info = {"paper_id": pid, "source_hash": fingerprint(text)}
        if len(raw.encode()) <= max_bytes:
            info.update(fulltext=raw, excerpted=False)
        else:
            quotes = [
                t["reference"]["quote"]
                for t in protocol["targets"]
                if t["reference"]["paper_id"] == pid and t["reference"].get("quote")
            ]
            excerpts = []
            remaining = max_bytes
            for quote in dict.fromkeys(quotes):
                start = raw.find(quote)
                if start < 0:
                    continue
                width = max(0, remaining // (8 * max(1, len(quotes))))
                snippet = raw[max(0, start - width) : start + len(quote) + width]
                if len(snippet.encode()) <= remaining:
                    excerpts.append(snippet)
                    remaining -= len(snippet.encode())
            info.update(excerpts=excerpts, excerpted=True)
        originals[pid] = info
    return {
        "approved_acquisition": _prompt_metadata(
            {
                name: protocol[name]
                for name in (
                    "targets",
                    "acquisitions",
                    "limitations",
                    "rationale",
                    "catalogue_estimates",
                    "preview_limit",
                )
                if name in protocol
            }
        ),
        "approved_originals": originals,
        "use": "计划与论文只作来源依据，不能冒充测量。excerpted=true 时只提供引文附近片段，未见信息不得猜填。",
    }


def apply_updates(plan, reply):
    """Atomic changes to explicitly named fields. Never interpret a path as code or a filename."""
    changes = reply.get("updates") if isinstance(reply, dict) else None
    if not isinstance(changes, list) or not changes or len(changes) > 128:
        raise ValueError("修订必须返回 1–128 个 updates，不要整份重写")
    # A whole batch may address the JSON envelope used in the prompt.
    # Normalize only an unambiguous common prefix before applying all guards.
    paths = [row.get("path") if isinstance(row, dict) else None for row in changes]
    prefixed = [isinstance(p, list) and p[:1] == ["current_plan"] for p in paths]
    envelope = "current_plan" not in plan and any(prefixed)
    if envelope and not all(prefixed):
        raise ValueError("同一批修订不能混用 current_plan 前缀与计划内部路径")
    revised = deepcopy(plan)
    for i, update in enumerate(changes):
        path = update.get("path") if isinstance(update, dict) else None
        if envelope:
            path = path[1:]
        if (
            not isinstance(path, list)
            or not path
            or path[0] in ("protocol_review", "benchmark_protocol", "result_contract")
            or (envelope and path[0] == "current_plan")
        ):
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
path 从计划内部的第一个字段开始，不要写外层 current_plan。数组下标从0起算，父路径必须存在。
只能替换现有父路径下的字段或元素，可整体更新某一字段的值（列表、对象或标量）。
移除冗余字典字段用 {"path":["父字段","冗余键"],"remove":true}。不要替换整个计划。
不要输出 benchmark_protocol、protocol_review 或 result_contract 的修改。只处理报错和相关联的矛盾，不改已正确的字段。
如果只报引文错误，仅用对应 method_requirements 的 source_quote 路径和给定 Q 编号修复。
"""
