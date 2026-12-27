"""P0：阶段10按提示词哈希复用已完成文件；生成失败与写作失败如实失败，不造假不占位。"""
from __future__ import annotations

import pytest

from researchclaw.llm.client import LLMResponse
from researchclaw.pipeline.code_agent import CodeAgent, CodeAgentConfig
from researchclaw.prompts import PromptManager

BLUEPRINT = {'files': [{'name': 'method.py', 'generation_order': 1, 'dependencies': []},
                       {'name': 'main.py', 'generation_order': 2, 'dependencies': ['method.py']}]}


class ScriptedLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def chat(self, messages, **kwargs):
        self.calls += 1
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _ok(code):
    return LLMResponse(content=f'```python\n{code}\n```', model='deepseek-flash', finish_reason='stop')


def test_interrupted_sequential_generation_reuses_finished_files(tmp_path):
    stage = tmp_path / 'stage-10'
    stage.mkdir()
    first = ScriptedLLM([_ok('def estimate(): return 2'), RuntimeError('推理模型返回截断或空正文')])
    agent = CodeAgent(llm=first, prompts=PromptManager(), config=CodeAgentConfig(), stage_dir=stage)
    with pytest.raises(RuntimeError):
        agent._phase2_sequential_generate('t', 'plan', 'crps', '', '', BLUEPRINT)
    # Resume archives stage-10; the checkpoint cache sits beside it in the run dir.
    stage.rename(tmp_path / 'stage-10-archived')
    stage.mkdir()
    second = ScriptedLLM([_ok('from method import estimate\nprint(estimate())')])
    agent = CodeAgent(llm=second, prompts=PromptManager(), config=CodeAgentConfig(), stage_dir=stage)
    files = agent._phase2_sequential_generate('t', 'plan', 'crps', '', '', BLUEPRINT)
    assert second.calls == 1  # method.py replayed, only main.py hit the model
    assert files['method.py'] == 'def estimate(): return 2'
    assert (stage / 'native_draft' / 'method.py').is_file()


def test_truncated_reply_is_never_cached(tmp_path):
    stage = tmp_path / 'stage-10'
    stage.mkdir()
    cut = LLMResponse(content='```python\ndef estim', model='m', finish_reason='length', truncated=True)
    agent = CodeAgent(llm=ScriptedLLM([cut]), prompts=PromptManager(), config=CodeAgentConfig(), stage_dir=stage)
    agent._chat('s', 'u', reuse=True)
    assert not list((tmp_path / '.cache').rglob('*.json'))


def test_stage10_has_no_synthetic_fallback_source():
    import inspect

    from researchclaw.pipeline.stage_impls import _code_generation
    source = inspect.getsource(_code_generation)
    assert 'synthetic objective' not in source and 'Fallback experiment' not in source


def test_paper_draft_part_fails_instead_of_placeholder():
    from researchclaw.pipeline.stage_impls._paper_writing import PaperDraftError, _draft_part

    class Fails:
        def chat(self, *a, **kw):
            raise RuntimeError('boom')

    class Cut:
        def chat(self, *a, **kw):
            return LLMResponse(content='## Method\n半', model='m', finish_reason='length', truncated=True)

    for llm in (Fails(), Cut()):
        with pytest.raises(PaperDraftError):
            _draft_part(llm, 'sys', 'user', 1000, 'Part 2')


def test_truncation_escalates_only_that_call():
    from types import SimpleNamespace

    from researchclaw.pipeline._helpers import _chat_with_prompt

    class LLM:
        config = SimpleNamespace(max_tokens=4096, reasoning_max_tokens=65536)

        def __init__(self):
            self.seen = []

        def chat(self, messages, **kw):
            self.seen.append(kw.get('max_tokens'))
            if (kw.get('max_tokens') or 4096) < 16384:
                raise RuntimeError('All models failed. Last error: 推理模型返回截断或空正文')
            return LLMResponse(content='ok', model='m', finish_reason='stop')

    llm = LLM()
    assert _chat_with_prompt(llm, 's', 'u').content == 'ok'
    assert llm.seen == [None, 8192, 16384]

    class Always(LLM):
        def chat(self, messages, **kw):
            self.seen.append(kw.get('max_tokens'))
            raise RuntimeError('推理模型返回截断或空正文')
    always = Always()
    with pytest.raises(RuntimeError):
        _chat_with_prompt(always, 's', 'u')
    assert always.seen == [None, 8192, 16384, 32768]  # bounded, truncated output never accepted


def test_failure_signature_tracks_check_not_line_numbers():
    from researchclaw.pipeline.execution_contract import failure_signature
    tb = ('Traceback (most recent call last):\n  File "/workspace/method_checks.py", line {n}, in main\n'
          '    check()\n  File "/workspace/method_checks.py", line {m}, in {fn}\n    assert x\nAssertionError: {msg}\n')
    a = failure_signature(tb.format(n=517, m=99, fn="check_m2_coherence", msg=""))
    b = failure_signature(tb.format(n=537, m=99, fn="check_m2_coherence", msg=""))
    c = failure_signature(tb.format(n=537, m=477, fn="check_m10_oracle_calibration", msg="coverage 1.0"))
    assert a == b and a != c


def test_metrics_contract_line_with_chinese_key():
    from researchclaw.experiment.sandbox import parse_metrics
    out = 'noise\nMETRICS {"留一滑坡CRPS": 1.5, "x": null, "metrics": {"cov": 0.9, "ok": true}}\n'
    assert parse_metrics(out) == {"留一滑坡CRPS": 1.5, "cov": 0.9}


def test_failure_signature_ignores_passing_outputs():
    import json
    from researchclaw.pipeline.execution_contract import failure_signature
    ok_tests = json.dumps({"returncode": 0, "stdout": "M1 PASS\nRC_METHOD_CHECKS_OK\n", "ok": True})
    metric = failure_signature("x\n" + json.dumps({"failure": "没有有限的目标科研指标"}) + "\n" + ok_tests)
    data = failure_signature("x\n" + json.dumps({"failure": ""}) + "\n" + ok_tests + "\n"
                             + json.dumps({"ok": False, "error": "工作目录根缺少 data_manifest.json"}))
    assert metric != data  # 方法断言都通过后，不同的失败不能因共享通过日志而被判为同一失败


@pytest.mark.parametrize("backend", ["no_model", "patch", "tower"])
def test_stage10_fails_closed_without_any_implementation(tmp_path,monkeypatch,backend):
    """Exercise the real stage, not just the absence of a past fallback string."""
    from dataclasses import replace
    from types import SimpleNamespace
    from researchclaw.adapters import AdapterBundle
    from researchclaw.config import RCConfig
    from researchclaw.pipeline import experiment_prep,experiment_spec
    from researchclaw.pipeline.stage_impls import _code_generation as cg
    from researchclaw.pipeline.stages import StageStatus
    from researchclaw.pipeline.patch_agent import PatchCodeAgent
    cfg=RCConfig.from_dict({"project":{"name":"fixture"},"research":{"topic":"fixture"},
        "runtime":{"timezone":"UTC"},"notifications":{"channel":"console"},"knowledge_base":{"root":str(tmp_path/"kb")},
        "experiment":{"mode":"simulated","execution_check":{"enabled":False},
                      "opencode":{"enabled":False,"required":False}},
        "llm":{"base_url":"https://fixture.invalid", "api_key_env":"RC_FAKE"}},project_root=tmp_path,check_paths=False)
    stage=tmp_path/"stage-10"
    stage.mkdir()
    (tmp_path/"stage-09").mkdir()
    (tmp_path/"stage-09/exp_plan.yaml").write_text("execution: {}")
    llm=None
    attempts=[]
    def no_files():
        attempts.append(backend)
        return {}
    if backend!="no_model":
        llm=ScriptedLLM([])
        cfg=replace(cfg,experiment=replace(cfg.experiment,code_agent=replace(cfg.experiment.code_agent,backend=backend)))
        monkeypatch.setattr(experiment_spec,"load_spec",lambda r:{"primary_metric":{"key":"score"}})
        monkeypatch.setattr(experiment_prep,"ensure_prepared",lambda *a,**kw:None)
        monkeypatch.setattr(PatchCodeAgent,"generate",lambda self:no_files())
        monkeypatch.setattr(cg,"_tower",lambda *a:SimpleNamespace(run=no_files))
    result=cg._execute_code_generation(stage,tmp_path,cfg,AdapterBundle(),llm=llm)
    assert result.status==StageStatus.FAILED
    assert "未产出实现文件" in result.error and (stage/"validation_report.md").is_file()
    assert not (stage/"experiment/main.py").exists() and not (tmp_path/"experiment_tree/best.json").exists()
    assert attempts==([] if backend=="no_model" else [backend])
