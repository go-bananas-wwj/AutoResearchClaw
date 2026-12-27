"""Cost budget guardrails: pause pipeline when spending exceeds thresholds.

Monitors cumulative LLM API costs and triggers HITL pauses at
configurable thresholds (e.g., 50%, 80%, 100% of budget).
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from researchclaw.cost_tracker import get_global_tracker

logger = logging.getLogger(__name__)


@dataclass
class CostStatus:
    """Current cost tracking status."""

    total_usd: float = 0.0
    budget_usd: float = 0.0
    percent_used: float = 0.0
    over_budget: bool = False
    threshold_breached: str = ""  # "" | "50%" | "80%" | "100%"

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_usd": round(self.total_usd, 4),
            "budget_usd": round(self.budget_usd, 2),
            "percent_used": round(self.percent_used, 1),
            "over_budget": self.over_budget,
            "threshold_breached": self.threshold_breached,
        }


class CostGuard:
    """Monitor and enforce cost budgets for HITL-aware pipelines.

    Checks the global cost tracker (if available) and triggers
    pauses at configurable thresholds.
    """

    def __init__(
        self,
        budget_usd: float = 0.0,
        thresholds: tuple[float, ...] = (0.5, 0.8, 1.0),
    ) -> None:
        self.budget_usd = budget_usd
        self.thresholds = sorted(thresholds)
        self._notified_thresholds: set[tuple[Path | None, float]] = set()
        self._notification_lock = threading.Lock()

    def check(self, run_dir: Path | None = None) -> CostStatus:
        """Check current cost against budget.

        Returns CostStatus with information about whether a threshold
        was breached.
        """
        tracker = get_global_tracker(run_dir)
        try:
            total = tracker.total_cost_usd
        except (OSError, json.JSONDecodeError):
            logger.warning("Unable to read project cost log")
            total = 0.0

        if self.budget_usd <= 0:
            return CostStatus(total_usd=total)

        pct = total / self.budget_usd
        status = CostStatus(
            total_usd=total,
            budget_usd=self.budget_usd,
            percent_used=pct * 100,
            over_budget=pct >= 1.0,
        )

        with self._notification_lock:
            for threshold in self.thresholds:
                key = (tracker.path, threshold)
                if pct >= threshold and key not in self._notified_thresholds:
                    self._notified_thresholds.add(key)
                    status.threshold_breached = f"{int(threshold * 100)}%"
                    logger.warning(
                        "Cost guard: %.1f%% of $%.2f budget used ($%.4f)",
                        pct * 100,
                        self.budget_usd,
                        total,
                    )
                    break

        return status

    def should_pause(self, run_dir: Path | None = None) -> bool:
        """Return True if cost has breached a new threshold."""
        status = self.check(run_dir)
        return bool(status.threshold_breached)

    def format_display(self, run_dir: Path | None = None) -> str:
        """Format cost info for TUI display."""
        status = self.check(run_dir)
        if self.budget_usd <= 0:
            return f"Cost: ${status.total_usd:.4f} (no budget set)"

        bar_width = 20
        filled = int(bar_width * min(status.percent_used / 100, 1.0))
        bar = "█" * filled + "░" * (bar_width - filled)
        return (
            f"Cost: ${status.total_usd:.4f} / ${status.budget_usd:.2f} "
            f"[{bar}] {status.percent_used:.0f}%"
        )
