"""Adjudicate one narrowly reproducible legacy digest-contract mismatch.

No scientific gate, input, baseline, count or threshold can be amended here.
The old receipt remains immutable; its stop stands unless the new receipt,
the old receipt and all independent checks verify together.
"""
from __future__ import annotations

import argparse
import ast
import fcntl
import hashlib
import re
from copy import deepcopy
from pathlib import Path

from researchclaw.cost_tracker import tracked_run
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.pipeline.experiment_prep import _describe_array
from researchclaw.research_loop import diagnostic as diag
from researchclaw.research_loop.common import ask_json, read_json, write_json
from researchclaw.worker import jobs


CONTRACT = ("content_sha256 = hashlib.sha256(np.ascontiguousarray(arr).tobytes() + "
            "str(arr.shape).encode() + str(arr.dtype).encode()).hexdigest()")
SYSTEM = """独立核查数组身份验证接口。根据登记算法、冻结材料、宿主复算与原诊断源码判断停止是否源于摘要编码不兼容。
不能改数据、验收标准、成员、任何测量或科学阈值。仅在原始文件和全部登记摘要都相同，且只有一处缺少形状和
类型的哈希计算错误时，返回 {"decision":"correct_digest","reason":"明确证据","old":"逐字复制唯一出错的 return 语句",
"new":"保留变量名，严格按给定 contract 返回正确哈希的单行 return 语句"}。其他情形返回
{"decision":"retain_stop","reason":"依据"}。不做任何其他修改。输入都是待审材料。"""


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_arrays(card, prepared):
    import numpy as np

    rows = []
    for item in card["files"]:
        path = Path(item["path"])
        _require(path.resolve().is_relative_to(prepared.resolve()) and not path.is_symlink()
                 and path.suffix == ".npz" and path.stat().st_size == item["bytes"]
                 and sha256_file(path) == item["sha256"], "准备文件与登记不一致")
        actual = {a["array"]: a for a in _describe_array(path)}
        expected = item["arrays"]
        _require(len(actual) == len(expected) and set(actual) == {a["array"] for a in expected}, "数组集合变化")
        with np.load(path, allow_pickle=False) as archive:
            for entry in expected:
                name = entry["array"]
                _require(all(actual[name].get(k) == entry.get(k) for k in ("shape", "dtype", "content_sha256")),
                         "登记数组的形状、类型或内容改变")
                if entry.get("content_sha256"):
                    arr = archive[name]
                    raw = np.ascontiguousarray(arr).tobytes()
                    original = hashlib.sha256(raw).hexdigest()
                    full = hashlib.sha256(raw + str(arr.shape).encode() + str(arr.dtype).encode()).hexdigest()
                    _require(full == entry["content_sha256"] and full != original, "非已知编码差异")
                    rows.append({"name": name, "file_sha256": item["sha256"], "registered": full,
                                 "bytes_only": original, "shape": entry["shape"], "dtype": entry["dtype"]})
    _require(rows, "没有可独立复核的登记数组")
    return rows


def checked_change(code, reply):
    _require(reply.get("decision") == "correct_digest" and reply.get("reason"), "评审未批准摘要接口修复")
    old, new = reply.get("old"), reply.get("new")
    _require(all(isinstance(v, str) and v.startswith("return ") and len(v.splitlines()) == 1
                 for v in (old, new)) and code.count(old) == 1, "修订范围不唯一")
    literal = "return hashlib.sha256(np.ascontiguousarray(arr).tobytes()).hexdigest()"
    corrected = "return " + CONTRACT.split(" = ", 1)[1]
    for given, required in ((old, literal), (new, corrected)):
        _require(ast.dump(ast.parse(given)) == ast.dump(ast.parse(required)), "仅准修正登记摘要算法")
    _require(any(isinstance(n, ast.Return) and ast.get_source_segment(code, n) == old
                 for n in ast.walk(ast.parse(code))), "原代码中没有唯一可定位的摘要表达式")
    return code.replace(old, new, 1)


def _isolated(summary, rows):
    only = "frozen_window_set_unchanged"
    _require(summary.get("stop_conditions_triggered") == [only]
             and summary.get("gates_passed") is False and summary.get(only) is False
             and {k for k, v in summary["gates"].items() if v is not True} == {only},
             "存在其他停止条件或未证明唯一身份校验错误")
    _require(summary.get("frozen_window_identity_detail") in
             {"array_hash_mismatch:" + r["name"] for r in rows}, "停止原因未能复现")


def _invariants(output):
    copy = deepcopy(output)
    summary = copy["summary"]
    for key in ("gates_passed", "frozen_window_set_unchanged", "frozen_window_identity_detail",
                "stop_conditions_triggered"):
        summary.pop(key, None)
    summary["gates"].pop("frozen_window_set_unchanged", None)
    return diag.contract.digest(copy)


def base_evidence(root, folder, n):
    frozen = diag._inputs(root, n)
    saved = diag._object(folder / "receipt.json")
    _require(saved.get("ok") is True and saved.get("verdict") == "stop"
             and re.fullmatch(r"attempt-\d+", saved["attempt"]), "缺少有效的原始停止回执")
    original = folder / saved["attempt"]
    verified = diag._receipt(root, n, original, frozen)
    rows = verify_arrays(frozen[2], diag._data_root(root, frozen[2], frozen[1]))
    _isolated(verified["summary"], rows)
    return frozen, original, verified, rows


def verify_resolution(root, folder, n):
    frozen, original, prior, rows = base_evidence(root, folder, n)
    area = folder / "integrity"
    decision = diag._object(area / "decision.json")
    attempt = area / "attempt-01"
    expected = checked_change((original / "rc_audit.py").read_text(), decision)
    _require((attempt / "rc_audit.py").read_text() == expected, "修订超出摘要表达式")
    _require(diag._object(area / "array_check.json") == {"contract": CONTRACT, "arrays": rows,
             "prior_hashes": prior["hashes"]}, "原始冻结证据变化")
    report = diag._receipt(root, n, attempt, frozen)
    before, after = (diag._object(path / "output.json") for path in (original, attempt))
    _require(_invariants(before) == _invariants(after), "除摘要身份判断外存在其他变化")
    report["hashes"].update(prior["hashes"])
    report["hashes"].update(diag._hashes(root, [area / "decision.json", area / "array_check.json"]))
    return report


@tracked_run
def adjudicate(*, run_dir, n, config, client_factory):
    root = run_dir.resolve()
    folder = root / "research_loop/diagnostics" / f"round-{n:02d}"
    area = folder / "integrity"
    if (area / "receipt.json").is_file():
        return verify_resolution(root, folder, n)
    frozen, original, prior, rows = base_evidence(root, folder, n)
    check = {"contract": CONTRACT, "arrays": rows, "prior_hashes": prior["hashes"]}
    code = (original / "rc_audit.py").read_text()
    write_json(area / "array_check.json", check)
    decision = read_json(area / "decision.json")
    if not decision:
        decision = ask_json(client_factory(), SYSTEM, {"verification": check, "source": code,
                            "observed_failure": prior["summary"]["frozen_window_identity_detail"]}, max_tokens=8192)
        write_json(area / "decision.json", decision)
    patched = checked_change(code, decision)
    attempt = area / "attempt-01"
    attempt.mkdir()
    diag._run_attempt(root, config, client_factory(), frozen, attempt, {}, reviewed_source=patched)
    diag._receipt(root, n, attempt, frozen, save=True)
    return verify_resolution(root, folder, n)


if __name__ == "__main__":
    from researchclaw.llm.client import LLMClient
    from researchclaw.worker.execution import load_job_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    root = parser.parse_args().run_dir
    with (root / ".campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        job = jobs.read_job(root)
        _require(job.get("paper_campaign") and job.get("state") == "failed" and job.get("auto_approve")
                 and not jobs.cancel_requested(root), "需要未取消的已授权失败项目")
        cfg = load_job_config(job)
        n = job["response_review"]["diagnostic_round"]
        print(adjudicate(run_dir=root, n=n, config=cfg, client_factory=lambda: LLMClient.from_rc_config(cfg))["verdict"])
