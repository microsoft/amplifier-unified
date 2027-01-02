"""Tests for Constellation ACP input receipt reconciliation, restored attention tickets, and archive guard."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys
import uuid

import pytest

from amplifier_web.acp_participant import ACPParticipant, ATTENTION, INSTANCE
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

    # Without advertised methods, both helpers return None cleanly without issuing wire calls.
    plain = _participant_with_meta(handler, steering_meta={'supported': True})
    assert plain.supports_input_receipts is False
    assert await plain.input_receipts() is None
    assert await plain.acknowledge_inputs(['in-1']) is None
    assert plain.connection.calls == []


async def test_observe_accepts_constellation_outcome_and_restored_attention_ticket():
    async def handler(method, params):
        assert method == 'session/steering'
        assert params['sessionId'] == 'acp-sess-1'
        return {
            'outcome': 'promptRequired',
            '_meta': {
                'steering': {'inputId': 'in-restored'},
                ATTENTION: {
                    'id': 'adm-1',
                    'ticketState': 'restored',
                    'expiresAt': 4102444800000,
                },
            },
        }

    p = _participant_with_meta(handler)
    result = await p.observe('Follow-up', input_id='in-restored')
    assert result['status'] == 'promptRequired'
    assert result['outcome'] == 'promptRequired'
    assert result['restoredAttention'] == {
        'id': 'adm-1',
        'ticketState': 'restored',
        'expiresAt': 4102444800000,
    }


async def test_reconcile_lost_observe_maps_receipt_states_without_replaying_unknown():
    # 1. Incorporated & unreconciled -> resolves to injected and acknowledges proceed_without_replay.
    async def handler_inc(method, params):
        if method == 'session/input_receipts':
            return {'inputReceipts': [{'inputId': 'in-1', 'state': 'incorporated', 'reconciled': False}]}
        return {'inputReceipts': [{'inputId': 'in-1', 'state': 'incorporated', 'reconciled': True}]}

    p_inc = _participant_with_meta(handler_inc)
    res_inc = await _reconcile_lost_observe(p_inc, 'in-1')
    assert res_inc == {'status': 'injected', 'reconciled': True}
    assert [m for m, _ in p_inc.connection.calls] == ['session/input_receipts', 'session/acknowledge_inputs']

    # 2. promptRequired -> resolves to promptRequired (no acknowledge needed).
    async def handler_pr(method, _params):
        return {'inputReceipts': [{'inputId': 'in-2', 'state': 'promptRequired', 'reconciled': False}]}

    p_pr = _participant_with_meta(handler_pr)
    assert await _reconcile_lost_observe(p_pr, 'in-2') == {'status': 'promptRequired', 'reconciled': True}
    assert [m for m, _ in p_pr.connection.calls] == ['session/input_receipts']

    # 3. unknown or missing -> returns None (stays unknown; never replays!).
    async def handler_unk(method, _params):
        return {'inputReceipts': [{'inputId': 'in-3', 'state': 'unknown', 'reconciled': False}]}

    p_unk = _participant_with_meta(handler_unk)
    assert await _reconcile_lost_observe(p_unk, 'in-3') is None
    assert await _reconcile_lost_observe(p_unk, 'in-missing') is None


async def test_external_queue_observe_reconciles_lost_reply_and_preserves_restored_ticket(tmp_path, monkeypatch):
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

        # Simulate steering timeout followed by _session/input_receipts proving incorporation.
        async def handler_lost_then_incorporated(method, _params):
            if method == 'session/steering':
                raise TimeoutError('lost reply')
            if method == 'session/input_receipts':
                return {'inputReceipts': [{'inputId': in_id, 'state': 'incorporated', 'reconciled': False}]}
            return {'inputReceipts': [{'inputId': in_id, 'state': 'incorporated', 'reconciled': True}]}

        p = _participant_with_meta(handler_lost_then_incorporated)
        turn = SimpleNamespace(participant=p)
        await _observe(app, sid, turn, {'id': in_id, 'text': 'Steer update'}, {'queueSteering': True}, 0)
        msg = next(m for m in app._session(sid, hydrate=True)['messages'] if m.get('inputId') == in_id)
        assert msg['delivery']['status'] == 'accepted'
        assert msg['externalSteering']['status'] == 'accepted'
        assert [m for m, _ in p.connection.calls] == [
            'session/steering', 'session/input_receipts', 'session/acknowledge_inputs',
        ]

        # Simulate promptRequired with Constellation Instance restored attention ticket.
        in_id_2 = str(uuid.uuid4())
        session = app._session(sid, hydrate=True)
        session['messages'].append({
            'id': 'u-steer-2', 'role': 'user', 'text': 'Deferred follow-up',
            'inputId': in_id_2, 'delivery': {'status': 'sending'},
            'externalSteering': {'activeInputId': 'turn-1', 'status': 'sending'},
        })

        async def handler_prompt_required(_method, _params):
            return {
                'outcome': 'promptRequired',
                '_meta': {
                    'steering': {'inputId': in_id_2},
                    ATTENTION: {'id': 'adm-9', 'ticketState': 'restored', 'expiresAt': 4102444800000},
                },
            }

        p2 = _participant_with_meta(handler_prompt_required)
        captured2 = {'queueSteering': True, 'queueParticipant': 'soren'}
        await _observe(app, sid, SimpleNamespace(participant=p2), {'id': in_id_2, 'text': 'Deferred follow-up'}, captured2, 0)
        session = app._session(sid, hydrate=True)
        assert all(m.get('inputId') != in_id_2 for m in session['messages'])
        restored_cap = session['_queuedMessageInputs'][in_id_2]
        assert restored_cap['queueSteering'] is False
        assert restored_cap['restoredAttention'] == {
            'id': 'adm-9', 'ticketState': 'restored', 'expiresAt': 4102444800000,
        }

        # Verify conversationOrganization.archived blocks participant membership edits on the host.
        app._state.setdefault('conversationOrganization', {}).setdefault('archived', {})[sid] = True
        with pytest.raises(AppError, match='cannot change participants') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'includeLocalAgent': True})
        assert exc.value.status == 409
    finally:
        await app.close()
