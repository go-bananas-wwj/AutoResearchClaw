"""Compact repeated file metadata only in prompts, never in the runtime data card."""

from __future__ import annotations

import hashlib
import json


def _bytes(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def card_view(card):
    if not isinstance(card, dict) or not isinstance(card.get("files"), list) or len(_bytes(card)) <= 60000:
        return card
    groups = {}
    for row in card["files"]:
        if not isinstance(row, dict):
            raise ValueError("数据卡条目不是对象")
        key = (row.get("dataset_id"), row.get("kind"))
        group = groups.setdefault(
            key, {"dataset_id": key[0], "kind": key[1], "count": 0, "fields": {}, "examples": []}
        )
        group["count"] += 1
        if group["count"] <= 2:
            group["examples"].append(row)
        else:
            group["examples"][-1] = row
        for item in row.get("arrays", []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("array", ""))
            field = group["fields"].setdefault(name, {"count": 0, "dtypes": [], "shapes": []})
            field["count"] += 1
            shape = item.get("shape")
            if isinstance(shape, list) and all(type(v) is int for v in shape):
                bounds = field.setdefault("shape_bounds_by_rank", {}).setdefault(
                    str(len(shape)), [list(shape), list(shape)]
                )
                bounds[0] = [min(a, b) for a, b in zip(bounds[0], shape)]
                bounds[1] = [max(a, b) for a, b in zip(bounds[1], shape)]
            for label, k in (("dtypes", "dtype"), ("shapes", "shape")):
                value = item.get(k)
                if value not in field[label]:
                    if len(field[label]) < 4:
                        field[label].append(value)
                    else:
                        field[label + "_vary"] = True
    summary = {
        **{k: v for k, v in card.items() if k != "files"},
        "file_count": len(card["files"]),
        "inventory_sha256": hashlib.sha256(_bytes(card)).hexdigest(),
        "groups": list(groups.values()),
        "prompt_only": True,
        "runtime_contract": "这里只列数据结构和每组最多两条示例。运行时按 experiment_spec.json 中 prepared_data.files 原始数组遍历全部条目；groups 和 examples 只供提示，不是程序接口。路径、取值、形状须逐项读取，禁止硬编码示例。",
    }
    if len(_bytes(summary)) > 96000:
        for group in summary["groups"]:
            group["examples"] = [
                {k: v for k, v in example.items() if k in ("path", "units", "file", "kind", "dataset_id")}
                for example in group["examples"]
            ]
        summary["example_metadata_omitted"] = True
    if len(_bytes(summary)) > 96000:
        for group in summary["groups"]:
            group.pop("examples", None)
            fields = group.pop("fields")
            group["field_names"] = list(fields)
            group["fields_sha256"] = hashlib.sha256(_bytes(fields)).hexdigest()
        summary["field_details_omitted"] = True
    if len(_bytes(summary)) > 96000:
        # Extremely many distinct datasets or column names. Expose the bound
        # inventory and mark omissions rather than returning a cut JSON string.
        summary["groups_total"] = len(groups)
        summary["groups"] = []
        remaining = 95000 - len(_bytes(summary))
        for group in groups.values():
            descriptor = {k: v for k, v in group.items() if k != "field_names"}
            descriptor["n_fields"] = len(group.get("field_names", []))
            remaining -= len(_bytes(descriptor)) + 2
            if remaining < 0:
                break
            summary["groups"].append(descriptor)
        summary["groups_omitted"] = len(groups) - len(summary["groups"])
    return summary


def workspace_view(files):
    text = files.get("experiment_spec.json")
    if not isinstance(text, str) or len(text.encode()) <= 60000:
        return files
    try:
        data = json.loads(text)
    except ValueError:
        return files
    if not isinstance(data, dict) or not data.get("prepared_data"):
        return files
    view = card_view(data["prepared_data"])
    if view is data["prepared_data"]:
        return files
    return {
        **files,
        "experiment_spec.json": json.dumps(
            {
                **data,
                "prepared_data": view,
                "_prompt_view_only": "该文件由宿主管理，运行时为完整清单。不可编辑或把此视图当作原文引证。",
                "_source_sha256": hashlib.sha256(text.encode()).hexdigest(),
            },
            ensure_ascii=False,
        ),
    }


def review_inventory(evidence, *, legacy=False):
    """Keep every original evidence identifier, without repeating the array schema hundreds of times."""
    rows = {key: item for key, item in evidence.items() if key.startswith("D") and isinstance(item, dict)}
    if len(_bytes(rows)) <= 100000:
        return evidence, None
    overview = card_view({"files": list(rows.values())})
    overview.pop("runtime_contract", None)
    projected = dict(evidence)
    for key, item in rows.items():
        projected[key] = {
            **{k: item[k] for k in ("kind", "dataset_id", "file", "sha256") if k in item},
            "descriptor_sha256": hashlib.sha256(_bytes(item)).hexdigest(),
        }
    overview["scope"] = "完整证据由宿主逐一校验。只按已展示的分组、字段和样例解释，未展示的逐文件值不得推断。"
    if not legacy and len(_bytes({key: projected[key] for key in rows})) > 300_000:
        ids = {}
        examples = {}
        for key, item in rows.items():
            pair = (item.get("dataset_id"), item.get("kind"))
            group = ids.setdefault(pair, "G" + str(len(ids) + 1))
            projected[key] = group
            ends = examples.setdefault(group, [])
            if len(ends) < 2:
                ends.append(key)
            else:
                ends[-1] = key
        for group in overview["groups"]:
            group_id = ids[(group.get("dataset_id"), group.get("kind"))]
            group["group_id"] = group_id
            if group.get("examples"):
                group["example_ids"] = examples[group_id]
        overview["evidence_sha256"] = hashlib.sha256(_bytes(rows)).hexdigest()
        overview["scope"] += (
            "D 编号逐一指向所属 G 组。引用须用原始 D 编号，G 不是可引用记录。"
            "只有 example_ids 对应样例可用于单文件判断。遗漏的组和未展示的细节不得推断或据此判通过。"
        )
    return projected, overview
