import asyncio
import copy
import importlib
import json
import threading
from types import SimpleNamespace

import pytest

from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.host.storage import SessionStore
from amplifier_web.runtime import normalize_event
from amplifier_web.service import AppService, AppError
from amplifier_web.session_health import inspect_session, exception_details, failure_details
from amplifier_web.session_store import fork_session


BAD_IMAGE = "Invalid 'input[86].output.image_url'. Expected a base64-encoded data URL, but got an invalid base64-encoded value."


@pytest.mark.parametrize(('code', 'category'), [
    ('transition_unsupported', 'provider_selection'),
    ('transition_intent_required', 'provider_selection'),
    ('recovery_checkpoint_rejected', 'persistence'),
    ('recovery_unreconciled', 'context_compaction'),
])
def test_context_transition_failure_uses_bounded_immediate_cause(code, category):
    from amplifier_web.context_continuity import ContextRecoveryError
    from amplifier_web.support_diagnostics import (
        exception_chain, public_exception_chain, terminal_context_recovery, terminal_exception_capture,
    )
    error = ContextRecoveryError(code)
    error.args = ('PRIVATE path and transcript',)
    frames = exception_chain(error)
    assert terminal_context_recovery(public_exception_chain(frames)) == code
    detail = exception_details(error)
    assert (detail['category'], detail['code']) == (category, code)
    assert 'PRIVATE' not in str(detail)
    if category == 'persistence':
        assert 'previous model' not in detail['guidance']
    forged = type('ContextRecoveryError', (RuntimeError,), {'code': code})('PRIVATE')
    invalid = ContextRecoveryError('PRIVATE')
    wrapped = RuntimeError('unrelated terminal')
    wrapped.__cause__ = error
    for unrelated in [forged, invalid, wrapped]:
        assert not terminal_context_recovery(exception_chain(unrelated))
        assert 'code' not in exception_details(unrelated)
    forged_wrapper = type('ManagerTurnError', (RuntimeError,), {})('unrelated terminal')
    forged_wrapper.__cause__ = error
    assert 'code' not in exception_details(forged_wrapper)
    for row in ({'errorType': 'ContextRecoveryError'}, {'errorType': 'ContextRecoveryError', 'contextRecoveryCode': []},
                {'errorType': 'Other', 'contextRecoveryCode': code}):
        assert terminal_exception_capture({'generationId': 'g', 'inputIds': ['i'],
            'errorType': 'RuntimeError', 'exceptionChain': [row]}) is None


def test_saved_transition_hold_reports_only_known_reasons():
    from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure
    from amplifier_web.context_continuity import ContextRecoveryError
    from amplifier_web.session_health import generation_failure, terminal_exception_failure
    from amplifier_web.support_diagnostics import exception_chain, public_exception_chain

    code = 'recovery_unreconciled'
    error = ContextRecoveryError(code, reason='contract_changed')
    row, = exception_chain(error)
    assert public_exception_chain([row]) == [row]
    assert row['contextRecoveryReason'] == 'contract_changed'
    row['contextRecoveryReason'] = 'PRIVATE checkpoint metadata'
    assert 'contextRecoveryReason' not in public_exception_chain([row])[0]
    assert 'contextRecoveryReason' not in exception_chain(ContextRecoveryError(code, reason=row['contextRecoveryReason']))[0]

    native = turn_failure(error)
    wrapper = ManagerTurnError(native)
    wrapper.__cause__ = error
    capture = {'generationId': 'g', 'inputIds': ['i'], 'errorType': 'RuntimeError',
               'exceptionChain': exception_chain(wrapper)}
    session = {'id': 'root', 'status': 'error',
               'generations': [{'event': 'generation.failed', 'generation_id': 'g', 'input_ids': ['i'], **native}],
               'failure': {**generation_failure(native), 'generationId': 'g', 'inputIds': ['i'], 'recordedAt': 2}}
    detail = terminal_exception_failure(session, capture)
    assert (detail['stage'], detail['code']) == ('context_preparation', code)
    assert detail['exceptionChain'][1]['contextRecoveryReason'] == 'contract_changed'
    assert not detail['retryable']


@pytest.mark.parametrize('code', ['native_input_oversized', 'native_checkpoint_invalid', 'native_no_reduction', 'secret payload'])
def test_compaction_failure_has_actionable_safe_projection(code):
    from amplifier_web.session_health import generation_failure
    detail = generation_failure({'error_category': 'context_compaction',
        'error_type': 'CompactionError', 'error_code': code,
        'error_message': 'private transcript and credentials', 'error_stage': 'context_preparation'})
    assert detail['category'] == 'context_compaction'
    assert detail['stage'] == 'context_preparation'
    assert detail['code'] == code if code != 'secret payload' else 'code' not in detail
    assert 'Original history is preserved' in detail['guidance']
    assert not any(word in json.dumps(detail) for word in ['private', 'credentials', 'secret'])
    if code == 'native_input_oversized':
        assert 'too large' in detail['summary']
        assert 'Retrying' in detail['guidance']
    if code == 'native_no_reduction':
        assert 'could not confirm a smaller continuation request' in detail['summary']
        assert 'not accepted' in detail['guidance']
        assert 'measurement was unavailable or did not show a reduction' in detail['guidance']
        assert 'same limit' in detail['guidance']
        assert 'Copy the chat diagnostics' in detail['guidance']
        assert detail['replayed'] is False and detail['retryable'] is False


def test_typed_context_error_is_recognized_without_sdk_message_wording():
    detail = failure_details('OpenAI request exceeds the local input allowance before dispatch.', 'ContextLengthError')
    assert detail['category'] == 'context_limit'
    assert detail['errorType'] == 'ContextLengthError'
    assert 'cause is not available' not in detail['summary']


async def test_runtime_context_limit_materializes_safe_failure_projection(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    await app.on_runtime_event('runtime.error', {
        'sessionId': session['id'], 'errorType': 'ContextLengthError',
        'error': 'provider request includes secret=[REDACTED:SECRET]',
    })
    assert session['status'] == 'error'
    assert session['failure']['category'] == 'context_limit'
    assert session['failure']['errorType'] == 'ContextLengthError'
    assert 'secret' not in json.dumps(session['failure'])
    assert 'provider request' not in session['error']
    await app.close()


async def test_verified_generation_start_clears_stale_failure(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    await app.on_runtime_event('runtime.error', {
        'sessionId': session['id'], 'errorType': 'ContextLengthError', 'error': 'context limit',
    })
    await app.on_runtime_event('runtime.generation', {
        'sessionId': session['id'], 'event': 'generation.started', 'generation_id': 'retry',
    })
    assert 'error' not in session and 'failure' not in session
    await app.close()


async def test_inspection_reports_structured_failure_without_raw_error_or_log_scan(tmp_path, monkeypatch):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    session.update(status='stopped', failure={
        **failure_details('Invalid image base64 data', 'ValueError'),
        'inputId': 'failed-input', 'recordedAt': 1790182800,
    })
    from pathlib import Path
    original_open = Path.open
    def no_events(path, *args, **kwargs):
        assert path.name != 'events.jsonl', 'Structured-only inspection does not start a log scan'
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', no_events)
    receipt = await app.dispatch('session.inspect', {'id': session['id']}, origin='agent', caller_session_id=session['id'])
    report = receipt['result']
    assert report['failure'] == session['failure']
    assert report['capturedAt'] > 0
    from amplifier_web.host.storage import SessionStore
    assert report['historyDirectory'] == str(SessionStore.for_app(tmp_path, session['workspace']).directory(report['runtimeSessionId']))
    assert report['executionDirectory'] == session.get('workingDirectory', session['workspace'])
    assert report['workReplayed'] is False and report['status'] == 'stopped'
    assert 'recentRequests' not in report and 'performance' not in report
    assert 'error' not in session and session['messages'] == []
    await app.close()


@pytest.mark.parametrize('change', ['status', 'failure', 'worker', 'title'])
async def test_inspection_does_not_cache_snapshot_changed_while_reading(tmp_path, monkeypatch, change):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    started, release = threading.Event(), threading.Event()
    def delayed_inspect(home, snapshot):
        started.set()
        assert release.wait(5)
        return inspect_session(home, snapshot)
    monkeypatch.setattr('amplifier_web.session_health.inspect_session', delayed_inspect)
    operation = asyncio.create_task(app.dispatch('session.inspect', {'id': session['id']}))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if change == 'status':
            await app.on_runtime_event('runtime.status', {'sessionId': session['id'], 'status': 'stopped'})
        elif change == 'failure':
                await app.on_runtime_event('runtime.error', {
                    'sessionId': session['id'], 'errorType': 'ValueError',
                    'error': 'Invalid image base64',
            })
        elif change == 'worker':
            session['workers'] = [{'id': 'synthetic-worker', 'status': 'working'}]
        else:
            session['title'] = 'Updated title'
        release.set()
        receipt = await operation
        assert receipt['result']['stale'] is True
        assert 'health' not in session
    finally:
        release.set()
        await operation
        await app.close()


def rows():
    return [
        {'role': 'system', 'content': 'Old bundle system instructions'},
        {'role': 'user', 'content': [{'type': 'text', 'text': 'Investigate'}, {'type': 'image', 'source': {'type': 'base64', 'data': 'broken'}}]},
        {'role': 'assistant', 'content': 'Checking', 'tool_calls': [{'id': 'computer-call', 'name': 'computer', 'arguments': {'action': 'click'}}], 'provider_data': {'native_call': True}},
        {'role': 'tool', 'tool_call_id': 'computer-call', 'name': 'computer', 'content': 'halted: human confirmation required'},
        {'role': 'user', 'content': 'Do not try again; respond without tools.'},
    ]


async def test_recovery_is_independent_durable_and_never_executes_or_replays(tmp_path):
    from test_service import Runtime
    runtime = Runtime()
    app = AppService(tmp_path, workspace=tmp_path, runtime=runtime)
    await app.dispatch('session.create', {})
    source = app._session()
    source.update(status='error', error='Manager turn failed; no automatic replay', workers=[{'id': 'old-job'}], approvals=[{'id': 'old-approval'}])
    app._message(source, 'user', 'Investigate', attachments=[{'id': 'image'}], inputId='original-input')
    app._message(source, 'assistant', 'Checking')
    app._message(source, 'user', 'Do not try again; respond without tools.')
    store = SessionStore.for_app(tmp_path, tmp_path)
    store.save(source['id'], rows(), {}, preserve_system=True)
    original = copy.deepcopy(source)
    before = (store.directory(source['id']) / 'transcript.jsonl').read_bytes()
    await app.dispatch('session.recover', {'id': source['id']}, command_id='recover-once', origin='agent')
    recovered = app._session()
    saved, metadata = store.load(recovered['id'])
    assert recovered['id'] != source['id']
    assert recovered['messages'][0]['inputId'] == 'original-input'
    assert recovered['recovery']['sourceSessionId'] == source['id']
    assert recovered['status'] == 'idle' and not recovered['workers'] and not recovered['approvals']
    assert metadata['recovery']['work_replayed'] is False
    assert all(row['role'] in {'user', 'assistant'} and not row.get('tool_calls') and not row.get('provider_data') for row in saved)
    assert '"type": "image"' not in json.dumps(saved)
    assert 'halted: human confirmation required' in json.dumps(saved)
    assert source == original and (store.directory(source['id']) / 'transcript.jsonl').read_bytes() == before
    await asyncio.sleep(.02)
    assert runtime.sent == []
    receipt = await app.dispatch('session.recover', {'id': source['id']}, command_id='recover-once', origin='agent')
    assert receipt['duplicate'] and len(app.state['sessions']) == 2
    # The new transcript still supports normal fork boundaries.
    fork_session(tmp_path, recovered, 'fork-of-recovery', turn=1)
    await app.close()


async def test_recovery_blocks_active_work_and_survives_restart(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    source = app._session()
    source['status'] = 'working'
    with pytest.raises(AppError, match='finish'):
        await app.dispatch('session.recover', {'id': source['id']})
    source['status'] = 'error'
    for status in ('running', 'working'):
        source['workers'] = [{'status': status}]
        assert inspect_session(tmp_path, source)['canRecover'] is False
        with pytest.raises(AppError, match='delegated'):
            await app.dispatch('session.recover', {'id': source['id']})
    source['workers'] = []
    source['error'] = 'failed'
    await app.dispatch('session.recover', {'id': source['id']})
    identity = app._session()['id']
    await app.close()
    app = AppService(tmp_path, workspace=tmp_path)
    assert app._session(identity)['recovery']['sourceSessionId'] == source['id']
    await app.close()


async def test_inspection_reads_legacy_root_error_and_exposes_identity_to_agent(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    source = app._session()
    source.update(status='error', error='RuntimeError: Manager turn failed; no automatic replay')
    folder = SessionStore.for_app(tmp_path, tmp_path).directory(source['id']) / 'context-intelligence'
    folder.mkdir(parents=True, exist_ok=True)
    events = [{'event': 'provider:error', 'timestamp': '2026-09-20T17:38:58+00:00', 'data': {'session_id': source['id'], 'error': {'type': 'InvalidRequestError', 'msg': BAD_IMAGE + ' secret=do-not-disclose'}}},
              {'event': 'provider:error', 'data': {'session_id': 'child', 'error': 'rate limit'}},
              {'event': 'provider:error', 'session_id': 'child', 'data': {'error': 'authentication failed'}},
              {'event': 'provider:error', 'session_id': 'child', 'data': {'session_id': source['id'], 'error': 'rate limit'}}]
    (folder / 'events.jsonl').write_text('\n'.join(json.dumps(row) for row in events) + '\n{partial')
    receipt = await app.dispatch('session.inspect', {'id': source['id']}, origin='agent', caller_session_id=source['id'])
    detail = receipt['result']
    assert detail['runtimeSessionId'] == source['id'] and detail['failure']['category'] == 'invalid_image'
    assert detail['failure']['errorType'] == 'InvalidRequestError'
    assert 'do-not-disclose' not in json.dumps(detail)
    assert source['status'] == 'error' and len(app.state['sessions']) == 1
    await app.close()


@pytest.mark.parametrize('timestamp, event_generation, expected', [
    (99, None, 'unknown'), (105, None, 'authentication'), (111, None, 'unknown'),
    (105, 'other-generation', 'unknown'), (None, 'current-generation', 'authentication'),
])
async def test_provider_fallback_is_bound_to_failed_generation(tmp_path, timestamp, event_generation, expected):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        source = app._session()
        source.update(status='error', error='Manager failed', errorAt=110,
            failure={**failure_details('Manager failed'), 'generationId': 'current-generation', 'recordedAt': 110},
            generations=[{'event': 'generation.started', 'generation_id': 'current-generation', 'at': 100}])
        folder = SessionStore.for_app(tmp_path, tmp_path).directory(source['id']) / 'context-intelligence'
        folder.mkdir(parents=True, exist_ok=True)
        event = {'event': 'provider:error', 'timestamp': timestamp, 'data': {
            'session_id': source['id'], 'generation_id': event_generation, 'error': 'AuthenticationError'}}
        (folder / 'events.jsonl').write_text(json.dumps(event))
        assert inspect_session(tmp_path, source)['failure']['category'] == expected
    finally:
        await app.close()


async def test_new_uncorrelated_failure_does_not_borrow_legacy_provider_error(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        source = app._session()
        source.update(status='error', error='Current unknown failure', errorAt=110)
        folder = SessionStore.for_app(tmp_path, tmp_path).directory(source['id']) / 'context-intelligence'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'events.jsonl').write_text(json.dumps({'event': 'provider:error', 'timestamp': 5,
            'data': {'session_id': source['id'], 'error': 'TimeoutError'}}))
        failure = inspect_session(tmp_path, source)['failure']
        assert failure['category'] == 'unknown' and 'source' not in failure
    finally:
        await app.close()


@pytest.mark.parametrize('message,error_class,category', [
    (BAD_IMAGE, ValueError, 'invalid_image'),
    ('OpenAI request exceeds the local input allowance before dispatch.',
     type('ContextLengthError', (RuntimeError,), {}), 'context_limit'),
])
async def test_original_provider_cause_survives_runtime_wrapper(tmp_path, message, error_class, category):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    class Provider:
        def get_info(self):
            return SimpleNamespace(id='test', defaults={'model': 'fixture'})
        async def complete(self, request, **kwargs):
            raise error_class(message)
    provider, emitted = Provider(), []
    events = ExecutionEvents(session['id'], emitted.append)
    from amplifier_web.execution import ensure_turn
    ensure_turn(session, 'turn-id')
    events.lifecycle({'type': 'input.delivered', 'input_id': 'turn-id'})
    events.instrument_provider(session['id'], provider)
    with pytest.raises(error_class):
        await provider.complete(SimpleNamespace(model='fixture'))
    for event in emitted:
        kind, payload = normalize_event(event, session['id'], 'turn-id')
        await app.on_runtime_event(kind, payload)
    assert not session.get('failure')  # A call error alone is not a request failure.
    await app.on_runtime_event('runtime.generation', {'sessionId': session['id'], 'rootSessionId': session['id'],
        'event': 'generation.failed', 'generation_id': 'failed-generation', 'input_ids': ['turn-id'],
        'error_type': error_class.__name__, 'error_category': 'unknown'})
    await app.on_runtime_event('runtime.error', {'sessionId': session['id'], 'error': 'Manager turn failed; no automatic replay'})
    assert session['failure']['category'] == category
    assert 'turn-id' in session['failure'].get('inputIds', [session['failure'].get('inputId')])
    assert inspect_session(tmp_path, session)['failure']['category'] == category
    assert exception_details(ValueError('unknown error with secret=never-copy'))['category'] == 'unknown'
    await app.close()


def test_structured_computer_stop_survives_exception_chain_without_payload_leak():
    from amplifier_web.session_health import failure_details
    inner=ValueError('secret arbitrary provider payload')
    inner.code='computer_result_not_image';inner.tool_call_id='call_42';inner.result_kind='error'
    outer=RuntimeError('Turn failed');outer.__cause__=inner
    detail=exception_details(outer)
    assert detail['category']=='computer_capture_stop' and detail['toolCallId']=='call_42'
    assert detail['resultKind']=='error' and detail['retryable'] is False and detail['replayed'] is False
    assert 'secret' not in json.dumps(detail) and 'does not clear' in detail['guidance']
    assert failure_details({'code':inner.code,'tool_call_id':'wrong\nsecret','result_kind':'arbitrary secret'})['code']==inner.code
    assert 'toolCallId' not in failure_details({'code':inner.code,'tool_call_id':'wrong\nsecret'})
    assert 'resultKind' not in failure_details({'code':inner.code,'result_kind':'arbitrary secret'})


def test_native_tool_definition_rejection_has_safe_actionable_failure():
    from amplifier_web.session_health import failure_details
    result = failure_details("tools.45: Input tag 'computer' found using 'type' does not match any expected tags; secret-context", 'BadRequestError')
    assert result['category'] == 'tool_configuration'
    assert 'tool definition' in result['summary']
    assert 'secret-context' not in str(result)
    assert result['replayed'] is False


@pytest.mark.parametrize('module,error_type,arguments,diagnostic', [
    pytest.param('amplifier_module_provider_openai._token_count', 'TokenCountError',
                 ({'category': 'timeout', 'retryable': True, 'attempts': 3, 'body': 'private payload'},),
                 {'category': 'timeout', 'retryable': True, 'attempts': 3}, id='openai'),
    pytest.param('amplifier_module_provider_anthropic', 'TokenCountError', ('service', 503),
                 {'category': 'service', 'retryable': True, 'httpStatus': 503}, id='anthropic'),
    pytest.param('amplifier_module_loop_streaming', 'RequestMeasurementUnavailable', (),
                 {'category': 'invalid_response', 'retryable': False}, id='strict-streaming'),
])
def test_selected_live_loop_routes_count_failures_to_context_preparation(module, error_type, arguments, diagnostic):
    from amplifier_module_loop_live.failures import turn_failure
    from amplifier_web.session_health import generation_failure

    error_class = getattr(importlib.import_module(module), error_type)
    failure = turn_failure(error_class(*arguments))
    assert failure['error_category'] == 'context_measurement'
    assert failure['error_stage'] == 'context_preparation'
    assert failure['count_failure'] == diagnostic
    assert failure['replayed'] is False

    _, payload = normalize_event({'type': 'generation.failed', **failure}, 'test', 'turn-id')
    detail = generation_failure(payload)
    assert detail['summary'] == 'Could not check conversation size.'
    assert detail['countFailure'] == failure['count_failure']


@pytest.mark.parametrize('diagnostic,expected,retryable,guidance_fragment', [
    pytest.param(
        {'category': 'connection', 'retryable': True, 'attempts': 3, 'body': 'SECRET'},
        {'category': 'connection', 'retryable': True, 'attempts': 3},
        True,
        'could not be reached',
        id='gemini-connection',
    ),
    pytest.param(
        {'category': 'quota', 'retryable': False, 'httpStatus': 429, 'attempts': 1, 'body': 'SECRET'},
        {'category': 'quota', 'retryable': False, 'httpStatus': 429, 'attempts': 1},
        False,
        'quota or billing',
        id='gemini-quota',
    ),
])
def test_selected_live_loop_routes_gemini_token_count_failure_to_context_preparation(
    diagnostic, expected, retryable, guidance_fragment
):
    from amplifier_core.llm_errors import LLMError
    from amplifier_module_loop_live.failures import turn_failure
    from amplifier_web.session_health import generation_failure

    error_class = type('TokenCountError', (LLMError,), {'__module__': 'amplifier_module_provider_gemini'})
    error = error_class('Could not check conversation size.', provider='gemini', retryable=False)
    error.count_failure = diagnostic
    failure = turn_failure(error)
    assert failure['error_category'] == 'context_measurement'
    assert failure['error_stage'] == 'context_preparation'
    assert failure['count_failure'] == expected
    assert failure['retryable'] is retryable
    assert failure['replayed'] is False

    _, payload = normalize_event({'type': 'generation.failed', **failure}, 'test', 'turn-id')
    detail = generation_failure(payload)
    assert detail['summary'] == 'Could not check conversation size.'
    assert detail['retryable'] is retryable
    assert detail['countFailure'] == expected
    assert guidance_fragment in detail['guidance']
    assert 'SECRET' not in json.dumps(detail)


@pytest.mark.parametrize('reason,retryable', [('service', True), ('timeout', True), ('rate_limit', True), ('authentication', False), ('invalid_request', False)])
def test_count_failure_survives_runtime_normalization_with_safe_details(reason, retryable):
    from amplifier_web.session_health import generation_failure
    event = {'type': 'generation.failed', 'session_id': 'test', 'error_category': 'context_measurement',
             'error_stage': 'context_preparation', 'error_type': 'LLMError',
             'count_failure': {'category': reason, 'retryable': retryable, 'attempts': 3,
                               'httpStatus': 503, 'requestId': 'req_123', 'body': 'SECRET'},
             'retryable': retryable}
    kind, payload = normalize_event(event, "test", "turn-id")
    detail = generation_failure(payload)
    assert detail['summary'] == 'Could not check conversation size.'
    assert detail['retryable'] is retryable
    assert detail['countFailure']['requestId'] == 'req_123'
    assert detail['countFailure']['attempts'] == 3
    assert 'SECRET' not in json.dumps(detail)
    assert ('send a new message in this chat' in detail['guidance']) is retryable


def test_legacy_missing_count_has_accurate_message_without_invented_cause():
    from amplifier_web.session_health import generation_failure
    detail = generation_failure({'error_category': 'context_compaction', 'error_code': 'native_measurement_unavailable'})
    assert detail['summary'] == 'Could not check conversation size.'
    assert 'cause was not recorded' in detail['guidance']
    assert 'countFailure' not in detail


@pytest.mark.parametrize('error', ['unclassified detail', {'detail': 'unclassified'}])
def test_unknown_failure_does_not_claim_a_python_container_is_the_cause(error):
    detail = failure_details(error)
    assert detail['errorType'] == 'Error'
    assert 'recovery copy' not in detail['guidance'].lower()
    assert 'diagnostics' in detail['guidance']


def test_worker_exit_has_specific_guidance_without_guessing_its_cause():
    detail = failure_details('private context', 'WorkerExitedError')
    assert detail['category'] == 'worker_exit'
    assert 'process stopped' in detail['summary']
    assert 'private' not in json.dumps(detail)


async def test_bridge_failure_keeps_generation_and_remote_diagnostic_evidence(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        source = app._session()
        source.update(status='error', error='Manager failed', errorAt=110,
            failure={**failure_details('Manager failed'), 'generationId': 'g',
                     'inputIds': ['i'], 'stage': 'manager_turn', 'recordedAt': 110},
            generations=[{'event': 'generation.started', 'generation_id': 'g', 'at': 100}])
        folder = SessionStore.for_app(tmp_path, tmp_path).directory(source['id']) / 'context-intelligence'
        folder.mkdir(parents=True, exist_ok=True)
        message = 'App bridge response timed out after 60 seconds (transport timeout, not normal coordination.wait expiry).'
        event = {'event': 'provider:error', 'timestamp': 105, 'data': {
            'session_id': source['id'], 'provider': 'openai',
            'error': {'type': 'TimeoutError', 'msg': message}, 'request': 'private prompt'}}
        (folder / 'events.jsonl').write_text(json.dumps(event))
        report = inspect_session(tmp_path, source)
        assert report['failure']['category'] == 'app_bridge_timeout'
        assert report['failure']['generationId'] == 'g'
        assert report['failure']['inputIds'] == ['i']
        assert report['failure']['recordedAt'] == 110
        assert report['failure']['evidenceRecordedAt'] == 105
        assert report['reportedFailure'] == source['failure']
        assert report['failureEvidence'][0]['message'] == message
        assert report['environment']['applicationVersion']
        assert report['diagnosticsSchema'] == 2
        assert 'private prompt' not in json.dumps(report)
        event['data']['error']['msg'] = 'private arbitrary SDK message'
        (folder / 'events.jsonl').write_text(json.dumps(event))
        report = inspect_session(tmp_path, source)
        assert report['failure'] == source['failure']
        assert report['failureEvidence'][0]['errorType'] == 'TimeoutError'
        assert 'private arbitrary' not in json.dumps(report)
    finally:
        await app.close()


def test_support_timeline_excludes_payloads_and_bounds_fields():
    from amplifier_web.support_diagnostics import event_detail
    event = event_detail({'type': 'runtime.bridge', 'bridgeId': 'bridge-1',
        'operation': 'dispatch', 'action': 'coordination.wait', 'phase': 'timeout',
        'generation_id': 'g', 'elapsedSeconds': 60.1, 'args': {'secret': 'password'},
        'response': 'private answer', 'error': 'private exception'})
    assert event['bridgeId'] == 'bridge-1' and event['phase'] == 'timeout'
    assert not {'args', 'response', 'error'} & event.keys()


def test_inspection_omits_stale_execution_and_sorts_only_causal_lifecycle(tmp_path):
    session = {'id': 'root', 'workspace': str(tmp_path), 'status': 'error',
        'failure': {'category': 'unknown', 'generationId': 'current', 'recordedAt': 110},
        'generations': [
            {'event': 'generation.finished', 'generation_id': 'older', 'at': 1},
            {'event': 'generation.started', 'generation_id': 'current', 'at': 100},
            {'event': 'generation.failed', 'generation_id': 'current', 'at': 110}],
        'runtimeEvents': [
            {'type': 'runtime.error', 'at': 105, 'errorType': 'TypeError'},
            {'type': 'runtime.error', 'generationId': 'older', 'at': 106, 'errorType': 'OldError'},
            {'type': 'runtime.tool', 'at': 106, 'tool': 'noise'},
            {'type': 'runtime.error', 'at': 111, 'errorType': 'OtherError'}],
        'execution': {'nodes': [{'startedAt': 1, 'endedAt': 244296, 'error': 'stale'}]}}
    report = inspect_session(tmp_path, session)
    assert 'recentExecution' not in report
    assert [row.get('at') for row in report['timeline']] == [100, 105, 110]
    assert report['requestOutcome']['event'] == 'generation.failed'


def test_busy_worker_reports_the_actual_reason_for_an_unsent_input():
    from amplifier_web.runtime import _PREVIOUS_SETTINGS_IN_USE
    from amplifier_web.session_health import failure_details
    detail = failure_details(_PREVIOUS_SETTINGS_IN_USE + ' Your message has been saved.', 'RuntimeStartupError')
    assert detail['summary'] == 'The chat was still busy using its earlier settings.'
