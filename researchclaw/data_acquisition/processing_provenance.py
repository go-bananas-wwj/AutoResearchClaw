"""Read-only provenance for registered HyP3 Burst products.

README statements identify releases. HyP3 parameters describe specific jobs.
Official source is documentary evidence only: it is never installed, imported,
executed or treated as proof that a default was actually used.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
import zipfile

import requests

from researchclaw.data_acquisition import sources
from researchclaw.data_acquisition.download import sha256_file
from researchclaw.worker.jobs import cancel_requested

_ROOT = Path("research_loop/processing_provenance")
_REPOS = {"plugin": "ASFHyP3/hyp3-isce2", "isce": "isce-framework/isce2"}
_VERSION = r"v?\d+\.\d+(?:\.\d+){0,2}(?:[-.]?(?:rc|alpha|beta)\d+)?(?![\w-]|\.\d)"
_LABELS = {
    "plugin": re.compile(r"\bhyp3[-_]isce2\s+(?:plugin\s+)?version\s*[:=]?\s*(" + _VERSION + ")", re.I),
    "isce": re.compile(r"\bISCE(?:2)?\s+(?:release|version)\s*[:=]?\s*(" + _VERSION + ")", re.I),
}
_METADATA = ("metadata/readmes.jsonl", "metadata/jobs.jsonl")
_SUFFIXES = set(".py .pyx .pxd .xml .j2 .jinja .jinja2 .cfg .conf .ini .yaml .yml .json .toml .sh .csh "
                ".c .cc .cpp .h .hpp .hh .f .f90 .inc .cu .cuda .rdf .xsd .cmake .txt .md".split())
_PRIVATE = re.compile(r"user|owner|account|submitter|contact|mail|name|token|passw|credential|secret|key|auth|"
                      r"uri|url|link|path|file|bucket|callback|webhook|address|host|profile|notification", re.I)
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_COMMIT = re.compile(r"[a-f0-9]{40}")
_MAX_SOURCE = 2 * 1024**2


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _stop(root):
    if cancel_requested(root):
        raise InterruptedError("处理来源核验已停止")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _safe(path):
    return (isinstance(path, str) and bool(path) and not path.startswith("/") and "\\" not in path
            and all(part not in ("", ".", "..") and not part.startswith(".") for part in path.split("/"))
            and path.isprintable())


def _bound(base, relative):
    _check(_safe(relative), "无效的证据路径")
    path = base / relative
    _check(path.resolve() == path and path.is_relative_to(base), "证据路径含符号链接或越界")
    return path


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        tmp = Path(f.name)
    tmp.replace(path)


def _versions(text):
    result = {}
    for component, pattern in _LABELS.items():
        matches = list(pattern.finditer(text))
        _check(len({m.group(1).lstrip("vV") for m in matches}) == 1, "版本缺失或相互矛盾")
        match = matches[0]
        result[component] = {"version": match.group(1).lstrip("vV"), "quote": match.group(),
                             "start_line": text.count("\n", 0, match.start()) + 1,
                             "end_line": text.count("\n", 0, match.end()) + 1}
    return result


def available(root, config):
    """Advertise this adapter only for actual products with registered job IDs."""
    data = config.experiment.execution_check.data_base
    if not data:
        return False
    try:
        path = _bound(Path(data).resolve(), f"runs/{root.name}/data_manifest.json")
        rows = json.loads(path.read_text(encoding="utf-8"))["entries"]
        return any(row.get("kind") == "insar_product" and isinstance(row.get("hyp3_job_id"), str)
                   and _JOB_ID.fullmatch(row["hyp3_job_id"]) for row in rows)
    except (ValueError,OSError,KeyError,TypeError,AttributeError):
        return False


def _inventory(root, base, issues):
    manifest = _bound(base, f"runs/{root.name}/data_manifest.json")
    raw = manifest.read_bytes()
    data = json.loads(raw)
    _check(Path(data["files_root"]).resolve() == base, "登记数据根与配置不一致")
    products = {}
    for e in data["entries"]:
        if e.get("kind") != "insar_product":
            continue
        key = e.get("hyp3_job_id")
        if not isinstance(key, str) or not _JOB_ID.fullmatch(key):
            issues["invalid_job_id"] += 1
            continue
        item = products.setdefault(key, {"pairs": set(), "readmes": {}})
        if e.get("granules"):
            item["pairs"].add(tuple(e["granules"]))
        if re.search(r"(?:^|[/_-])readme(?:\.md|\.txt){0,2}$", e.get("path", ""), re.I):
            item["readmes"][e["path"]] = e
    if not products:
        issues["no_registered_products"] += 1
    rows, groups = [], Counter()
    for key, item in sorted(products.items()):
        _stop(root)
        row = {"job_id": key}
        try:
            _check(len(item["pairs"]) <= 1, "登记影像对冲突")
            _check(len(item["readmes"]) == 1, "产品说明不唯一")
            entry = next(iter(item["readmes"].values()))
            path = _bound(base, entry["path"])
            _check(0 < path.stat().st_size == entry["bytes"] <= _MAX_SOURCE, "说明文件大小不符")
            body = path.read_bytes()
            _check(_sha(body) == entry["sha256"], "产品说明哈希不符")
            versions = _versions(body.decode("utf-8"))
            row.update(sha256=entry["sha256"], **versions)
            groups[tuple(v["version"] for v in versions.values())] += 1
        except (OSError, KeyError, ValueError) as exc:
            # Never persist service exceptions, local paths or unfiltered README content.
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            issues["readme: " + reason] += 1
            row["unavailable"] = reason
        rows.append(row)
    return _sha(raw), products, rows, groups


def _public_parameter(name, value, pairs):
    if not re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,63}", name) or _PRIVATE.search(name):
        return False
    if name == "granules":
        return (isinstance(value, list) and len(value) == 2
                and all(isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,180}", x) for x in value)
                and tuple(value) in pairs)
    if type(value) in (bool, int) or value is None:
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    # Job parameters are typed flags or short processing options. Do not
    # propagate arbitrary free text, signed links or identifiers from the API.
    return (isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.+-]{1,40}", value))
            and not re.search(r"(?i)^(?:gh[pousr]_|sk-|bearer|https?|www\.)", value))


def _parameters(root, products, issues):
    matched, counters = {}, defaultdict(Counter)
    if products:
        _stop(root)
        try:
            for job in sources.Hyp3(sources.earthdata_token()).all_jobs():
                key = job.get("job_id")
                if key not in products:
                    continue
                params = job.get("job_parameters")
                if (job.get("status_code") != "SUCCEEDED" or job.get("job_type", "INSAR_ISCE_BURST") != "INSAR_ISCE_BURST"
                        or not isinstance(params, dict)):
                    continue
                if "granules" in params and not _public_parameter("granules", params["granules"], products[key]["pairs"]):
                    issues["granule_mismatch"] += 1
                    continue
                safe = {k: v for k, v in params.items() if _public_parameter(k, v, products[key]["pairs"])}
                if key in matched and matched[key] != safe:
                    issues["conflicting_job_parameters"] += 1
                    matched[key] = None
                else:
                    matched[key] = safe
        except InterruptedError:
            raise
        except Exception as exc:
            issues["hyp3: " + type(exc).__name__] += 1
    rows = []
    for key in sorted(products):
        params = matched.get(key)
        if not params:
            issues["job_parameters_unavailable"] += 1
        rows.append({"job_id": key, "job_parameters": params or None})
        for field, value in (params or {}).items():
            counters[field][_json(value)] += 1
    fields = {}
    for key, values in sorted(counters.items()):
        fields[key] = {"reported_jobs": sum(values.values()), "missing_jobs": len(rows) - sum(values.values()),
                       "distinct": len(values), "values": [
                           {"value": json.loads(v), "jobs": n} for v, n in values.most_common(8)
                           if key != "granules"]}
    return rows, {"matched_jobs": sum(bool(v) for v in matched.values()), "fields": fields}


def _get(url, bound):
    # All URLs are constructed here from fixed public repository names and
    # checked tag/commit IDs. Never send a GitHub credential or follow redirects.
    with requests.get(url, stream=True, timeout=(10, 45), allow_redirects=False, auth=lambda r: r) as resp:
        if resp.status_code == 404:
            raise FileNotFoundError("official_source_not_found")
        if resp.status_code != 200:
            raise requests.HTTPError(f"GitHub HTTP {resp.status_code}")
        body = bytearray()
        for block in resp.iter_content(128 * 1024):
            _check(len(body) + len(block) <= bound, "来源超出允许大小")
            body.extend(block)
        return bytes(body)


def _api(repo, path):
    return json.loads(_get(f"https://api.github.com/repos/{repo}/git/{path}", 6 * 1024**2))


def _resolve(repo, version):
    _check(repo in _REPOS.values() and re.fullmatch(_VERSION, version, re.I), "未登记的处理来源")
    for tag in ("v" + version, version):
        try:
            ref = _api(repo, "ref/tags/" + tag)
        except FileNotFoundError:
            continue
        _check(ref.get("ref") == "refs/tags/" + tag, "Git 标签不匹配")
        obj = ref["object"]
        for _ in range(4):
            _check(_COMMIT.fullmatch(obj["sha"]), "无效的来源提交")
            if obj["type"] == "commit":
                return tag, obj["sha"]
            _check(obj["type"] == "tag", "标签没有绑定到提交")
            annotation = _api(repo, "tags/" + obj["sha"])
            _check(annotation["sha"] == obj["sha"], "标签对象不匹配")
            obj = annotation["object"]
        raise ValueError("标签嵌套过深")
    raise FileNotFoundError("未找到准确的版本标签")


def _source_path(name):
    if not _safe(name) or {"test", "tests", "testing", "fixtures", "testdata"} & set(name.split("/")):
        return False
    p = PurePosixPath(name)
    return (p.suffix.lower() in _SUFFIXES or p.name.lower() in
            {"sconscript", "sconstruct", "dockerfile", "license", "notice"})


def _selected(entries):
    selected = {e["path"]: e for e in entries if e.get("type") == "blob"
                and e.get("mode") in ("100644", "100755") and _source_path(e["path"])
                and 0 < e["size"] <= _MAX_SOURCE}
    _check(selected and sum(e["size"] for e in selected.values()) <= 64 * 1024**2, "处理源码数量或体积无效")
    return selected


def _github_files(root, repo, commit):
    tree = _api(repo, "trees/" + commit + "?recursive=1")
    _check(not tree.get("truncated", False), "来源目录不完整")
    selected = _selected(tree["tree"])
    files = {}
    data = _get(f"https://codeload.github.com/{repo}/tar.gz/{commit}", 96 * 1024**2)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as archive:
        for entry in archive:
            _stop(root)
            _check(entry.offset_data + entry.size <= 256 * 1024**2, "来源解压体积超限")
            name = entry.name.partition("/")[2]
            if name in selected and entry.isfile():
                _check(entry.size == selected[name]["size"] and name not in files, "来源包条目不一致")
                # No extraction to disk, not even into a temporary import directory.
                files[name] = archive.extractfile(entry).read(_MAX_SOURCE + 1)
    _check(files.keys() == selected.keys(), "来源包缺少登记文件")
    return selected, files


def _git_files(root, repo, version, pin):
    """Public HTTPS fallback with a temporary bare repository and no checkout."""
    _check(repo in _REPOS.values() and re.fullmatch(_VERSION, version, re.I), "未登记的处理来源")
    with tempfile.TemporaryDirectory(prefix="rc-processing-") as tmp:
        env = {k: v for k, v in os.environ.items()
               if k.lower() in ("path", "https_proxy", "http_proxy", "no_proxy", "all_proxy")}
        env.update(HOME=tmp, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https", GIT_NO_REPLACE_OBJECTS="1")

        def git(*args, data=None):
            _stop(root)
            return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "credential.helper=",
                                   *args], cwd=tmp, env=env, input=data, capture_output=True,
                                  timeout=240, check=True).stdout

        origin = f"https://github.com/{repo}.git"
        if pin:
            tag = pin[0]
        else:
            refs = git("ls-remote", "--tags", "--refs", origin, "refs/tags/v" + version,
                       "refs/tags/" + version).decode().splitlines()
            names = {row.split("\t")[-1] for row in refs}
            tag = next((t for t in ("v" + version, version) if "refs/tags/" + t in names), None)
            _check(tag, "未找到准确的版本标签")
        git("clone", "--bare", "--no-checkout", "--no-recurse-submodules", "--depth", "1", "--single-branch",
            "--branch", tag, origin, "source.git")
        commit = git("-C", "source.git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").decode().strip()
        _check(_COMMIT.fullmatch(commit) and (not pin or commit == pin[1]), "Git 处理版本与已解析提交不符")
        entries = []
        for row in git("-C", "source.git", "ls-tree", "-rlz", commit).split(b"\0"):
            if row:
                description, name = row.decode("utf-8").split("\t", 1)
                mode, kind, oid, size = description.split()
                if size.isdigit():
                    entries.append({"type": kind, "mode": mode, "sha": oid, "size": int(size), "path": name})
        selected = _selected(entries)
        ids = "".join(e["sha"] + "\n" for e in selected.values()).encode()
        stream = io.BytesIO(git("-C", "source.git", "cat-file", "--batch", data=ids))
        files = {}
        for name, entry in selected.items():
            _check(stream.readline().decode().strip().split() == [entry["sha"], "blob", str(entry["size"])],
                   "Git 文件对象不符")
            files[name] = stream.read(entry["size"])
            _check(stream.read(1) == b"\n", "Git 文件对象不完整")
        return tag, commit, selected, files


def _repository(root, repo, version):
    pin = None
    try:
        pin = _resolve(repo, version)
        tag, commit = pin
        selected, files = _github_files(root, repo, commit)
    except (requests.RequestException, FileNotFoundError, tarfile.TarError, json.JSONDecodeError):
        tag, commit, selected, files = _git_files(root, repo, version, pin)
    catalogue = {}
    for name, body in files.items():
        git = hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()
        _check(git == selected[name]["sha"] and len(body) == selected[name]["size"], "来源文件与提交不一致")
        if b"\0" in body:
            continue
        catalogue[name] = {"sha256": _sha(body), "git_blob": git, "lines": len(body.splitlines())}
    _check(any(name.endswith(".py") for name in catalogue), "未取得可读的处理源码")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        for name in sorted(catalogue):
            zipped.writestr(zipfile.ZipInfo(name), files[name], compress_type=zipfile.ZIP_DEFLATED)
        zipped.writestr(zipfile.ZipInfo(".index.json"), _json(catalogue), compress_type=zipfile.ZIP_DEFLATED)
    names = sorted(catalogue)
    shortcuts = [p for p in names if p.startswith("src/") or "topsapp" in p.lower()]
    summary = {"repo": repo, "tag": tag, "commit": commit, "prefix": f"{repo}/{tag}/",
               "files": len(names), "directories": dict(Counter(p.partition("/")[0] for p in names if "/" in p)),
               "entry_paths": (shortcuts or names)[:24]}
    return summary, archive.getvalue()


def _bundle(info):
    repo, tag, commit = info["repo"], info["tag"], info["commit"]
    _check(repo in _REPOS.values() and re.fullmatch(_VERSION, tag, re.I) and _COMMIT.fullmatch(commit)
           and info["prefix"] == f"{repo}/{tag}/", "来源索引无效")
    return f"sources/{repo}/{commit}.zip"


def snapshot(run_dir) -> dict:
    """Validate the complete cached set locally, without querying either service."""
    root = Path(run_dir).resolve()
    base = root / _ROOT
    path = _bound(base, "receipt.json")
    try:
        raw = path.read_bytes()
        record = json.loads(raw)
        entries = set(_METADATA) | {_bundle(r) for r in record["index"]["repositories"]}
        hashes = record["hashes"]
        _check(set(hashes) == {(_ROOT / p).as_posix() for p in entries}, "证据文件清单不完整")
        for name in entries:
            file = _bound(base, name)
            _check(sha256_file(file) == hashes[(_ROOT / name).as_posix()], "缓存证据哈希不一致")
        return {**record, "hashes": {**hashes, str(_ROOT / "receipt.json"): _sha(raw)}}
    except (KeyError, TypeError, AttributeError, OSError, json.JSONDecodeError) as exc:
        raise ValueError("缺少完整可核验的处理来源快照") from exc


def _jsonlines(rows):
    return "".join(_json(r) + "\n" for r in rows).encode()


def gather(run_dir, config) -> dict:
    """Gather evidence for the registered products only. No scientific inference."""
    root = Path(run_dir).resolve()
    _stop(root)
    issues = Counter()
    data = config.experiment.execution_check.data_base
    _check(data, "没有真实数据根")
    base = root / _ROOT
    digest, products, readmes, versions = _inventory(root, Path(data).resolve(), issues)
    readme_bytes = _jsonlines(readmes)
    try:
        cached = snapshot(root)
    except ValueError:
        cached = None
    same = (cached and cached["index"]["manifest_sha256"] == digest
            and cached["hashes"][str(_ROOT / _METADATA[0])] == _sha(readme_bytes))
    if same and cached["ok"]:
        return cached
    repositories = []
    files = {_METADATA[0]: readme_bytes}
    if same and cached["index"]["job_parameters"]["matched_jobs"] == len(products):
        detail = cached["index"]["job_parameters"]
        files[_METADATA[1]] = _bound(base, _METADATA[1]).read_bytes()
    else:
        rows, detail = _parameters(root, products, issues)
        files[_METADATA[1]] = _jsonlines(rows)
    known = {(r["repo"], r["tag"].lstrip("vV")): r
             for r in cached["index"]["repositories"]} if cached else {}
    requested = sorted({(repo, value) for group in versions for repo, value in zip(_REPOS.values(), group)})
    _check(len(requested) <= 16, "登记的处理软件版本过多")
    for repo, version in requested:
        _stop(root)
        try:
            if (repo, version) in known:
                info = known[repo, version]
                body = _bound(base, _bundle(info)).read_bytes()
            else:
                info, body = _repository(root, repo, version)
            files[_bundle(info)] = body
            repositories.append(info)
        except InterruptedError:
            raise
        except Exception as exc:
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            issues[f"{repo}@{version}: {reason}"] += 1
    index = {
        "manifest_sha256": digest, "registered_jobs": len(products),
        "versions": [{"plugin": p, "isce": r, "jobs": count} for (p, r), count in sorted(versions.items())],
        "job_parameters": detail, "repositories": repositories, "metadata_paths": list(_METADATA),
        "scope": "README 只证明产品声明的版本。job_parameters 只记录接口实际返回的公开参数，"
                 "无记录或未提供的值保持未知。源码和配置只证明相应提交的实现或默认值，不能证明运行采用了默认值。"
    }
    report = {"ok": not issues, "index": index, "issues": dict(issues),
              "hashes": {str(_ROOT / name): _sha(body) for name, body in files.items()}}
    _stop(root)
    for name, body in files.items():
        file = _bound(base, name)
        if not file.is_file() or sha256_file(file) != _sha(body):
            _save(file, body)
    _save(_bound(base, "receipt.json"), _json(report).encode())
    return snapshot(root)


def _catalogue(root):
    report = snapshot(root)
    paths = {}
    for name in _METADATA:
        paths[name] = (None, name, report["hashes"][str(_ROOT / name)])
    for info in report["index"]["repositories"]:
        with zipfile.ZipFile(_bound(root / _ROOT, _bundle(info))) as archive:
            rows = json.loads(archive.read(".index.json"))
            _check(len(rows) == info["files"], "源码索引数量不符")
            for name, row in rows.items():
                _check(_source_path(name), "源码路径不在许可范围")
                paths[info["prefix"] + name] = (info, name, row["sha256"])
    return paths


def _slice_limit(limit):
    _check(type(limit) is int and 1 <= limit <= 200, "读取条数须为 1–200")


def list_paths(run_dir, prefix="", contains="", limit=80) -> list[str]:
    """List virtual evidence paths only; a prefix is never a filesystem path."""
    _slice_limit(limit)
    needle = contains.casefold()
    paths = _catalogue(Path(run_dir).resolve())
    return [p for p in sorted(paths) if p.startswith(prefix) and needle in p.casefold()][:limit]


def _lines(body, expected):
    _check(_sha(body) == expected, "文件与登记的源码哈希不一致")
    return [line.decode("utf-8", errors="replace") for line in body.splitlines()]


def read_lines(run_dir, path, start=1, end=None) -> dict:
    """Read an inclusive one-based range of at most 200 lines."""
    _check(_safe(path) and type(start) is int and start > 0, "读取位置无效")
    if end is None:
        end = start + 199
    _check(type(end) is int and 0 <= end - start < 200, "一次最多读取 200 行")
    root = Path(run_dir).resolve()
    catalogue = _catalogue(root)
    _check(path in catalogue, "未登记的源码路径")
    info, name, expected = catalogue[path]
    if info is None:
        body = _bound(root / _ROOT, name).read_bytes()
    else:
        with zipfile.ZipFile(_bound(root / _ROOT, _bundle(info))) as archive:
            body = archive.read(name)
    lines = _lines(body, expected)
    _check(start <= len(lines), "行号超过文件长度")
    text = "\n".join(lines[start-1:end])
    _check(len(text.encode()) <= 160_000, "单次读取内容过长，请缩小行号范围")
    return {"path": path, "start": start, "end": min(end, len(lines)), "text": text,
            "total_lines": len(lines), "sha256": expected,
            **({key: info[key] for key in ("repo", "tag", "commit")} if info else {})}


def search(run_dir, query, prefix="", limit=30) -> list[dict]:
    """Case-insensitive literal search; no regular expressions, shell or imports."""
    from contextlib import ExitStack
    _slice_limit(limit)
    _check(isinstance(query, str) and query.strip() and len(query) <= 250, "请输入有效的检索文字")
    needle = query.casefold()
    root = Path(run_dir).resolve()
    matches = []
    opened = {}
    with ExitStack() as stack:
        for path, (info, name, expected) in sorted(_catalogue(root).items()):
            if not path.startswith(prefix):
                continue
            if info is None:
                body = _bound(root / _ROOT, name).read_bytes()
            else:
                filename = _bundle(info)
                if filename not in opened:
                    opened[filename] = stack.enter_context(zipfile.ZipFile(_bound(root / _ROOT, filename)))
                body = opened[filename].read(name)
            for i, line in enumerate(_lines(body, expected), 1):
                pos = line.casefold().find(needle)
                if pos >= 0:
                    offset = max(0, pos - 220) if len(line) > 750 else 0
                    matches.append({"path": path, "line": i, "text": line[offset:offset+750]})
                    if len(matches) >= limit:
                        return matches
    return matches
