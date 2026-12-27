"""Durable single-execution handoff to Docker, including launch and harvest crash windows."""

from __future__ import annotations

from dataclasses import asdict
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

from researchclaw.data_acquisition.download import sha256_file
from researchclaw.experiment.sandbox import SandboxResult, parse_metrics, validate_entry_point_resolved
from researchclaw.pipeline.activity import clean, emit, run_from_path
from researchclaw.research_loop.common import write_json
from researchclaw.worker.jobs import cancel_requested


LABEL = "org.researchclaw.formal"
OUTPUTS = ("results.json", "data_manifest.json")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _load(path):
    if path.is_symlink():
        raise ValueError("拒绝符号链接指向的正式运行状态")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("digest") != _digest(data.get("record")):
        raise ValueError("正式运行状态记录不完整")
    return data["record"]


def _save(path, record):
    write_json(path, {"record": record, "digest": _digest(record)})


def _inputs(project):
    """Never seed a fresh experiment with earlier results or validation receipts."""
    if not project.is_dir() or project.is_symlink():
        raise ValueError("正式运行代码目录无效")
    files = {}
    for item in sorted(project.rglob("*")):
        relative = item.relative_to(project)
        if any(p.startswith((".", "__pycache__")) for p in relative.parts):
            continue
        if relative.as_posix() in (*OUTPUTS, "outputs/results.json", "experiment_harness.py"):
            continue
        if item.is_symlink():
            raise ValueError("实验输入含未登记的符号链接")
        if item.is_file():
            files[relative.as_posix()] = sha256_file(item)
    return files


def _outputs(staging):
    if not staging.is_dir() or staging.is_symlink():
        raise ValueError("正式运行工作区缺失或路径无效")
    hashes = {}
    for name in OUTPUTS:
        path = staging / name
        if path.is_symlink():
            raise ValueError("正式结果文件路径无效")
        hashes[name] = sha256_file(path) if path.is_file() else None
    alternate = staging / "outputs/results.json"
    if alternate.parent.is_symlink() or alternate.is_symlink():
        raise ValueError("备用结果路径无效")
    if alternate.is_file():
        hashes["outputs/results.json"] = sha256_file(alternate)
    return hashes


def _staged_inputs(staging, expected):
    if (
        not staging.is_dir()
        or staging.is_symlink()
        or not expected
        or any(
            (staging / name).resolve() != staging / name
            or not (staging / name).is_file()
            or sha256_file(staging / name) != value
            for name, value in expected.items()
        )
    ):
        raise ValueError("已登记的正式运行输入发生变化，保留原始工作区")


def _result(data, staging):
    if data["outputs"] != _outputs(staging):
        raise ValueError("正式结果或读取回执在运行结束后发生变化，禁止重复运行")
    metrics = parse_metrics(data["stdout"])
    if data["outputs"]["results.json"]:
        try:
            structured = json.loads((staging / "results.json").read_text(encoding="utf-8"))
            if isinstance(structured, dict):
                for key, val in structured.items():
                    if key not in metrics and not isinstance(val, bool):
                        try:
                            metrics[key] = float(val)
                        except (ValueError, TypeError, OverflowError):
                            pass
        except (ValueError, OSError, RecursionError):
            pass  # strict result validation remains in accept_formal_result
    return SandboxResult(
        data["returncode"],
        data["stdout"],
        data["stderr"],
        data["elapsed_sec"],
        metrics,
        timed_out=data["timed_out"],
    )


def _command(args, timeout=45):
    return subprocess.run(
        args, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
    )


def _inspect(name):
    fmt = '{{.Id}} {{.State.Status}} {{.State.ExitCode}} {{index .Config.Labels "' + LABEL + '"}}'
    out = _command(["docker", "container", "inspect", "-f", fmt, name])
    if out.returncode:
        if "no such" in out.stderr.lower():
            return None
        raise RuntimeError("Docker 状态查询失败，保留执行意图，不重复启动")
    cid, state, code, *label = out.stdout.strip().split(" ", 3)
    if not re.fullmatch("[a-f0-9]{64}", cid):
        raise ValueError("Docker 正式任务编号无效")
    return cid, state, int(code), label[0] if label else ""


def _match(name, state):
    inspected = _inspect(name)
    if inspected is None:
        return None
    cid, status, code, label = inspected
    if state.get("id") and state["id"] != cid:
        raise ValueError("容器已被替换，保留原始记录")
    if not state.get("legacy") and label != state["binding"]:
        raise ValueError("容器不属于本次任务，拒绝接管")
    return cid, status, code


def _adopt_legacy(path, staging, host, files, name, entry, binding):
    """Allow a live legacy job to finish only if its mount and source match. Never restart it."""
    previous = json.loads(path.read_text())
    if (
        previous.get("container") != name
        or previous.get("entry_point") != entry
        or Path(previous.get("staging", "")).resolve() != staging.resolve()
    ):
        raise ValueError("旧任务路径与当前工作区不符")
    observed = _inspect(name)
    if not observed:
        raise ValueError("旧任务未找到原容器，不重新执行")
    mount = _command(
        [
            "docker",
            "container",
            "inspect",
            "-f",
            '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}',
            observed[0],
        ]
    )
    if (
        mount.returncode
        or mount.stdout.strip() != str(host)
        or any(
            (staging / k).is_symlink() or not (staging / k).is_file() or sha256_file(staging / k) != value
            for k, value in files.items()
        )
    ):
        raise ValueError("旧任务与本次已验收源码或挂载不符")
    state = {
        "binding": binding,
        "id": observed[0],
        "phase": "started",
        "legacy": True,
        "name": name,
        "started_at": previous["started_at"],
        "timeout_sec": previous["timeout_sec"],
    }
    _save(path, state)
    return state


def _start(sandbox, project, staging, state_path, state, files, entry, env):
    if state["phase"] == "preparing":
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        sandbox._inject_harness(staging)
        for name, expected in files.items():
            dest = staging / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / name, dest)
            if sha256_file(dest) != expected:
                raise ValueError("准备工作区时实验输入被改变")
        error = validate_entry_point_resolved(staging, entry)
        if error or not (staging / entry).is_file():
            raise ValueError(error or "缺少已验收入口")
        if sandbox.config.network_policy in ("pip_only", "setup_only", "full"):
            sandbox._write_requirements_txt(staging)
        prepared = _inputs(staging)
        harness = staging / "experiment_harness.py"
        if harness.is_file():
            prepared["experiment_harness.py"] = sha256_file(harness)
        state.update(phase="creating", prepared=prepared)
        _save(state_path, state)
    if not state.get("legacy"):
        _staged_inputs(staging, state.get("prepared"))
    name = state["name"]
    observed = _match(name, state)
    if not observed and state["phase"] == "creating":
        if cancel_requested(staging.parent.parent):
            raise InterruptedError("已取消，不再创建容器")
        cmd = sandbox._build_run_command(staging, entry_point=entry, container_name=name, env_overrides=env)
        if cmd[:2] != ["docker", "run"]:
            raise ValueError("正式运行需要 Docker 沙箱")
        cmd = [
            "docker",
            "create",
            "--label",
            LABEL + "=" + state["binding"],
            *[arg for arg in cmd[2:] if arg != "--rm"],
        ]
        result = _command(cmd, timeout=120)
        if result.returncode:
            raise RuntimeError("创建正式实验容器失败：" + clean(result.stderr, 1000))
        observed = _match(name, state)
    if not observed:
        raise ValueError("未找到已登记的正式容器，不能假定尚未执行")
    cid, status, _ = observed
    if not state.get("id"):
        state.update(id=cid, phase="created")
        _save(state_path, state)
    if status == "created":
        if not state.get("legacy") and any(_outputs(staging).values()):
            raise ValueError("未启动的工作区已含正式结果，拒绝复用")
        if state["phase"] not in ("creating", "created", "starting"):
            raise ValueError("已有运行不能从头启动")
        if cancel_requested(staging.parent.parent):
            sandbox._remove_container(cid)
            raise InterruptedError("已取消，不再启动容器")
        state.update(phase="starting", started_at=state.get("started_at") or time.time())
        _save(state_path, state)
        result = _command(["docker", "start", cid], timeout=120)
        if result.returncode:
            raise RuntimeError("启动正式容器失败：" + clean(result.stderr, 1000))
    if not state.get("started_at"):
        raise ValueError("缺少正式任务启动时间")
    state.update(phase="started")
    _save(state_path, state)


def _harvest(sandbox, staging, state_path, state, poll_sec):
    last_tail = ""
    activity = run_from_path(staging.parent)
    cid = state["id"]
    while True:
        observed = _match(state["name"], state)
        if not observed:
            raise RuntimeError("正式容器已丢失，未取得实际退出记录")
        _, status, code = observed
        if status in ("exited", "dead"):
            break
        if status not in ("running", "restarting", "created", "paused"):
            raise RuntimeError("正式容器状态不可确定")
        if (
            cancel_requested(staging.parent.parent)
            or time.time() - state["started_at"] > state["timeout_sec"]
        ):
            if not state.get("termination"):
                state["termination"] = "cancel" if cancel_requested(staging.parent.parent) else "timeout"
                _save(state_path, state)
            sandbox._kill_container(cid)
            observed = _match(state["name"], state)
            if not observed or observed[1] not in ("exited", "dead"):
                raise RuntimeError("尚未确认原容器退出，保留状态")
            code = observed[2]
            break
        if activity:
            tail = _command(["docker", "logs", "--tail", "15", cid]).stdout
            if tail and tail != last_tail:
                emit(
                    "experiment",
                    "正式实验运行中",
                    tail[-2000:],
                    run_dir=activity,
                    phase="experiment",
                    status="running",
                )
                last_tail = tail
        until = time.monotonic() + max(poll_sec, 0.1)
        while time.monotonic() < until and not cancel_requested(staging.parent.parent):
            time.sleep(max(0, min(1, until - time.monotonic())))
    logs = _command(["docker", "logs", cid])
    if logs.returncode:
        raise RuntimeError("读取正式容器日志失败，保留原始容器和工作区")
    if not state.get("legacy"):
        _staged_inputs(staging, state.get("prepared"))
    return {
        "binding": state["binding"],
        "id": cid,
        "outputs": _outputs(staging),
        "stdout": clean(logs.stdout, len(logs.stdout) + 1),
        "stderr": clean(logs.stderr, len(logs.stderr) + 1),
        "returncode": -1 if state.get("termination") else code,
        "timed_out": state.get("termination") == "timeout",
        "elapsed_sec": time.time() - state["started_at"],
    }


def run(sandbox, project, run_key, state_root, entry, timeout, poll, env):
    """One state machine per project and node, with a durable receipt before deleting Docker state."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", run_key):
        raise ValueError("无效的正式运行编号")
    if state_root.is_symlink():
        raise ValueError("正式运行根目录包含符号链接")
    state_root = state_root.resolve()
    state_root.mkdir(parents=True, exist_ok=True)
    staging = state_root / run_key
    state_path = state_root / f"{run_key}.state.json"
    finished = state_root / f"{run_key}.finished.json"
    lock = state_root / f"{run_key}.lock"
    if any(path.is_symlink() for path in (staging, state_path, finished, lock)):
        raise ValueError("正式运行工作区或状态含符号链接")
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        files = _inputs(project)
        host = sandbox._host_visible(staging)
        binding = _digest([str(host), files, entry, timeout, asdict(sandbox.config), env or {}])
        name = f"rc-formal-{run_key[:32]}-{binding[:16]}"
        if finished.exists():
            data = _load(finished)
            if data["binding"] != binding:
                raise ValueError("正式运行输入与原始结果不一致，不能复用或覆盖")
            result = _result(data, staging)
            if state_path.exists():
                state = _load(state_path)
                if (
                    state.get("binding") == binding
                    and state.get("id") == data["id"]
                    and not sandbox.config.keep_containers
                    and _match(state["name"], state)
                ):
                    sandbox._remove_container(data["id"])
                state_path.unlink(missing_ok=True)
            return result
        if state_path.exists():
            raw = json.loads(state_path.read_text())
            state = (
                _load(state_path)
                if "record" in raw
                else _adopt_legacy(state_path, staging, host, files, "rc-formal-" + run_key, entry, binding)
            )
            if state.get("binding") != binding or state.get("name") != (
                "rc-formal-" + run_key if state.get("legacy") else name
            ):
                raise ValueError("正式运行输入变化，拒绝接管旧任务")
        else:
            if staging.exists():
                raise ValueError("正式工作区已有结果但缺少运行记录，保留原件并停止")
            state = {"binding": binding, "name": name, "timeout_sec": timeout, "phase": "preparing"}
            _save(state_path, state)
        _start(sandbox, project, staging, state_path, state, files, entry, env)
        data = _harvest(sandbox, staging, state_path, state, poll)
        _save(finished, data)
        if not sandbox.config.keep_containers:
            sandbox._remove_container(state["id"])
        state_path.unlink(missing_ok=True)
        return _result(data, staging)
