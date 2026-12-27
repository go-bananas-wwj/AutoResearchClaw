"""Project listing / status API routes."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api", tags=["projects"])

_TOTAL_STAGES = 23
_TOPIC_RE = re.compile(r"^#+\s*\*\*Topic\*\*[:：]\s*(.+?)\s*$", re.MULTILINE)
# brief.materialize() renders "## **Topic**" as a heading with the value on the
# next line; accept that shape too (otherwise the project list shows a blank name).
_TOPIC_SECTION_RE = re.compile(r"^#+\s*\*\*Topic\*\*\s*\n+(.+?)\s*$", re.MULTILINE)


def _read_topic(run_dir: Path) -> str:
    """从 stage-01/goal.md 解析论文题目（没有就回退空串，由前端回退 run_id）。"""
    goal = run_dir / "stage-01" / "goal.md"
    if goal.is_file():
        try:
            text = goal.read_text(encoding="utf-8", errors="replace")[:4000]
            m = _TOPIC_RE.search(text) or _TOPIC_SECTION_RE.search(text)
            if m:
                return m.group(1)
        except OSError:
            pass
    return ""


def _project_info(d: Path) -> dict[str, Any]:
    proj: dict[str, Any] = {"id": d.name, "path": str(d)}

    ckpt = d / "checkpoint.json"
    if ckpt.exists():
        try:
            with ckpt.open() as f:
                ckpt_data = json.load(f)
            proj["current_stage"] = ckpt_data.get("last_completed_stage")
            proj["stage_name"] = ckpt_data.get("last_completed_name", "")
            proj["status"] = ckpt_data.get("status", "unknown")
        except Exception:
            proj["status"] = "unknown"
    else:
        proj["status"] = "no_checkpoint"

    summary_file = d / 'pipeline_summary.json'
    if summary_file.is_file():
        try:
            summary = json.loads(summary_file.read_text())
            if summary.get('final_status'):
                proj['status'] = summary['final_status']
            if proj['status'] in ('failed', 'blocked', 'paused'):
                proj['current_stage'] = summary.get('final_stage', proj.get('current_stage'))
            failed = d / f"stage-{int(summary.get('final_stage', 0)):02d}" / 'decision.json'
            if failed.is_file() and proj['status'] == 'failed':
                proj['reason'] = json.loads(failed.read_text()).get('error', '')
        except (OSError, ValueError, TypeError):
            pass
    from researchclaw.server.routes.pipeline import _active_run
    from researchclaw.worker.jobs import ACTIVE_STATES, FINAL_STATES, read_job
    job = read_job(d)
    live = None
    if _active_run and _active_run.get('run_id') == d.name:
        live = {'status': _active_run['status'], 'reason': _active_run.get('reason') or _active_run.get('error', '')}
    elif job and job.get('state') in (*ACTIVE_STATES, *FINAL_STATES) and job.get('run_id', d.name) == d.name:
        # A failed worker can exit before replacing the previous attempt's summary.
        fallback = proj.get("reason", "") if proj.get("status") == job["state"] else ""
        live = {'status': job['state'], 'reason': job.get('reason') or fallback}
        proj['auto_resumes'] = job.get('auto_resumes', 0)
    elif (d / "job.json").exists():
        live = {"status":"interrupted", "reason":"项目任务记录不可用，请核对原始记录"}
    if live:
        proj['status'] = live['status']
        proj['reason'] = live['reason']
        if proj['status'] in ('running', 'stopping'):
            try:
                heartbeat = json.loads((d / 'heartbeat.json').read_text())
                proj['current_stage'] = heartbeat['last_stage']
                proj['stage_name'] = heartbeat.get('last_stage_name', '')
            except (OSError, ValueError, KeyError):
                proj['current_stage'] = (proj.get('current_stage') or 0) + 1

    if job and job.get("campaign_id") and job.get("paper_campaign"):
        from researchclaw.server.routes.ideation import _campaign_view
        campaign = _campaign_view(d.parent, job["campaign_id"])
        current = campaign.get("run_id") == d.name
        if current:
            proj.update(campaign_id=job["campaign_id"], campaign=campaign)
        # A redirected predecessor retains its own outcome. Completion of the
        # experiment process alone cannot establish a verified manuscript.
        if proj["status"] == "completed" and (not current or campaign["state"] != "completed"):
            if current and campaign["state"] in ACTIVE_STATES:
                proj.update(status=campaign["state"], reason="")
            else:
                proj.update(status="failed", reason=(campaign.get("reason") if current else "")
                            or "当前项目缺少已核验的委托交付记录")

    proj["topic"] = _read_topic(d)
    # Confirmed ideation projects enter at experiment design; stages 1–8
    # belong to the preceding literature/idea session, not unfinished work.
    origin_file = d / "ideation_origin.json"
    if origin_file.is_file():
        try:
            origin = json.loads(origin_file.read_text())
            if isinstance(origin, dict) and origin.get("key"):
                proj["research_entry_stage"] = 9
        except (OSError, ValueError):
            pass

    # 门控等待状态（读 hitl/waiting.json，项目卡片要亮"等门控"徽章）
    waiting_file = d / "hitl" / "waiting.json"
    proj["waiting"] = False
    if waiting_file.is_file():
        try:
            w = json.loads(waiting_file.read_text(encoding="utf-8"))
            proj["waiting"] = True
            proj["waiting_stage"] = w.get("stage")
            proj["waiting_stage_name"] = w.get("stage_name", "")
        except json.JSONDecodeError:
            pass

    # 论文状态（deliverables 下的中文/英文版）
    deliverables = d / "deliverables"
    proj["has_paper_zh"] = (deliverables / "paper.tex").is_file()
    proj["has_paper_en"] = (deliverables / "paper_en.tex").is_file()

    # 排序/显示用：目录最后修改时间
    try:
        proj["updated_at"] = d.stat().st_mtime
    except OSError:
        proj["updated_at"] = 0
    return proj


@router.get("/projects")
async def list_projects() -> dict[str, Any]:
    """列出全部项目（artifacts/rc-*），一个项目对应一篇论文。

    返回字段：id / topic / status / current_stage / stage_name /
    waiting(+waiting_stage) / has_paper_zh / has_paper_en / updated_at。
    """
    artifacts = Path("artifacts")
    projects: list[dict[str, Any]] = []
    if artifacts.exists():
        for d in sorted(artifacts.iterdir(), reverse=True):
            if d.is_dir() and d.name.startswith("rc-"):
                projects.append(_project_info(d))
    return {"projects": projects, "total_stages": _TOTAL_STAGES}
