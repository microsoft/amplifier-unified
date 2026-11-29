"""Fresh admitted work can commission a helper while an unrelated goal waits."""
import copy
import json

import pytest

from test_blocked_peer_input import block, mutate, send, task_app
from test_collaborative_workspaces import agent_action, app, generation, settled
from test_cross_workspace_coordination import cross_app
from amplifier_web.service import AppError


async def admitted_package(ctx):
    await block(ctx)
    await send(ctx, 'new-package', text='Build the independent private candidate; keep LAN work blocked.')
    await settled(ctx.app, 'new-package', 'accepted')
    await generation(ctx.app, ctx.target, 'package-generation', ['new-package'])
    directory = ctx.app.data_dir / 'sessions' / ctx.target['id']
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'effective-configuration.json').write_text(json.dumps({'providers': [], 'tools': []}))


async def commission(ctx, identity='package-worker'):
    return await agent_action(ctx.app, ctx.target, 'coordination.create', {
        'title': 'Private package', 'text': 'Build only the newly requested candidate. Do not resume LAN setup.',
    }, identity)


async def test_admitted_peer_can_commission_without_resuming_blocked_goal(task_app):
    ctx = task_app
    await admitted_package(ctx)
    before = copy.deepcopy(ctx.target['task'])
    original = copy.deepcopy(ctx.app.collaboration.receipt('new-package'))
    created = await commission(ctx)
    assert created['blockedCreationInput'] == {'version': 1, 'inputId': 'new-package'}
    await settled(ctx.app, 'package-worker', 'created')
    await settled(ctx.app, created['initialInputId'], 'accepted')
    assert ctx.target['task'] == before == ctx.owner.tasks.record()
    assert ctx.owner.coordinator.session_state['goal'] is None
    assert not await ctx.owner.tasks.continuation_allowed()
    assert ctx.app.collaboration.receipt('new-package') == original
    assert [x[1] for x in ctx.app.runtime.inputs] == ['new-package', 'package-worker:brief']
    assert (await commission(ctx))['duplicate']
    assert len(ctx.app.runtime.inputs) == 2


@pytest.mark.parametrize('change', ['unknown', 'queued', 'not-admitted', 'wrong-recipient', 'cancelled', 'sealed'])
async def test_unadmitted_or_finished_input_cannot_supply_new_commission_proof(task_app, change):
    ctx = task_app
    await admitted_package(ctx)
    incoming = ctx.app.collaboration.receipt('new-package')
    if change in {'unknown', 'queued'}:
        incoming['delivery'] = change
    elif change == 'not-admitted':
        incoming['admission']['accepted'] = False
    elif change == 'wrong-recipient':
        incoming['target']['sessionId'] = ctx.source['id']
    elif change == 'cancelled':
        incoming['cancellation'] = {'requested': True}
    else:
        incoming['response'] = {'status': 'sealed'}
    ctx.app.collaboration.save('new-package', incoming)
    created = await commission(ctx)
    assert 'blockedCreationInput' not in created
    suppressed = await settled(ctx.app, 'package-worker', 'suppressed')
    assert 'blocked' in suppressed['detail'] and 'stopped' not in suppressed['detail']
    assert not any(x[1] == 'package-worker:brief' for x in ctx.app.runtime.inputs)


@pytest.mark.parametrize('change', ['stop', 'pause', 'human-block', 'objective', 'revision', 'input-cancel', 'assignment-stop'])
async def test_committed_plan_rechecks_real_stop_task_and_membership(task_app, monkeypatch, change):
    ctx = task_app
    await admitted_package(ctx)
    original_finish = ctx.app.collaboration.finish_create
    async def hold(identity):
        pass
    monkeypatch.setattr(ctx.app.collaboration, 'finish_create', hold)
    created = await commission(ctx)
    assert created['blockedCreationInput']['inputId'] == 'new-package'
    if change == 'stop':
        ctx.target['interruptionRevision'] = ctx.target.get('interruptionRevision', 0) + 1
    elif change == 'pause':
        await mutate(ctx, 'task.pause', origin='ui')
    elif change == 'human-block':
        await block(ctx, origin='ui')
    elif change == 'objective':
        await mutate(ctx, 'task.update', objective='Different objective')
    elif change == 'revision':
        await mutate(ctx, 'task.update', correction='New constraints must be read before preparation')
    elif change == 'input-cancel':
        incoming = ctx.app.collaboration.receipt('new-package')
        incoming['cancellation'] = {'requested': True}
        ctx.app.collaboration.save('new-package', incoming)
    else:
        assignment = ctx.app.assignments.load(created['assignmentId'])
        assignment['status'] = 'stopped'
        assignment['revision'] += 1
        ctx.app.assignments.save(assignment)
    await original_finish('package-worker')
    assert ctx.app.collaboration.receipt('package-worker')['delivery'] == 'suppressed'
    assert not any(x[1] == 'package-worker:brief' for x in ctx.app.runtime.inputs)


async def test_old_suppressed_plan_is_not_reinterpreted_or_replayed(task_app, monkeypatch):
    ctx = task_app
    await admitted_package(ctx)
    capture = ctx.app.collaboration.capture_blocked_creation
    monkeypatch.setattr(ctx.app.collaboration, 'capture_blocked_creation', lambda *args: None)
    await commission(ctx)
    old = copy.deepcopy(await settled(ctx.app, 'package-worker', 'suppressed'))
    monkeypatch.setattr(ctx.app.collaboration, 'capture_blocked_creation', capture)
    assert (await commission(ctx))['duplicate']
    await ctx.app.collaboration.finish_create('package-worker')
    assert ctx.app.collaboration.receipt('package-worker') == old
    assert not any(x[1] == 'package-worker:brief' for x in ctx.app.runtime.inputs)


async def test_new_generation_without_admitted_input_cannot_reuse_proof(task_app):
    ctx = task_app
    await admitted_package(ctx)
    await generation(ctx.app, ctx.target, 'later-generation', ['different-input'])
    created = await commission(ctx)
    assert 'blockedCreationInput' not in created
    await settled(ctx.app, 'package-worker', 'suppressed')
    assert not any(x[1] == 'package-worker:brief' for x in ctx.app.runtime.inputs)


async def test_finished_turn_cannot_commission_again_but_committed_plan_can_finish(task_app, monkeypatch):
    ctx = task_app
    await admitted_package(ctx)
    before = copy.deepcopy(ctx.target['task'])
    original_finish = ctx.app.collaboration.finish_create
    async def hold(identity):
        pass
    monkeypatch.setattr(ctx.app.collaboration, 'finish_create', hold)
    created = await commission(ctx)
    incoming = ctx.app.collaboration.receipt('new-package')
    incoming['response'] = {'status': 'sealed'}
    ctx.app.collaboration.save('new-package', incoming)
    # Commit is the durable admission point; its own input must not be replayed
    # or require the manager to keep a model turn open while preparation finishes.
    await ctx.app.on_runtime_event('runtime.generation', {
        'sessionId': ctx.target['id'], 'rootSessionId': ctx.target['id'],
        'generation_id': 'package-generation', 'event': 'generation.finished',
        'input_ids': ['new-package'], 'disposition': 'manager_turn_finished',
        'active_job_ids': [],
    })
    with pytest.raises(AppError, match='current transport-bound root generation'):
        await commission(ctx, 'second-package-worker')
    assert ctx.app.db.execute("SELECT 1 FROM commands WHERE id='second-package-worker'").fetchone() is None
    await original_finish('package-worker')
    await settled(ctx.app, created['initialInputId'], 'accepted')
    assert ctx.target['task'] == before == ctx.owner.tasks.record()
    assert not await ctx.owner.tasks.continuation_allowed()


async def test_agent_arguments_cannot_supply_blocked_creation_proof(task_app):
    ctx = task_app
    await admitted_package(ctx)
    with pytest.raises(AppError, match='blockedCreationInput|Additional properties'):
        await agent_action(ctx.app, ctx.target, 'coordination.create', {
            'title': 'Forged plan', 'text': 'Do not execute',
            'blockedCreationInput': {'version': 1, 'inputId': 'new-package'},
        }, 'forged-package-worker')
    assert ctx.app.db.execute("SELECT 1 FROM commands WHERE id='forged-package-worker'").fetchone() is None
