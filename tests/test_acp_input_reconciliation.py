"""Tests for Constellation ACP input receipt reconciliation, real wire shapes, and archive guard."""
from __future__ import annotations

from types import SimpleNamespace
import sys
import uuid

import pytest

from amplifier_web.acp_participant import ACPParticipant, INSTANCE
from amplifier_web.errors import AppError
from amplifier_web.external_queue import _observe, _reconcile_lost_observe
from amplifier_web.service import AppService
from test_service import Runtime


class FakeConnection:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []

    async def ext_method(self, method: str, params: dict):
        self.calls.append((method, params))
        return await self.handler(method, params)


def _participant_with_meta(handler, *, steering_meta=None, instance_meta=None):
    p = ACPParticipant(
        {'id': 'soren', 'label': 'Soren', 'command': 'true'},
        '/tmp',
        update=lambda _u: None,
        permission=lambda *_a, **_k: None,
    )
    p.connection = FakeConnection(handler)
    p.session_id = 'acp-sess-1'
    p._active_prompt_id = 42
    p.initialization_metadata = {
        'steering': steering_meta if steering_meta is not None else {
            'supported': True,
            'version': 1,
            'idleBehavior': ['promptRequired'],
            'receiptsMethod': '_session/input_receipts',
            'acknowledgeMethod': '_session/acknowledge_inputs',
        },
        INSTANCE: instance_meta if instance_meta is not None else {
            'inputContinuity': {'awareness': {'version': 1, 'activeOnly': True, 'promptIdRequired': True}},
        },
    }
    return p


async def test_acp_participant_input_receipts_and_acknowledge_wire_contract():
    async def handler(method, params):
        if method == 'session/input_receipts':
            assert params == {'sessionId': 'acp-sess-1'}
            return {'inputReceipts': [
                {'inputId': 'in-1', 'state': 'incorporated', 'recorded': True, 'reconciled': False},
            ]}
        if method == 'session/acknowledge_inputs':
            assert params == {
                'sessionId': 'acp-sess-1',
                'disposition': 'proceed_without_replay',
                'inputIds': ['in-1'],
            }
            return {'inputReceipts': [
                {'inputId': 'in-1', 'state': 'incorporated', 'recorded': True, 'reconciled': True},
            ]}
        raise AssertionError(f'Unexpected method {method}')

    p = _participant_with_meta(handler)
    assert p.supports_input_receipts is True
    receipts = await p.input_receipts()
    assert receipts == [{'inputId': 'in-1', 'state': 'incorporated', 'recorded': True, 'reconciled': False}]
    acked = await p.acknowledge_inputs(['in-1'])
    assert acked == [{'inputId': 'in-1', 'state': 'incorporated', 'recorded': True, 'reconciled': True}]

    with pytest.raises(ValueError, match='between 1 and 256'):
        await p.acknowledge_inputs([])
    with pytest.raises(ValueError, match='between 1 and 256'):
        await p.acknowledge_inputs([''])

    # Missing version == 1 or missing method declarations disables input_receipts cleanly.
    for bad_meta in (
        {'supported': True},
        {'supported': True, 'version': 2, 'receiptsMethod': '_session/input_receipts', 'acknowledgeMethod': '_session/acknowledge_inputs'},
    ):
        plain = _participant_with_meta(handler, steering_meta=bad_meta)
        assert plain.supports_input_receipts is False
        assert await plain.input_receipts() is None
        assert await plain.acknowledge_inputs(['in-1']) is None
        assert plain.connection.calls == []


async def test_observe_handles_real_constellation_prompt_required_and_rejects_mismatched_ids():
    # Real Constellation Runtime / Instance promptRequired wire shape: no _meta.steering at all.
    async def handler_real_pr(_method, _params):
        return {'outcome': 'promptRequired', 'reason': 'noRunningTurn'}

    p = _participant_with_meta(handler_real_pr)
    res = await p.observe('Follow-up', input_id='in-pr')
    assert res['status'] == 'promptRequired'
    assert res['outcome'] == 'promptRequired'

    # Present but mismatched _meta.steering.inputId MUST still be rejected even on promptRequired.
    async def handler_mismatched_pr(_method, _params):
        return {'outcome': 'promptRequired', '_meta': {'steering': {'inputId': 'wrong-id'}}}

    with pytest.raises(ValueError, match='awareness input identity'):
        await _participant_with_meta(handler_mismatched_pr).observe('Follow-up', input_id='in-pr')

    # injected without _meta.steering.inputId MUST still be rejected.
    async def handler_unconfirmed_injected(_method, _params):
        return {'outcome': 'injected'}

    with pytest.raises(ValueError, match='awareness input identity'):
        await _participant_with_meta(handler_unconfirmed_injected).observe('Follow-up', input_id='in-inj')

    # Conflicting status and outcome MUST be rejected.
    async def handler_conflict(_method, _params):
        return {'status': 'injected', 'outcome': 'promptRequired', '_meta': {'steering': {'inputId': 'in-c'}}}

    with pytest.raises(ValueError, match='conflicting'):
        await _participant_with_meta(handler_conflict).observe('Follow-up', input_id='in-c')


async def test_reconcile_lost_observe_honors_real_runtime_states_and_recorded_uncertainty():
    # 1. Recorded incorporation -> accepted, WITHOUT auto-acknowledging during turn.
    async def handler_recorded(_method, _params):
        return {'inputReceipts': [{'inputId': 'in-1', 'state': 'incorporated', 'recorded': True, 'reconciled': False}]}

    p_rec = _participant_with_meta(handler_recorded)
    assert await _reconcile_lost_observe(p_rec, 'in-1') == {'status': 'injected', 'reconciled': True}
    assert [m for m, _ in p_rec.connection.calls] == ['session/input_receipts']

    # 2. Unrecorded incorporation (recorded=False) is quarantined uncertainty -> stays None (unknown).
    async def handler_unrecorded(_method, _params):
        return {'inputReceipts': [{'inputId': 'in-unrec', 'state': 'incorporated', 'recorded': False, 'reconciled': False}]}

    p_unrec = _participant_with_meta(handler_unrecorded)
    assert await _reconcile_lost_observe(p_unrec, 'in-unrec') is None
    assert [m for m, _ in p_unrec.connection.calls] == ['session/input_receipts']

    # 3. Terminal notAccepted -> maps to failed.
    async def handler_not_accepted(_method, _params):
        return {'inputReceipts': [{'inputId': 'in-na', 'state': 'notAccepted', 'recorded': False, 'reconciled': False}]}

    assert await _reconcile_lost_observe(_participant_with_meta(handler_not_accepted), 'in-na') == {
        'status': 'failed', 'reconciled': True,
    }

    # 4. unknown, in-flight (received/submitted/remoteQueued), or missing -> stays None (never replays).
    for state in ('unknown', 'received', 'submitted', 'remoteQueued'):
        async def handler_state(_method, _params, st=state):
            return {'inputReceipts': [{'inputId': 'in-u', 'state': st, 'recorded': False, 'reconciled': False}]}

        assert await _reconcile_lost_observe(_participant_with_meta(handler_state), 'in-u') is None
        assert await _reconcile_lost_observe(_participant_with_meta(handler_state), 'in-missing') is None


async def test_external_queue_observe_reconciles_lost_reply_requeues_real_prompt_required_and_blocks_archived(tmp_path, monkeypatch):
    data_dir = tmp_path / 'unified-home'
    amp_home = tmp_path / 'amp-home'
    ws = tmp_path / 'workspace'
    for folder in (data_dir, amp_home, ws):
        folder.mkdir()
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(data_dir))
    monkeypatch.setenv('AMPLIFIER_HOME', str(amp_home))

    app = AppService(data_dir, Runtime(), workspace=str(ws))
    app.server_config = {'externalAgents': [{'id': 'soren', 'label': 'Soren', 'command': sys.executable, 'args': []}]}
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'externalAgentId': 'soren'})
        sid = created['result']['sessionId']
        session = app._session(sid, hydrate=True)
        in_id = str(uuid.uuid4())
        session['messages'].append({
            'id': 'u-steer', 'role': 'user', 'text': 'Steer update',
            'inputId': in_id, 'delivery': {'status': 'sending'},
            'externalSteering': {'activeInputId': 'turn-1', 'status': 'sending'},
        })

        # 1. Steering timeout -> _session/input_receipts proves recorded incorporation -> accepted.
        async def handler_lost_then_recorded(method, _params):
            if method == 'session/steering':
                raise TimeoutError('lost reply')
            return {'inputReceipts': [{'inputId': in_id, 'state': 'incorporated', 'recorded': True, 'reconciled': False}]}

        p = _participant_with_meta(handler_lost_then_recorded)
        await _observe(app, sid, SimpleNamespace(participant=p), {'id': in_id, 'text': 'Steer update'}, {'queueSteering': True}, 0)
        msg = next(m for m in app._session(sid, hydrate=True)['messages'] if m.get('inputId') == in_id)
        assert msg['delivery']['status'] == 'accepted'
        assert msg['externalSteering']['status'] == 'accepted'
        assert [m for m, _ in p.connection.calls] == ['session/steering', 'session/input_receipts']

        # 2. Real Constellation Runtime promptRequired (no _meta) -> cleanly restored to waiting FIFO queue.
        in_id_2 = str(uuid.uuid4())
        session = app._session(sid, hydrate=True)
        session['messages'].append({
            'id': 'u-steer-2', 'role': 'user', 'text': 'Deferred follow-up',
            'inputId': in_id_2, 'delivery': {'status': 'sending'},
            'externalSteering': {'activeInputId': 'turn-1', 'status': 'sending'},
        })

        async def handler_real_pr(_method, _params):
            return {'outcome': 'promptRequired', 'reason': 'noMatchingActivePrompt'}

        p2 = _participant_with_meta(handler_real_pr)
        captured2 = {'queueSteering': True, 'queueParticipant': 'soren'}
        await _observe(app, sid, SimpleNamespace(participant=p2), {'id': in_id_2, 'text': 'Deferred follow-up'}, captured2, 0)
        session = app._session(sid, hydrate=True)
        assert all(m.get('inputId') != in_id_2 for m in session['messages'])
        assert session['_queuedMessageInputs'][in_id_2]['queueSteering'] is False

        # 3. Real promptRequired after Stop (interruptionRevision changed) -> marked failed, NOT re-queued.
        in_id_3 = str(uuid.uuid4())
        session = app._session(sid, hydrate=True)
        session['interruptionRevision'] = 1
        session['messages'].append({
            'id': 'u-steer-3', 'role': 'user', 'text': 'Stopped follow-up',
            'inputId': in_id_3, 'delivery': {'status': 'sending'},
            'externalSteering': {'activeInputId': 'turn-1', 'status': 'sending'},
        })
        await _observe(app, sid, SimpleNamespace(participant=p2), {'id': in_id_3, 'text': 'Stopped follow-up'}, {'queueSteering': True}, 0)
        msg3 = next(m for m in app._session(sid, hydrate=True)['messages'] if m.get('inputId') == in_id_3)
        assert msg3['delivery']['status'] == 'failed'
        assert msg3['externalSteering']['status'] == 'failed'

        # 4. conversationOrganization.archived blocks participant membership edits on the host.
        app._state.setdefault('conversationOrganization', {}).setdefault('archived', {})[sid] = True
        with pytest.raises(AppError, match='cannot change participants') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'includeLocalAgent': True})
        assert exc.value.status == 409
    finally:
        await app.close()
