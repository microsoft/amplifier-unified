"""Automatic peer delivery keeps the live owner; idle input refreshes settings."""
import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_web.runtime import RuntimeManager, RuntimeStartupError, UpdateDeferred
from amplifier_web.runtime_worker import Worker
from amplifier_web.shared_state import mounted_configuration_stamp
from test_collaboration_input import boundary, input_type


def linked_owner(boundary, monkeypatch, tmp_path, *, active=True, host_idle=False):
    """Real manager/worker command and native adapter, with an in-process pipe."""
    b = boundary
    b.runtime.stop_requested = b.runtime.steering_closed = False
    b.runtime.accepted = {}
    if not active:
        b.runtime.generation = None
        b.controls.require_idle.side_effect = None
    b.permission['currentGenerationId'] = (b.runtime.generation or {}).get('id')
    b.controls.tasks.reserve_peer_input = Mock()
    worker = Worker()
    worker.session = SimpleNamespace(coordinator=b.controls.coordinator)
    worker.execution = worker.shared_handle = object()
    worker.controls, worker.runtime, worker.activation = b.controls, b.runtime, b.activation
    worker.bind_activation = Mock(return_value='owned-token')
    worker.activation_gate = SimpleNamespace(reset=Mock())
    async def authorize(operation, args):
        assert operation == 'coordination.admit'
        return await b.authorize(args)
    worker.bridge = AsyncMock(side_effect=authorize)
    manager = RuntimeManager()
    manager.home = tmp_path / 'app'
    ready = asyncio.get_running_loop().create_future()
    ready.set_result({})
    session = {'id': 'recipient', 'workspace': str(tmp_path), 'interruptionRevision': 0,
               'status': 'idle' if host_idle else 'working',
               'pendingModelSelection': {'instance': 'future', 'model': 'future-model'}}
    settings = tmp_path / 'settings.yaml'
    settings.write_text('before')
    row = {'process': SimpleNamespace(returncode=None), 'ready': ready, 'idle': host_idle,
           'pending': {}, 'inflight': set(), 'start_session': copy.deepcopy(session),
           'runtime_id': 'recipient', 'configurationInputs': [str(settings)],
           'configurationStamp': mounted_configuration_stamp(
               tmp_path, 'recipient', manager.home, extra_paths=[settings])}
    settings.write_text('changed after mounting')
    manager.workers['recipient'] = row
    manager.retention.protected = lambda sid: True
    writes = []

    def reply(data):
        assert data['op'] == 'reply'
        row['inflight'].discard(data['id'])
        future = row['pending'][data['id']]
        if 'error' in data:
            future.set_exception(RuntimeError(data['error']))
        else:
            future.set_result(data['result'])

    async def write(owner, data):
        assert owner is row
        writes.append(copy.deepcopy(data))
        await worker.command(data)

    monkeypatch.setattr('amplifier_web.runtime_worker.publish', reply)
    manager._write = write
    manager._start_for_input = AsyncMock(side_effect=AssertionError('Must keep mounted settings'))
    args = {**b.args, 'automaticDelivery': True}
    return SimpleNamespace(manager=manager, worker=worker, row=row, session=session,
                           args=args, writes=writes, guard=Mock(return_value=None))


@pytest.mark.parametrize('host_idle', [False, True])
async def test_changed_settings_do_not_reject_native_active_peer(
        boundary, input_type, monkeypatch, tmp_path, host_idle):
    h = linked_owner(boundary, monkeypatch, tmp_path, host_idle=host_idle)
    original = copy.deepcopy(h.session)
    stamp = copy.deepcopy(h.row['configurationStamp'])
    # Demonstrate the existing settings barrier, without changing its policy.
    with pytest.raises(RuntimeStartupError, match='previous settings'):
        await h.manager.start(h.session, AsyncMock())
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result['accepted'] and result['mode'] == 'steer'
    assert result['generationId'] == 'generation-1'
    assert h.manager.workers['recipient'] is h.row
    assert h.row['configurationStamp'] == stamp and h.session == original
    assert len(h.writes) == 1 and h.writes[0]['configuration_if_idle'] is True
    assert h.writes[0]['operation'] == 'coordination.deliver'
    h.manager._start_for_input.assert_not_awaited()
    boundary.runtime.submit.assert_not_awaited()
    boundary.capability['submit'].assert_awaited_once()
    assert 'Host-saved correction' in boundary.capability['submit'].call_args.args[0].text


@pytest.mark.parametrize('finish_during_authorization', [False, True])
@pytest.mark.parametrize('task_state', ['active', 'blocked', 'completed'])
async def test_native_idle_refusal_precedes_single_prepared_input(
        boundary, input_type, monkeypatch, tmp_path, finish_during_authorization, task_state):
    h = linked_owner(boundary, monkeypatch, tmp_path, active=finish_during_authorization)
    if task_state != 'active':
        boundary.permission[task_state + 'TaskInput'] = True
        boundary.controls.tasks.peer_input_allowed = AsyncMock(return_value=True)
    if finish_during_authorization:
        async def authorize(args):
            boundary.runtime.generation = None
            boundary.permission['currentGenerationId'] = None
            boundary.controls.require_idle.side_effect = None
            return boundary.permission
        boundary.authorize.side_effect = authorize

    async def prepare(session, emit):
        assert len(h.writes) == 1
        boundary.runtime.submit.assert_not_awaited()
        boundary.controls.tasks.reserve_peer_input.assert_not_called()
        return None

    h.manager._start_for_input = AsyncMock(side_effect=prepare)
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result['accepted'] and result['mode'] == 'queue'
    assert len(h.writes) == 2
    assert h.writes[0]['configuration_if_idle'] is True
    assert 'configuration_if_idle' not in h.writes[1]
    h.manager._start_for_input.assert_awaited_once()
    boundary.runtime.submit.assert_awaited_once()
    assert boundary.runtime.submit.call_args.args[0].id == h.args['inputId']
    boundary.capability['submit'].assert_not_awaited()
    assert boundary.controls.tasks.reserve_peer_input.call_count == (task_state != 'active')


@pytest.mark.parametrize('phase', ['before-lock', 'native-authorization', 'after-idle-refusal'])
async def test_stop_never_becomes_configuration_retry(
        boundary, input_type, monkeypatch, tmp_path, phase):
    h = linked_owner(boundary, monkeypatch, tmp_path, active=phase != 'after-idle-refusal')
    if phase == 'before-lock':
        h.guard.side_effect = [None, 'Stopped']
    elif phase == 'after-idle-refusal':
        h.guard.side_effect = [None, None, 'Stopped']
    else:
        async def authorize(args):
            h.worker.stop_revision += 1
            boundary.runtime.stop_requested = True
            return boundary.permission
        boundary.authorize.side_effect = authorize
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result['accepted'] is False and result['effect'] == 'none'
    h.manager._start_for_input.assert_not_awaited()
    boundary.runtime.submit.assert_not_awaited()
    boundary.capability['submit'].assert_not_awaited()
    assert len(h.writes) == (phase != 'before-lock')
    assert h.manager.workers['recipient'] is h.row


@pytest.mark.parametrize('outcome', [
    {'accepted': True, 'disposition': 'held'},
    {'accepted': False, 'disposition': 'unknown'},
    {'accepted': False, 'effect': 'none', 'configurationRequired': False},
])
async def test_held_unknown_or_other_refusal_never_replays(
        boundary, input_type, monkeypatch, tmp_path, outcome):
    h = linked_owner(boundary, monkeypatch, tmp_path)
    boundary.capability['submit'].return_value = outcome
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result == {**outcome, 'mode': 'steer', 'completed': False}
    assert len(h.writes) == 1
    h.manager._start_for_input.assert_not_awaited()
    boundary.runtime.submit.assert_not_awaited()


async def test_lost_ack_never_falls_through_to_preparation_or_second_delivery(
        boundary, input_type, monkeypatch, tmp_path):
    h = linked_owner(boundary, monkeypatch, tmp_path)
    h.manager._reply = AsyncMock(side_effect=TimeoutError('Unconfirmed acknowledgement'))
    with pytest.raises(TimeoutError):
        await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert len(h.writes) == 1
    boundary.capability['submit'].assert_awaited_once()
    h.manager._start_for_input.assert_not_awaited()


async def test_update_hold_after_idle_handshake_does_not_prepare_or_submit(
        boundary, input_type, monkeypatch, tmp_path):
    h = linked_owner(boundary, monkeypatch, tmp_path, active=False)
    h.manager.update_input_gate = Mock(side_effect=[None, None, UpdateDeferred('Updating')])
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result == {'accepted': False, 'effect': 'none', 'waitingForUpdate': True}
    assert len(h.writes) == 1
    h.manager._start_for_input.assert_not_awaited()
    boundary.runtime.submit.assert_not_awaited()


@pytest.mark.parametrize('state', ['missing', 'exited', 'closing', 'not-ready'])
async def test_nonready_owner_cannot_receive_early_delivery(
        boundary, input_type, monkeypatch, tmp_path, state):
    h = linked_owner(boundary, monkeypatch, tmp_path)
    if state == 'missing':
        h.manager.workers.clear()
    elif state == 'exited':
        h.row['process'].returncode = 0
    elif state == 'closing':
        h.row['closing'] = True
    else:
        h.row['ready'] = asyncio.get_running_loop().create_future()
    # The ordinary startup owner decides whether preparation is possible;
    # the new active path cannot bypass its refusal or submit to a dead owner.
    h.manager._start_for_input = AsyncMock(side_effect=RuntimeStartupError('Unavailable'))
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result['accepted'] is False and result['delivery'] == 'not_sent'
    h.manager._start_for_input.assert_awaited_once()
    assert not h.writes


async def test_native_accepted_identity_is_deduplicated_without_settings_refresh(
        boundary, monkeypatch, tmp_path):
    from amplifier_module_loop_live.runtime import Input, Runtime
    from amplifier_operations.coordination import peer_input
    h = linked_owner(boundary, monkeypatch, tmp_path, active=False)
    native = Runtime()
    first = Input('user', peer_input(boundary.message['peerEnvelope'], boundary.message['text']),
                  id=h.args['inputId'], activation=boundary.activation)
    await native.submit(first)
    boundary.runtime.accepted = native.accepted
    boundary.runtime.submit = native.submit
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result['accepted'] and result['inputId'] == first.id
    assert native.queued_inputs == 1 and native.accepted[first.id] is first
    h.manager._start_for_input.assert_not_awaited()
    assert len(h.writes) == 1 and not h.worker.context_bindings


async def test_explicit_queue_keeps_original_configuration_preparation(
        boundary, input_type, monkeypatch, tmp_path):
    h = linked_owner(boundary, monkeypatch, tmp_path, active=False)
    h.args.pop('automaticDelivery')
    h.manager._start_for_input = AsyncMock(return_value=None)
    result = await h.manager.collaboration_input(h.session, h.args, h.guard, AsyncMock())
    assert result['accepted'] and result['mode'] == 'queue'
    h.manager._start_for_input.assert_awaited_once()
    assert len(h.writes) == 1 and h.writes[0]['operation'] == 'coordination.submit'
    assert 'configuration_if_idle' not in h.writes[0]
