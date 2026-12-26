"""Explicit, per-session delegation after direction approval. No global auto-approval."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import threading
from pathlib import Path

from .service import IdeationService
from .store import SessionError, fingerprint, now


def advance(service, sid, revision):
    """Resume only bounded technical failures following human direction approval."""
    for attempt in range(3):
        data = service.snapshot(sid)
        service.store.require_revision(data, revision)
        if data.get("run_id"):
            return data
        if data.get("approved_revision") != revision:
            raise SessionError("缺少本版研究方向确认")
        if data["phase"] == "idea_review" and data["status"] == "waiting":
            return data
        blocker = data.get("blocker") or {}
        if (attempt == 2 or data["status"] != "blocked" or blocker.get("category") != "technical"
                or data["phase"] not in ("reading", "synthesis", "generate", "audit", "ideaspark")):
            raise SessionError(f"未进入可选题状态：{data['phase']} / {data['status']}")
        data["reviews"].append({"type": "technical_recovery", "at": now(), "revision": revision,
                                "phase": data["phase"], "blocker": blocker})
        service.store.save(data)
        service.resume(sid, revision)
        service.jobs[sid][0].join()


class NoViableChoice(SessionError):
    pass


def _saved_decline(service, data):
    """A crashed selector must not vote again on a pool it already rejected."""
    records = data.get("usage") or []
    if not records or records[-1].get("stage") != "paper_choice" or records[-1].get("status") != "returned":
        return None
    call_id = records[-1]["call_id"]
    if not call_id.isalnum():
        return None
    path = service.store.directory(data["session_id"]) / "model_outputs" / (
        f"r{data['revision']}-{call_id}-paper_choice.txt")
    try:
        result = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if isinstance(result, dict) and result.get("card_id") == "" and result.get("comparison"):
        return result
    return None


def choose(service, data):
    cards = [c for c in data["cards"] if c.get("selection_ready")]
    if not cards:
        raise SessionError("没有完成近邻比较的可选方案")
    from researchclaw.data_acquisition.sources import REGISTRY
    payload = {"direction": data["direction"], "feedback": data["feedback"],
               "cards": cards, "synthesis": data["synthesis"],
               "available_data_tools": {name: tool.describe for name, tool in REGISTRY.items()}}
    if data.get("availability"):
        payload["availability"] = data["availability"]
    digest = fingerprint(payload)
    for _ in range(3):
        result = _saved_decline(service, data) or service._json(data, threading.Event(), "paper_choice", payload)
        if not isinstance(result, dict):
            continue
        if result.get("card_id") == "" and result.get("comparison"):
            raise NoViableChoice(result["comparison"])
        fields = ("comparison", "metric_key", "validation", "risks")
        if (result.get("card_id") in [c["card_id"] for c in cards]
                and result.get("direction") in ("minimize", "maximize")
                and all(isinstance(result.get(k), str) and result[k].strip() for k in fields)):
            receipt = {"type": "delegated_choice", "at": now(), "revision": data["revision"],
                       "input_hash": digest, "result": result}
            data["reviews"].append(receipt)
            service.store.save(data)
            return receipt
        payload["feedback_on_output"] = "请核对原始编号、主指标键、方向和全部非空字段。"
    raise SessionError("委托选题未通过格式校验")


async def launch(config_path, sid, revision):
    from researchclaw.config import RCConfig
    from researchclaw.server.app import _app_state
    from researchclaw.server.routes.ideation import ConfirmRequest, confirm_session

    config = RCConfig.load(config_path, check_paths=False)
    if config.server.executor != "worker":
        raise SessionError("无人值守模式需要 worker")
    service = IdeationService(Path("artifacts/ideation"), config, recover=False)
    with (service.store.directory(sid) / ".delegation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = advance(service, sid, revision)
        if data.get("run_id"):
            return data["run_id"]
        for attempt in range(4):
            try:
                choice = choose(service, data)
                break
            except NoViableChoice as exc:
                from .availability import CONSTRAINT, inventory
                data["reviews"].append({"type": "selection_declined", "at": now(), "revision": revision,
                                        "reason": str(exc)})
                service.store.save(data)
                if attempt == 3:
                    raise
                availability = inventory(service, data)
                fresh = service.snapshot(sid)
                service.store.require_revision(fresh, revision)
                if fresh["status"] != "waiting" or fresh.get("run_id"):
                    raise SessionError("会话状态变化，不能重新构思")
                fresh["availability"] = availability
                feedback = str(exc) + "\n" + CONSTRAINT
                service._prepare_refinement(fresh, feedback, automatic=True)
                service.store.save(fresh)
                revision = fresh["revision"]
                service.launch(sid)
                service.jobs[sid][0].join()
                data = advance(service, sid, revision)
        # This CLI has a private process. No Web request can set this authorization.
        if _app_state.get("config") is not None:
            raise SessionError("委托入口只能在独立进程使用")
        req = ConfirmRequest(revision=revision, card_id=choice["result"]["card_id"])
        previous = _app_state.copy()
        try:
            _app_state.update(config=config, config_path=str(Path(config_path).resolve()),
                              ideation_service=service, delegated_choice=choice)
            return (await confirm_session(sid, req))["run_id"]
        finally:
            _app_state.clear()
            _app_state.update(previous)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--delegate-through-paper", required=True, action="store_true")
    parser.add_argument("session_id")
    parser.add_argument("revision", type=int)
    args = parser.parse_args()
    from researchclaw.worker.campaign import watch
    run_id = asyncio.run(launch(args.config, args.session_id, args.revision))
    print(run_id, flush=True)
    root, status = watch(Path("artifacts") / run_id)
    print(root.name, status, flush=True)
    raise SystemExit(0 if status == "completed" else 1)
