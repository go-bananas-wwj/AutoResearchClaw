"""Local, deterministic receipts for both delivered and halted campaigns."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline.activity import clean
from researchclaw.research_loop.common import read_json
from researchclaw.worker import jobs


def _object(path):
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 缺失或损坏")
    return data


def _proof(root: Path, path: Path) -> str:
    if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{path.name} 证据路径无效")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stop_receipt(root: Path) -> dict:
    from researchclaw.pipeline.experiment_tree import result_path
    marker = _object(root / "scientific_stop.json")
    node = marker.get("node")
    if not isinstance(node, str) or not re.fullmatch("n[0-9]+", node):
        raise ValueError("停止回执缺少有效正式节点")
    source = marker.get("source", "results.json")
    if source not in ("results.json", "outputs/results.json") and not (
            re.fullmatch("[a-f0-9]{64}", str(marker.get("results_sha256")))
            and source == "refusal-" + marker["results_sha256"] + ".json"):
        raise ValueError("停止回执中的结果路径无效")
    raw = result_path(root, node).parent / source
    if raw.parent.is_symlink():
        raise ValueError("停止证据目录无效")
    if _proof(root, raw) != marker.get("results_sha256"):
        raise ValueError("停止回执与本轮结果不符")
    return {"node":node, "reason":clean(str(marker.get("reason","")),600),
            "results_sha256":marker["results_sha256"]}


def _project(root: Path, owner: str, terminal: str) -> dict:
    if root.is_symlink() or not re.fullmatch(r"rc-\d{8}-\d{6}-[a-f0-9]+", root.name):
        raise ValueError("项目路径无效")
    job = jobs.read_job(root)
    if (not job or job.get("campaign_id") != owner or not job.get("paper_campaign")
            or not job.get("auto_approve") or job.get("run_id") != root.name):
        raise ValueError("项目未绑定到本次委托")
    checkpoint = jobs.next_stage_from_checkpoint(root, first=job.get("from_stage") or 1, last=job.get("to_stage"))
    summary = read_json(root / "pipeline_summary.json", {})
    if not isinstance(summary, dict):
        raise ValueError("流水线摘要格式无效")
    proof = {"run_id":root.name, "state":job.get("state"), "stage":summary.get("final_stage"),
             "last_completed_stage":checkpoint-1 if checkpoint else None,
             "reason":"" if job.get("state") == "completed" else clean(str(job.get("reason") or ""),600),
             "technical_repairs":len(job.get("campaign_repairs") or []),
             "auto_resumes":job.get("auto_resumes",0)}
    files = ("ideation_origin.json","research_brief.json","stage-09/data_plan.json","stage-09/exp_plan.yaml",
             "prep/dataset_card.json","experiment_tree/best.json","scientific_stop.json","research_loop/state.json",
             "research_loop/response/review.json","research_loop/response/after.json","stage-16/protocol_check.json",
             "stage-16/paper_status.json","stage-23/decision.json","pipeline_summary.json","checkpoint.json")
    proof["evidence"] = {name:_proof(root,root/name) for name in files if (root/name).exists()}
    if (root / "formal_recovery_hold.json").is_file():
        hold = _object(root / "formal_recovery_hold.json")
        proof["evidence"]["formal_recovery_hold.json"] = _proof(root, root / "formal_recovery_hold.json")
        if "report_sha256" in hold:
            key = hold["report_sha256"]
            if (not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key)
                    or _proof(root, root / "formal_holds" / (key + ".json")) != key):
                raise ValueError("未决停止报告与保留记录不符")
            proof["evidence"][f"formal_holds/{key}.json"] = key
        if terminal == "completed":
            raise ValueError("正式实验凭据待核对，不能确认交付")
    if (root / "validation_reviews").exists():
        from researchclaw.pipeline.validation_review import records
        checks = records(root)
        if checks:
            proof["validation_reviews"] = [{"decision_hash": row["decision_hash"], "action": row["decision"]["action"]}
                                            for row in checks]
            if terminal == "completed" and any(row["decision"]["action"] != "repair" for row in checks):
                raise ValueError("试跑准入停止仍然有效，不能确认交付")
    if terminal == "completed":
        if (job.get("state") != "completed" or summary.get("final_stage") != 23
                or summary.get("final_status") != "done" or summary.get("stages_failed") != 0):
            raise ValueError("项目状态和最后阶段不一致")
        from researchclaw.pipeline.stage_impls._loop_publication import verify_delivery
        proof["delivery"] = verify_delivery(root)
    elif terminal == "scientific_stop":
        proof["stop"] = _stop_receipt(root)
    if jobs.read_job(root) != job:
        raise ValueError("项目状态已变化")
    return proof


def collect(directory: Path, terminal: str) -> dict:
    """Describe an observed outcome without turning a stopped experiment into a paper."""
    from researchclaw.worker.campaign_supervisor import _verified
    record = _verified(directory)
    watch_file = directory / "watch.json"
    watch = _object(watch_file) if watch_file.exists() else {}
    rid = watch.get("run_id") or record.get("run_id")
    raw = {"version":1, "campaign_id":directory.name, "authorization_hash":record["authorization_hash"],
           "session_id":record["session_id"], "state":terminal, "phase":record.get("phase"),
           "redesigns":len(watch.get("redesigns",[])), "venue":record["request"].get("venue")}
    if rid:
        if not isinstance(rid,str) or Path(rid).name != rid:
            raise ValueError("项目编号无效")
        raw["project"] = _project(directory.parent.parent / rid, directory.name, terminal)
    elif terminal in ("completed","scientific_stop"):
        raise ValueError("委托没有正式项目，无法确认终态")
    else:
        source = directory.parent.parent / "ideation" / record["session_id"] / "session.json"
        if source.exists():
            survey = _object(source)
            if survey.get("campaign_id") != directory.name:
                raise ValueError("会话不是本次委托的调研")
            raw["survey"] = {k:survey.get(k) for k in ("phase","revision","status")}
            raw["survey"]["blocker"] = (survey.get("blocker") or {}).get("code")
    return raw


def verify(directory: Path) -> dict:
    from researchclaw.worker.campaign_supervisor import _verified
    job = _verified(directory)
    saved = _object(directory / "outcome.json")
    if job.get("outcome_hash") != fingerprint(saved) or saved != collect(directory, job["state"]):
        raise ValueError("当期证据与委托结束时的核验记录不符")
    return saved
