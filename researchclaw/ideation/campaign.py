"""Explicit, per-session delegation after direction approval. No global auto-approval."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import threading
from pathlib import Path

from .service import IdeationService, choice_request_hash, choice_response_hash, reference_aliases, write_choice_text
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
        if (service.campaign_dir and data["phase"] in ("reading","synthesis","generate","audit","ideaspark")
                and data["status"] in ("running","pending","waiting")):
            # Only the exclusive background owner may take over incomplete work.
            if (sid in service.jobs and service.jobs[sid][0].is_alive()) or (
                    service.campaign_dir / ".control/cancel").exists():
                raise SessionError("仍有调研任务或停止请求")
            service.launch(sid)
            service.jobs[sid][0].join()
            data = service.snapshot(sid)
            service.store.require_revision(data, revision)
        assigned = any(r.get("type") == "delegated_choice" and r.get("revision") == revision
                       for r in data["reviews"])
        if assigned and data["phase"] == "idea_review" and data["status"] in ("handoff","blocked","interrupted"):
            return data
        if data["phase"] == "idea_review" and data["status"] == "waiting":
            return data
        blocker = data.get("blocker") or {}
        spent = sum(r.get("type") == "technical_recovery" and r.get("revision") == revision for r in data["reviews"])
        if "HTTP 402" in str(blocker):
            if not service.campaign_dir:
                raise SessionError("HTTP 402：账户不可用")
            from researchclaw.worker.campaign_supervisor import consume_balance_check
            consume_balance_check(service.campaign_dir, service, data)
            service.resume(sid, revision)
            service.jobs[sid][0].join()
            continue
        interrupted = data["status"] == "interrupted"
        if (attempt == 2 or spent >= 2 or (not interrupted and (data["status"] != "blocked"
                or blocker.get("category") != "technical"))
                or data["phase"] not in ("reading", "synthesis", "generate", "audit", "ideaspark")):
            raise SessionError(f"未进入可选题状态：{data['phase']} / {data['status']}")
        data["reviews"].append({"type": "technical_recovery", "at": now(), "revision": revision,
                                "phase": data["phase"], "blocker": blocker})
        service.store.save(data)
        service.resume(sid, revision)
        service.jobs[sid][0].join()


class NoViableChoice(SessionError):
    pass


def _saved_choice(service, data, materials_hash):
    """Recover the last complete selection after a crash before the decision was saved."""
    from .cards import _extract_json

    records = data.get("usage") or []
    entry = records[-1] if records else {}
    if entry.get("stage") != "paper_choice" or entry.get("status") not in ("pending", "returned"):
        return None
    call_id = entry.get("call_id")
    if not isinstance(call_id, str) or not call_id.isalnum():
        raise SessionError("委托选题调用编号无效")
    path = service.store.directory(data["session_id"]) / "model_outputs" / (
        f"r{data['revision']}-{call_id}-paper_choice.txt")
    receipt = path.with_suffix(".choice.json")
    if path.is_symlink() or receipt.is_symlink() or path.parent.is_symlink():
        raise SessionError("委托选题记录路径无效")
    revision = entry.get("choice_revision", data["revision"])
    if type(revision) is not int or revision != data["revision"]:
        if type(revision) is int and revision < data["revision"] and not path.exists() and not receipt.exists():
            return None  # A new revision may have its own vote.
        raise SessionError("委托选题记录版本不符")
    pending = entry["status"] == "pending"
    if pending and not receipt.exists() and not path.exists():
        return None  # No complete reply was ever committed.
    if "choice_revision" not in entry:
        # Historical records can veto a pool but cannot authorize a positive vote.
        if receipt.exists() or "choice_request_hash" in entry:
            raise SessionError("委托选题记录缺少版本")
        if pending or not path.exists():
            return None
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(result, dict) and result.get("card_id") == "" and result.get("comparison"):
            return result, None
        raise SessionError("旧版选题回复缺少原始请求凭证，不能确认或重新选择")
    if entry.get("choice_truncated") is True and "choice_response_hash" not in entry and not path.exists():
        return None
    try:
        committed = json.loads(receipt.read_text(encoding="utf-8"))
        saved, content, usage = committed["payload"], committed["content"], committed["usage"]
        aliased, restore = reference_aliases(saved)
        prompt = json.dumps(aliased, ensure_ascii=False)
        key = choice_request_hash(data, entry, saved, prompt)
        # Retry instructions belong to the original request, not to the scientific materials.
        operational = {"available_data_tools", "feedback_on_output", "output_feedback", "json_validation_feedback"}
        expected = entry
        if pending:
            fields = ("model", "prompt_tokens", "completion_tokens", "choice_response_hash")
            expected = {**entry, "status": "returned", **{k: usage[k] for k in fields}}
        if (not isinstance(saved, dict) or not isinstance(content, str) or key != entry["choice_request_hash"]
                or usage != expected or choice_response_hash(usage, content) != usage["choice_response_hash"]
                or ((not pending or path.exists()) and path.read_bytes().decode("utf-8") != content)
                or fingerprint({k: v for k, v in saved.items() if k not in operational}) != materials_hash):
            raise ValueError
        result = restore(_extract_json(content)), fingerprint(saved["available_data_tools"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SessionError("委托选题请求、模板、材料或回复无法核验，不能确认或重新选择") from exc
    if pending:
        if not path.exists():
            write_choice_text(path, content)
        entry.update(expected)
        service.store.save(data)
    return result


def choose(service, data):
    cards = [c for c in data["cards"] if c.get("selection_ready") or c.get("audit",{}).get("verdict") == "pass"]
    if not cards:
        raise SessionError("没有完成近邻比较的可选方案")
    from researchclaw.data_acquisition.sources import REGISTRY
    payload = {"direction": data["direction"], "feedback": data["feedback"],
               "cards": cards, "synthesis": data["synthesis"],
               "available_data_tools": {name: tool.describe for name, tool in REGISTRY.items()}}
    if data.get("availability"):
        payload["availability"] = data["availability"]
    prior_payload = payload.copy()
    from .availability import public_link_index
    links = public_link_index(service, data)
    if links:
        payload["public_link_index"] = links
    # Bind the receipt to the selected materials. Operational tool descriptions
    # can change on deployment and are independently revalidated at stage 9.
    digest = fingerprint({k: v for k, v in payload.items() if k != "available_data_tools"})
    for record in reversed(data.get("reviews", [])):
        if record.get("type") == "delegated_choice" and record.get("revision") == data["revision"]:
            expected = digest if record.get("binding") == "materials_v1" else fingerprint(prior_payload)
            if record.get("input_hash") != expected or record["result"]["card_id"] not in {c["card_id"] for c in cards}:
                raise SessionError("已选方案材料发生变化，不得在同一确认版本重新选择")
            return record
    saved = _saved_choice(service, data, digest)
    for attempt in range(3):
        if attempt == 0 and saved is not None:
            result, tools_hash = saved
        else:
            result = service._json(data, threading.Event(), "paper_choice", payload)
            tools_hash = fingerprint(payload["available_data_tools"])
        if not isinstance(result, dict):
            continue
        if result.get("card_id") == "" and result.get("comparison"):
            raise NoViableChoice(result["comparison"])
        fields = ("comparison", "metric_key", "validation", "risks")
        if (result.get("card_id") in [c["card_id"] for c in cards]
                and result.get("direction") in ("minimize", "maximize")
                and all(isinstance(result.get(k), str) and result[k].strip() for k in fields)):
            receipt = {"type": "delegated_choice", "at": now(), "revision": data["revision"],
                       "binding": "materials_v1", "input_hash": digest,
                       "tools_hash": tools_hash, "result": result}
            data["reviews"].append(receipt)
            service.store.save(data)
            return receipt
        payload["feedback_on_output"] = "请核对原始编号、主指标键、方向和全部非空字段。"
    raise SessionError("委托选题未通过格式校验")


async def launch(config_path, sid, revision, *, campaign_dir=None):
    from researchclaw.config import RCConfig
    from researchclaw.server.app import _app_state
    from researchclaw.server.routes.ideation import ConfirmRequest, confirm_session

    config = RCConfig.load(config_path, check_paths=False)
    if config.server.executor != "worker":
        raise SessionError("无人值守模式需要 worker")
    from researchclaw.worker import jobs
    artifacts = campaign_dir.parent.parent if campaign_dir else Path("artifacts")
    if artifacts.resolve() != Path("artifacts").resolve():
        raise SessionError("交接工作目录与 worker 数据根不一致")
    venue = None
    if campaign_dir:
        from researchclaw.worker.campaign_supervisor import _verified
        owner = _verified(campaign_dir)
        if owner["request"]["config_path"] != str(Path(config_path).resolve()):
            raise SessionError("委托与交接的配置路径不一致")
        venue = owner["request"].get("venue")
    service = IdeationService(artifacts / "ideation", config, recover=False, campaign_dir=campaign_dir)
    with (service.store.directory(sid) / ".delegation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        initial = service.snapshot(sid)
        if campaign_dir and initial.get("campaign_id") != campaign_dir.name:
            raise SessionError("委托与调研会话不匹配")
        if service.store.active_campaign(initial) and not campaign_dir:
            raise SessionError("已有后台监管进程负责本次交接")
        if campaign_dir and initial["revision"] > revision:
            chain = {r.get("revision") for r in initial["reviews"] if r.get("type")=="auto_refine"
                     and r.get("revision") == r.get("inherited_literature_approval")}
            if (initial.get("approved_revision") != initial["revision"] or
                    any(r not in chain for r in range(revision,initial["revision"]))):
                raise SessionError("当前调研不是委托版本的自动修订")
            revision = initial["revision"]
        data = advance(service, sid, revision)
        if data.get("run_id"):
            run = jobs.read_job(artifacts / data["run_id"])
            if run and run.get("idempotency_key") == f"{sid}:{revision}:{data.get('confirmed_card_id')}":
                return data["run_id"]
            if not any(r.get("type")=="delegated_choice" and r.get("revision")==revision for r in data["reviews"]):
                raise SessionError("历史交接缺少原始选题记录，不能更改方案")
        for attempt in range(4):
            if campaign_dir and jobs.cancel_requested(campaign_dir):
                raise InterruptedError("委托已停止")
            try:
                choice = choose(service, data)
                break
            except NoViableChoice as exc:
                from .availability import CONSTRAINT, inventory
                rejected = {r["revision"] for r in data["reviews"] if r.get("type")=="selection_declined"}
                if revision not in rejected:
                    data["reviews"].append({"type": "selection_declined", "at": now(), "revision": revision,
                                            "reason": str(exc)})
                    service.store.save(data)
                if attempt == 3 or len(rejected | {revision}) >= 4:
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
        if campaign_dir and jobs.cancel_requested(campaign_dir):
            raise InterruptedError("委托已停止")
        req = ConfirmRequest(revision=revision, card_id=choice["result"]["card_id"])
        previous = _app_state.copy()
        try:
            _app_state.update(config=config, config_path=str(Path(config_path).resolve()),
                              ideation_service=service, delegated_choice=choice, campaign_dir=campaign_dir,
                              campaign_venue=venue)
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
