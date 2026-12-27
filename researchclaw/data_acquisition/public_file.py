"""Bounded HTTPS access for paper-sourced public files.

Use a verified public IP for the actual connection and the original hostname
for TLS and Host. No ambient credentials, proxies or automatic redirects.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import ipaddress
from pathlib import Path
import re
import socket
import tempfile
from urllib.parse import parse_qsl, unquote, urlsplit

import urllib3

from researchclaw.data_acquisition.download import sha256_file

_SIGNED = re.compile(r"x-(amz|goog)-|token|key|^sig(nature)?$|^auth(oriz.*)?$|credential|password|secret|expires", re.I)


def private_link(text: str) -> bool:
    """Keep rejected credentials out of review files and subsequent prompts."""
    for value in re.findall(r'https?://[^"<>\s]+', text, re.I):
        try:
            parts = urlsplit(value)
            if "@" in parts.netloc or any(_SIGNED.search(k) for k, _ in parse_qsl(parts.query, keep_blank_values=True)):
                return True
        except ValueError:
            return True
    return False


def filename(params: dict) -> str:
    """Validate the URL and filename even when reusing a cached selection."""
    url = params.get("url")
    if (not isinstance(url, str) or not url.startswith("https://") or not url.isascii()
            or re.search(r"[\x00-\x20\x7f\\#]", url)):
        raise ValueError("只接受公开 HTTPS 文件直链，不允许片段、空白或反斜线")
    parsed = urlsplit(url)
    if (not parsed.hostname or "%" in parsed.netloc or private_link(url)
            or parsed.port not in (None, 443) or not parsed.path.startswith("/")):
        raise ValueError("直链须使用标准 HTTPS 端口，不得包含账号、密钥或签名")
    if set(params) - {"url", "filename", "license"}:
        raise ValueError("直链只接受 url、filename、license 参数")
    name = params.get("filename", unquote(parsed.path.rsplit("/", 1)[1]) or "download")
    if (not isinstance(name, str) or not name or name.startswith(".") or len(name.encode()) > 255
            or re.search(r"[/\\:\x00-\x1f\x7f]", name)):
        raise ValueError("filename 必须为单个普通文件名，不能包含目录或路径分隔符")
    return name


def _public_address(host: str) -> str:
    try:
        addresses = [ipaddress.ip_address(record[4][0]) for record in
                     socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    except (ValueError, OSError):
        raise ValueError("公开数据域名无法解析") from None
    if not addresses or any(not ip.is_global or ip.is_multicast or ip.is_reserved
                            or ip.is_loopback or ip.is_link_local for ip in addresses):
        raise ValueError("数据地址必须全部解析到公网")
    return str(min(addresses, key=lambda ip: ip.version))


@contextmanager
def _response(url: str, method: str, **headers):
    parts = urlsplit(url)
    host = parts.hostname
    address = _public_address(host)
    path = parts.path + ("?" + parts.query if parts.query else "")
    try:
        with urllib3.HTTPSConnectionPool(address, port=443, server_hostname=host,
                                        assert_hostname=host, cert_reqs="CERT_REQUIRED") as pool:
            with pool.urlopen(method, path, headers={"Host": parts.netloc, "Accept-Encoding": "identity", **headers},
                              timeout=urllib3.Timeout(connect=15, read=60), retries=False, redirect=False,
                              preload_content=False, decode_content=False) as response:
                if response.status not in (200, 206):
                    raise ValueError(f"公开文件请求失败（HTTP {response.status}），请提供无需跳转的可用直链")
                if (response.headers.get("Content-Encoding", "identity").lower() != "identity"
                        or response.headers.get("Content-Type", "").lower().startswith(("text/html", "application/xhtml"))):
                    raise ValueError("直链返回了网页或额外编码，无法确认文件内容")
                yield response
    except urllib3.exceptions.HTTPError as exc:
        raise ValueError(f"公开文件请求失败（{type(exc).__name__}）") from None


def inspect_file(params: dict) -> dict:
    filename(params)
    url = params["url"]
    with _response(url, "HEAD") as head:
        length = head.headers.get("Content-Length", "")
        if head.status != 200 or not length.isdecimal() or int(length) <= 0:
            raise ValueError("公开文件未提供有效的非零 Content-Length，无法核对预算")
        size = int(length)
        etag = head.headers.get("ETag", "")
    # Weak ETags do not identify a byte-for-byte version.
    return {"credits": 0, "gb": size / 1e9, "bytes": size,
            "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
            **({"etag": etag} if re.fullmatch(r'"[!#-~]{1,256}"', etag) else {})}


def download(params: dict, ctx) -> tuple[Path, str]:
    """Bind downloaded bytes to the reviewed URL, byte budget and strong ETag."""
    name = filename(params)
    estimate = ctx.estimate or {}
    size, etag = estimate.get("bytes"), estimate.get("etag")
    url = params["url"]
    key = hashlib.sha256(url.encode()).hexdigest()
    if (estimate.get("url_sha256") != key or type(size) is not int or size <= 0
            or size / 1e9 != estimate.get("gb")):
        raise ValueError("直链与已核验的文件大小或来源不一致，请重新预审")
    root = ctx.base / "shared" / "http" / key
    if root.resolve() != ctx.base.resolve() / "shared" / "http" / key:
        raise ValueError("直链缓存路径越界或包含符号链接")
    root.mkdir(parents=True, exist_ok=True)
    entry_id = f"{ctx.target['id']}/http/{key}/{name}"
    previous = ctx.manifest.get(entry_id)
    if previous and previous.get("etag") == etag and previous.get("bytes") == size:
        sha = previous.get("sha256", "")
        if re.fullmatch(r"[a-f0-9]{64}", sha):
            cached = root / sha / name
            if (etag and cached.resolve() == root.resolve() / sha / name and cached.is_file()
                    and cached.stat().st_size == size and sha256_file(cached) == sha):
                return cached, entry_id

    # A URL without a strong validator can change without changing length.
    # Download again; content addressing preserves prior runs' frozen files.
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        part = Path(tmp) / "content"
        digest = hashlib.sha256()
        received = 0
        ctx.check_stop()
        with _response(url, "GET", **({"If-Match": etag} if etag else {})) as response:
            if (response.status != 200 or response.headers.get("Content-Length", str(size)) != str(size)
                    or etag and response.headers.get("ETag") != etag):
                raise ValueError("直链文件的版本或大小已变更，请重新预审")
            with part.open("xb") as stream:
                for data in response.stream(1 << 20):
                    ctx.check_stop()
                    received += len(data)
                    if received > size:
                        raise ValueError("直链下载超过已批准字节数")
                    stream.write(data)
                    digest.update(data)
        if received != size:
            raise ValueError("直链下载与已批准字节数不符")
        sha = digest.hexdigest()
        if (previous and previous.get("etag") == etag and previous.get("bytes") == size
                and previous.get("sha256") != sha):
            raise ValueError("相同直链检索凭证下的文件内容已变更，无法复用原批准记录")
        dest = root / sha / name
        if dest.resolve() != root.resolve() / sha / name:
            raise ValueError("直链文件路径越界或包含符号链接")
        dest.parent.mkdir(exist_ok=True)
        if dest.exists():
            if not dest.is_file() or sha256_file(dest) != sha:
                raise ValueError("直链缓存文件哈希不符")
        else:
            part.replace(dest)
        return dest, entry_id
