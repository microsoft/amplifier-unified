"""Discoverable idle-boundary context recovery actions, contextual failure metadata,
agent parity, strict active/stale refusal guards, and post-compaction continuation."""
import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.host.storage import SessionStore
from amplifier_web.management import Management
from amplifier_web.runtime import RuntimeManager
from amplifier_web.service import ACTION_DEFINITIONS, AppError, AppService
from amplifier_web.session_health import (
    context_recovery_metadata,
    failure_details,
    generation_failure,
    inspect_session,
    recovery_context,
    terminal_exception_failure,
)
from test_native_recovery_budget import recovery_case
from test_context_continuity import native_history


class _StubRuntime:
    async def stop(self, *args, reason='stopped'):
        pass

    async def close(self):
        pass


async def _managed_app(tmp_path):
    app = AppService(tmp_path / 'app', runtime=_StubRuntime(), workspace=tmp_path)
    app.management = Management(app)
    await app.dispatch('session.create', {})
    return app


def _passive_reader(control):
    async def read(session_id, arguments):
        return {'status': 'observed', 'result': await control(session_id, 'context.recovery.status', arguments)}
    return AsyncMock(side_effect=read)


def _recovery_dispatch(via, operation, session_id):
    """The same public request in its top-level and runtime.control forms."""
    if via == 'top_level':
        return operation, {'sessionId': session_id}
    return 'runtime.control', {'sessionId': session_id, 'operation': operation}


FORMS = ['top_level', 'runtime_control']
OPERATIONS = ['context.recovery.request', 'context.recovery.status']


async def _wait_for_management_completion(app, command_id, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = app.state.get('managementResults', {}).get(command_id)
        if result is not None:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError(f'Management command {command_id!r} did not complete in time')


async def test_context_recovery_actions_are_discoverable_in_catalog_and_bridge(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session_id = app._session()['id']
    try:
        assert 'context.recovery.request' in ACTION_DEFINITIONS
        assert 'context.recovery.status' in ACTION_DEFINITIONS
        runtime_desc, _ = ACTION_DEFINITIONS['runtime.control']
        assert 'context.recovery.request' in runtime_desc
        assert 'context.recovery.status' in runtime_desc

        listed = await app.app_bridge('list_actions', {'prefix': 'context.'}, session_id)
        names = {item['name'] for item in listed['items']}
        assert 'context.recovery.request' in names
        assert 'context.recovery.status' in names

        by_name = {item['name']: item for item in listed['items']}
        req_schema = by_name['context.recovery.request']['inputSchema']
        assert req_schema['required'] == ['sessionId']
        assert 'targetBytes' in req_schema['properties']
        assert 'idle' in by_name['context.recovery.request']['description'].lower()

        status_schema = by_name['context.recovery.status']['inputSchema']
        assert status_schema['required'] == ['sessionId']
        assert 'read-only' in by_name['context.recovery.status']['description'].lower()
    finally:
        await app.close()


def test_contextual_recovery_metadata_attached_to_compaction_and_context_limit_failures(tmp_path):
    compaction_failure = generation_failure({
        'error_category': 'context_compaction',
        'error_code': 'native_input_oversized',
        'error_stage': 'context_preparation',
    })
    assert compaction_failure['contextRecovery'] == {
        'requestAction': 'context.recovery.request',
        'statusAction': 'context.recovery.status',
        'runtimeControlOperations': ['context.recovery.request', 'context.recovery.status'],
        'boundary': 'idle_only',
        'preservesOriginalHistory': True,
        'replaysWork': False,
        'failureCode': 'native_input_oversized',
    }

    budget_failure = generation_failure({
        'error_category': 'context_limit',
        'error_stage': 'context_preparation',
    })
    assert budget_failure['contextRecovery']['requestAction'] == 'context.recovery.request'
    assert budget_failure['contextRecovery']['statusAction'] == 'context.recovery.status'
    assert budget_failure['contextRecovery']['boundary'] == 'idle_only'

    exception_budget = failure_details(ValueError('prompt is too long: maximum context length exceeded'))
    assert exception_budget['category'] == 'context_limit'
    assert exception_budget['contextRecovery']['requestAction'] == 'context.recovery.request'

    unrelated_failure = generation_failure({
        'error_category': 'rate_limit',
        'error_stage': 'provider_request',
    })
    assert 'contextRecovery' not in unrelated_failure
    assert context_recovery_metadata('rate_limit') is None

    # Inspecting an idle vs busy session reflects idle eligibility in contextRecovery.
    idle_session = {
        'id': 'sess-idle',
        'workspace': str(tmp_path),
        'status': 'error',
        'failure': compaction_failure,
        'workers': [],
    }
    idle_report = inspect_session(tmp_path, idle_session)
    assert idle_report['canRecover'] is True
    assert idle_report['contextRecovery']['sessionId'] == 'sess-idle'
    assert idle_report['contextRecovery']['idle'] is True
    assert idle_report['contextRecovery']['requestAction'] == 'context.recovery.request'

    busy_session = {
        'id': 'sess-busy',
        'workspace': str(tmp_path),
        'status': 'working',
        'failure': compaction_failure,
        'workers': [],
    }
    busy_report = inspect_session(tmp_path, busy_session)
    assert busy_report['canRecover'] is False
    assert busy_report['contextRecovery']['idle'] is False


@pytest.mark.parametrize('via', ['top_level', 'runtime_control'])
async def test_agent_callable_idle_boundary_recovery_request_and_status_succeed_end_to_end(tmp_path, via):
    source_messages = native_history()
    coordinator, raw, adapter, prepare = await recovery_case(tmp_path, source_messages)

    app = await _managed_app(tmp_path)
    session = app._session()
    session_id = session['id']
    session.update(status='idle', interruptionRevision=0)

    async def real_control(sid, operation, arguments, *, guard=None):
        assert sid == session_id
        if guard is not None:
            guard()
        if operation == 'context.recovery.request':
            cmd = arguments['_recoveryCommand']
            return await adapter.request_recovery(
                cmd['id'],
                cmd['interruptionRevision'],
                target_bytes=arguments.get('targetBytes', 1_500_000),
            )
        if operation == 'context.recovery.status':
            return await adapter.recovery_control_status(
                cache_move_from=arguments.get('cacheMoveFromGeneration'),
            )
        raise AssertionError(f'Unexpected operation: {operation}')

    app.management.ensure_runtime = AsyncMock()
    app.runtime.control = AsyncMock(side_effect=real_control)
    app.runtime.context_recovery_status = _passive_reader(real_control)

    try:
        # Agent calls recovery without manually inventing a host command id.
        if via == 'top_level':
            req_receipt = await app.app_bridge(
                'dispatch',
                {'action': 'context.recovery.request', 'args': {'sessionId': session_id}},
                session_id,
            )
        else:
            req_receipt = await app.app_bridge(
                'dispatch',
                {
                    'action': 'runtime.control',
                    'args': {'sessionId': session_id, 'operation': 'context.recovery.request'},
                },
                session_id,
            )

        assert req_receipt['accepted'] is True
        op_id = req_receipt['operationId']
        assert isinstance(op_id, str) and op_id
        assert f'/managementResults/{op_id}' in req_receipt['state']['_stateAccess']['resultPaths']
        assert f'/runtimeControl/{session_id}/context.recovery.request' in req_receipt['state']['_stateAccess']['resultPaths']

        completion = await _wait_for_management_completion(app, op_id)
        assert completion['phase'] == 'ready', completion
        armed = app.state['runtimeControl'][session_id]['context.recovery.request']
        assert armed['state'] == 'pending'
        assert armed['commandId'] == op_id

        # Bounded recovery prepares and shrinks context cleanly on the next preparation boundary,
        # without replaying completed work or altering the original saved transcript.
        prepared = await prepare()
        assert prepared['outcome'] == 'recovered'
        assert not raw.sent
        assert await coordinator.context.get_messages() == source_messages

        # Inspect recovery status via the discoverable read-only action.
        if via == 'top_level':
            status_receipt = await app.app_bridge(
                'dispatch',
                {'action': 'context.recovery.status', 'args': {'sessionId': session_id}},
                session_id,
            )
        else:
            status_receipt = await app.app_bridge(
                'dispatch',
                {
                    'action': 'runtime.control',
                    'args': {'sessionId': session_id, 'operation': 'context.recovery.status'},
                },
                session_id,
            )
        assert status_receipt['accepted'] is True
        status_op_id = status_receipt['operationId']
        status_completion = await _wait_for_management_completion(app, status_op_id)
        assert status_completion['phase'] == 'ready', status_completion
        status_view = app.state['runtimeControl'][session_id]['context.recovery.status']
        assert status_view['state'] == 'committed'
        assert status_view['readCommandId'] == status_op_id
        assert status_view['workerActive'] is True
        app.management.ensure_runtime.assert_awaited_once()
        assert status_view['verification']['after'] < status_view['verification']['before']
    finally:
        await app.close()


@pytest.mark.parametrize('via', FORMS)
@pytest.mark.parametrize('active_status', ['working', 'running', 'starting'])
async def test_context_recovery_request_refuses_active_generation_at_admission(tmp_path, active_status, via):
    app = await _managed_app(tmp_path)
    session = app._session()
    session_id = session['id']
    session.update(status=active_status)
    app.management.ensure_runtime = AsyncMock()
    app.runtime.control = AsyncMock(return_value={'state': 'pending'})
    action, args = _recovery_dispatch(via, 'context.recovery.request', session_id)
    try:
        with pytest.raises(AppError, match='Finish active work') as refused:
            await app.app_bridge('dispatch', {'action': action, 'args': args, 'id': 'explicit-id'}, session_id)
        assert refused.value.status == 409
        assert not app.db.execute("SELECT 1 FROM commands WHERE id='explicit-id'").fetchone()
        assert not app.state.get('managementResults', {}).get('explicit-id')
        app.management.ensure_runtime.assert_not_called()
        app.runtime.control.assert_not_called()
    finally:
        await app.close()


@pytest.mark.parametrize('via', FORMS)
async def test_busy_request_cannot_become_eligible_behind_the_management_queue(tmp_path, via):
    app = await _managed_app(tmp_path)
    session = app._session()
    session_id = session['id']
    session.update(status='working', interruptionRevision=0)
    app.management.ensure_runtime = AsyncMock()
    app.runtime.control = AsyncMock(return_value={'state': 'pending'})
    action, args = _recovery_dispatch(via, 'context.recovery.request', session_id)
    await app.management.lock.acquire()
    try:
        with pytest.raises(AppError, match='Finish active work'):
            await asyncio.wait_for(app.dispatch(action, args, command_id='queued-while-busy'), 2)
        app._session(session_id)['status'] = 'idle'
    finally:
        app.management.lock.release()
    try:
        # A later queued command drains the queue in order behind anything retained.
        await app.management.command('history.shared.unknown', {}, 'drain')
        for _ in range(10):
            await asyncio.sleep(0)
        app.management.ensure_runtime.assert_not_called()
        app.runtime.control.assert_not_called()
        assert 'context.recovery.request' not in app.state.get('runtimeControl', {}).get(session_id, {})
        assert 'queued-while-busy' not in app.state.get('managementResults', {})
    finally:
        await app.close()


@pytest.mark.parametrize('mutation', ['stop', 'reconfigure'])
async def test_top_level_context_recovery_refuses_stale_post_stop_or_reconfig_binding(tmp_path, mutation):
    app = await _managed_app(tmp_path)
    session = app._session()
    session_id = session['id']
    session.update(status='idle', interruptionRevision=5)

    entered = asyncio.Event()
    release = asyncio.Event()
    control_called = False

    async def prepare_with_pause(*args, **kwargs):
        entered.set()
        await release.wait()
        kwargs['restart_guard']()

    async def control(*args, **kwargs):
        nonlocal control_called
        if kwargs.get('guard') is not None:
            kwargs['guard']()
        control_called = True
        return {'state': 'pending'}

    app.management.ensure_runtime = AsyncMock(side_effect=prepare_with_pause)
    app.runtime.control = AsyncMock(side_effect=control)

    try:
        receipt = await app.app_bridge(
            'dispatch',
            {'action': 'context.recovery.request', 'args': {'sessionId': session_id}},
            session_id,
        )
        op_id = receipt['operationId']
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        if mutation == 'stop':
            session['interruptionRevision'] = session.get('interruptionRevision', 0) + 1
        else:
            session['recoveryControlRevision'] = session.get('recoveryControlRevision', 0) + 1

        release.set()
        completion = await _wait_for_management_completion(app, op_id)
        assert completion['phase'] == 'error'
        assert 'stopped, moved or reconfigured after admission' in (completion.get('error') or '')
        assert control_called is False
    finally:
        await app.close()


async def test_top_level_context_recovery_enforces_conversation_ownership_and_blocks_child(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    first_id = app._session()['id']
    await app.dispatch('session.create', {})
    second_id = app._session()['id']
    try:
        with pytest.raises(AppError, match='calling conversation'):
            await app.app_bridge(
                'dispatch',
                {'action': 'context.recovery.request', 'args': {'sessionId': second_id}},
                first_id,
            )
        with pytest.raises(AppError, match='calling conversation'):
            await app.app_bridge(
                'dispatch',
                {'action': 'context.recovery.status', 'args': {'sessionId': second_id}},
                first_id,
            )
        with pytest.raises(AppError, match='child cannot borrow'):
            await app.app_bridge(
                'dispatch',
                {
                    'action': 'context.recovery.request',
                    'args': {'sessionId': first_id},
                    '_runtimeSessionId': 'child-session-id',
                },
                first_id,
            )
    finally:
        await app.close()


async def test_recovery_copy_bounds_oversized_tool_evidence_and_surfaces_context_recovery_after_compaction_failure(tmp_path):
    from test_service import Runtime

    runtime = Runtime()
    app = AppService(tmp_path, workspace=tmp_path, runtime=runtime)
    await app.dispatch('session.create', {})
    source = app._session()
    compaction_failure = generation_failure({
        'error_category': 'context_compaction',
        'error_code': 'native_input_oversized',
        'error_stage': 'context_preparation',
    })
    source.update(status='error', error=compaction_failure['summary'], failure=compaction_failure)
    app._message(source, 'user', 'Analyze the large build output')
    app._message(source, 'assistant', 'Running build check')

    huge_tool_output = 'BUILD_LOG_LINE ' * 2000  # 30,000 chars
    raw_messages = [
        {'role': 'user', 'content': 'Analyze the large build output'},
        {
            'role': 'assistant',
            'content': 'Running build check',
            'tool_calls': [{'id': 'tc-big', 'name': 'bash', 'arguments': {'command': 'make'}}],
        },
        {'role': 'tool', 'tool_call_id': 'tc-big', 'name': 'bash', 'content': huge_tool_output},
    ]
    store = SessionStore.for_app(tmp_path, tmp_path)
    store.save(source['id'], raw_messages, {}, preserve_system=True)
    source_bytes_before = (store.directory(source['id']) / 'transcript.jsonl').read_bytes()

    try:
        # Direct unit check on recovery_context shrinking oversized tool outputs.
        projected, _ = recovery_context(raw_messages, max_tool_text_chars=4000)
        tool_refs = [
            row for row in projected
            if (row.get('metadata') or {}).get('amplifier_recovery_reference')
            and '"toolCallId": "tc-big"' in row['content']
        ]
        assert len(tool_refs) == 1
        assert len(tool_refs[0]['content']) < len(huge_tool_output)
        assert 'omitted from recovery reference' in tool_refs[0]['content']
        assert '"truncated": true' in tool_refs[0]['content']

        # Full session.recover preserves original transcript, never replays work,
        # shrinks the recovery copy's tool reference, and surfaces contextRecovery metadata.
        receipt = await app.dispatch('session.recover', {'id': source['id']}, command_id='recover-after-compaction')
        result = receipt['result']
        assert result['workReplayed'] is False
        assert result['status'] == 'idle'
        assert result['contextRecovery']['requestAction'] == 'context.recovery.request'
        assert result['contextRecovery']['statusAction'] == 'context.recovery.status'
        assert result['contextRecovery']['sessionId'] == result['sessionId']
        assert result['contextRecovery']['idle'] is True

        recovered_id = result['sessionId']
        recovered_saved, _ = store.load(recovered_id)
        serialized_copy = json.dumps(recovered_saved)
        assert len(serialized_copy) < len(huge_tool_output)
        assert 'omitted from recovery reference' in serialized_copy
        assert (store.directory(source['id']) / 'transcript.jsonl').read_bytes() == source_bytes_before
        assert runtime.sent == []
    finally:
        await app.close()


@pytest.mark.parametrize('via', FORMS)
@pytest.mark.parametrize('operation', OPERATIONS)
@pytest.mark.parametrize('ownership', ['blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'])
async def test_context_recovery_respects_ownership_fence(tmp_path, ownership, operation, via):
    app = await _managed_app(tmp_path)
    session = app._session()
    session.update(status='idle', ownership={'status': ownership})
    app.management.command = AsyncMock()
    try:
        with pytest.raises(AppError, match='read-only here') as refused:
            await app.dispatch(*_recovery_dispatch(via, operation, session['id']))
        assert (refused.value.status, refused.value.code) == (409, 'session_busy')
        app.management.command.assert_not_called()
    finally:
        await app.close()


@pytest.mark.parametrize('via', FORMS)
@pytest.mark.parametrize('operation', OPERATIONS)
async def test_context_recovery_respects_configuration_refresh_error(tmp_path, operation, via):
    app = await _managed_app(tmp_path)
    session = app._session()
    session.update(status='idle', configurationPending=True)
    app.management.command = AsyncMock()

    async def failed_refresh(identity, **kwargs):
        pass

    app.refresh_configuration = AsyncMock(side_effect=failed_refresh)
    session['configurationRefresh'] = {'phase': 'error', 'error': 'Saved settings could not be applied.'}
    try:
        with pytest.raises(AppError, match='Saved settings could not be applied') as refused:
            await app.dispatch(*_recovery_dispatch(via, operation, session['id']))
        assert refused.value.status == 409
        app.management.command.assert_not_called()
        # A request or a person's runtime.control read may retire a stale worker;
        # the top-level read never does.
        assert app.refresh_configuration.await_count == (
            operation == 'context.recovery.request' or via == 'runtime_control')
    finally:
        await app.close()


@pytest.mark.parametrize('via', FORMS)
@pytest.mark.parametrize('operation', OPERATIONS)
async def test_direct_agent_dispatch_cannot_reach_another_conversation(tmp_path, operation, via):
    app = await _managed_app(tmp_path)
    first_id = app._session()['id']
    await app.dispatch('session.create', {})
    second_id = app._session()['id']
    app.management.command = AsyncMock()
    try:
        for origin in ('agent', 'acp'):
            for caller in (first_id, None):
                with pytest.raises(AppError, match='calling conversation') as refused:
                    await app.dispatch(*_recovery_dispatch(via, operation, second_id),
                                       origin=origin, caller_session_id=caller)
                assert refused.value.status == 409
        app.management.command.assert_not_called()
    finally:
        await app.close()


@pytest.mark.parametrize('via', FORMS)
async def test_compact_receipt_pointers_reach_the_recovery_payload(tmp_path, via):
    app = await _managed_app(tmp_path)
    session = app._session()
    session_id = session['id']
    session.update(status='idle', interruptionRevision=0)
    app.management.ensure_runtime = AsyncMock()

    async def control(sid, operation, arguments, *, guard=None):
        return {'state': 'pending' if operation.endswith('request') else 'committed', 'attempts': 1}

    app.runtime.control = AsyncMock(side_effect=control)
    app.runtime.context_recovery_status = _passive_reader(control)
    try:
        for operation, correlation, state in (
                ('context.recovery.request', 'commandId', 'pending'),
                ('context.recovery.status', 'readCommandId', 'committed')):
            action, args = _recovery_dispatch(via, operation, session_id)
            receipt = await app.app_bridge(
                'dispatch', {'action': action, 'args': args, '_responseMode': 'receipt'}, session_id)
            operation_id = receipt['operationId']
            await _wait_for_management_completion(app, operation_id)
            paths = [row['args']['path'] for row in receipt['state']['_stateAccess']['readback']]
            assert paths == [f'/managementResults/{operation_id}', f'/runtimeControl/{session_id}/{operation}']
            values = []
            for row in receipt['state']['_stateAccess']['readback']:
                read = await app.app_bridge(row['operation'], row['args'], session_id)
                values.append({item['key']: item['value'] for item in read['items']})
            assert values[0]['phase'] == 'ready'
            assert values[1]['state'] == state
            assert values[1][correlation] == operation_id
    finally:
        await app.close()


class _NoStartRuntime(_StubRuntime):
    def __init__(self):
        self.workers = {}

    async def start(self, *args, **kwargs):
        raise AssertionError('A status read must not start a runtime')

    async def stop(self, *args, **kwargs):
        raise AssertionError('A status read must not replace a runtime')

    async def control(self, *args, **kwargs):
        raise AssertionError('A status read must not enter runtime admission')


def _saved_journal(home, session_id, state):
    directory = home / 'sessions' / session_id
    directory.mkdir(parents=True, exist_ok=True)
    record = {'commandId': 'saved-command', 'state': state, 'code': None, 'kind': 'native-recovery',
              'completedParts': 1, 'sourceRevision': {'messages': 4, 'sha256': 'private-digest'},
              'verification': {'before': 9, 'after': 3}, 'progress': 'PRIVATE window'}
    (directory / 'context-recovery.json').write_text(json.dumps(
        {'version': 1, 'current': 'saved-command', 'attempts': {'saved-command': record}}))


@pytest.mark.parametrize('via,origin', [
    ('top_level', 'ui'), ('top_level', 'user'), ('top_level', 'agent'),
    ('runtime_control', 'agent'), ('runtime_control', 'acp')])
@pytest.mark.parametrize('case', ['cold', 'cold_saved', 'stale'])
async def test_status_never_starts_replaces_or_adopts_a_runtime(tmp_path, case, via, origin):
    app = await _managed_app(tmp_path)
    runtime = app.runtime = _NoStartRuntime()
    session = app._session()
    session_id = session['id']
    session.update(status='idle', historyManaged=True, historyLoaded=True)
    if case != 'cold':
        _saved_journal(app.data_dir, session_id, 'running')
    if case == 'stale':
        session['configurationPending'] = True
        runtime.workers[session_id] = {}
        runtime.context_recovery_status = AsyncMock(side_effect=AssertionError('Stale worker is not observed'))
    try:
        app.refresh_configuration = AsyncMock(side_effect=AssertionError('A passive read refreshes nothing'))
        receipt = await app.dispatch(*_recovery_dispatch(via, 'context.recovery.status', session_id),
                                     origin=origin,
                                     caller_session_id=None if origin in {'ui', 'user'} else session_id)
        completion = await _wait_for_management_completion(app, receipt['operationId'])
        assert completion['phase'] == 'ready', completion
        view = app.state['runtimeControl'][session_id]['context.recovery.status']
        assert view['workerActive'] is False and view['available'] is False
        assert view['source'] == 'saved_record' and view['readCommandId'] == receipt['operationId']
        assert view['status'] == ('configuration_pending' if case == 'stale' else 'no_ready_worker')
        if case == 'cold':
            assert (view['state'], view['attempts']) == ('none', 0)
        else:
            # Without any worker an unfinished record cannot still be running.
            assert view['state'] == ('unknown' if case == 'cold_saved' else 'running')
            assert view['sourceMessages'] == 4 and view['verification'] == {'before': 9, 'after': 3}
            assert 'PRIVATE' not in json.dumps(view) and 'private-digest' not in json.dumps(view)
        current = app._session(session_id)
        assert current['historyManaged'] is True
        assert bool(current.get('configurationPending')) is (case == 'stale')
    finally:
        await app.close()


async def test_runtime_recovery_status_reads_only_an_existing_ready_worker():
    manager = RuntimeManager()
    manager._start_locked = AsyncMock(side_effect=AssertionError('No worker start'))
    manager._admission = lambda *args, **kwargs: pytest.fail('No lifecycle admission')
    manager._check_execution = lambda *args, **kwargs: pytest.fail('No saved execution projection')
    manager._retired['s'] = ({'id': 's'}, None)
    assert await manager.context_recovery_status('s', {}) == {'status': 'no_ready_worker'}

    ready = asyncio.get_running_loop().create_future()
    ready.set_result(None)
    row = manager.workers['s'] = {'process': SimpleNamespace(returncode=None, pid=1), 'ready': ready,
                                  'pending': {}, 'inflight': set(), 'start_session': {}, 'update_pending': True}

    async def write(current, data):
        assert (data['op'], data['operation'], data['arguments']) == ('control', 'context.recovery.status', {})
        current['pending'][data['id']].set_result({'state': 'none'})

    manager._write = write
    assert await manager.context_recovery_status('s', {}) == {'status': 'observed', 'result': {'state': 'none'}}
    assert manager.workers['s'] is row and not row['pending'] and not row['inflight']
    with pytest.raises(ValueError, match='Passive admission is limited'):
        await manager._admit('s', 'control', {'operation': 'context.recovery.request'}, passive=True)


@pytest.mark.parametrize('code', [
    None, 'future_unknown_code', 'summary_work_paused', 'summary_progress_incompatible',
    'native_recovery_unsupported', 'recovery_budget_exhausted', 'recovery_budget_unavailable',
    'recovery_save_unconfirmed', 'recovery_outcome_unknown', 'recovery_interrupted',
    'transition_operation_unconfirmed', 'recovery_unreconciled', 'native_no_reduction',
    'native_recovery_required_context_oversized', 'previous_failure',
])
def test_unlisted_compaction_codes_advertise_no_recovery(code):
    failure = generation_failure({'error_category': 'context_compaction', 'error_code': code})
    assert 'contextRecovery' not in failure
    assert context_recovery_metadata('context_compaction', code=code) is None


def test_merged_paused_work_drops_the_earlier_recovery_hint():
    native = {'error_category': 'context_limit', 'error_type': 'RuntimeError', 'error_stage': 'manager_turn'}
    earlier = generation_failure({'error_category': 'context_compaction', 'error_code': 'native_input_oversized'})
    capture = {'generationId': 'g', 'inputIds': ['i'], 'errorType': 'RuntimeError', 'exceptionChain': [
        {'errorType': 'ContextRecoveryError', 'frames': [], 'contextRecoveryCode': 'summary_work_paused'}]}
    session = {'id': 'root', 'status': 'error',
               'generations': [{'event': 'generation.failed', 'generation_id': 'g', 'input_ids': ['i'], **native}],
               'failure': {'category': 'unknown', 'errorType': 'RuntimeError', 'stage': 'manager_turn',
                           'contextRecovery': earlier['contextRecovery'], 'generationId': 'g', 'inputIds': ['i']}}
    merged = terminal_exception_failure(session, capture)
    assert merged['code'] == 'summary_work_paused'
    assert 'contextRecovery' not in merged


@pytest.mark.parametrize('event,category', [('persistence.failed', 'persistence'), (None, 'context_limit')])
async def test_persistence_reclassification_drops_the_recovery_hint(tmp_path, event, category):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    session['status'] = 'working'
    try:
        await app.on_runtime_event('runtime.error', {'sessionId': session['id'],
            'error': 'maximum context length exceeded', **({'event': event} if event else {})})
        failure = app._session(session['id'])['failure']
        assert failure['category'] == category
        assert ('contextRecovery' in failure) is (category == 'context_limit')
    finally:
        await app.close()


def test_inspection_recomputes_stale_hint_and_reports_configuration_idle(tmp_path):
    stale = generation_failure({'error_category': 'context_compaction', 'error_code': 'native_input_oversized'})
    paused = {'id': 'sess', 'workspace': str(tmp_path), 'status': 'error', 'workers': [],
              'failure': {**stale, 'code': 'summary_work_paused'}}
    report = inspect_session(tmp_path, paused)
    assert 'contextRecovery' not in report and 'contextRecovery' not in report['failure']
    # A recovery copy may be allowed while a recovery request would be refused.
    held = {**paused, 'failure': stale, 'workers': [{'status': 'idle', 'persistent': True}]}
    report = inspect_session(tmp_path, held)
    assert report['canRecover'] is True and report['contextRecovery']['idle'] is False


async def test_unrelated_recovery_copy_keeps_full_tool_evidence(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path, runtime=_StubRuntime())
    await app.dispatch('session.create', {})
    source = app._session()
    source.update(status='error', failure=failure_details('invalid_api_key'), error='credentials')
    app._message(source, 'user', 'Read the log')
    huge = 'LOG ' * 3000
    SessionStore.for_app(tmp_path, tmp_path).save(source['id'], [
        {'role': 'user', 'content': 'Read the log'},
        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'tc', 'name': 'bash', 'arguments': {}}]},
        {'role': 'tool', 'tool_call_id': 'tc', 'name': 'bash', 'content': huge},
    ], {}, preserve_system=True)
    try:
        receipt = await app.dispatch('session.recover', {'id': source['id']})
        saved, _ = SessionStore.for_app(tmp_path, tmp_path).load(receipt['result']['sessionId'])
        assert huge.strip() in json.dumps(saved)
        assert 'omitted from recovery reference' not in json.dumps(saved)
    finally:
        await app.close()


@pytest.mark.parametrize('origin', ['ui', 'user'])
@pytest.mark.parametrize('stale', [False, True])
async def test_person_runtime_control_status_loads_a_paused_chat_for_its_offer(tmp_path, origin, stale):
    app = await _managed_app(tmp_path)

    class ColdRuntime(_StubRuntime):
        def __init__(self):
            self.workers, self.calls = {}, []

        async def start(self, session, *args, **kwargs):
            self.calls.append('start')
            self.workers[session['id']] = {}

        async def control(self, session_id, operation, arguments, **kwargs):
            assert session_id in self.workers
            self.calls.append(operation)
            return {'state': 'paused', 'allowanceOffer': {'offerId': 'offer', 'maxAdditionalCalls': 32}}

    runtime = app.runtime = ColdRuntime()
    session = app._session()
    session_id = session['id']
    session.update(status='error', historyManaged=True, historyLoaded=True,
                   configurationPending=stale, failure={'code': 'summary_work_paused'})

    async def refresh(identity, **kwargs):
        runtime.calls.append('refresh')
        app._session(identity)['configurationPending'] = False

    app.refresh_configuration = AsyncMock(side_effect=refresh)
    try:
        receipt = await app.dispatch(
            *_recovery_dispatch('runtime_control', 'context.recovery.status', session_id), origin=origin)
        completion = await _wait_for_management_completion(app, receipt['operationId'])
        assert completion['phase'] == 'ready', completion
        view = app.state['runtimeControl'][session_id]['context.recovery.status']
        assert view['allowanceOffer']['offerId'] == 'offer'
        assert view['readCommandId'] == receipt['operationId']
        assert runtime.calls == ['refresh', 'start', 'context.recovery.status']
        assert app._session(session_id)['historyManaged'] is False
    finally:
        await app.close()


@pytest.mark.parametrize('code', ['recovery_budget_exhausted', 'unknown_future_code', 'Not A Code', '', 7, ['x']])
def test_context_limit_with_an_unsupported_code_advertises_no_recovery(tmp_path, code):
    failure = generation_failure({'error_category': 'context_limit', 'error_code': code})
    assert failure['category'] == 'context_limit' and failure['code']
    assert 'contextRecovery' not in failure
    # A later recomputation from the saved failure must not restore the hint.
    report = inspect_session(tmp_path, {'id': 'sess', 'workspace': str(tmp_path), 'status': 'error',
                                        'workers': [], 'failure': failure})
    assert 'contextRecovery' not in report and 'contextRecovery' not in report['failure']


@pytest.mark.parametrize('event', [{}, {'error_code': None}, {'error_code': 'context_limit'}])
def test_context_limit_without_an_unsupported_code_advertises_recovery(event):
    failure = generation_failure({'error_category': 'context_limit', **event})
    assert failure['contextRecovery']['requestAction'] == 'context.recovery.request'


@pytest.mark.parametrize('code,offered', [('unknown_future_code', False), (None, True)])
async def test_terminal_code_governs_an_earlier_context_limit_call(tmp_path, monkeypatch, code, offered):
    app = AppService(tmp_path, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    session['status'] = 'working'
    earlier = {**failure_details('maximum context length exceeded'), 'stage': 'manager_turn',
               'requestCallId': 'call'}
    assert 'contextRecovery' in earlier
    monkeypatch.setattr('amplifier_web.session_health.request_call_failure', lambda *args: dict(earlier))
    try:
        await app.on_runtime_event('runtime.generation', {
            'sessionId': session['id'], 'rootSessionId': session['id'], 'event': 'generation.failed',
            'generation_id': 'g', 'input_ids': ['i'], 'error_category': 'context_limit',
            'error_stage': 'manager_turn', **({'error_code': code} if code else {})})
        failure = app._session(session['id'])['failure']
        assert failure['requestCallId'] == 'call'
        assert ('contextRecovery' in failure) is offered
    finally:
        await app.close()
