"""Account for detached Docker jobs between owners of the worker execution lease."""

from __future__ import annotations

import fcntl
import json
import logging
import math
from pathlib import Path
import re
import subprocess
import time

from researchclaw.experiment import formal
from researchclaw.experiment.docker_sandbox import DockerSandbox
from researchclaw.worker import jobs

logger = logging.getLogger(__name__)

_FORMAT = (
    '{{.Id}} {{.State.Status}} {{.Name}} {{index .Config.Labels "' + formal.LABEL + '"}} '
    '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}'
)


def _inspect(state: dict, staging: Path) -> str | None:
    """One snapshot of the immutable ID, label and actual sibling bind mount."""
    identity = state.get("id") or state["name"]
    out = formal._command(["docker", "container", "inspect", "-f", _FORMAT, identity], timeout=10)
    if out.returncode:
        if "no such container" in out.stderr.lower() or "no such object" in out.stderr.lower():
            return None
        raise RuntimeError("正式容器状态查询失败")
    cid, status, name, label, mount = out.stdout.rstrip("\n").split(" ", 4)
    if (not re.fullmatch("[0-9a-f]{64}", cid) or (state.get("id") and cid != state["id"])
            or name != "/" + state["name"] or label != state["binding"]
            or mount != str(DockerSandbox._host_visible(staging))):
        raise ValueError("正式容器与项目登记不符")
    return status


def _observe(path: Path, key: str, cancel: bool) -> bool:
    """True reserves a slot for the same node. An exception reserves it without reattachment."""
    state = formal._load(path)
    staging = path.parent / key
    binding, cid, phase = state["binding"], state.get("id"), state["phase"]
    if (staging.is_symlink() or (phase != "preparing" and not staging.is_dir())
            or not re.fullmatch("[0-9a-f]{64}", binding)
            or state["name"] != f"rc-formal-{key[:32]}-{binding[:16]}"
            or phase not in ("preparing", "creating", "created", "starting", "started")
            or (not cid and phase not in ("preparing", "creating"))
            or (cid and not re.fullmatch("[0-9a-f]{64}", cid))):
        raise ValueError("缺少可信的正式运行登记")
    status = _inspect(state, staging)
    if status in ("exited", "dead"):
        return False
    if status is None:
        # No launch was possible before start intent. A completed receipt can
        # also precede docker rm and the final unlink of the active record.
        if (not cid or phase == "created"
                or (phase == "starting" and state.get("termination") in ("cancel", "timeout"))):
            return False
        finished = formal._load(path.parent / f"{key}.finished.json")
        if finished["id"] == cid and finished["binding"] == binding:
            return False
        raise ValueError("未取得原容器退出记录")
    if status == "created" and phase in ("creating", "created"):
        return False  # docker start is issued only after saving phase=starting
    if (not cid or phase not in ("starting", "started") or (status == "created" and phase != "starting")
            or status not in ("created", "running", "paused", "restarting")):
        raise ValueError("容器状态与启动记录不符")
    started, timeout = state["started_at"], state["timeout_sec"]
    if any(type(value) not in (float, int) or not math.isfinite(value) or value <= 0
           for value in (started, timeout)):
        raise ValueError("无效的正式实验时限")
    termination = state.get("termination")
    if termination not in (None, "cancel", "timeout"):
        raise ValueError("正式运行终止原因无效")
    if not termination and not cancel and time.time() - started <= timeout:
        return True
    if not termination:
        # Honor the same write-before-kill contract as formal._harvest. Never
        # consume the record or remove a started container before harvesting.
        state["termination"] = "cancel" if cancel else "timeout"
        formal._save(path, state)
    if status == "created":
        # A start request may still be in flight. A non-forced remove either
        # prevents it or loses the race, in which case inspect again next tick.
        removed = formal._command(["docker", "rm", cid], timeout=10)
        if not removed.returncode and _inspect(state, staging) is None:
            return False
    else:
        formal._command(["docker", "kill", cid], timeout=10)
        if _inspect(state, staging) in ("exited", "dead"):
            return False
    raise RuntimeError("尚未确认正式容器退出")


def reservations(root: Path, job: dict) -> list[str | None]:
    """Called under the execution lease. None means occupied, identity unverified."""
    work = root / ".formal_runs"
    if work.is_symlink():
        return [None]
    active = []
    for path in work.glob("*.state.json"):
        key = path.name.removesuffix(".state.json")
        lock = work / f"{key}.lock"
        try:
            if (root.is_symlink() or job.get("run_id") != root.name or lock.is_symlink()
                    or not path.is_file() or path.with_suffix(".json.tmp").is_symlink()
                    or not re.fullmatch(re.escape(root.name[-6:]) + r"-(n[0-9]+|legacy)", key)):
                raise ValueError("无法确认正式运行归属")
            with lock.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                cancel = job.get("state") in ("stopping", "stopped") or jobs.cancel_requested(root)
                if _observe(path, key, cancel):
                    active.append(key)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("Retaining detached slot for %s (%s)", root.name, type(exc).__name__)
            active.append(None)
    return active


def matches_resume(root: Path, key: str, stage: int | None) -> bool:
    """An occupied slot can transfer only to the executor rejoining that node."""
    def read(path: Path) -> dict:
        if path.is_symlink():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, OSError, RecursionError):
            return {}

    node = key.removeprefix(root.name[-6:] + "-")
    if stage == 12:
        directory = root / "stage-10"
    elif stage in (13, 16):
        if stage == 13 and (root / ".linear_formal").exists():
            from researchclaw.pipeline.linear_formal import pending_node
            try:
                return pending_node(root) == node
            except (OSError, ValueError, TypeError, KeyError):
                return False
        loop = root / "research_loop"
        number = read(loop / "state.json").get("round")
        if type(number) is not int or number < 1:
            return False
        directory = loop / "rounds" / f"round-{number:02d}"
        record = read(directory / "round.json")
        pending = record.get("pending_formal")
        if (record.get("outcome") or record.get("done") or not isinstance(pending, dict)
                or pending.get("node") != node):
            return False
    else:
        return False
    accepted = read(directory / "execution_acceptance.json")
    return accepted.get("ok") is True and accepted.get("node") == node
