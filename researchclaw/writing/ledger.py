"""Evidence ledger and claim checker (docs/AUTORESEARCH_ARCHITECTURE_CN.md §3.4–3.5).

The ledger collects every fact a paper may state, each with its origin:

* ``result``    – metrics of the experiment-tree best node (node, commit, file, key);
* ``addendum``  – supplementary measurements tied to that node and their execution receipt;
* ``setting``   – numeric constants in the best implementation (file, line, name);
* ``reference`` – real-data provenance such as published failure dates (DOI);
* ``literature``– BibTeX entries the paper may cite (key, title, DOI/URL).

:func:`check_claims` then verifies a manuscript: every number must match a
ledger value (rounding/percent variants allowed) and every ``\\cite`` key must
be a ledger literature entry.  Unsupported claims are reported, never patched.
"""

from __future__ import annotations

import ast
import json
import math
import re
from pathlib import Path
from typing import Any

LEDGER_FILE = "evidence_ledger.json"
# 结果里的长数组（样本、协方差、逐像元场）不是可写进论文的结论：展开后账本有数十万个数，
# 论文里几乎任何数字都能"碰巧"匹配某个元素，主张校验就失去意义（真实运行 318308 条）。
MAX_LIST_LEAVES = 32
# 由两个结果标量相减得到的数字（"由 413.4461 升至 547.2020，增量 133.7559"）可追溯，按派生值接受。
MAX_DERIVED_SCALARS = 2000


def _leaves(value: Any) -> int:
    if isinstance(value, dict):
        return sum(_leaves(v) for v in value.values())
    if isinstance(value, list):
        return sum(_leaves(v) for v in value)
    return 1


def _flatten(value: Any, prefix: str = "", *, max_list: int | None = None) -> dict[str, float]:
    rows: dict[str, float] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            rows.update(_flatten(item, f"{prefix}/{key}" if prefix else str(key), max_list=max_list))
    elif isinstance(value, list):
        if max_list is not None and _leaves(value) > max_list:
            return rows
        for i, item in enumerate(value):
            rows.update(_flatten(item, f"{prefix}[{i}]", max_list=max_list))
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        rows[prefix] = float(value)
    return rows


def _settings(files: dict[str, str]) -> list[dict[str, Any]]:
    """Numeric constants assigned in the implementation (module/class level and dict literals)."""
    rows = []
    for path, code in files.items():
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names = [t.id if isinstance(t, ast.Name) else getattr(t, "attr", "") for t in targets]
                value = node.value
                if value is None:
                    continue
                for name in filter(None, names):
                    try:
                        literal = ast.literal_eval(value)
                    except (ValueError, SyntaxError, TypeError):
                        continue
                    for key, number in _flatten(literal, name).items():
                        rows.append({"kind": "setting", "value": number, "name": key,
                                     "file": path, "line": node.lineno})
    return rows


def _bib_entries(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    rows = []
    for m in re.finditer(r"@\w+\s*\{\s*([^,\s]+)\s*,(.*?)\n\}", text, re.DOTALL):
        body = m.group(2)
        field = lambda f: (re.search(rf"\b{f}\s*=\s*[{{\"](.+?)[}}\"]\s*,?\s*$", body, re.MULTILINE | re.IGNORECASE)
                           or [None, ""])[1]
        rows.append({"kind": "literature", "key": m.group(1), "title": field("title"),
                     "doi": field("doi"), "url": field("url"), "year": field("year"), "source": str(path)})
    return rows


def build_ledger(run_dir: Path, *, data_roots: tuple[str, ...] = ()) -> dict[str, Any]:
    from researchclaw.pipeline.execution_contract import digest

    entries: list[dict[str, Any]] = []
    supplement = None
    best = None
    try:
        best = json.loads((run_dir / "experiment_tree" / "best.json").read_text())
    except (OSError, ValueError):
        pass
    if best:
        from researchclaw.pipeline.experiment_tree import ExperimentTree
        tree = ExperimentTree(run_dir, best.get("direction", "minimize"))
        from researchclaw.worker.jobs import read_job
        delegated = (read_job(run_dir) or {}).get("paper_campaign")
        if delegated or best.get("results_sha256"):
            if (not best.get("results_sha256") or not best.get("results_path") or tree.best() != best):
                raise ValueError("最佳节点没有可验证的正式结果")
            bound = (run_dir / best["results_path"]).resolve()
            if not bound.is_relative_to(run_dir.resolve()):
                raise ValueError("正式结果文件越界")
            candidates = [bound]
        else:
            candidates = sorted((run_dir / ".formal_runs").glob(f"*-{best['node']}/results.json"))
            candidates += sorted(run_dir.glob("stage-13/experiment_v*/results.json"))
        files = tree.files_at(best["commit"])
        entries += [{**row, "node": best["node"], "commit": best["commit"]} for row in _settings(files)]
        for results in candidates:
            try:
                raw = results.read_bytes()
                if best.get("results_sha256"):
                    import hashlib
                    if hashlib.sha256(raw).hexdigest() != best["results_sha256"]:
                        raise ValueError("正式结果哈希变化")
                data = json.loads(raw)
            except (OSError, ValueError):
                if best.get("results_sha256"):
                    raise
                continue
            for key, value in _flatten(data, max_list=MAX_LIST_LEAVES).items():
                entries.append({"kind": "result", "value": value, "name": key, "node": best["node"],
                                "commit": best["commit"], "file": str(results.resolve().relative_to(run_dir.resolve()))})
            break
        from researchclaw.research_loop.addendum import load_verified
        supplement = load_verified(run_dir, best)
        if supplement:
            # Distinct provenance and kind: these measurements must never
            # masquerade as a primary result or participate in its deltas.
            base = f"research_loop/addendum/{best['node']}"
            for item in supplement["evidence"]:
                for key, value in _flatten(item["values"], max_list=MAX_LIST_LEAVES).items():
                    entries.append({
                        "kind": "addendum", "name": f"{item['id']}/{key}", "value": value,
                        "node": best["node"], "commit": best["commit"], "requirement": item["id"],
                        "file": f"{base}/supplemental_results.json",
                        "receipt_sha256": supplement["hashes"][f"{base}/receipt.json"],
                        "results_sha256": best["results_sha256"],
                    })
        # 正式运行记录（阶段 12 回执）：用时、时间预算，只取主指标与最佳节点一致的那次
        for record in sorted((run_dir / "stage-12" / "runs").glob("run-*.json")):
            try:
                rec = json.loads(record.read_text())
            except (OSError, ValueError):
                continue
            if best.get("metric") not in (rec.get("metrics") or {}).values():
                continue
            receipt = rec.get("receipt") or {}
            for key in ("elapsed_sec", "time_budget_sec"):
                value = receipt.get(key, rec.get(key))
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    entries.append({"kind": "result", "value": float(value), "name": f"run/{key}",
                                    "node": best["node"], "file": str(record.relative_to(run_dir))})
            break
    for root in data_roots:
        try:
            manifest = json.loads((Path(root) / "data_manifest.json").read_text())
        except (OSError, ValueError):
            continue
        for e in manifest.get("entries", []):
            if e.get("kind") == "reference":
                entries.append({"kind": "reference", "name": e["id"], "text": e.get("failure_date"),
                                "source_url": e.get("source_url"), "claim": e.get("claim"), "site": e.get("site")})
    for bib in [run_dir / "stage-22" / "references.bib", run_dir / "stage-04" / "references.bib"]:
        if bib.is_file():
            entries += _bib_entries(bib)
            break
    ledger = {"entries": entries, "best": best}
    if supplement:
        ledger["addendum"] = {"hashes": supplement["hashes"], "input_hash": supplement["input_hash"],
                              "limitations": {e["id"]: e["limitations"] for e in supplement["evidence"]}}
    ledger["hash"] = digest(entries)
    (run_dir / LEDGER_FILE).write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")
    return ledger


def ledger_numbers(ledger: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
    rows = []
    for e in ledger.get("entries", []):
        if type(e.get("value")) in (int, float) and math.isfinite(e["value"]):
            rows.append((float(e["value"]), e))
        if e.get("kind") == "reference" and e.get("text"):
            for part in re.findall(r"\d+(?:\.\d+)?", str(e["text"])):
                rows.append((float(part), e))
    return rows


def _decimals(raw: str) -> int:
    mantissa, _, exponent = raw.rstrip("%").lower().partition("e")
    places = len(mantissa.partition(".")[2])
    # Written precision, including exponents. Never grant a claim additional
    # freedom by trying every coarser precision or changing its unit.
    if len(exponent.lstrip("+-")) > 4:
        return 324
    return max(-308, min(324, places - int(exponent or 0)))


def _derived(number: float, dp: int, scalars: list[float]) -> tuple[float, float] | None:
    """两个结果标量之差（按论文写出的小数位，先舍入再相减或相减再舍入均可）。"""
    target = abs(number)
    for i, a in enumerate(scalars):
        for b in scalars[i + 1:]:
            if round(abs(a - b), dp) == target or round(abs(round(a, dp) - round(b, dp)), dp) == target:
                return a, b
    return None


def _matches(number: float, value: float, dp: int, percent: bool) -> bool:
    if not math.isfinite(number):
        return False
    candidates = (value, value * 100) if percent else (value,)
    for candidate in candidates:
        try:
            if candidate == number or round(candidate, dp) == number:
                return True
        except OverflowError:
            continue
    return False


_NUM = re.compile(r"(?<![A-Za-z0-9_.\\])[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?%?")


def _nearby_operands(body, match, scalars):
    """A difference needs both reported operands, not a coincidental pair anywhere in the run."""
    start = max(0, match.start() - 200)
    end = min(len(body), match.end() + 200)
    positions = []
    for token in _NUM.finditer(body, start, end):
        if token.start() == match.start() or token[0].endswith("%"):
            continue
        if re.search(r"[。！？\n]|\.\s", body[min(match.end(), token.end()):max(match.start(),token.start())]):
            continue
        number, dp = float(token[0]), _decimals(token[0])
        candidates = [x for x in scalars if _matches(number, x, dp, False)]
        if len(candidates) == 1:
            positions.extend(candidates)
    return sorted(set(positions))
_SKIP_COMMANDS = re.compile(r"\\(?:cite[pt]?|ref|eqref|label|includegraphics|usepackage|documentclass|"
                            r"begin|end|vspace|hspace|setlength|fontsize|bibliographystyle|bibliography|"
                            r"input|url|href)\s*(?:\[[^\]]*\])?\{[^}]*\}")


def check_claims(text: str, ledger: dict[str, Any], *, small_int_exempt: int = 10) -> dict[str, Any]:
    """Return {checked, unsupported:[{kind, value, context}], citations_checked}.

    Integers 0..``small_int_exempt`` without a % sign are treated as counts/structure
    (section numbers, "3 种方法"), all other numbers need a ledger source.
    """
    body = re.sub(r"(?m)(?<!\\)%.*$", "", text)  # LaTeX comments (incl. 批注) are not claims; keep \%
    body = body.split("\\begin{document}", 1)[-1]
    numbers = ledger_numbers(ledger)
    keys = {e["key"] for e in ledger.get("entries", []) if e.get("kind") == "literature"}
    scalars = sorted({v for v, e in numbers if e.get("kind") == "result"})[:MAX_DERIVED_SCALARS]
    unsupported, derived, checked, cites = [], [], 0, 0
    for m in re.finditer(r"\\cite[pt]?\s*(?:\[[^\]]*\])?\{([^}]*)\}", body):
        for key in (k.strip() for k in m.group(1).split(",")):
            if key and key in keys:
                cites += 1
            else:
                unsupported.append({"kind": "citation", "value": key, "context": body[max(0, m.start() - 60):m.end() + 20]})
    scrubbed = _SKIP_COMMANDS.sub(" ", body).replace(r"\%", "%").replace("−", "-")
    scrubbed = re.sub(r"(?m)^(\s*)\d+:", r"\1 ", scrubbed)  # 算法步骤编号 "11: ..." 是结构不是主张
    for m in _NUM.finditer(scrubbed):
        raw = m.group(0)
        percent = raw.endswith("%")
        try:
            number = float(raw.rstrip("%"))
        except ValueError:
            continue
        if raw.isdigit() and 0 <= number <= small_int_exempt:
            continue
        checked += 1
        dp = _decimals(raw)
        if any(_matches(number, value, dp, percent) for value, _ in numbers):
            continue
        # 整数差值太容易偶然命中，只接受带小数位的派生值
        pair = _derived(number, dp, _nearby_operands(scrubbed,m,scalars)) if not percent and dp >= 1 else None
        if pair:
            derived.append({"value": raw, "from": list(pair)})
        else:
            unsupported.append({"kind": "number", "value": raw,
                                "context": scrubbed[max(0, m.start() - 60):m.end() + 40].replace("\n", " ")})
    return {"checked": checked, "citations_checked": cites, "unsupported": unsupported, "derived": derived,
            "ledger_hash": ledger.get("hash")}
