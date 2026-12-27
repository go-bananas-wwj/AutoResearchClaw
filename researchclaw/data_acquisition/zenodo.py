"""Version-bound Zenodo dataset files. The model selects an explicit set or all files."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import re
from urllib.parse import quote, unquote, urlsplit

from researchclaw.data_acquisition import public_file

BASE = "https://zenodo.org/api/records/"
DOI = re.compile(r"10\.5281/zenodo\.([1-9]\d{0,18})", re.I)
MAX_METADATA_BYTES = 4 * 1024 * 1024
USER_AGENT = "AutoResearchClaw/1.0 (+https://github.com/go-bananas-wwj/AutoResearchClaw)"


def identifiers(text):
    """Require a complete literal identifier, not a numeric prefix or a guessed file endpoint."""
    for match in DOI.finditer(text):
        previous = text[match.start() - 1 : match.start()] if match.start() else ""
        suffix = text[match.end() : match.end() + 2]
        if previous and re.fullmatch(r"[a-zA-Z0-9_.-]", previous):
            continue
        if suffix and not re.match(r"""[\s<>"'，。、；）】]|[.,;:)\]](?:$|\s)""", suffix):
            continue
        yield match.group(0), match.start()


def _doi(params):
    if (
        not isinstance(params, dict)
        or set(params) - {"doi", "files"}
        or not isinstance(params.get("doi"), str)
        or not DOI.fullmatch(params["doi"])
    ):
        raise ValueError("须逐字给出 Zenodo 数据集的 10.5281/zenodo.数字 标识，仅支持 doi 和 files")
    return params["doi"].lower()


def _catalogue(doi):
    rid = DOI.fullmatch(doi)[1]
    with public_file._response(
        BASE + rid, "GET", Accept="application/json", **{"User-Agent": USER_AGENT}
    ) as response:
        if response.status != 200:
            raise ValueError("目录未返回完整公开记录")
        raw = response.read(MAX_METADATA_BYTES + 1)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError("记录元数据超出可完整核验的范围")
    record = json.loads(raw)
    metadata = record.get("metadata") if isinstance(record, dict) else None
    if (
        not isinstance(metadata, dict)
        or str(record.get("id")) != rid
        or str(record.get("doi", "")).lower() != doi
        or metadata.get("access_right") != "open"
        or not isinstance(metadata.get("resource_type"), dict)
        or metadata["resource_type"].get("type") != "dataset"
    ):
        raise ValueError("须引用同一版本的公开数据集 DOI，不能使用概念编号、未开放资源或论文记录")
    license_info = metadata.get("license")
    license_id = license_info.get("id") if isinstance(license_info, dict) else None
    if not isinstance(license_id, str) or not re.fullmatch(r"[a-zA-Z0-9._+-]{1,100}", license_id):
        raise ValueError("此公开记录缺少可识别的许可标识")
    collection = str(record.get("conceptrecid") or rid)
    if not re.fullmatch(r"[1-9]\d{0,18}", collection):
        raise ValueError("记录集合编号无效")
    files = record.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("公开记录未提供文件清单")
    result = {}
    for row in files:
        name = row.get("key") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or name in result:
            raise ValueError("公开记录文件名无效或重复")
        result[name] = row
    return collection, license_id, result


def _file(doi, name, row):
    rid = DOI.fullmatch(doi)[1]
    size, checksum = row.get("size"), row.get("checksum")
    if (
        type(size) is not int
        or size <= 0
        or not isinstance(checksum, str)
        or not re.fullmatch(r"(?:md5:[a-f0-9]{32}|sha256:[a-f0-9]{64})", checksum)
    ):
        raise ValueError("公开记录文件的大小或校验值无效")
    canonical = BASE + rid + "/files/" + quote(name, safe="") + "/content"
    public_file.filename({"url": canonical, "filename": name})
    address = (row.get("links") or {}).get("self")
    if not isinstance(address, str):
        raise ValueError("公开记录未提供文件入口")
    actual = urlsplit(address)
    if (
        actual.scheme != "https"
        or actual.netloc != "zenodo.org"
        or actual.query
        or actual.fragment
        or unquote(actual.path, errors="strict") != unquote(urlsplit(canonical).path, errors="strict")
    ):
        raise ValueError("文件入口未指向同一公开记录")
    return {"url": canonical, "bytes": size, "checksum": checksum}


class ZenodoRecord:
    name = "zenodo_record"
    requires_location = False
    requires_published_doi = True
    describe = (
        "公开 Zenodo 数据集，不要求地理坐标或时间。doi 必须是入选原文逐字给出的版本 DOI "
        "10.5281/zenodo.数字。files 由你指定文件名数组，或明确填字符串 all 表示全部。"
        "暂时不知道文件名时填空数组，宿主返回目录用于计划修订，不会自动选文件。"
    )

    def validate_identifier(self, params, text):
        doi = _doi(params)
        if not any(value.lower() == doi for value, _ in identifiers(public_file.prompt_text(text))):
            raise ValueError("该入选论文的原文没有完整的版本 DOI")
        return hashlib.sha256(text.encode()).hexdigest()

    def estimate(self, params, target):
        doi = _doi(params)
        collection, license_id, rows = _catalogue(doi)
        names = params.get("files")
        if names == "all":
            names = sorted(rows)
        if (
            not isinstance(names, list)
            or not names
            or not all(isinstance(k, str) and k in rows for k in names)
            or len(set(names)) != len(names)
        ):
            preview = [
                {"name": public_file.prompt_text(k)[:180], "bytes": v.get("size")}
                for k, v in sorted(rows.items())[:40]
            ]
            raise ValueError(
                f"请从 {len(rows)} 个文件中明确选择所需文件，或明确要求 all。目录前40项 {json.dumps(preview, ensure_ascii=False)}"
            )
        assets = {name: _file(doi, name, rows[name]) for name in sorted(names)}
        size = sum(f["bytes"] for f in assets.values())
        return {
            "asset": "record_files",
            "items": len(assets),
            "doi": doi,
            "collection": collection,
            "license": license_id,
            "credits": 0,
            "bytes": size,
            "gb": size / 1e9,
            "assets": assets,
        }

    def acquire(self, params, ctx):
        ctx.check_stop()
        estimate = ctx.estimate or {}
        # Compare the selected version again before any file request. The review
        # receipt binds the original paper separately from the archive metadata.
        actual = self.estimate(params, ctx.target)
        if actual != {k: v for k, v in estimate.items() if k != "source_text_sha256"}:
            raise ValueError("归档版本、许可、文件大小或校验值已变更，请重新预审")
        for name, info in actual["assets"].items():
            ctx.check_stop()
            url = info["url"]
            binding = {
                "bytes": info["bytes"],
                "gb": info["bytes"] / 1e9,
                "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
            }
            dest, identity = public_file.download(
                {"url": url, "filename": name}, replace(ctx, estimate=binding), checksum=info["checksum"]
            )
            ctx.register(
                identity,
                dest,
                kind=self.name,
                target=ctx.target["id"],
                source_url=url,
                license=actual["license"],
                doi=actual["doi"],
                collection=actual["collection"],
                repository_checksum=info["checksum"],
            )
            ctx.manifest.save()
        return {"files": len(actual["assets"])}
