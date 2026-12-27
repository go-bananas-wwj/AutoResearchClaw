"""Submit a delegated research direction to the durable worker, or inspect an existing campaign."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
import time

from researchclaw.config import RCConfig
from researchclaw.worker import campaign_supervisor as campaigns, jobs
from researchclaw.research_loop.venues import VENUES

DEFAULT_CONFIG = "config.campaign.example.yaml"


def list_campaigns(base: Path) -> list[dict]:
    """Resolve short identifiers without printing configuration, prompts or private session contents."""
    from researchclaw.pipeline.activity import clean
    rows = []
    for path in (base / "campaigns").glob("cp-*/job.json"):
        if not campaigns.ID.fullmatch(path.parent.name):
            continue
        try:
            owner = campaigns.path_for(base,path.parent.name)
            if path.is_symlink():
                raise ValueError("无效任务路径")
            job = campaigns._verified(owner)
            current = campaigns.status(owner)
            row = {key: current[key] for key in ("campaign_id","session_id","run_id","state","phase",
                "current_stage","last_completed_stage","survey_phase","updated_at","implementation") if key in current}
            row["direction"] = clean(job["request"]["direction"],160)
            row.setdefault("updated_at",job.get("queued_at",""))
        except (ValueError,TypeError,OSError,AttributeError,KeyError):
            row = {"campaign_id":path.parent.name,"state":"unavailable"}
        rows.append(row)
    return sorted(rows, key=lambda row:(row["state"]!="unavailable",str(row.get("updated_at",""))), reverse=True)


def local_checks(config, venue: str) -> dict:
    """Only inspect local assets. No model, survey or image downloads."""
    from researchclaw.research_loop.latex import IMAGE
    campaigns.check_config(config, venue)

    def image_available(image):
        try:
            return subprocess.run(["docker", "image", "inspect", image], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=15, check=False).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    base = Path(config.experiment.execution_check.data_base)
    llm = config.llm
    items = {"config": True, "model_key_configured": bool(llm.api_key or os.environ.get(llm.api_key_env)),
             "data_base_writable": base.is_dir() and os.access(base, os.W_OK | os.X_OK),
             "sandbox_image": image_available(config.experiment.docker.image),
             "latex_image": image_available(IMAGE)}
    return {"ok": all(items.values()), "venue": venue, "local_checks": items}


def resume(directory: Path) -> None:
    """Only administrative holds or interruptions can be resumed from this interface."""
    record = campaigns._verified(directory)
    if record.get("invalid_record"):
        raise ValueError("委托记录损坏，不能用恢复命令重置")
    if jobs.cancel_requested(directory):
        raise ValueError("委托不存在或已取消")
    if record["state"] == "awaiting_balance":
        from researchclaw.worker.account import balance_available
        config = RCConfig.load(record["request"]["config_path"], check_paths=False)
        if not balance_available(config):
            raise ValueError("原账户尚不可用，未发起新的模型请求")
    elif record["state"] != "interrupted":
        raise ValueError("仅允许恢复监管中断或余额已恢复的委托，不能重启科学停止")
    with jobs._locked(directory):
        if record != jobs.read_job(directory) or jobs.cancel_requested(directory):
            raise ValueError("委托状态已变化")
        recovery = {}
        if record["state"] == "awaiting_balance":
            recovery = {"approved_balance_check":record.get("balance_hold"), "balance_hold":None}
        jobs._write(directory, {**record, **recovery, "state":"queued", "not_before":0, "queued_at":jobs.now(),
                                "updated_at":jobs.now(), "reason":"", "pid":None, "outcome_hash":None})
    jobs.append_event(directory, "explicit_resume", previous=record["state"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--venue", choices=sorted(VENUES))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="show existing campaigns and project identifiers")
    mode.add_argument("--summary", action="store_true", help="recheck deliveries and summarize per delegation")
    mode.add_argument("--check", action="store_true", help="inspect local dependencies without contacting the model")
    mode.add_argument("--delegate-through-paper", action="store_true",
                      help="authorize model selection, data acquisition, experiments and writing")
    mode.add_argument("--status", metavar="CAMPAIGN_ID")
    mode.add_argument("--verify", metavar="CAMPAIGN_ID", help="recheck local records without retrying the campaign")
    mode.add_argument("--resume", metavar="CAMPAIGN_ID")
    mode.add_argument("--cancel", metavar="CAMPAIGN_ID")
    parser.add_argument("--follow", action="store_true", help="wait for completion; detaching does not cancel")
    parser.add_argument("--request-id", help="stable caller identity to avoid duplicate submissions")
    parser.add_argument("--feedback", default="")
    parser.add_argument("--paper-limit", type=int, default=10, choices=(10, 20, 30))
    parser.add_argument("direction", nargs="?")
    args = parser.parse_args(argv)
    base = Path("artifacts")
    try:
        if args.list or args.summary:
            if args.direction or args.request_id or args.feedback or args.config or args.venue or args.follow:
                parser.error("列出委托时不能提交新任务或跟随任务")
            from researchclaw.worker.summary import summarize
            print(json.dumps(summarize(base) if args.summary else list_campaigns(base),ensure_ascii=False))
            return 0
        if args.delegate_through_paper or args.check:
            config_path = args.config or DEFAULT_CONFIG
            config = RCConfig.load(config_path, check_paths=False)
            venue = args.venue or "general"
            if args.check:
                if args.direction or args.request_id or args.feedback or args.follow:
                    parser.error("本地检查不提交项目")
                report = local_checks(config, venue)
                print(json.dumps(report, ensure_ascii=False))
                return int(not report["ok"])
            if not args.direction:
                parser.error("委托需要研究方向")
            campaigns.check_config(config, venue)
            record = campaigns.submit(base, config_path, args.direction, args.feedback, args.paper_limit,
                                      delegated=True, request_id=args.request_id, venue=venue)
            directory = campaigns.path_for(base, record["campaign_id"])
        else:
            if args.direction or args.request_id or args.feedback or args.config or args.venue:
                parser.error("管理已有委托时不能提交新的方向、配置或意见")
            directory = campaigns.path_for(base, args.status or args.resume or args.cancel or args.verify)
            if args.verify:
                from researchclaw.worker.outcome import verify
                if args.follow:
                    parser.error("核验不启动任务或监控")
                record = verify(directory)
                print(json.dumps(record, ensure_ascii=False))
                return 0
            if args.cancel:
                campaigns.cancel(directory)
            elif args.resume:
                resume(directory)
        previous = None
        while True:
            view = campaigns.status(directory)
            if previous != view:
                print(json.dumps(view, ensure_ascii=False), flush=True)
                previous = view
            if not args.follow or view["state"] not in campaigns.ACTIVE:
                return int(args.follow and view["state"] != "completed")
            time.sleep(3)
    except (ValueError, FileNotFoundError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
