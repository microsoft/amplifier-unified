"""Locked modules: real manager, subprocess worker, Core and loops, offline SDK."""
import asyncio
import copy
import inspect
import json
from pathlib import Path
import sys
import socket
from types import SimpleNamespace

import pytest
from amplifier_web.runtime import RuntimeManager
from amplifier_web.context_continuity import digest
from amplifier_web.session_health import generation_failure
from amplifier_web.uncounted_rebuild import validate

A = {'instance': 'openai', 'model': 'gpt-6.1-sol', 'effort': 'high'}
B = {'instance': 'openai', 'model': 'gpt-6.1-astra', 'effort': 'high'}


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    import test_context_continuity  # Load provider annotations before the SDK fixture.
    import openai
    constructor = openai.AsyncOpenAI
    def local_client(*args, **kwargs):
        kwargs['base_url'] = 'http://127.0.0.1:9/v1'
        return constructor(*args, **kwargs)
    monkeypatch.setattr(openai, 'AsyncOpenAI', local_client)
    connect = socket.socket.connect
    def local_socket(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError('No model network call is permitted')
        return connect(self, address)
    monkeypatch.setattr(socket.socket, 'connect', local_socket)
    for key in ('HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY'):
        monkeypatch.setenv(key, 'http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')


def require_journal_context():
    from amplifier_module_context_managed.boundary import BoundaryContextManager
    assert 'journal' in inspect.signature(BoundaryContextManager._summarize).parameters


@pytest.mark.parametrize('record', [
    {'uncountedVersion': 2}, {'uncountedVersion': True}, {'uncountedVersion': 1, 'summarySource': None}])
def test_unknown_or_malformed_rebuild_version_is_not_an_empty_journal(record):
    with pytest.raises((ValueError, TypeError, KeyError, AttributeError)):
        validate(record)


@pytest.mark.asyncio
@pytest.mark.parametrize(('direction', 'failure'), [
    *[('next', failure) for failure in [
        'before-second', 'kill-reserved', 'kill-response', 'kill-confirmed', 'transport',
        'transport-always', 'save-failed', 'limit', 'changed-source', 'changed-model',
        'changed-connection', 'changed-policy', 'old-journal', 'old-container', 'reordered', 'store-roundtrip',
        *['stop-' + str(n) for n in range(1, 9)]]],
    *[('previous', failure) for failure in [
        'kill-reserved', 'kill-response', 'transport', 'transport-always', 'save-failed', 'limit',
        'changed-source', 'changed-model', 'changed-connection', 'changed-policy', 'old-journal', 'old-container']]])
async def test_rebuild_across_real_worker_lifecycle(tmp_path, monkeypatch, failure, direction):
    require_journal_context()
    for key in ('AMPLIFIER_WEB_HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_SHARED_HOME', 'AMPLIFIER_WORKSPACES_HOME'):
        monkeypatch.setenv(key, str(tmp_path / key))
    for key in ('HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY'):
        monkeypatch.setenv(key, 'http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
    fixture = Path(__file__).parent / 'fixtures' / 'uncounted_rebuild_worker.py'
    events = []
    terminals = asyncio.Queue()
    ended = asyncio.Queue()
    session = {'id': 'ordinary-recovery', 'workspace': str(tmp_path), 'selection': copy.deepcopy(A),
               'interruptionRevision': 0, 'modelConnectionKey': 'same-account'}
    async def emit(kind, data):
        events.append((kind, copy.deepcopy(data)))
        if kind == 'runtime.modelSelectionApplied':
            session['selection'] = session.pop('pendingModelSelection')
        if kind == 'runtime.generation' and data.get('event') in {'generation.finished', 'generation.failed'}:
            if set(data.get('input_ids', [])) & {'switch', 'rebuild', 'continue'}:
                terminals.put_nowait(data)
        if kind == 'runtime.ended':
            ended.put_nowait(data)
    def manager(mode):
        item = RuntimeManager(command=[sys.executable, '-B', str(fixture), str(tmp_path), mode], startup_timeout=30)
        item.home = tmp_path / 'runtime-home'
        item.retention.wake = lambda: None
        return item
    def requests():
        path = tmp_path / 'requests.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    def actual_notice():
        from amplifier_web.session_health import terminal_exception_failure
        terminals = [data for kind, data in events
                     if kind == 'runtime.generation' and data.get('event') == 'generation.failed']
        if not terminals or 'rebuild' not in terminals[-1].get('input_ids', []):
            return {'summary': 'Worker exited before it could publish a turn failure.',
                    'guidance': 'No terminal preparation notice was published.'}
        terminal = terminals[-1]
        public = {**generation_failure(terminal), 'generationId': terminal['generation_id'],
                  'inputIds': terminal['input_ids']}
        for kind, payload in events:
            if kind == 'runtime.error' and payload.get('terminalFailure'):
                projected = terminal_exception_failure({
                    'id': session['id'], 'status': 'error', 'generations': [terminal], 'failure': public},
                    payload['terminalFailure'])
                if projected:
                    public = projected
        return public
    runtime = manager('normal')
    try:
        await runtime.start(session, emit)
        from amplifier_foundation.session.shared_state import SharedSessionStore, SessionBusyError
        with pytest.raises(SessionBusyError):
            SharedSessionStore(tmp_path, session['id'], root=tmp_path / 'ownership').acquire(app='contender')
        session['pendingModelSelection'] = copy.deepcopy(B)
        assert (await runtime.send(session, 'Continue with the selected model.', 'switch', emit))['accepted']
        terminal = await asyncio.wait_for(terminals.get(), 20)
        assert terminal['event'] == 'generation.failed'
        await asyncio.wait_for(ended.get(), 20)
        source = (tmp_path / 'native' / 'context-checkpoint.json').read_bytes()
        original_messages = json.loads((tmp_path / 'native' / 'transcript.json').read_text())
        await runtime.close()
        fault = failure.startswith('changed-') or failure in {'old-journal', 'old-container', 'reordered', 'store-roundtrip'}
        runtime = manager('before-five' if failure == 'reordered' else 'before-second' if fault else failure)
        before = len(requests())
        assert (await runtime.send(session, 'Continue with the selected model.', 'rebuild', emit))['accepted']
        if not failure.startswith(('kill-', 'stop-')):
            terminal = await asyncio.wait_for(terminals.get(), 20)
            assert terminal['event'] == 'generation.failed'
        await asyncio.wait_for(ended.get(), 20)
        stopped_notice = actual_notice()
        if failure == 'save-failed':
            assert 'uncounted_rebuild_save_unconfirmed' in json.dumps([
                payload for kind, payload in events if kind == 'runtime.error'])
        first_requests = requests()[before:]
        assert all(row['summary'] for row in first_requests)
        recovery = tmp_path / 'native' / 'context-recovery.json'
        if failure.startswith('stop-'):
            if recovery.exists():
                journal = json.loads(recovery.read_text())
                validate(journal['attempts'][journal['current']])
            assert len(first_requests) <= (0 if int(failure[5:]) <= 4 else 1)
            assert (tmp_path / 'native' / 'context-checkpoint.json').read_bytes() == source
            effects = [json.loads(line) for line in (tmp_path / 'effects.jsonl').read_text().splitlines()]
            assert sum(row['effects'] for row in effects) == 1
            assert all(row['unknown'] == 0 for row in effects)
            return
        journal = json.loads(recovery.read_text())
        record = journal['attempts'][journal['current']]
        validate(record)
        if failure == 'reordered':
            assert len(record['calls']) == record['completedParts'] == 5
        elif failure in {'before-second', 'kill-confirmed'} or fault:
            assert len(record['calls']) == record['completedParts'] == 1
        elif failure == 'limit':
            assert len(record['calls']) == record['completedParts'] == record['admissions']['rebuild']['maxCalls'] == 7
        else:
            assert record['calls'][-1]['state'] == 'reserved'
        await runtime.close()
        if failure in {'limit', 'kill-reserved'} and direction == 'next':
            runtime = manager('limit' if failure == 'limit' else 'normal')
            count_before_same = len(requests())
            assert (await runtime.send(session, 'Continue with the selected model.', 'rebuild', emit))['accepted']
            same_terminal = await asyncio.wait_for(terminals.get(), 20)
            assert same_terminal['event'] == 'generation.failed'
            await asyncio.wait_for(ended.get(), 20)
            assert len(requests()) == count_before_same
            await runtime.close()
        if failure == 'old-journal':
            record['uncountedVersion'] = 99
            recovery.write_text(json.dumps(journal))
        elif failure == 'old-container':
            journal['version'] = 99
            recovery.write_text(json.dumps(journal))
        elif failure == 'changed-source':
            checkpoint = json.loads(source)
            checkpoint['summary']['text'] += ' Changed by another writer.'
            checkpoint['sha256'] = digest({k: v for k, v in checkpoint.items() if k != 'sha256'})
            source = json.dumps(checkpoint).encode()
            (tmp_path / 'native' / 'context-checkpoint.json').write_bytes(source)
        elif failure == 'changed-model':
            session['pendingModelSelection'] = {**B, 'model': 'gpt-6.1-other'}
        if direction == 'previous':
            session['pendingModelSelection'] = copy.deepcopy(A)
        elif failure == 'changed-connection':
            session['modelConnectionKey'] = 'other-account'
            session['pendingModelSelection'] = copy.deepcopy(B)
        next_mode = failure if failure in {'limit', 'transport-always', 'reordered', 'store-roundtrip', 'changed-policy', 'changed-connection'} and direction == 'next' else 'normal'
        runtime = manager(next_mode)
        before_next = len(requests())
        await runtime.start(session, emit)
        assert len(requests()) == before_next  # A fresh worker is not a new human message.
        assert (await runtime.send(session, 'Continue with the selected model.', 'continue', emit))['accepted']
        final = await asyncio.wait_for(terminals.get(), 20)
        if failure == 'transport-always' and direction == 'next':
            assert final['event'] == 'generation.failed'
            await asyncio.wait_for(ended.get(), 20)
            attempts = (tmp_path / 'attempts.jsonl').read_text().splitlines()
            assert len(attempts) == 2
            assert len({json.loads(line)['hash'] for line in attempts}) == 1
            await runtime.close()
            runtime = manager('normal')
            assert (await runtime.send(session, 'Continue with the selected model.', 'continue', emit))['accepted']
            assert (await asyncio.wait_for(terminals.get(), 20))['event'] == 'generation.failed'
            await asyncio.wait_for(ended.get(), 20)
            assert len(requests()) == before_next
            return
        assert final['event'] == 'generation.finished', events[-8:]
        later = requests()[before_next:]
        assert sum(not row['summary'] for row in later) == 1
        if direction == 'previous':
            assert sum(row['summary'] for row in later) == 0
        elif failure in {'before-second', 'kill-confirmed', 'reordered', 'store-roundtrip', 'limit'}:
            hashes = {row['hash'] for row in first_requests}
            assert not hashes & {row['hash'] for row in later}
            expected = 7 if failure == 'reordered' else 5 if failure == 'limit' else 11
            assert sum(row['summary'] for row in later) == expected
            after = json.loads(recovery.read_text())
            continued = after['attempts'][after['current']]
            assert continued['commandId'] == record['commandId']
            assert continued['calls'][:record['completedParts']] == record['calls'][:record['completedParts']]
        elif failure in {'kill-response', 'save-failed'}:
            repeated = {row['hash'] for row in first_requests} & {row['hash'] for row in later}
            assert len(repeated) == 1
        if failure == 'store-roundtrip' and direction == 'next':
            observed = json.loads((tmp_path / 'store-order.json').read_text())
            assert observed['logicalEqual']
            print('STORE_ORDER', observed)
        if fault and failure not in {'reordered', 'store-roundtrip'} and direction == 'next':
            after = json.loads(recovery.read_text())
            assert len(after['attempts']) == 2
            assert any(row.get('setAside') for row in after['attempts'].values())
            if failure == 'old-container':
                assert after['retainedJournals'][0]['version'] == 99
        captures = [payload for kind, payload in events if kind == 'runtime.error']
        serialized = json.dumps(captures)
        code = ('uncounted_rebuild_paused' if failure == 'limit' else
                'uncounted_rebuild_save_unconfirmed' if failure == 'save-failed' else
                'uncounted_rebuild_unknown')
        if not fault and failure not in {'before-second', 'kill-confirmed', 'kill-response', 'kill-reserved'}:
            assert code in serialized
        if failure in {'limit', 'transport', 'save-failed'}:
            assert stopped_notice['code'] == code
            assert 'Send a new message' in stopped_notice['guidance']
            assert stopped_notice['retryable'] is False and stopped_notice['replayed'] is False
        print('STOP_STATE', json.dumps({'state': failure, 'direction': direction,
            'newSummaryCalls': sum(row['summary'] for row in later),
            'foregroundCalls': sum(not row['summary'] for row in later),
            'summary': stopped_notice['summary'], 'guidance': stopped_notice['guidance']}))
        if direction == 'next':
            assert (tmp_path / 'native' / 'context-checkpoint.json').read_bytes() == source
        else:
            retained = json.loads((tmp_path / 'native' / 'context-checkpoint.json').read_text())
            old = json.loads(source)
            assert [retained[key] for key in ('identity', 'summary', 'progress')] == [
                old[key] for key in ('identity', 'summary', 'progress')]
        await runtime.close()
        saved = json.loads((tmp_path / 'native' / 'transcript.json').read_text())
        assert saved[:len(original_messages)] == original_messages
        effects = [json.loads(line) for line in (tmp_path / 'effects.jsonl').read_text().splitlines()]
        assert sum(row['effects'] for row in effects) == 1
        assert all(row['unknown'] == 0 for row in effects)
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_state', [
    'stop-after-confirm', 'transport', 'save-failed', 'limit', 'provider-failed'])
async def test_new_message_after_journal_stop_has_new_process_and_context(tmp_path, monkeypatch, stop_state):
    """A retained-context host needs a Context fix; Unified must not reuse it."""
    require_journal_context()
    for key in ('AMPLIFIER_WEB_HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_SHARED_HOME', 'AMPLIFIER_WORKSPACES_HOME'):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
    fixture = Path(__file__).parent / 'fixtures' / 'uncounted_rebuild_worker.py'
    command = [sys.executable, '-B', str(fixture), str(tmp_path)]
    manager = RuntimeManager(command=[*command, 'normal'], startup_timeout=30)
    manager.home = tmp_path / 'runtime-home'
    manager.retention.wake = lambda: None
    session = {'id': 'ordinary-recovery', 'workspace': str(tmp_path), 'selection': copy.deepcopy(A),
               'interruptionRevision': 0, 'modelConnectionKey': 'same-account'}
    terminal, ended, events = asyncio.Queue(), asyncio.Queue(), []
    async def emit(kind, data):
        events.append((kind, data))
        if kind == 'runtime.modelSelectionApplied':
            session['selection'] = session.pop('pendingModelSelection')
        if kind == 'runtime.generation' and data.get('event') in {'generation.finished', 'generation.failed'}:
            if set(data.get('input_ids', [])) & {'switch', 'interrupted', 'next'}:
                terminal.put_nowait(data)
        if kind == 'runtime.ended':
            ended.put_nowait(data)
    def request_count():
        return len((tmp_path / 'requests.jsonl').read_text().splitlines())
    try:
        await manager.start(session, emit)
        source_owner = manager.workers[session['id']]
        session['pendingModelSelection'] = copy.deepcopy(B)
        assert (await manager.send(session, 'Continue.', 'switch', emit))['accepted']
        assert (await asyncio.wait_for(terminal.get(), 20))['event'] == 'generation.failed'
        await asyncio.wait_for(ended.get(), 20)
        assert source_owner['process'].returncode is not None
        manager.command = [*command, stop_state]
        assert (await manager.send(session, 'Continue.', 'interrupted', emit))['accepted']
        interrupted_owner = manager.workers[session['id']]
        interrupted_process = interrupted_owner['process']
        interrupted_context = interrupted_owner['ready'].result()['contextMountId']
        # A real Stop closes the loop without a generation.failed terminal.
        if stop_state != 'stop-after-confirm':
            assert (await asyncio.wait_for(terminal.get(), 20))['event'] == 'generation.failed'
        await asyncio.wait_for(ended.get(), 20)
        assert interrupted_process.returncode is not None
        assert (tmp_path / 'native/context-recovery.json').exists(), json.dumps(events[-6:])
        journal = json.loads((tmp_path / 'native/context-recovery.json').read_text())
        row = journal['attempts'][journal['current']]
        assert row['completedParts'] == (0 if stop_state == 'save-failed' else 7 if stop_state == 'limit' else 1)
        before = request_count()
        manager.command = [*command, 'limit' if stop_state == 'limit' else 'normal']
        # Keep this same real RuntimeManager. Its ordinary admission, not a test
        # teardown or a replacement manager, must choose the replacement worker.
        assert (await manager.send(session, 'Continue.', 'next', emit))['accepted']
        next_owner = manager.workers[session['id']]
        next_context = next_owner['ready'].result()['contextMountId']
        assert next_owner['process'] is not interrupted_process
        assert next_owner['process'].pid != interrupted_process.pid
        assert next_context != interrupted_context
        result = await asyncio.wait_for(terminal.get(), 25)
        assert result['event'] == 'generation.finished', events[-5:]
        assert request_count() > before
        print('CONTEXT_LIFECYCLE', json.dumps({
            'state': stop_state, 'oldPid': interrupted_process.pid, 'newPid': next_owner['process'].pid,
            'oldContextMount': interrupted_context, 'newContextMount': next_context,
            'savedParts': row['completedParts'], 'terminal': result['event']}))
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('counted', [False, True])
@pytest.mark.parametrize('checkpoint', [False, True])
async def test_ordinary_no_transition_has_same_calls_and_files_with_or_without_callback(tmp_path, counted, checkpoint):
    require_journal_context()
    from test_context_continuity import ordinary_recovery_case, RecoveryWire, append_recovery_evidence
    results = []
    for enabled in (False, True):
        wire = RecoveryWire()
        directory = tmp_path / str(enabled)
        async with ordinary_recovery_case(directory, wire,
                provider_config={'base_url': 'http://127.0.0.1:9/v1'}) as case:
            if not counted:
                case.raw.request_budget = None
            case.raw.supports_native_compaction = lambda: False
            if not enabled:
                case.session.coordinator.register_capability('context.summary_journal', None)
            await case.session.execute('SEED-EFFECT: preserve ORBIT.')
            if checkpoint:
                await append_recovery_evidence(case.context, ['first'])
                await case.session.execute('Establish saved same-model note.')
                await case.checkpoint()
            await append_recovery_evidence(case.context, ['extra-' + str(i) for i in range(5)])
            await case.session.execute('Continue with the same model.')
            await case.checkpoint()
            results.append(([digest(body) for body in wire.summaries],
                            [digest(body) for body in wire.completions],
                            sorted(p.name for p in directory.iterdir()),
                            wire.effects, wire.unknown_invocations))
            assert not case.adapter.recovery_path.exists()
    assert results[0] == results[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('journal', [
    '{not json at all',
    json.dumps({'version': 99, 'current': 'n1', 'attempts': {'n1': {'commandId': 'n1', 'state': 'committed'}}})])
async def test_ordinary_chat_does_not_read_a_journal_that_it_cannot_use(tmp_path, journal):
    """No model change: an unreadable journal file changes nothing."""
    require_journal_context()
    from test_context_continuity import ordinary_recovery_case, RecoveryWire, append_recovery_evidence
    results = []
    for enabled in (False, True):
        wire = RecoveryWire()
        async with ordinary_recovery_case(tmp_path / str(enabled), wire,
                provider_config={'base_url': 'http://127.0.0.1:9/v1'}) as case:
            case.raw.request_budget = None
            case.raw.supports_native_compaction = lambda: False
            if not enabled:
                case.session.coordinator.register_capability('context.summary_journal', None)
            case.adapter.recovery_path.parent.mkdir(parents=True, exist_ok=True)
            case.adapter.recovery_path.write_text(journal)
            await case.session.execute('SEED-EFFECT: preserve ORBIT.')
            await append_recovery_evidence(case.context, ['extra-' + str(i) for i in range(5)])
            await case.session.execute('Continue with the same model.')
            results.append(([digest(body) for body in wire.summaries],
                            [digest(body) for body in wire.completions],
                            wire.effects, wire.unknown_invocations))
            assert case.adapter.recovery_path.read_text() == journal
    assert results[0] == results[1] and results[1][0]


def lifecycle(tmp_path, monkeypatch, input_ids):
    """One chat on the real manager with real worker processes."""
    for key in ('AMPLIFIER_WEB_HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_SHARED_HOME', 'AMPLIFIER_WORKSPACES_HOME'):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
    fixture = Path(__file__).parent / 'fixtures' / 'uncounted_rebuild_worker.py'
    case = SimpleNamespace(events=[], terminals=asyncio.Queue(), ended=asyncio.Queue(), session={
        'id': 'ordinary-recovery', 'workspace': str(tmp_path), 'selection': copy.deepcopy(A),
        'interruptionRevision': 0, 'modelConnectionKey': 'same-account'})
    async def emit(kind, data):
        case.events.append((kind, copy.deepcopy(data)))
        if kind == 'runtime.modelSelectionApplied' and 'pendingModelSelection' in case.session:
            case.session['selection'] = case.session.pop('pendingModelSelection')
        if (kind == 'runtime.generation' and data.get('event') in {'generation.finished', 'generation.failed'}
                and set(data.get('input_ids', [])) & input_ids):
            case.terminals.put_nowait(data)
        if kind == 'runtime.ended':
            case.ended.put_nowait(data)
    def manager(mode):
        item = RuntimeManager(command=[sys.executable, '-B', str(fixture), str(tmp_path), mode], startup_timeout=30)
        item.home = tmp_path / 'runtime-home'
        item.retention.wake = lambda: None
        return item
    def requests():
        path = tmp_path / 'requests.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    async def message(runtime, input_id, expected):
        """Send one message. Return the summary calls that it caused."""
        before = len(requests())
        assert (await runtime.send(case.session, 'Continue with the selected model.', input_id, emit))['accepted']
        terminal = await asyncio.wait_for(case.terminals.get(), 40)
        assert terminal['event'] == expected, (input_id, case.events[-6:])
        if expected == 'generation.failed':
            await asyncio.wait_for(case.ended.get(), 20)
        return sum(row['summary'] for row in requests()[before:])
    def journal():
        return json.loads((tmp_path / 'native' / 'context-recovery.json').read_text())
    case.emit, case.manager, case.message, case.journal = emit, manager, message, journal
    return case


@pytest.mark.asyncio
async def test_earlier_message_gets_no_second_allowance_after_other_records(tmp_path, monkeypatch):
    """One allowance per message across every saved rebuild, also a set-aside one."""
    require_journal_context()
    case = lifecycle(tmp_path, monkeypatch, {'switch', 'rebuild', 'continue', 'fresh'})
    runtime = case.manager('normal')
    try:
        await runtime.start(case.session, case.emit)
        case.session['pendingModelSelection'] = copy.deepcopy(B)
        await case.message(runtime, 'switch', 'generation.failed')
        counts = []
        # 'limit' allows 7 calls, the default policy 16, 'changed-policy' 15.
        for mode, input_id, expected in [
                ('limit', 'rebuild', 'generation.failed'),
                ('before-second', 'continue', 'generation.failed'),
                ('changed-policy', 'rebuild', 'generation.failed'),
                ('normal', 'fresh', 'generation.finished')]:
            await runtime.close()
            runtime = case.manager(mode)
            counts.append(await case.message(runtime, input_id, expected))
        # The earlier message 'rebuild' buys nothing more; a new message goes on.
        assert counts == [7, 1, 0, 11]
        spent = {}
        for row in case.journal()['attempts'].values():
            for call in row['calls']:
                for attempt in call['attempts']:
                    spent[attempt['inputId']] = spent.get(attempt['inputId'], 0) + 1
        assert spent == {'rebuild': 7, 'continue': 1, 'fresh': 11}
        assert 'uncounted_rebuild_changed' in json.dumps([
            payload for kind, payload in case.events if kind == 'runtime.error'])
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_saved_work_with_unreadable_admissions_refuses_spending(tmp_path, monkeypatch):
    """Accounting that cannot be read is never permission to spend again."""
    require_journal_context()
    case = lifecycle(tmp_path, monkeypatch, {'switch', 'rebuild', 'continue', 'fresh', 'previous'})
    runtime = case.manager('normal')
    try:
        await runtime.start(case.session, case.emit)
        case.session['pendingModelSelection'] = copy.deepcopy(B)
        await case.message(runtime, 'switch', 'generation.failed')
        counts = []
        for mode, input_id in [('limit', 'rebuild'), ('before-second', 'continue')]:
            await runtime.close()
            runtime = case.manager(mode)
            counts.append(await case.message(runtime, input_id, 'generation.failed'))
        await runtime.close()
        path = tmp_path / 'native' / 'context-recovery.json'
        journal = json.loads(path.read_text())
        aside = [row for row in journal['attempts'].values() if row.get('setAside')]
        assert len(aside) == 1 and 'rebuild' in aside[0]['admissions']
        aside[0]['admissions'] = None  # Damaged by hand; no product path writes this.
        path.write_text(json.dumps(journal))
        # Neither the earlier message nor a new one buys a call on this model.
        for mode, input_id in [('changed-policy', 'rebuild'), ('normal', 'fresh')]:
            runtime = case.manager(mode)
            counts.append(await case.message(runtime, input_id, 'generation.failed'))
            await runtime.close()
        assert counts == [7, 1, 0, 0]
        assert 'uncounted_rebuild_changed' in json.dumps([
            payload for kind, payload in case.events if kind == 'runtime.error'])
        # The previous model and connection still work, with no summary call.
        runtime = case.manager('normal')
        case.session['pendingModelSelection'] = copy.deepcopy(A)
        assert await case.message(runtime, 'previous', 'generation.finished') == 0
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_connection_with_an_exact_counter_works_after_an_uncounted_rebuild(tmp_path, monkeypatch):
    """Saved work for another model is set aside. It never fences the chat."""
    require_journal_context()
    case = lifecycle(tmp_path, monkeypatch, {'switch', 'rebuild', 'exact-1', 'exact-2', 'back'})
    other = {**B, 'model': 'gpt-6.1-other'}
    runtime = case.manager('normal')
    try:
        await runtime.start(case.session, case.emit)
        case.session['pendingModelSelection'] = copy.deepcopy(B)
        await case.message(runtime, 'switch', 'generation.failed')
        await runtime.close()
        runtime = case.manager('normal')
        assert await case.message(runtime, 'rebuild', 'generation.finished') == 12
        for input_id in ('exact-1', 'exact-2'):
            await runtime.close()
            runtime = case.manager('exact')
            if input_id == 'exact-1':
                case.session['pendingModelSelection'] = copy.deepcopy(other)
            assert await case.message(runtime, input_id, 'generation.finished') == 0
        rows = list(case.journal()['attempts'].values())
        assert [bool(row.get('setAside')) for row in rows if 'uncountedVersion' in row] == [True]
        await runtime.close()
        runtime = case.manager('normal')
        case.session['pendingModelSelection'] = copy.deepcopy(B)
        checkpoint = tmp_path / 'native' / 'context-checkpoint.json'
        saved_note = checkpoint.read_bytes()
        # The completed readable note from the intervening model now travels
        # on this fresh Send; it does not repeat the twelve-call rebuild.
        assert await case.message(runtime, 'back', 'generation.finished') == 0
        # This API adapter has no provider_response_completed witness. A
        # usable reply alone must not replace the existing checkpoint.
        assert checkpoint.read_bytes() == saved_note
    finally:
        await runtime.close()
