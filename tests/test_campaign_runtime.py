"""Isolated direction-to-delivery check with real subprocesses, Docker and LaTeX.

The survey, scientific plan, experiment source, reviewer decisions and
bibliographic lookup are fixture material. No research claims are tested.
The CPU computation, assertions, file receipts, compilation and final gates
are real. The throwaway project never enters the deployment queue.
"""

from __future__ import annotations

from functools import partial, partialmethod
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import pytest
import yaml

from researchclaw.experiment.docker_sandbox import DockerSandbox
from researchclaw.research_loop.common import read_json, save_state, write_json
from researchclaw.worker import campaign, campaign_supervisor as cs, child, jobs, outcome, supervisor
from tests import test_campaign_lifecycle as fixture

IMAGE = "researchclaw/sandbox-rs:latest"
REPO = Path(__file__).resolve().parents[1]


def _implementation(stage, run, config, adapters, *, llm, **other):
    plan = yaml.safe_load((run / "stage-09/exp_plan.yaml").read_text())
    (row,) = read_json(run / "prep/dataset_card.json")["files"]
    files = {
        "main.py": f"""import json,os
from pathlib import Path
import numpy as np

def measure(x):
    return x.mean()

if __name__=="__main__":
    path=Path({str(row["path"])!r})
    key={row["dataset_id"]!r}
    values=np.load(path,allow_pickle=False)
    result=float(measure(values))
    validation=os.getenv("RC_VALIDATION")=="1"
    assert not os.environ.get("HF_TOKEN")
    assert not os.access(path,os.W_OK)
    Path("data_manifest.json").write_text(json.dumps([{{"id":key,"path":str(path)}}]))
    check={{"passed":True,"observed":len(values),"reason":"fixture size"}}
    Path("results.json").write_text(json.dumps({{"metrics":{{key:result}},"rc_validation_mode":validation,
                                               "checks":{{"independent":check}}}}))
    print(key+": "+str(result))
""",
        "method_checks.py": """import numpy as np
from main import measure
x=np.array([0,1])
assert measure(x) == 0.5
print("RC_METHOD_CHECKS_OK")
""",
    }
    (stage / "experiment").mkdir()
    for name, content in files.items():
        (stage / "experiment" / name).write_text(content)
    (stage / "experiment_spec.md").write_text(config.research.topic)
    fixture.ec.accept_final_code(files, plan, config, run, stage, llm)
    return fixture.executor.StageResult(
        stage=fixture.Stage.CODE_GENERATION,
        status=fixture.StageStatus.DONE,
        artifacts=("experiment/", "experiment_spec.md"),
    )


def _advisor(run, stage, config, llm, **kwargs):
    # Supply only the fixture's review decision, without modifying job state.
    brief = read_json(run / "research_brief.json")
    write_json(
        run / "research_loop/charter.json",
        {
            "topic": brief["topic"],
            "scientific_question": brief["scientific_question"],
            "primary_metric": {
                "key": config.experiment.metric_key,
                "direction": config.experiment.metric_direction,
            },
        },
    )
    write_json(stage / "refinement_log.json", {"decision": "write"})
    (stage / "experiment_final").mkdir()
    shutil.copy2(run / "stage-10/experiment/main.py", stage / "experiment_final/main.py")
    return save_state(run, status="write", round=1)


def _driver(role, directory):
    assert Path.cwd().name.startswith(".rc-runtime-")
    assert directory.resolve().is_relative_to(Path.cwd() / "artifacts")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("researchclaw.ideation.service.Sources", lambda config: fixture.Papers())
        patch.setattr(fixture.executor.LLMClient, "from_rc_config", lambda config: fixture.Model())
        patch.setattr(
            "researchclaw.hardware.detect_hardware",
            lambda: fixture.HardwareProfile(False, "cpu", "CPU", None, "limited", ""),
        )
        patch.setitem(
            fixture.executor._STAGE_EXECUTORS,
            fixture.Stage.EXPERIMENT_DESIGN,
            partial(fixture._design, success_direction=fixture.AUDIO),
        )
        patch.setitem(fixture.executor._STAGE_EXECUTORS, fixture.Stage.CODE_GENERATION, _implementation)
        patch.setattr("researchclaw.research_loop.run_research_loop", _advisor)
        patch.setattr(
            fixture.verify, "verify_citations", partial(fixture._verify_citations, expected=fixture.AUDIO)
        )
        patch.setattr("researchclaw.overleaf.run_sync.maybe_sync_run", lambda *a: None)
        patch.setattr("socket.getaddrinfo", lambda *a, **k: pytest.fail("unexpected network request"))
        # Keep the real controllers. Shorten only the two production polling intervals.
        patch.setattr(campaign, "watch", partial(campaign.watch, poll=0.2))
        patch.setattr(
            DockerSandbox,
            "run_project_detached",
            partialmethod(DockerSandbox.run_project_detached, poll_sec=0.2),
        )
        if role == "controller":
            cs.run_child(directory)
        else:
            assert role == "worker"
            assert child.main([str(directory)]) == 0


def _spawn(role, directory, lease):
    env = {
        key: os.environ[key] for key in ("PATH", "RC_HOST_REPO", "LANG", "DOCKER_HOST") if key in os.environ
    }
    env.update(PYTHONPATH=str(REPO), HOME=str(Path.cwd()), HF_TOKEN="fixture-not-for-the-sandbox")
    with (directory / "fixture.log").open("a") as stream:
        return subprocess.Popen(
            [sys.executable, "-m", "tests.test_campaign_runtime", role, str(directory.resolve())],
            env=env,
            pass_fds=(lease,),
            stdout=stream,
            stderr=subprocess.STDOUT,
        )


def _available():
    return shutil.which("docker") and all(
        subprocess.run(
            ["docker", "image", "inspect", image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
        == 0
        for image in (IMAGE, "researchclaw/latex:latest")
    )


def test_real_process_docker_and_bilingual_delivery(monkeypatch):
    if not _available():
        pytest.skip("requires local experiment and LaTeX Docker images")
    import pymupdf

    base = Path.cwd()
    with tempfile.TemporaryDirectory(dir=base, prefix=".rc-runtime-") as work:
        with monkeypatch.context() as patch:
            root = Path(work).resolve()
            patch.chdir(root)
            patch.setattr(supervisor, "_default_spawn", partial(_spawn, "worker"))
            data = root / "data"
            data.mkdir()
            cfg = root / "fixture.yaml"
            cfg.write_text(
                yaml.safe_dump(
                    {
                        "project": {"name": "runtime-fixture"},
                        "research": {"topic": "unused"},
                        "runtime": {"timezone": "UTC"},
                        "notifications": {"channel": "console"},
                        "knowledge_base": {"root": str(root / "kb")},
                        "server": {"executor": "worker", "results_first": True},
                        "literature_search": {"sources": ["openalex"]},
                        "llm": {
                            "base_url": "https://fixture.invalid",
                            "api_key_env": "UNUSED",
                            "primary_model": "deepseek-flash",
                            "fallback_models": [],
                            "context_window_tokens": 1000000,
                            "ideation_backend": "ideaspark",
                            "ideation_card_target": 1,
                            "ideation_workers": 1,
                        },
                        "experiment": {
                            "mode": "docker",
                            "time_budget_sec": 90,
                            "execution_check": {
                                "enabled": True,
                                "prepare_data": True,
                                "data_base": str(data),
                            },
                            "docker": {
                                "image": IMAGE,
                                "network_policy": "none",
                                "data_mounts": [str(data)],
                                "gpu_enabled": False,
                                "memory_limit_mb": 1024,
                                "shm_size_mb": 128,
                                "auto_install_deps": False,
                            },
                        },
                    }
                )
            )
            artifacts = root / "artifacts"
            owner, _ = fixture._delegate(artifacts, str(cfg), fixture.AUDIO, "runtime")
            monitor = cs.CampaignSupervisor(
                artifacts, spawn=partial(_spawn, "controller"), max_auto_resumes=0
            )
            worker = supervisor.Supervisor(artifacts, max_auto_resumes=0)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                monitor.scan_once()
                worker.scan_once()
                if (
                    jobs.read_job(owner)["state"] not in cs.ACTIVE
                    and not worker.children
                    and not monitor.children
                ):
                    break
                time.sleep(0.2)
            else:
                cs.cancel(owner)
                pytest.fail("runtime fixture exceeded its deadline")
            result = cs.status(owner)
            if result["state"] != "completed":
                tails = [p.read_text()[-1200:] for p in artifacts.rglob("fixture.log")]
                pytest.fail(str((result, tails)))
            run = artifacts / result["run_id"]
            assert outcome.verify(owner)["project"]["last_completed_stage"] == 23
            (proof,) = (run / ".formal_runs").glob("*.finished.json")
            assert json.loads(proof.read_text())["record"]["returncode"] == 0
            assert read_json(run / "experiment_tree/best.json")["metric"] == 0.5
            assert jobs.read_job(run)["attempts"] == 1
            for name in ("paper.pdf", "paper_zh.pdf"):
                with pymupdf.open(run / "deliverables" / name) as doc:
                    assert doc.page_count >= 1
                    body = "".join(page.get_text() for page in doc)
                    assert "0.5" in body
                    if name == "paper_zh.pdf":
                        assert "对照稿" in body


if __name__ == "__main__":
    _driver(sys.argv[1], Path(sys.argv[2]))
