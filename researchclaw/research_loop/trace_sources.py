"""Read-only execution evidence, restricted to the accepted git node and registered preparation."""

from __future__ import annotations

import hashlib
from pathlib import Path

from researchclaw.pipeline.activity import clean
from researchclaw.pipeline.execution_contract import digest
from researchclaw.pipeline.experiment_tree import ExperimentTree
from researchclaw.research_loop.common import read_json
from researchclaw.research_loop.supplement import _accepted_files


class ExecutionSources:
    """Source lookup API compatible with the versioned product adapter. No command execution."""

    def __init__(self, root, best, payload):
        self.root = Path(root).resolve()
        tree = ExperimentTree(self.root, best["direction"])
        execution = payload["evidence"]["E1"]
        if payload["best"] != best or tree.best() != best or execution["node"] != best["node"]:
            raise ValueError("源码与正式节点不一致")
        verified = _accepted_files(tree, best["commit"], execution["code_hash"])
        self.text = {}
        for name, source in verified.items():
            path = Path(name)
            if path.suffix != ".py" or any(part.startswith(".") for part in path.parts):
                continue
            if source == clean(source, len(source) + 1):
                self.text["experiment/" + name] = source
        prepare = self.root / "prep/workspace/prepare.py"
        if prepare.is_file() and not prepare.is_symlink() and prepare.resolve().is_relative_to(self.root):
            source = prepare.read_text(encoding="utf-8")
            card = read_json(self.root / "prep/dataset_card.json", {})
            if digest(source) == card.get("prepare_script_sha256") and source == clean(
                source, len(source) + 1
            ):
                self.text["preparation/prepare.py"] = source
        if not self.text:
            raise ValueError("没有已登记的可读源码")
        self.index = {
            "scope": "已验收实验代码与有回执的准备脚本。不能据此推断上游加工参数或新增实测。",
            "node": best["node"],
            "commit": best["commit"],
            "receipt": execution,
            "files": {name: len(code.splitlines()) for name, code in self.text.items()},
        }

    def snapshot(self, root):
        if Path(root).resolve() != self.root:
            raise ValueError("不能跨项目查询")
        return {
            "ok": True,
            "index": self.index,
            "hashes": {
                name: hashlib.sha256(source.encode()).hexdigest() for name, source in self.text.items()
            },
        }

    def list_paths(self, root, *, prefix, contains, limit):
        self.snapshot(root)
        return [
            name
            for name in sorted(self.text)
            if name.startswith(prefix) and contains.casefold() in name.casefold()
        ][:limit]

    def search(self, root, query, *, prefix, limit):
        self.snapshot(root)
        found = []
        for name, text in self.text.items():
            if name.startswith(prefix):
                for i, line in enumerate(text.splitlines(), 1):
                    if query.casefold() in line.casefold():
                        found.append({"path": name, "line": i, "text": line[:280]})
                        if len(found) >= limit:
                            return found
        return found

    def read_lines(self, root, path, start, end):
        self.snapshot(root)
        if path not in self.text or not 1 <= start <= end <= start + 199:
            raise ValueError("路径或行号超出已验收文件范围")
        lines = self.text[path].splitlines()
        if start > len(lines):
            raise ValueError("起始行不存在")
        return {
            "path": path,
            "start": start,
            "end": min(end, len(lines)),
            "text": "\n".join(lines[start - 1 : end]),
        }
