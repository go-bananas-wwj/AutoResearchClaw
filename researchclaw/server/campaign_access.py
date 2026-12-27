"""Gate the optional, chargeable Web workflow independently from ordinary survey operations."""

from __future__ import annotations

from ipaddress import ip_address
from pathlib import Path
import socket
import struct

from fastapi import Request

from researchclaw.config import RCConfig
from researchclaw.worker import campaign_supervisor


def _bridge_host():
    """The host connects to a bridge-mode Docker service via its default gateway."""
    if not Path("/.dockerenv").is_file():
        return None
    try:
        for row in Path("/proc/net/route").read_text().splitlines()[1:]:
            route = row.split()
            if len(route) >= 4 and route[1] == "00000000" and int(route[3], 16) & 2:
                return socket.inet_ntoa(struct.pack("<I", int(route[2], 16)))
    except (ValueError, OSError, struct.error):
        return None
    return None


def _local(request):
    peer = request.client.host if request.client else ""
    host = (request.url.hostname or "").lower()
    if host not in ("localhost", "127.0.0.1", "::1"):
        return False
    try:
        return (ip_address(peer).is_loopback or peer == _bridge_host()) and not any(
            header in request.headers for header in ("forwarded", "x-forwarded-for", "x-forwarded-host")
        )
    except ValueError:
        return False


def settings(request: Request, config, root: Path):
    """Only host configuration chooses the worker preset. The URL never controls paths."""
    server = config.server
    selected = getattr(server, "campaign_config", "")
    if server.executor != "worker" or not selected:
        return None
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none") or (
        origin and origin != f"{request.url.scheme}://{request.url.netloc}"
    ):
        return None
    # Existing TokenAuthMiddleware must authenticate non-local deployments.
    if not server.auth_token and (not _local(request) or request.method == "POST" and not origin):
        return None
    path = (root / selected).resolve()
    if not path.is_file() or not path.is_relative_to(root.resolve()):
        return None
    try:
        preset = RCConfig.load(str(path), check_paths=False)
        campaign_supervisor.check_config(preset, "general")
    except (OSError, ValueError, TypeError):
        return None
    return path, preset
