"""Offline, read-only status report. Expose results only when verified. Never create a manuscript."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
import math
from pathlib import Path
import re

from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.pipeline.activity import clean
from researchclaw.research_loop.common import read_json
from researchclaw.research_loop.protocol_check import materials
from researchclaw.worker import jobs
from researchclaw.worker.execution import load_job_config


def _log(root, name):
    path = root / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def implementation_record(root, job, summary):
    """Separate a failed implementation, a dry-run signal and an independent model recommendation."""
    from researchclaw.worker.implementation_progress import progress
    from researchclaw.data_acquisition.download import sha256_file

    if (
        job.get("state") != "failed"
        or summary.get("final_stage") != 10
        or summary.get("run_id") != root.name
        or summary.get("final_status") != "failed"
    ):
        return None
    record = {
        "attempts": job.get("attempts"),
        "controller_repairs": len(job.get("campaign_repairs", [])),
        "implementation": progress(root),
        "evidence": {},
    }
    files = ["pipeline_summary.json", "stage-10/decision.json", "prep/record.json"]
    accepted = {"action", "cause", "correction", "verification", "evidence"}
    finished = job.get("finished_at", "")
    votes = []
    for path in (root / "failure_reviews").glob("*/decision.json"):
        decision = read_json(path)
        if (
            not finished
            or path.resolve() != root.resolve() / path.relative_to(root)
            or not re.fullmatch("[0-9a-f]{64}", path.parent.name)
            or not isinstance(decision, dict)
            or decision.get("input_hash") != path.parent.name
            or decision.get("stage") != 10
            or decision.get("action") not in ("repair", "redesign", "halt")
            or not all(isinstance(decision.get(k), str) and decision[k] for k in accepted)
        ):
            continue
        try:
            if datetime.fromisoformat(decision["at"]) < datetime.fromisoformat(finished):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        for attempt in path.parent.glob("attempt-*.json"):
            raw = read_json(attempt)
            if isinstance(raw, dict) and all(raw.get(k) == decision[k] for k in accepted):
                votes.append((decision, path, attempt))
                break
    if len(votes) == 1:
        decision, path, attempt = votes[0]
        record["diagnosis"] = {k: decision[k] for k in ("action", "cause", "at")}
        files.extend([str(f.relative_to(root)) for f in (path, attempt)])
    validation = root / "stage-10/experiment/.rc-validation"
    if (validation / "execution.json").is_file():
        import hashlib
        import yaml
        from researchclaw.pipeline.execution_contract import inspect_reports

        log = read_json(validation / "execution.json", {})
        if log.get("validation_stop"):
            report = validation / "validation_stop.json"
            if sha256_file(report) != log["validation_stop"]["sha256"]:
                raise ValueError("停止信号与试跑报告不符")
            record["trial_veto"] = True
            files.append(report.relative_to(root).as_posix())
        else:
            # Legacy workers did not retain a detached dry-run receipt. Never
            # assign a candidate's score to the project or mark it as a formal stop.
            candidates = [
                validation / "sandbox" / name
                for name in ("_docker_project_2", "_project_2")
                if (validation / "sandbox" / name).is_dir()
            ]
            if len(candidates) == 1:
                plan = yaml.safe_load((root / "stage-09/exp_plan.yaml").read_text())
                item, reason, _ = inspect_reports(candidates[0], validation, plan, full=False)
                if item and reason:
                    path = candidates[0] / item[0]
                    if sha256_file(path) != hashlib.sha256(item[1]).hexdigest():
                        raise ValueError("试跑输出在核查中变化")
                    record["trial_veto"] = True
                    files.append(path.relative_to(root).as_posix())
    for name in files:
        path = root / name
        if path.is_file():
            if path.resolve() != root.resolve() / name:
                raise ValueError("快照证据路径异常")
            record["evidence"][name] = sha256_file(path)
    return record


def snapshot(root, *, verified=None):
    from researchclaw.pipeline.result_checks import scientific_stop
    from researchclaw.worker.outcome import _stop_receipt

    job = jobs.read_job(root)
    if (
        not job
        or not job.get("paper_campaign")
        or root.is_symlink()
        or job.get("run_id", root.name) != root.name
    ):
        raise ValueError("需要原始委托项目")
    config = load_job_config(job)
    base = Path(config.experiment.execution_check.data_base) / "runs" / root.name
    stop = _stop_receipt(root) if scientific_stop(root) else None
    evidence = {}
    if not stop and (root / "experiment_tree/best.json").exists():
        evidence = materials(root, config)
    delivery = None
    if job.get("state") == "completed":
        from researchclaw.pipeline.stage_impls._loop_publication import verify_delivery

        if not evidence:
            raise ValueError("已完成项目缺少可核验的正式结果")
        delivery = verify_delivery(root)
    manifest = Manifest(base)
    prepared = Manifest(base / "prepared")
    for item in (manifest, prepared):
        if not item.path.exists() and not evidence:
            continue
        report = item.verify()
        if not report["ok"] or not report["files"]:
            raise ValueError("数据清单未通过完整性检查")
    data = manifest.data
    files = {e["path"]: e for e in data["entries"] if e.get("path")}
    diagnostic = evidence.get("diagnostic", {})
    supplement = [row for key, row in evidence.get("evidence", {}).items() if key.startswith("A")]
    events = _log(root, "worker_events.jsonl")
    charges = _log(root, "cost_log.jsonl")
    advice = job.get("response_review") or {}
    summary = read_json(root / "pipeline_summary.json", {})
    brief = read_json(root / "research_brief.json", {}) or job.get("brief") or {}
    current = read_json(root / "research_loop/state.json", {})
    final_review = read_json(root / "research_loop/response/review.json", {})
    if not final_review and current.get("status") in ("write", "pivot", "stop"):
        final_review = {"decision": current["status"], "assessment": current.get("reason", "")}
    report = {
        "version": 2,
        "run_id": root.name,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "started": events[0].get("at") if events else job.get("started_at"),
        "finished": job.get("finished_at"),
        "state": job["state"],
        "stage": summary.get("final_stage"),
        "reason": clean(job.get("reason", "")),
        "topic": brief.get("topic") or config.research.topic,
        "question": evidence.get("scientific_question") or brief.get("scientific_question", ""),
        "files": len(files),
        "prepared_files": sum(bool(e.get("path")) for e in prepared.data["entries"]),
        "excluded": len(data.get("excluded_failures", [])),
        "bytes": sum(e["bytes"] for e in files.values()),
        "best": evidence.get("best"),
        "stop": stop,
        "delivery": delivery,
        "metric_table": {
            r["path"]: r["value"]
            for k, r in evidence.get("evidence", {}).items()
            if k.startswith("R") and "path" in r and "value" in r
        },
        "diagnostic": {k: diagnostic.get(k) for k in ("assessment", "summary")},
        "supplement": supplement,
        "limitations": advice.get("disclosures", []),
        "final_review": final_review,
        "evidence_verdict": read_json(root / "research_loop/response/after.json", {}).get("verdict"),
        "usage": {
            "records": len(charges),
            "basis": "conservative usage log including inherited reservations, not invoice",
            **{
                k: sum(int(row.get(k) or 0) for row in charges)
                for k in ("prompt_tokens", "completion_tokens")
            },
        },
    }
    if jobs.read_job(root) != job:
        raise ValueError("状态已变化，请重新生成快照")
    process = implementation_record(root, job, summary)
    if process:
        report["implementation_record"] = process
    if verified is not None:
        verified.update(evidence=evidence, base=base)

    def public(value):
        if isinstance(value, dict):
            return {clean(str(k), 500): public(v) for k, v in value.items()}
        if isinstance(value, list):
            return [public(v) for v in value]
        return clean(value, 20000) if isinstance(value, str) else value

    return public(report)


def esc(value):
    return html.escape(str(value), quote=True)


def table(values):
    return (
        "<table>"
        + "".join(
            "<tr><td>"
            + esc(k)
            + "</td><td>"
            + esc(format(v, ".7g") if isinstance(v, float) else "—" if v is None else v)
            + "</td></tr>"
            for k, v in values.items()
            if not isinstance(v, (dict, list))
        )
        + "</table>"
    )


def comparison_rows(d):
    key = d["best"]["metric_key"]
    comparisons = {}
    for block in d["supplement"]:
        comparisons[block["id"]] = {
            k: v
            for k, v in block["values"].items()
            if k.endswith("_" + key)
            and isinstance(v, (float, int))
            and not isinstance(v, bool)
            and math.isfinite(v)
        }
    # Do not mix duplicate observations across different review questions.
    block_id = max(comparisons, key=lambda name: len(comparisons[name]), default="")
    rows = comparisons.get(block_id, {})
    series = [(k, k.removesuffix("_" + key), v) for k, v in sorted(rows.items())]
    return block_id, series


def render(d):
    best = d.get("best")
    headline = "运行记录"
    bars = ""
    measurement = "当前没有通过核验的正式主指标。"
    binding = ""
    if best:
        direction = {"minimize": "越低越好", "maximize": "越高越好"}.get(best["direction"], "")
        measurement = (
            f"{esc(best['metric_key'])} · {direction} · 节点 {esc(best['node'])}"
            f" 的记录值为 <strong>{best['metric']:.6g}</strong>"
        )
        binding = "结果 SHA-256　" + esc(best["results_sha256"])
        block_id, series = comparison_rows(d)
        scale = max([abs(v) for _, _, v in series] + [1e-12])
        if series:
            bars = f"<p>补充记录 {esc(block_id)} 中与指标同名的标量，中心线为零。请结合原始键名、单位与适用范围解读。</p>"
            for key, label, value in series:
                width = abs(value) / scale * 50
                left = 50 - width if value < 0 else 50
                bars += (
                    f'<div class="bar"><div title="{esc(key)}">{esc(label)}</div>'
                    f'<div class="track"><i style="margin-left:{left:.3f}%;width:{width:.3f}%"></i></div>'
                    f"<strong>{value:.6g}</strong></div>"
                )
    if d.get("delivery"):
        headline = "已核验交付文件"
    elif d.get("stop"):
        headline = "正式实验触发停止条件"
        binding = "停止回执 SHA-256　" + esc(d["stop"]["results_sha256"])
    elif (d.get("final_review") or {}).get("decision") == "stop":
        headline = "独立评审决定停止"
    facts = [
        ("原始文件", f"{d['files']:,}"),
        ("已准备文件", d.get("prepared_files", "—")),
        ("排除记录", d["excluded"]),
        ("原始文件大小", f"{d['bytes'] / 1e9:.3g} GB"),
    ]
    cards = "".join(f"<section><span>{k}</span><b>{esc(v)}</b></section>" for k, v in facts)
    limits = "".join(f"<li>{esc(line)}</li>" for line in d["limitations"])
    appendix = "".join(
        f"<details><summary>{esc(row['id'])}</summary><p>{esc(row.get('limitations', ''))}</p>"
        + table(row["values"])
        + "</details>"
        for row in d["supplement"]
    )
    diag = d["diagnostic"]
    reason = (d.get("stop") or {}).get("reason") or d.get("reason") or ""
    if "HTTP 402" in reason:
        reason = "模型服务余额不足，等待账户恢复"
    state = f"阶段 {d.get('stage') or '—'} · {d['state']} · {headline}"
    review = d.get("final_review") or {}
    conclusion = ""
    if review:
        conclusion = (
            f"<h2>独立审查记录</h2><p>证据复核 {esc(d.get('evidence_verdict') or '未登记')}，"
            f"最终决定 {esc(review.get('decision') or '未登记')}。</p>"
            f"<p>{esc(review.get('assessment') or '')}</p>"
        )
    usage = d["usage"]
    progress = d.get("implementation_record")
    process = ""
    if progress:
        detail = progress.get("implementation") or {}
        counts = {
            "执行进程启动次数": progress.get("attempts"),
            "控制器技术恢复次数": progress.get("controller_repairs"),
        }
        try:
            span = datetime.fromisoformat(d["finished"]) - datetime.fromisoformat(d["started"])
            if span.total_seconds() >= 0:
                hours, seconds = divmod(int(span.total_seconds()), 3600)
                counts["项目执行历时（含等待）"] = f"{hours} 小时 {seconds // 60} 分钟"
        except (KeyError, TypeError, ValueError):
            pass
        if detail:
            counts.update(
                {
                    "已合并方法任务": f"{detail['merged']}/{detail['methods']}",
                    "集成修复任务数": detail["integration_repairs"],
                }
            )
        state = "阶段 10 · 实现未通过验收"
        process = (
            "<h2>执行记录</h2>"
            + table(counts)
            + "<small>历时从项目执行开始计算，包含数据获取、等待和返修，不代表 GPU 用时。</small>"
        )
        if progress.get("trial_veto"):
            reason = "保留的试跑报告含准入停止信号。试跑中的分数不能作为正式实验结果。"
        else:
            reason = "本次实现未通过整体验收，查看下方记录核对失败原因。"
        if d.get("reason"):
            process += (
                "<details><summary>执行进程记录的失败原因</summary><p>" + esc(d["reason"]) + "</p></details>"
            )
        diagnosis = progress.get("diagnosis")
        if diagnosis:
            advice = {"repair": "技术修复", "redesign": "重新设计", "halt": "停止"}[diagnosis["action"]]
            process += (
                "<h2>独立故障诊断</h2><p><strong>模型建议"
                + advice
                + "</strong></p><p>"
                + esc(diagnosis["cause"])
                + "</p><small>以上为诊断模型意见，未作为正式科研结论。</small>"
            )
    return (
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>自动科研 · 实验记录</title><style>
*{box-sizing:border-box}body{margin:0;color:#15343c;background:#eff4f2;font:16px/1.7 system-ui,sans-serif}
main{max-width:1050px;margin:auto;padding:42px clamp(15px,5vw,70px) 65px;background:white}
header{border-top:5px solid #126b63;padding-top:15px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;color:#14685e;font-weight:700}
h1{font-size:clamp(24px,4vw,37px);line-height:1.38;margin:32px 0 14px;letter-spacing:-.02em}
h2{font-size:21px;margin:34px 0 12px;border-bottom:1px solid #c5d8d6;padding-bottom:7px}
p{margin:12px 0;overflow-wrap:anywhere}.warn{background:#fff4de;padding:14px 18px;border-left:4px solid #b4751f;color:#704015}
aside{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:24px}
section{padding:14px;background:#eef6f3;border-radius:6px}b{font-size:24px;display:block}p b{display:inline;font-size:16px}
small,span{color:#486769;font-size:14px}strong{font-variant-numeric:tabular-nums}
.bar{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(80px,1fr) 73px;align-items:center;gap:12px;padding:8px 0;font-size:14px;overflow-wrap:anywhere}
.track{background:linear-gradient(to right,#ecf0ef 49.7%,#78918c 49.7%,#78918c 50.3%,#ecf0ef 50.3%)}i{display:block;background:#168276;height:14px;border-radius:2px}
table{border-collapse:collapse;width:100%;font-size:14px;overflow-wrap:anywhere;table-layout:fixed}td{border-bottom:1px solid #e1ebea;padding:7px}
td+td{text-align:right;font-variant-numeric:tabular-nums}summary{cursor:pointer;color:#126b63;padding:9px 0;font-weight:650}
details{border-bottom:1px solid #e1ebea}li{margin:7px 0}footer{padding-top:26px;overflow-wrap:anywhere}
@media(max-width:640px){aside{grid-template-columns:1fr 1fr}.bar{grid-template-columns:1fr 70px}.bar div:first-child{grid-column:1/-1}}
@media print{main{padding:0}body{font-size:11pt}.bar,section,li{break-inside:avoid}*{print-color-adjust:exact}}
</style>"""
        + (
            """<style>@media print{
body{font-size:10.5pt;line-height:1.5}header{padding-top:8px}
h1{font-size:20pt;margin:18px 0 10px}h2{font-size:14pt;margin:16px 0 7px;padding-bottom:4px}
p{margin:6px 0}aside{margin-top:12px}section{padding:8px}td{padding:4px}
small,span,table{font-size:9.5pt}footer{padding-top:14px}details:not([open]){display:none}
}</style>"""
            if progress
            else ""
        )
        + "<main>"
        + f"""
<header>自动科研 / 实验记录 <small>{esc(d["run_id"])}</small></header>
<h1>{esc(d["topic"])}</h1><p>{esc(d["question"])}</p>
<div class="warn"><strong>{esc(state)}</strong><br>{esc(reason)}<br>本页记录内部核验结果，不代表期刊录用。</div>
<aside>{cards}</aside>{process}
<h2>实测结果</h2><p>{measurement}</p>{bars}
{("<details><summary>正式结果中的标量</summary>" + table(d["metric_table"]) + "</details>") if best else ""}
{conclusion}
{("<h2>独立只读诊断</h2><p>" + esc(diag["assessment"]) + "</p>" + table(diag.get("summary") or {})) if diag.get("assessment") else ""}
{("<h2>原审查意见中的限制</h2><ul>" + limits + "</ul>") if limits else ""}
{("<h2>补充记录</h2>" + appendix) if appendix else ""}
<h2>来源与用量</h2>
<p>数量来自已核验的数据清单。文件数量不等于独立样本数，未登记的文件不计入。</p>
<small>成本日志共 {usage["records"]} 条，包含继承的调研用量。输入 {usage["prompt_tokens"]:,} tokens，输出 {usage["completion_tokens"]:,} tokens。日志不等于账单。</small>
<footer><small>{binding}<br>快照时间　{esc(d["created"])}</small></footer></main></html>"""
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--bundle", action="store_true", help="package registered code, results and receipts")
    args = parser.parse_args()
    if args.destination.resolve().is_relative_to(args.root.resolve()):
        raise ValueError("快照只能导出到运行目录之外")
    verified = {}
    data = snapshot(args.root, verified=verified)
    args.destination.mkdir(parents=True, exist_ok=True)
    (args.destination / "index.html").write_text(render(data), encoding="utf-8")
    (args.destination / "snapshot.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if args.bundle:
        from researchclaw.worker.bundle import export_bundle

        export_bundle(args.root, args.destination, **verified)
    print(data["run_id"], data["files"], data["state"])


if __name__ == "__main__":
    main()
