"""Export a local verification bundle, intentionally excluding raw data and machine configs."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from researchclaw.pipeline.experiment_tree import ExperimentTree
from researchclaw.research_loop.supplement import _accepted_files


def safe_member(name, raw):
    if (
        "\\" in name
        or Path(name).is_absolute()
        or ".." in Path(name).parts
        or any(part.startswith(".") for part in Path(name).parts)
    ):
        raise ValueError("不允许打包隐藏文件或目录外文件")
    if re.search(
        rb"(?:gh[pousr]_[a-zA-Z0-9]{15,}|github_pat_[a-zA-Z0-9_]{15,}|sk-[a-zA-Z0-9_-]{15,}|"
        rb"(?i:bearer\s+[a-z0-9_.-]{12,}|[?&](?:token|x-amz-signature|signature|sig)=))",
        raw,
    ):
        raise ValueError("打包文件疑似包含凭据，已停止")
    if any(
        value.encode() in raw
        for key, value in os.environ.items()
        if len(value) >= 8 and any(k in key.lower() for k in ("password", "secret", "token", "api_key"))
    ):
        raise ValueError("打包文件匹配环境凭据，已停止")


def export_bundle(root, destination, evidence, base):
    """Never infer experiment success from a file being present."""
    from researchclaw.worker import jobs
    from researchclaw.ideation.store import fingerprint
    from researchclaw.worker.snapshot import render, implementation_record
    from researchclaw.worker.outcome import _stop_receipt
    from researchclaw.pipeline.experiment_tree import result_path
    from researchclaw.research_loop.common import read_json

    job = jobs.read_job(root) or {}
    if not job.get("paper_campaign") or job.get("state") in jobs.ACTIVE_STATES:
        raise ValueError("只能打包已经结束的委托项目")
    best = evidence.get("best")
    members = {}

    def add(name, raw):
        safe_member(name, raw)
        if name in members:
            raise ValueError("重复打包路径")
        members[name] = raw

    def local(directory, name):
        path = directory / name
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError("证据文件缺失或路径无效")
        return path.read_bytes()

    snapshot = local(destination, "snapshot.json")
    data = json.loads(snapshot)
    page = local(destination, "index.html")
    if (
        data["run_id"] != root.name
        or data.get("best") != best
        or data["state"] != job.get("state")
        or render(data).encode() != page
    ):
        raise ValueError("快照与本次项目不符")
    add("index.html", page)
    add("snapshot.json", snapshot)
    if data.get("implementation_record"):
        current = implementation_record(root, job, read_json(root / "pipeline_summary.json", {}))
        if not current or current["evidence"] != data["implementation_record"].get("evidence"):
            raise ValueError("实施失败记录在快照后发生变化")
        for name, checksum in current["evidence"].items():
            raw = local(root, name)
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError("实施失败凭据与快照不一致")
            target = "diagnostic/validation_stop.json" if "/.rc-validation/" in name else name
            add(target, raw)
    if best:
        tree = ExperimentTree(root, best["direction"])
        if tree.best() != best:
            raise ValueError("正式结果已变化")
        files = _accepted_files(tree, best["commit"], evidence["evidence"]["E1"]["code_hash"])
        for name, text in files.items():
            add("experiment/" + name, text.encode())
        measured = local(root, best["results_path"])
        if hashlib.sha256(measured).hexdigest() != best["results_sha256"]:
            raise ValueError("正式结果与节点哈希不符")
        add("experiment/results.json", measured)
        add("experiment_tree/best.json", local(root, "experiment_tree/best.json"))
        for category in ("addendum", "diagnostic"):
            for name, expected in (evidence.get(category) or {}).get("hashes", {}).items():
                if name in members or not name.startswith(
                    ("research_loop/addendum/", "research_loop/diagnostics/")
                ):
                    continue
                raw = local(root, name)
                if hashlib.sha256(raw).hexdigest() != expected:
                    raise ValueError("补证文件已变化")
                add(name, raw)
    if data.get("stop"):
        stop = _stop_receipt(root)
        if stop != data["stop"] or best:
            raise ValueError("停止证据与快照不符")
        add("scientific_stop.json", local(root, "scientific_stop.json"))
        declaration = read_json(root / "scientific_stop.json")
        source = declaration.get("source", "results.json")
        name = (result_path(root, stop["node"]).parent / source).relative_to(root).as_posix()
        raw = local(root, name)
        if hashlib.sha256(raw).hexdigest() != stop["results_sha256"]:
            raise ValueError("停止证据发生变化")
        add("diagnostic/results.json", raw)
    if data.get("delivery"):
        from researchclaw.pipeline.stage_impls._loop_publication import verify_delivery

        if verify_delivery(root) != data["delivery"]:
            raise ValueError("交付清单与快照不符")
        add("publication/manifest.json", local(root, "deliverables/paper_manifest.json"))
    for name in (
        "stage-09/exp_plan.yaml",
        "stage-09/experiment_spec.json",
        "stage-09/data_plan.json",
        "prep/dataset_card.json",
        "prep/workspace/prepare.py",
        "research_loop/charter.json",
        "research_loop/results.tsv",
        "research_loop/state.json",
        "stage-14/analysis.md",
        "stage-14/analysis_binding.json",
        "stage-14/analysis_model.json",
        "research_loop/response/after.json",
        "research_loop/response/review.json",
        "stage-16/protocol_check.json",
    ):
        if (root / name).is_file():
            add(name, local(root, name))
    for name in ("data_manifest.json", "prepared/data_manifest.json"):
        if (base / name).is_file():
            add("data/" + name, local(base, name))
    if (destination / "closeout.json").exists():
        from researchclaw.worker.closeout import verified_record

        record, inputs = verified_record(destination, data)
        add("closeout.json", local(destination, "closeout.json"))
        area = "reviews/" + record["input_hash"]
        for file in (
            "evidence.json",
            *(f"{k}-{record['attempt']}.json" for k in ("draft", "review", "binding")),
        ):
            add("review/" + file, local(destination, area + "/" + file))
        if (destination / "report.pdf").exists():
            from researchclaw.worker.report_pdf import document

            binding = read_json(destination / "report_binding.json", {})
            pdf = local(destination, "report.pdf")
            if (
                binding.get("record_hash") != fingerprint(record)
                or binding.get("tex_hash") != fingerprint(document(data, record))
                or binding.get("pdf_sha256") != hashlib.sha256(pdf).hexdigest()
            ):
                raise ValueError("停止报告 PDF 版本不符")
            add("report.pdf", pdf)
            add("report_binding.json", local(destination, "report_binding.json"))
    if jobs.read_job(root) != job:
        raise ValueError("打包过程中项目已变化")

    readme = """本地核验包

从 index.html 查看状态。snapshot.json 保存结构化记录。只有通过正式结果校验时才包含 experiment/ 和对应节点。
如有 diagnostic/results.json，该文件只用于核对停止记录。内部停止报告不能代替经核验的稿件。
原始数据和预处理数组不随包分发。数据清单保留本机路径，不能脱离原始挂载独立运行。
请仅在隔离沙箱复核程序。使用 sha256sum -c SHA256SUMS 可核对文件一致性。
"""
    add("README.txt", readme.encode())
    sums = "".join(
        f"{hashlib.sha256(value).hexdigest()}  {name}\n" for name, value in sorted(members.items())
    )
    add("SHA256SUMS", sums.encode())
    with NamedTemporaryFile(dir=destination, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        with ZipFile(temp, "w", compression=ZIP_DEFLATED) as archive:
            for name, value in sorted(members.items()):
                archive.writestr(name, value)
        with ZipFile(temp) as archive:
            if archive.testzip() or any(archive.read(k) != v for k, v in members.items()):
                raise ValueError("归档校验失败")
        temp.replace(destination / "evidence.zip")
    finally:
        temp.unlink(missing_ok=True)
