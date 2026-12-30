"""Tests for issue #1215: background-delegate scope capture, host-verified
derived observation lineage, and non-Work / human-followup diagnostics.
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
)
from test_workspace_work import read as read_work, revise as revise_work, source as work_source


async def _emit_normalized(app, session_id, raw_event):
    normalized = normalize_event(raw_event, session_id)
    assert normalized is not None
    await app.on_runtime_event(*normalized)
    return normalized


async def _queue_and_settle_job(app, session, call_id, *, job_id='job-1', outcome='returned'):
    await _emit_normalized(app, session['id'], {
        'type': 'job.queued', 'job_id': job_id, 'call_id': call_id, 'agent': 'qa'})
    if outcome is not None:
        await _emit_normalized(app, session['id'], {
            'type': f'job.{outcome}', 'job_id': job_id, 'call_id': call_id, 'agent': 'qa'})


async def _wake_turn_with_delegate_obs(app, session, *, prev_gen, prev_inputs, new_gen, obs_id, call_id,
                                       active_job_ids=(), interruption=0):
    await _emit_normalized(app, session['id'], {
        'type': 'generation.finished', 'generation_id': prev_gen, 'input_ids': list(prev_inputs),
        'disposition': 'manager_turn_finished', 'active_job_ids': list(active_job_ids)})
    _, started = await _emit_normalized(app, session['id'], {
        'type': 'generation.started', 'generation_id': new_gen,
        'initial_input_id': obs_id, 'call_id': call_id, 'interruptionRevision': interruption})
    _, delivered = await _emit_normalized(app, session['id'], {
        'type': 'input.delivered', 'input_id': obs_id, 'generation_id': new_gen,
        'delivery': 'new_turn', 'source': 'amplifier-delegate', 'call_id': call_id,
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
# Case 1B: New turn G2 woken by obs_1 + child spawned from G2 + transitive G3
# ---------------------------------------------------------------------------

async def test_case_1b_new_turn_woken_by_observation_and_child_from_g2(app, monkeypatch):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'case-1b')
    created, child = await assert_available_commission(app, owner, item, 'case-1b-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    await _emit_normalized(app, child['id'], {
        'type': 'job.queued', 'job_id': 'job-1', 'call_id': 'call-1', 'agent': 'qa'})
    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': ['job-1']})
    assert child['collaborationGeneration']['terminal'] is True
    await _emit_normalized(app, child['id'], {
        'type': 'job.returned', 'job_id': 'job-1', 'call_id': 'call-1', 'agent': 'qa'})

    _, g2_payload = await _emit_normalized(app, child['id'], {
        'type': 'generation.started', 'generation_id': 'gen-2',
        'initial_input_id': 'obs-1', 'call_id': 'call-1', 'interruptionRevision': 0})
    assert g2_payload['call_id'] == 'call-1'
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


async def test_case_1b_transitive_hops_persistent_child_and_cycle_depth_guards(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'case-1b-transitive')
    created, child = await assert_available_commission(app, owner, item, 'case-1b-transitive-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    await _queue_and_settle_job(app, child, 'call-1', job_id='job-1')
    await _wake_turn_with_delegate_obs(
        app, child, prev_gen=g1_id, prev_inputs=[req_id],
        new_gen='gen-2', obs_id='obs-1', call_id='call-1')
    await _queue_and_settle_job(app, child, 'call-2', job_id='job-2')
    await _wake_turn_with_delegate_obs(
        app, child, prev_gen='gen-2', prev_inputs=['obs-1'],
        new_gen='gen-3', obs_id='obs-2', call_id='call-2')

    assert app.work_invocation.resolve_input_lineage('obs-2', child) == [req_id]
    req_g3 = (await current_work(app, child))['required']
    assert req_g3['status'] == 'available' and req_g3['inputIds'] == ['obs-2']

    # Persistent child (kind='session', source='amplifier-child') lineage works without job.returned.
    await _emit_normalized(app, child['id'], {
        'type': 'child.updated', 'sessionId': 'persistent-qa', 'callId': 'call-persistent',
        'agent': 'qa', 'status': 'starting', 'persistent': True})
    await _emit_normalized(app, child['id'], {
        'type': 'input.delivered', 'input_id': 'obs-child-1', 'generation_id': 'gen-3',
        'delivery': 'request_boundary', 'source': 'amplifier-child', 'call_id': 'call-persistent',
        'interruptionRevision': 0})
    assert app.work_invocation.resolve_input_lineage('obs-child-1', child) == [req_id]
    assert (await current_work(app, child))['required']['status'] == 'available'

    # Cycle guard fails closed.
    child['_workObservationLineage'] = {
        'interruptionRevision': 0, 'jobs': {},
        'observations': {
            'obs-a': {'source': 'amplifier-delegate', 'callId': 'c1', 'originInputIds': ['obs-b'], 'interruptionRevision': 0},
            'obs-b': {'source': 'amplifier-delegate', 'callId': 'c2', 'originInputIds': ['obs-a'], 'interruptionRevision': 0},
        },
    }
    assert app.work_invocation.resolve_input_lineage('obs-a', child) == ['obs-a']

    # Depth > 8 guard fails closed.
    obs = {f'hop-{d}': {'source': 'amplifier-delegate', 'callId': f'c-{d}',
                        'originInputIds': [f'hop-{d + 1}'], 'interruptionRevision': 0}
           for d in range(10)}
    child['_workObservationLineage'] = {'interruptionRevision': 0, 'jobs': {}, 'observations': obs}
    assert app.work_invocation.resolve_input_lineage('hop-0', child) == ['hop-0']


# ---------------------------------------------------------------------------
# Case 3: Forged call_id / unsettled job / Stop / promise change / untyped followup
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('attack', [
    'forged_call_id',
    'unsettled_delegate_job',
    'host_stop',
    'promise_changed',
    'mixed_untyped_origin',
    'standalone_untyped_followup',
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
    elif attack in {'mixed_untyped_origin', 'standalone_untyped_followup'}:
        untyped_id = f'untyped-{attack}'
        queued = await agent_action(app, owner, 'coordination.send', {
            'sessionId': child['id'], 'text': 'Untyped follow-up.', 'mode': 'queue'}, untyped_id)
        assert queued['delivery'] == 'queued'
        await _emit_normalized(app, child['id'], {
            'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
            'disposition': 'manager_turn_finished', 'active_job_ids': []})
        await app.on_runtime_event('runtime.status', {'sessionId': child['id'], 'status': 'idle'})
        await settled(app, untyped_id, 'accepted')
        if attack == 'mixed_untyped_origin':
            await generation(app, child, 'gen-mixed', [req_id, untyped_id])
            await _queue_and_settle_job(app, child, 'call-mixed', job_id='job-mixed')
            await _wake_turn_with_delegate_obs(
                app, child, prev_gen='gen-mixed', prev_inputs=[req_id, untyped_id],
                new_gen='gen-from-mixed', obs_id='obs-mixed', call_id='call-mixed')
        else:
            await generation(app, child, 'gen-standalone-untyped', [untyped_id])

    before = retained_bytes(app)
    required = (await current_work(app, child))['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    if attack in {'mixed_untyped_origin', 'standalone_untyped_followup'}:
        assert required['coverage']['unsupportedInputs'][0]['reason'] == 'untyped_followup'

    decision = await effect_check(app, child, tool_args())
    assert decision['applicable'] is True
    assert decision['allowed'] is False
    assert decision['effectAuthorized'] is False
    assert retained_bytes(app) == before


# ---------------------------------------------------------------------------
# Case 4: Unreviewed human follow-up fail-closed in Ask vs allowed in Full
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('mixed', [False, True])
async def test_case_4_unreviewed_human_followup_ask_fail_closed_vs_full_allowed(app, mixed):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, f'human-followup-{mixed}')
    created, child = await assert_available_commission(app, owner, item, f'human-followup-{mixed}-commission')
    req_id = created['initialInputId']
    g1_id = child['collaborationGeneration']['id']

    await _emit_normalized(app, child['id'], {
        'type': 'generation.finished', 'generation_id': g1_id, 'input_ids': [req_id],
        'disposition': 'manager_turn_finished', 'active_job_ids': []})
    await app.on_runtime_event('runtime.status', {'sessionId': child['id'], 'status': 'idle'})

    human_cmd = f'human-followup-cmd-{mixed}'
    await app.dispatch('conversation.send', {'sessionId': child['id'], 'text': 'Please also add a footer.'},
                       origin='ui', command_id=human_cmd)
    human_msg = next(m for m in child['messages'] if m.get('inputId') == human_cmd)
    assert human_msg['inputOrigin'] == 'ui'

    inputs = [req_id, human_cmd] if mixed else [human_cmd]
    await generation(app, child, f'gen-human-{mixed}', inputs)

    required = (await current_work(app, child))['required']
    assert required['status'] == 'unavailable'
    assert required['coverage']['complete'] is False
    assert {'inputId': human_cmd, 'reason': 'human_followup_unreviewed'} in required['coverage']['unsupportedInputs']

    ask_decision = await effect_check(app, child, tool_args())
    assert ask_decision['applicable'] is True
    assert ask_decision['allowed'] is False
    assert ask_decision['code'] == 'work_coverage_unavailable'
    if not mixed:
        assert ask_decision['reason'] == 'human_followup_unreviewed'

    await save_access_mode(app, child, mode='full', identity=f'full-human-{mixed}')
    full_decision = await effect_check(app, child, tool_args())
    assert full_decision['applicable'] is True
    assert full_decision['allowed'] is True
    assert full_decision['effectAuthorized'] is False


# ---------------------------------------------------------------------------
# Case 5: Background delegate race + fail-fast admission on empty scope
# ---------------------------------------------------------------------------

async def _setup_worker_child_fixture(tmp_path, monkeypatch):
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
    parent = await prepared.create_session(session_id='root', approval_system=approvals)
    parent.coordinator.register_capability('session.working_dir', str(tmp_path))
    parent.coordinator.get('orchestrator').jobs = {}

    worker = Worker()
    worker.session = parent
    worker.runtime = Runtime('root', observer=worker.observe)
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()
    worker.start_config = {'interruptionRevision': 0, 'executionRevision': 0, 'configurationPendingRevision': 0}
    worker.context_bindings = {'input-parent-1': {'clientId': 'browser-1', 'targets': []}}
    worker.context_inputs = ['input-parent-1']

    bridge_calls = []

    async def transport_bridge(operation, args):
        bridge_calls.append((operation, deepcopy(args)))
        if operation == 'work.effect.check':
            return {'applicable': False, 'allowed': True, 'effectAuthorized': False}
        return {'accepted': True}

    worker.bridge = transport_bridge
    await install_app_access(parent.coordinator, worker.app_access_bridge(parent.coordinator), execution_role='root')
    registry = await install_children(parent, prepared, worker.runtime, SessionStore(tmp_path / 'children'), approvals)
    return fixture, parent, worker, registry, bridge_calls


async def test_case_5_background_delegate_race_captures_scope_before_acquire(tmp_path, monkeypatch):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    from amplifier_module_loop_live.scope import JOB_CALL

    fixture, parent, worker, registry, bridge_calls = await _setup_worker_child_fixture(tmp_path, monkeypatch)
    try:
        await worker.runtime.emit('generation.started', generation_id='gen-parent-1', initial_input_id='input-parent-1')
        await worker.runtime.emit('input.delivered', input_id='input-parent-1')
        await worker.runtime.emit('job.queued', job_id='job-bg-1', call_id='call-bg-1', tool='delegate')
        assert worker.job_assignments['call-bg-1']['generationId'] == 'gen-parent-1'
        assert worker.job_assignments['call-bg-1']['inputIds'] == ['input-parent-1']

        # Parent finishes G1 BEFORE the background delegate task runs effect_check or spawn.
        await worker.runtime.emit('generation.finished', disposition='manager_turn_finished', text='waiting')
        assert worker.runtime.generation is None

        effect_check_cap = parent.coordinator.get_capability('web.work_effect_check')
        parent.coordinator._tool_dispatch_contexts = {asyncio.current_task(): {'tool_call_id': 'call-bg-1'}}
        job_token = JOB_CALL.set('call-bg-1')
        try:
            checked = await effect_check_cap('delegate', {'agent': 'worker', 'instruction': 'Run QA'})
            assert checked['allowed'] is True
            assert bridge_calls[-1][0] == 'work.effect.check'
            assert bridge_calls[-1][1]['_generationId'] == 'gen-parent-1'
            assert bridge_calls[-1][1]['_inputBindings'] == [{'inputId': 'input-parent-1', 'clientId': 'browser-1'}]

            captured_child_envelopes = []

            async def child_execute(self, prompt, context, providers, tools, hooks, coordinator):
                res = await tools['app_control'].execute({'operation': 'list_actions', 'args': {}})
                assert res.success
                captured_child_envelopes.append(bridge_calls[-1][1])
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
                assert captured_child_envelopes[-1]['_generationId'] == 'gen-parent-1'
                assert captured_child_envelopes[-1]['_inputBindings'] == [{'inputId': 'input-parent-1', 'clientId': 'browser-1'}]
                assert captured_child_envelopes[-1]['_childOrigin']['generationId'] == 'gen-parent-1'
                assert captured_child_envelopes[-1]['_childOrigin']['inputIds'] == ['input-parent-1']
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


async def test_case_5_job_cleanup_stop_invalidation_and_fail_fast_admission(tmp_path, monkeypatch):
    from amplifier_module_loop_live.runtime import Runtime

    _, parent, worker, registry, _ = await _setup_worker_child_fixture(tmp_path, monkeypatch)
    try:
        await worker.runtime.emit('generation.started', generation_id='gen-1', initial_input_id='input-parent-1')
        await worker.runtime.emit('input.delivered', input_id='input-parent-1')
        await worker.runtime.emit('job.queued', job_id='job-1', call_id='call-1', tool='delegate')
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
