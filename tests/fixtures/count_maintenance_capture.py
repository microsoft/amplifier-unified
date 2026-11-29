"""Explicit real Context/provider/host count-diagnostic qualification.

Select Context count correlation and Anthropic count diagnostics on PYTHONPATH.
The actual SDK uses an offline HTTP transport; no credentials, external service,
generation call or application worker process is used. This tests failure
evidence, not a successful compaction or the cause of a live service's HTTP400.
"""
import asyncio
import copy
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2
import pytest
from amplifier_core import HookRegistry
from amplifier_core.message_models import ChatRequest, Message
from amplifier_module_context_managed.settled_maintenance import schedule
from amplifier_module_hook_context_intelligence.handlers.logging_handler import LoggingHandler
from amplifier_module_provider_anthropic import AnthropicProvider, TokenCountError
from amplifier_web.execution_events import CURRENT_CALL
from amplifier_web.provider_payloads import DIRECTORY
from amplifier_web.provider_recording import install_request_redaction
from amplifier_web.server import create_app
from test_context_continuity import mount
from test_context_maintenance import mounted


@pytest.mark.parametrize('size,raw', [
    (64_000, False), (64_000, True), (3_500_000, True), (15_990_000, True)],
    ids=['metadata-only', 'private-small', 'private-spark-sized', 'private-near-limit'])
async def test_sdk_failure_reaches_private_capture_and_passive_status(
        tmp_path, monkeypatch, authenticated_client, record_property, size, raw):
    original = [{'role': 'user', 'content': 'PRIVATE-COUNT-CONTENT ' + 'x' * size}]
    for i in range(24):
        original.extend([{'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': str(i), 'name': 'read', 'arguments': {}}]},
            {'role': 'tool', 'tool_call_id': str(i), 'content': 'evidence' * 100}])
    coordinator, model, adapter, _, _ = await mount(tmp_path / 'context', original,
        context_config={'engine': 'boundary', 'durable_checkpoints': True,
                        'foreground_continuation': True, 'archive_recovery': True,
                        'max_tokens': 6000, 'summarize_trigger': .2,
                        'compaction_schedule': 'after_turn'})
    model.name, model.default_model = 'fixture', 'model-a'
    await adapter.preserve(original)
    coordinator.hooks = HookRegistry()
    capture = tmp_path / 'capture'
    resolver = SimpleNamespace(working_dir=str(tmp_path), session_dir=lambda identity: capture)
    logger = LoggingHandler(resolver)
    for event in ('provider:token_count', 'provider:token_count:raw'):
        coordinator.hooks.register(event, logger, priority=100, name='canonical-count-log')
    install_request_redaction(coordinator, directory=capture)
    from amplifier_web import provider_payloads
    native_save = provider_payloads.save
    saves = []
    def timed_save(directory, value):
        started = time.perf_counter()
        receipt = native_save(directory, value)
        saves.append({'bytes': receipt['bytes'], 'seconds': time.perf_counter() - started})
        return receipt
    monkeypatch.setattr(provider_payloads, 'save', timed_save)
    provider = AnthropicProvider(api_key='synthetic-key-only', coordinator=coordinator,
        config={'default_model': 'claude-fable-5-2', 'raw': raw, 'max_retries': 0})
    calls = []
    rejection = {'type': 'error', 'error': {'type': 'invalid_request_error',
        'message': 'messages.0.content: PRIVATE-VALIDATION-DETAIL synthetic-key-only'}}

    def serve(request):
        assert request.method == 'POST' and request.url.path == '/v1/messages/count_tokens'
        calls.append(json.loads(request.content))
        return httpx2.Response(400, json=rejection, headers={'request-id': 'req_private_fixture'})

    manager, worker, owner_row, _ = mounted(monkeypatch)
    manager.close = AsyncMock()
    app = await create_app(tmp_path / 'app', preload_providers=False, workspace=tmp_path,
        runtime=manager, voice=False, background_work=False, background_updates=False)
    client = await authenticated_client(app)
    sid = (await app['service'].dispatch('session.create', {}))['sessionId']
    # AmplifierSession sets these infrastructure defaults for every event.
    # This fixture mounts Context directly, so mirror that real envelope here.
    coordinator.hooks.set_default_fields(session_id=sid, parent_id=None)
    app['service']._session(sid, hydrate=False)['interruptionRevision'] = 7
    manager.workers[sid] = manager.workers.pop('s')
    worker.session = SimpleNamespace(coordinator=coordinator)
    before = copy.deepcopy(coordinator.session_state)
    context = coordinator.context
    elapsed = None
    async with anthropic.AsyncAnthropic(api_key='synthetic-key-only', max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve), trust_env=False)) as sdk:
        provider._client = sdk
        async def count(view):
            request = ChatRequest(model='claude-fable-5-2', messages=[Message(**row) for row in view],
                metadata={'purpose': 'context-compaction', 'native_compaction_request_context': True})
            await provider.request_budget(request, context_estimate=1, require_measurement=True)
            pytest.fail('Synthetic count must reject; generation must never run')
        context._maintenance_requested = True
        token = CURRENT_CALL.set('llm:unrelated-foreground')
        try:
            started = time.perf_counter()
            assert schedule(context, model, count, [], waiting=True)
            outcome, = await asyncio.wait_for(asyncio.gather(
                context._maintenance_task, return_exceptions=True), 5)
            elapsed = time.perf_counter() - started
            assert isinstance(outcome, TokenCountError), repr(outcome)
        finally:
            CURRENT_CALL.reset(token)
            context.cancel_settled_compaction()
    assert len(calls) == 1
    response = await client.post('/api/actions', json={
        'action': 'context.maintenance.status', 'args': {'sessionId': sid}})
    assert response.status == 200
    status = (await response.json())['result']['maintenance']['lastAttempt']
    identity = status['failure']['countId']
    assert identity == outcome.count_failure['count_id']
    assert status['countCalls'] == 1 and status['paidCalls'] == 0
    journal = (capture / 'events.jsonl').read_text()
    rows = [json.loads(line) for line in journal.splitlines()]
    evidence = [row['data'] for row in rows if row['event'] == 'provider:token_count']
    assert len(evidence) == 1 and evidence[0]['count_id'] == identity
    canonical = json.dumps(calls[0], sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    assert evidence[0]['request']['sha256'] == hashlib.sha256(canonical).hexdigest()
    private = [row['data'] for row in rows if row['event'] == 'provider:token_count:raw']
    assert len(private) == int(raw)
    for row in rows:
        assert 'unified_call_id' not in row['data']
        assert not {'raw', 'raw_request', 'raw_response'} & row['data'].keys()
    for secret in ('PRIVATE-COUNT-CONTENT', 'PRIVATE-VALIDATION-DETAIL', 'synthetic-key-only'):
        assert secret not in journal
    if raw:
        saved = private[0]['provider_payloads']
        request_file = capture / DIRECTORY / (saved['raw_request']['sha256'] + '.json')
        response_file = capture / DIRECTORY / (saved['raw_response']['sha256'] + '.json')
        assert json.loads(request_file.read_text()) == calls[0]
        detail = json.loads(response_file.read_text())
        assert 'PRIVATE-VALIDATION-DETAIL' in detail['error']['message']
        assert 'synthetic-key-only' not in response_file.read_text()
        assert not saved['raw_request']['truncated']
    else:
        assert not (capture / DIRECTORY).exists()
    assert coordinator.session_state == before and await context.get_messages() == original
    assert worker.stop_revision == 7 and not owner_row['pending'] and not owner_row['inflight']
    model.complete.assert_not_awaited()
    worker.runtime.submit.assert_not_awaited()
    record_property('projected_sdk_body_bytes', len(canonical))
    record_property('maintenance_count_and_capture_seconds', elapsed)
    record_property('private_writes', json.dumps(saves))


@pytest.mark.parametrize('terminal', ['timeout', 'cancel'])
async def test_private_disk_wait_yields_and_preserves_count_outcome(
        tmp_path, monkeypatch, terminal):
    """A stalled private writer cannot hold cancellation or turn into paid work."""
    import threading
    import amplifier_module_provider_anthropic as provider_module
    from amplifier_core import ModuleCoordinator
    from amplifier_web import provider_payloads

    coordinator = ModuleCoordinator()
    coordinator.hooks.set_default_fields(session_id='count-writer-fixture', parent_id=None)
    capture = tmp_path / 'capture'
    logger = LoggingHandler(SimpleNamespace(working_dir=str(tmp_path),
                                            session_dir=lambda identity: capture))
    for event in ('provider:token_count', 'provider:token_count:raw'):
        coordinator.hooks.register(event, logger, priority=100)
    install_request_redaction(coordinator, directory=capture)
    entered, released, finished = asyncio.Event(), threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def stalled_save(directory, value):
        loop.call_soon_threadsafe(entered.set)
        try:
            assert released.wait(2), 'Fixture failed to release its owned writer'
            raise OSError('Synthetic storage refusal')
        finally:
            finished.set()

    monkeypatch.setattr(provider_payloads, 'save', stalled_save)
    monkeypatch.setattr(provider_module, '_COUNT_RAW_OBSERVER_TIMEOUT_SECONDS', .05 if terminal == 'timeout' else 3.)
    calls = []
    def serve(request):
        assert request.url.path == '/v1/messages/count_tokens'
        calls.append(request.url.path)
        return httpx2.Response(400, json={'error': {'type': 'invalid_request_error',
            'message': 'PRIVATE-COUNT-ERROR'}}, headers={'request-id': 'req_fixture'})

    provider = AnthropicProvider(api_key='synthetic-key-only', coordinator=coordinator,
        config={'default_model': 'claude-fable-5-2', 'raw': True, 'max_retries': 0})
    async with anthropic.AsyncAnthropic(api_key='synthetic-key-only', max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve), trust_env=False)) as sdk:
        provider._client = sdk
        task = asyncio.create_task(provider.request_budget(ChatRequest(
            model='claude-fable-5-2', messages=[Message(role='user', content='PRIVATE-COUNT-CONTENT')],
            metadata={'purpose': 'context-compaction', 'native_compaction_request_context': True}),
            context_estimate=1, require_measurement=True))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            # The async caller is still usable while the native writer is held.
            await asyncio.wait_for(asyncio.sleep(.001), .2)
            if terminal == 'cancel':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, .5)
            else:
                with pytest.raises(TokenCountError) as raised:
                    await asyncio.wait_for(task, .5)
                assert raised.value.count_failure['category'] == 'invalid_request'
            assert not released.is_set()  # Completion/cancellation did not wait for disk.
        finally:
            released.set()
            assert await asyncio.to_thread(finished.wait, 1)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert calls == ['/v1/messages/count_tokens']
    journal = (capture / 'events.jsonl').read_text()
    rows = [json.loads(line) for line in journal.splitlines()]
    assert all(row['event'] == 'provider:token_count' for row in rows)
    assert len({row['data']['count_id'] for row in rows}) == 1
    if terminal == 'timeout':
        assert rows[-1]['data']['phase'] == 'capture_unavailable'
        assert rows[-1]['data']['capture_status'] == 'timeout'
    assert 'PRIVATE-COUNT' not in journal and 'synthetic-key-only' not in journal
    assert not (capture / DIRECTORY).exists()
