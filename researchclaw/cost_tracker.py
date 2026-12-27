"""Run-scoped conservative budget reservations, explicitly distinct from invoices."""
from __future__ import annotations

import contextvars
import functools
import json
import threading
from pathlib import Path

from researchclaw.pipeline.activity import activity_scope

_current = contextvars.ContextVar("researchclaw_cost_tracker", default=None)


class CostTracker:
    def __init__(self, run_dir=None):
        self.path = Path(run_dir).resolve() / "cost_log.jsonl" if run_dir else None
        self.lock = threading.RLock()

    @property
    def total_cost_usd(self):
        with self.lock:
            if not self.path or not self.path.exists():
                return 0.0
            return sum(float(json.loads(line).get("cost_usd", 0)) for line in self.path.read_text().splitlines() if line.strip())

    def check_budget(self, budget):
        return budget <= 0 or self.total_cost_usd < budget

    def record(self, response, messages):
        if not self.path:
            return
        inputs = response.prompt_tokens or len(json.dumps(messages, ensure_ascii=False).encode())
        outputs = response.completion_tokens or len(response.content.encode())
        record = {"model": response.model, "prompt_tokens": inputs, "completion_tokens": outputs,
                  "cost_usd": (inputs * 5 + outputs * 25) / 1_000_000,
                  "cost_basis": "conservative_reservation_5_input_25_output_usd_per_million_not_invoice"}
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as stream:
                stream.write(json.dumps(record) + "\n")


def get_global_tracker(run_dir: Path | None = None) -> CostTracker:
    """Reuse the active ledger and lock only for the requested project."""
    tracker = _current.get()
    if run_dir is None:
        return tracker or CostTracker()
    if tracker and tracker.path and tracker.path.parent == Path(run_dir).resolve():
        return tracker
    return CostTracker(run_dir)


def tracked_run(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        run_dir = kwargs.get("run_dir")
        token = _current.set(get_global_tracker(run_dir) if run_dir else CostTracker())
        try:
            # Some worker subtasks have a separate run directory and no observed_run.
            with activity_scope(run_dir):
                return function(*args, **kwargs)
        finally:
            _current.reset(token)
    return wrapped
