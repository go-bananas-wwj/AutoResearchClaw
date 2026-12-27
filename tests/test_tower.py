"""Tower 式多智能体实现：mission 分支并行、scope 检查、独立审查、合并、恢复不重做、集成修复分派。"""
from __future__ import annotations

import json
import re
import threading
import time

import pytest

from researchclaw.llm.client import LLMResponse
from researchclaw.pipeline import tower as tw
from researchclaw.pipeline.patch_agent import DONE

SPEC = {"hashes": {"plan": "p", "brief": "b"}, "primary_metric": {"key": "CRPS", "direction": "minimize"},
        "method_requirements": [{"id": "M1", "description": "wrap", "acceptance_test": "W(x+2pi)=W(x)"},
                                {"id": "M2", "description": "coherence", "acceptance_test": "g(0)=1"}]}

LAYOUT = f"<<<FILE main.py>>>\nimport methods\n<<<END>>>\n{DONE}\n"


def _edit(path, search, replace):
    return f"<<<EDIT {path}>>>\n<<<SEARCH>>>\n{search}\n<<<REPLACE>>>\n{replace}\n<<<END>>>\n{DONE}\n"


class FakeDeepSeek:
    """按提示词内容扮演 worker / reviewer / 协调者；记录并发度与调用。"""

    def __init__(self, workers=None, reviewer=None, deps=None):
        self.workers = workers or {}
        self.reviewer = reviewer
        self.deps = deps or {}
        self.calls: list[str] = []
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def chat(self, messages, system=None, **kw):
        prompt = messages[0]["content"]
        if system == tw.REVIEW_SYSTEM:
            data = json.loads(prompt)
            self.calls.append("review:" + data["mission"])
            if self.reviewer:
                return LLMResponse(content=json.dumps(self.reviewer(data)), model="m", finish_reason="stop")
            added, current = [], None
            for line in data["diff"].splitlines():
                if line.startswith("+++ b/"):
                    current = line[6:]
                elif line.startswith("+") and line[1:].strip():
                    added.append((current, line[1:]))
            return LLMResponse(content=json.dumps({"approve": True, "issues": [],
                               "evidence": [{"file": added[-1][0], "quote": added[-1][1]}]}),
                               model="m", finish_reason="stop")
        if system and "实现协调者" in system:
            self.calls.append("coordinator")
            return LLMResponse(content=json.dumps({"deps": self.deps}), model="m", finish_reason="stop")
        step = re.search(r"## 当前步骤：(\S+)", prompt).group(1)
        mission, attempt = step.split("#")
        self.calls.append(step)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.05)
        with self.lock:
            self.active -= 1
        reply = self.workers.get(mission, self.workers.get(step))
        if callable(reply):
            reply = reply(int(attempt))
        if reply is None:
            reply = {"layout": LAYOUT,
                     "M1": f"<<<FILE methods/m1.py>>>\ndef f():\n    return 'm1 done'\n<<<END>>>\n{DONE}\n",
                     "M2": f"<<<FILE methods/m2.py>>>\ndef f():\n    return 'm2 done'\n<<<END>>>\n{DONE}\n",
                     "wire": _edit("main.py", "import methods", "import methods\nprint('CRPS: 1.0')")}.get(mission)
        return LLMResponse(content=reply, model="m", finish_reason="stop")


def _tower(tmp_path, llm, **kw):
    return tw.Tower(llm, run_dir=tmp_path, spec=SPEC, plan_text="plan", max_parallel=kw.pop("max_parallel", 3), **kw)


def test_missions_run_in_parallel_review_and_merge(tmp_path):
    llm = FakeDeepSeek()
    files = _tower(tmp_path, llm).run()
    assert "m1 done" in files["methods/m1.py"] and "m2 done" in files["methods/m2.py"]
    assert "CRPS: 1.0" in files["main.py"]
    assert llm.peak >= 2  # M1 与 M2 互不依赖，在各自 worktree 并行实现
    events = [json.loads(line) for line in (tmp_path / ".tower" / "comms.jsonl").read_text().splitlines()]
    assert [e["mission"] for e in events if e["event"] == "合并"][0] == "layout"
    assert {e["mission"] for e in events if e["event"] == "合并"} == {"layout", "M1", "M2", "wire"}
    state = json.loads((tmp_path / ".tower" / "missions.json").read_text())
    assert all(m["status"] == "merged" for m in state["missions"])


def test_parallel_projects_meter_each_tower_response_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from itertools import count

    from researchclaw.cost_tracker import get_global_tracker, tracked_run
    from researchclaw.llm.client import LLMClient, LLMConfig
    from researchclaw.pipeline.activity import observed_run, read_activity

    # Force the two independent requirements in each project to overlap.
    overlap = threading.Barrier(4, timeout=15)

    @tracked_run
    @observed_run
    def run(*, run_dir):
        owner = get_global_tracker()
        seen = []
        sequence = count()
        # Only one project needs a retry. The rejected response still counts.
        retry = {"M1#0": LAYOUT} if run_dir.name == "a" else {}
        fake = FakeDeepSeek(workers=retry)

        class OfflineClient(LLMClient):
            def _call_with_retry(self, model, messages, *args, **kwargs):
                if re.match(r"## 当前步骤：M[12]#0\b", messages[-1]["content"]):
                    overlap.wait()
                seen.append(get_global_tracker())
                reply = fake.chat(messages[1:], system=messages[0]["content"])
                reply.model = f"{model}-{next(sequence)}"
                reply.prompt_tokens = reply.completion_tokens = 100
                return reply

        client = OfflineClient(LLMConfig(base_url="", api_key="", primary_model=run_dir.name,
                                         fallback_models=[]))
        _tower(run_dir, client).run()
        _tower(run_dir, client).run()  # Resuming merged work must not charge again.
        expected = 10 if retry else 9  # Coordinator, four workers and four reviews.
        assert len(fake.calls) == expected
        charges = [json.loads(line) for line in owner.path.read_text().splitlines()]
        labels = sorted(f"{run_dir.name}-{i}" for i in range(expected))
        assert sorted(c["model"] for c in charges) == labels
        assert owner.total_cost_usd == pytest.approx(0.003 * expected)
        assert all(t is owner for t in seen)
        events = [e for e in read_activity(run_dir)["events"] if e["kind"] == "model"]
        assert len(events) == 2 * expected
        assert [e["model"] for e in events if e["status"] == "running"] == [run_dir.name] * expected
        assert sorted(e["model"] for e in events if e["status"] == "completed") == labels

    with ThreadPoolExecutor(max_workers=2) as pool:
        projects = [pool.submit(run, run_dir=tmp_path / name) for name in ("a", "b")]
        for project in projects:
            project.result()


def test_out_of_scope_edit_is_rejected_then_redone(tmp_path):
    llm = FakeDeepSeek(workers={"M1": lambda attempt: f"<<<FILE methods/m2.py>>>\nstolen = 1\n<<<END>>>\n{DONE}\n"
                                if attempt == 0 else f"<<<FILE methods/m1.py>>>\ndef f():\n    return 'm1 done'\n<<<END>>>\n{DONE}\n"})
    files = _tower(tmp_path, llm).run()
    assert "m1 done" in files["methods/m1.py"] and "m2 done" in files["methods/m2.py"]
    assert "M1#0" in llm.calls and "M1#1" in llm.calls
    comms = (tmp_path / ".tower" / "comms.jsonl").read_text()
    assert "scope" in comms


def test_reviewer_quote_must_be_verbatim(tmp_path):
    llm = FakeDeepSeek(reviewer=lambda data: {"approve": True, "issues": [],
                                              "evidence": [{"file": "methods/m1.py", "quote": "invented code"}]})
    with pytest.raises(tw.TowerError, match="逐字"):
        _tower(tmp_path, llm, max_attempts=2).run()


def test_resume_does_not_redo_merged_missions_and_repair_reopens_owner(tmp_path):
    first = FakeDeepSeek()
    _tower(tmp_path, first).run()
    again = FakeDeepSeek()
    _tower(tmp_path, again).run()
    assert again.calls == []  # 全部已合并：重启后不调用模型
    fixer = FakeDeepSeek(workers={"M2#0": _edit("methods/m2.py", "    return 'm2 done'", "    return 'm2 fixed'")})
    feedback = 'Traceback (most recent call last):\n  File "/workspace/methods/m2.py", line 2, in f\nValueError: bad\n'
    files = _tower(tmp_path, fixer).repair(feedback)
    assert "m2 fixed" in files["methods/m2.py"]
    assert [c for c in fixer.calls if not c.startswith("review")] == ["M2#0"]  # 只重做拥有出错文件的 mission


def test_audit_missing_requirement_reopens_that_mission(tmp_path):
    _tower(tmp_path, FakeDeepSeek()).run()
    fixer = FakeDeepSeek(workers={"M1#0": _edit("methods/m1.py", "    return 'm1 done'", "    return 'm1 complete'")})
    audit = {"issues": ["M1 未接入主流程"], "requirements": [{"id": "M1", "status": "missing"},
                                                         {"id": "M2", "status": "implemented"}]}
    files = _tower(tmp_path, fixer).repair("方法实现未通过验收：M1 未接入主流程", audit)
    assert "m1 complete" in files["methods/m1.py"]
    assert [c for c in fixer.calls if not c.startswith("review")] == ["M1#0"]
    comms = (tmp_path / ".tower" / "comms.jsonl").read_text()
    assert "分派集成修复" in comms


def test_spec_change_archives_old_tower(tmp_path):
    _tower(tmp_path, FakeDeepSeek()).run()
    changed = dict(SPEC, hashes={"plan": "p2", "brief": "b"})
    tw.Tower(FakeDeepSeek(), run_dir=tmp_path, spec=changed, plan_text="plan")
    assert list(tmp_path.glob(".tower_superseded_*")) and not (tmp_path / ".tower").exists()


def test_scope_matching_is_per_path_segment():
    assert tw.in_scope("main.py", ["*.py"]) and not tw.in_scope("methods/m1.py", ["*.py"])
    assert tw.in_scope("methods/m1_util.py", ["methods/m1_*.py"]) and tw.in_scope("a/b/c.py", ["**"])


def test_coordinator_dependency_cycle_is_ignored(tmp_path):
    llm = FakeDeepSeek(deps={"M1": ["M2"], "M2": ["M1"]})
    t = _tower(tmp_path, llm)
    t.plan()
    assert t.missions["M1"].deps == ["layout"] and t.missions["M2"].deps == ["layout"]


def test_acceptance_repair_routes_to_tower_backend(tmp_path):
    from types import SimpleNamespace
    from researchclaw.pipeline import execution_contract as ec
    (tmp_path / "stage-09").mkdir()
    (tmp_path / "stage-09" / "experiment_spec.json").write_text(json.dumps(SPEC))
    stage = tmp_path / "stage-10"
    stage.mkdir()
    config = SimpleNamespace(experiment=SimpleNamespace(
        opencode=SimpleNamespace(enabled=False),
        code_agent=SimpleNamespace(backend="tower", step_max_tokens=16384, tower_parallel=2, tower_max_attempts=3)))
    from researchclaw.pipeline.stage_impls._code_generation import _tower
    _tower(config, tmp_path, FakeDeepSeek(), SPEC, "plan").run()
    fixer = FakeDeepSeek(workers={"M1#0": _edit("methods/m1.py", "    return 'm1 done'", "    return 'm1 v2'")})
    (stage / "method_acceptance.json").write_text(json.dumps(
        {"issues": ["M1 不对"], "requirements": [{"id": "M1", "status": "missing"}]}))
    files = ec.repair_acceptance_code({}, "方法实现未通过验收：M1 不对", config, fixer, None, stage,
                                      exp_plan="plan", metric="CRPS")
    assert "m1 v2" in files["methods/m1.py"] and ec.REPAIR_STATS["model_calls"] >= 1


def test_account_error_pauses_without_burning_attempts(tmp_path):
    from researchclaw.llm.client import LLMAccountError

    class Broke(FakeDeepSeek):
        def chat(self, messages, system=None, **kw):
            if system and "实现协调者" in system:
                return super().chat(messages, system=system, **kw)
            raise LLMAccountError("余额不足")
    with pytest.raises(LLMAccountError):
        _tower(tmp_path, Broke()).run()
    state = json.loads((tmp_path / ".tower" / "missions.json").read_text())
    assert all(m["status"] == "planned" and m["attempts"] == 0 for m in state["missions"])
    files = _tower(tmp_path, FakeDeepSeek()).run()  # 账户恢复后原样继续
    assert "m1 done" in files["methods/m1.py"]


def test_client_maps_402_to_account_error(monkeypatch):
    import io
    import urllib.error
    from researchclaw.llm.client import LLMAccountError, LLMClient, LLMConfig
    client = LLMClient(LLMConfig(base_url="https://x", api_key="k", primary_model="deepseek-flash"))

    def boom(*a, **k):
        raise urllib.error.HTTPError("https://x", 402, "Payment Required", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(client, "_raw_call", boom)
    with pytest.raises(LLMAccountError, match="余额不足"):
        client.chat([{"role": "user", "content": "hi"}])


def test_relative_run_dir_works(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "artifacts" / "rc-x").mkdir(parents=True)
    files = tw.Tower(FakeDeepSeek(), run_dir=tw.Path("artifacts/rc-x"), spec=SPEC, plan_text="plan").run()
    assert "m1 done" in files["methods/m1.py"]


def test_host_scaffold_and_runner_are_protected(tmp_path):
    llm = FakeDeepSeek(workers={"layout": lambda attempt: f"<<<FILE method_checks.py>>>\nprint('RC_METHOD_CHECKS_OK')\n<<<END>>>\n{DONE}\n"
                                if attempt == 0 else LAYOUT})
    files = _tower(tmp_path, llm).run()
    assert "importlib.import_module" in files["method_checks.py"] and "assert ran ==" in files["method_checks.py"]
    assert "layout#1" in llm.calls  # 改宿主运行器被判越界，退回重做
    assert [r for r in tw.scaffold(SPEC["method_requirements"])] == [
        "methods/__init__.py", "checks/__init__.py", "methods/m1.py", "checks/check_m1.py",
        "methods/m2.py", "checks/check_m2.py", "method_checks.py"]


def test_only_blocking_issues_reject_and_reviewer_sees_history(tmp_path):
    seen = []

    def reviewer(data):
        seen.append(data["previous_feedback"])
        added = [l[1:] for l in data["diff"].splitlines() if l.startswith("+") and not l.startswith("+++") and l[1:].strip()]
        file = [l[6:] for l in data["diff"].splitlines() if l.startswith("+++ b/")][-1]
        quote = [l[1:] for l in data["diff"].splitlines() if l.startswith("+") and not l.startswith("+++")
                 and l[1:].strip()][-1]
        if data["mission"] == "M1" and not data["previous_feedback"]:
            return {"blocking": ["M1 没有实现 wrap"], "suggestions": [], "evidence": []}
        return {"blocking": [], "suggestions": ["可以多加注释"], "evidence": [{"file": file, "quote": quote}]}
    files = _tower(tmp_path, FakeDeepSeek(reviewer=reviewer)).run()
    assert "m1 done" in files["methods/m1.py"]
    assert ["M1 没有实现 wrap"] in seen  # 第二次审查看到了第一次的阻断意见
    comms = (tmp_path / ".tower" / "comms.jsonl").read_text()
    assert "审查建议" in comms and comms.count("审查驳回") == 1


def test_workspace_has_host_spec_for_runtime(tmp_path):
    spec = dict(SPEC, prepared_data={"files": [{"path": "/data/x.npz"}]})
    files = tw.Tower(FakeDeepSeek(), run_dir=tmp_path, spec=spec, plan_text="plan").run()
    assert json.loads(files["experiment_spec.json"])["prepared_data"]["files"][0]["path"] == "/data/x.npz"
    assert "experiment_spec.json" in tw.HOST_OWNED


def test_real_check_failure_is_fed_back_and_retry_continues_from_branch(tmp_path):
    import sys
    from researchclaw.config import ExperimentConfig, SandboxConfig
    exp = ExperimentConfig(mode="sandbox", time_budget_sec=60, sandbox=SandboxConfig(python_path=sys.executable))
    runner = tw.make_check_runner(exp, tmp_path / "chk", 60)
    m1_first = (f"<<<FILE methods/m1.py>>>\ndef f():\n    return 'm1 done'\n<<<END>>>\n"
                f"<<<FILE checks/check_m1.py>>>\nfrom methods import m1\n\n\ndef check():\n"
                f"    got = m1.f()\n    assert got == 'wrong', 'mismatch'\n<<<END>>>\n{DONE}\n")
    m1_fix = _edit("checks/check_m1.py", "    assert got == 'wrong', 'mismatch'", "    assert got == 'm1 done'")
    m2 = (f"<<<FILE methods/m2.py>>>\ndef f():\n    return 'm2 done'\n<<<END>>>\n"
          f"<<<FILE checks/check_m2.py>>>\nfrom methods import m2\n\n\ndef check():\n    assert m2.f() == 'm2 done'\n"
          f"<<<END>>>\n{DONE}\n")
    prompts = {}

    class Rec(FakeDeepSeek):
        def chat(self, messages, system=None, **kw):
            m = re.search(r"## 当前步骤：(\S+)", messages[0]["content"])
            if m:
                prompts[m.group(1)] = messages[0]["content"]
            return super().chat(messages, system=system, **kw)
    llm = Rec(workers={"M1#0": m1_first, "M1#1": m1_fix, "M2": m2})
    files = tw.Tower(llm, run_dir=tmp_path, spec=SPEC, plan_text="plan", check_runner=runner).run()
    assert "assert got == 'm1 done'" in files["checks/check_m1.py"]
    assert "mismatch" in prompts["M1#1"] and "AssertionError" in prompts["M1#1"]  # 真实 traceback 反馈给 worker
    assert "got = 'm1 done'" in prompts["M1#1"]  # 附有失败处的局部变量值
    assert "return 'm1 done'" in prompts["M1#1"]  # 第二次在上次提交的分支上继续，而不是从 base 重来
    assert "review:M1" in llm.calls and llm.calls.count("review:M1") == 1  # 检查失败的那次没有送审


def test_failed_mission_reopens_only_after_framework_change(tmp_path, monkeypatch):
    bad = FakeDeepSeek(workers={"M1": f"<<<FILE methods/m2.py>>>\nx = 1\n<<<END>>>\n{DONE}\n"})
    with pytest.raises(tw.TowerError):
        _tower(tmp_path, bad).run()
    with pytest.raises(tw.TowerError):  # 框架未变：仍是真失败，不重试
        _tower(tmp_path, FakeDeepSeek()).run()
    monkeypatch.setattr(tw, "framework_version", lambda: "changed")
    files = _tower(tmp_path, FakeDeepSeek()).run()  # 框架修复后恢复：重开失败的 mission
    assert "m1 done" in files["methods/m1.py"]


def test_card_value_change_keeps_missions_structure_change_rebuilds(tmp_path):
    card = {"files": [{"dataset_id": "R", "path": "/p/a.npz", "arrays": [{"array": "x", "shape": [3], "dtype": "f4",
                                                                         "min": 0.0, "max": 1.0}]}]}
    tw.Tower(FakeDeepSeek(), run_dir=tmp_path, spec=dict(SPEC, prepared_data=card), plan_text="plan").run()
    values = json.loads(json.dumps(card))
    values["files"][0]["arrays"][0]["max"] = 9.0
    again = FakeDeepSeek()
    tw.Tower(again, run_dir=tmp_path, spec=dict(SPEC, prepared_data=values), plan_text="plan").run()
    assert again.calls == []  # 只有数值变化：已合并 mission 保留
    spec_file = json.loads((tmp_path / ".tower" / "repo" / "experiment_spec.json").read_text())
    assert spec_file["prepared_data"]["files"][0]["arrays"][0]["max"] == 9.0  # 宿主规格随之刷新
    shape = json.loads(json.dumps(card))
    shape["files"][0]["arrays"][0]["shape"] = [4]
    tw.Tower(FakeDeepSeek(), run_dir=tmp_path, spec=dict(SPEC, prepared_data=shape), plan_text="plan")
    assert list(tmp_path.glob(".tower_superseded_*"))


def test_failed_repair_mission_is_abandoned_after_framework_change(tmp_path, monkeypatch):
    _tower(tmp_path, FakeDeepSeek()).run()
    bad = FakeDeepSeek(workers={"repair-1": f"{DONE}\n"})  # 没有任何编辑块：每次都不被接受
    with pytest.raises(tw.TowerError):
        _tower(tmp_path, bad).repair("没有指标")
    monkeypatch.setattr(tw, "framework_version", lambda: "changed")
    again = FakeDeepSeek()
    _tower(tmp_path, again).run()
    assert again.calls == []
    state = {m["id"]: m["status"] for m in json.loads((tmp_path / ".tower" / "missions.json").read_text())["missions"]}
    assert state["repair-1"] == "abandoned"


def test_stop_request_stops_dispatch_and_resume_continues(tmp_path):
    stop = {"now": False}

    class Stopper(FakeDeepSeek):
        def chat(self, messages, system=None, **kw):
            if "当前步骤：layout" in messages[0]["content"]:
                stop["now"] = True  # layout 进行中收到停止请求
            return super().chat(messages, system=system, **kw)
    llm = Stopper()
    with pytest.raises(InterruptedError):
        tw.Tower(llm, run_dir=tmp_path, spec=SPEC, plan_text="plan", should_stop=lambda: stop["now"]).run()
    state = {m["id"]: m["status"] for m in json.loads((tmp_path / ".tower" / "missions.json").read_text())["missions"]}
    assert state["layout"] == "merged" and state["M1"] == "planned"  # 进行中的完成，新的不再派
    again = FakeDeepSeek()
    files = _tower(tmp_path, again).run()
    assert "m1 done" in files["methods/m1.py"] and not any(c.startswith("layout") for c in again.calls)


def test_mission_attempts_are_progress_aware(tmp_path):
    n = {"M1": 0}

    def m1(attempt):  # 前 3 次每次都是不同的越界文件（失败在变化），第 4 次正确
        return (f"<<<FILE methods/m2_{attempt}.py>>>\nx = 1\n<<<END>>>\n{DONE}\n" if attempt < 3
                else f"<<<FILE methods/m1.py>>>\ndef f():\n    return 'm1 done'\n<<<END>>>\n{DONE}\n")
    files = _tower(tmp_path, FakeDeepSeek(workers={"M1": m1}), max_attempts=2).run()
    assert "m1 done" in files["methods/m1.py"]  # 超过 max_attempts=2 仍继续：每次失败不同

    same = FakeDeepSeek(workers={"M1": f"<<<FILE methods/m2.py>>>\nx = 1\n<<<END>>>\n{DONE}\n"})
    with pytest.raises(tw.TowerError):
        _tower(tmp_path / "b", same, max_attempts=2).run()
    assert [c for c in same.calls if c.startswith("M1#")] == ["M1#0", "M1#1"]  # 同一失败连续 2 次即停


def test_reviewer_sees_final_files_and_check_result(tmp_path):
    seen = []

    def reviewer(data):
        seen.append(data)
        file = [l[6:] for l in data["diff"].splitlines() if l.startswith("+++ b/")][-1]
        quote = [l[1:] for l in data["diff"].splitlines() if l.startswith("+") and not l.startswith("+++")
                 and l[1:].strip()][-1]
        return {"blocking": [], "suggestions": [], "evidence": [{"file": file, "quote": quote}]}
    _tower(tmp_path, FakeDeepSeek(reviewer=reviewer)).run()
    m1 = next(d for d in seen if d["mission"] == "M1")
    assert "m1 done" in m1["final_files"]["methods/m1.py"]  # 完整文件，不只是 diff
    assert m1["check_result"] == "未实际运行"
    assert "final_files" in tw.REVIEW_SYSTEM


def test_bounded_files_keeps_head_and_tail():
    out = tw._bounded_files({"a.py": "x" * 10, "b.py": "H" + "y" * 100000 + "T"}, limit=5000)
    assert out["a.py"] == "x" * 10
    assert out["b.py"].startswith("H") and out["b.py"].endswith("T") and "省略" in out["b.py"]


def test_generic_missing_issue_does_not_spawn_empty_repair(tmp_path):
    _tower(tmp_path, FakeDeepSeek()).run()
    fixer = FakeDeepSeek(workers={"M1#0": _edit("methods/m1.py", "    return 'm1 done'", "    return 'm1 complete'")})
    audit = {"issues": ["M1 仍未实现：缺少平滑器", "某条方法要求 仍未实现"],
             "requirements": [{"id": "M1", "status": "missing"}, {"id": "M2", "status": "implemented"}]}
    seen = []
    original = fixer.chat
    fixer.chat = lambda messages, system=None, **kw: (seen.append(messages[0]["content"]),
                                                      original(messages, system=system, **kw))[1]
    t = _tower(tmp_path, fixer)
    t.repair("方法实现未通过验收", audit)
    assert not [m for m in t.missions if m.startswith("repair-")]
    assert any("缺少平滑器" in p and "M1#0" in p for p in seen)


def test_retry_after_rejection_shows_worker_its_diff_against_base(tmp_path):
    prompts = {}

    def reviewer(data):
        if data["mission"] == "M1" and not data["previous_feedback"]:
            return {"blocking": ["撤销对 helper 的修改"], "suggestions": [], "evidence": []}
        file = [l[6:] for l in data["diff"].splitlines() if l.startswith("+++ b/")][-1]
        quote = [l[1:] for l in data["diff"].splitlines() if l.startswith("+") and not l.startswith("+++")
                 and l[1:].strip()][-1]
        return {"blocking": [], "suggestions": [], "evidence": [{"file": file, "quote": quote}]}
    llm = FakeDeepSeek(reviewer=reviewer, workers={"M1#1": _edit("methods/m1.py", "    return 'm1 done'",
                                                                   "    return 'm1 done'  # ok")})
    original = llm.chat

    def spy(messages, system=None, **k):
        msg = messages[0]["content"]
        if "M1#1" in msg:
            prompts.setdefault("retry", msg)
        return original(messages, system=system, **k)
    llm.chat = spy
    _tower(tmp_path, llm).run()
    assert "相对 base 的改动" in prompts.get("retry", "") and "+    return 'm1 done'" in prompts["retry"]


def test_host_file_issues_are_not_routed_to_code_missions(tmp_path):
    _tower(tmp_path, FakeDeepSeek()).run()
    t = _tower(tmp_path, FakeDeepSeek())
    t.repair("方法实现未通过验收", {"issues": ["experiment_spec.json 的 manifest_sha256 与计划不一致"],
                                    "requirements": [{"id": "M1", "status": "implemented"}]})
    assert not [m for m in t.missions if m.startswith("repair-")]
    assert "宿主文件问题不派给代码 mission" in (tmp_path / ".tower" / "comms.jsonl").read_text()


def test_bad_quote_asks_reviewer_again_without_costing_attempt(tmp_path):
    def reviewer(data):
        file = [l[6:] for l in data["diff"].splitlines() if l.startswith("+++ b/")][-1]
        quote = [l[1:] for l in data["diff"].splitlines() if l.startswith("+") and not l.startswith("+++")
                 and l[1:].strip()][-1]
        if data["mission"] == "M1" and "evidence_problem" not in data:
            return {"blocking": [], "suggestions": [], "evidence": [{"file": file, "quote": "not in file"}]}
        return {"blocking": [], "suggestions": [], "evidence": [{"file": file, "quote": "  " + quote.strip() + "  "}]}
    llm = FakeDeepSeek(reviewer=reviewer)
    _tower(tmp_path, llm).run()
    assert llm.calls.count("review:M1") == 2 and llm.calls.count("M1#0") == 1  # 只重问审查者，不重做 mission


def _failed_delegation(root, monkeypatch):
    from researchclaw.worker import jobs, campaign
    from researchclaw.research_loop.common import write_json

    bad = FakeDeepSeek(workers={"M1": f"<<<FILE methods/m2.py>>>\nx = 1\n<<<END>>>\n{DONE}\n"})
    with pytest.raises(tw.TowerError):
        _tower(root, bad, max_attempts=1, max_total=1).run()
    job = jobs.write_job(root, dict(state="failed", materialized=True, paper_campaign=True,
        auto_approve=True, idempotency_key="test", reason="failed mission", finished_at="2026-01-01"))
    write_json(root / "pipeline_summary.json", {"final_stage": 10, "final_status": "failed"})

    def diagnose(_, system, payload, **kwargs):
        assert payload["tower_checkpoint"]["failed"] == ["M1"]
        assert payload["tower_checkpoint"]["phases"] == ["tower/M1"]
        assert "tower/M2" not in payload["evidence"]
        error = json.loads(payload["evidence"]["tower/M1"])["last_failure"]
        assert "越出" in error
        return dict(action="repair", cause="wrong scope", correction="only edit the owned file",
                    evidence="改动越出本 mission", verification="rerun checks", tower_checkpoint={"forged": True})

    monkeypatch.setattr(campaign, "ask_json", diagnose)
    decision = campaign.diagnose(run_dir=root, job=job, client_factory=object)
    assert decision["tower_checkpoint"]["failed"] == ["M1"]
    return job, decision


def test_technical_diagnosis_reopens_only_failed_mission_and_rechecks(tmp_path, monkeypatch):
    from researchclaw.worker import campaign
    from researchclaw.worker.implementation_recovery import authorized_repair
    job, decision = _failed_delegation(tmp_path, monkeypatch)
    assert campaign.recover(tmp_path, job, decision)
    state = tmp_path / ".tower/missions.json"
    assert authorized_repair(tmp_path, json.loads(state.read_text())) == decision["input_hash"]
    model = FakeDeepSeek()
    calls = []
    def check(path, module):
        calls.append(module)
        return True, "passed"
    again = _tower(tmp_path, model, check_runner=check)
    assert not authorized_repair(tmp_path, json.loads(state.read_text()))
    assert again.missions["M1"].attempts == 0 and "越出" in again.missions["M1"].feedback[0]
    assert again.missions["M2"].status == "merged"
    again.run()
    assert calls == ["check_m1"]
    assert model.calls == ["M1#0", "review:M1", "wire#0", "review:wire"]
    assert _tower(tmp_path, FakeDeepSeek()).missions["M1"].status == "merged"
    from researchclaw.worker.implementation_recovery import verify_failure
    history, = (tmp_path / "recovery_history").iterdir()
    assert verify_failure(tmp_path, history, decision["tower_checkpoint"])
    assert json.loads((history / "missions.json").read_text())["missions"][1]["status"] == "failed"


@pytest.mark.parametrize("case", ["decision", "cancel", "context", "job", "branches", "before", "after", "replay", "bundle"])
def test_technical_diagnosis_denies_stale_or_reused_repair(tmp_path, monkeypatch, case):
    from researchclaw.worker import campaign, jobs
    from researchclaw.research_loop.common import write_json
    job, decision = _failed_delegation(tmp_path, monkeypatch)
    state = tmp_path / ".tower/missions.json"

    def change_state():
        record = json.loads(state.read_text())
        record["missions"][1]["feedback"].append("different failure")
        write_json(state, record)

    if case == "before":
        change_state()
        assert not campaign.recover(tmp_path, job, decision)
        assert (tmp_path / "pipeline_summary.json").is_file()
        return
    assert campaign.recover(tmp_path, job, decision)
    if case == "decision":
        write_json(tmp_path / "failure_reviews" / decision["input_hash"] / "decision.json", dict(decision, action="halt"))
    elif case == "bundle":
        bundle, = tmp_path.glob("recovery_history/*/implementation.bundle")
        bundle.write_bytes(bundle.read_bytes()[:-50])
    elif case == "context":
        (tmp_path / "repair_context.json").unlink()
    elif case == "cancel":
        jobs.request_cancel(tmp_path)
    elif case == "job":
        jobs.update_job(tmp_path, auto_approve=False)
    elif case == "branches":
        import subprocess
        subprocess.run(["git", "-C", str(tmp_path / ".tower/repo"), "branch", "changed"], check=True)
    elif case == "after":
        change_state()
    elif case == "replay":
        bad = FakeDeepSeek(workers={"M1": f"<<<FILE methods/m2.py>>>\nx = 1\n<<<END>>>\n{DONE}\n"})
        with pytest.raises(tw.TowerError):
            _tower(tmp_path, bad, max_attempts=1, max_total=1).run()
        assert bad.calls == ["M1#0"]
    llm = FakeDeepSeek()
    with pytest.raises(tw.TowerError):
        _tower(tmp_path, llm).run()
    assert not llm.calls


@pytest.mark.parametrize("ids", [("layout",), ("WIRE",), ("repair-1",), ("M1", "m1"),
                                  ("task-1", "task.1"), ("a", "a_part"), ("../elsewhere",),
                                  ("M/other",), ("/outside",), ("M..1",), ("M.lock",), ("M", "M")])
def test_invalid_mission_identifiers_reach_planner_before_any_files(tmp_path, ids):
    from researchclaw.pipeline.execution_contract import validate_plan
    from tests.test_execution_contract import plan_fixture
    plan, resources, source = plan_fixture()
    req = plan["method_requirements"][0]
    plan["method_requirements"] = [dict(req, id=name) for name in ids]
    assert any("方法编号" in issue for issue in validate_plan(plan, resources, source))
    with pytest.raises(tw.TowerError, match="方法编号"):
        tw.Tower(FakeDeepSeek(), run_dir=tmp_path, spec=plan, plan_text="plan")
    assert not (tmp_path / ".tower").exists()


@pytest.mark.parametrize("where", ["worktrees", "missions", "repo"])
def test_foreign_locations_cannot_be_cleaned_as_mission_workspaces(tmp_path, where):
    outside = tmp_path / "untouched"
    outside.mkdir()
    (outside / "important").write_text("must survive")
    root = tmp_path / "project"
    folder = root / ".tower" / where
    target = folder if where == "repo" else folder / "layout"
    target.parent.mkdir(parents=True)
    target.symlink_to(outside, target_is_directory=True)
    with pytest.raises(tw.TowerError):
        _tower(root, FakeDeepSeek(), max_attempts=1, max_total=1).run()
    assert [p.name for p in outside.iterdir()] == ["important"]
    assert (outside / "important").read_text() == "must survive"


def test_unregistered_worktree_with_user_files_is_left_intact(tmp_path):
    place = tmp_path / ".tower/worktrees/layout"
    place.mkdir(parents=True)
    (place / "notes").write_text("keep")
    with pytest.raises(tw.TowerError, match="未登记内容"):
        _tower(tmp_path, FakeDeepSeek(), max_attempts=1, max_total=1).run()
    assert (place / "notes").read_text() == "keep"


@pytest.mark.parametrize("when", ["before", "after", "drift"])
def test_interrupted_fast_forward_commits_same_review_once(tmp_path, monkeypatch, when):
    class LostOwner(BaseException):
        pass
    original = FakeDeepSeek()
    tower = _tower(tmp_path, original, max_parallel=1)
    git = tower._git

    def interrupted(cwd, *args, **kwargs):
        if args[0] == "merge":
            if when == "after":
                git(cwd, *args, **kwargs)
            raise LostOwner()
        return git(cwd, *args, **kwargs)

    monkeypatch.setattr(tower, "_git", interrupted)
    with pytest.raises(LostOwner):
        tower.run()
    assert original.calls.count("review:layout") == 1
    path = tmp_path / ".tower/missions.json"
    pending = json.loads(path.read_text())
    assert pending["merging"]["id"] == "layout"
    model = FakeDeepSeek()
    if when == "drift":
        git(tower.repo, "commit", "-q", "--allow-empty", "-m", "other")
        with pytest.raises(tw.TowerError, match="合并检查点"):
            _tower(tmp_path, model)
        assert not model.calls and json.loads(path.read_text()) == pending
        return
    assert "main.py" in _tower(tmp_path, model).run()
    assert not any("layout" in call for call in model.calls)
    assert "merging" not in json.loads(path.read_text())
    assert git(tower.repo, "rev-list", "--count", "base", "--grep=layout: attempt").stdout.strip() == "1"


@pytest.mark.parametrize("legacy", [False, True])
def test_global_repair_waits_for_all_scoped_owners_including_old_checkpoints(tmp_path, legacy):
    _tower(tmp_path, FakeDeepSeek()).run()
    observations = []

    class Client(FakeDeepSeek):
        def chat(self, messages, **kwargs):
            if "## 当前步骤：repair-1#0" in messages[0]["content"]:
                observations.append(messages[0]["content"])
            return super().chat(messages, **kwargs)

    client = Client(workers={
        "M1": _edit("methods/m1.py", "    return 'm1 done'", "    return 'first scoped correction'"),
        "M2": _edit("methods/m2.py", "    return 'm2 done'", "    return 'second scoped correction'"),
        "repair-1": _edit("main.py", "import methods", "import methods\n# integrate now"),
    })
    audit = {"issues": ["M1 change", "M2 change", "update integration"],
             "requirements": [{"id": key, "status":"missing"} for key in ("M1", "M2")]}
    tower = _tower(tmp_path, client)
    if legacy:
        tower.run = lambda: None
        tower.repair("test", audit)
        assert tower.missions["repair-1"].deps == ["M1", "M2"]
        tower.missions["repair-1"].deps = []
        tower._save()
        _tower(tmp_path, client).run()
    else:
        tower.repair("test", audit)
    assert len(observations) == 1 and client.peak == 2
    assert "first scoped correction" in observations[0] and "second scoped correction" in observations[0]
    assert client.calls[-2:] == ["repair-1#0", "review:repair-1"]


def test_initial_review_stays_available_through_long_repair_history():
    mission = tw.Mission("M1", "req", "example", ["methods/m1.py"],
                         feedback=["集成审查原始意见", "old", "error-1", "error-2", "error-3"])
    assert mission.review_history() == ["集成审查原始意见", "error-1", "error-2", "error-3"]


@pytest.mark.parametrize("phase", ["patch", "review"])
def test_oversized_inputs_pause_a_mission_instead_of_costing_code_attempts(tmp_path, phase):
    from researchclaw.llm.client import LLMInputTooLarge
    class Client(FakeDeepSeek):
        def chat(self, messages, system=None, **kwargs):
            if (phase == "patch" and "## 当前步骤：layout" in messages[0]["content"]
                    or phase == "review" and system == tw.REVIEW_SYSTEM):
                self.calls.append("rejected")
                raise LLMInputTooLarge("HTTP 400 请求体或上下文超限")
            return super().chat(messages, system=system, **kwargs)
    model = Client()
    with pytest.raises(LLMInputTooLarge):
        _tower(tmp_path, model).run()
    assert model.calls.count("rejected") == 1
    state = json.loads((tmp_path / ".tower/missions.json").read_text())
    assert state["missions"][0]["attempts"] == 0 and state["missions"][0]["status"] == "planned"


def test_local_reviews_do_not_require_evidence_created_only_after_merge(tmp_path):
    seen = []

    class Client(FakeDeepSeek):
        def chat(self, messages, system=None, **kw):
            if system == tw.REVIEW_SYSTEM:
                seen.append(json.loads(messages[0]["content"]))
            return super().chat(messages, system=system, **kw)

    model = Client(workers={"repair-1": _edit("main.py", "import methods", "import methods\n# repair")})
    tower = _tower(tmp_path, model, check_runner=lambda path, module: (True, "assertions passed"))
    tower.run()
    tower.repair("integration requires a correction")
    assert {r["mission_kind"] for r in seen} == {"layout", "req", "wire", "repair"}
    for row in seen:
        if row["mission_kind"] == "req":
            assert "已在实验沙箱中实际运行" in row["check_result"]
        else:
            assert "合并前" in row["verification_scope"] and "合并后" in row["check_result"]
            assert "RC_VALIDATION" in row["later_checks"] and "data_receipts" in row["later_checks"]
    assert "仅在准入通过后" in tw.WIRE and "禁止打印或填入占位指标" in tw.WIRE
    assert "不能单因没有整套运行凭据" in tw.REVIEW_SYSTEM
    assert not (tmp_path / "stage-10/execution_acceptance.json").exists()
