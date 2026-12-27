"""Read-only verification of supplementary measurements for one formal winner.

The supplement is never a candidate experiment. It can only address the
unresolved items of an independent protocol review of the original result.
"""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any

from researchclaw.data_acquisition.download import sha256_file
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline.execution_contract import _strict_result_object
from researchclaw.pipeline.experiment_tree import ExperimentTree

FILES = ("receipt.json", "review.json", "data_receipts.json", "supplement.py", "supplemental_results.json")
METADATA = ("research_brief.json", "stage-09/exp_plan.yaml", "stage-09/data_plan.json", "prep/dataset_card.json")


def validate_results(data: dict, requirements: list[str], metric_key: str) -> None:
    """A supplement records new measurements, never a replacement primary endpoint."""
    if (not isinstance(requirements, list) or not requirements
            or not all(isinstance(i, str) and i for i in requirements)
            or len(set(requirements)) != len(requirements)):
        raise ValueError("补证要求编号为空或重复")
    if not isinstance(data, dict) or set(data) != {"evidence"} or not isinstance(data["evidence"], list):
        raise ValueError("补证结果只能包含 evidence 数组")

    def numeric(value: Any) -> int:
        if isinstance(value, dict):
            if not all(isinstance(k, str) and k.strip() for k in value):
                raise ValueError("补证数值键无效")
            return sum(numeric(v) for v in value.values())
        if isinstance(value, list):
            return sum(numeric(v) for v in value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if not math.isfinite(value):
                raise ValueError("补证数值必须有限")
            return 1
        return 0

    pending = set(requirements)
    for row in data["evidence"]:
        if (not isinstance(row, dict) or set(row) != {"id", "values", "limitations"}
                or not isinstance(row["id"], str) or row["id"] not in pending
                or not isinstance(row["limitations"], str)):
            raise ValueError("每项补证须对应一条未通过要求，且仅包含 id、values 和 limitations")
        pending.remove(row["id"])
        values = row["values"]
        if not isinstance(values, dict) or not numeric(values):
            raise ValueError("每项 values 至少须有一个有限实测值")
        if {metric_key, f"metrics/{metric_key}", "primary_metric"} & set(values):
            raise ValueError("补证不能重新声明主指标，请仅提交附加检验数值")
    if pending:
        raise ValueError("补证缺项：" + "、".join(sorted(pending)))


def _internal(run: Path, name: str) -> Path:
    path = run / name
    if (Path(name).is_absolute() or ".." in Path(name).parts
            or path.resolve() != run.resolve() / name or not path.is_file()):
        raise ValueError(f"补证文件缺失或路径无效：{name}")
    return path


def _read(run: Path, name: str) -> dict:
    return _strict_result_object(_internal(run, name).read_bytes())


def _review(data: dict, code: str, results: dict) -> None:
    if (data.get("ok") is not True or data.get("issues") != [] or not isinstance(data.get("checks"), list)):
        raise ValueError("补证代码未通过独立审查")
    pending = {row["id"]: row["values"] for row in results["evidence"]}
    for check in data["checks"]:
        if (not isinstance(check, dict) or check.get("ok") is not True
                or not isinstance(check.get("id"), str) or check["id"] not in pending
                or not isinstance(check.get("reason"), str) or not check["reason"].strip()
                or not isinstance(check.get("code_quote"), str) or len(check["code_quote"].strip()) < 6
                or check["code_quote"] not in code or not isinstance(check.get("output_key"), str)
                or check["output_key"] not in pending.pop(check["id"])):
            raise ValueError("补证审查条目、逐字代码或结果键无法核对")
    if pending:
        raise ValueError("补证审查遗漏要求")


def _original_review(run: Path, receipt: dict, best: dict, *,
                     current_review: tuple[str, dict] | None = None) -> str:
    from researchclaw.research_loop import protocol_check

    key = receipt.get("input_hash")
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("补证未绑定原始独立复核")
    base = f"research_loop/protocol_checks/{key}"
    check = _read(run, f"{base}/check.json")
    payload = _read(run, f"{base}/evidence.json")
    reply = {k: check.get(k) for k in ("verdict", "assessment", "checks")}
    if (check.get("verdict") != "revise" or payload.get("best") != best
            or {"addendum", "processing", "corrigendum"}.intersection(payload)
            or protocol_check.review_key(payload, receipt["model"]) != key
            or any(check.get(k) != receipt.get(k) for k in
                   ("input_hash", "reply_hash", "protocol_review_hash", "node", "results_sha256"))
            or check.get("protocol_review_hash") != payload["protocol_review"]["input_hash"]
            or fingerprint(reply) != check["reply_hash"] or protocol_check.validate(reply, payload)):
        raise ValueError("补证与原始独立复核不一致")
    # Only the authenticated original can tell us if the audit preceded the
    # review or was commissioned later. Never drop a disputed audit on mismatch.
    if current_review is not None:
        model, current = current_review
        if "diagnostic" not in payload:
            current = {k: v for k, v in current.items() if k != "diagnostic"}
        if protocol_check.review_key(current, model) != key:
            raise ValueError("补证材料对应的原始复核证据已变化")
    else:
        # A stop introduced after authorization still blocks publication and
        # standalone readers. Only a previously bound audit must match exactly.
        diagnostic = protocol_check._diagnostic_view(run, best)
        if "diagnostic" in payload and (
                diagnostic is None or fingerprint(diagnostic) != fingerprint(payload["diagnostic"])):
            raise ValueError("补证对应的原始诊断证据已变化")
    if set(receipt["requirements"]) != {r["id"] for r in check["checks"] if r["status"] == "revise"}:
        raise ValueError("补证要求必须逐项覆盖原始独立复核未通过项")
    return f"{base}/check.json"


def input_bindings(run: Path, receipt: dict, best: dict, node: dict,
                   review_file: str) -> tuple[dict, dict, dict]:
    if node["stage"] == 10:
        accepted, formal = "stage-10", "stage-12"
    elif node["stage"] == 13 and re.fullmatch(r"round-[1-9]\d*", node["action"]):
        n = int(node["action"].split("-")[1])
        accepted = formal = f"research_loop/rounds/round-{n:02d}"
    else:
        raise ValueError("补证未关联原始执行节点")
    code_file = f"{accepted}/execution_acceptance.json"
    data_file = f"{formal}/formal_data_receipts.json"
    code = _read(run, code_file)
    formal_data = _read(run, data_file)
    if (code.get("ok") is not True or formal_data.get("ok") is not True
            or code["node"] != best["node"] or formal_data["node"] != best["node"]
            or receipt["plan_hash"] != code["plan_hash"] or receipt["formal_code_hash"] != code["code_hash"]
            or formal_data["plan_hash"] != code["plan_hash"]
            or formal_data["data_manifest_hashes"] != code["data_manifest_hashes"]):
        raise ValueError("补证的计划、代码或正式数据回执不一致")
    required = [*METADATA, "prep/record.json", "experiment_tree/best.json", best["results_path"],
                code_file, f"{accepted}/method_acceptance.json", data_file, review_file]
    for name in ("stage-09/experiment_spec.json", "prep/workspace/prepare.py", "research_loop/charter.json"):
        if (run / name).exists():
            required.append(name)
    expected = {name: sha256_file(_internal(run, name)) for name in required}
    manifests = {}
    for root, sha in code["data_manifest_hashes"].items():
        path = Path(root) / "data_manifest.json"
        if not path.is_absolute() or path.is_symlink() or sha256_file(path) != sha:
            raise ValueError("补证引用的原始清单已变化")
        expected[str(path)] = sha
        manifests[str(path)] = sha
    return formal_data, manifests, expected


def _data(run: Path, best: dict, data: dict, formal: dict, manifests: dict) -> None:
    if (data.get("ok") is not True or data.get("node") != best["node"]
            or data.get("results_sha256") != best["results_sha256"]
            or not isinstance(data.get("files"), list)):
        raise ValueError("补证数据回执未通过")
    card = _read(run, "prep/dataset_card.json")
    original = {(r["path"], r["sha256"]) for r in formal["receipts"]}
    prepared = {row["path"]: row["sha256"] for row in card["files"]
                if (row["path"], row["sha256"]) in original}
    raw = {}
    for name in manifests:
        path = Path(name)
        if path.parent.resolve() == Path(card["root"]).resolve():
            continue
        manifest = _strict_result_object(path.read_bytes())
        root = Path(manifest.get("files_root") or path.parent).resolve()
        for entry in manifest["entries"]:
            if entry.get("path") and entry.get("sha256"):
                resolved = (root / entry["path"]).resolve()
                if resolved.is_relative_to(root):
                    raw[str(resolved)] = entry["sha256"]
    measurements = False
    for item in data["files"]:
        path, kind, sha = item["path"], item["kind"], item["sha256"]
        if kind == "results" and path == best["results_path"] and sha == best["results_sha256"]:
            measurements = True
        elif kind == "metadata" and path in METADATA and sha256_file(_internal(run, path)) == sha:
            continue
        elif kind == "manifest" and path in manifests and manifests[path] == sha:
            continue
        elif kind in ("raw", "prepared"):
            registered = raw if kind == "raw" else prepared
            if (path not in registered or registered[path] != sha or not Path(path).is_absolute()
                    or Path(path).is_symlink() or sha256_file(Path(path)) != sha):
                raise ValueError("补证数据文件未登记或不完整")
            measurements = True
        else:
            raise ValueError("补证引用了未核实的输入")
    if not measurements:
        raise ValueError("补证未实际读取原始结果或已登记数据")


def load_verified(run_dir: Path, best: dict | None, *,
                  current_review: tuple[str, dict] | None = None) -> dict | None:
    """Return evidence and immutable provenance only; absent receipts add no context."""
    node = (best or {}).get("node")
    if not isinstance(node, str) or not re.fullmatch(r"n\d+", node):
        return None
    base = f"research_loop/addendum/{node}"
    marker = run_dir / base / "receipt.json"
    if not marker.exists() and not marker.is_symlink():
        return None
    try:
        tree = ExperimentTree(run_dir, best["direction"])
        if not best.get("results_sha256") or tree.best() != best:
            raise ValueError("补证未绑定当前已验收的最佳节点")
        contents = {name: _internal(run_dir, f"{base}/{name}").read_bytes() for name in FILES}
        hashes = {name: hashlib.sha256(value).hexdigest() for name, value in contents.items()}
        receipt = _strict_result_object(contents["receipt.json"])
        if (receipt.get("ok") is not True or receipt.get("timed_out") is not False
                or type(receipt.get("returncode")) is not int or receipt["returncode"] != 0
                or any(receipt[k] != best[k] for k in ("node", "commit", "results_sha256"))
                or receipt["code_sha256"] != hashes["supplement.py"]
                or receipt["addendum_sha256"] != hashes["supplemental_results.json"]
                or receipt["data_receipts_sha256"] != hashes["data_receipts.json"]
                or receipt["review_sha256"] != hashes["review.json"]):
            raise ValueError("补证执行回执、脚本、结果或审查记录不一致")
        code = contents["supplement.py"].decode("utf-8")
        if len(contents["supplemental_results.json"]) > 512_000:
            raise ValueError("补证结果超过执行器允许的大小")
        results = _strict_result_object(contents["supplemental_results.json"])
        validate_results(results, receipt["requirements"], best["metric_key"])
        _review(_strict_result_object(contents["review.json"]), code, results)
        original = _original_review(run_dir, receipt, best, current_review=current_review)
        formal, manifests, expected = input_bindings(run_dir, receipt, best, tree.node(node), original)
        if receipt["inputs"] != expected:
            raise ValueError("补证输入与正式运行时的文件哈希不符")
        observed = _strict_result_object(contents["data_receipts.json"])
        _data(run_dir, best, observed, formal, manifests)
        return {"node": node, "results_sha256": best["results_sha256"], "input_hash": receipt["input_hash"],
                "requirements": receipt["requirements"], "evidence": results["evidence"], "code": code,
                "observed_reads": [{k: row[k] for k in ("kind", "path", "sha256")} for row in observed["files"]],
                "hashes": {f"{base}/{name}": value for name, value in hashes.items()}}
    except (OSError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError("补证回执或证据文件缺失、无效") from exc


def verified_diagnostic(run_dir: Path, best: dict | None) -> dict | None:
    """An independent diagnostic can forbid writing, but never certify a metric."""
    if not (run_dir / "research_loop" / "diagnostics").exists():
        return None
    from researchclaw.research_loop.diagnostic import load_verified as load_diagnostic

    report = load_diagnostic(run_dir, best)
    if report is not None and (report.get("ok") is not True or report.get("verdict") != "proceed"):
        raise ValueError("独立诊断未通过，不能继续写作")
    return report
