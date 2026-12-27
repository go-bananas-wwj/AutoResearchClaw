"""Read-only inventory of earlier processing requests in the same campaign."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone

from researchclaw.data_acquisition import planner, public_file, sources
from researchclaw.research_loop.common import read_json
from researchclaw.worker.jobs import read_job


def public_link_index(service, data) -> dict:
    """Expose the same unprobed, full-paper leads before a delegated choice as at stage 9."""
    links = []
    for paper in data.get("papers", []):
        if paper.get("selected") is not True or not paper.get("asset_document_hash"):
            continue
        pid = paper.get("paper_id")
        root = service.store.directory(data["session_id"]).resolve()
        text = planner.verified_archive_text(root, pid, paper["asset_document_hash"])
        if not text or not service._summary_material(data, paper):
            continue
        lead = public_file.link_evidence(pid, text, public_file.prompt_text(text))
        if lead:
            links.append(lead)
    return public_file.link_index(links)


def inventory(service, data):
    seen, records, remote = set(), [], None
    parent = data.get("parent_campaign")
    while parent and parent.get("run_id") not in seen:
        rid = parent.get("run_id", "")
        if not re.fullmatch(r"rc-\d{8}-\d{6}-[0-9a-f]+", rid):
            break
        seen.add(rid)
        prior_session = service.snapshot(parent["session_id"])
        if prior_session.get("run_id") != rid or prior_session["direction"] != data["direction"]:
            break
        root = service.store.root.parent / rid
        if not (read_job(root) or {}).get("paper_campaign"):
            break
        plan = read_json(root / "stage-09/data_plan.json", {})
        parent = prior_session.get("parent_campaign")
        targets = {t["id"]: t for t in plan.get("targets", [])}
        for index, acq in enumerate(plan.get("acquisitions", [])):
            target = targets.get(acq.get("target"))
            tool = sources.REGISTRY.get(acq.get("tool"))
            if not target or not tool:
                continue
            paper = next((p for p in data["papers"] if p.get("selected") and p.get("overview")
                          and p["paper_id"] == target["reference"]["paper_id"]), None)
            material = service._summary_material(data, paper) if paper else None
            if not material:
                continue
            params = acq.get("params") or {}
            receipt = plan.get("estimates", {}).get(str(index), {})
            published = planner.requires_fulltext(tool)
            if published:
                # Never probe or expose a previous link merely because its paper ID survived.
                try:
                    text = "\n\n".join(p["location"] + "\n" + p["text"] for p in material["pages"])
                    source_hash = planner._published_source(target, params, text,tool)
                    if source_hash != receipt.get("source_text_sha256"):
                        continue
                    previous = planner._load_selection(root,acq,target,receipt,source_hash=source_hash)
                except (KeyError, ValueError, TypeError, OSError):
                    continue
            record = {"tool": acq["tool"], "target": target, "params": params, "origin": rid}
            records.append(record)
            try:
                if acq["tool"] != sources.AsfInsarBurst.name:
                    estimate = tool.estimate(params, target)
                    record["catalogue"] = {k: estimate[k] for k in
                                           ("items", "collection", "asset", "bytes", "gb") if k in estimate}
                    if published:
                        record["catalogue"]["version"] = (
                            "changed" if estimate.get("assets") != previous.get("assets")
                            or estimate.get("license") != previous.get("license")
                            or estimate.get("etag") != previous.get("etag")
                            or estimate["bytes"] != previous.get("bytes")
                            else "matching_catalogue" if estimate.get("assets")
                            else "matching_etag" if estimate.get("etag") else "unverified")
                    continue
                if remote is None:
                    remote = {}
                    for job in sources.Hyp3(sources.earthdata_token()).all_jobs():
                        args = job["job_parameters"]
                        key = (args.get("looks", "20x4"), *args["granules"])
                        if sources.product_expired(job):
                            remote.setdefault(key, "expired")
                        elif remote.get(key) != "SUCCEEDED":
                            remote[key] = job["status_code"]
                estimates = tool.estimate(params, target)
                record["groups"] = {}
                for group, row in estimates["bursts"].items():
                    states = Counter(remote.get((estimates["looks"], *p), "not_listed")
                                     for p in row["granule_pairs"])
                    record["groups"][group] = {"scenes": row["scenes"], "pairs": row["pairs"],
                                                "remote_status": dict(states)}
            except Exception as exc:
                record["unavailable"] = type(exc).__name__
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "records": records,
            "tools": {k: tool.describe for k, tool in sources.REGISTRY.items()},
            "boundary": "目录和文件元数据仅供选择工具，服务状态只说明处理进度。均不能证明内容质量、独立真值、可下载性或实验效果。"}


CONSTRAINT = """
本轮经用户授权以论文为目标重新构思。以 availability.tools 所列能力为约束，按问题选择合适工具。
availability.records 仅记录以往请求的可用性线索，不限制当前研究对象、数据类型和可用工具，不可当成已批准的新数据。
先核对上一轮实际受阻的原因。若缺乏必要真值，不能换一个算法重新提出原命题。诊断材料仅作背景。
在委托的研究方向内提出终点可直接观测、留出样本可检验的独立问题。
每个任务须写清从哪些可观测量得到检验量、哪些观测留出、什么零假设能被否定、结论不能外推到哪里。
若需要原材料无法取得的外部标签，换一个有真实可观测终点的科学问题，不要把代理称为真值。
不要证明代数恒等式、制造同源循环检验、把相关观测当独立样本或编造外部证据。必须与已读文献有具体差异。
"""
