"""Explicit delegation from a research direction to a verified paper, in one process."""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from researchclaw.config import RCConfig
from researchclaw.ideation.campaign import launch
from researchclaw.ideation.service import IdeationService
from researchclaw.ideation.store import SessionError, now
from researchclaw.worker.campaign import watch


def survey(service, direction: str, feedback: str, paper_limit: int) -> tuple[str, int]:
    created = service.create(direction, paper_limit)
    sid = created["session_id"]
    print(f"survey {sid}", flush=True)
    service.jobs[sid][0].join()
    data = service.snapshot(sid)
    if data["phase"] != "literature_review" or data["status"] != "waiting":
        raise SessionError(f"调研未通过全文核验，请查看 {sid} 的来源记录与失败详情")
    # Explicit authorization is for this direction only. A scope edit by the
    # dashboard invalidates the delegation even when the display text is equal.
    if data["revision"] != created["revision"] or data["direction"] != direction.strip():
        raise SessionError("调研范围已变，旧委托失效")
    data["reviews"].append({"type": "cli_delegation", "at": now(), "revision": data["revision"],
                            "scope": "direction_through_paper", "direction": direction.strip()})
    service.store.save(data)
    approved = service.confirm_direction(sid, data["revision"], feedback)
    service.jobs[sid][0].join()
    return sid, approved["revision"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--delegate-through-paper", action="store_true", required=True,
                        help="authorize model selection, real data acquisition, experiments and drafting")
    parser.add_argument("--feedback", default="")
    parser.add_argument("--paper-limit", type=int, default=10, choices=(10, 20, 30))
    parser.add_argument("direction")
    args = parser.parse_args(argv)
    config = RCConfig.load(args.config, check_paths=False)
    if config.server.executor != "worker" or not config.experiment.execution_check.data_base:
        raise SessionError("需要启用独立 worker 与真实数据清单")
    service = IdeationService(Path("artifacts/ideation"), config, recover=False)
    sid, revision = survey(service, args.direction, args.feedback, args.paper_limit)
    run_id = asyncio.run(launch(args.config, sid, revision))
    print(f"project {run_id}", flush=True)
    root, status = watch(Path("artifacts") / run_id)
    print(f"{root.name} {status}", flush=True)
    return 0 if status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
