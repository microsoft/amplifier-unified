import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from amplifier_web.deployment import validate_server
from amplifier_web.runtime import RuntimeManager
from amplifier_web.runtime_worker import Worker

SCRIPT = r'''
import json,sys,time
from pathlib import Path
idle=True
for line in sys.stdin:
    data=json.loads(line); op=data['op']; result={}
    if op=='start':
        if data['session']['id'].startswith('slow'): time.sleep(.1)
        print(json.dumps({'type':'runtime.ready','report':{'session_id':data['session']['id']}}),flush=True)
        if sys.argv[2:] == ['defer-boot-events']:
            while not Path(sys.argv[1]).is_file(): time.sleep(.01)
            for event in ('session.ready', 'session.idle'):
                print(json.dumps({'type':event}),flush=True)
        continue
    if op=='stop': break
    if op=='send':
        if data.get('configuration_if_idle') and idle:
            # Like the real worker: an idle owner declines, so that the host prepares first.
            result={'accepted':False,'effect':'none','configurationRequired':True}
        else:
            idle=False;result={'accepted':True}
            print(json.dumps({'type':'input.delivered','input_id':data['input_id']}),flush=True)
    if op=='control':
        if data['operation']=='held':continue
        result={'ok':True}
    if op=='retire':
        time.sleep(.02)
        result={'retired':idle}
    print(json.dumps({'op':'reply','id':data['id'],'result':result}),flush=True)
    if op=='retire' and idle:
        print(json.dumps({'type':'session.closed'}),flush=True)
        if len(sys.argv)>1:
            while not Path(sys.argv[1]).exists(): time.sleep(.01)
        break
'''


@pytest.fixture
async def manager():
    events = []
    async def emit(kind, data): events.append((kind, data))
    manager = RuntimeManager(command=[sys.executable, '-c', SCRIPT])
    manager.retention.wake = lambda: None
    manager.retention.clock = lambda: manager.now
    manager.now = 0
    manager.events, manager.emit = events, emit
    yield manager
    await manager.close()


async def warm(manager, identity):
    await manager.prewarm({'id': identity, 'workspace': '/tmp'}, manager.emit)
    return manager.workers[identity]['process']


async def test_file_access_refresh_deadline_includes_transport_admission(
        manager, monkeypatch):
    import amplifier_web.runtime as runtime
    await warm(manager, 'refresh-deadline')
    row = manager.workers['refresh-deadline']
    row['configurationStamp'] = []
    row['sessionSettingsPath'] = '/tmp/settings.yaml'
    entered, never = asyncio.Event(), asyncio.Event()
    original = manager._write

    async def blocked(owner, data):
        if data['op'] == 'file_access.refresh':
            entered.set()
            await never.wait()
        await original(owner, data)

    monkeypatch.setattr(runtime, 'FILE_ACCESS_REFRESH_TIMEOUT', .05)
    monkeypatch.setattr(manager, '_write', blocked)
    assert not await asyncio.wait_for(
        manager.refresh_file_access('refresh-deadline', 'revision'), 1)
    assert entered.is_set()
    assert not manager._locks['refresh-deadline'].locked()


async def test_count_evicts_oldest_settled_worker_and_input_restarts_without_replay(manager):
    manager.retention.settings['max_warm_workers'] = 2
    first = await warm(manager, 'a')
    manager.now = 10
    await warm(manager, 'b')
    manager.now = 20
    await warm(manager, 'c')
    await manager.retention.sweep()
    assert first.returncode == 0
    assert set(manager.workers) == {'b', 'c'}
    assert ('runtime.warmth', {'sessionId': 'a', 'status': 'cold'}) in manager.events
    assert not any(kind == 'runtime.status' and data.get('status') == 'stopped' for kind, data in manager.events)
    # Models the race where preparation completed just before retirement.
    result = await manager._request('a', 'send', text='new input', input_id='one')
    assert result['accepted']
    assert manager.workers['a']['process'] is not first
    assert not [event for event in manager.events if event[0] == 'runtime.error']

async def test_retiring_warmed_worker_preserves_legacy_stop_after_late_native_idle(tmp_path, monkeypatch):
    from amplifier_web.service import AppService

    gate = tmp_path / 'release-boot-events'
    runtime = RuntimeManager(command=[sys.executable, '-c', SCRIPT, str(gate), 'defer-boot-events'])
    app = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    monkeypatch.setattr(runtime.retention, 'wake', lambda: None)
    observed_idle = asyncio.Event()
    original = app.on_runtime_event

    async def observe(kind, payload):
        await original(kind, payload)
        if payload.get('event') == 'session.idle':
            observed_idle.set()

    monkeypatch.setattr(app, 'on_runtime_event', observe)
    try:
        created = await app.dispatch('session.create', {'title': 'Saved Stop'})
        sid = created['result']['sessionId']
        session = app._session(sid)
        session['status'] = 'stopped'
        assert (await app.dispatch('session.warm', {'id': sid}))['accepted']
        await asyncio.gather(*list(app.tasks))
        await asyncio.gather(*list(app.warmup.pending.values()))
        process = runtime.workers[sid]['process']
        assert session['status'] == 'stopped' and process.returncode is None
        assert not observed_idle.is_set()
        gate.touch()
        await asyncio.wait_for(observed_idle.wait(), 3)
        assert session['status'] == 'stopped'

        runtime.retention.settings['max_warm_workers'] = 0
        await runtime.retention.sweep()
        assert process.returncode == 0 and sid not in runtime.workers
        assert session['preparation'] == {'status': 'cold'}
        assert session['status'] == 'stopped' and session['messages'] == []
    finally:
        gate.touch()
        await app.close()


@pytest.mark.parametrize('barrier', ['none', 'owner', 'guard', 'mcp', 'late-work'])
async def test_explicit_idle_retirement_keeps_exact_owner_and_final_worker_refusal(manager, barrier):
    process = await warm(manager, 'enrolled')
    row = manager.workers['enrolled']
    owner = row['runtimeOwnerId']
    manager.retention.protected = lambda sid: True  # Explicit boundary, not eviction.
    if barrier == 'mcp':
        manager._ephemeral_mcp['enrolled'] = ('attached', [])
    if barrier == 'late-work':
        await manager.send({'id': 'enrolled'}, 'one original input', 'once', manager.emit)
        row['idle'] = True  # Native final check must reject a stale host hint.
    result = await manager.retire_idle('enrolled', 'different' if barrier == 'owner' else owner,
                                      guard=lambda: barrier == 'guard')
    assert result is (barrier == 'none')
    if barrier == 'none':
        assert process.returncode == 0 and 'enrolled' not in manager.workers
    else:
        assert manager.workers['enrolled'] is row and process.returncode is None
        assert not row.get('closing')
    assert not any(kind == 'runtime.status' and data.get('status') == 'stopped'
                   for kind, data in manager.events)

@pytest.mark.parametrize('cancel_owner', ['conversation-stop', 'caller'])
async def test_explicit_idle_retirement_distinguishes_stop_from_caller_cancellation(manager, cancel_owner):
    from unittest.mock import AsyncMock
    process = await warm(manager, 'enrolled')
    row = manager.workers['enrolled']
    entered = asyncio.Event()
    async def held_request(*args, **kwargs):
        entered.set()
        await asyncio.Future()
    manager._request_unlocked = AsyncMock(side_effect=held_request)
    retirement = asyncio.create_task(manager.retire_idle('enrolled', row['runtimeOwnerId'],
                                                        guard=lambda: False))
    await asyncio.wait_for(entered.wait(), 1)
    if cancel_owner == 'conversation-stop':
        # RuntimeManager.stop cancels the competing retirement task, not the
        # updater preparation that is observing it.
        await manager.stop('enrolled')
        assert await asyncio.wait_for(retirement, 2) is False
        assert not retirement.cancelled() and process.returncode is not None
    else:
        retirement.cancel()
        with pytest.raises(asyncio.CancelledError):
            await retirement
        assert not row['retirement_task'].done()  # Reconciliation stays owned.
        await manager.stop('enrolled')


async def test_idle_deadline_and_navigation_do_not_extend_retention(manager):
    first = await warm(manager, 'a')
    manager.now = 12 * 3600 - 1
    await manager.prewarm({'id': 'a'}, manager.emit)
    await manager.retention.sweep()
    assert first.returncode is None
    assert manager.workers['a']['idle_at'] == 0
    manager.now += 1
    await manager.retention.sweep()
    assert first.returncode == 0


@pytest.mark.parametrize('reason', ['count', 'ttl', 'update'])
async def test_attached_retention_requests_existing_policy_and_rechecks_stale_demand(manager, reason):
    servers = {'fixture': {'type': 'http', 'url': 'http://127.0.0.1:1/unused'}}
    await manager.bind_ephemeral_mcp('attached', 'attachment', servers)
    process = await warm(manager, 'attached')
    row = manager.workers['attached']
    await manager.retention.sweep()
    assert not [event for event in manager.events if event[0] == 'runtime.retirement_requested']
    assert await manager.retire_attachment('attached', 'attachment', guard=lambda: False) == 'busy'
    assert process.returncode is None  # Default warm budget retains the ordinary settled worker.
    if reason == 'count':
        manager.retention.settings['max_warm_workers'] = 1
        manager.now = 10
        await warm(manager, 'newer')
    elif reason == 'ttl':
        manager.now = 12 * 3600
    else:
        row['update_pending'] = True
    await manager.retention.sweep()
    assert [event for event in manager.events if event[0] == 'runtime.retirement_requested'] == [
        ('runtime.retirement_requested', {'sessionId': 'attached'})]
    assert manager._ephemeral_mcp['attached'] == ('attachment', servers)
    assert process.returncode is None and not row.get('closing')
    # A delivered hint is not a lasting policy grant: pressure or idle age can change.
    if reason == 'count':
        await manager.stop('newer', reason='retention')
    elif reason == 'ttl':
        row['idle_at'] = manager.now
    else:
        row['update_pending'] = False
    assert await manager.retire_attachment('attached', 'attachment', guard=lambda: False) == 'busy'
    assert process.returncode is None and manager._ephemeral_mcp['attached'][0] == 'attachment'
    row['update_pending'] = True
    assert await manager.retire_attachment('attached', 'attachment', guard=lambda: False) == 'retired'
    assert process.returncode == 0 and 'attached' not in manager._ephemeral_mcp


async def test_protected_or_active_attachment_does_not_receive_policy_request(manager):
    await manager.bind_ephemeral_mcp('attached', 'attachment', {
        'fixture': {'type': 'http', 'url': 'http://127.0.0.1:1/unused'}})
    process = await warm(manager, 'attached')
    manager.retention.settings['max_warm_workers'] = 0
    manager.retention.protected = lambda _: True
    await manager.retention.sweep()
    manager.retention.protected = lambda _: False
    await manager.send({'id': 'attached'}, 'original work', 'once', manager.emit)
    await manager.retention.sweep()
    assert not [event for event in manager.events if event[0] == 'runtime.retirement_requested']
    assert process.returncode is None and 'attached' in manager._ephemeral_mcp


@pytest.mark.parametrize('late', [False, True])
async def test_empty_tool_retirement_notifies_after_exact_ack_outside_lock(manager, late):
    process = await warm(manager, 'plain')
    row = manager.workers['plain']
    entered, release = asyncio.Event(), asyncio.Event()
    original = manager._write
    async def write(current, value):
        if value['op'] == 'retire':
            entered.set()
            await release.wait()
        await original(current, value)
    manager._write = write
    notifications = []
    async def emit(kind, payload):
        if kind == 'runtime.retirement_requested':
            assert not manager._locks['plain'].locked()
            assert 'plain' not in manager.workers and 'plain' in manager._retired
            notifications.append(payload)
    row['emit'] = emit
    manager.retention.settings['max_warm_workers'] = 0
    if late:
        manager.retention.reply_timeout = .01
    sweep = asyncio.create_task(manager.retention.sweep())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if late:
            await asyncio.wait_for(sweep, 2)
        assert not notifications and manager.workers['plain'] is row and process.returncode is None
        release.set()
        await asyncio.wait_for(asyncio.shield(row['retirement_task']), 3)
        await sweep
        assert notifications == [{'sessionId': 'plain'}] and process.returncode == 0
        # A client's exact absent-worker receipt has no new native operation/event.
        assert await manager.retire_attachment('plain', 'attachment', guard=lambda: False) == 'retired'
        assert await manager.retire_attachment('plain', 'attachment', guard=lambda: False) == 'retired'
        assert notifications == [{'sessionId': 'plain'}] and not manager.workers
    finally:
        release.set()
        await asyncio.gather(sweep, return_exceptions=True)


@pytest.mark.parametrize('result', ['refused', 'unknown', 'notify-failed'])
async def test_retirement_completion_signal_preserves_native_outcome(manager, result):
    process = await warm(manager, 'plain')
    row = manager.workers['plain']
    notifications = []
    async def emit(kind, payload):
        if kind == 'runtime.retirement_requested':
            notifications.append(payload)
            raise RuntimeError('Synthetic observer failure')
    row['emit'] = emit
    manager.retention.settings['max_warm_workers'] = 0
    if result == 'refused':
        await manager.send({'id': 'plain'}, 'one accepted input', 'once', emit)
        row['idle'] = True  # Stale host hint cannot override native work.
    elif result == 'unknown':
        async def unavailable(*args, **kwargs):
            raise ConnectionResetError('Synthetic missing acknowledgement')
        manager._request_unlocked = unavailable
    await manager.retention.sweep()
    if result == 'notify-failed':
        assert notifications == [{'sessionId': 'plain'}]
        assert process.returncode == 0 and 'plain' in manager._retired
        assert await row['retirement_task'] is True
    else:
        assert not notifications and process.returncode is None
        assert manager.workers['plain'] is row and 'plain' not in manager._retired


async def test_active_and_unanswered_commands_are_protected(manager):
    first = await warm(manager, 'a')
    await manager.send({'id': 'a'}, 'work', 'one', manager.emit)
    manager.retention.settings['max_warm_workers'] = 0
    manager.now = 100000
    await manager.retention.sweep()
    assert first.returncode is None
    held = asyncio.create_task(manager.control('a', 'held'))
    await asyncio.sleep(.03)
    held.cancel()
    await asyncio.gather(held, return_exceptions=True)
    row = manager.workers['a']
    assert row['inflight']
    row['idle'] = True  # A delayed status must not override admitted work.
    await manager.retention.sweep()
    assert first.returncode is None


async def test_worker_final_check_refuses_stale_idle_status(manager):
    first = await warm(manager, 'a')
    await manager.send({'id': 'a'}, 'work', 'one', manager.emit)
    manager.workers['a']['idle'] = True
    manager.retention.settings['max_warm_workers'] = 0
    await manager.retention.sweep()
    assert first.returncode is None
    assert not manager.workers['a']['closing']


async def test_uncertain_transport_write_keeps_retirement_fence(manager):
    process = await warm(manager, 'a')
    async def broken(*args): raise ConnectionResetError('fixture transport')
    with patch.object(manager, '_write', broken), pytest.raises(ConnectionResetError):
        await manager.control('a', 'tool.invoke')
    row = manager.workers['a']
    assert row['inflight']
    row['idle'] = True
    manager.retention.settings['max_warm_workers'] = 0
    await manager.retention.sweep()
    assert process.returncode is None


async def test_send_racing_retirement_waits_and_restarts(manager):
    first = await warm(manager, 'a')
    manager.retention.settings['max_warm_workers'] = 0
    retire = asyncio.create_task(manager.retention.sweep())
    while not manager.workers['a']['closing']:
        await asyncio.sleep(0)
    sent = asyncio.create_task(manager.send({'id': 'a'}, 'work', 'one', manager.emit))
    await retire
    assert (await sent)['accepted']
    assert first.returncode == 0
    assert manager.workers['a']['process'] is not first


@pytest.mark.parametrize('uncertain_write', [False, True])
async def test_late_retirement_ack_is_reconciled_and_controls_resume(manager, uncertain_write):
    manager.command = [sys.executable, '-c', SCRIPT.replace('time.sleep(.02)', 'time.sleep(.08)')]
    first = await warm(manager, 'late')
    manager.retention.settings['max_warm_workers'] = 0
    manager.retention.reply_timeout = .005
    original = manager._write
    writes = []
    async def write(row, data):
        writes.append(data['op'])
        await original(row, data)
        if uncertain_write and data['op'] == 'retire':
            raise ConnectionResetError('Fixture reports an uncertain write after delivery')
    manager._write = write
    await manager.retention.sweep()
    row = manager.workers['late']
    assert row['closing'] and not row['retirement_task'].done()
    with pytest.raises(RuntimeError, match='No new command was sent'):
        await manager.control('late', 'inspect')
    assert 'control' not in writes and not row['retirement_task'].done()
    # This control waits for the late acknowledgement and clean shutdown, then
    # resumes a new worker. The timed-out control was never handed to either.
    manager.retention.reply_timeout = 2
    result = await asyncio.wait_for(manager.control('late', 'inspect'), 2)
    assert result['ok'] and writes.count('control') == 1
    assert first.returncode == 0
    assert manager.workers['late']['process'] is not first
    assert not [event for event in manager.events if event[0] == 'runtime.error']


async def test_late_retirement_refusal_reopens_same_worker(manager):
    manager.command = [sys.executable, '-c', SCRIPT.replace('time.sleep(.02)', 'time.sleep(.06)')]
    first = await warm(manager, 'late-refusal')
    await manager.send({'id': 'late-refusal'}, 'work', 'one', manager.emit)
    manager.workers['late-refusal']['idle'] = True
    manager.retention.settings['max_warm_workers'] = 0
    manager.retention.reply_timeout = .005
    await manager.retention.sweep()
    manager.retention.reply_timeout = 2
    assert (await asyncio.wait_for(manager.control('late-refusal', 'inspect'), 2))['ok']
    assert manager.workers['late-refusal']['process'] is first
    assert first.returncode is None and not manager.workers['late-refusal']['closing']
    assert 'stop_reason' not in manager.workers['late-refusal']


async def test_missing_retirement_reply_never_force_kills_and_explicit_stop_cleans_up(manager):
    manager.command = [sys.executable, '-c', SCRIPT.replace("time.sleep(.02)", "continue")]
    first = await warm(manager, 'no-reply')
    manager.retention.settings['max_warm_workers'] = 0
    manager.retention.reply_timeout = .005
    await manager.retention.sweep()
    with pytest.raises(RuntimeError, match='No new command was sent'):
        await manager.control('no-reply', 'inspect')
    assert first.returncode is None
    assert not manager.workers['no-reply']['retirement_task'].done()
    await manager.stop('no-reply')
    assert first.returncode == 0 and 'no-reply' not in manager._retired
    assert ('runtime.status', {'sessionId': 'no-reply', 'status': 'stopped'}) in manager.events


async def test_user_stop_wins_after_retirement_ack_before_exit(manager, tmp_path):
    # A real Stop can arrive after the ack, while native cleanup is still
    # running. The maintenance path must not mask or undo that Stop.
    release = tmp_path/'release'
    manager.command = [sys.executable, '-c', SCRIPT, str(release)]
    first = await warm(manager, 'stop-race')
    manager.retention.settings['max_warm_workers'] = 0
    sweep = asyncio.create_task(manager.retention.sweep())
    stop = None
    try:
        async with asyncio.timeout(3):
            while not any(kind == 'runtime.warmth' and data.get('status') == 'cold' for kind, data in manager.events):
                await asyncio.sleep(.005)
        assert first.returncode is None
        stop = asyncio.create_task(manager.stop('stop-race'))
        await asyncio.sleep(0)
        release.touch()
        await asyncio.wait_for(stop, 3)
        assert first.returncode == 0 and 'stop-race' not in manager._retired
        assert ('runtime.status', {'sessionId': 'stop-race', 'status': 'stopped'}) in manager.events
    finally:
        release.touch()
        await asyncio.gather(sweep, *([stop] if stop else []), return_exceptions=True)


@pytest.mark.parametrize('closed_event', [False, True])
async def test_exit_without_retirement_ack_is_reported_as_uncertain(manager, closed_event):
    close = "print(json.dumps({'type':'session.closed'}),flush=True); " if closed_event else ''
    manager.command = [sys.executable, '-c', SCRIPT.replace("time.sleep(.02)", close + "break")]
    first = await warm(manager, 'no-ack')
    manager.retention.settings['max_warm_workers'] = 0
    await manager.retention.sweep()
    assert first.returncode == 0
    errors = [data['error'] for kind, data in manager.events if kind == 'runtime.error']
    assert len(errors) == 1 and 'before idle retirement was confirmed' in errors[0]
    assert 'no-ack' not in manager._retired


async def test_background_startup_is_bounded_and_disabled_policy_does_not_start(manager, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    starts = []
    original = manager.start
    async def held_start(session, emit):
        starts.append(session['id'])
        if len(starts) >= 2:
            entered.set()
        await release.wait()
        await original(session, emit)
    monkeypatch.setattr(manager, 'start', held_start)
    pending = [asyncio.create_task(warm(manager, f'slow-{i}')) for i in range(4)]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert len(starts) == 2
    finally:
        release.set()
        await asyncio.gather(*pending)
    assert len(manager.workers) == 4
    manager.retention.settings['max_warm_workers'] = 0
    await manager.prewarm({'id': 'not-started'}, manager.emit)
    assert 'not-started' not in manager.workers


async def test_disabling_preparation_skips_starts_already_waiting_in_queue(manager):
    await manager.retention.background.acquire()
    await manager.retention.background.acquire()
    queued = asyncio.create_task(manager.prewarm({'id': 'queued'}, manager.emit))
    await asyncio.sleep(0)
    manager.configure_retention({**manager.retention.settings, 'max_warm_workers': 0})
    manager.retention.background.release()
    manager.retention.background.release()
    await queued
    assert not manager.workers


async def test_startup_approval_can_resolve_before_initialization_is_ready():
    script = r'''
import json,sys
for line in sys.stdin:
    data=json.loads(line)
    if data['op']=='start':
        print(json.dumps({'type':'approval.requested','id':'setup','prompt':'Initialize fixture?','options':['allow','deny']}),flush=True)
    elif data['op']=='approval':
        print(json.dumps({'type':'runtime.ready','report':{}}),flush=True)
        print(json.dumps({'op':'reply','id':data['id'],'result':{'resolved':True}}),flush=True)
    elif data['op']=='stop':break
'''
    runtime = RuntimeManager(command=[sys.executable, '-c', script])
    requested = asyncio.Event()
    async def emit(kind, payload):
        if kind == 'approval.requested': requested.set()
    pending = asyncio.create_task(runtime.start({'id': 'approval-at-start'}, emit))
    try:
        await asyncio.wait_for(requested.wait(), 2)
        reply = await asyncio.wait_for(runtime.approval('approval-at-start', 'setup', 'allow'), 2)
        assert reply['resolved']
        await asyncio.wait_for(pending, 2)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


@pytest.mark.parametrize('pending', ['none', 'approval', 'bridge', 'generation', 'queued', 'inbox', 'job', 'child', 'kernel', 'yielding'])
async def test_actual_worker_retirement_requires_settled_state(pending):
    from amplifier_foundation.session.activation import ActivationGate
    from unittest.mock import AsyncMock
    worker = Worker()
    worker.shared_handle = SimpleNamespace(active=True)
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()
    checkpoint = AsyncMock()
    worker.runtime = SimpleNamespace(queued_inputs=0, inbox=asyncio.Queue(), generation=None)
    loop = SimpleNamespace(pending=[], _active_jobs=lambda: [])
    children = SimpleNamespace(rows={})
    worker.session = SimpleNamespace(coordinator=SimpleNamespace(get=lambda _: loop,
        get_capability=lambda name: checkpoint if name == 'live.checkpoint' else
            children if name == 'live.children' else None))
    if pending == 'approval': worker.approvals['a'] = object()
    if pending == 'bridge': worker.bridges['a'] = object()
    if pending == 'generation': worker.runtime.generation = object()
    if pending == 'queued': worker.runtime.queued_inputs = 1
    if pending == 'inbox': worker.runtime.inbox.put_nowait(object())
    if pending == 'job': loop._active_jobs = lambda: ['job']
    if pending == 'child': children.rows['child'] = {'status': 'idle'}
    if pending == 'kernel': worker.controls = SimpleNamespace(kernels=SimpleNamespace(records={'k': {}}))
    if pending == 'yielding': worker.ownership.yielding = True
    with patch('amplifier_web.runtime_worker.publish') as publish:
        await worker.command({'op': 'retire', 'id': 'retirement'})
        assert publish.call_args.args[0]['result']['retired'] == (pending == 'none')
        assert worker.shutdown.is_set() == (pending == 'none')
        assert worker.shared_handle.active


def test_defaults_and_configuration_roundtrip():
    from amplifier_web.deployment import setting_set
    config = validate_server({})
    assert config['runtime']['max_warm_workers'] == 32
    assert config['runtime']['idle_timeout_hours'] == 12
    config = setting_set(config, 'runtime.idle_timeout_hours', 24 * 14)
    assert config['runtime']['idle_timeout_hours'] == 336
    assert validate_server({'runtime': {'max_warm_workers': 100}})['runtime']['idle_timeout_hours'] == 12


async def test_shared_settings_action_persists_and_applies_without_restart(tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.deployment import load_server_config
    runtime = RuntimeManager()
    service = AppService(tmp_path/'app', runtime, workspace=tmp_path)
    try:
        result = await service.dispatch('runtime.retention.update', {'patch': {'max_warm_workers': 100, 'idle_timeout_hours': 336}})
        assert result['accepted']
        assert result['state']['runtime']['retention']['max_warm_workers'] == 100
        assert runtime.retention.settings['idle_timeout_hours'] == 336
        assert load_server_config(service.data_dir)['runtime']['max_warm_workers'] == 100
        assert not runtime.workers
    finally:
        await service.close()


@pytest.mark.parametrize('setting,value', [('max_warm_workers', -1), ('max_warm_workers', True),
    ('idle_timeout_hours', float('nan')), ('idle_timeout_hours', float('inf')), ('idle_timeout_hours', -1),
    ('idle_timeout_hours', True), ('max_background_starts', 0), ('prewarm_on_select', 'true')])
def test_invalid_limits(setting, value):
    with pytest.raises(ValueError): validate_server({'runtime': {setting: value}})


@pytest.mark.parametrize('client_kind', [None, 'web', 'tui'])
@pytest.mark.parametrize('old_preference', [False, True])
async def test_selecting_six_chats_starts_no_workers_but_explicit_warm_and_send_do(
        tmp_path, monkeypatch, client_kind, old_preference):
    from contextlib import nullcontext
    from amplifier_web.service import AppService

    runtime = RuntimeManager(command=[sys.executable, '-c', SCRIPT],
                             retention={'prewarm_on_select': old_preference})
    app = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    starts = []
    original = runtime.start
    async def start(session, emit, *, guard=None):
        starts.append(session['id'])
        return await original(session, emit, guard=guard)
    monkeypatch.setattr(runtime, 'start', start)
    try:
        ids = []
        for index in range(6):
            receipt = await app.dispatch('session.create', {'title': f'Chat {index}'})
            ids.append(receipt['result']['sessionId'])
        if client_kind:
            app.clients.attach('reader', kind=client_kind)
        with app.clients.bind('reader') if client_kind else nullcontext():
            for sid in ids:
                assert (await app.dispatch('session.select', {'id': sid}))['accepted']
                await asyncio.sleep(0)  # Let any incorrectly queued preparation run.
            await asyncio.gather(*list(app.tasks), return_exceptions=True)
            await asyncio.gather(*list(app.warmup.pending.values()))
            assert starts == []
            assert runtime.workers == {}
            assert all(app._session(sid)['messages'] == [] for sid in ids)

            assert (await app.dispatch('session.warm', {'id': ids[0]}))['accepted']
            await asyncio.gather(*list(app.tasks), return_exceptions=True)
            await asyncio.gather(*list(app.warmup.pending.values()))
            assert starts == [ids[0]]
            assert runtime.workers[ids[0]]['idle']
            assert app._session(ids[0])['messages'] == []

            result = await app.dispatch('conversation.send',
                {'sessionId': ids[1], 'text': 'One explicit input'}, command_id='one-input')
            assert result['accepted']
            assert starts == [ids[0], ids[1]]
            messages = app._session(ids[1])['messages']
            assert len(messages) == 1
            assert messages[0]['delivery']['status'] == 'accepted'
            assert set(runtime.workers) == {ids[0], ids[1]}
    finally:
        await app.close()


@pytest.mark.parametrize('old_preference', [False, True])
def test_retired_selection_preference_is_removed_from_stored_policy(tmp_path, old_preference):
    from amplifier_web.deployment import config_path, load_server_config, save_server_config
    from amplifier_web.runtime_retention import validate_retention

    path = config_path(tmp_path)
    path.parent.mkdir(parents=True)
    original = f'runtime:\n  max_warm_workers: 3\n  prewarm_on_select: {str(old_preference).lower()}\n'
    path.write_text(original)
    policy = load_server_config(tmp_path)
    assert 'prewarm_on_select' not in policy['runtime']
    assert policy['runtime']['max_warm_workers'] == 3
    assert path.read_text() == original  # Loading does not rewrite private configuration.
    save_server_config(tmp_path, policy)
    assert 'prewarm_on_select' not in path.read_text()
    with pytest.raises(ValueError):
        validate_retention({'prewarm_on_select': old_preference})


async def test_retired_selection_preference_is_not_an_action_setting(tmp_path):
    from amplifier_web.service import AppError, AppService
    runtime = RuntimeManager()
    app = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    try:
        with pytest.raises(AppError):
            await app.dispatch('runtime.retention.update', {'patch': {'prewarm_on_select': True}})
        assert not runtime.workers
        assert 'prewarm_on_select' not in runtime.retention.settings
    finally:
        await app.close()


async def test_new_boundary_protection_is_rechecked_after_waiting_for_admission_lock(manager):
    process = await warm(manager, 'a')
    manager.retention.settings['max_warm_workers'] = 0
    lock = manager._locks['a']
    await lock.acquire()
    sweep = asyncio.create_task(manager.retention.sweep())
    await asyncio.sleep(0)
    assert not sweep.done()
    manager.retention.protected = lambda sid: sid == 'a'
    lock.release()
    await sweep
    assert process.returncode is None and 'a' in manager.workers
    manager.retention.protected = lambda sid: False
    await manager.retention.sweep()
    assert process.returncode == 0 and 'a' not in manager.workers


@pytest.mark.parametrize('changed', [False, True])
async def test_external_configuration_next_send_reuses_or_retires_before_single_input(manager, tmp_path, changed):
    from amplifier_web.shared_state import mounted_configuration_stamp
    manager.home = tmp_path / 'app'
    session = {'id': 'configured', 'workspace': str(tmp_path)}
    local = tmp_path / 'bundle.yaml'
    local.write_text('bundle: before\n')
    await manager.start(session, manager.emit)
    row = manager.workers['configured']
    row['configurationInputs'] = [str(local)]
    baseline = mounted_configuration_stamp(tmp_path, 'configured', manager.home, extra_paths=[local])
    row['configurationStamp'] = baseline
    writes = []
    original = manager._write
    async def write(owner, data):
        # The host asks the owner first. Only a write without that flag submits input.
        writes.append('ask' if data.get('configuration_if_idle') else data['op'])
        await original(owner, data)
    manager._write = write
    if changed:
        local.write_text('bundle: changed-external-input\n')
    assert (await manager.send(session, 'one new input', 'one', manager.emit))['accepted']
    assert writes[0] == 'ask' and writes.count('ask') == 1
    assert writes.count('send') == 1
    assert writes.count('retire') == int(changed)
    if changed:
        assert writes.index('retire') < writes.index('send')
    assert sum(kind == 'runtime.status' and data.get('event') == 'input.delivered' and data.get('inputId') == 'one'
               for kind, data in manager.events) == 1
    assert (manager.workers['configured'] is row) == (not changed)
    assert row['configurationStamp'] == baseline
    assert all('configurationInputs' not in payload and 'configurationStamp' not in payload
               for _, payload in manager.events)


@pytest.mark.parametrize('resource', ['active', 'protected', 'mcp'])
async def test_changed_configuration_never_cancels_held_work_or_admits_input(manager, tmp_path, resource):
    from amplifier_web.shared_state import mounted_configuration_stamp
    manager.home = tmp_path / 'app'
    session = {'id': 'held', 'workspace': str(tmp_path)}
    local = tmp_path / 'bundle.yaml'
    local.write_text('before')
    await manager.start(session, manager.emit)
    row = manager.workers['held']
    row['configurationInputs'] = [str(local)]
    row['configurationStamp'] = mounted_configuration_stamp(
        tmp_path, 'held', manager.home, extra_paths=[local])
    if resource == 'active': row['idle'] = False  # The host still records work; the owner itself is idle.
    if resource == 'protected': manager.retention.protected = lambda sid: True
    if resource == 'mcp': manager._ephemeral_mcp['held'] = ('attached', {})
    local.write_text('external change')
    writes = []
    original = manager._write
    async def write(owner, data):
        # The host asks the owner first. Only a write without that flag submits input.
        writes.append('ask' if data.get('configuration_if_idle') else data['op'])
        await original(owner, data)
    manager._write = write
    with pytest.raises(RuntimeError, match='previous settings. Retry your message'):
        await manager.send(session, 'not admitted', 'new', manager.emit)
    assert manager.workers['held'] is row and row['process'].returncode is None
    # The idle owner declined without effects. No input, Stop or retirement followed.
    assert writes == ['ask']
    assert not any(data.get('inputId') == 'new' for _, data in manager.events)


async def test_changed_configuration_follow_up_reaches_working_owner_without_retirement(manager, tmp_path):
    from amplifier_web.shared_state import mounted_configuration_stamp
    manager.home = tmp_path / 'app'
    session = {'id': 'held', 'workspace': str(tmp_path)}
    local = tmp_path / 'bundle.yaml'
    local.write_text('before')
    await manager.start(session, manager.emit)
    row = manager.workers['held']
    row['configurationInputs'] = [str(local)]
    row['configurationStamp'] = mounted_configuration_stamp(
        tmp_path, 'held', manager.home, extra_paths=[local])
    await manager._request('held', 'send', text='existing', input_id='existing')
    row['idle'] = True  # Stale host hint; the owner itself is still working.
    local.write_text('external change')
    writes = []
    original = manager._write
    async def write(owner, data):
        writes.append('ask' if data.get('configuration_if_idle') else data['op'])
        await original(owner, data)
    manager._write = write
    # The follow-up joins the running work under its mounted settings.
    assert (await manager.send(session, 'follow-up', 'new', manager.emit))['accepted']
    assert manager.workers['held'] is row and row['process'].returncode is None
    assert writes == ['ask']
    assert sum(kind == 'runtime.status' and data.get('event') == 'input.delivered' and data.get('inputId') == 'new'
               for kind, data in manager.events) == 1


async def test_followup_answer_uses_running_worker_after_settings_change(manager, tmp_path):
    from amplifier_web.shared_state import mounted_configuration_stamp
    manager.home = tmp_path / 'app'
    session = {'id': 'chat', 'workspace': str(tmp_path)}
    await manager.start(session, manager.emit)
    worker = manager.workers['chat']
    settings = tmp_path / 'settings.yaml'
    settings.write_text('before')
    worker['configurationInputs'] = [str(settings)]
    worker['configurationStamp'] = mounted_configuration_stamp(
        tmp_path, 'chat', manager.home, extra_paths=[settings])
    await manager._request('chat', 'send', text='first answer', input_id='first')
    settings.write_text('changed while answering')
    session.update(collaborationGeneration={'id': 'active', 'terminal': False},
                   messages=[{'inputId': 'second', 'questionId': 'question-two'}])
    assert (await manager.send(session, 'second answer', 'second', manager.emit))['accepted']
    assert manager.workers['chat'] is worker
    assert sum(kind == 'runtime.status' and data.get('event') == 'input.delivered' and data.get('inputId') == 'second'
               for kind, data in manager.events) == 1


@pytest.mark.parametrize('op,args', [
    ('retry', {'text': 'duplicate', 'input_id': 'same'}),
    ('resume', {}), ('worker.message', {'worker_id': 'settled', 'text': 'no-op'}),
    ('worker.steer', {'worker_id': 'settled', 'text': 'no-op'}),
])
async def test_noop_receipt_does_not_make_idle_owner_permanently_unevictable(manager, op, args):
    first = await warm(manager, 'noop')
    await manager._request('noop', op, **args)
    row = manager.workers['noop']
    assert row['idle'] and not row['inflight']
    manager.retention.settings['max_warm_workers'] = 0
    await manager.retention.sweep()
    assert first.returncode == 0 and 'noop' not in manager.workers


async def test_connected_mcp_attachment_is_not_idle_evicted(manager):
    process = await warm(manager, 'attached')
    manager._ephemeral_mcp['attached'] = ('client', {})
    manager.retention.settings['max_warm_workers'] = 0
    manager.now = 100000
    await manager.retention.sweep()
    assert process.returncode is None
    manager._ephemeral_mcp.clear()
    await manager.retention.sweep()
    assert process.returncode == 0


async def test_promoted_generation_retirement_refusal_still_admits_resource_cleanup(manager):
    first = await warm(manager, 'held-resource')
    await manager._request('held-resource', 'send', text='held native resource', input_id='existing')
    row = manager.workers['held-resource']
    row['idle'] = True
    manager.promote_generation('new-generation')
    writes = []
    original = manager._write
    async def write(owner, data):
        writes.append(data['op'])
        await original(owner, data)
    manager._write = write
    result = await asyncio.wait_for(manager.control('held-resource', 'kernels.close'), 2)
    assert result['ok'] and writes == ['retire', 'control']
    assert manager.workers['held-resource'] is row and first.returncode is None
    assert row['idle'] and row['update_pending']
