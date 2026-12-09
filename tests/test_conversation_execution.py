"""Public execution actions use real service receipts and private pause evidence."""
import asyncio
import copy
import json
import sqlite3
import time

import pytest

from amplifier_web import execution_suspension as saved
from amplifier_web.collaboration import BINDING, PRINCIPAL
from amplifier_web.execution import ensure_turn
from amplifier_web.runtime import RuntimeManager
from amplifier_web.service import AppError, AppService
from test_service import Runtime


class ExecutionRuntime(Runtime):
    """Controlled transport; native status still reads the real private owner."""
    def __init__(self, home):
        super().__init__()
        self.manager = RuntimeManager()
        self.manager.home = home
        self.workers = self.manager.workers
        self.app = None
        self.controls = []
        self.snapshots = []
        self.confirm = True
        self.lose_ack = False
        self.before_control = None
        self.after_control = None
        self.before_start = None

    def execution_status(self, session):
        return self.manager.execution_status(session)

    def record(self, session, state, epoch):
        identity = session.get('runtimeSessionId') or session['id']
        old = saved.read(self.app.data_dir, identity)
        if old and saved.between_turns(old.get('envelope')):
            saved.save(self.app.data_dir, identity, {**old, 'state': state,
                'revision': old['revision'] + 1,
                'resumeAfterHandoff': False if state == 'claimed' else old['resumeAfterHandoff']}, lambda: None)
            return
        frame = {'id': 'original-native-frame'}
        saved.save(self.app.data_dir, identity, {
            'version': 1, 'sessionId': identity, 'state': state, 'epoch': epoch,
            'revision': old['revision'] + 1 if old else 1,
            'interruptionRevision': session.get('interruptionRevision', 0),
            'runtime': {'kind': 'fixture', 'source': 'exact-original-runtime'},
            'frame': frame, 'resumeAfterHandoff': False, 'children': [],
            'envelope': {'session_id': identity, 'epoch': epoch,
                'generation': {'id': 'generation'}, 'turn': {'continuation': frame}},
        }, lambda: None)

    async def event(self, kind, epoch):
        session = self.app._session()
        record = saved.read(self.app.data_dir, session.get('runtimeSessionId') or session['id'])
        await self.app.on_runtime_event('runtime.suspension', {
            'sessionId': session['id'], 'event': kind, 'epoch': epoch,
            'generation_id': saved.generation_id(record),
            'interruptionRevision': session.get('interruptionRevision', 0),
            'runtimeOwnerId': self.workers[session['id']]['runtimeOwnerId']})

    async def control(self, sid, operation, arguments, *, guard):
        assert not self.app.lock.locked()
        # A different connection must see admission before any transport write.
        with sqlite3.connect(self.app.db.execute('PRAGMA database_list').fetchone()[2]) as db:
            admitted = [json.loads(row[0]) for row in db.execute('SELECT receipt FROM commands')]
        assert any(row.get('result', {}).get('epoch') == arguments['epoch'] for row in admitted)
        if self.before_control:
            await self.before_control()
        guard()
        self.controls.append((sid, operation, dict(arguments)))
        session, epoch = self.app._session(sid), arguments['epoch']
        if operation == 'execution.pause':
            self.record(session, 'requested', epoch)
            await self.event('session.pause_requested', epoch)
            if self.confirm:
                self.record(session, 'paused', epoch)
                await self.event('session.suspended', epoch)
        elif self.confirm:
            self.record(session, 'claimed', epoch)
            between = saved.between_turns(saved.read(self.app.data_dir,
                session.get('runtimeSessionId') or session['id']).get('envelope'))
            # Between turns the native owner claims before restoring its jobs;
            # the loop's informational resuming event follows that confirmation.
            for event in (('session.execution_resumed', 'session.resuming') if between else
                          ('session.resuming', 'session.execution_resumed')):
                await self.event(event, epoch)
        if self.after_control:
            await self.after_control(operation)
        if self.lose_ack:
            raise TimeoutError('Acknowledgement was lost')
        return {'requested': operation.removeprefix('execution.')}

    async def start(self, session, emit, *, guard, preserve_configuration):
        assert not self.app.lock.locked() and preserve_configuration is True
        guard()
        if self.before_start:
            await self.before_start()
        guard()
        self.started.append(session['id'])
        self.snapshots.append(copy.deepcopy(session))
        self.workers[session['id']] = {'runtimeOwnerId': 'restored-owner'}
        record = saved.read(self.app.data_dir, session.get('runtimeSessionId') or session['id'])
        if record and saved.between_turns(record.get('envelope')):
            await self.event('session.suspended', record['epoch'])
        guard()


@pytest.fixture
async def active(tmp_path):
    runtime = ExecutionRuntime(tmp_path / 'app')
    app = runtime.app = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    session.update(status='working', executionSuspensionSupported=True)
    ensure_turn(session, 'original', 'Original task')
    runtime.workers[session['id']] = {'runtimeOwnerId': 'owner'}
    await app.on_runtime_event('runtime.generation', {'sessionId': session['id'],
        'rootSessionId': session['id'], 'runtimeOwnerId': 'owner', 'observedAt': time.time(),
        'event': 'generation.started', 'generation_id': 'generation', 'initial_input_id': 'original'})
    yield app, runtime, session
    await app.close()


async def pause(app, identity='pause', **options):
    args = {'sessionId': app._session()['id'], 'generationId': 'generation', 'interruptionRevision': 0}
    args.update(options.pop('args', {}))
    return await app.dispatch('conversation.pause', args, command_id=identity, include_state=False, **options)


async def resume(app, epoch, identity='resume', **options):
    args = {'sessionId': app._session()['id'], 'epoch': epoch, 'interruptionRevision': 0}
    args.update(options.pop('args', {}))
    return await app.dispatch('conversation.resume', args, command_id=identity, include_state=False, **options)


async def between_pause(active, *, settled_parent=False):
    """A completed parent with its original delegated job paused for maintenance."""
    app, runtime, session = active
    sid, epoch = session['id'], 'original-maintenance-epoch'
    await app.on_runtime_event('runtime.generation', {
        'sessionId': sid, 'rootSessionId': sid, 'runtimeOwnerId': 'owner',
        'event': 'generation.finished', 'generation_id': 'generation',
        'input_ids': ['original'], 'disposition': 'manager_turn_finished',
        'active_job_ids': ['original-job'], 'observedAt': time.time()})
    if settled_parent:
        await app.on_runtime_event('runtime.status', {
            'sessionId': sid, 'runtimeOwnerId': 'owner', 'event': 'session.idle', 'status': 'idle'})
    assert session['collaborationGeneration']['terminal'] is True
    child = {'sessionId': 'original-child', 'workspace': session['workspace'],
             'delegation': {'parent_session_id': sid, 'child_session_id': 'original-child',
                            'tool_call_id': 'original-call'}}
    record = {'version': 1, 'sessionId': sid, 'epoch': epoch, 'revision': 4,
        'state': 'paused', 'interruptionRevision': 0, 'resumeAfterHandoff': True,
        'runtime': {'kind': 'fixture', 'source': 'exact-original-runtime'}, 'children': [child],
        'envelope': {'version': 1, 'engine': 'loop-live', 'session_id': sid, 'epoch': epoch,
                     'generation': None, 'turn': None,
                     'boundary': {'history': 'a' * 64, 'configuration': 'b' * 64},
                     'jobs': [{'job_id': 'original-job', 'call_id': 'original-call'}]}}
    saved.save(app.data_dir, sid, record, lambda: None)
    await runtime.event('session.pause_requested', epoch)
    await runtime.event('session.suspended', epoch)
    app.state.setdefault('updates', {})['drain'] = {
        'phase': 'released', 'attemptId': 'original-update', 'result': 'installed',
        'workers': {sid: {'epoch': epoch, 'resumeRequested': True,
                          'resumeResult': {'state': 'unconfirmed'}}}}
    session.update(configurationPending=True, nextMessageRevision=9,
                   pendingModelSelection={'instance': 'future', 'model': 'future-model'})
    return record


@pytest.mark.parametrize('cold', [False, True])
@pytest.mark.parametrize('settled_parent', [False, True])
async def test_resume_retained_between_turn_work_without_reopening_parent(active, monkeypatch, cold, settled_parent):
    app, runtime, session = active
    record = await between_pause(active, settled_parent=settled_parent)
    preserved = copy.deepcopy({key: session[key] for key in
        ('execution', 'messages', 'collaborationGeneration', 'pendingModelSelection',
         'configurationPending', 'nextMessageRevision')})
    drain = copy.deepcopy(app.state['updates']['drain'])
    monkeypatch.setattr(app, '_admit_session', lambda *a: pytest.fail('No new input admission'))
    if cold:
        runtime.workers.clear()
    receipt = await resume(app, record['epoch'])
    assert receipt['result']['completed'] and receipt['result']['state'] == 'working'
    assert receipt['result']['generationId'] is None
    assert receipt['result']['boundaryKind'] == 'between-turns'
    assert {key: session[key] for key in preserved} == preserved
    assert app.state['updates']['drain'] == drain
    assert session['status'] == 'working'
    claimed = saved.read(app.data_dir, session['id'])
    assert claimed == {**record, 'state': 'claimed', 'revision': record['revision'] + 1,
                       'resumeAfterHandoff': False}
    duplicate = await resume(app, record['epoch'])
    assert duplicate['duplicate'] and duplicate['result'] == receipt['result']
    assert len(runtime.controls) == 1 and not runtime.sent
    assert runtime.started == ([session['id']] if cold else [])


@pytest.mark.parametrize('change', ['empty', 'epoch', 'claimed', 'cancelled', 'completed', 'stop',
    'active-parent', 'owner', 'no-release', 'manual', 'unreadable'])
async def test_between_turn_resume_requires_original_planned_pause(active, monkeypatch, change):
    app, runtime, session = active
    record = await between_pause(active)
    epoch = record['epoch']
    if change == 'empty':
        record['children'], record['envelope']['jobs'] = [], []
    elif change == 'epoch':
        epoch = 'other-epoch'
    elif change in {'claimed', 'cancelled', 'completed'}:
        record['state'] = change
    elif change == 'stop':
        session['interruptionRevision'] += 1
    elif change == 'active-parent':
        ensure_turn(session, 'new-parent', 'New input')
    elif change == 'owner':
        runtime.workers[session['id']]['runtimeOwnerId'] = 'other-owner'
    elif change == 'no-release':
        runtime.workers.clear()
        status = runtime.execution_status(session)
        monkeypatch.setattr(runtime, 'execution_status', lambda session: {**status, 'released': False})
    elif change == 'manual':
        record['resumeAfterHandoff'] = False
    else:
        monkeypatch.setattr(runtime, 'execution_status', lambda session: (_ for _ in ()).throw(ValueError('unreadable')))
    saved.save(app.data_dir, session['id'], record, lambda: None)
    with pytest.raises(AppError):
        await resume(app, epoch)
    assert not runtime.controls and not runtime.started and not runtime.sent
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', ('resume',)).fetchone() is None


@pytest.mark.parametrize('change', ['runtime-binding', 'history', 'child', 'revision', 'plan',
    'stop', 'worker', 'placement', 'parent'])
async def test_between_turn_resume_rechecks_native_boundary_at_dispatch(active, monkeypatch, change):
    app, runtime, session = active
    record = await between_pause(active)

    async def alter():
        if change == 'runtime-binding':
            record['runtime']['source'] = 'another-runtime'
        elif change == 'history':
            record['envelope']['boundary']['history'] = 'c' * 64
        elif change == 'child':
            record['children'][0]['workspace'] += '-different'
        elif change == 'revision':
            record['revision'] += 1
        elif change == 'plan':
            record['resumeAfterHandoff'] = False
        elif change == 'stop':
            session['interruptionRevision'] += 1
        elif change == 'worker':
            runtime.workers[session['id']] = {'runtimeOwnerId': 'another-owner'}
        elif change == 'placement':
            monkeypatch.setattr(app.portability, 'write_context', lambda sid: 'another-placement')
        else:
            ensure_turn(session, 'replacement', 'Different turn')
        saved.save(app.data_dir, session['id'], record, lambda: None)

    runtime.before_control = alter
    result = await resume(app, record['epoch'])
    assert result['result']['state'] == 'superseded'
    assert not runtime.controls and not runtime.started and not runtime.sent
    duplicate = await resume(app, record['epoch'])
    assert duplicate['duplicate'] and not runtime.controls


@pytest.mark.parametrize('lost_ack', [False, True])
async def test_between_turn_resume_observes_claim_not_ack_and_never_replays(active, lost_ack):
    app, runtime, session = active
    record = await between_pause(active)
    parent = copy.deepcopy(session['execution'])
    runtime.confirm, runtime.lose_ack = False, lost_ack
    receipt = await resume(app, record['epoch'])
    assert receipt['result']['completed'] is False and session['status'] == 'paused'
    observed = await resume(app, record['epoch'])
    assert observed['duplicate'] and observed['result']['completed'] is False
    assert len(runtime.controls) == 1
    runtime.record(session, 'claimed', record['epoch'])
    await runtime.event('session.resuming', record['epoch'])
    await runtime.event('session.execution_resumed', record['epoch'])
    proved = await resume(app, record['epoch'])
    assert proved['duplicate'] and proved['result']['completed']
    assert len(runtime.controls) == 1 and not runtime.sent
    assert session['execution'] == parent


async def test_between_turn_lost_resume_survives_host_restart_without_replay(active, tmp_path):
    app, runtime, session = active
    record = await between_pause(active)
    runtime.confirm, runtime.lose_ack = False, True
    assert not (await resume(app, record['epoch']))['result']['completed']
    await app.close()
    transport = ExecutionRuntime(tmp_path / 'app')
    restored = transport.app = AppService(tmp_path / 'app', transport, workspace=tmp_path)
    try:
        receipt = await resume(restored, record['epoch'])
        assert receipt['duplicate'] and not receipt['result']['completed']
        assert saved.read(app.data_dir, session['id']) == record
        assert not transport.controls and not transport.started and not transport.sent
    finally:
        await restored.close()


@pytest.mark.parametrize('change', ['revision', 'history', 'runtime'])
async def test_between_turn_resume_does_not_bless_changed_claim(active, change):
    app, runtime, session = active
    record = await between_pause(active)

    async def alter(operation):
        current = saved.read(app.data_dir, session['id'])
        if change == 'revision':
            current['revision'] += 1
        elif change == 'history':
            current['envelope']['boundary']['history'] = 'c' * 64
        else:
            current['runtime']['source'] = 'replacement-runtime'
        saved.save(app.data_dir, session['id'], current, lambda: None)

    runtime.after_control = alter
    receipt = await resume(app, record['epoch'])
    assert not receipt['result']['completed']
    duplicate = await resume(app, record['epoch'])
    assert duplicate['duplicate'] and not duplicate['result']['completed']
    assert len(runtime.controls) == 1 and not runtime.sent


async def test_pause_resume_keeps_original_turn_and_settings_without_global_cas(active, monkeypatch):
    app, runtime, session = active
    session.update(configurationPending=True, nextMessageRevision=9,
                   pendingModelSelection={'instance': 'future', 'model': 'future-model'})
    original = copy.deepcopy(session['execution'])
    monkeypatch.setattr(app, '_admit_session', lambda *a: pytest.fail('No history admission'))
    result = await pause(app, expected_revision=app.state['revision'] - 100)
    assert result['result']['state'] == 'paused' and result['result']['completed']
    assert session['status'] == 'paused'
    resumed = await resume(app, result['result']['epoch'], expected_revision=0)
    assert resumed['result']['state'] == 'working' and resumed['result']['completed']
    assert session['execution'] == original
    assert session['status'] == 'working' and session['configurationPending']
    assert session['nextMessageRevision'] == 9 and session['pendingModelSelection']['model'] == 'future-model'
    assert not runtime.sent and not runtime.started and not session['messages']
    second = await pause(app, 'pause-again')
    assert second['result']['completed'] and second['result']['epoch'] != result['result']['epoch']
    old = await pause(app)
    assert old['duplicate'] and old['result'] == result['result'] and len(runtime.controls) == 3


async def test_command_identity_conflict_refuses_without_second_effect(active):
    app, runtime, _ = active
    receipt = await pause(app)
    duplicate = await pause(app)
    assert duplicate['duplicate'] and duplicate['result'] == receipt['result']
    with pytest.raises(AppError, match='different contents'):
        await pause(app, args={'generationId': 'another-generation'})
    assert len(runtime.controls) == 1


async def test_late_paused_event_settles_receipt_without_repeating_transport(active):
    app, runtime, session = active
    runtime.confirm, runtime.lose_ack = False, True
    receipt = await pause(app)
    epoch = receipt['result']['epoch']
    assert not receipt['result']['completed'] and session['status'] == 'pausing'
    runtime.record(session, 'paused', epoch)
    await runtime.event('session.suspended', epoch)
    observed = await pause(app)
    assert observed['result']['completed'] and observed['result']['state'] == 'paused'
    assert len(runtime.controls) == 1


async def test_resume_acknowledgement_does_not_claim_working(active):
    app, runtime, session = active
    epoch = (await pause(app))['result']['epoch']
    runtime.confirm = False
    receipt = await resume(app, epoch)
    assert receipt['result']['state'] == 'resuming' and not receipt['result']['completed']
    assert session['status'] == 'paused'
    runtime.record(session, 'claimed', epoch)
    await runtime.event('session.resuming', epoch)
    await runtime.event('session.execution_resumed', epoch)
    observed = await resume(app, epoch)
    assert observed['result']['completed'] and session['status'] == 'working'
    assert len(runtime.controls) == 2


@pytest.mark.parametrize('lost_action', ['pause', 'resume'])
async def test_confirmed_native_event_survives_lost_ack(active, lost_action):
    app, runtime, _ = active
    if lost_action == 'pause':
        runtime.lose_ack = True
        receipt = await pause(app)
    else:
        epoch = (await pause(app))['result']['epoch']
        runtime.lose_ack = True
        receipt = await resume(app, epoch)
    assert receipt['result']['completed']
    before = len(runtime.controls)
    duplicate = await (pause(app) if lost_action == 'pause' else resume(app, epoch))
    assert duplicate['duplicate'] and duplicate['result'] == receipt['result']
    assert len(runtime.controls) == before


@pytest.mark.parametrize('change', ['stop', 'generation', 'worker', 'owner', 'runtime', 'workspace',
                                  'directory', 'execution_revision', 'identity', 'placement', 'admission'])
async def test_final_runtime_admission_fences_changed_execution(active, monkeypatch, change):
    app, runtime, session = active
    admitted = True

    def admission():
        if not admitted:
            raise AppError('Original caller no longer admitted', 409)

    async def alter():
        nonlocal admitted
        if change == 'stop':
            await app.dispatch('conversation.stop', {'sessionId': session['id']}, include_state=False)
        elif change == 'generation':
            session['collaborationGeneration']['id'] = 'replacement'
        elif change == 'worker':
            runtime.workers[session['id']] = {'runtimeOwnerId': 'replacement'}
        elif change == 'owner':
            runtime.workers[session['id']]['runtimeOwnerId'] = 'replacement'
            session['execution']['turns'][0]['runtimeOwnerId'] = 'replacement'
        elif change == 'runtime':
            app.runtime = Runtime()
        elif change == 'workspace':
            session['workspace'] += '-moved'
        elif change == 'directory':
            session['workingDirectory'] = session['workspace'] + '-moved'
        elif change == 'execution_revision':
            session['executionRevision'] = session.get('executionRevision', 0) + 1
        elif change == 'identity':
            session['runtimeSessionId'] = 'moved-native-session'
        elif change == 'placement':
            monkeypatch.setattr(app.portability, 'write_context', lambda sid: 'changed-transfer')
        else:
            admitted = False

    runtime.before_control = alter
    receipt = await pause(app, admission_check=admission)
    assert receipt['accepted'] and receipt['result']['state'] == 'superseded'
    assert not runtime.controls and not runtime.sent and not runtime.started
    duplicate = await pause(app)
    assert duplicate['duplicate'] and not runtime.controls


@pytest.mark.parametrize('value', [False, None, 'true'])
async def test_pause_requires_live_exact_capability(active, value):
    app, runtime, session = active
    session['executionSuspensionSupported'] = value
    with pytest.raises(AppError, match='offer Pause'):
        await pause(app)
    assert not runtime.controls
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', ('pause',)).fetchone() is None


@pytest.mark.parametrize('change', ['epoch', 'generation', 'stop', 'marker', 'native', 'unreadable', 'writer'])
async def test_resume_requires_exact_proved_pause(active, monkeypatch, change):
    app, runtime, session = active
    epoch = (await pause(app))['result']['epoch']
    if change == 'epoch':
        epoch = 'wrong'
    elif change == 'generation':
        record = saved.read(app.data_dir, session['id'])
        record['envelope']['generation']['id'] = 'wrong-generation'
        saved.save(app.data_dir, session['id'], record, lambda: None)
    elif change == 'stop':
        session['interruptionRevision'] = 1
    elif change == 'marker':
        session['executionSuspension']['state'] = 'pausing'
    elif change == 'native':
        runtime.record(session, 'claimed', epoch)
    elif change == 'unreadable':
        monkeypatch.setattr(runtime, 'execution_status', lambda session: (_ for _ in ()).throw(ValueError('unreadable')))
    else:
        runtime.workers.clear()
        status = runtime.execution_status(session)
        monkeypatch.setattr(runtime, 'execution_status', lambda session: {**status, 'released': False})
    with pytest.raises(AppError):
        await resume(app, epoch)
    assert len(runtime.controls) == 1 and not runtime.started


@pytest.mark.parametrize('dormant', [False, True])
async def test_restart_observes_lost_pause_then_cold_resume_preserves_original(active, tmp_path, dormant):
    app, runtime, session = active
    runtime.confirm, runtime.lose_ack = False, True
    receipt = await pause(app)
    epoch, sid = receipt['result']['epoch'], session['id']
    runtime.record(session, 'paused', epoch)  # Saved native confirmation outlives its lost host event.
    await app.close()
    transport = ExecutionRuntime(tmp_path / 'app')
    restored = transport.app = AppService(tmp_path / 'app', transport, workspace=tmp_path)
    try:
        if dormant:
            restored._state['sessions'][:] = [row for row in restored._state['sessions'] if row['id'] != sid]
            restored._session_projection_refs.pop(sid, None)
        current = restored._session(sid)
        assert current['status'] == 'paused' and current['executionSuspensionSupported'] is False
        observed = await pause(restored)
        assert observed['duplicate'] and observed['result']['completed'], (observed,
            current.get('collaborationGeneration'), current.get('executionSuspension'), current['execution'])
        assert not transport.started and not transport.controls
        resumed = await resume(restored, epoch)
        assert resumed['result']['completed'] and current['status'] == 'working'
        assert transport.started == [sid] and len(transport.controls) == 1
        original = transport.snapshots[0]
        assert original['execution']['currentTurnId'] == 'original'
        assert original['execution']['turns'][0]['generationId'] == 'generation'
        assert current['execution']['turns'][0]['runtimeOwnerId'] == 'restored-owner'
        assert not transport.sent and not current['messages']
    finally:
        await restored.close()


async def test_restart_never_replays_an_unconfirmed_resume(active, tmp_path):
    app, runtime, session = active
    epoch = (await pause(app))['result']['epoch']
    runtime.confirm, runtime.lose_ack = False, True
    original = await resume(app, epoch)
    assert not original['result']['completed']
    await app.close()
    transport = ExecutionRuntime(tmp_path / 'app')
    restored = transport.app = AppService(tmp_path / 'app', transport, workspace=tmp_path)
    try:
        receipt = await resume(restored, epoch)
        assert receipt['duplicate'] and not receipt['result']['completed']
        assert restored._session(session['id'])['status'] == 'paused'
        assert not transport.started and not transport.controls and not transport.sent
    finally:
        await restored.close()


async def test_concurrent_duplicate_observes_admission_without_second_control(active):
    app, runtime, _ = active
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold():
        entered.set()
        await release.wait()

    runtime.before_control = hold
    first = asyncio.create_task(pause(app))
    await asyncio.wait_for(entered.wait(), 3)
    try:
        second = await pause(app)
        assert second['duplicate'] and second['result']['state'] == 'unknown'
        assert not runtime.controls
    finally:
        release.set()
    result = await first
    assert result['result']['completed'] and len(runtime.controls) == 1


@pytest.mark.parametrize('delayed_action', ['pause', 'resume'])
async def test_late_ack_cannot_erase_completion_already_observed(active, delayed_action):
    app, runtime, _ = active
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(operation):
        if operation == 'execution.' + delayed_action:
            entered.set()
            await release.wait()

    if delayed_action == 'resume':
        epoch = (await pause(app))['result']['epoch']
    runtime.after_control = hold
    first = asyncio.create_task(pause(app) if delayed_action == 'pause' else resume(app, epoch))
    await asyncio.wait_for(entered.wait(), 3)
    try:
        observed = await (pause(app) if delayed_action == 'pause' else resume(app, epoch))
        assert observed['result']['completed']
        if delayed_action == 'pause':
            await resume(app, observed['result']['epoch'])
        else:
            await pause(app, 'another-pause')
    finally:
        release.set()
    completed = await first
    assert completed['result'] == observed['result']


@pytest.mark.parametrize('change', ['worker', 'owner', 'epoch'])
async def test_resume_uses_original_worker_and_epoch_at_runtime_admission(active, change):
    app, runtime, session = active
    epoch = (await pause(app))['result']['epoch']

    async def alter():
        if change == 'worker':
            runtime.workers[session['id']] = {'runtimeOwnerId': 'replacement'}
        elif change == 'owner':
            runtime.workers[session['id']]['runtimeOwnerId'] = 'replacement'
        else:
            session['executionSuspension']['epoch'] = 'replacement'

    runtime.before_control = alter
    receipt = await resume(app, epoch)
    assert receipt['result']['state'] == 'superseded' and not receipt['result']['completed']
    assert len(runtime.controls) == 1 and not runtime.started


async def test_agent_cannot_pause_a_peer(active):
    app, runtime, session = active
    await app.dispatch('session.create', {})
    caller = app._session()['id']
    token, binding = PRINCIPAL.set(caller), BINDING.set({'_generationId': 'generation'})
    try:
        with pytest.raises(AppError, match='peer mutation'):
            await pause(app, origin='agent', caller_session_id=caller, args={'sessionId': session['id']})
        assert not runtime.controls
    finally:
        PRINCIPAL.reset(token)
        BINDING.reset(binding)


@pytest.mark.parametrize('change', ['stop', 'workspace', 'generation'])
async def test_cold_resume_rechecks_original_boundary_during_start(active, change):
    app, runtime, session = active
    epoch = (await pause(app))['result']['epoch']
    runtime.workers.clear()

    async def alter():
        if change == 'stop':
            session['interruptionRevision'] = 1
        elif change == 'workspace':
            session['workspace'] += '-moved'
        else:
            session['collaborationGeneration']['id'] = 'replacement'

    runtime.before_start = alter
    receipt = await resume(app, epoch)
    assert receipt['result']['state'] == 'superseded'
    assert not runtime.started and len(runtime.controls) == 1


async def test_cancelled_admitted_call_is_observed_never_replayed(active):
    app, runtime, _ = active
    entered, wait = asyncio.Event(), asyncio.Event()

    async def hold():
        entered.set()
        await wait.wait()

    runtime.before_control = hold
    task = asyncio.create_task(pause(app))
    await asyncio.wait_for(entered.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    duplicate = await pause(app)
    assert duplicate['duplicate'] and duplicate['result']['state'] == 'unknown'
    assert not runtime.controls


@pytest.mark.parametrize('principal', ['self', 'child', 'missing'])
async def test_agent_uses_same_public_owner_and_bound_root(active, principal):
    app, runtime, session = active
    token = PRINCIPAL.set(session['id'] if principal == 'self' else 'child' if principal == 'child' else None)
    binding = BINDING.set({'_generationId': 'generation', '_runtimeSessionId': session['id']})
    try:
        if principal == 'self':
            receipt = await pause(app, origin='agent', caller_session_id=session['id'])
            assert receipt['result']['completed'] and len(runtime.controls) == 1
        else:
            with pytest.raises(AppError):
                await pause(app, origin='agent', caller_session_id=session['id'])
            assert not runtime.controls
    finally:
        PRINCIPAL.reset(token)
        BINDING.reset(binding)


@pytest.mark.parametrize('operation', ['execution.pause', 'execution.resume', 'execution.release', 'execution.status'])
async def test_private_execution_transport_is_not_a_public_bypass(active, operation):
    app, runtime, session = active
    with pytest.raises(AppError, match='private'):
        await app.dispatch('runtime.control', {'sessionId': session['id'], 'operation': operation,
                                             'args': {'epoch': 'injected'}})
    assert not runtime.controls and not runtime.started


async def test_public_actions_use_actual_native_process_and_resume_original_turn(tmp_path, monkeypatch):
    """Join the public receipt path to the existing real native-process fixture."""
    import os
    import sys
    from pathlib import Path
    import test_execution_suspension as native

    monkeypatch.setenv('PYTHONPATH', str(Path(native.__file__).resolve().parents[1])
                      + os.pathsep + os.environ.get('PYTHONPATH', ''))

    generation = 'a' * 32
    directory = tmp_path / 'updates/releases' / generation
    directory.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (directory / name).write_text('{}')
    (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
    binding = saved.runtime_binding(tmp_path, generation, generation)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()

    def manager():
        runtime = RuntimeManager(command=[sys.executable, '-B', '-u', native.__file__, '--worker', str(tmp_path)],
                                 startup_timeout=5)
        runtime.home = tmp_path
        return runtime

    async def until(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    runtime = manager()
    app = AppService(tmp_path, runtime, workspace=workspace)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        sid = session['id']
        session['runtimeSessionId'] = 'original-native-session'
        await runtime.start(session, app.on_runtime_event)
        row = runtime.workers[sid]
        row['execution_runtime'] = binding
        await until(lambda: session.get('executionSuspensionSupported') is True)
        ensure_turn(session, 'original-input', 'Original task')
        await runtime._request(sid, 'send', text='original request', input_id='original-input')
        await runtime.control(sid, 'fixture.request')
        await until(lambda: (session.get('collaborationGeneration') or {}).get('id'))
        assert session['execution']['turns'][0].get('runtimeOwnerId'), json.dumps([
            session.get('messageAnnotations'), session.get('collaborationGeneration'), session.get('generations')])
        args = {'sessionId': sid, 'generationId': session['collaborationGeneration']['id'], 'interruptionRevision': 0}
        receipt = await app.dispatch('conversation.pause', args, command_id='public-pause', include_state=False)
        epoch = receipt['result']['epoch']
        await runtime.control(sid, 'fixture.reply')
        await until(lambda: session['status'] == 'paused')
        receipt = await app.dispatch('conversation.pause', args, command_id='public-pause', include_state=False)
        assert receipt['result']['completed']
        # Ordinary host shutdown must release this confirmed Pause itself; no
        # caller invokes the private maintenance handoff before closing.
        first_pid = row['process'].pid
        await app.close()
        assert row['process'].returncode == 0 and not runtime.workers
        assert saved.read(tmp_path, 'original-native-session')['state'] == 'paused'
        assert json.loads((tmp_path / 'effects.json').read_text()) == []
        runtime = manager()
        app = AppService(tmp_path, runtime, workspace=workspace)
        session = app._session(sid)
        assert session['status'] == 'paused'
        args = {'sessionId': sid, 'epoch': epoch, 'interruptionRevision': 0}
        resumed = await app.dispatch('conversation.resume', args, command_id='public-resume', include_state=False)
        assert resumed['accepted'] and resumed['result']['state'] != 'superseded'
        assert runtime.workers[sid]['process'].pid != first_pid
        await runtime.control(sid, 'fixture.request')
        await until(lambda: session['status'] == 'working')
        observed = await app.dispatch('conversation.resume', args, command_id='public-resume', include_state=False)
        assert observed['result']['completed']
        assert session['execution']['currentTurnId'] == 'original-input'
        assert [row['id'] for row in session['execution']['turns']] == ['original-input']
        await runtime.control(sid, 'fixture.reply', {'text': 'finished'})
        await until(lambda: session['collaborationGeneration'].get('terminal'))
        await runtime.stop(sid)
        assert json.loads((tmp_path / 'effects.json').read_text()) == [{}]
    finally:
        await app.close()


async def test_public_resume_remounts_actual_between_turn_child_once(tmp_path, monkeypatch):
    """Use the maintenance pause, then recover through the existing public action."""
    import os
    import sys
    from pathlib import Path
    import test_execution_suspension as native

    monkeypatch.setenv('PYTHONPATH', str(Path(native.__file__).resolve().parents[1])
                      + os.pathsep + os.environ.get('PYTHONPATH', ''))
    generation = 'a' * 32
    directory = tmp_path / 'updates/releases' / generation
    directory.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (directory / name).write_text('{}')
    (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
    binding = saved.runtime_binding(tmp_path, generation, generation)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()

    def manager():
        runtime = RuntimeManager(command=[sys.executable, '-B', '-u', native.__file__, '--worker',
                                          str(tmp_path), '--between-turns'], startup_timeout=5)
        runtime.home = tmp_path
        return runtime

    async def until(predicate):
        async with asyncio.timeout(5):
            while True:
                try:
                    if predicate():
                        return
                except ValueError as error:
                    # The worker replaces the saved controls while this poll reads
                    # them, and the reader refuses a file that changes under it.
                    # That is no result yet: read again.
                    if 'changed while being' not in str(error):
                        raise
                await asyncio.sleep(.01)

    runtime = manager()
    app = AppService(tmp_path, runtime, workspace=workspace)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        sid = session['id']
        session['runtimeSessionId'] = 'original-native-session'
        await runtime.start(session, app.on_runtime_event)
        row = runtime.workers[sid]
        row['execution_runtime'] = binding
        ensure_turn(session, 'original-input', 'Original task')
        await runtime._request(sid, 'send', text='parent original request', input_id='original-input')
        await runtime.control(sid, 'fixture.request')
        await runtime.control(sid, 'fixture.reply', {'calls': [{
            'id': 'original-child-call', 'name': 'delegate', 'arguments': {'agent': 'worker',
            'instruction': 'child original request', 'context_depth': 'none', 'async': True}}]})
        await runtime.control(sid, 'fixture.request')
        await runtime.control(sid, 'fixture.child.request')
        await runtime.control(sid, 'fixture.reply', {'text': 'parent completed'})
        await until(lambda: session['collaborationGeneration'].get('terminal'))
        await runtime.control(sid, 'execution.pause', {'epoch': 'children', 'resumeAfterHandoff': True})
        await runtime.control(sid, 'fixture.child.reply')
        await until(lambda: session['status'] == 'paused')
        parent = copy.deepcopy(session['execution']['turns'][0])
        assert session['collaborationGeneration']['terminal'] is True
        app.state['updates']['drain'] = {'phase': 'released', 'attemptId': 'original-update',
            'workers': {sid: {'epoch': 'children', 'resumeRequested': True,
                              'resumeResult': {'state': 'unconfirmed'}}}}
        drain = copy.deepcopy(app.state['updates']['drain'])
        first_pid = row['process'].pid
        await app.close()
        assert row['process'].returncode == 0
        record = saved.read(tmp_path, 'original-native-session')
        assert saved.between_turns(record['envelope']) and record['resumeAfterHandoff']
        child_id = record['children'][0]['sessionId']
        runtime = manager()
        app = AppService(tmp_path, runtime, workspace=workspace)
        session = app._session(sid)
        args = {'sessionId': sid, 'epoch': 'children', 'interruptionRevision': 0}
        resumed = await app.dispatch('conversation.resume', args, command_id='resume-child', include_state=False)
        assert resumed['accepted'] and resumed['result']['state'] != 'superseded', resumed
        request = await runtime.control(sid, 'fixture.child.request')
        assert request['messages'].count('child original request') == 1
        await until(lambda: session['status'] == 'working')
        observed = await app.dispatch('conversation.resume', args, command_id='resume-child', include_state=False)
        assert observed['duplicate'] and observed['result']['completed'], observed
        assert session['executionSuspension']['state'] == 'working'
        assert session['execution']['turns'] == [parent]
        assert app.state['updates']['drain'] == drain
        assert saved.read(tmp_path, child_id)['state'] == 'claimed'
        assert runtime.workers[sid]['process'].pid != first_pid
        await runtime.control(sid, 'fixture.child.reply', {'text': 'child completed'})
        request = await runtime.control(sid, 'fixture.request')
        assert request['messages'].count('parent original request') == 1
        await runtime.control(sid, 'fixture.reply', {'text': 'report completed'})
        await until(lambda: saved.read(tmp_path, 'original-native-session')['state'] == 'completed')
        await runtime.stop(sid)
        assert json.loads((tmp_path / 'effects.json').read_text()) == [{}]
        assert saved.read(tmp_path, child_id)['state'] == 'completed'
    finally:
        await app.close()
