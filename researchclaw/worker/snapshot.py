"""Offline, read-only status report. Requires verified formal evidence, never creates a manuscript."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
import math
from pathlib import Path

from researchclaw.data_acquisition.manifest import Manifest
from researchclaw.pipeline.activity import clean
from researchclaw.research_loop.common import read_json
from researchclaw.research_loop.protocol_check import materials
from researchclaw.worker import jobs
from researchclaw.worker.execution import load_job_config


def snapshot(root, *, verified=None):
    job = jobs.read_job(root)
    if not job or not job.get("paper_campaign"):
        raise ValueError("需要委托项目")
    config = load_job_config(job)
    evidence = materials(root, config)
    base = Path(config.experiment.execution_check.data_base) / "runs" / root.name
    manifest = Manifest(base)
    for item in (manifest, Manifest(base / "prepared")):
        report = item.verify()
        if not report["ok"] or not report["files"]:
            raise ValueError("数据清单未通过完整性检查")
    data = manifest.data
    files = {e["path"]: e for e in data["entries"] if e.get("path")}
    products = {e["hyp3_job_id"] for e in files.values() if e.get("hyp3_job_id")}
    missing = {e["job_id"] for e in data.get("excluded_failures", [])}
    diagnostic = evidence.get("diagnostic", {})
    supplement = [row for key, row in evidence["evidence"].items() if key.startswith("A")]
    best = evidence["best"]
    events = [json.loads(line) for line in (root / "worker_events.jsonl").read_text().splitlines() if line]
    charges = [json.loads(line) for line in (root / "cost_log.jsonl").read_text().splitlines() if line]
    advice = job.get("response_review", {})
    summary = read_json(root / "pipeline_summary.json", {})
    report = {
        "run_id": root.name, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "started": events[0]["at"] if events else None, "finished": job.get("finished_at"),
        "state": job["state"], "stage": summary.get("final_stage"), "reason": clean(job.get("reason", "")),
        "topic": config.research.topic, "question": evidence["scientific_question"],
        "files": len(files), "products": len(products), "excluded": len(missing),
        "bytes": sum(e["bytes"] for e in files.values()), "best": best,
        "metric_table": evidence["results"].get("metrics", {}),
        "diagnostic": {k: diagnostic.get(k) for k in ("assessment", "summary")},
        "supplement": supplement, "limitations": advice.get("disclosures", []),
        "usage": {"records": len(charges), "basis": "run cost_log, including inherited reservations, not invoice",
                  **{k: sum(int(row.get(k) or 0) for row in charges)
                     for k in ("prompt_tokens", "completion_tokens")}},
    }
    if jobs.read_job(root) != job:
        raise ValueError("状态已变化，请重新生成快照")
    # Do not export raw sources, headers, configuration or signed download links.
    if verified is not None:
        verified.update(evidence=evidence, base=base)
    return json.loads(clean(json.dumps(report, ensure_ascii=False, allow_nan=False), 5_000_000))


def esc(value):
    return html.escape(str(value), quote=True)


def table(values):
    return '<table>' + ''.join('<tr><td>' + esc(k) + '</td><td>' + esc(
        format(v, '.7g') if isinstance(v, float) else '—' if v is None else v
    ) + '</td></tr>' for k, v in values.items() if not isinstance(v, (dict, list))) + '</table>'


def render(d):
    best = d["best"]
    key = best["metric_key"]
    comparisons = {}
    for block in d["supplement"]:
        comparisons[block["id"]] = {k: v for k, v in block["values"].items()
                                    if k.endswith("_" + key) and isinstance(v, (float, int))
                                    and not isinstance(v, bool) and math.isfinite(v)}
    # Do not mix duplicate observations across different review questions.
    block_id = max(comparisons, key=lambda name: len(comparisons[name]), default="")
    rows = comparisons.get(block_id, {})
    scale = max([abs(v) for v in rows.values()] + [1e-12])
    labels = {"base_rate_constant": "基率常数模型", "coherence_only_logistic": "仅相干性 · 逻辑回归",
              "remove_wrapped_phase_ablation": "消融 · 去掉缠绕相位", "full_model": "完整模型",
              "phase_randomization_negative_control": "负对照 · 相位随机化",
              "date_block_shuffle_negative_control": "负对照 · 打乱日期块"}
    def display(name):
        stem = name.removesuffix("_" + key)
        return esc(labels.get(stem, stem.replace("_", " ")))
    bars = "".join(f'<div class="bar"><div title="{esc(k)}">{display(k)}</div><div class="track"><i style="width:{100*abs(v)/scale:.3f}%"></i></div>'
                   f'<strong>{v:.5f}</strong></div>' for k, v in sorted(rows.items(), key=lambda item: item[1]))
    facts = [("原始文件", f'{d["files"]:,}'), ("去重产品 ID", d["products"]), ("排除的失败任务", d["excluded"]),
             ("原始文件大小", f'{d["bytes"]/1e9:.2f} GB')]
    cards = "".join(f"<section><span>{k}</span><b>{v}</b></section>" for k, v in facts)
    limits = "".join(f"<li>{esc(line)}</li>" for line in d["limitations"])
    appendix = "".join(f'<details><summary>{esc(row["id"])}</summary><p>{esc(row["limitations"])}</p>'
                       + table(row["values"]) + "</details>" for row in d["supplement"])
    diag = d["diagnostic"]
    direction = {"minimize": "越低越好", "maximize": "越高越好"}.get(best["direction"], "")
    state = f'阶段 {d["stage"]} · {d["state"]}'
    if d["state"] == "failed" and "HTTP 402" in d["reason"]:
        state = f'阶段 {d["stage"]} · API 余额不足，等待复核'
    count_rows = (diag.get("summary") or {}).get("counts_grid_group", {})
    usage = d["usage"]
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>自动科研 · 实验记录</title><style>
*{box-sizing:border-box}body{margin:0;color:#15343c;background:#eff4f2;font:16px/1.7 system-ui,sans-serif}
main{max-width:1050px;margin:auto;padding:42px clamp(15px,5vw,70px) 65px;background:white}
header{border-top:5px solid #126b63;padding-top:15px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;color:#14685e;font-weight:700}
h1{font-size:clamp(24px,4vw,37px);line-height:1.38;margin:32px 0 14px;letter-spacing:-.02em}
h2{font-size:21px;margin:34px 0 12px;border-bottom:1px solid #c5d8d6;padding-bottom:7px}
p{margin:12px 0;overflow-wrap:anywhere}.warn{background:#fff4de;padding:14px 18px;border-left:4px solid #b4751f;color:#704015}
aside{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:24px}
section{padding:14px;background:#eef6f3;border-radius:6px}b{font-size:24px;display:block}
small,span{color:#486769;font-size:14px}strong{font-variant-numeric:tabular-nums}
.bar{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(80px,1fr) 73px;align-items:center;gap:12px;padding:8px 0;font-size:14px;overflow-wrap:anywhere}
.track{background:#ecf0ef}i{display:block;background:#168276;height:14px;border-radius:2px}
table{border-collapse:collapse;width:100%;font-size:14px;overflow-wrap:anywhere;table-layout:fixed}td{border-bottom:1px solid #e1ebea;padding:7px}
td+td{text-align:right;font-variant-numeric:tabular-nums}summary{cursor:pointer;color:#126b63;padding:9px 0;font-weight:650}
details{border-bottom:1px solid #e1ebea}li{margin:7px 0}footer{padding-top:26px;overflow-wrap:anywhere}
@media(max-width:640px){aside{grid-template-columns:1fr 1fr}.bar{grid-template-columns:1fr 70px}.bar div:first-child{grid-column:1/-1}}
@media print{main{padding:0}body{font-size:11pt}.bar,section,li{break-inside:avoid}*{print-color-adjust:exact}}
</style><main>""" + f"""
<header>自动科研 / 实验记录 <small>{esc(d["run_id"])}</small></header>
<h1>{esc(d["topic"])}</h1><p>{esc(d["question"])}</p>
<div class="warn"><strong>{esc(state)}</strong><br>本页展示运行证据与事后补充分析。请按下方限制解读，不代表审稿或录用结论。</div>
<aside>{cards}</aside>
<h2>01　主指标与对照</h2><p>{esc(key)} · {direction} · 正式节点 {esc(best["node"])} 的记录值为 <strong>{best["metric"]:.6f}</strong></p>
<small>以下对照来自补充验证 {esc(block_id)}，原始键名见第 04 节。数值差异须结合划分、区间和执行偏差解释。</small>
{bars or '<p>暂无已核验的补充对照。</p>'}
<details><summary>正式结果的指标原表</summary>{table(d["metric_table"])}</details>
<h2>02　独立只读诊断</h2><p>{esc(diag.get("assessment") or "未完成")}</p>{table(count_rows)}
<h2>03　补证前的审查意见</h2><p>以下为当时的原始记录。第 02 节和第 04 节分别展示之后的独立诊断和补证。是否充分仍以最终复审为准。</p><ul>{limits}</ul>
<h2>04　补证记录</h2><p>点击展开各项标量、缺失说明与限制。完整明细保存在原始证据及 JSON 快照中。</p>{appendix}
<h2>05　来源核对</h2>
<p>已核对原始和预处理数据清单、正式结果文件、代码与数据回执。文件数量和产品数均不等于统计独立样本数。</p>
<small>成本日志共 {usage["records"]} 条，包含继承的调研用量。输入 {usage["prompt_tokens"]:,} tokens，输出 {usage["completion_tokens"]:,} tokens。日志不等于账单。</small>
<footer><small>结果 SHA-256　{esc(best["results_sha256"])}<br>快照时间　{esc(d["created"])}</small></footer></main></html>"""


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
    (args.destination / "snapshot.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.bundle:
        from researchclaw.worker.bundle import export_bundle
        export_bundle(args.root, args.destination, **verified)
    print(data["run_id"], data["files"], data["state"])


if __name__ == "__main__":
    main()
