"""Backfill names unnamed chats with one provider call each, never a worker."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from test_service import Runtime

from amplifier_web.host.storage import SessionStore
from amplifier_web.naming import directory_for, read
from amplifier_web.naming_backfill import NamingBackfill
from amplifier_web.service import AppError, AppService


def reply(name='Incident summary', action='set'):
    return json.dumps({'action': action, 'name': name if action == 'set' else None,
                       'description': 'Summarizes the outage.' if action == 'set' else None})


@pytest.fixture
async def app(tmp_path):
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    service.calls = []

    async def complete(session, prompt):
        service.calls.append((session['id'], prompt))
        return service.replies.get(session['id'], reply())

    service.replies = {}
    service.naming_backfill = NamingBackfill(service, complete=complete)
    yield service
    await service.close()


async def chat(app, text='Summarize the incident report', **metadata):
    await app.dispatch('session.create', {})
    session = app._session()
    rows = [{'role': 'user', 'content': text}, {'role': 'assistant', 'content': 'Done.'}] if text else [
        {'role': 'assistant', 'content': 'Hello'}]
    SessionStore.for_app(app.data_dir, app.data_dir).save(session['id'], rows, {})
    if metadata:
        from amplifier_foundation.session.metadata import SessionMetadataStore

        from amplifier_web.naming import refresh
        SessionMetadataStore(directory_for(app.data_dir, session)).set_name(metadata['name'], source=metadata['name_source'])
        refresh(app.data_dir, session)
    return session


async def backfill(app, args=None):
    receipt = await app.dispatch('session.naming.backfill', args or {})
    await asyncio.gather(*app.tasks)
    return receipt, app.state['namingBackfill']


async def test_backfill_names_fallback_chats_without_starting_a_worker(app):
    session = await chat(app)
    receipt, result = await backfill(app)
    assert receipt['result']['queued'] == 1
    assert result['status'] == 'done'
    assert result['named'] == [session['id']]
    assert session['title'] == 'Incident summary'
    assert session['naming'] == {'status': 'ready'}
    metadata = read(directory_for(app.data_dir, session))
    assert metadata['name'] == 'Incident summary' and metadata['name_source'] == 'generated'
    assert metadata['description'] == 'Summarizes the outage.'
    assert app.runtime.started == [] and app.runtime.sent == []
    [(_, prompt)] = app.calls
    assert 'Summarize the incident report' in prompt and '"action"' in prompt


async def test_defer_keeps_the_fallback_title(app):
    session = await chat(app)
    title = session['title']
    app.replies[session['id']] = reply(action='defer')
    _, result = await backfill(app)
    assert result['skipped'] == [{'id': session['id'], 'reason': 'The naming model deferred; the current title was kept.'}]
    assert session['title'] == title
    assert session['naming'] == {'status': 'deferred'}
    assert read(directory_for(app.data_dir, session)).get('name_source') == 'fallback'


async def test_manual_generated_auto_off_and_empty_chats_are_skipped(app):
    manual = await chat(app, name='Mine', name_source='manual')
    generated = await chat(app, name='Already named', name_source='generated')
    auto_off = await chat(app)
    await app.dispatch('session.naming', {'id': auto_off['id'], 'automatic': False})
    empty = await chat(app, text=None)
    eligible = await chat(app)
    _, result = await backfill(app)
    assert result['named'] == [eligible['id']]
    reasons = {row['id']: row['reason'] for row in result['skipped']}
    assert set(reasons) == {manual['id'], generated['id'], auto_off['id'], empty['id']}
    assert 'no user message' in reasons[empty['id']].lower()
    assert [call[0] for call in app.calls] == [eligible['id']]
    assert manual['title'] != 'Incident summary'


async def test_failures_are_reported_and_other_chats_continue(app):
    first, second = await chat(app), await chat(app)

    async def complete(session, prompt):
        if session['id'] == first['id']:
            raise ValueError('Provider rejected the model')
        return reply('Second chat')

    app.naming_backfill.complete = complete
    _, result = await backfill(app)
    assert result['named'] == [second['id']]
    assert result['failed'] == [{'id': first['id'], 'reason': 'Provider rejected the model'}]
    assert first['naming'] == {'status': 'error', 'error': 'Provider rejected the model'}


async def test_a_rename_during_the_call_wins(app):
    session = await chat(app)

    async def complete(target, prompt):
        await app.dispatch('session.rename', {'id': target['id'], 'title': 'User choice'})
        return reply('Late generated')

    app.naming_backfill.complete = complete
    _, result = await backfill(app)
    assert session['title'] == 'User choice'
    assert result['named'] == []
    assert result['skipped'][0]['id'] == session['id']


async def test_ids_limit_timeout_and_single_run(app):
    sessions = [await chat(app) for _ in range(3)]
    _, result = await backfill(app, {'ids': [sessions[0]['id'], sessions[2]['id']], 'limit': 1})
    assert len(result['named']) == 1 and result['named'][0] in {sessions[0]['id'], sessions[2]['id']}
    assert sessions[1]['title'] != 'Incident summary'

    release = asyncio.Event()

    async def slow(session, prompt):
        await release.wait()
        return reply()

    app.naming_backfill.complete = slow
    app.naming_backfill.timeout = 0.05
    await app.dispatch('session.naming.backfill', {'ids': [sessions[1]['id']]})
    with pytest.raises(AppError, match='already running'):
        await app.dispatch('session.naming.backfill', {})
    await asyncio.gather(*app.tasks)
    failed = app.state['namingBackfill']['failed']
    assert failed == [{'id': sessions[1]['id'], 'reason': 'Naming timed out; the current title was kept.'}]
    release.set()


async def test_backfill_action_is_a_chat_management_permission():
    from amplifier_web.service import ACTION_DEFINITIONS as ACTIONS
    from amplifier_web.shell_modules import COMMAND_CAPABILITIES
    assert COMMAND_CAPABILITIES['session.naming.backfill'] == 'chats.manage'
    assert set(ACTIONS['session.naming.backfill'][1]['properties']) == {'ids', 'limit'}


async def test_naming_completion_uses_one_bounded_non_streaming_call():
    from amplifier_web.provider_test import naming_completion, helper_completion
    seen = []

    class Provider:
        async def complete(self, request, **kwargs):
            seen.append((request, kwargs))
            return SimpleNamespace(content=[
                SimpleNamespace(type='thinking', text='internal thought'),
                SimpleNamespace(type='text', text='{"action": "defer"}'),
            ])

    assert await naming_completion(Provider(), {'default_model': 'm'}, None, 'prompt') == {'text': '{"action": "defer"}'}
    request, kwargs = seen[0]
    assert request.model == 'm' and request.max_output_tokens == 1024
    assert request.metadata == {'stream': False} and kwargs == {'extended_thinking': False}

    # chatgpt_plan omits max_output_tokens instead of refusing.
    plan_result = await helper_completion(Provider(), {'default_model': 'm', 'auth_mode': 'chatgpt_plan'}, None, 'prompt')
    assert plan_result['text'] == '{"action": "defer"}'
    assert seen[1][0].max_output_tokens is None

    class Failing:
        async def complete(self, request, **kwargs):
            raise RuntimeError('bad key sk-abcdefghijklmnopqrstuv')

    result = await naming_completion(Failing(), {}, 'm', 'prompt')
    assert 'sk-abc' not in result['error'] and '[REDACTED]' in result['error']


async def test_queued_chat_renamed_before_its_call_is_skipped(app):
    first, second = await chat(app), await chat(app)
    app.naming_backfill.concurrency = 1
    called = []

    async def complete(session, prompt):
        called.append(session['id'])
        await app.dispatch('session.rename', {'id': second['id'], 'title': 'New choice'})
        return reply()

    app.naming_backfill.complete = complete
    _, result = await backfill(app, {'ids': [first['id'], second['id']]})
    assert called == [first['id']]
    assert second['title'] == 'New choice'
    assert result['named'] == [first['id']]
    assert result['skipped'][0]['id'] == second['id']


async def test_deleted_chat_is_not_recreated_by_late_naming(app):
    import shutil
    session = await chat(app)
    directory = directory_for(app.data_dir, session)

    async def complete(target, prompt):
        async with app.lock:
            app.state['sessions'] = [row for row in app.state['sessions'] if row['id'] != target['id']]
            app.directory.sync([], app.state, deleted=[target['id']])
            app.db.commit()
            shutil.rmtree(directory)
        return reply()

    app.naming_backfill.complete = complete
    _, result = await backfill(app)
    assert not directory.exists()
    assert not result['named']
    assert result['failed'][0]['id'] == session['id']


@pytest.mark.parametrize('explicit', [False, True])
async def test_backfill_finds_dormant_candidates_and_only_admits_selected_limit(app, monkeypatch, explicit):
    rows = [await chat(app, text=f'Name this saved conversation {index}') for index in range(12)]
    for index, row in enumerate(rows):
        app._session(row['id']).update(recentActivityAt=index+1, navigationActivityAt=index+1)
    await app.dispatch('session.naming', {'id': rows[-1]['id'], 'automatic': False})
    app._session(rows[-2]['id'])['sessionKind'] = 'internal'
    app._session(rows[-3]['id']).update(sessionKind='worker', nativeParentId=rows[0]['id'])
    app._save()
    selected = app.state['selectedSessionId']
    await app.close()
    restored = AppService(app.data_dir, Runtime(), workspace=app.data_dir)
    try:
        initial = {row['id'] for row in restored.state['sessions']}
        assert initial == {selected}
        calls = []

        async def complete(session, prompt):
            calls.append(session['id'])
            return reply('Named dormant chat')

        restored.naming_backfill = NamingBackfill(restored, complete=complete)
        target = rows[2]['id'] if explicit else rows[-4]['id']
        original = restored._session
        admitted = []

        def scoped(identity=None, *args, **kwargs):
            if identity is not None:
                assert identity in {selected, target}
                admitted.append(identity)
            return original(identity, *args, **kwargs)

        monkeypatch.setattr(restored, '_session', scoped)
        args = {'limit': 1}
        if explicit:
            args['ids'] = ['missing-dormant-owner', rows[-3]['id'], target, rows[3]['id']]
        _, result = await backfill(restored, args)
        assert result['named'] == [target] and calls == [target]
        assert target in admitted and set(admitted) <= {target, selected}
        assert {row['id'] for row in restored.state['sessions']} == initial | {target}
        assert restored.state['selectedSessionId'] == selected
        if explicit:
            skipped = {row['id']: row['reason'] for row in result['skipped']}
            assert skipped['missing-dormant-owner'] == 'No chat has this ID.'
            assert 'top-level' in skipped[rows[-3]['id']]
        assert not restored.runtime.started and not restored.runtime.sent
    finally:
        await restored.close()


async def test_backfill_skips_external_agent_chats_even_with_colliding_native_dir(app):
    ext = await chat(app, text='External conversation that should not backfill')
    ext['externalAgent'] = {'id': 'soren', 'label': 'Soren', 'transport': 'acp', 'remoteSessionId': 'remote-1'}
    app._save()
    called = []

    async def complete(session, prompt):
        called.append(session['id'])
        return reply('Wrong Native Name')

    app.naming_backfill = NamingBackfill(app, complete=complete)
    _, result = await backfill(app, {'ids': [ext['id']]})
    assert called == []
    assert result['named'] == []
    assert result['skipped'] == [{'id': ext['id'], 'reason': 'External agent chats are not eligible for automatic naming.'}]


async def test_backfill_probe_skips_preparation_failed_vllm_and_falls_back_to_healthy_provider(tmp_path, monkeypatch):
    import yaml
    from amplifier_web.automatic_naming import AutomaticNaming
    from amplifier_web.chat_helpers import complete_helper
    from amplifier_web.setup import SetupManager

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / '.amplifier'))
    settings_path = tmp_path / '.amplifier' / 'settings.yaml'
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(yaml.safe_dump({
        'config': {
            'providers': [
                {'id': 'vllm', 'module': 'provider-vllm', 'config': {'base_url': 'http://localhost:8000', 'default_model': 'llama-3', 'priority': 1}},
                {'id': 'anthropic', 'module': 'provider-anthropic', 'config': {'api_key': 'k1', 'default_model': 'claude-haiku', 'priority': 10}},
            ]
        }
    }))
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    try:
        probe_calls = []

        async def fake_probe(self, action, args, workspace):
            probe_calls.append((action, args['id'], args['model']))
            if args['id'] == 'vllm':
                err = ValueError('Connection discovery failed at preparation (ModuleActivationError).')
                err.diagnostic = {'module': 'provider-vllm', 'stage': 'preparation', 'category': 'ModuleActivationError'}
                raise err
            return {'text': reply('Backfill healthy fallback')}

        monkeypatch.setattr(SetupManager, 'probe', fake_probe)
        backfill_runner = NamingBackfill(service)

        # Case 1: cold session without runtimeReport probes vllm, skips preparation failure, falls back to anthropic.
        cold_session = {'id': 'cold-1', 'workspace': str(tmp_path)}
        text = await backfill_runner._probe_complete(cold_session, 'Name this chat')
        assert json.loads(text)['name'] == 'Backfill healthy fallback'
        assert probe_calls == [
            ('helper.complete', 'vllm', 'llama-3'),
            ('helper.complete', 'anthropic', 'claude-haiku'),
        ]

        # Case 2: session whose runtimeReport already marks vllm unavailable skips vllm immediately without probing it.
        probe_calls.clear()
        reported_session = {
            'id': 'live-1',
            'workspace': str(tmp_path),
            'runtimeReport': {
                'provider_choices': [
                    {'id': 'vllm', 'available': False, 'failure': {'module': 'provider-vllm', 'reason_code': 'provider_preparation_failed'}},
                    {'id': 'anthropic'},
                ]
            },
        }
        text = await backfill_runner._probe_complete(reported_session, 'Name this chat')
        assert json.loads(text)['name'] == 'Backfill healthy fallback'
        assert probe_calls == [('helper.complete', 'anthropic', 'claude-haiku')]

        # Case 3: AutomaticNaming._provider_ready stays True with a healthy fallback, False if all providers failed.
        auto = AutomaticNaming(service)
        assert await auto._provider_ready(reported_session) is True
        all_failed = {
            'id': 'live-2',
            'workspace': str(tmp_path),
            'runtimeReport': {
                'provider_choices': [
                    {'id': 'vllm', 'available': False},
                    {'id': 'anthropic', 'available': False},
                ]
            },
        }
        assert await auto._provider_ready(all_failed) is False

        # Case 4: default complete_helper (used by prompt suggestions) does NOT fall back unless skip_setup_failures=True.
        probe_calls.clear()
        setup = SetupManager(tmp_path / 'app', global_only=True, allow_missing_workspace=True)
        with pytest.raises(ValueError, match='preparation'):
            await complete_helper(setup, str(tmp_path), prompt='Suggest next message')
        assert probe_calls == [('helper.complete', 'vllm', 'llama-3')]

        # Case 5: post-inference API error does NOT silently fall back even with skip_setup_failures=True.
        probe_calls.clear()

        async def api_fail_probe(self, action, args, workspace):
            probe_calls.append(args['id'])
            err = ValueError('Rate limit exceeded')
            err.diagnostic = {'module': 'provider-vllm', 'stage': 'probe', 'category': 'RateLimitError'}
            raise err

        monkeypatch.setattr(SetupManager, 'probe', api_fail_probe)
        with pytest.raises(ValueError, match='Rate limit'):
            await backfill_runner._probe_complete(cold_session, 'Name this chat')
        assert probe_calls == ['vllm']
    finally:
        await service.close()
