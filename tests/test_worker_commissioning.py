"""One manager commissions many isolated goal-driven roots without setup turns.

Git, creation receipts, task persistence and admission are real owners. The
runtime adapter substitutes only module mounting/provider execution: no paid
model request, native-process restart or model efficacy is claimed here.
"""
import asyncio
import copy
import json
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from amplifier_web.management import Management
from amplifier_web.service import AppService, AppError
from test_collaborative_workspaces import app, Runtime, agent_action, generation, finish, settled, until
from test_peer_creation_operation import commission, plan, initial_accepted
from test_task_continuity import controls
from test_worktrees import repository


class GoalRuntime(Runtime):
    def __init__(self):
        super().__init__()
        self.controllers = {}
        self.observed = []
        self.preparing = set()
        self.concurrent_preparations = 0
        self.preparation_barrier = None

    async def start(self, session, emit, *, guard=None, **kwargs):
        if guard:
            guard()
        if self.preparation_barrier and session.get('collaboration', {}).get('checkoutId'):
            self.preparing.add(session['id'])
            self.concurrent_preparations = max(self.concurrent_preparations, len(self.preparing))
            if len(self.preparing) == 10:
                self.preparation_barrier.set()
            await asyncio.wait_for(self.preparation_barrier.wait(), 10)
        if session['id'] not in self.controllers:
            control = controls(session['id'])
            await control.restore()
            self.controllers[session['id']] = control
        await emit('runtime.status', {'sessionId': session['id'], 'status': 'ready'})

    async def control(self, sid, operation, args, *, guard=None):
        if guard:
            guard()
        return await self.controllers[sid].perform(operation, args)

    async def collaboration_input(self, session, args, guard, emit):
        if session.get('collaboration', {}).get('checkoutId'):
            saved = json.loads((self.app.data_dir / 'sessions' / session['id'] / 'control-state.json').read_text())
            operation = self.app.collaboration.receipt(session['collaboration']['requestId'])
            checkout = self.app.worktrees.record(session['id'], operation['checkoutId'])
            assert checkout['status'] == 'ready'
            assert session['workingDirectory'] == checkout['path']
            assert Path(checkout['path'], 'a.txt').read_text() == 'original\n'
            assert saved['task']['status'] == 'active'
            assert saved['task']['objective'] == operation['objective']['objective']
            assert saved['goal']['task_id'] == saved['task']['id']
            assert saved['taskReceipts'][operation['requestId'] + ':objective']['receipt']['taskId'] == saved['task']['id']
            self.observed.append((session['id'], checkout['path'], saved['task']['id']))
        return await super().collaboration_input(session, args, guard, emit)

    async def close(self):
        for controller in self.controllers.values():
            await controller.close()
        self.controllers.clear()


def install_runtime(app, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(app.data_dir))
    runtime = app.runtime = GoalRuntime()
    runtime.app = app
    app.management = Management(app)
    return runtime


def execution(app, root):
    return {'kind': 'worktree', 'repositoryPath': str(root),
            'sourceRevision': app.worktrees.git.inspect(root)['sourceRevision']}


async def test_ten_independent_workers_have_placement_and_saved_goals_before_any_input(app, tmp_path, monkeypatch):
    runtime = install_runtime(app, monkeypatch)
    runtime.preparation_barrier = asyncio.Event()
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    placement = execution(app, root)
    selected, view = app.state['selectedSessionId'], copy.deepcopy(app.state['view'])
    requests = await asyncio.gather(*(commission(app, source, f'worker-{i}',
        title=f'Independent change {i}', objective=f'Complete and verify change {i}',
        constraints=['Preserve unrelated work'], execution=placement) for i in range(10)))
    for request in requests:
        await initial_accepted(app, request['initialInputId'])
    assert len(runtime.observed) == 10
    assert runtime.concurrent_preparations == 10
    assert len({row[1] for row in runtime.observed}) == 10
    assert len({row[2] for row in runtime.observed}) == 10
    assert app.state['selectedSessionId'] == selected and app.state['view'] == view
    assert (root / 'a.txt').read_text() == 'original\n'
    assignment = app.assignments.current(source)
    assert len([member for member in assignment['members'].values() if member.get('role') == 'commissioned']) == 10
    # Distinct checkout bytes prove writer isolation, not merely different labels.
    for sid, path, _ in runtime.observed:
        Path(path, 'a.txt').write_text(sid)
    for sid, path, _ in runtime.observed:
        assert Path(path, 'a.txt').read_text() == sid
    for request in requests:
        assert (await commission(app, source, request['requestId'],
            title=f"Independent change {requests.index(request)}",
            objective=f"Complete and verify change {requests.index(request)}",
            constraints=['Preserve unrelated work'], execution=placement))['duplicate']
    assert len(runtime.inputs) == 10 and len(app.worktrees.git.records()) == 10
    # A genuine negative result returns to the manager; correction uses the
    # same worker and original goal instead of another commissioning cycle.
    failed = requests[0]
    target = app._session(failed['sessionId'])
    goal_id = app.coordination.task(target['id'])['id']
    await generation(app, target, 'failed-check', [failed['initialInputId']])
    await agent_action(app, target, 'coordination.reply', {
        'requestId': failed['initialInputId'], 'kind': 'result', 'outcome': 'failed',
        'text': 'The fixture assertion failed; correction is required.'}, 'failure-report')
    await finish(app, target, failed['initialInputId'])
    await app.on_runtime_event('runtime.status', {'sessionId': target['id'], 'status': 'idle'})
    result = await agent_action(app, source, 'coordination.result',
        {'requestId': failed['requestId']}, 'review-failure')
    assert result['result']['initialRequest']['response']['outcome'] == 'failed'
    assert result['result']['qualified'] is False
    # Restore a clean source artifact, as the corrected work itself would do.
    Path(target['workingDirectory'], 'a.txt').write_text('original\n')
    await agent_action(app, source, 'coordination.send', {
        'sessionId': target['id'], 'text': 'Correct the failed assertion and finish the same objective.',
        'mode': 'queue'}, 'correct-existing-worker')
    await settled(app, 'correct-existing-worker', 'accepted')
    assert app.coordination.task(target['id'])['id'] == goal_id
    assert len(app.worktrees.git.records()) == 10
    worker_ids = {request['sessionId'] for request in requests}
    assert len([row for row in runtime.inputs if row[0] in worker_ids]) == 11
    assert len([row for row in runtime.inputs if row[0] == source['id']]) == 1


@pytest.mark.parametrize('stop', [False, True])
async def test_restart_after_checkout_commit_recovers_receipt_without_duplicate_git_or_goal(app, tmp_path, monkeypatch, stop):
    import amplifier_web.worker_commissioning as commissioning
    install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = commissioning.prepare_objective
    async def suspend(*args):
        entered.set()
        await release.wait()
        return await original(*args)
    monkeypatch.setattr(commissioning, 'prepare_objective', suspend)
    request = await commission(app, source, objective='Complete verified work', execution=execution(app, root))
    await asyncio.wait_for(entered.wait(), 5)
    if stop:
        source['interruptionRevision'] = source.get('interruptionRevision', 0) + 1
    app._publish()
    await app.close()
    monkeypatch.setattr(commissioning, 'prepare_objective', original)
    runtime = GoalRuntime()
    reopened = runtime.app = AppService(app.data_dir, runtime, workspace=app.default_workspace)
    reopened.management = Management(reopened)
    try:
        reopened.collaboration.start()
        await settled(reopened, request['requestId'], 'suppressed' if stop else 'created')
        if not stop:
            await initial_accepted(reopened, request['initialInputId'])
            assert len(runtime.observed) == 1
        else:
            assert not runtime.inputs
        assert len(reopened.worktrees.git.records()) == 1
    finally:
        await reopened.close()


async def test_failed_checkout_preserves_owner_and_fresh_corrected_commission_can_run(app, tmp_path, monkeypatch):
    runtime = install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    placement = execution(app, root)
    # A genuine stale-source refusal, not a fake test pass or hidden failure.
    (root / 'a.txt').write_text('new source revision\n')
    refused = await commission(app, source, 'stale', objective='Complete work', execution=placement)
    await settled(app, refused['requestId'], 'not_sent')
    assert app.collaboration.receipt(refused['requestId'])['preparationFailure']['kind'] == 'checkout_not_started'
    assert app._session(refused['sessionId'])['status'] == 'idle'
    assert not any(row[0] == refused['sessionId'] for row in runtime.inputs)
    assert not app.worktrees.git.records()
    corrected = await commission(app, source, 'corrected', objective='Complete work', execution=execution(app, root))
    await initial_accepted(app, corrected['initialInputId'])
    assert len(runtime.observed) == 1
    assert app.collaboration.receipt(refused['requestId'])['delivery'] == 'not_sent'


async def test_clean_commission_ignores_large_retained_evidence_and_pins_requested_commit(app, tmp_path, monkeypatch):
    from amplifier_worktrees.git import MAX_BYTES, git
    runtime = install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    with (root / 'evidence.bin').open('wb') as stream:
        stream.truncate(MAX_BYTES + 1)
    (root / 'a.txt').write_text('local edit preserved\n')
    inspected = await agent_action(app, source, 'worktree.inspect',
        {'sessionId': source['id'], 'repositoryPath': str(root), 'mode': 'clean'}, 'inspect-clean-source')
    commit = inspected['result']['repository']['expectedCommit']
    request = await commission(app, source, 'explicit-clean', objective='Qualify the exact committed source',
        execution={'kind': 'worktree', 'repositoryPath': str(root), 'expectedCommit': commit})
    await initial_accepted(app, request['initialInputId'])
    assert len(runtime.observed) == 1
    operation = app.collaboration.receipt(request['requestId'])
    checkout = app.worktrees.git.get(operation['checkoutId'])
    assert checkout['expectedCommit'] == commit and checkout['head'] == commit
    assert git(root, 'show', 'HEAD:a.txt') == b'original\n'
    assert (root / 'a.txt').read_text() == 'local edit preserved\n'
    assert (root / 'evidence.bin').stat().st_size == MAX_BYTES + 1
    assert not Path(checkout['path'], 'evidence.bin').exists()


async def test_commission_after_checkout_admission_failure_stays_unknown(app, tmp_path, monkeypatch):
    runtime = install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    request = await commission(app, source, 'partial-checkout', objective='Do not send after a partial checkout',
        execution={'kind': 'worktree', 'repositoryPath': str(root),
                   'expectedCommit': app.worktrees.git.inspect(root, mode='clean')['expectedCommit'], 'branch': 'main'})
    await settled(app, request['requestId'], 'unknown')
    assert not any(row[0] == request['sessionId'] for row in runtime.inputs)
    assert app.worktrees.git.records()[0]['status'] == 'partial'
    assert not app.db.execute('SELECT 1 FROM commands WHERE id=?', (request['initialInputId'],)).fetchone()
    assert 'preparationFailure' not in app.collaboration.receipt(request['requestId'])


async def test_commissioned_objective_is_not_an_inherited_manager_goal(app, monkeypatch):
    runtime = install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    inherited = {'capacity': {'revision': 7, 'enabled': True, 'maxTotalTokens': 500000,
                              'maxCostUsd': 15, 'unknownPolicy': 'pause'}}
    (app.data_dir / 'sessions' / source['id'] / 'control-state.json').write_text(json.dumps(inherited))
    request = await commission(app, source, objective='Complete this independent assignment',
                               constraints=['Only this assignment'])
    await initial_accepted(app, request['initialInputId'])
    target = app._session(request['sessionId'])
    task = app.coordination.task(target['id'])
    assert task['objective'] == 'Complete this independent assignment'
    assert task['constraints'] == ['Only this assignment']
    assert target['workspace'] == source['workspace']
    assert target['workingDirectory'] == source['workspace']
    assert len(runtime.inputs) == 1
    saved = json.loads((app.data_dir / 'sessions' / target['id'] / 'control-state.json').read_text())
    for key, value in inherited['capacity'].items():
        assert saved['capacity'][key] == (0 if key == 'revision' else value)


async def test_restart_after_objective_commit_reuses_exact_task_receipt(app, tmp_path, monkeypatch):
    import amplifier_web.worker_commissioning as commissioning
    install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = commissioning.task_continuity.dispatch
    async def suspend(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result
    monkeypatch.setattr(commissioning.task_continuity, 'dispatch', suspend)
    request = await commission(app, source, objective='Finish without resetting consumed work', execution=execution(app, root))
    await asyncio.wait_for(entered.wait(), 5)
    task = copy.deepcopy(app.coordination.task(request['sessionId']))
    await app.close()
    monkeypatch.setattr(commissioning.task_continuity, 'dispatch', original)
    runtime = GoalRuntime()
    reopened = runtime.app = AppService(app.data_dir, runtime, workspace=app.default_workspace)
    reopened.management = Management(reopened)
    try:
        reopened.collaboration.start()
        await initial_accepted(reopened, request['initialInputId'])
        current = reopened.coordination.task(request['sessionId'])
        assert current['id'] == task['id'] and current['revision'] == task['revision']
        assert len(runtime.inputs) == 1
        assert len(reopened.worktrees.git.records()) == 1
    finally:
        await reopened.close()


async def test_outside_repository_is_refused_before_root_or_checkout(app, tmp_path):
    from amplifier_web.service import AppError
    source = app.state['sessions'][0]
    plan(app, source)
    outside = tmp_path.parent / 'outside-commission'
    outside.mkdir()
    root = repository(outside)
    with pytest.raises(AppError, match='inside this task'):
        await commission(app, source, execution=execution(app, root))
    assert len(app.state['sessions']) == 2
    assert not app.worktrees.git.records()


@pytest.mark.parametrize('change', ['stop', 'placement', 'configuration'])
async def test_changed_target_cannot_start_after_checkout_preparation(app, tmp_path, monkeypatch, change):
    import amplifier_web.worker_commissioning as commissioning
    runtime = install_runtime(app, monkeypatch)
    source = app.state['sessions'][0]
    plan(app, source)
    root = repository(tmp_path)
    original = commissioning.prepare_objective
    async def changed(owner, identity):
        target = app._session(owner.receipt(identity)['sessionId'])
        if change == 'stop':
            target['interruptionRevision'] = 1
        elif change == 'placement':
            target['workingDirectory'] = str(root)
        else:
            target['configurationBusy'] = True
        return await original(owner, identity)
    monkeypatch.setattr(commissioning, 'prepare_objective', changed)
    request = await commission(app, source, objective='Do not begin after a changed boundary',
                               execution=execution(app, root))
    await settled(app, request['requestId'], 'unknown')
    assert not any(row[0] == request['sessionId'] for row in runtime.inputs)
    assert len(app.worktrees.git.records()) == 1
    assert app.worktrees.git.records()[0]['sessionId'] == request['sessionId']


def recovery_boundary(runtime):
    """Substitute native ownership only; Git and native task persistence are real."""
    runtime.boundary_busy = False
    @contextmanager
    def stopped(session):
        if runtime.boundary_busy:
            raise ValueError('A native writer still owns this worker')
        yield {'sessionId': session['id'], 'nativeSessionId': session['id'], 'workerAbsent': True}
    runtime.stopped_boundary = stopped


async def failed_objective(app, tmp_path, monkeypatch, *, committed=False):
    import amplifier_web.worker_commissioning as commissioning
    runtime = install_runtime(app, monkeypatch)
    recovery_boundary(runtime)
    source = app.state['sessions'][0]
    source['task'] = {'id': 'manager-task', 'revision': 60, 'status': 'active', 'continuationEpoch': 3}
    plan(app, source)
    root = repository(tmp_path)
    original = commissioning.task_continuity.dispatch
    async def fail(*args, **kwargs):
        if committed:
            await original(*args, **kwargs)
        target = app._session(args[2]['sessionId'])
        target.update(status='error', failure={'category': 'runtime_startup', 'message': 'Synthetic startup loss'})
        raise RuntimeError('Lost worker startup or objective acknowledgment')
    monkeypatch.setattr(commissioning.task_continuity, 'dispatch', fail)
    request = await commission(app, source, objective='Finish the same verified change',
                              constraints=['Keep the original checkout'], execution=execution(app, root),
                              returnNotification=False)
    await settled(app, request['requestId'], 'unknown')
    await until(lambda: request['requestId'] not in app.collaboration.creating)
    monkeypatch.setattr(commissioning.task_continuity, 'dispatch', original)
    return runtime, source, request, copy.deepcopy(app.collaboration.receipt(request['requestId']))


async def recover_commission(app, source, request, identity='recover'):
    return await agent_action(app, source, 'coordination.recoverCreation',
                              {'requestId': request['requestId']}, identity)


@pytest.mark.parametrize('committed', [False, True])
async def test_explicit_commission_recovery_reuses_root_checkout_and_objective_once(app, tmp_path, monkeypatch, committed):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch, committed=committed)
    target = app._session(request['sessionId'])
    before = copy.deepcopy(app.coordination.task(target['id']))
    roots = len(app.state['sessions'])
    assignment = app.assignments.current(source)
    assignment['members'][source['id']]['joinedAt'] = original['acceptedAt'] - 1
    app.assignments.save(assignment)
    source['task']['revision'] += 1  # Progress did not replace the manager's authority.
    results = await asyncio.gather(recover_commission(app, source, request), recover_commission(app, source, request))
    recovered = next(row for row in results if not row.get('duplicate'))
    assert sum(bool(row.get('duplicate')) for row in results) == 1
    await initial_accepted(app, recovered['initialInputId'])
    assert recovered['recoveryOf'] == request['requestId']
    assert recovered['acceptedAt'] > original['acceptedAt']
    assert recovered['initialInputId'] != request['initialInputId']
    saved = json.loads((app.data_dir / 'sessions' / target['id'] / 'control-state.json').read_text())
    assert set(saved['taskReceipts']) == {request['requestId'] + ':objective'}
    assert saved['task']['objective'] == original['objective']['objective']
    assert saved['task']['constraints'] == original['objective']['constraints']
    if committed:
        assert saved['task']['id'] == before['id'] and saved['task']['revision'] == before['revision']
    assert app.collaboration.receipt(request['requestId']) == original
    assert target['collaboration'] == original['result']
    assert not app.db.execute('SELECT 1 FROM commands WHERE id=?', (request['initialInputId'],)).fetchone()
    assert len(app.state['sessions']) == roots and len(app.worktrees.git.records()) == 1
    assert [row[1] for row in runtime.inputs if row[0] == target['id']] == [recovered['initialInputId']]
    assert (await recover_commission(app, source, request))['duplicate']
    with pytest.raises(AppError, match='already has a recovery'):
        await recover_commission(app, source, request, 'different-recovery')
    assert len([row for row in runtime.inputs if row[0] == target['id']]) == 1


@pytest.mark.parametrize('change', ['stop', 'paused', 'completed', 'member', 'readmitted', 'controls',
                                  'configuration', 'checkout', 'native-writer', 'unknown-brief'])
async def test_commission_recovery_refuses_changed_or_unknown_authority(app, tmp_path, monkeypatch, change):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    target = app._session(request['sessionId'])
    directory = app.data_dir / 'sessions' / target['id']
    if change == 'stop':
        target['interruptionRevision'] = 1
    elif change in {'paused', 'completed'}:
        source['task']['status'] = change
    elif change == 'member':
        assignment = app.assignments.current(source)
        assignment['members'][target['id']]['status'] = 'retired'
        app.assignments.save(assignment)
    elif change == 'readmitted':
        assignment = app.assignments.current(source)
        assignment['members'][source['id']]['joinedAt'] = original['acceptedAt'] + .01
        app.assignments.save(assignment)
    elif change == 'controls':
        (directory / 'control-state.json').write_text(json.dumps({'budget': {'maxIterations': 99}}))
    elif change == 'configuration':
        (directory / 'configuration.json').write_text('{}')
    elif change == 'checkout':
        Path(target['workingDirectory'], 'a.txt').write_text('Keep this changed work')
    elif change == 'native-writer':
        runtime.boundary_busy = True
    else:
        app.collaboration.insert(request['initialInputId'], 'unknown-input', {
            'commandAction': 'coordination.send', 'requestId': request['initialInputId'],
            'target': {'sessionId': target['id']}, 'delivery': 'unknown'})
    app.db.commit()
    control_before = (directory / 'control-state.json').read_bytes()
    with pytest.raises((AppError, ValueError, RuntimeError), match='changed|stopped|paused|completed|unsubmitted|unavailable|writer|member|retired|bound'):
        await recover_commission(app, source, request)
    assert not app.db.execute("SELECT 1 FROM commands WHERE id='recover'").fetchone()
    assert not runtime.inputs
    assert app.collaboration.receipt(request['requestId']) == original
    assert (directory / 'control-state.json').read_bytes() == control_before
    assert len(app.worktrees.git.records()) == 1


async def cancel_requester(app, source):
    await app.dispatch('conversation.stop', {'sessionId': source['id']},
                       origin='ui', command_id='cancel-requester')
    await until(lambda: source['status'] == 'stopped')
    assert source['interruptionRevision'] == 1
    # This scripted transport's stop emits only status. Supply its native
    # terminal observation too; never turn the old generation into new input.
    old = source['collaborationGeneration']
    await app.on_runtime_event('runtime.generation', {
        'sessionId': source['id'], 'rootSessionId': source['id'],
        'event': 'generation.detached', 'generation_id': old['id'], 'input_ids': old['inputIds']})
    assert source['collaborationGeneration']['terminal']


async def fresh_requester_input(app, runtime, source):
    await app.dispatch('conversation.send', {
        'sessionId': source['id'], 'text': 'Resume the task; deliberately recover the retained unsubmitted workers.',
        'expectedInterruptionRevision': source['interruptionRevision']},
        origin='ui', command_id='renewed-owner-input')
    await until(lambda: any(row[:2] == (source['id'], 'renewed-owner-input') for row in runtime.inputs))
    await generation(app, source, 'renewed-owner-generation', ['renewed-owner-input'],
                     interruption_revision=source['interruptionRevision'])


async def current_recovery(app, source, request, route):
    if route == 'agent':
        return await recover_commission(app, source, request)
    return await app.dispatch('coordination.recoverCreation',
        {'requestId': request['requestId'], 'senderSessionId': source['id']},
        origin=route, command_id='recover', include_state=False)


@pytest.mark.parametrize('route', ['agent', 'ui', 'user'])
async def test_recovery_after_cancel_uses_new_explicit_current_authority(app, tmp_path, monkeypatch, route):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    target = app._session(request['sessionId'])
    source_task = copy.deepcopy(source['task'])
    roots = len(app.state['sessions'])
    await cancel_requester(app, source)
    assert source['task'] == source_task
    assert app.collaboration.receipt(request['requestId']) == original
    if route == 'agent':
        await fresh_requester_input(app, runtime, source)
    elif route == 'user':
        # A deliberate current-user instruction binds the current task too;
        # the old task's identity is retained evidence, not renewed authority.
        source['task'] = {**source_task, 'id': 'renewed-owner-task', 'revision': 1, 'continuationEpoch': 1}
        source_task = copy.deepcopy(source['task'])
    recovered = await current_recovery(app, source, request, route)
    await initial_accepted(app, recovered['initialInputId'])
    assert recovered['sourceInterruptionRevision'] == source['interruptionRevision'] == 1
    assert recovered['sourceTaskId'] == source_task['id']
    assert recovered['sourceTaskContinuationEpoch'] == source_task['continuationEpoch']
    assert recovered['sourceGenerationId'] == ('renewed-owner-generation' if route == 'agent' else None)
    assert recovered['sourceInputIds'] == (['renewed-owner-input'] if route == 'agent' else [])
    assert app.collaboration.receipt(request['requestId']) == original
    assert original['sourceInterruptionRevision'] == 0
    assert target['collaboration'] == original['result']
    assert not app.db.execute('SELECT 1 FROM commands WHERE id=?', (original['initialInputId'],)).fetchone()
    assert [row[1] for row in runtime.inputs if row[0] == target['id']] == [recovered['initialInputId']]
    saved = json.loads((app.data_dir / 'sessions' / target['id'] / 'control-state.json').read_text())
    assert set(saved['taskReceipts']) == {original['requestId'] + ':objective'}
    assert len(app.state['sessions']) == roots and len(app.worktrees.git.records()) == 1
    assert (await current_recovery(app, source, request, route))['duplicate']


@pytest.mark.parametrize('fresh', [False, True])
async def test_recovery_rejects_cancelled_or_superseded_agent_binding(app, tmp_path, monkeypatch, fresh):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    old = copy.deepcopy(source['collaborationGeneration'])
    await cancel_requester(app, source)
    if fresh:
        await fresh_requester_input(app, runtime, source)
    with pytest.raises(AppError, match='current transport-bound'):
        await app.app_bridge('dispatch', {
            'action': 'coordination.recoverCreation', 'args': {'requestId': request['requestId']},
            'id': 'stale-recovery', '_runtimeSessionId': source['id'], '_generationId': old['id'],
            '_inputBindings': [{'inputId': identity, 'clientId': None} for identity in old['inputIds']]}, source['id'])
    assert not app.db.execute("SELECT 1 FROM commands WHERE id='stale-recovery'").fetchone()
    assert app.collaboration.receipt(request['requestId']) == original
    assert not any(row[0] == request['sessionId'] for row in runtime.inputs)


@pytest.mark.parametrize('route', ['agent', 'ui', 'user'])
async def test_recovery_cannot_name_another_original_owner(app, tmp_path, monkeypatch, route):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    other = next(row for row in app.state['sessions'] if row['id'] not in {source['id'], request['sessionId']})
    if route == 'agent':
        await generation(app, other, 'other-current-generation', ['other-input'])
    with pytest.raises(AppError, match='your settled commissioning'):
        await current_recovery(app, other, request, route)
    assert not app.db.execute("SELECT 1 FROM commands WHERE id='recover'").fetchone()
    assert app.collaboration.receipt(request['requestId']) == original
    assert not runtime.inputs


async def test_recovery_rejects_agent_without_current_input_binding(app, tmp_path, monkeypatch):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    await cancel_requester(app, source)
    await fresh_requester_input(app, runtime, source)
    with pytest.raises(AppError, match='current transport-bound input'):
        await agent_action(app, source, 'coordination.recoverCreation',
                           {'requestId': request['requestId']}, 'unbound-recovery', inputs=[])
    assert not app.db.execute("SELECT 1 FROM commands WHERE id='unbound-recovery'").fetchone()
    assert app.collaboration.receipt(request['requestId']) == original
    assert not any(row[0] == request['sessionId'] for row in runtime.inputs)


@pytest.mark.parametrize('route', ['agent', 'ui'])
@pytest.mark.parametrize('change', ['stop', 'task', 'epoch'])
async def test_recovery_rechecks_new_authority_after_admission(app, tmp_path, monkeypatch, route, change):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    await cancel_requester(app, source)
    if route == 'agent':
        await fresh_requester_input(app, runtime, source)
    finish_create = app.collaboration.finish_create
    release = asyncio.Event()
    async def wait_before_preparation(identity):
        await release.wait()
        return await finish_create(identity)
    monkeypatch.setattr(app.collaboration, 'finish_create', wait_before_preparation)
    recovered = await current_recovery(app, source, request, route)
    if change == 'stop':
        await app.dispatch('conversation.stop', {'sessionId': source['id']},
                           origin='ui', command_id='cancel-recovery')
        await until(lambda: source['status'] == 'stopped')
        assert source['interruptionRevision'] == 2
    elif change == 'task':
        source['task']['id'] = 'replaced-after-admission'
    else:
        source['task']['continuationEpoch'] += 1
    release.set()
    await settled(app, recovered['requestId'], 'suppressed')
    assert app.collaboration.receipt(request['requestId']) == original
    assert not app.db.execute('SELECT 1 FROM commands WHERE id=?', (recovered['initialInputId'],)).fetchone()
    assert not any(row[0] == request['sessionId'] for row in runtime.inputs)


async def test_user_recovery_does_not_recapture_cancel_during_checkout_inspection(app, tmp_path, monkeypatch):
    import amplifier_web.worker_commissioning as commissioning
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    await cancel_requester(app, source)
    inspect = commissioning.inspect_checkout
    entered, release = threading.Event(), threading.Event()
    def inspect_after_wait(*args):
        entered.set()
        assert release.wait(5)
        return inspect(*args)
    monkeypatch.setattr(commissioning, 'inspect_checkout', inspect_after_wait)
    pending = asyncio.create_task(current_recovery(app, source, request, 'ui'))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await app.dispatch('conversation.stop', {'sessionId': source['id']},
                           origin='ui', command_id='cancel-recovery-before-admission')
        await until(lambda: source['status'] == 'stopped')
        release.set()
        with pytest.raises(AppError, match='current recovery instruction changed'):
            await pending
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    assert source['interruptionRevision'] == 2
    assert not app.db.execute("SELECT 1 FROM commands WHERE id='recover'").fetchone()
    assert app.collaboration.receipt(request['requestId']) == original
    assert not runtime.inputs


async def test_recovery_restart_after_objective_commit_never_replays_old_brief(app, tmp_path, monkeypatch):
    import amplifier_web.worker_commissioning as commissioning
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    dispatch = commissioning.task_continuity.dispatch
    async def wait_after_commit(*args, **kwargs):
        result = await dispatch(*args, **kwargs)
        entered.set()
        await release.wait()
        return result
    monkeypatch.setattr(commissioning.task_continuity, 'dispatch', wait_after_commit)
    recovered = await recover_commission(app, source, request)
    await asyncio.wait_for(entered.wait(), 5)
    task = copy.deepcopy(app.coordination.task(request['sessionId']))
    assert not runtime.inputs
    await app.close()
    monkeypatch.setattr(commissioning.task_continuity, 'dispatch', dispatch)
    runtime = GoalRuntime()
    recovery_boundary(runtime)
    reopened = runtime.app = AppService(app.data_dir, runtime, workspace=app.default_workspace)
    reopened.management = Management(reopened)
    failures = []
    finish_recovery = commissioning.finish_recovery
    async def traced(*args, **kwargs):
        try:
            return await finish_recovery(*args, **kwargs)
        except Exception as error:
            target = reopened._session(request['sessionId'])
            failures.append([str(error), {key: target.get(key) for key in
                ('status', 'interruptionRevision', 'collaborationGeneration', 'messages', 'configurationBusy', 'configurationPending', 'fileAccessPending')}])
            raise
    monkeypatch.setattr(commissioning, 'finish_recovery', traced)
    try:
        reopened.collaboration.start()
        await until(lambda: reopened.collaboration.receipt(recovered['requestId'])['delivery'] in {'created', 'unknown', 'suppressed'})
        assert reopened.collaboration.receipt(recovered['requestId'])['delivery'] == 'created', failures
        await initial_accepted(reopened, recovered['initialInputId'])
        current = reopened.coordination.task(request['sessionId'])
        assert current['id'] == task['id'] and current['revision'] == task['revision']
        assert reopened.collaboration.receipt(request['requestId']) == original
        assert [row[1] for row in runtime.inputs] == [recovered['initialInputId']]
        assert len(reopened.worktrees.git.records()) == 1
    finally:
        await reopened.close()


async def test_recovery_native_mount_rejects_controls_changed_after_host_admission(app, tmp_path, monkeypatch):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    start = runtime.start
    async def changed(session, emit, **kwargs):
        if session['id'] == request['sessionId']:
            path = app.data_dir / 'sessions' / session['id'] / 'control-state.json'
            path.write_text(json.dumps({'capacity': {'revision': 8, 'enabled': False}}))
        return await start(session, emit, **kwargs)
    runtime.start = changed
    recovered = await recover_commission(app, source, request)
    await settled(app, recovered['requestId'], 'unknown')
    assert not app.coordination.task(request['sessionId'])
    assert not runtime.inputs
    assert app.collaboration.receipt(request['requestId']) == original


@pytest.mark.parametrize('stop_owner', ['target', 'requester'])
async def test_recovery_rechecks_stop_at_the_initial_input_transaction(app, tmp_path, monkeypatch, stop_owner):
    runtime, source, request, original = await failed_objective(app, tmp_path, monkeypatch)
    if stop_owner == 'requester':
        await cancel_requester(app, source)
        await fresh_requester_input(app, runtime, source)
    loaded = app.history.ensure_loaded
    async def stop_before_send(sid, *args, **kwargs):
        result = await loaded(sid, *args, **kwargs)
        row = app.db.execute("SELECT receipt FROM commands WHERE id='recover'").fetchone()
        if sid == request['sessionId'] and row and json.loads(row[0])['phase'] == 'objective_ready':
            if stop_owner == 'target':
                app._session(sid).update(status='stopped', interruptionRevision=1)
            else:
                await app.dispatch('conversation.stop', {'sessionId': source['id']},
                                   origin='ui', command_id='late-cancel-requester')
        return result
    monkeypatch.setattr(app.history, 'ensure_loaded', stop_before_send)
    recovered = await recover_commission(app, source, request)
    await settled(app, recovered['requestId'], 'unknown' if stop_owner == 'target' else 'suppressed')
    assert not app.db.execute('SELECT 1 FROM commands WHERE id=?', (recovered['initialInputId'],)).fetchone()
    assert not any(row[0] == request['sessionId'] for row in runtime.inputs)
    assert app.collaboration.receipt(request['requestId']) == original
