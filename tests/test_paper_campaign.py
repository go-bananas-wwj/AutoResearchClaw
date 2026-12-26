import asyncio
import threading
from types import SimpleNamespace

import pytest

from researchclaw.ideation.campaign import advance, choose
from researchclaw.ideation.service import IdeationService
from researchclaw.ideation.store import SessionError
from researchclaw.llm.client import IncompleteCompletion


@pytest.fixture
def survey(tmp_path):
    config = SimpleNamespace(llm=SimpleNamespace(primary_model='test'))
    service = IdeationService(tmp_path, config)
    data = service.store.create('test direction', 0)
    data.update(phase='idea_review', status='waiting', approved_revision=1,
                cards=[{'card_id': 'r1-spark-1', 'selection_ready': True}])
    service.store.save(data)
    return service, data


def test_retry_rejected_completion_with_new_reservation(survey):
    service, data = survey
    calls = []

    def chat(messages, **kwargs):
        calls.append(kwargs['max_tokens'])
        if len(calls) == 1:
            raise RuntimeError('all failed') from IncompleteCompletion()
        return SimpleNamespace(content='{"ok":true}', finish_reason='stop')

    service.llm = SimpleNamespace(chat=chat)
    assert service._json(data, threading.Event(), 'synthesis', {}) == {'ok': True}
    assert calls == [16384, 32768]
    assert [u['status'] for u in data['usage']] == ['failed', 'returned']
    assert data['usage'][0]['failure'] == 'incomplete_completion'


def test_campaign_cannot_approve_direction_or_override_stop(survey):
    service, data = survey
    sid = data['session_id']
    assert advance(service, sid, 1)['phase'] == 'idea_review'
    for update in ({'status': 'stopped'}, {'status': 'waiting', 'approved_revision': None}):
        data.update(update)
        service.store.save(data)
        with pytest.raises(SessionError):
            advance(service, sid, 1)


def test_invalid_card_or_direction_is_not_accepted(survey, monkeypatch):
    service, data = survey
    reply = dict(card_id='r1-spark-1', metric_key='error', direction='minimize',
                 comparison='comparison', validation='test', risks='risk')
    replies = iter([{**reply, 'card_id': 'foreign'}, {**reply, 'direction': ''}, reply])
    monkeypatch.setattr(service, '_json', lambda *a: next(replies))
    receipt = choose(service, data)
    assert service.snapshot(data['session_id'])['reviews'][-1] == receipt
    assert receipt['result'] == reply


@pytest.mark.parametrize('delegated', [True, False])
def test_explicit_delegation_reaches_worker_without_changing_default(tmp_path, monkeypatch, delegated):
    from researchclaw.config import RCConfig
    from researchclaw.server.app import _app_state
    from researchclaw.server.routes import pipeline
    from researchclaw.worker.execution import load_job_config
    from researchclaw.worker.jobs import read_job
    from pathlib import Path

    path = str(Path('config.rc-remote-sensing.yaml').resolve())
    config = RCConfig.load(path, check_paths=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(_app_state, 'config', config)
    monkeypatch.setitem(_app_state, 'config_path', path)
    monkeypatch.setitem(_app_state, 'delegated_choice', {'revision': 1} if delegated else None)
    req = pipeline.PipelineStartRequest(topic='test', brief={'topic': 'test'},
        idempotency_key='is-' + 'a' * 20 + ':1:r1-spark-1', auto_approve=True,
        from_stage='EXPERIMENT_DESIGN')
    started = asyncio.run(pipeline.start_pipeline(req))
    job = read_job(Path(started.output_dir))
    assert job['auto_approve'] is delegated
    assert job.get('to_stage') == (None if delegated else 14)
    assert load_job_config(job).experiment.research_loop.enabled is delegated
