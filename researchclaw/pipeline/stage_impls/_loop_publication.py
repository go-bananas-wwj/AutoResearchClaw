"""Stage the reviewed v2 manuscript, verify that snapshot, then publish it."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import Any

from researchclaw.pipeline._helpers import StageResult
from researchclaw.pipeline.execution_contract import digest
from researchclaw.pipeline.stages import Stage, StageStatus
from researchclaw.research_loop.common import read_json, state, write_json

_MANUSCRIPTS = ("paper.tex", "paper_zh.tex", "paper.pdf", "paper_zh.pdf", "references.bib")
_REPORTS = ("verification_report.json", "claim_check.json", "references_verified.bib")


def reviewed_status(run_dir: Path) -> dict[str, Any]:
    """Never treat a skipped legacy stage as evidence of a successful review."""
    from researchclaw.research_loop.paper import validate_paper_status

    status = read_json(run_dir / "stage-16" / "paper_status.json")
    decision = read_json(run_dir / "stage-16" / "decision.json")
    if (state(run_dir).get("status") != "write" or not isinstance(status, dict) or status.get("ok") is not True
            or not isinstance(decision, dict) or decision.get("status") != StageStatus.DONE.value):
        raise ValueError("缺少本轮写作决策或阶段 16 的通过记录")
    problems = validate_paper_status(status)
    if problems:
        raise ValueError("阶段 16 审稿未通过：" + "；".join(problems))
    if status != read_json(run_dir / "research_loop" / "paper" / "status.json"):
        raise ValueError("阶段 16 的通过记录与当前稿件不一致")
    return status


def _sha(path: Path) -> str:
    if not path.is_file() or path.is_symlink() or not path.stat().st_size:
        raise ValueError(f"缺少有效文件 {path.name}")
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _execution_binding(run_dir: Path) -> str | None:
    """Bind delivery to the actual admitted ancestors. Read the source receipts again on verification."""
    import re
    import yaml
    from researchclaw.pipeline.execution_contract import verify_accepted_code, digest as content_hash
    from researchclaw.pipeline.experiment_tree import ExperimentTree, GATES
    from researchclaw.pipeline.result_checks import VERSION
    from researchclaw.worker import review_state

    source = run_dir / "stage-09"
    path = source / "exp_plan.yaml"
    try:
        plan = yaml.safe_load(path.read_text()) if path.is_file() else None
    except yaml.YAMLError as exc:
        raise ValueError("交付所依据的实施计划无法解析") from exc
    proposal = read_json(source / "data_plan.json", {})
    first = read_json(run_dir / "stage-10/execution_acceptance.json", {})
    registered = (isinstance(plan, dict) and plan.get("result_contract")
                  or isinstance(proposal, dict) and proposal.get("review_scope") == "acquisition_v3"
                  or isinstance(first, dict) and "validation_hashes" in first)
    if not registered:
        return None
    if (not isinstance(plan, dict) or plan.get("result_contract") != VERSION
            or review_state.disposition(run_dir, 23)):
        raise ValueError("存在未核实的准入记录或缺少冻结的结果契约")
    best = read_json(run_dir / "experiment_tree/best.json", {})
    tree = ExperimentTree(run_dir, best.get("direction"))
    if not best or tree.best() != best:
        raise ValueError("正式结果不完整或已触发停止，不能交付")
    current = best["node"]
    chain = {}
    while current:
        row = tree.node(current)
        if (not row or current in chain or not tree.eligible_result(row)
                or not all(row["gates"].get(k, {}).get("ok") is True for k in GATES)):
            raise ValueError("正式实验来源链不完整")
        if row["stage"] == 10:
            accepted, measured = run_dir / "stage-10", run_dir / "stage-12"
        elif row["stage"] == 13 and re.fullmatch(r"round-[1-9]\d*", row["action"]):
            n = int(row["action"].split("-")[1])
            accepted = measured = run_dir / "research_loop" / "rounds" / f"round-{n:02d}"
        else:
            raise ValueError("无法定位正式实验的验收记录")
        execution = read_json(accepted / "execution_acceptance.json", {})
        method = read_json(accepted / "method_acceptance.json", {})
        data = read_json(measured / "formal_data_receipts.json", {})
        if (not all(isinstance(r, dict) and r.get("ok") is True and r.get("plan_hash") == content_hash(plan)
                    for r in (execution, method, data))
                or execution.get("node") != current or data.get("node") != current
                or method.get("code_hash") != execution.get("code_hash")
                or method.get("source_hash") != execution.get("source_hash")
                or data.get("data_manifest_hashes") != execution.get("data_manifest_hashes")
                or verify_accepted_code(accepted / "experiment", run_dir) != plan):
            raise ValueError("正式结果缺少相符的代码、试跑或数据证据")
        chain[current] = content_hash([row["commit"], row["results_sha256"], execution, method, data])
        current = row.get("parent")
    if not isinstance(first, dict) or first.get("node") not in chain:
        raise ValueError("最佳结果与起始批准的实验不相连")
    return content_hash([best, chain])


def _manifest(run_dir: Path) -> dict[str, Any]:
    root = run_dir / "stage-22"
    files = {name: _sha(root / name) for name in _MANUSCRIPTS}
    for folder in ("figures", "sections", "sections_zh"):
        for path in sorted((root / folder).rglob("*")):
            if path.is_file():
                files[path.relative_to(root).as_posix()] = _sha(path)
    binding = _execution_binding(run_dir)
    return {"paper_status_sha256": digest(reviewed_status(run_dir)), "files": files,
            **({"execution_sha256": binding} if binding else {})}


def stage_reviewed(run_dir: Path, stage_dir: Path) -> StageResult:
    from researchclaw.research_loop.paper import export_paper

    reviewed_status(run_dir)
    files = export_paper(run_dir, stage_dir, publish=False)
    write_json(stage_dir / "paper_manifest.json", _manifest(run_dir))
    artifacts = (*files, "paper_manifest.json")
    if any((stage_dir / "figures").glob("*")):
        artifacts += ("figures/",)
    return StageResult(stage=Stage.EXPORT_PUBLISH, status=StageStatus.DONE, artifacts=artifacts,
                       evidence_refs=tuple(f"stage-22/{name}" for name in artifacts))


def validate_export(run_dir: Path) -> dict[str, Any]:
    """Bind stage 23 to the exact inline TeX, PDFs, figures and reviewed sources."""
    from researchclaw.research_loop.paper import validate_paper_artifacts

    decision = read_json(run_dir / "stage-22" / "decision.json")
    if not isinstance(decision, dict) or decision.get("status") != StageStatus.DONE.value:
        raise ValueError("阶段 22 导出尚未通过")
    problems = validate_paper_artifacts(run_dir)
    if problems:
        raise ValueError("审稿后材料发生变化：" + "；".join(problems))
    current = _manifest(run_dir)
    if current != read_json(run_dir / "stage-22" / "paper_manifest.json"):
        raise ValueError("阶段 22 导出文件发生变化，请重新导出并核验")
    return current


def verify_export(run_dir: Path, config: Any, report: Any, low_relevance: set[str],
                  manifest: dict[str, Any]) -> StageResult:
    """Check both inline manuscripts against verified citations only.

    The legacy Markdown path can annotate or remove a citation. These PDFs
    have already been compiled and reviewed, so any mismatch must be reported
    without revising the text or silently restoring unverified entries.
    """
    from researchclaw.literature.verify import VerifyStatus, parse_bibtex_entries
    from researchclaw.writing.ledger import build_ledger, check_claims

    source = run_dir / "stage-22"
    stage = run_dir / "stage-23"
    if _manifest(run_dir) != manifest:
        raise ValueError("引用核验期间导出稿发生变化")
    bib = (source / "references.bib").read_text(encoding="utf-8")
    entries = parse_bibtex_entries(bib)
    keys = {e["key"] for e in entries}
    verified = {r.cite_key for r in report.results if r.status == VerifyStatus.VERIFIED} - low_relevance
    problems: list[str] = []
    if not entries or len(keys) != len(entries):
        problems.append("参考文献为空、无法读取或存在重复键")
    if (verified != keys or report.verified != len(entries) or report.total != len(entries)
            or len(report.results) != len(entries)):
        problems.append("未通过引用核验：" + "、".join(sorted(keys - verified)) +
                        f"（疑似 {report.suspicious}，虚构 {report.hallucinated}，跳过 {report.skipped}，"
                        f"相关性不足 {len(low_relevance)}）")

    ledger = build_ledger(run_dir, data_roots=tuple(config.experiment.execution_check.data_roots))
    # build_ledger imports stage-22/references.bib. That file is input to
    # verification, and must never itself authorize a citation.
    ledger["entries"] = [e for e in ledger["entries"] if e.get("kind") != "literature"]
    ledger["entries"].extend({**e, "kind": "literature", "source": "stage-22/references.bib"}
                             for e in entries if e["key"] in verified)
    ledger["hash"] = digest(ledger["entries"])
    if not ledger.get("best") or not any(e.get("kind") == "result" and
                                         str(e.get("file", "")).startswith(".formal_runs/")
                                         for e in ledger["entries"]):
        problems.append("缺少当前最佳节点的正式结果证据")
    write_json(stage / "evidence_ledger.json", ledger)
    claims = check_claims((source / "paper.tex").read_text(encoding="utf-8"), ledger)
    zh = check_claims((source / "paper_zh.tex").read_text(encoding="utf-8"), ledger)
    if not claims["citations_checked"] or not zh["citations_checked"]:
        problems.append("稿件缺少可核验的正文引用")
    if claims["unsupported"] or zh["unsupported"]:
        problems.append(f"主张校验未通过，英文 {len(claims['unsupported'])} 条，中文 {len(zh['unsupported'])} 条")
    claims.update(translation=zh, paper_manifest_sha256=digest(manifest))
    write_json(stage / "claim_check.json", claims)
    verification = {**report.to_dict(), "ok": not problems, "problems": problems,
                    "paper_manifest_sha256": digest(manifest), "low_relevance": sorted(low_relevance)}
    if report.skipped == report.total:
        verification["summary"]["integrity_score"] = None  # No verified denominator.
    write_json(stage / "verification_report.json", verification)
    artifacts = ["verification_report.json", "claim_check.json", "evidence_ledger.json"]
    if not problems:
        (stage / "references_verified.bib").write_text(bib, encoding="utf-8")
        artifacts.append("references_verified.bib")
    else:
        (stage / "references_verified.bib").unlink(missing_ok=True)
    return StageResult(stage=Stage.CITATION_VERIFY, status=StageStatus.FAILED if problems else StageStatus.DONE,
                       artifacts=tuple(artifacts), evidence_refs=tuple(f"stage-23/{name}" for name in artifacts),
                       error="；".join(problems) or None)


def _verified_manifest(run_dir: Path) -> dict:
    stage = run_dir / "stage-23"
    manifest = validate_export(run_dir)
    report = read_json(stage / "verification_report.json", {})
    claims = read_json(stage / "claim_check.json", {})
    if (not isinstance(report, dict) or not isinstance(claims, dict) or report.get("ok") is not True
            or report.get("paper_manifest_sha256") != digest(manifest)
            or claims.get("paper_manifest_sha256") != digest(manifest) or claims.get("unsupported") != []
            or not isinstance(claims.get("translation"),dict) or claims["translation"].get("unsupported") != []
            or not claims.get("citations_checked") or not claims["translation"].get("citations_checked")
            or _sha(stage / "references_verified.bib") != manifest["files"]["references.bib"]):
        raise ValueError("阶段 23 核验记录与待交付文件不一致")
    return manifest


def verify_delivery(run_dir: Path) -> dict:
    """Recheck the actual delivered files. Never publish, repair or ask a model for a new review."""
    from researchclaw.pipeline.result_checks import scientific_stop
    from researchclaw.worker import jobs
    if scientific_stop(run_dir) or jobs.next_stage_from_checkpoint(run_dir) != int(Stage.CITATION_VERIFY) + 1:
        raise ValueError("缺少阶段 23 的完成记录或存在科学停止")
    stage = run_dir / "stage-23"
    decision = read_json(stage / "decision.json")
    if not isinstance(decision, dict) or decision.get("status") != StageStatus.DONE.value:
        raise ValueError("引用与主张核验未完成")
    manifest = _verified_manifest(run_dir)
    expected = {**manifest["files"], "paper_en.tex":manifest["files"]["paper.tex"],
                "paper_manifest.json": _sha(run_dir / "stage-22/paper_manifest.json"),
                **{name:_sha(stage / name) for name in _REPORTS}}
    dest = run_dir / "deliverables"
    if dest.is_symlink() or not dest.is_dir():
        raise ValueError("交付目录不存在或路径无效")
    for name, value in expected.items():
        path = dest / name
        if not path.resolve().is_relative_to(dest.resolve()) or _sha(path) != value:
            raise ValueError(f"交付文件与审核版本不符：{name}")
    report = reviewed_status(run_dir)["review"]
    return {"manifest_sha256":digest(manifest), "files":expected,
            "review":report["recommendation"], "open_minor_comments":len(report["issues"])}


def publish_verified(run_dir: Path) -> None:
    """Publish the verified snapshot only, following any human approval."""
    source = run_dir / "stage-22"
    stage = run_dir / "stage-23"
    manifest = _verified_manifest(run_dir)

    dest = run_dir / "deliverables"
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=run_dir) as tmp:
        ready = Path(tmp) / "deliverables"
        for name, expected in manifest["files"].items():
            target = ready / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, target)
            if _sha(target) != expected:
                raise ValueError(f"交付期间文件发生变化：{name}")
        shutil.copy2(ready / "paper.tex", ready / "paper_en.tex")
        for name in _REPORTS:
            shutil.copy2(stage / name, ready / name)
        shutil.copy2(source / "paper_manifest.json", ready / "paper_manifest.json")
        # Normal resumes archive the previous delivery. Preserve any earlier
        # package when a direct stage retry has not archived it.
        if dest.exists():
            history = run_dir / "recovery_history" / Path(tmp).name.lstrip(".")
            history.mkdir(parents=True)
            dest.rename(history / "deliverables")
        ready.rename(dest)
