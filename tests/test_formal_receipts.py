"""Fault injection at the detached Docker boundary, independent of any scientific study."""

from __future__ import annotations
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest

from researchclaw.config import DockerSandboxConfig
from researchclaw.experiment import formal
from researchclaw.experiment.docker_sandbox import DockerSandbox

IMAGE = "researchclaw/sandbox-rs:latest"


def _sandbox(root):
    return DockerSandbox(
        DockerSandboxConfig(
            image=IMAGE,
            network_policy="none",
            gpu_enabled=False,
            memory_limit_mb=512,
            shm_size_mb=128,
            auto_install_deps=False,
        ),
        root / "sandbox",
    )


def _project(root):
    project = root / "project"
    project.mkdir()
    (project / "main.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "assert not Path('results.json').exists()\n"
        "assert not Path('data_manifest.json').exists()\n"
        "Path('results.json').write_text(json.dumps({'value':0.25}))\n"
        "Path('data_manifest.json').write_text('[]')\n"
        "print('value: 0.25')\n"
    )
    (project / "results.json").write_text('{"stale":true}')
    (project / "data_manifest.json").write_text('["stale"]')
    return project


def _runtime():
    if (
        not shutil.which("docker")
        or subprocess.run(
            ["docker", "image", "inspect", IMAGE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
    ):
        pytest.skip("requires a local sandbox image and Docker")


@pytest.mark.parametrize("window", ["created", "started", "harvested", "saved"])
def test_real_docker_recovers_start_and_harvest_exactly_once(monkeypatch, window):
    _runtime()
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".formal-test-") as tmp:
        root = Path(tmp).resolve()
        project = _project(root)
        work = root / ".formal_runs"
        sandbox = _sandbox(root)

        def run():
            return sandbox.run_project_detached(
                project, run_key="fixture-n1", state_root=work, timeout_sec=30, poll_sec=0.1
            )

        launches = []
        original_command = formal._command

        def command(cmd, **kwargs):
            response = original_command(cmd, **kwargs)
            if cmd[:2] in (["docker", "create"], ["docker", "start"]):
                launches.append(cmd[1])
                if len(launches) == 1 and window == "created" or len(launches) == 2 and window == "started":
                    raise InterruptedError("simulated loss after Docker accepted command")
            return response

        monkeypatch.setattr(formal, "_command", command)
        original_save = formal._save
        interrupted = False

        def save(path, record):
            nonlocal interrupted
            if path.name.endswith(".finished.json") and window in ("harvested", "saved") and not interrupted:
                interrupted = True
                if window == "saved":
                    original_save(path, record)
                raise InterruptedError("simulated loss during harvest")
            original_save(path, record)

        monkeypatch.setattr(formal, "_save", save)
        with pytest.raises(InterruptedError):
            run()
        result = run()
        assert result.returncode == 0 and result.metrics["value"] == 0.25
        assert result == run()
        assert launches == ["create", "start"]
        assert not (work / "fixture-n1.state.json").exists()
        assert json.loads((work / "fixture-n1/results.json").read_text()) == {"value": 0.25}
        (project / "main.py").write_text("raise SystemExit")
        with pytest.raises(ValueError, match="输入"):
            run()
        (work / "fixture-n1/results.json").write_text("{}")
        assert launches == ["create", "start"]


@pytest.mark.parametrize(
    "fault", ["changed_output", "missing_container", "changed_input", "foreign_container", "cross_run"]
)
def test_crash_recovery_refuses_ambiguous_or_replaced_material(tmp_path, monkeypatch, fault):
    project = _project(tmp_path)
    state_root = tmp_path / ".formal_runs"
    sandbox = _sandbox(tmp_path)

    def run():
        return sandbox.run_project_detached(project, run_key="fixture-n1", state_root=state_root)

    def create_only(*args):
        raise InterruptedError("before create")

    monkeypatch.setattr(formal, "_start", create_only)
    with pytest.raises(InterruptedError):
        run()
    state_path = state_root / "fixture-n1.state.json"
    state = formal._load(state_path)
    work = state_root / "fixture-n1"
    work.mkdir()
    shutil.copy2(project / "main.py", work / "main.py")
    state.update(id="a" * 64, phase="started", started_at=1, prepared=formal._inputs(work))
    formal._save(state_path, state)
    monkeypatch.undo()
    monkeypatch.setattr(formal, "_command", lambda *a, **k: pytest.fail("should not launch"))
    monkeypatch.setattr(formal, "_inspect", lambda name: None)
    if fault == "changed_output":
        staging = state_root / "fixture-n1"
        receipt = {
            **state,
            "stdout": "",
            "stderr": "",
            "elapsed_sec": 1,
            "returncode": 0,
            "timed_out": False,
            "outputs": formal._outputs(staging),
        }
        formal._save(state_root / "fixture-n1.finished.json", receipt)
        (staging / "data_manifest.json").write_text("[]")
    if fault == "changed_input":
        (project / "main.py").write_text("changed")
    if fault == "foreign_container":
        monkeypatch.setattr(formal, "_inspect", lambda name: ("b" * 64, "running", 0, "foreign"))
    if fault == "cross_run":
        formal._save(state_path, {**state, "binding": "foreign"})
    with pytest.raises(ValueError):
        run()
    assert state_path.exists()
    assert (tmp_path / "formal_recovery_hold.json").is_file()


def test_verified_docker_jobs_cannot_switch_to_control_host(tmp_path, monkeypatch):
    from researchclaw.experiment.factory import create_sandbox
    from researchclaw.config import ExecutionCheckConfig, ExperimentConfig

    monkeypatch.setattr(DockerSandbox, "check_docker_available", lambda: False)
    with pytest.raises(RuntimeError, match="禁止"):
        create_sandbox(
            ExperimentConfig(mode="docker", execution_check=ExecutionCheckConfig(enabled=True)), tmp_path
        )


@pytest.mark.parametrize("key", ["..", "a/b", "../another", "a b", "x" * 150])
def test_no_ambiguous_run_keys(tmp_path, key):
    with pytest.raises(ValueError):
        _sandbox(tmp_path).run_project_detached(_project(tmp_path), run_key=key, state_root=tmp_path / "work")
