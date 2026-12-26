"""Export a local verification bundle, intentionally excluding raw imagery and machine configs."""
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
    if ("\\" in name or Path(name).is_absolute() or ".." in Path(name).parts
            or any(part.startswith(".") for part in Path(name).parts)):
        raise ValueError("不允许打包隐藏文件或目录外文件")
    if re.search(rb"(?:gh[pousr]_[a-zA-Z0-9]{15,}|github_pat_[a-zA-Z0-9_]{15,}|sk-[a-zA-Z0-9_-]{15,}|"
                 rb"(?i:bearer\s+[a-z0-9_.-]{12,}|[?&](?:token|x-amz-signature|signature|sig)=))", raw):
        raise ValueError("打包文件疑似包含凭据，已停止")
    if any(value.encode() in raw for key, value in os.environ.items()
           if len(value) >= 8 and any(k in key.lower() for k in ("password", "secret", "token", "api_key"))):
        raise ValueError("打包文件匹配环境凭据，已停止")


def export_bundle(root, destination, evidence, base):
    best = evidence["best"]
    tree = ExperimentTree(root, best["direction"])
    if tree.best() != best:
        raise ValueError("正式结果已变化")
    files = _accepted_files(tree, best["commit"], evidence["evidence"]["E1"]["code_hash"])
    members = {}
    def add(name, raw):
        safe_member(name, raw)
        if name in members:
            raise ValueError("重复打包路径")
        members[name] = raw
    for name, text in files.items():
        add("experiment/" + name, text.encode())
    measured = (root / best["results_path"]).read_bytes()
    if hashlib.sha256(measured).hexdigest() != best["results_sha256"]:
        raise ValueError("正式结果与节点哈希不符")
    add("experiment/results.json", measured)
    for name in ("stage-09/exp_plan.yaml", "stage-09/experiment_spec.json", "stage-09/data_plan.json",
                 "prep/dataset_card.json", "prep/workspace/prepare.py", "research_loop/charter.json",
                 "research_loop/results.tsv", "experiment_tree/best.json"):
        path = root / name
        if path.is_file() and path.resolve().is_relative_to(root.resolve()):
            add(name, path.read_bytes())
    for category in ("addendum", "diagnostic"):
        for name, expected in (evidence.get(category) or {}).get("hashes", {}).items():
            if name in members or not name.startswith(("research_loop/addendum/", "research_loop/diagnostics/")):
                continue
            path = root / name
            if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
                raise ValueError("补证目录路径无效")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError("补证文件已变化")
            add(name, raw)
    for name in ("data_manifest.json", "prepared/data_manifest.json"):
        add("data/" + name, (base / name).read_bytes())
    for name in ("index.html", "snapshot.json"):
        add(name, (destination / name).read_bytes())
    readme = """本地实验核验包

从 index.html 开始查看。snapshot.json 含原始审查限制与补充数据。
experiment/ 是已核验节点的代码及 results.json。experiment_tree/best.json 保存提交与正式结果指纹。
research_loop/ 保留研究历史、诊断与补证。只读补证不能替代原始实验；诊断目录如有 integrity/，请对照原始和技术纠错后的回执。
data/ 是原始与预处理数据清单，保留本机挂载路径。为避免重复存储和再分发，包内没有原始数据和模型凭据。它不能脱离原挂载直接重跑。
源码由流水线模型生成，阅读前无需运行。请勿直接在宿主机执行，应通过原框架的隔离沙箱验证。
在解压目录执行 sha256sum -c SHA256SUMS 可核对所有文件。这些散列仅证明文件一致，不代表科学结论或投稿资格获认可。
"""
    add("README.txt", readme.encode())
    sums = "".join(f"{hashlib.sha256(value).hexdigest()}  {name}\n" for name, value in sorted(members.items()))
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
