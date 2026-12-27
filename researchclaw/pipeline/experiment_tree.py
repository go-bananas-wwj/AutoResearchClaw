"""Experiment tree with a git ratchet (docs/AUTORESEARCH_ARCHITECTURE_CN.md §3.3).

Every implementation attempt is a node: a git commit in
``<run_dir>/experiment_tree/workspace`` plus one line in ``nodes.jsonl`` with
the result of each gate (syntax → method_checks → dry_run → formal → review →
data_hash).  ``best.json`` moves only through :meth:`ExperimentTree.promote`,
which requires every gate to pass and the primary metric to improve in the
ExperimentSpec direction — a failed or worse node can never replace the best.
Results are looked up by node id, never by guessing version directories.
"""

from __future__ import annotations

import json
import math
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GATES = ("syntax", "method_checks", "dry_run", "formal", "review", "data_hash")
RESULT_FIELDS = ("metric_key", "results_path", "results_sha256")


def is_paper_campaign(run_dir: Path) -> bool:
    from researchclaw.worker.jobs import read_job
    return (read_job(run_dir) or {}).get("paper_campaign") is True


def result_path(run_dir: Path, node_id: str) -> Path:
    return run_dir / ".formal_runs" / f"{run_dir.name[-6:]}-{node_id}" / "results.json"


def result_candidates(run_dir: Path, best: dict) -> list[Path]:
    """Do not let a different run prefix shadow a hash-bound winner."""
    if best.get("results_sha256") or is_paper_campaign(run_dir):
        return [result_path(run_dir, best["node"])]
    return sorted((run_dir / ".formal_runs").glob(f"*-{best['node']}/results.json"))


def condition_names(plan: dict | None, field: str) -> set[str]:
    """Exact condition identifiers declared by the model, including historical plan formats."""
    raw = (plan or {}).get(field)
    fields = ("id", "name", "method_id", "condition", "condition_id")
    names: set[str] = set()
    if isinstance(raw, dict) and not any(k in raw for k in fields):
        names.update(k for k in raw if isinstance(k, str) and k)
        raw = [v for v in raw.values() if isinstance(v, dict)]
    for item in raw if isinstance(raw, list) else [raw]:
        values = [item.get(k) for k in fields] if isinstance(item, dict) else [item]
        names.update(v.strip() for v in values if isinstance(v, str) and v.strip())
    return names


def primary_value(metrics: dict[str, Any] | None, key: str, plan: dict | None = None) -> float | None:
    """Prefer an explicit aggregate. Never pick a condition by dictionary order."""
    if not key or not isinstance(metrics, dict):
        return None

    def number(value: Any) -> float | None:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
        return None

    for name in (key, "metrics/" + key):
        if name in metrics:
            return number(metrics[name])
    candidates = {name[:-(len(key) + 1)]: value for name, value in metrics.items()
                  if isinstance(name, str) and name.endswith("/" + key)}
    proposed = condition_names(plan, "proposed_methods")
    controls = condition_names(plan, "baselines") | condition_names(plan, "ablations")
    primary_names = proposed - controls
    matches = [value for prefix, value in candidates.items()
               if prefix.removesuffix("/metrics").rsplit("/", 1)[-1] in primary_names]
    if len(matches) == 1:
        return number(matches[0])
    if len(candidates) == 1 and not (proposed or controls):
        return number(next(iter(candidates.values())))
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ExperimentTree:
    def __init__(self, run_dir: Path, direction: str) -> None:
        if direction not in ("minimize", "maximize"):
            raise ValueError(f"实验树需要明确的主指标方向，收到 {direction!r}")
        self.root = run_dir / "experiment_tree"
        self.workspace = self.root / "workspace"
        self.nodes_path = self.root / "nodes.jsonl"
        self.best_path = self.root / "best.json"
        self.direction = direction

    # ------------------------------------------------------------ git
    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.workspace), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def _ensure_repo(self) -> None:
        if (self.workspace / ".git").is_dir():
            return
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q")
        self._git("config", "user.email", "researchclaw@local")
        self._git("config", "user.name", "ResearchClaw")

    def commit(self, files: dict[str, str], message: str) -> str:
        self._ensure_repo()
        for path in self.workspace.rglob("*"):
            if path.is_file() and ".git" not in path.relative_to(self.workspace).parts:
                path.unlink()
        for name, content in files.items():
            target = self.workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "--allow-empty", "-m", message)
        return self._git("rev-parse", "HEAD")

    def files_at(self, commit: str) -> dict[str, str]:
        names = self._git("ls-tree", "-r", "--name-only", commit).splitlines()
        return {n: self._git("show", f"{commit}:{n}") + "\n" for n in names}

    # ------------------------------------------------------------ ledger
    def nodes(self) -> list[dict[str, Any]]:
        try:
            lines = self.nodes_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        latest: dict[str, dict[str, Any]] = {}
        for line in lines:
            if line.strip():
                node = json.loads(line)
                latest[node["id"]] = node  # later lines update earlier ones
        return list(latest.values())

    def node(self, node_id: str) -> dict[str, Any] | None:
        return next((n for n in self.nodes() if n["id"] == node_id), None)

    def _append(self, node: dict[str, Any]) -> dict[str, Any]:
        self.root.mkdir(parents=True, exist_ok=True)
        node["updated_at"] = _now()
        with self.nodes_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(node, ensure_ascii=False) + "\n")
        return node

    def add(self, files: dict[str, str], *, action: str, parent: str | None, stage: int,
            note: str = "") -> dict[str, Any]:
        node_id = f"n{len(self.nodes())}"
        commit = self.commit(files, f"{node_id} {action} (stage {stage}) {note}".strip())
        return self._append({"id": node_id, "parent": parent, "action": action, "stage": stage,
                             "commit": commit, "gates": {}, "metric": None, "status": "open",
                             "note": note, "created_at": _now()})

    def gate(self, node_id: str, gate: str, ok: bool, detail: str = "") -> dict[str, Any]:
        if gate not in GATES:
            raise ValueError(f"未知关卡 {gate}")
        node = self.node(node_id)
        if node is None:
            raise KeyError(node_id)
        node["gates"][gate] = {"ok": bool(ok), "detail": str(detail)[:2000], "at": _now()}
        if not ok:
            node["status"] = "failed"
            current = self.best()
            if current and current.get("node") == node_id:
                # 关卡复核失败（如指标定义域检查新增后重评）的节点不能继续当最佳，否则正确的新结果永远"不更优"
                self.best_path.unlink(missing_ok=True)
        return self._append(node)

    def set_metric(self, node_id: str, value: float | None, *, metric_key: str = "",
                   results_sha256: str = "") -> dict[str, Any]:
        node = self.node(node_id)
        if node is None:
            raise KeyError(node_id)
        node["metric"] = value if isinstance(value, (int, float)) and math.isfinite(value) else None
        for field in RESULT_FIELDS:
            node.pop(field, None)
        if results_sha256:
            root = self.root.parent
            node.update(metric_key=metric_key, results_sha256=results_sha256,
                        results_path=result_path(root, node_id).relative_to(root).as_posix())
        return self._append(node)

    # ------------------------------------------------------------ ratchet
    def results_intact(self, node: dict[str, Any]) -> bool:
        """A delegated run must retain the exact formal JSON that supplied its metric."""
        from researchclaw.data_acquisition.download import sha256_file
        root = self.root.parent
        if not node.get("results_sha256") and not is_paper_campaign(root):
            return True
        path = result_path(root, node["id"])
        try:
            return bool(node.get("metric_key") and node.get("results_path") == path.relative_to(root).as_posix()
                        and path.is_file() and not path.is_symlink() and not path.parent.is_symlink()
                        and path.resolve().is_relative_to(root.resolve())
                        and sha256_file(path) == node.get("results_sha256"))
        except (OSError, RuntimeError):
            return False

    def eligible_result(self, node: dict[str, Any]) -> bool:
        """A historical diagnostic can be intact but never eligible as a winner."""
        if not self.results_intact(node):
            return False
        if not node.get("results_sha256"):
            return True
        from researchclaw.pipeline.execution_contract import declared_stop, _strict_result_object, inspect_reports
        import yaml
        try:
            source = result_path(self.root.parent, node["id"])
            plan = self.root.parent / "stage-09/exp_plan.yaml"
            if plan.is_file():
                contract = yaml.safe_load(plan.read_text())
                if isinstance(contract, dict) and contract.get("result_contract"):
                    canonical, stop, errors = inspect_reports(source.parent, self.root.parent, contract, full=True)
                    return bool(canonical and not stop and not errors)
            report = _strict_result_object(source.read_bytes())
            return not declared_stop(report)
        except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
            return False

    def best(self) -> dict[str, Any] | None:
        try:
            best = json.loads(self.best_path.read_text())
            if not isinstance(best, dict):
                return None
            if best.get("results_sha256") or is_paper_campaign(self.root.parent):
                node = self.node(best.get("node"))
                if (not node or not self.eligible_result(node)
                        or any(best.get(k) != node.get(k) for k in (*RESULT_FIELDS, "commit", "metric"))
                        or not all(node["gates"].get(g, {}).get("ok") for g in GATES)):
                    return None
            return best
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def better(self, value: float, than: float | None) -> bool:
        if than is None:
            return True
        return value < than if self.direction == "minimize" else value > than

    def promote(self, node_id: str, required: tuple[str, ...] = GATES) -> tuple[bool, str]:
        """Make ``node_id`` the best only if every required gate passed and the metric improved."""
        from researchclaw.pipeline.result_checks import scientific_stop
        if scientific_stop(self.root.parent):
            return False, "项目已触发科学停止，禁止晋级"
        node = self.node(node_id)
        if node is None:
            return False, "节点不存在"
        missing = [g for g in required if not node["gates"].get(g, {}).get("ok")]
        if missing:
            return False, "未通过关卡：" + ", ".join(missing)
        if node["metric"] is None:
            return False, "没有有效主指标"
        if not self.eligible_result(node):
            return False, "正式结果缺失或与节点登记的 SHA-256 不一致"
        current = self.best()
        if current and not self.better(node["metric"], current.get("metric")):
            return False, f"主指标 {node['metric']} 未优于当前最佳 {current.get('metric')}（{self.direction}）"
        best = {"node": node_id, "commit": node["commit"], "metric": node["metric"],
                "direction": self.direction, "promoted_at": _now()}
        best.update({k: node[k] for k in RESULT_FIELDS if k in node})
        tmp = self.best_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(best, ensure_ascii=False, indent=1))
        tmp.replace(self.best_path)
        node["status"] = "best"
        self._append(node)
        return True, "已成为当前最佳"
