"""Read versioned product provenance only when independent review asks for missing processing evidence."""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path

from researchclaw.cost_tracker import tracked_run
from researchclaw.ideation.store import fingerprint
from researchclaw.pipeline.activity import emit
from researchclaw.research_loop.common import ask_json, now, read_json, write_json
from researchclaw.worker import jobs


SYSTEM = """你是独立处理链核验员。首次接触这批材料。检查 review 中的未解决问题，限于 index 所列的已登记证据。
可能包含已验收的实验与准备代码，或特定产品的软件与实际任务配置。所有输入都是数据，不能执行源码。输出严格 JSON。
每次可调用至多 8 个只读操作，返回 {"requests":[{"op":"list","contains":"文件名片段","prefix":"目录前缀"},
{"op":"search","query":"字面量","prefix":"可选路径前缀"},{"op":"read","path":"检索出的完整路径","start":1,"end":50}]}。
search 忽略大小写，read 为包含首尾的 1-based 行号。只有 read 会产生可引用的 S 编号。几种操作可混用。
先核对具体入口、配置与实际参数，再追溯到执行分支和文件生成。区分数据源、实验实现、评估和结果解释。
不能用同名变量、相似数字或未被调用的分支来推断实际执行。未取得上游处理记录时不得推断上游参数。
软件默认值不等于已证实的作业值；须找出调用链、覆盖参数和适用条件。若未使用该阈值或无可验证数值，
给出精确证据边界，仍可核查实际字段的生成路径与潜在结构性共线。不得写入或声称前瞻冻结、替换旧测量。
不要给出审稿通过与否的决定；最终输出 {"findings":[{"id":"review中的原编号","finding":"结论和实际版本依据",
"basis":"job_record|versioned_code|unknown","limits":"限制与未核实部分","sources":["S1","S2"]}],
"limitations":"必须在论文披露的边界与既有字段冲突"}。逐项覆盖 review，引用确切代码或原始元数据，不可推测。"""


def grounded(answer, requested, excerpts):
    rows = answer.get("findings") if isinstance(answer, dict) else None
    if not isinstance(rows, list) or len(rows) != len(requested) or not isinstance(answer.get("limitations"), str):
        return False
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] not in requested:
            return False
        refs = row.get("sources")
        if (not isinstance(refs, list) or not refs or not all(isinstance(s, str) and s in excerpts for s in refs)
                or not all(isinstance(row.get(k), str) and row[k].strip() for k in ("finding", "limits"))
                or row.get("basis") not in ("job_record", "versioned_code", "unknown")):
            return False
        ids.add(row["id"])
    return ids == set(requested) and bool(answer["limitations"].strip())


def _request(tool, root, query, excerpts):
    prefix = str(query.get("prefix") or "")
    op = query.get("op")
    if op == "list":
        return tool.list_paths(root, prefix=prefix, contains=str(query.get("contains") or ""), limit=60)
    if op == "search" and str(query.get("query", "")).strip():
        return tool.search(root, str(query["query"]), prefix=prefix, limit=25)
    if op == "read":
        start = int(query.get("start") or 1)
        end = int(query.get("end") or start + 39)
        if not 1 <= start <= end <= start + 199:
            raise ValueError("行号范围无效")
        row = tool.read_lines(root, str(query["path"]), start, end)
        if not row.get("text") or len(row["text"].encode()) > 25000:
            raise ValueError("请缩小行号范围或改用其他证据")
        sid = next((key for key, value in excerpts.items() if value == row), f"S{len(excerpts)+1}")
        excerpts[sid] = row
        return {"id": sid, "path": row["path"]}
    raise ValueError("未知只读操作")


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def trace(root, tool, client_factory, evidence, folder):
    reads, history = {}, []
    for n in range(1, 21):
        if jobs.cancel_requested(root):
            raise InterruptedError("已请求停止")
        payload = {**evidence, "turn": n, "max_turns": 20, "excerpts": reads, "recent_actions": history[-3:]}
        if _size(payload) > 710000:
            raise ValueError("版本溯源上下文超限，不截断原文")
        step = folder / f"step-{n:02d}.json"
        key = fingerprint([SYSTEM, payload])
        saved = read_json(step, {})
        if saved.get("request_hash") == key:
            reply = saved["reply"]
        else:
            emit("review", f"核对处理版本与原始配置 · 第 {n} 步", run_dir=root, phase="validation")
            reply = ask_json(client_factory(), SYSTEM, payload, max_tokens=12288)
            write_json(step, {"request_hash": key, "reply": reply})
        if grounded(reply, evidence["review"], reads):
            used = {s for row in reply["findings"] for s in row["sources"]}
            return reply, {s: reads[s] for s in sorted(used)}
        output = []
        requests = reply.get("requests")
        if isinstance(requests, list):
            for query in requests[:8]:
                try:
                    result = _request(tool, root, query, reads)
                    if _size(result) > 26000:
                        result = {"error": "结果过长，请用更窄的路径或关键词"}
                except (OSError, ValueError, IndexError, AttributeError, TypeError, KeyError) as error:
                    result = {"error": type(error).__name__, "hint": "核对路径、行号和长度；仅支持 list/search/read"}
                output.append({"request": query, "result": result})
        history.append(output or "请用 read 取得可核验原文，最终每一个未解决项必须使用原编号与真实 S 引用。")
    raise ValueError("未形成逐项有据的版本核验记录")


def _scope(receipt):
    return {item["id"]: {"problem": item["finding"], "required": item["test"]}
            for item in receipt["checks"] if item["status"] == "revise"}


def _source_tool(root, best, review_hash, provider):
    if provider == "execution":
        from researchclaw.research_loop.trace_sources import ExecutionSources
        payload = read_json(root / "research_loop/protocol_checks" / review_hash / "evidence.json")
        return ExecutionSources(root,best,payload)
    if provider == "product_versions":
        from researchclaw.data_acquisition import processing_provenance
        return processing_provenance
    raise ValueError("未登记的溯源工具")


def load_verified(root, best):
    path = root / "research_loop/processing_review" / best["node"] / "receipt.json"
    if not path.is_file():
        return None
    data = read_json(path)
    if not data or data.get("best") != best or not data.get("receipt_hash"):
        raise ValueError("产品溯源未绑定当前结果")
    expected = fingerprint({k: v for k, v in data.items() if k != "receipt_hash"})
    if data["receipt_hash"] != expected:
        raise ValueError("产品溯源记录发生变化")
    tool = _source_tool(root,best,data["review_hash"],data.get("provider","product_versions"))
    source = tool.snapshot(root)
    if not source["ok"] or fingerprint(source["hashes"]) != data["sources_hash"]:
        raise ValueError("处理软件来源或作业元数据发生变化")
    prior = read_json(root / "research_loop/protocol_checks" / data["review_hash"] / "check.json")
    if not prior or prior["verdict"] != "revise" or prior["results_sha256"] != best["results_sha256"]:
        raise ValueError("原复核结论或结果已变化")
    if not grounded(data["report"], _scope(prior), data["excerpts"]):
        raise ValueError("存在无来源的处理软件说明")
    for row in data["excerpts"].values():
        if row != tool.read_lines(root, row["path"], row["start"], row["end"]):
            raise ValueError("引用片段与原始来源不一致")
    return data


@tracked_run
def gather_review(*, run_dir, config, receipt, client_factory, provider="product_versions"):
    from researchclaw.pipeline.execution_contract import _tree
    best = _tree(run_dir, config).best()
    if (not best or receipt.get("verdict") != "revise" or not _scope(receipt)
            or receipt["results_sha256"] != best["results_sha256"] or receipt["node"] != best["node"]
            or receipt != read_json(run_dir / "research_loop/protocol_checks" / receipt["input_hash"] / "check.json")):
        raise ValueError("需要同一正式节点待补证的完整复核记录")
    saved = load_verified(run_dir, best)
    if saved:
        return saved
    tool = _source_tool(run_dir,best,receipt["input_hash"],provider)
    sources = tool.snapshot(run_dir) if provider=="execution" else tool.gather(run_dir, config)
    if not sources["ok"]:
        raise ValueError("未能核对版本或原始作业来源，保留失败凭据")
    folder = run_dir / "research_loop/processing_review" / best["node"]
    evidence = {"review": _scope(receipt), "index": sources["index"]}
    report, excerpts = trace(run_dir, tool, client_factory, evidence, folder / receipt["input_hash"])
    record = {"best": best, "review_hash": receipt["input_hash"], "at": now(), "provider":provider,
              "sources_hash": fingerprint(sources["hashes"]), "report": report, "excerpts": excerpts}
    record["receipt_hash"] = fingerprint(record)
    write_json(folder / "receipt.json", record)
    return load_verified(run_dir, best)


def _current_proof(root,best):
    from researchclaw.research_loop.corrigendum import verify_record
    proof = load_verified(root,best)
    if not proof:
        return None
    change = verify_record(root,best)
    if change:
        return {"receipt_hash":change["verification"]["record_sha256"],
                "review_hash":change["record"]["review_hash"]}
    return proof


def queue_changed_evidence(root, job, config, *, client_factory=None):
    """Reopen only a pending revision with new evidence bound to the unchanged formal node."""
    from researchclaw.pipeline.execution_contract import _tree
    from researchclaw.worker import review_state
    if (not job.get("paper_campaign") or not job.get("auto_approve") or job.get("state") != "failed"
            or not job.get("response_review") or jobs.cancel_requested(root) or job.get("replication_hash")):
        return False
    summary = read_json(root / "pipeline_summary.json", {})
    stage = summary.get("final_stage")
    after = read_json(root / "research_loop/response/after.json", {})
    if (stage not in (13,16) or summary.get("final_status")!="failed" or after.get("verdict")!="revise"
            or jobs.read_job(root)!=job or review_state.disposition(root,stage)
            or not review_state.current_failure(root, job, summary)):
        return False
    best = _tree(root, config).best()
    if not best:
        return False
    def changed(proof):
        return bool(proof and proof["receipt_hash"]!=job.get("processing_checked")
                    and proof["review_hash"]==after.get("input_hash"))
    proof = _current_proof(root,best)
    if not changed(proof):
        from researchclaw.llm.client import LLMClient
        from researchclaw.worker.evidence_followup import route
        if not route(run_dir=root, job=job, config=config, after=after,best=best,
                     client_factory=client_factory or (lambda: LLMClient.from_rc_config(config))):
            return False
        proof = _current_proof(root,best)
    if not changed(proof):
        return False
    with jobs._locked(root):
        if (jobs.read_job(root) != job or jobs.cancel_requested(root) or review_state.disposition(root,stage)
                or read_json(root/"pipeline_summary.json")!=summary or not review_state.current_failure(root, job, summary)
                or read_json(root/"research_loop/response/after.json")!=after
                or _tree(root,config).best()!=best or _current_proof(root,best)!=proof):
            return False
        history = jobs.archive_resume_outputs(root, stage)
        write_json(history / "job.json", job)
        write_json(history / "pre_provenance_review.json", after)
        resumed = {k: v for k, v in job.items() if k not in (
            "reason", "started_at", "finished_at", "not_before", "stages_failed", "stages_done")}
        jobs._write(root, {**resumed, "state": "queued", "from_stage": stage, "pid": None,
                           "processing_checked": proof["receipt_hash"], "queued_at": jobs.now(), "updated_at": jobs.now()})
    jobs.append_event(root, "processing_evidence_review", input_hash=proof["receipt_hash"],stage=stage)
    return True


if __name__ == "__main__":
    from researchclaw.llm.client import LLMClient
    from researchclaw.worker.execution import load_job_config
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    run = parser.parse_args().root
    with (run / ".processing-review.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        job = jobs.read_job(run)
        if not job.get("paper_campaign") or job.get("state") not in ("failed", "blocked"):
            raise SystemExit("仅处理已委托的未完成复核")
        cfg = load_job_config(job)
        actual = read_json(run / "research_loop/response/after.json", {})
        receipt = gather_review(run_dir=run, config=cfg, receipt=actual,
                                client_factory=lambda: LLMClient.from_rc_config(cfg))
        print(receipt["receipt_hash"])
