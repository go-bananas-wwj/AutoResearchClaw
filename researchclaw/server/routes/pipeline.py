"""Pipeline control API routes."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from researchclaw.worker.execution import config_overrides

logger = logging.getLogger(__name__)

import re as _re
_RUN_ID_RE = _re.compile(r"^rc-\d{8}-\d{6}-[a-f0-9]+$")


def _validated_run_dir(run_id: str) -> Path:
    """Validate run_id format and return the run directory path."""
    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(status_code=400, detail=f"Invalid run_id format: {run_id}")
    run_dir = Path("artifacts") / run_id
    # Ensure resolved path is under artifacts/
    if not run_dir.resolve().is_relative_to(Path("artifacts").resolve()):
        raise HTTPException(status_code=400, detail=f"Invalid run_id: {run_id}")
    return run_dir

router = APIRouter(prefix="/api", tags=["pipeline"])


class PipelineStartRequest(BaseModel):
    """Request body for starting a pipeline run."""

    topic: str | None = None
    config_overrides: dict[str, Any] | None = None
    auto_approve: bool = False
    # 研究任务书（Chat 多轮确认产物）：先物化为 stage 产物，再从中间阶段启动
    brief: dict[str, Any] | None = None
    # 显式指定起始阶段（Stage 名或编号），优先级高于 brief 的建议值
    from_stage: str | None = None
    idempotency_key: str | None = None
    resume_run_id: str | None = None
    write_from_results: bool = False


class _ConfirmedHandoff(PipelineStartRequest):
    """Constructed only by confirm_session after checking and exporting the evidence.

    FastAPI always parses a public request as PipelineStartRequest. No JSON
    field can opt a caller into this internal submission path.
    """


def _parse_from_stage(raw: str) -> "Any":
    """把 'CODE_GENERATION' / 'code_generation' / '10' / 'stage-10' 解析为 Stage。"""
    from researchclaw.pipeline.stages import Stage

    s = raw.strip()
    if not s:
        raise HTTPException(status_code=400, detail="from_stage 不能为空")
    m = _re.match(r"^(?:stage-?)?(\d{1,2})$", s, _re.IGNORECASE)
    if m:
        try:
            return Stage(int(m.group(1)))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"非法阶段编号: {raw}") from None
    try:
        return Stage[s.upper()]
    except KeyError:
        raise HTTPException(status_code=400, detail=f"未知阶段名: {raw}") from None


class PipelineStartResponse(BaseModel):
    """Response after starting a pipeline."""

    run_id: str
    status: str
    output_dir: str


# In-memory tracking of the active run (single-tenant MVP)
_active_run: dict[str, Any] | None = None
_run_task: asyncio.Task[Any] | None = None
_run_lock = asyncio.Lock()
_run_cancel_event: threading.Event | None = None


def _get_app_state() -> dict[str, Any]:
    """Get shared application state (set by app.py)."""
    from researchclaw.server.app import _app_state
    return _app_state


def _archive_resume_outputs(run_dir: Path, from_stage: Any) -> Path:
    """Preserve previous evidence while isolating the next execution attempt."""
    from researchclaw.worker.jobs import archive_resume_outputs

    return archive_resume_outputs(run_dir, int(from_stage))


def _worker_mode(config: Any) -> bool:
    return getattr(config.server, "executor", "inprocess") == "worker"


@asynccontextmanager
async def _start_lock(req: PipelineStartRequest):
    """Serialize the worker's origin lookup and queue commit across Web and CLI."""
    async with _run_lock:
        if not req.idempotency_key or not _worker_mode(_get_app_state()["config"]):
            yield
            return
        import fcntl

        root = Path("artifacts")
        root.mkdir(exist_ok=True)
        with (root / ".handoff.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _resolve_handoff(req: PipelineStartRequest, state: dict[str, Any]) -> tuple[str | None, PipelineStartResponse | None]:
    """Only a confirmed card may create or recover a task. A key can look one up."""
    from researchclaw.research_loop.common import read_json
    from researchclaw.worker import jobs

    key = req.idempotency_key
    assert key
    confirmed = isinstance(req, _ConfirmedHandoff)
    if not confirmed and any((req.topic is not None, req.brief is not None, req.config_overrides is not None,
                              req.from_stage is not None, req.auto_approve, req.write_from_results)):
        raise HTTPException(409, "调研编号仅可用于查询已有项目，请从调研会话确认创新点")
    # A dashboard restart may have turned an unfinished handoff into an
    # interrupted session. Its reserved card still owns this revision.
    prefix = key.rsplit(":", 1)[0] + ":"
    matches = []
    for origin in Path("artifacts").glob("rc-*/ideation_origin.json"):
        record = read_json(origin)
        if not isinstance(record, dict) or not str(record.get("key", "")).startswith(prefix):
            continue
        if record["key"] != key:
            if confirmed:
                raise HTTPException(409, "本版调研已交接其他创新点，不能重复入队")
            continue
        matches.append((origin, record))
    if not matches:
        if not confirmed:
            raise HTTPException(409, "未找到已交接项目，请从调研会话确认创新点")
        return None, None
    if len(matches) != 1:
        raise HTTPException(409, "同一调研交接关联了多个项目，拒绝重复入队")
    origin, record = matches[0]
    root = _validated_run_dir(origin.parent.name)
    if root.is_symlink() or origin.is_symlink() or (root / jobs.JOB_FILE).is_symlink():
        raise HTTPException(409, "调研项目或交接记录无效")
    if confirmed and "request_hash" in record and record["request_hash"] != _handoff_hash(req, state):
        raise HTTPException(409, "交接任务书或授权已变化，拒绝复用原项目")
    job = jobs.read_job(root)
    if job:
        if (job.get("run_id") != root.name or job.get("idempotency_key") not in (None, req.idempotency_key)
                or job.get("state") not in (*jobs.ACTIVE_STATES, *jobs.FINAL_STATES)):
            raise HTTPException(409, "调研来源与已有任务不一致")
        if confirmed and (bool(job.get("paper_campaign")) != bool(state.get("delegated_choice"))
                          or job.get("campaign_id") != (Path(state["campaign_dir"]).name if state.get("campaign_dir") else None)
                          or (job.get("brief") and job["brief"] != req.brief)):
            raise HTTPException(409, "已有项目与本次调研授权或任务书不一致")
        return None, PipelineStartResponse(run_id=root.name, status=job["state"], output_dir=str(root))
    if not _worker_mode(state["config"]) and not (root / jobs.JOB_FILE).exists():
        active = _active_run or {}
        status = active["status"] if active.get("run_id") == root.name else "interrupted"
        return None, PipelineStartResponse(run_id=root.name, status=status, output_dir=str(root))
    # A previous process may have stopped between the two atomic file writes.
    # Never replace a damaged job, a cancellation, or any actual research outputs.
    if (not confirmed or not req.brief or not req.from_stage or
            any(p.name not in ("ideation_origin.json", "metric_direction.json", ".job.lock")
                and not _re.fullmatch(r"\.job\.json\.\d+\.tmp", p.name) for p in root.iterdir())):
        raise HTTPException(409, "调研交接尚未提交，须按原任务书与授权重试，不能覆盖已有产物")
    return root.name, None


def _handoff_hash(req: PipelineStartRequest, state: dict[str, Any]) -> str:
    from researchclaw.ideation.store import fingerprint

    inputs = [req.topic, req.brief, req.from_stage, req.config_overrides, req.auto_approve,
              bool(state.get("delegated_choice"))]
    if state.get("campaign_venue"):
        inputs.extend([Path(state["campaign_dir"]).name, state["campaign_venue"]])
    return fingerprint(inputs)


def _reserve_run_dir(timestamp: str, suffix: str) -> Path:
    """Reserve a new project atomically, including when two callers use the same topic."""
    for _ in range(10):
        directory = _validated_run_dir(f"rc-{timestamp}-{suffix}")
        try:
            directory.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            suffix = secrets.token_hex(3)
        else:
            return directory
    raise HTTPException(409, "无法分配独立项目目录，请稍后重试")


@router.post("/pipeline/start", response_model=PipelineStartResponse)
async def start_pipeline(req: PipelineStartRequest) -> PipelineStartResponse:
    """Start a new pipeline run."""
    global _active_run, _run_task, _run_cancel_event

    async with _start_lock(req):
        state = _get_app_state()
        config = state["config"]
        reserved_id = None
        resume_dir = None
        if req.resume_run_id:
            if req.idempotency_key or req.brief or not req.from_stage:
                raise HTTPException(400, detail="恢复原项目须指定起始阶段，不能同时传入新任务书或选题交接标识")
            resume_dir = _validated_run_dir(req.resume_run_id)
            if (resume_dir / "scientific_stop.json").is_file():
                raise HTTPException(409, detail="正式结果已记录科学停止，不能重开或归档原实验")
            from researchclaw.worker import review_state
            gate = review_state.disposition(resume_dir, int(_parse_from_stage(req.from_stage)))
            if gate in review_state.HOLD or gate == "scientific_stop":
                raise HTTPException(409, detail="本项目存在停止或未核实的复核记录，不能跳过、重开或归档")
            if (resume_dir / "replication.json").is_file():
                raise HTTPException(409, detail="独立复验须由原委托监管按已冻结的检查点恢复，不能手动重开比较")
            if not (resume_dir / 'checkpoint.json').is_file():
                raise HTTPException(404, detail="未找到可恢复的项目检查点")
        if req.idempotency_key is not None:
            if not _re.fullmatch(r"is-[a-f0-9]{20}:\d+:r\d+-(?:c\d+|spark-\d+)", req.idempotency_key):
                raise HTTPException(400, detail="无效的调研交接标识")
            reserved_id, existing = _resolve_handoff(req, state)
            if existing:
                return existing
        elif source := (req.brief or {}).get("source_ideation_run"):
            # A plain Chat brief may still reuse a historical id-* survey.
            # The newer is-* exports must always carry the confirmed card.
            from researchclaw.ideation.brief import resolve_artifact_ref

            try:
                path = resolve_artifact_ref(str(source))
                parts = (*path.parts, *path.resolve().parts)
            except (OSError, ValueError, RuntimeError) as exc:
                raise HTTPException(400, "无效的调研来源路径") from exc
            if any(_re.fullmatch(r"is-[a-f0-9]{20}", part) for part in parts):
                raise HTTPException(409, "请从原调研会话确认创新点，不能直接复用会话目录")
        previous_job = {}
        if _worker_mode(config):
            from researchclaw.worker.jobs import ACTIVE_STATES, read_job
            previous_job = (read_job(resume_dir) or {}) if resume_dir else {}
            if previous_job.get("paper_campaign"):
                raise HTTPException(409, detail="原项目须由委托监管按原任务书恢复，不能转为普通任务重跑")
            if resume_dir is not None and previous_job.get("state") in ACTIVE_STATES:
                raise HTTPException(status_code=409, detail="该项目已在排队或运行中")
        elif _active_run and _active_run.get("status") in ("running", "stopping"):
            raise HTTPException(status_code=409, detail="A pipeline is already running")

        import dataclasses

        if resume_dir is not None:
            saved_brief = resume_dir / 'research_brief.json'
            if saved_brief.is_file():
                saved = json.loads(saved_brief.read_text())
                saved_topic = saved.get('topic')
                if saved_topic:
                    config = dataclasses.replace(config, research=dataclasses.replace(config.research, topic=saved_topic))
                metrics = saved.get('metrics') or []
                if metrics and isinstance(metrics[0], dict) and metrics[0].get('metric_key'):
                    metric_overrides = {'metric_key':metrics[0]['metric_key']}
                    if metrics[0].get('direction') in ('minimize', 'maximize'):
                        metric_overrides['metric_direction'] = metrics[0]['direction']
                    else:
                        try:
                            resolved = json.loads((resume_dir / 'metric_direction.json').read_text())
                            if (resolved.get('metric_key') == metrics[0]['metric_key']
                                    and resolved.get('direction') in ('minimize', 'maximize')):
                                metric_overrides['metric_direction'] = resolved['direction']
                        except (OSError, ValueError):
                            pass
                    config = dataclasses.replace(config, experiment=dataclasses.replace(config.experiment, **metric_overrides))
                if saved.get('target_conference'):
                    config = dataclasses.replace(config, export=dataclasses.replace(config.export, target_conference=saved['target_conference']))
            if req.topic:
                raise HTTPException(400, detail="恢复原项目不能更改研究题目")

        if req.topic:
            new_research = dataclasses.replace(config.research, topic=req.topic)
            config = dataclasses.replace(config, research=new_research)

        # 研究任务书：确认出的指标/目标会议/预算覆盖 config（dataclasses.replace 模式）
        brief_obj = None
        if req.brief:
            from researchclaw.ideation.brief import ResearchBrief

            brief_obj = ResearchBrief.from_dict(req.brief)
            if brief_obj.topic and not req.topic:
                config = dataclasses.replace(
                    config,
                    research=dataclasses.replace(
                        config.research, topic=brief_obj.topic
                    ),
                )
            if brief_obj.metrics:
                first = brief_obj.metrics[0]
                exp_over: dict[str, Any] = {}
                if first.get("metric_key"):
                    exp_over["metric_key"] = first["metric_key"]
                if first.get("direction") in ("minimize", "maximize"):
                    exp_over["metric_direction"] = first["direction"]
                if exp_over:
                    config = dataclasses.replace(
                        config,
                        experiment=dataclasses.replace(config.experiment, **exp_over),
                    )
            if brief_obj.target_conference:
                config = dataclasses.replace(
                    config,
                    export=dataclasses.replace(
                        config.export, target_conference=brief_obj.target_conference
                    ),
                )

        # config_overrides 里允许的少量标量覆盖（与 brief 覆盖同模式）
        for key, section in (
            ("metric_key", "experiment"),
            ("metric_direction", "experiment"),
            ("time_budget_sec", "experiment"),
            ("target_conference", "export"),
        ):
            value = (req.config_overrides or {}).get(key)
            if value is None:
                continue
            if key == "metric_direction" and value not in ("minimize", "maximize"):
                continue
            config = dataclasses.replace(
                config,
                **{section: dataclasses.replace(getattr(config, section), **{key: value})},
            )

        # 显式 from_stage 同步校验（非法值直接 400，不进后台任务）
        forced_from_stage = _parse_from_stage(req.from_stage) if req.from_stage else None

        import hashlib
        from datetime import datetime, timezone

        from researchclaw.pipeline.stages import Stage

        if req.write_from_results and (
            previous_job.get("state") != "results_ready" or forced_from_stage != Stage.RESEARCH_DECISION
        ):
            raise HTTPException(409, detail="只能从已就绪的实验结果继续撰稿")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        topic_hash = hashlib.sha256((config.research.topic + (req.idempotency_key or "")).encode()).hexdigest()[:6]
        run_dir = resume_dir or (_validated_run_dir(reserved_id) if reserved_id else _reserve_run_dir(ts, topic_hash))
        run_id = run_dir.name
        if (req.config_overrides or {}).get('metric_direction') in ('minimize', 'maximize'):
            (run_dir / 'metric_direction.json').write_text(json.dumps({
                'metric_key': config.experiment.metric_key,
                'direction': config.experiment.metric_direction,
                'source': 'explicit_pipeline_override', 'at': datetime.now(timezone.utc).isoformat()}))
        if resume_dir is not None and not req.write_from_results:
            archived = _archive_resume_outputs(run_dir, forced_from_stage)
            with (run_dir / 'resume_history.jsonl').open('a') as history:
                history.write(json.dumps({'at':datetime.now(timezone.utc).isoformat(), 'from_stage':forced_from_stage.name,
                                          'archived':str(archived.relative_to(run_dir))})+'\n')
            from researchclaw.pipeline.activity import emit
            emit("run", "正在恢复原项目", f"从阶段 {int(forced_from_stage)} 继续，原产物已保留在历史记录中。",
                 run_dir=run_dir, status="running", phase="pipeline")
        if req.idempotency_key:
            from researchclaw.research_loop.common import write_json

            record = {"key": req.idempotency_key, "request_hash": _handoff_hash(req, state)}
            write_json(run_dir / "ideation_origin.json", record)
        job = {
            "run_id": run_id,
            "config_path": state.get("config_path", ""),
            "overrides": config_overrides(config),
            "from_stage": int(forced_from_stage) if forced_from_stage is not None else None,
            "auto_approve": req.auto_approve,
            "brief": req.brief,
            "idempotency_key": req.idempotency_key,
            "materialized": False,
        }
        if _worker_mode(config):
            if not job["config_path"]:
                raise HTTPException(500, detail="worker 模式需要服务以 --config 启动")
            from researchclaw.worker import jobs as _jobs
            # 新调研项目先交付实验结果。重试仍遵守原任务的终点。
            if state.get("delegated_choice") and req.idempotency_key and req.auto_approve:
                job["paper_campaign"] = True
                if state.get("campaign_dir"):
                    job["campaign_id"] = Path(state["campaign_dir"]).name
                    if state.get("campaign_venue"):
                        job["campaign_venue"] = state["campaign_venue"]
            elif (req.idempotency_key and config.server.results_first) or (
                previous_job.get("to_stage") and forced_from_stage <= previous_job["to_stage"]
            ):
                job["to_stage"] = int(Stage.RESULT_ANALYSIS)
                job["auto_approve"] = False
            if req.write_from_results:
                job["write_from_results"] = True
                job["auto_approve"] = False
            if req.resume_run_id:
                _jobs.clear_cancel(run_dir)
            elif _jobs.cancel_requested(run_dir) or (
                    state.get("campaign_dir") and _jobs.cancel_requested(Path(state["campaign_dir"]))):
                raise HTTPException(409, "已请求停止，拒绝入队")
            _jobs.write_job(run_dir, {**job, "state": "queued", "queued_at": _jobs.now(),
                                      "auto_resumes": 0, "attempts": 0})
            _jobs.append_event(run_dir, "queued", source="web")
            return PipelineStartResponse(run_id=run_id, status="queued", output_dir=str(run_dir))

        cancel_event = threading.Event()
        _run_cancel_event = cancel_event

        _active_run = {
            "run_id": run_id,
            "status": "running",
            "output_dir": str(run_dir),
            "topic": config.research.topic,
        }

    async def _run_in_background() -> None:
        global _active_run
        try:
            from researchclaw.pipeline.stages import Stage
            from researchclaw.worker.execution import execute_job

            def on_start(from_stage: int) -> None:
                if _active_run:
                    _active_run["from_stage"] = Stage(from_stage).name

            loop = asyncio.get_event_loop()
            outcome = await loop.run_in_executor(
                None, lambda: execute_job(run_dir, job, config, cancel_event, on_start=on_start))
            if _active_run:
                _active_run.update(outcome)
        except Exception as exc:
            logger.exception("Pipeline run failed")
            if _active_run:
                _active_run["status"] = "failed"
                _active_run["error"] = str(exc)

    _run_task = asyncio.create_task(_run_in_background())

    return PipelineStartResponse(
        run_id=run_id,
        status="running",
        output_dir=str(run_dir),
    )


def _worker_jobs(active_only: bool = True) -> list[dict[str, Any]]:
    from researchclaw.worker.jobs import ACTIVE_STATES, read_job

    found = []
    for path in Path("artifacts").glob("rc-*/job.json"):
        job = read_job(path.parent)
        if job and (not active_only or job.get("state") in ACTIVE_STATES):
            found.append(job)
    return sorted(found, key=lambda job: job.get("updated_at", ""), reverse=True)


def _job_status(job: dict[str, Any]) -> dict[str, Any]:
    return {"run_id": job.get("run_id"), "status": job.get("state"),
            "output_dir": str(Path("artifacts") / str(job.get("run_id"))),
            "reason": job.get("reason", ""), "auto_resumes": job.get("auto_resumes", 0),
            "executor": "worker"}


def _unique_stop_target() -> str:
    """Consider live controllers too. A failed attempt can still be under diagnosis."""
    from researchclaw.worker import campaign_supervisor as campaigns, jobs

    targets = {job["run_id"] for job in _worker_jobs() if isinstance(job.get("run_id"), str)}
    for path in Path("artifacts/campaigns").glob("cp-*/job.json"):
        owner = path.parent
        if (jobs.read_job(owner) or {}).get("state") not in (*campaigns.ACTIVE, "interrupted", "awaiting_balance"):
            continue
        try:
            current = campaigns.status(owner).get("run_id")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise HTTPException(409, "无法确定唯一的运行项目，请指定要停止的项目编号") from exc
        if current:
            targets.add(current)
    if not targets:
        raise HTTPException(404, "No pipeline is running")
    if len(targets) != 1:
        raise HTTPException(409, "有多个项目或委托，请指定要停止的项目编号")
    return targets.pop()


def _stop_worker_run(run_id: str | None) -> dict[str, str]:
    """Stop exactly one project and its live owner, even between execution attempts."""
    from researchclaw.worker import campaign_supervisor as campaigns, jobs

    if run_id is None:
        run_id = _unique_stop_target()
    run_dir = _validated_run_dir(run_id)
    job = jobs.read_job(run_dir)
    if not job or job.get("run_id") != run_id or run_dir.is_symlink():
        raise HTTPException(404, "未找到指定项目的任务")

    delegated = False
    if job.get("campaign_id"):
        try:
            owner = campaigns.path_for(run_dir.parent, job["campaign_id"])
            view = campaigns.status(owner)
            # During the first handoff job.json can be visible before the
            # controller has recorded run_id. The reserved session still binds it.
            attaching = (not view.get("run_id") and job.get("state") in jobs.ACTIVE_STATES
                         and str(job.get("idempotency_key")).startswith(view["session_id"] + ":"))
            if not job.get("paper_campaign") or (view.get("run_id") != run_id and not attaching):
                raise HTTPException(409, "此项目不是委托当前执行的项目，请打开当前项目后再停止")
            if view["state"] in (*campaigns.ACTIVE, "interrupted", "awaiting_balance"):
                campaigns.cancel(owner)
                delegated = jobs.cancel_requested(owner)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise HTTPException(409, "委托与项目的关联无法核实，未停止其他项目") from exc

    # A queued task can be picked up while the browser is waiting for the
    # response. Publish the marker and the current state in the same job lock.
    with jobs._locked(run_dir):
        current = jobs.read_job(run_dir) or {}
        if (current.get("run_id") != run_id or current.get("campaign_id") != job.get("campaign_id")):
            raise HTTPException(409, "项目归属已变化，请刷新后重试")
        if current.get("state") in jobs.ACTIVE_STATES:
            if not jobs.cancel_requested(run_dir):
                jobs.request_cancel(run_dir)
            state = "stopped" if current["state"] == "queued" else "stopping"
            jobs._write(run_dir, {**current, "state": state, "reason": "用户已停止", "updated_at": jobs.now()})
        elif not delegated:
            raise HTTPException(404, "该项目没有运行中的任务")
    return {"status": "stopping", "run_id": run_id}


@router.post("/pipeline/stop")
async def stop_pipeline(run_id: str | None = None) -> dict[str, str]:
    """Stop the selected pipeline. Unscoped requests require a unique target."""
    global _active_run, _run_task

    if _worker_mode(_get_app_state()["config"]):
        return _stop_worker_run(run_id)

    if (not _run_task or not _active_run or _active_run.get("status") not in ("running", "stopping")
            or (run_id is not None and run_id != _active_run.get("run_id"))):
        raise HTTPException(status_code=404, detail="No pipeline is running")

    if _run_cancel_event:
        _run_cancel_event.set()
    _active_run["status"] = "stopping"
    return {"status": "stopping", "run_id": _active_run["run_id"]}


@router.get("/pipeline/status")
async def pipeline_status() -> dict[str, Any]:
    """Get current pipeline run status."""
    if _worker_mode(_get_app_state()["config"]):
        active = _worker_jobs()
        return {**_job_status(active[0]), "active": [_job_status(j) for j in active]} if active else {"status": "idle"}
    if not _active_run:
        return {"status": "idle"}
    return _active_run


@router.get("/pipeline/stages")
async def pipeline_stages() -> dict[str, Any]:
    """Get the 23-stage pipeline definition."""
    from researchclaw.pipeline.stages import Stage

    stages = []
    for s in Stage:
        stages.append({
            "number": int(s),
            "name": s.name,
            "label": getattr(s, "label", s.name.replace("_", " ").title()),
            "phase": getattr(s, "phase", ""),
        })
    return {"stages": stages}


@router.get("/runs")
async def list_runs() -> dict[str, Any]:
    """List historical pipeline runs from artifacts/ directory."""
    artifacts = Path("artifacts")
    runs: list[dict[str, Any]] = []
    if artifacts.exists():
        for d in sorted(artifacts.iterdir(), reverse=True):
            if d.is_dir() and d.name.startswith("rc-"):
                info: dict[str, Any] = {"run_id": d.name, "path": str(d)}
                # Try reading checkpoint
                ckpt = d / "checkpoint.json"
                if ckpt.exists():
                    try:
                        with ckpt.open() as f:
                            info["checkpoint"] = json.load(f)
                    except Exception:
                        pass
                runs.append(info)
    return {"runs": runs[:50]}  # limit to 50 most recent


@router.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict[str, Any]:
    """Get details for a specific run."""
    run_dir = _validated_run_dir(run_id)
    if not run_dir.exists():
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

    info: dict[str, Any] = {"run_id": run_id, "path": str(run_dir)}

    ckpt = run_dir / "checkpoint.json"
    if ckpt.exists():
        try:
            with ckpt.open() as f:
                info["checkpoint"] = json.load(f)
        except Exception:
            pass

    # List stage directories
    stage_dirs = sorted(
        [d.name for d in run_dir.iterdir() if d.is_dir() and d.name.startswith("stage-")]
    )
    statuses = {}
    for name in stage_dirs:
        if not _re.fullmatch(r"stage-\d{2}", name):
            continue
        for filename in ("stage_health.json", "decision.json"):
            try:
                status = json.loads((run_dir / name / filename).read_text()).get("status")
                if status:
                    statuses[name] = status
                    break
            except (OSError, ValueError):
                continue
    info["stage_statuses"] = statuses
    info["stages_completed"] = [name for name, status in statuses.items() if status == "done"]
    from researchclaw.server.routes.projects import _project_info
    info["project"] = _project_info(run_dir)

    # Check for paper
    for pattern in ["paper.md", "paper.tex", "paper.pdf"]:
        found = list(run_dir.rglob(pattern))
        if found:
            info[f"has_{pattern.split('.')[1]}"] = True

    return info


@router.get("/runs/{run_id}/activity")
def run_activity(run_id: str, after: int = 0, limit: int = 100) -> dict[str, Any]:
    root = _validated_run_dir(run_id)
    if not root.is_dir():
        raise HTTPException(404, detail="项目不存在")
    if after < 0 or not 1 <= limit <= 100:
        raise HTTPException(400, detail="无效的活动记录游标或条数")
    from researchclaw.pipeline.activity import read_activity
    from researchclaw.server.routes.projects import _project_info
    return {"run_id": run_id, **read_activity(root, after, limit), "project": _project_info(root)}


@router.get("/runs/{run_id}/research-workspace")
def research_workspace(run_id: str) -> dict[str, Any]:
    root = _validated_run_dir(run_id)
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="Run not found")
    from researchclaw.server.research_workspace import workspace_evidence
    return {"run_id": run_id, **workspace_evidence(root)}


@router.get("/runs/{run_id}/research-loop")
def research_loop_journal(run_id: str) -> dict[str, Any]:
    """v2 研究日志：立项书、每轮计划/汇报/导师意见/图、results.tsv。"""
    root = _validated_run_dir(run_id)
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="Run not found")
    from researchclaw.research_loop.journal import journal
    return {"run_id": run_id, **journal(root)}


@router.get("/runs/{run_id}/research-loop/figure")
def research_loop_figure(run_id: str, path: str) -> Any:
    from fastapi.responses import FileResponse
    from researchclaw.research_loop.journal import figure_path
    try:
        return FileResponse(figure_path(_validated_run_dir(run_id), path), media_type="image/png")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="图不存在") from None


class ResearchNoteRequest(BaseModel):
    text: str


@router.post("/runs/{run_id}/research-loop/note")
def research_loop_note(run_id: str, req: ResearchNoteRequest) -> dict[str, Any]:
    """用户意见：写入当前/下一轮，学生计划与导师审阅都会读取，优先级高于 AI 导师。"""
    root = _validated_run_dir(run_id)
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="Run not found")
    from researchclaw.research_loop.journal import add_user_note
    try:
        return {"run_id": run_id, "path": add_user_note(root, req.text)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/runs/{run_id}/implementation")
def implementation_status(run_id: str) -> dict[str, Any]:
    root = _validated_run_dir(run_id)
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="Run not found")
    from researchclaw.server.implementation import implementation_evidence
    from researchclaw.server.routes.projects import _project_info
    return {"run_id": run_id, **implementation_evidence(root, _project_info(root))}


@router.get("/runs/{run_id}/implementation/file")
def implementation_artifact(run_id: str, path: str, sha256: str) -> dict[str, Any]:
    from researchclaw.server.implementation import implementation_file
    try:
        return implementation_file(_validated_run_dir(run_id), path, sha256)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="本轮没有该实施产物") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.get("/runs/{run_id}/metrics")
async def get_run_metrics(run_id: str) -> dict[str, Any]:
    """Get experiment metrics for a run."""
    run_dir = _validated_run_dir(run_id)
    if not run_dir.exists():
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

    metrics: dict[str, Any] = {}
    results_file = run_dir / "results.json"
    if results_file.exists():
        try:
            with results_file.open() as f:
                metrics = json.load(f)
        except Exception:
            pass

    return {"run_id": run_id, "metrics": metrics}


# ---------------------------------------------------------------- HITL gates (web)


class HITLRespondRequest(BaseModel):
    """门控应答：批准/拒绝/注入指导等。"""

    action: str  # approve | reject | edit | skip | collaborate | inject | rollback | abort
    message: str = ""
    guidance: str = ""
    edited_files: dict[str, str] = {}  # edit 动作：相对路径 -> 新内容
    rollback_to_stage: int | None = None  # rollback 动作：目标阶段编号


@router.get("/runs/{run_id}/hitl/waiting")
async def hitl_waiting(run_id: str) -> dict[str, Any]:
    """该 run 是否正在门控处等待人工输入（读 hitl/waiting.json）。"""
    run_dir = _validated_run_dir(run_id)
    p = run_dir / "hitl" / "waiting.json"
    if not p.is_file():
        return {"waiting": False, "run_id": run_id}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"waiting": False, "run_id": run_id}
    data["waiting"] = True
    data["run_id"] = run_id
    return data


@router.post("/runs/{run_id}/hitl/respond")
async def hitl_respond(run_id: str, req: HITLRespondRequest) -> dict[str, Any]:
    """向等待中的门控写入人工决策（hitl/response.json，pipeline 轮询自取）。"""
    from researchclaw.hitl.file_wait import write_response
    from researchclaw.hitl.intervention import HumanAction, HumanInput

    run_dir = _validated_run_dir(run_id)
    if not (run_dir / "hitl" / "waiting.json").is_file():
        raise HTTPException(status_code=409, detail="该 run 当前没有在等待人工输入")
    try:
        action = HumanAction(req.action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"非法 action: {req.action}") from exc

    write_response(
        run_dir / "hitl",
        HumanInput(
            action=action,
            message=req.message,
            guidance=req.guidance,
            edited_files=req.edited_files,
            rollback_to_stage=req.rollback_to_stage,
        ),
    )
    return {"ok": True, "run_id": run_id, "action": req.action}


# ---------------------------------------------------------------- HITL console


_HITL_FILE_MAX_CHARS = 200_000


@router.get("/hitl/waiting")
async def hitl_waiting_all() -> dict[str, Any]:
    """列出所有正在门控处等待人工输入的 run（控制台核心数据源）。

    注意路径是 /api/hitl/waiting 而不是 /api/runs/waiting——后者会被
    先注册的 /runs/{run_id} 路由吃掉。
    """
    artifacts = Path("artifacts")
    waiting: list[dict[str, Any]] = []
    if artifacts.exists():
        for d in sorted(artifacts.iterdir(), reverse=True):
            if not (d.is_dir() and d.name.startswith("rc-")):
                continue
            p = d / "hitl" / "waiting.json"
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            data["waiting"] = True
            data["run_id"] = d.name
            waiting.append(data)
    return {"waiting_runs": waiting}


@router.get("/runs/{run_id}/hitl/file")
async def hitl_read_file(run_id: str, path: str) -> dict[str, Any]:
    """读取 run 目录下的门控产物全文（沙箱限制在 run_dir 内，防路径穿越）。"""
    run_dir = _validated_run_dir(run_id)
    target = (run_dir / path).resolve()
    if not target.is_relative_to(run_dir.resolve()):
        raise HTTPException(status_code=400, detail=f"非法路径: {path}")
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {path}")
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except UnicodeDecodeError:
        raise HTTPException(status_code=415, detail=f"非文本文件: {path}") from None
    truncated = len(content) > _HITL_FILE_MAX_CHARS
    return {
        "run_id": run_id,
        "path": path,
        "content": content[:_HITL_FILE_MAX_CHARS],
        "truncated": truncated,
    }


@router.get("/runs/{run_id}/files")
async def list_run_files(run_id: str) -> dict[str, Any]:
    """列举 run 目录下的产物文件（相对路径 + 大小），供前端产物浏览器使用。"""
    run_dir = _validated_run_dir(run_id)
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
    files: list[dict[str, Any]] = []
    for p in sorted(run_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(run_dir).as_posix()
        try:
            files.append({"path": rel, "size": p.stat().st_size})
        except OSError:
            continue
        if len(files) >= 3000:
            break
    return {"run_id": run_id, "files": files}


@router.get("/runs/{run_id}/hitl/interventions")
async def hitl_interventions(run_id: str, limit: int = 100) -> dict[str, Any]:
    """干预历史时间线（hitl/interventions.jsonl，含以往的批准/注入记录）。"""
    run_dir = _validated_run_dir(run_id)
    p = run_dir / "hitl" / "interventions.jsonl"
    records: list[dict[str, Any]] = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return {"run_id": run_id, "interventions": records[-limit:]}


# ---------------------------------------------------------------- Overleaf sync (web)


@router.post("/runs/{run_id}/overleaf/pull")
async def overleaf_pull(run_id: str, language: str = "zh") -> dict[str, Any]:
    """从 Overleaf 拉回用户批注/修改到 run_dir/paper_annotations/<language>/。"""
    from researchclaw.overleaf.run_sync import pull_run_from_overleaf

    run_dir = _validated_run_dir(run_id)
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
    config = _get_app_state().get("config")
    try:
        return await asyncio.to_thread(
            pull_run_from_overleaf, run_dir, run_id, config, language
        )
    except Exception as exc:
        logger.exception("overleaf pull failed for %s", run_id)
        raise HTTPException(status_code=500, detail=f"拉取失败: {exc}") from exc


@router.post("/runs/{run_id}/overleaf/push")
async def overleaf_push(run_id: str, language: str | None = None) -> dict[str, Any]:
    """把 run 的论文产物（或改稿后的最新版）推送到 Overleaf。"""
    from researchclaw.overleaf.run_sync import sync_run_to_overleaf

    run_dir = _validated_run_dir(run_id)
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
    config = _get_app_state().get("config")
    try:
        return await asyncio.to_thread(
            sync_run_to_overleaf, run_dir, run_id, config, language
        )
    except Exception as exc:
        logger.exception("overleaf push failed for %s", run_id)
        raise HTTPException(status_code=500, detail=f"推送失败: {exc}") from exc
