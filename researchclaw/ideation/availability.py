"""Read-only inventory of earlier processing requests in the same campaign."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone

from researchclaw.data_acquisition import sources
from researchclaw.research_loop.common import read_json
from researchclaw.worker.jobs import read_job


def inventory(service, data):
    seen, records, remote = set(), [], None
    parent = data.get("parent_campaign")
    while parent and parent.get("run_id") not in seen:
        rid = parent.get("run_id", "")
        if not re.fullmatch(r"rc-\d{8}-\d{6}-[0-9a-f]+", rid):
            break
        seen.add(rid)
        previous = service.snapshot(parent["session_id"])
        if previous.get("run_id") != rid or previous["direction"] != data["direction"]:
            break
        root = service.store.root.parent / rid
        if not (read_job(root) or {}).get("paper_campaign"):
            break
        plan = read_json(root / "stage-09/data_plan.json", {})
        parent = previous.get("parent_campaign")
        targets = {t["id"]: t for t in plan.get("targets", [])}
        for acq in plan.get("acquisitions", []):
            target = targets.get(acq.get("target"))
            if not target or acq.get("tool") != sources.AsfInsarBurst.name:
                continue
            paper = next((p for p in data["papers"] if p.get("selected") and p.get("overview")
                          and p["paper_id"] == target["reference"]["paper_id"]), None)
            if not paper or not service._summary_material(data, paper):
                continue
            record = {"tool": acq["tool"], "target": target, "params": acq["params"], "origin": rid}
            records.append(record)
            try:
                if remote is None:
                    remote = {}
                    for job in sources.Hyp3(sources.earthdata_token()).all_jobs():
                        args = job["job_parameters"]
                        key = (args.get("looks", "20x4"), *args["granules"])
                        if sources.product_expired(job):
                            remote.setdefault(key, "expired")
                        elif remote.get(key) != "SUCCEEDED":
                            remote[key] = job["status_code"]
                params = acq["params"]
                estimates = sources.REGISTRY[acq["tool"]].estimate(params, target)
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
            "boundary": "服务状态只说明产品是否处理完成，不能当作质量、独立真值、可下载性或实验效果的证据。"}


CONSTRAINT = """
本轮经用户授权以论文为目标重新构思。以 availability 所列真实观测能力为硬约束，优先利用已处理产品。
上一轮缺乏真值的命题不能换一个算法重新提出。诊断材料给出的原始问题只作背景，可以在委托的研究方向内
选择一个更小的测量、方法可靠性或失败机制问题。仅提出终点可直接观测、留出样本可检验的独立问题。
每个任务须写清从哪些可观测量得到检验量、哪些观测留出、什么零假设能被否定、结论不能外推到哪里。
若需要原材料无法取得的外部标签或真正运动方向，换一个有真实可观测终点的科学问题，不要把代理称为真值。
不要证明代数恒等式、制造同源循环检验、把相关像素当独立样本或编造外部证据。必须与已读文献有具体差异。
"""
