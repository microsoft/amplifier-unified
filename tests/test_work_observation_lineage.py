"""Tests for issue #1215: background-delegate scope capture, host-verified
derived amplifier-delegate observation lineage, real host WorkEffects checks,
and non-Work / human-followup diagnostics.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.collaboration import restore_owner
from amplifier_web.coordination_delivery import _valid_required, _work_reference
from amplifier_web.runtime import normalize_event
from amplifier_web.workspace_work_effects import applicability
from test_collaborative_workspaces import agent_action, app, generation, settled
from test_full_work_authority import save as save_access_mode
from test_work_effects import check as effect_check, tool_args, trusted_fixture
from test_work_invocation import (
    assert_available_commission,
    current_work,
    prepared_work,
    retained_bytes,
    transport,
)
from test_workspace_work import read as read_work, revise as revise_work, source as work_source


async def _emit_normalized(app, session_id, raw_event):
    normalized = normalize_event(raw_event, session_id)
    assert normalized is not None
    await app.on_runtime_event(*normalized)
    return normalized


async def _queue_and_settle_job(
    app,
    session,
    call_id,
    *,
    job_id='job-1',
    tool='delegate',
    outcome='returned',
    settle_job_id=None,
):
    event = {'type': 'job.queued', 'job_id': job_id, 'call_id': call_id, 'agent': 'qa'}
    if tool is not None:
        event['tool'] = tool
    await _emit_normalized(app, session['id'], event)
    if outcome is not None:
        await _emit_normalized(app, session['id'], {
            'type': f'job.{outcome}',
            'job_id': job_id if settle_job_id is None else settle_job_id,
            'call_id': call_id,
            'agent': 'qa',
        })


async def _wake_turn_with_delegate_obs(
    app,
    session,
    *,
    prev_gen,
    prev_inputs,
    new_gen,
    obs_id,
    call_id,
    active_job_ids=(),
    interruption=0,
    source='amplifier-delegate',
    delivery_gen=None,
):
    await _emit_normalized(app, session['id'], {
        'type': 'generation.finished', 'generation_id': prev_gen, 'input_ids': list(prev_inputs),
        'disposition': 'manager_turn_finished', 'active_job_ids': list(active_job_ids)})
    _, started = await _emit_normalized(app, session['id'], {
        'type': 'generation.started', 'generation_id': new_gen,
        'initial_input_id': obs_id, 'interruptionRevision': interruption})
    _, delivered = await _emit_normalized(app, session['id'], {
        'type': 'input.delivered', 'input_id': obs_id,
        'generation_id': new_gen if delivery_gen is None else delivery_gen,
        'delivery': 'new_turn', 'source': source, 'call_id': call_id,
        'interruptionRevision': interruption})
    return started, delivered


# ---------------------------------------------------------------------------
# Case 1A: Mid-turn derived observation obs_1 into active G1
# ---------------------------------------------------------------------------

async def test_case_1a_mid_turn_delegate_observation_preserves_work_coverage_and_stays_in_memory(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'case-1a')
    created, child = await assert_available_commission(app, owner, item, 'case-1a-commission')
    req_id = created['initialInputId']
    gen_id = child['collaborationGeneration']['id']

    await _queue_and_settle_job(app, child, 'call-qa-1', job_id='job-qa-1')
    norm_kind, norm_payload = await _emit_normalized(app, child['id'], {
        'type': 'input.delivered',
        'input_id': 'obs-qa-1',
        'generation_id': gen_id,
        'delivery': 'request_boundary',
        'source': 'amplifier-delegate',
        'call_id': 'call-qa-1',
        'interruptionRevision': child.get('interruptionRevision', 0),
    })
    assert norm_kind == 'runtime.status'
    assert norm_payload['source'] == 'amplifier-delegate'
    assert norm_payload['call_id'] == 'call-qa-1'

    assert set(child['collaborationGeneration']['inputIds']) == {req_id, 'obs-qa-1'}
    assert applicability(app.work_invocation, child) == (True, None)

    work = await current_work(app, child)
    required = work['required']
    assert required['status'] == 'available'
    assert required['coverage']['complete'] is True
    assert required['inputIds'] == sorted([req_id, 'obs-qa-1'])
    assert len(required['associationRequestIds']) == len(required['inputIds']) == 2
    assert required['workCount'] == 1
    assert _valid_required(required)
    assert _work_reference(work) == work

    args = tool_args()
    denied = await effect_check(app, child, args)
    assert denied['applicable'] is True and denied['allowed'] is False
    witness = trusted_fixture(child, required, args)
    allowed = await effect_check(app, child, args, witness)
    assert allowed['applicable'] is True and allowed['allowed'] is True
    assert allowed['effectAuthorized'] is False

    # Lineage is strictly in-memory: never exposed to browser projections or persisted to SQLite/view.json.
    assert '_workObservationLineage' in child
    assert '_workObservationLineage' not in app.session_state(child['id'])['sessions'][0]
    snapshot_row = next(row for row in app.browser_state()['sessions'] if row['id'] == child['id'])
    assert '_workObservationLineage' not in snapshot_row
    app._save(session_ids={child['id']})
    rows = app.db.execute('SELECT value FROM state_records WHERE kind="session" AND id=?', (child['id'],)).fetchall()
    for (encoded,) in rows:
        assert '_workObservationLineage' not in encoded
    from amplifier_web.session_projection import view_path
    vp = view_path(app.data_dir, child)
    if vp.exists():
        assert '_workObservationLineage' not in vp.read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# Case 1B: New turn G2 woken by obs_1 + child spawned from G2 + >8 flat hops
# ---------------------------------------------------------------------------

async def test_case_1b_new_turn_woken_by_observation_and_child_from_g2(app, monkeypatch):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'case-1b')
    created, child = await assert_available_commission(app, owner, item, 'case-1b-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    await _emit_normalized(app, child['id'], {
        'type': 'job.queued', 'job_id': 'job-1', 'call_id': 'call-1', 'agent': 'qa', 'tool': 'delegate'})
    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': ['job-1']})
    assert child['collaborationGeneration']['terminal'] is True
    await _emit_normalized(app, child['id'], {
        'type': 'job.returned', 'job_id': 'job-1', 'call_id': 'call-1', 'agent': 'qa'})

    _, g2_payload = await _emit_normalized(app, child['id'], {
        'type': 'generation.started', 'generation_id': 'gen-2',
        'initial_input_id': 'obs-1', 'call_id': 'call-1', 'interruptionRevision': 0})
    # Unused call_id is not forwarded on generation.started.
    assert 'call_id' not in g2_payload
    await _emit_normalized(app, child['id'], {
        'type': 'input.delivered', 'input_id': 'obs-1', 'generation_id': 'gen-2',
        'delivery': 'new_turn', 'source': 'amplifier-delegate', 'call_id': 'call-1',
        'interruptionRevision': 0})

    # Work applicability NEVER drops on G2.
    assert child['collaborationGeneration']['inputIds'] == ['obs-1']
    assert applicability(app.work_invocation, child) == (True, None)

    work_g2 = await current_work(app, child)
    req_g2 = work_g2['required']
    assert req_g2['status'] == 'available'
    assert req_g2['generationId'] == 'gen-2'
    assert req_g2['inputIds'] == ['obs-1']
    assert req_g2['coverage'] == {'complete': True, 'supportedInputIds': ['obs-1'], 'unsupportedInputs': []}
    assert len(req_g2['associationRequestIds']) == 1
    assert _valid_required(req_g2)
    assert _work_reference(work_g2) == work_g2

    args = tool_args()
    witness_g2 = trusted_fixture(child, req_g2, args)
    assert (await effect_check(app, child, args, witness_g2))['allowed'] is True

    # Native child spawned from G2 keeps Work scope via _childOrigin with inputIds=['obs-1'].
    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': 'owner-g2'}
    monkeypatch.setattr(app.runtime, 'workers', {child['id']: owner_row}, raising=False)
    child_binding = {
        '_runtimeSessionId': 'qa-child-from-g2',
        '_runtimeOwnerId': 'owner-g2',
        '_generationId': 'gen-2',
        '_inputBindings': [{'inputId': 'obs-1', 'clientId': None}],
        '_childOrigin': {
            'rootSessionId': child['id'],
            'runtimeSessionId': 'qa-child-from-g2',
            'generationId': 'gen-2',
            'inputIds': ['obs-1'],
            'runId': 'run-qa-g2',
            'interruptionRevision': 0,
            'executionRevision': child.get('executionRevision', 0),
            'configurationPendingRevision': child.get('configurationPendingRevision', 0),
            'taskBinding': {'id': None, 'revision': None, 'status': None},
        },
    }
    child_work = (await app.app_bridge('coordination.current', child_binding, child['id']))['work']
    assert child_work['required']['status'] == 'available'
    assert child_work['required']['inputIds'] == ['obs-1']
    assert _valid_required(child_work['required'])

    child_witness = trusted_fixture(child, child_work['required'], args)
    child_witness['origin']['runtimeSessionId'] = 'qa-child-from-g2'
    child_checked = await app.app_bridge('work.effect.check', {
        **args, **child_binding, '_workOrigin': child_witness}, child['id'])
    assert child_checked['applicable'] is True and child_checked['allowed'] is True


async def test_case_1b_flat_leaf_resolution_exceeds_eight_hops_and_cycle_guard(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'case-1b-ten-hops')
    created, child = await assert_available_commission(app, owner, item, 'case-1b-ten-hops-commission')
    req_id = created['initialInputId']
    prev_gen = child['collaborationGeneration']['id']
    prev_inputs = [req_id]

    # 10 sequential delegate-return hops stay covered cleanly via flat leaf snapshotting.
    for hop in range(1, 11):
        call_id = f'call-hop-{hop}'
        job_id = f'job-hop-{hop}'
        obs_id = f'obs-hop-{hop}'
        next_gen = f'gen-hop-{hop + 1}'
        await _queue_and_settle_job(app, child, call_id, job_id=job_id)
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=prev_gen, prev_inputs=prev_inputs,
            new_gen=next_gen, obs_id=obs_id, call_id=call_id)
        assert child['_workObservationLineage']['observations'][obs_id]['originInputIds'] == [req_id]
        assert app.work_invocation.resolve_input_lineage(obs_id, child) == [req_id]
        prev_gen = next_gen
        prev_inputs = [obs_id]

    req_final = (await current_work(app, child))['required']
    assert req_final['status'] == 'available'
    assert req_final['coverage']['complete'] is True
    assert req_final['inputIds'] == ['obs-hop-10']
    assert _valid_required(req_final)

    # Defensive cycle guard fails closed on corrupted observations.
    child['_workObservationLineage'] = {
        'interruptionRevision': 0, 'generations': {}, 'jobs': {},
        'observations': {
            'obs-a': {'source': 'amplifier-delegate', 'callId': 'c1', 'originInputIds': ['obs-b'], 'interruptionRevision': 0},
            'obs-b': {'source': 'amplifier-delegate', 'callId': 'c2', 'originInputIds': ['obs-a'], 'interruptionRevision': 0},
        },
    }
    assert app.work_invocation.resolve_input_lineage('obs-a', child) == ['obs-a']


# ---------------------------------------------------------------------------
# Case 2: Late follow-up delivered into G1 AFTER job.queued is NEVER dropped
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('followup_kind', ['human', 'untyped'])
async def test_followup_delivered_after_job_queued_is_preserved_in_obs_lineage(app, followup_kind):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, f'late-followup-{followup_kind}')
    created, child = await assert_available_commission(app, owner, item, f'late-followup-{followup_kind}-comm')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    # Queue job while G1 only has [req_id].
    await _emit_normalized(app, child['id'], {
        'type': 'job.queued', 'job_id': 'job-late-1', 'call_id': 'call-late-1',
        'agent': 'qa', 'tool': 'delegate'})

    # Deliver a follow-up into G1 AFTER job.queued while G1 is still non-terminal.
    followup_id = f'late-{followup_kind}-1'
    if followup_kind == 'human':
        await app.dispatch('conversation.send', {'sessionId': child['id'], 'text': 'Also change the header.'},
                           origin='ui', command_id=followup_id)
        await _emit_normalized(app, child['id'], {
            'type': 'input.delivered', 'input_id': followup_id, 'generation_id': g1_id,
            'delivery': 'request_boundary', 'interruptionRevision': 0})
    else:
        await agent_action(app, owner, 'coordination.send', {
            'sessionId': child['id'], 'text': 'Untyped mid-turn note.', 'mode': 'queue'}, followup_id)
        # Mark accepted in receipt (as host would on delivery) or deliver via input.delivered.
        receipt = app.collaboration.receipt(followup_id)
        receipt['delivery'] = 'accepted'
        app.collaboration.save(followup_id, receipt)
        await _emit_normalized(app, child['id'], {
            'type': 'input.delivered', 'input_id': followup_id, 'generation_id': g1_id,
            'delivery': 'request_boundary', 'interruptionRevision': 0})

    await _emit_normalized(app, child['id'], {
        'type': 'job.returned', 'job_id': 'job-late-1', 'call_id': 'call-late-1', 'agent': 'qa'})
    await _wake_turn_with_delegate_obs(
        app, child, prev_gen=g1_id, prev_inputs=[req_id, followup_id],
        new_gen='gen-late-2', obs_id='obs-late-1', call_id='call-late-1')

    # obs-late-1 resolves to BOTH [req_id, followup_id] -> G2 MUST fail closed!
    assert app.work_invocation.resolve_input_lineage('obs-late-1', child) == [req_id, followup_id]
    assert applicability(app.work_invocation, child) == (True, None)

    required = (await current_work(app, child))['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    expected_reason = 'human_followup_unreviewed' if followup_kind == 'human' else 'untyped_followup'
    assert required['coverage']['unsupportedInputs'] == [
        {'inputId': 'obs-late-1', 'reason': expected_reason}]

    decision = await effect_check(app, child, tool_args())
    assert decision['applicable'] is True
    assert decision['allowed'] is False
    assert decision['code'] == 'work_coverage_unavailable'


# ---------------------------------------------------------------------------
# Case 3: Fail-closed security invariants on host lineage
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('attack', [
    'forged_call_id',
    'unsettled_delegate_job',
    'wrong_producer_amplifier_child',
    'wrong_producer_custom_source',
    'mismatched_job_id_on_settle',
    'reused_conflicting_call_id',
    'wrong_generation_id_on_delivery',
    'host_stop',
    'promise_changed',
    'mixed_untyped_origin',
])
async def test_case_3_fail_closed_security_invariants(app, attack):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, f'sec-{attack}')
    created, child = await assert_available_commission(app, owner, item, f'sec-{attack}-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    if attack == 'forged_call_id':
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id],
            new_gen='gen-forged', obs_id='obs-forged', call_id='unknown-call')
        assert app.work_invocation.resolve_input_lineage('obs-forged', child) == ['obs-forged']
    elif attack == 'unsettled_delegate_job':
        await _queue_and_settle_job(app, child, 'call-unsettled', job_id='job-unsettled', outcome=None)
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id], new_gen='gen-unsettled',
            obs_id='obs-unsettled', call_id='call-unsettled', active_job_ids=['job-unsettled'])
        assert app.work_invocation.resolve_input_lineage('obs-unsettled', child) == ['obs-unsettled']
    elif attack == 'wrong_producer_amplifier_child':
        # Dead amplifier-child / kind='session' branch is removed -> fails closed.
        await _emit_normalized(app, child['id'], {
            'type': 'child.updated', 'sessionId': 'persistent-qa', 'callId': 'call-persistent',
            'agent': 'qa', 'status': 'starting', 'persistent': True})
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id], new_gen='gen-child-src',
            obs_id='obs-child-src', call_id='call-persistent', source='amplifier-child')
        assert app.work_invocation.resolve_input_lineage('obs-child-src', child) == ['obs-child-src']
    elif attack == 'wrong_producer_custom_source':
        await _queue_and_settle_job(app, child, 'call-custom', job_id='job-custom')
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id], new_gen='gen-custom-src',
            obs_id='obs-custom-src', call_id='call-custom', source='other-producer')
        assert app.work_invocation.resolve_input_lineage('obs-custom-src', child) == ['obs-custom-src']
    elif attack == 'mismatched_job_id_on_settle':
        await _queue_and_settle_job(
            app, child, 'call-mismatch', job_id='job-real', settle_job_id='job-wrong')
        assert child['_workObservationLineage']['jobs']['call-mismatch']['settled'] is False
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id], new_gen='gen-mismatch',
            obs_id='obs-mismatch', call_id='call-mismatch')
        assert app.work_invocation.resolve_input_lineage('obs-mismatch', child) == ['obs-mismatch']
    elif attack == 'reused_conflicting_call_id':
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-dup-1', 'call_id': 'call-dup', 'agent': 'qa', 'tool': 'delegate'})
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-dup-2', 'call_id': 'call-dup', 'agent': 'qa', 'tool': 'delegate'})
        assert child['_workObservationLineage']['jobs']['call-dup']['conflicted'] is True
        await _emit_normalized(app, child['id'], {
            'type': 'job.returned', 'job_id': 'job-dup-1', 'call_id': 'call-dup', 'agent': 'qa'})
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id], new_gen='gen-dup',
            obs_id='obs-dup', call_id='call-dup')
        assert app.work_invocation.resolve_input_lineage('obs-dup', child) == ['obs-dup']
    elif attack == 'wrong_generation_id_on_delivery':
        await _queue_and_settle_job(app, child, 'call-wrong-gen', job_id='job-wrong-gen')
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id], new_gen='gen-actual',
            obs_id='obs-wrong-gen', call_id='call-wrong-gen', delivery_gen='gen-other')
        assert app.work_invocation.resolve_input_lineage('obs-wrong-gen', child) == ['obs-wrong-gen']
    elif attack in {'host_stop', 'promise_changed'}:
        await _queue_and_settle_job(app, child, 'call-valid', job_id='job-valid')
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen=g1_id, prev_inputs=[req_id],
            new_gen='gen-2', obs_id='obs-valid', call_id='call-valid')
        assert (await current_work(app, child))['required']['status'] == 'available'
        if attack == 'host_stop':
            await app.dispatch('conversation.stop', {'sessionId': child['id']}, command_id='stop-lineage')
            assert app.work_invocation.resolve_input_lineage('obs-valid', child) == ['obs-valid']
        else:
            current_item = (await read_work(app, owner, item['id']))['item']
            await revise_work(app, owner, current_item, 'revise-after-obs',
                              source=work_source(app, owner, 'Updated constraint after obs.'),
                              constraints=['Updated constraint after obs.'])
    elif attack == 'mixed_untyped_origin':
        untyped_id = 'untyped-mixed'
        queued = await agent_action(app, owner, 'coordination.send', {
            'sessionId': child['id'], 'text': 'Untyped follow-up.', 'mode': 'queue'}, untyped_id)
        assert queued['delivery'] == 'queued'
        await _emit_normalized(app, child['id'], {
            'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
            'disposition': 'manager_turn_finished', 'active_job_ids': []})
        await app.on_runtime_event('runtime.status', {'sessionId': child['id'], 'status': 'idle'})
        await settled(app, untyped_id, 'accepted')
        await generation(app, child, 'gen-mixed', [req_id, untyped_id])
        await _queue_and_settle_job(app, child, 'call-mixed', job_id='job-mixed')
        await _wake_turn_with_delegate_obs(
            app, child, prev_gen='gen-mixed', prev_inputs=[req_id, untyped_id],
            new_gen='gen-from-mixed', obs_id='obs-mixed', call_id='call-mixed')

    before = retained_bytes(app)
    required = (await current_work(app, child))['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    if attack == 'mixed_untyped_origin':
        assert required['coverage']['unsupportedInputs'][0]['reason'] == 'untyped_followup'

    decision = await effect_check(app, child, tool_args())
    assert decision['applicable'] is True
    assert decision['allowed'] is False
    assert decision['effectAuthorized'] is False
    assert retained_bytes(app) == before


async def test_host_lineage_256_eviction_and_clearing_on_runtime_ended_and_restore_owner(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'evict-clear')
    created, child = await assert_available_commission(app, owner, item, 'evict-clear-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    # Queue and settle 257 distinct jobs + observations to trigger 256-entry eviction on host.
    for i in range(257):
        await _queue_and_settle_job(app, child, f'call-ev-{i}', job_id=f'job-ev-{i}')
        await _emit_normalized(app, child['id'], {
            'type': 'input.delivered', 'input_id': f'obs-ev-{i}', 'generation_id': g1_id,
            'delivery': 'request_boundary', 'source': 'amplifier-delegate', 'call_id': f'call-ev-{i}',
            'interruptionRevision': 0})

    lineage = child['_workObservationLineage']
    assert len(lineage['jobs']) == 256
    assert 'call-ev-0' not in lineage['jobs']
    assert 'call-ev-256' in lineage['jobs']
    assert len(lineage['observations']) == 256
    assert 'obs-ev-0' not in lineage['observations']
    assert 'obs-ev-256' in lineage['observations']
    # Evicted observation fails closed; retained observation resolves.
    assert app.work_invocation.resolve_input_lineage('obs-ev-0', child) == ['obs-ev-0']
    assert app.work_invocation.resolve_input_lineage('obs-ev-256', child) == [req_id]

    # Paused runtime.ended preserves lineage; non-paused runtime.ended clears it.
    await app.on_runtime_event('runtime.ended', {
        'sessionId': child['id'], 'rootSessionId': child['id'], 'status': 'paused'})
    assert '_workObservationLineage' in child
    await app.on_runtime_event('runtime.ended', {
        'sessionId': child['id'], 'rootSessionId': child['id'], 'status': 'stopped'})
    assert '_workObservationLineage' not in child

    # Re-establish lineage, then verify restore_owner() clears it on host restart.
    await generation(app, child, 'gen-after-end', [req_id])
    await _queue_and_settle_job(app, child, 'call-restart', job_id='job-restart')
    await _emit_normalized(app, child['id'], {
        'type': 'input.delivered', 'input_id': 'obs-restart', 'generation_id': 'gen-after-end',
        'delivery': 'request_boundary', 'source': 'amplifier-delegate', 'call_id': 'call-restart',
        'interruptionRevision': 0})
    assert app.work_invocation.resolve_input_lineage('obs-restart', child) == [req_id]
    restore_owner(child, 'new-host-instance')
    assert '_workObservationLineage' not in child
    assert app.work_invocation.resolve_input_lineage('obs-restart', child) == ['obs-restart']


# ---------------------------------------------------------------------------
# Case 4: Preserve main's Ask-mode applicability for standalone human follow-ups
#         while mixed commissioned + human follow-up stays fail-closed in Ask
# ---------------------------------------------------------------------------

async def test_case_4_standalone_human_followup_preserves_main_applicability(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'human-standalone')
    created, child = await assert_available_commission(app, owner, item, 'human-standalone-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': []})
    await app.on_runtime_event('runtime.status', {'sessionId': child['id'], 'status': 'idle'})

    human_cmd = 'human-standalone-cmd'
    await app.dispatch('conversation.send', {'sessionId': child['id'], 'text': 'Please also add a footer.'},
                       origin='ui', command_id=human_cmd)
    await generation(app, child, 'gen-human-standalone', [human_cmd])

    # Standalone human follow-up preserves main's applicability: ordinary permissions govern (no Ask dead-end).
    assert applicability(app.work_invocation, child) == (False, None)
    ask_decision = await effect_check(app, child, tool_args())
    assert ask_decision['applicable'] is False
    assert ask_decision['allowed'] is True
    assert ask_decision['effectAuthorized'] is False

    required = (await current_work(app, child))['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    assert required['reason'] == 'No commissioned Work applies to this invocation; ordinary permissions govern.'
    assert _valid_required(required)


async def test_case_4_mixed_commissioned_and_human_followup_ask_fail_closed_vs_full_allowed(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'human-mixed')
    created, child = await assert_available_commission(app, owner, item, 'human-mixed-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': []})
    await app.on_runtime_event('runtime.status', {'sessionId': child['id'], 'status': 'idle'})

    human_cmd = 'human-mixed-cmd'
    await app.dispatch('conversation.send', {'sessionId': child['id'], 'text': 'Please also add a footer.'},
                       origin='ui', command_id=human_cmd)
    human_msg = next(m for m in child['messages'] if m.get('inputId') == human_cmd)
    assert human_msg['inputOrigin'] == 'ui'

    await generation(app, child, 'gen-human-mixed', [req_id, human_cmd])
    assert applicability(app.work_invocation, child) == (True, None)

    required = (await current_work(app, child))['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    assert {'inputId': human_cmd, 'reason': 'human_followup_unreviewed'} in required['coverage']['unsupportedInputs']

    ask_decision = await effect_check(app, child, tool_args())
    assert ask_decision['applicable'] is True
    assert ask_decision['allowed'] is False
    assert ask_decision['code'] == 'work_coverage_unavailable'

    await save_access_mode(app, child, mode='full', identity='full-human-mixed')
    full_decision = await effect_check(app, child, tool_args())
    assert full_decision['applicable'] is True
    assert full_decision['allowed'] is True
    assert full_decision['effectAuthorized'] is False


# ---------------------------------------------------------------------------
# Case 5: Worker JOB_CALL strict fail-closed + REAL host WorkEffects.check()
# ---------------------------------------------------------------------------

async def _setup_worker_child_fixture(tmp_path, monkeypatch, *, session_id='root', transport_bridge=None):
    from amplifier_foundation.bundle import Bundle, BundleModuleResolver
    from amplifier_foundation.session.activation import ActivationGate
    from amplifier_module_loop_live.runtime import Runtime
    from amplifier_web.app_guidance import install_app_access
    from amplifier_web.host.approvals import Approvals
    from amplifier_web.host.children import install_children
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.runtime_worker import Worker
    import amplifier_web.runtime_worker as runtime_worker

    monkeypatch.setattr(runtime_worker, 'publish', lambda data: None)
    spec = importlib.util.spec_from_file_location(
        'bg_delegate_fixture', Path(__file__).parent / 'fixtures/standalone_children_probe.py')
    fixture = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, fixture)
    spec.loader.exec_module(fixture)

    plan = {'session': {'orchestrator': {'module': 'loop-live'}, 'context': {'module': 'context-simple'}},
            'agents': {'worker': {'instruction': 'Run QA checks'}}}
    paths = {name: Path(importlib.util.find_spec('amplifier_module_' + name.replace('-', '_')).origin).parent
             for name in ('loop-live', 'context-simple')}
    prepared = fixture.ProbePrepared(
        plan, BundleModuleResolver(paths),
        Bundle(name='fixture', session=plan['session'], agents=plan['agents']))
    approvals = Approvals(None, AsyncMock(return_value='deny'))
    parent = await prepared.create_session(session_id=session_id, approval_system=approvals)
    parent.coordinator.register_capability('session.working_dir', str(tmp_path))
    parent.coordinator.get('orchestrator').jobs = {}

    worker = Worker()
    worker.session = parent
    worker.runtime = Runtime(session_id, observer=worker.observe)
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()
    worker.start_config = {'interruptionRevision': 0, 'executionRevision': 0, 'configurationPendingRevision': 0}
    worker.context_bindings = {'input-parent-1': {'clientId': 'browser-1', 'targets': []}}
    worker.context_inputs = ['input-parent-1']

    bridge_calls = []

    async def default_bridge(operation, args):
        bridge_calls.append((operation, deepcopy(args)))
        if transport_bridge is not None:
            return await transport_bridge(operation, args)
        if operation == 'work.effect.check':
            return {'applicable': False, 'allowed': True, 'effectAuthorized': False}
        return {'accepted': True}

    worker.bridge = default_bridge
    await install_app_access(parent.coordinator, worker.app_access_bridge(parent.coordinator), execution_role='root')
    registry = await install_children(parent, prepared, worker.runtime, SessionStore(tmp_path / 'children'), approvals)
    return fixture, parent, worker, registry, bridge_calls


@pytest.mark.parametrize('access_mode', ['ask', 'full'])
async def test_case_5_background_delegate_race_against_real_host_work_effects(app, tmp_path, monkeypatch, access_mode):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    from amplifier_module_loop_live.scope import JOB_CALL

    owner = app.state['sessions'][0]
    if access_mode == 'full':
        inputs = list(owner['collaborationGeneration']['inputIds'])
        await _emit_normalized(app, owner['id'], {
            'type': 'generation.finished', 'generation_id': owner['collaborationGeneration']['id'],
            'input_ids': inputs, 'disposition': 'manager_turn_finished', 'active_job_ids': []})
        await app.on_runtime_event('runtime.status', {'sessionId': owner['id'], 'status': 'idle'})
        await save_access_mode(app, owner, scope='app', mode='full', identity='case-5-full-app')
        await generation(app, owner, 'full-owner-gen-case-5', inputs)

    item = await prepared_work(app, owner, f'case-5-real-host-{access_mode}')
    created, child = await assert_available_commission(app, owner, item, f'case-5-real-host-{access_mode}-comm')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']
    g1_required = (await current_work(app, child))['required']
    assert g1_required['status'] == 'available'

    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': f'owner-real-bg-{access_mode}'}
    monkeypatch.setattr(app.runtime, 'workers', {child['id']: owner_row}, raising=False)

    witness_box = {'witness': None}

    async def real_host_bridge(operation, args):
        forwarded = dict(args)
        forwarded['_runtimeOwnerId'] = owner_row['runtimeOwnerId']
        if operation == 'work.effect.check' and witness_box['witness'] is not None:
            forwarded['_workOrigin'] = deepcopy(witness_box['witness'])
        return await app.app_bridge(operation, forwarded, child['id'])

    fixture, parent, worker, registry, bridge_calls = await _setup_worker_child_fixture(
        tmp_path, monkeypatch, session_id=child['id'], transport_bridge=real_host_bridge)
    worker.context_bindings = {req_id: {'clientId': None, 'targets': []}}
    worker.context_inputs = [req_id]

    try:
        # Mirror G1 and job.queued on both worker and real host.
        await worker.runtime.emit('generation.started', generation_id=g1_id, initial_input_id=req_id)
        await worker.runtime.emit('input.delivered', input_id=req_id)
        await worker.runtime.emit('job.queued', job_id='job-bg-1', call_id='call-bg-1', tool='delegate')
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-bg-1', 'call_id': 'call-bg-1',
            'agent': 'worker', 'tool': 'delegate'})
        assert worker.job_assignments['call-bg-1']['assignment']['generationId'] == g1_id
        assert worker.job_assignments['call-bg-1']['assignment']['inputIds'] == [req_id]
        assert worker.job_assignments['call-bg-1']['jobId'] == 'job-bg-1'
        assert worker.job_assignments['call-bg-1']['tool'] == 'delegate'
        assert worker.job_assignments['call-bg-1']['conflicted'] is False

        # Parent finishes G1 on BOTH worker and real host BEFORE the background delegate runs check/spawn.
        await worker.runtime.emit('generation.finished', disposition='manager_turn_finished', text='waiting')
        await _emit_normalized(app, child['id'], {
            'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
            'disposition': 'manager_turn_finished', 'active_job_ids': ['job-bg-1']})
        assert worker.runtime.generation is None
        assert child['collaborationGeneration']['terminal'] is True

        effect_check_cap = parent.coordinator.get_capability('web.work_effect_check')
        parent.coordinator._tool_dispatch_contexts = {asyncio.current_task(): {'tool_call_id': 'call-bg-1'}}
        delegate_input = {'agent': 'worker', 'instruction': 'Run QA'}
        job_token = JOB_CALL.set('call-bg-1')
        try:
            if access_mode == 'ask':
                # Ask mode without witness -> REAL host WorkEffects.check() enforces Work coverage and denies!
                denied_no_witness = await effect_check_cap('delegate', delegate_input)
                assert denied_no_witness['applicable'] is True
                assert denied_no_witness['allowed'] is False
                assert denied_no_witness['code'] == 'work_coverage_unavailable'

                # Ask mode with exact G1 witness -> REAL host WorkEffects.check() AND work.invocation.revalidate allow!
                witness_box['witness'] = trusted_fixture(
                    child, g1_required,
                    {'toolName': 'delegate', 'toolInput': delegate_input, 'toolCallId': 'call-bg-1'})
                revalidated = await parent.coordinator.get_capability('web.app_access.bridge')(
                    'work.invocation.revalidate', {'version': g1_required['version']})
                assert revalidated['current'] is True
                assert revalidated['effectAuthorized'] is False

                allowed = await effect_check_cap('delegate', delegate_input)
                assert allowed['applicable'] is True
                assert allowed['allowed'] is True
                assert allowed['effectAuthorized'] is False
                assert allowed['requiredVersion'] == g1_required['version']
            else:
                # Full mode allows background delegate pre-spawn check on REAL host without witness.
                allowed = await effect_check_cap('delegate', delegate_input)
                assert allowed['applicable'] is True
                assert allowed['allowed'] is True
                assert allowed['effectAuthorized'] is False

            # Non-delegate tool after G1 finishes is STILL rejected by REAL host even with valid JOB_CALL!
            witness_box['witness'] = trusted_fixture(
                child, g1_required,
                {'toolName': 'write_file', 'toolInput': {'file_path': 'x.txt', 'content': 'y'}, 'toolCallId': 'call-bg-1'})
            rejected_non_delegate = await effect_check_cap('write_file', {'file_path': 'x.txt', 'content': 'y'})
            assert rejected_non_delegate['allowed'] is False
            assert rejected_non_delegate['code'] == 'work_execution_scope_invalid'

            # Spawn child while G2 starts during SharedSessionStore.acquire_async;
            # child inherits G1 and passes REAL host coordination.current & work.effect.check!
            captured_child_results = []

            async def child_execute(self, prompt, context, providers, tools, hooks, coordinator):
                bridge = coordinator.get_capability('web.app_access.bridge')
                cur = await bridge('coordination.current', {})
                captured_child_results.append(('current', deepcopy(cur)))
                child_write_args = {
                    'toolName': 'write_file',
                    'toolInput': {'file_path': 'out.txt', 'content': 'ok'},
                    'toolCallId': 'child-write-1',
                }
                if access_mode == 'ask':
                    child_witness = trusted_fixture(child, cur['work']['required'], child_write_args)
                    child_witness['origin']['runtimeSessionId'] = coordinator.session_id
                    witness_box['witness'] = child_witness
                else:
                    witness_box['witness'] = None
                child_check = await bridge('work.effect.check', child_write_args)
                captured_child_results.append(('effect', deepcopy(child_check)))
                return 'qa-ok'

            monkeypatch.setattr(fixture.FiniteOrchestrator, 'execute', child_execute)
            entered_acquire, release_acquire = asyncio.Event(), asyncio.Event()
            original_acquire = SharedSessionStore.acquire_async

            async def slow_acquire(self_store, *a, **kw):
                entered_acquire.set()
                await release_acquire.wait()
                return await original_acquire(self_store, *a, **kw)

            monkeypatch.setattr(SharedSessionStore, 'acquire_async', slow_acquire)
            parent.coordinator.register_capability('web.execution.suspension', SimpleNamespace(
                home=tmp_path / 'susp', binding={'kind': 'test'}, runtime=worker.runtime,
                stop_revision=0, interruption_revision=0,
                check=lambda: None, check_writer=lambda: None, requested=lambda: False,
                register_child=lambda ref: None))

            spawn_task = asyncio.create_task(registry.spawn('worker', 'Run QA', parent, sub_session_id='qa-child'))
            try:
                await asyncio.wait_for(entered_acquire.wait(), 10)
                await worker.runtime.emit('generation.started', generation_id='gen-parent-2', initial_input_id='input-parent-2')
                await worker.runtime.emit('input.delivered', input_id='input-parent-2')
                release_acquire.set()
                result = await asyncio.wait_for(spawn_task, 20)
                assert result['output'] == 'qa-ok'
                child_cur = dict(captured_child_results)['current']
                child_eff = dict(captured_child_results)['effect']
                assert child_cur['work']['required']['status'] == 'available'
                assert child_cur['work']['required']['generationId'] == g1_id
                assert child_cur['work']['required']['inputIds'] == [req_id]
                assert child_eff['applicable'] is True and child_eff['allowed'] is True
            finally:
                release_acquire.set()
                if not spawn_task.done():
                    spawn_task.cancel()
                    await asyncio.gather(spawn_task, return_exceptions=True)
        finally:
            JOB_CALL.reset(job_token)
            parent.coordinator._tool_dispatch_contexts.clear()
            parent.coordinator.register_capability('web.execution.suspension', None)
    finally:
        await parent.cleanup()


@pytest.mark.parametrize('rejection', [
    'unverified_call_id',
    'non_delegate_tool_call',
    'non_delegate_queued_tool',
    'settled_job',
    'host_stop',
])
async def test_case_5_real_host_rejects_unverified_settled_stopped_or_non_delegate_after_g1_finishes(
    app, monkeypatch, rejection,
):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, f'host-rej-{rejection}')
    created, child = await assert_available_commission(app, owner, item, f'host-rej-{rejection}-comm')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']
    g1_required = (await current_work(app, child))['required']
    await save_access_mode(app, child, mode='full', identity=f'full-rej-{rejection}')

    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': 'owner-rej'}
    monkeypatch.setattr(app.runtime, 'workers', {child['id']: owner_row}, raising=False)

    if rejection == 'non_delegate_queued_tool':
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-r', 'call_id': 'call-r', 'agent': 'qa', 'tool': 'bash'})
    elif rejection in {'non_delegate_tool_call', 'settled_job', 'host_stop'}:
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-r', 'call_id': 'call-r', 'agent': 'qa', 'tool': 'delegate'})

    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': ['job-r']})

    if rejection == 'settled_job':
        await _emit_normalized(app, child['id'], {
            'type': 'job.returned', 'job_id': 'job-r', 'call_id': 'call-r', 'agent': 'qa'})
    elif rejection == 'host_stop':
        await app.dispatch('conversation.stop', {'sessionId': child['id']}, command_id=f'stop-{rejection}')

    tool_name = 'write_file' if rejection == 'non_delegate_tool_call' else 'delegate'
    call_id = 'call-unverified' if rejection == 'unverified_call_id' else 'call-r'
    args = {'toolName': tool_name, 'toolInput': {'agent': 'qa'}, 'toolCallId': call_id}
    binding = {
        **transport(child, generation_id=g1_id, inputs=[req_id]),
        '_runtimeOwnerId': owner_row['runtimeOwnerId'],
        '_workOrigin': trusted_fixture(child, g1_required, args),
    }
    decision = await app.app_bridge('work.effect.check', {**args, **binding}, child['id'])
    assert decision['allowed'] is False
    assert decision['code'] == 'work_execution_scope_invalid'


@pytest.mark.parametrize('invalidation', ['settled', 'evicted_256', 'stopped', 'mismatched_dispatch'])
async def test_case_5_worker_stale_or_invalid_job_call_never_falls_back_to_g2(tmp_path, monkeypatch, invalidation):
    from amplifier_module_loop_live.runtime import Runtime
    from amplifier_module_loop_live.scope import JOB_CALL

    _, parent, worker, registry, bridge_calls = await _setup_worker_child_fixture(tmp_path, monkeypatch)
    try:
        # Start G1 and queue call-bg-old.
        await worker.runtime.emit('generation.started', generation_id='gen-1', initial_input_id='input-parent-1')
        await worker.runtime.emit('input.delivered', input_id='input-parent-1')
        await worker.runtime.emit('job.queued', job_id='job-old', call_id='call-bg-old', tool='delegate')
        assert worker.job_assignments['call-bg-old']['assignment']['generationId'] == 'gen-1'

        if invalidation == 'settled':
            await worker.runtime.emit('job.returned', job_id='job-old', call_id='call-bg-old')
            assert 'call-bg-old' not in worker.job_assignments
        elif invalidation == 'evicted_256':
            for i in range(256):
                await worker.runtime.emit('job.queued', job_id=f'job-ev-{i}', call_id=f'call-ev-{i}', tool='delegate')
            assert len(worker.job_assignments) == 256
            assert 'call-bg-old' not in worker.job_assignments
        elif invalidation == 'stopped':
            await worker.command({'op': 'stop'})
            assert worker.job_assignments == {}
            assert worker.stop_revision == 1
            worker.runtime = Runtime('root', observer=worker.observe)

        # Start live foreground generation G2 with completely different inputs!
        worker.context_bindings['input-parent-2'] = {'clientId': 'browser-2', 'targets': []}
        await worker.runtime.emit('generation.started', generation_id='gen-2', initial_input_id='input-parent-2')
        await worker.runtime.emit('input.delivered', input_id='input-parent-2')
        assert worker.runtime.generation['id'] == 'gen-2'

        capture_install = parent.coordinator.get_capability('web.app_access.install')
        effect_check_cap = parent.coordinator.get_capability('web.work_effect_check')
        bridge_cap = parent.coordinator.get_capability('web.app_access.bridge')
        origin_scope_cap = parent.coordinator.get_capability('web.work_origin_scope')

        # Sanity: foreground invocation (JOB_CALL is None) DOES capture G2.
        fg_assignment, _ = capture_install()
        assert fg_assignment['generationId'] == 'gen-2'
        assert fg_assignment['inputIds'] == ['input-parent-2']

        # Now retain old JOB_CALL; MUST fail closed across capture, effect_check, bridge, origin_scope
        # and NEVER acquire G2's bindings!
        dispatch_id = 'call-other-dispatch' if invalidation == 'mismatched_dispatch' else 'call-bg-old'
        parent.coordinator._tool_dispatch_contexts = {asyncio.current_task(): {'tool_call_id': dispatch_id}}
        calls_before = len(bridge_calls)
        job_token = JOB_CALL.set('call-bg-old')
        try:
            assert origin_scope_cap() is None

            with pytest.raises(ValueError, match='originating background job execution scope'):
                capture_install()

            with pytest.raises(ValueError, match='originating background job execution scope'):
                await registry.spawn('worker', 'Must not steal G2', parent, sub_session_id='stolen-child')
            assert 'stolen-child' not in registry.rows

            checked = await effect_check_cap('delegate', {'agent': 'worker', 'instruction': 'Must fail'})
            assert checked['allowed'] is False
            assert checked['code'] == 'work_execution_scope_invalid'
            assert len(bridge_calls) == calls_before

            with pytest.raises(ValueError, match='originating background job execution scope'):
                await bridge_cap('work.effect.check', {
                    'toolName': 'delegate', 'toolInput': {}, 'toolCallId': dispatch_id})
            assert len(bridge_calls) == calls_before
        finally:
            JOB_CALL.reset(job_token)
            parent.coordinator._tool_dispatch_contexts.clear()
    finally:
        await parent.cleanup()


async def test_case_5_job_cleanup_stop_invalidation_and_fail_fast_admission(tmp_path, monkeypatch):
    from amplifier_module_loop_live.runtime import Runtime

    _, parent, worker, registry, _ = await _setup_worker_child_fixture(tmp_path, monkeypatch)
    try:
        await worker.runtime.emit('generation.started', generation_id='gen-1', initial_input_id='input-parent-1')
        await worker.runtime.emit('input.delivered', input_id='input-parent-1')
        await worker.runtime.emit('job.queued', job_id='job-1', call_id='call-1', tool='delegate')
        assert 'call-1' in worker.job_assignments
        # Mismatched job_id does not prematurely clear active job assignment.
        await worker.runtime.emit('job.returned', job_id='job-wrong', call_id='call-1')
        assert 'call-1' in worker.job_assignments
        await worker.runtime.emit('job.returned', job_id='job-1', call_id='call-1')
        assert 'call-1' not in worker.job_assignments

        await worker.runtime.emit('job.queued', job_id='job-2', call_id='call-2', tool='delegate')
        assert 'call-2' in worker.job_assignments
        await worker.command({'op': 'stop'})
        assert worker.job_assignments == {}
        assert worker.stop_revision == 1

        # Fail-fast admission when generationId or inputIds is missing/empty (no doomed child booted).
        worker.runtime = Runtime('root', observer=worker.observe)
        capture_install = parent.coordinator.get_capability('web.app_access.install')
        with pytest.raises(ValueError, match='No active execution generation or delivered inputs'):
            capture_install()
        with pytest.raises(ValueError, match='No active execution generation or delivered inputs'):
            await registry.spawn('worker', 'Should not boot', parent, sub_session_id='doomed-child')
        assert 'doomed-child' not in registry.rows

        await worker.runtime.emit('generation.started', generation_id='gen-empty', initial_input_id='x')
        with pytest.raises(ValueError, match='No active execution generation or delivered inputs'):
            capture_install()
    finally:
        await parent.cleanup()


@pytest.mark.parametrize('access_mode', ['ask', 'full'])
@pytest.mark.parametrize('invalidation', ['settled', 'conflicted', 'stopped', 'unverified'])
async def test_case_5_invalidated_bg_delegate_rejected_when_standalone_human_g2_is_running(
    app, monkeypatch, access_mode, invalidation,
):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, f'stale-bg-vs-g2-{access_mode}-{invalidation}')
    created, child = await assert_available_commission(
        app, owner, item, f'stale-bg-vs-g2-{access_mode}-{invalidation}-comm')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']
    g1_required = (await current_work(app, child))['required']
    if access_mode == 'full':
        await save_access_mode(app, child, mode='full', identity=f'full-bg-g2-{invalidation}')

    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': f'owner-bg-g2-{access_mode}-{invalidation}'}
    monkeypatch.setattr(app.runtime, 'workers', {child['id']: owner_row}, raising=False)

    call_id = 'call-bg-stale'
    if invalidation in {'settled', 'conflicted', 'stopped'}:
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-bg-1', 'call_id': call_id, 'agent': 'qa', 'tool': 'delegate'})
    if invalidation == 'conflicted':
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-bg-2', 'call_id': call_id, 'agent': 'qa', 'tool': 'delegate'})

    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': ['job-bg-1']})
    if invalidation == 'settled':
        await _emit_normalized(app, child['id'], {
            'type': 'job.returned', 'job_id': 'job-bg-1', 'call_id': call_id, 'agent': 'qa'})
    elif invalidation == 'stopped':
        await app.dispatch('conversation.stop', {'sessionId': child['id']},
                           command_id=f'stop-bg-g2-{access_mode}')

    # Start a standalone human follow-up G2 (non-Work foreground generation).
    await app.on_runtime_event('runtime.status', {'sessionId': child['id'], 'status': 'idle'})
    human_cmd = f'human-g2-{access_mode}-{invalidation}'
    await app.dispatch('conversation.send', {'sessionId': child['id'], 'text': 'Standalone human follow-up.'},
                       origin='ui', command_id=human_cmd)
    g2_id = f'gen-human-g2-{access_mode}-{invalidation}'
    interruption = child.get('interruptionRevision', 0)
    await _emit_normalized(app, child['id'], {
        'type': 'generation.started', 'generation_id': g2_id,
        'initial_input_id': human_cmd, 'interruptionRevision': interruption})
    await _emit_normalized(app, child['id'], {
        'type': 'input.delivered', 'input_id': human_cmd, 'generation_id': g2_id,
        'delivery': 'new_turn', 'interruptionRevision': interruption})
    assert child['collaborationGeneration']['id'] == g2_id
    assert applicability(app.work_invocation, child) == (False, None)

    # Invalidated background delegate check WITH _jobCallId MUST reject immediately with
    # work_execution_scope_invalid instead of falling through to foreground G2's non-Work applicability.
    bg_args = {'toolName': 'delegate', 'toolInput': {'agent': 'qa', 'instruction': 'Run QA'}, 'toolCallId': call_id}
    bg_binding = {
        **transport(child, generation_id=g1_id, inputs=[req_id]),
        '_runtimeOwnerId': owner_row['runtimeOwnerId'],
        '_jobCallId': call_id,
        '_workOrigin': trusted_fixture(child, g1_required, bg_args),
    }
    bg_decision = await app.app_bridge('work.effect.check', {**bg_args, **bg_binding}, child['id'])
    assert bg_decision['allowed'] is False
    assert bg_decision['code'] == 'work_execution_scope_invalid'
    assert bg_decision['effectAuthorized'] is False

    # Ordinary standalone human G2 tool calls WITHOUT _jobCallId still succeed!
    for fg_args in (
        tool_args(),
        {'toolName': 'delegate', 'toolInput': {'agent': 'qa', 'instruction': 'Foreground delegate'}, 'toolCallId': 'call-fg-g2'},
    ):
        fg_binding = {
            **transport(child),
            '_runtimeOwnerId': owner_row['runtimeOwnerId'],
        }
        fg_decision = await app.app_bridge('work.effect.check', {**fg_args, **fg_binding}, child['id'])
        assert fg_decision['applicable'] is False
        assert fg_decision['allowed'] is True
        assert fg_decision['effectAuthorized'] is False


async def test_case_5_job_captured_assignment_passes_execution_suspension_child_assignment(tmp_path, monkeypatch):
    from amplifier_module_loop_live.scope import JOB_CALL
    from amplifier_web.execution_suspension import child_assignment

    _, parent, worker, _, _ = await _setup_worker_child_fixture(tmp_path, monkeypatch)
    try:
        await worker.runtime.emit('generation.started', generation_id='gen-susp-1', initial_input_id='input-parent-1')
        await worker.runtime.emit('input.delivered', input_id='input-parent-1')
        await worker.runtime.emit('job.queued', job_id='job-susp-1', call_id='call-susp-1', tool='delegate')

        entry = worker.job_assignments['call-susp-1']
        assert entry['jobId'] == 'job-susp-1'
        assert entry['tool'] == 'delegate'
        assert entry['conflicted'] is False
        assert 'jobId' not in entry['assignment']
        assert 'tool' not in entry['assignment']
        assert child_assignment(entry['assignment']) == entry['assignment']

        await worker.runtime.emit('generation.finished', disposition='manager_turn_finished', text='waiting')
        parent.coordinator._tool_dispatch_contexts = {asyncio.current_task(): {'tool_call_id': 'call-susp-1'}}
        capture_install = parent.coordinator.get_capability('web.app_access.install')
        job_token = JOB_CALL.set('call-susp-1')
        try:
            job_scope = worker._job_assignment('call-susp-1')
            assert job_scope is not None
            assert 'jobId' not in job_scope and 'tool' not in job_scope
            assert child_assignment(job_scope) == job_scope

            captured_assignment, _ = capture_install()
            assert 'jobId' not in captured_assignment and 'tool' not in captured_assignment
            assert child_assignment(captured_assignment) == captured_assignment
        finally:
            JOB_CALL.reset(job_token)
            parent.coordinator._tool_dispatch_contexts.clear()

        # Duplicate job.queued with the same call_id marks conflicted=True and fails closed.
        await worker.runtime.emit('job.queued', job_id='job-susp-2', call_id='call-susp-1', tool='delegate')
        assert worker.job_assignments['call-susp-1']['conflicted'] is True
        assert worker._job_assignment('call-susp-1') is None
        await worker.runtime.emit('job.returned', job_id='job-susp-1', call_id='call-susp-1')
        assert worker._job_assignment('call-susp-1') is None
    finally:
        await parent.cleanup()


# ---------------------------------------------------------------------------
# Case 6: Ordinary 0-Work human chat diagnostics
# ---------------------------------------------------------------------------

async def test_case_6_ordinary_non_work_chat_clear_diagnostics_and_dto_validity(app):
    owner = app.state['sessions'][0]
    await app.dispatch('conversation.send', {'sessionId': owner['id'], 'text': 'Hello ordinary chat'},
                       origin='ui', command_id='ordinary-msg-1')
    await generation(app, owner, 'ordinary-gen-1', ['ordinary-msg-1'])

    assert applicability(app.work_invocation, owner) == (False, None)
    decision = await effect_check(app, owner, tool_args())
    assert decision['applicable'] is False and decision['allowed'] is True

    work = await current_work(app, owner)
    required = work['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    assert required['reason'] == 'No commissioned Work applies to this invocation; ordinary permissions govern.'
    assert required['coverage']['unsupportedInputs'] == [
        {'inputId': 'ordinary-msg-1', 'reason': 'No commissioned Work applies to this invocation.'}]
    assert _valid_required(required)
    assert _work_reference(work) == work

    # Even after a child returns in an ordinary non-Work chat, G2 stays non-Work with clear diagnostics.
    await _queue_and_settle_job(app, owner, 'call-ord-1', job_id='job-ord-1')
    await _wake_turn_with_delegate_obs(
        app, owner, prev_gen='ordinary-gen-1', prev_inputs=['ordinary-msg-1'],
        new_gen='ordinary-gen-2', obs_id='obs-ord-1', call_id='call-ord-1')
    assert applicability(app.work_invocation, owner) == (False, None)
    work2 = await current_work(app, owner)
    assert work2['required']['reason'] == 'No commissioned Work applies to this invocation; ordinary permissions govern.'
    assert _valid_required(work2['required'])


# ---------------------------------------------------------------------------
# Case 7: Task-binding parity with child_execution.live_assignment() +
#         fail-closed work.invocation.revalidate on invalid _jobCallId
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('chat_kind', ['ordinary', 'commissioned_full'])
async def test_case_7_completed_task_at_job_queued_allows_bg_delegate_live_and_after_g1_finishes(
    app, monkeypatch, chat_kind,
):
    from test_full_work_authority import commissioned_full

    owner = app.state['sessions'][0]
    if chat_kind == 'ordinary':
        target = owner
        msg_id = 'completed-ord-msg-1'
        await app.dispatch('conversation.send', {'sessionId': target['id'], 'text': 'Follow up after completed task'},
                           origin='ui', command_id=msg_id)
        await generation(app, target, 'completed-ord-gen-1', [msg_id])
        g1_id = 'completed-ord-gen-1'
        g1_inputs = [msg_id]
    else:
        _, _, created, target = await commissioned_full(app)
        g1_id = target['collaborationGeneration']['id']
        g1_inputs = [created['initialInputId']]
    assert not target.get('fileAccessPending')

    completed_task = {'id': 'task-completed-before', 'revision': 2, 'status': 'completed'}
    app.state.setdefault('runtimeControl', {}).setdefault(target['id'], {})['task.get'] = {
        'task': deepcopy(completed_task),
    }

    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': f'owner-completed-{chat_kind}'}
    monkeypatch.setattr(app.runtime, 'workers', {target['id']: owner_row}, raising=False)

    call_id = f'call-completed-bg-{chat_kind}'
    await _emit_normalized(app, target['id'], {
        'type': 'job.queued', 'job_id': 'job-completed-bg', 'call_id': call_id,
        'agent': 'qa', 'tool': 'delegate',
    })
    assert target['_workObservationLineage']['jobs'][call_id]['taskBinding'] == completed_task

    bg_args = {'toolName': 'delegate', 'toolInput': {'agent': 'qa', 'instruction': 'Run check'}, 'toolCallId': call_id}
    bg_binding = {
        **transport(target, generation_id=g1_id, inputs=g1_inputs),
        '_runtimeOwnerId': owner_row['runtimeOwnerId'],
        '_jobCallId': call_id,
    }

    # Allowed while G1 is still live.
    live_decision = await app.app_bridge('work.effect.check', {**bg_args, **bg_binding}, target['id'])
    assert live_decision['allowed'] is True
    assert live_decision['applicable'] is (chat_kind == 'commissioned_full')
    assert live_decision['effectAuthorized'] is False

    # Still allowed after G1 finishes (task remains the same unchanged completed snapshot).
    await _emit_normalized(app, target['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': g1_inputs,
        'disposition': 'manager_turn_finished', 'active_job_ids': ['job-completed-bg'],
    })
    assert target['collaborationGeneration']['terminal'] is True
    after_decision = await app.app_bridge('work.effect.check', {**bg_args, **bg_binding}, target['id'])
    assert after_decision['allowed'] is True
    assert after_decision['applicable'] is (chat_kind == 'commissioned_full')
    assert after_decision['effectAuthorized'] is False

    # If the completed task revision changes after job.queued, background delegate is fenced!
    app.state['runtimeControl'][target['id']]['task.get']['task']['revision'] = 3
    changed_rev_decision = await app.app_bridge('work.effect.check', {**bg_args, **bg_binding}, target['id'])
    assert changed_rev_decision['allowed'] is False
    assert changed_rev_decision['code'] == 'work_execution_scope_invalid'
    assert changed_rev_decision['effectAuthorized'] is False


@pytest.mark.parametrize('chat_kind', ['ordinary', 'commissioned_full'])
@pytest.mark.parametrize('next_status', ['completed', 'paused', 'cancelled'])
async def test_case_7_task_transition_after_job_queued_denies_bg_delegate(
    app, monkeypatch, chat_kind, next_status,
):
    from test_full_work_authority import commissioned_full

    owner = app.state['sessions'][0]
    if chat_kind == 'ordinary':
        target = owner
        msg_id = f'trans-ord-{next_status}'
        await app.dispatch('conversation.send', {'sessionId': target['id'], 'text': 'Active task work'},
                           origin='ui', command_id=msg_id)
        await generation(app, target, f'trans-ord-gen-{next_status}', [msg_id])
        g1_id = f'trans-ord-gen-{next_status}'
        g1_inputs = [msg_id]
    else:
        _, _, created, target = await commissioned_full(app)
        g1_id = target['collaborationGeneration']['id']
        g1_inputs = [created['initialInputId']]
    assert not target.get('fileAccessPending')

    # Task is active at job.queued.
    app.state.setdefault('runtimeControl', {}).setdefault(target['id'], {})['task.get'] = {
        'task': {'id': 'task-active-1', 'revision': 1, 'status': 'active'},
    }
    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': f'owner-trans-{chat_kind}-{next_status}'}
    monkeypatch.setattr(app.runtime, 'workers', {target['id']: owner_row}, raising=False)

    call_id = f'call-trans-{chat_kind}-{next_status}'
    await _emit_normalized(app, target['id'], {
        'type': 'job.queued', 'job_id': 'job-trans-1', 'call_id': call_id,
        'agent': 'qa', 'tool': 'delegate',
    })
    assert target['_workObservationLineage']['jobs'][call_id]['taskBinding'] == {
        'id': 'task-active-1', 'revision': 1, 'status': 'active',
    }

    # Transition task after job.queued.
    app.state['runtimeControl'][target['id']]['task.get']['task'] = {
        'id': 'task-active-1', 'revision': 2, 'status': next_status,
    }

    bg_args = {'toolName': 'delegate', 'toolInput': {'agent': 'qa', 'instruction': 'Run check'}, 'toolCallId': call_id}
    bg_binding = {
        **transport(target, generation_id=g1_id, inputs=g1_inputs),
        '_runtimeOwnerId': owner_row['runtimeOwnerId'],
        '_jobCallId': call_id,
    }

    # Denied while G1 is still live.
    live_decision = await app.app_bridge('work.effect.check', {**bg_args, **bg_binding}, target['id'])
    assert live_decision['allowed'] is False
    assert live_decision['code'] == 'work_execution_scope_invalid'
    assert live_decision['effectAuthorized'] is False

    # Denied after G1 finishes too.
    await _emit_normalized(app, target['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': g1_inputs,
        'disposition': 'manager_turn_finished', 'active_job_ids': ['job-trans-1'],
    })
    after_decision = await app.app_bridge('work.effect.check', {**bg_args, **bg_binding}, target['id'])
    assert after_decision['allowed'] is False
    assert after_decision['code'] == 'work_execution_scope_invalid'
    assert after_decision['effectAuthorized'] is False


@pytest.mark.parametrize('phase', ['g1_live', 'g1_finished'])
@pytest.mark.parametrize('invalidation', ['forged', 'settled', 'task_completed', 'task_paused'])
async def test_case_7_work_invocation_revalidate_fails_closed_on_invalid_job_call_id(
    app, monkeypatch, phase, invalidation,
):
    from amplifier_web.errors import AppError

    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, f'reval-{phase}-{invalidation}')
    created, child = await assert_available_commission(app, owner, item, f'reval-{phase}-{invalidation}-comm')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']
    g1_required = (await current_work(app, child))['required']
    assert g1_required['status'] == 'available'

    owner_row = {'process': SimpleNamespace(returncode=None), 'runtimeOwnerId': f'owner-reval-{phase}-{invalidation}'}
    monkeypatch.setattr(app.runtime, 'workers', {child['id']: owner_row}, raising=False)

    app.state.setdefault('runtimeControl', {}).setdefault(child['id'], {})['task.get'] = {
        'task': {'id': 'task-reval-1', 'revision': 1, 'status': 'active'},
    }

    call_id = 'call-reval-1'
    if invalidation != 'forged':
        await _emit_normalized(app, child['id'], {
            'type': 'job.queued', 'job_id': 'job-reval-1', 'call_id': call_id,
            'agent': 'qa', 'tool': 'delegate',
        })
    if phase == 'g1_finished':
        await _emit_normalized(app, child['id'], {
            'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
            'disposition': 'manager_turn_finished', 'active_job_ids': ['job-reval-1'],
        })
    if invalidation == 'settled':
        await _emit_normalized(app, child['id'], {
            'type': 'job.returned', 'job_id': 'job-reval-1', 'call_id': call_id, 'agent': 'qa',
        })
    elif invalidation == 'task_completed':
        app.state['runtimeControl'][child['id']]['task.get']['task'] = {
            'id': 'task-reval-1', 'revision': 2, 'status': 'completed',
        }
    elif invalidation == 'task_paused':
        app.state['runtimeControl'][child['id']]['task.get']['task'] = {
            'id': 'task-reval-1', 'revision': 2, 'status': 'paused',
        }

    binding = {
        **transport(child, generation_id=g1_id, inputs=[req_id]),
        '_runtimeOwnerId': owner_row['runtimeOwnerId'],
        '_jobCallId': 'call-forged-unknown' if invalidation == 'forged' else call_id,
    }
    with pytest.raises(AppError) as exc_info:
        await app.app_bridge('work.invocation.revalidate', {
            'version': g1_required['version'], **binding,
        }, child['id'])
    assert exc_info.value.status == 409
    assert exc_info.value.code == 'work_execution_scope_invalid'
