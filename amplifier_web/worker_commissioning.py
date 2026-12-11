"""Preparation steps of coordination.create, before its first input is admitted.

The existing Git receipt owns the checkout; the existing task controller owns
its objective. This module adds no scheduler, writer lease or task store.
"""
import asyncio
import copy
import json
import time
import uuid
from pathlib import Path

from . import task_continuity
from .task_binding import continuation_epoch
from amplifier_operations.coordination import fingerprint


def original_binding(receipt):
    # Notification delivery can settle independently. It is not preparation
    # authority and must not make a saved recovery depend on a changing wait.
    return fingerprint({key: receipt.get(key) for key in (
        'accepted', 'acceptedAt', 'commandAction', 'creationVersion', 'protocol', 'requestId',
        'senderSessionId', 'sessionId', 'workspace', 'sourceWorkingDirectory',
        'assignmentId', 'sourceTaskId', 'sourceTaskContinuationEpoch',
        'sourceInterruptionRevision', 'phase', 'delivery', 'result', 'objective',
        'execution', 'checkoutId', 'initialInputId', 'workReferences')})


def read_control_file(app, target, filename):
    directory = app.data_dir / 'sessions' / (target.get('runtimeSessionId') or target['id'])
    path = directory / filename
    if directory.is_symlink() or path.is_symlink():
        raise ValueError('The commissioned worker configuration is not a direct owner file.')
    with path.open('rb') as stream:
        raw = stream.read(task_continuity.CONTROL_BYTES + 1)
    if len(raw) > task_continuity.CONTROL_BYTES:
        raise ValueError('The commissioned worker configuration exceeds its read limit.')
    return json.loads(raw)


def recovery_guard(owner, receipt, *, config=None):
    if not receipt.get('recoveryOf'):
        return
    app = owner.service
    original = owner.receipt(receipt['recoveryOf'])
    target = app._session(receipt['sessionId'])
    if reason := app.assignments.request_membership_reason(original):
        raise ValueError(reason)
    if (original_binding(original) != receipt['recoveryOriginal']
            or app.db.execute('SELECT 1 FROM commands WHERE id=?', (original['initialInputId'],)).fetchone()
            or any(target.get(key) != value for key, value in receipt['recoveryTarget'].items())
            or (target.get('runtimeSessionId') or target['id']) != target['id']
            or (target.get('nativeIdentity') or target['id']) != target['id']):
        raise ValueError('The original commissioning boundary changed; no initial brief was sent.')
    if config is None:
        row = app.db.execute('SELECT configuration FROM collaboration_preparations WHERE request_id=?',
                             (receipt['requestId'],)).fetchone()
        config = json.loads(row[0]) if row else None
    if (not config or fingerprint(config) != receipt['result']['configurationHash']
            or read_control_file(app, target, 'configuration.json') != config['plan']):
        raise ValueError('The captured worker configuration changed; no initial brief was sent.')
    if receipt.get('execution'):
        retained = app.worktrees.record(target['id'], receipt['checkoutId'])
        if retained != receipt['recoveryCheckout']:
            raise ValueError('The commissioned checkout ownership changed; no initial brief was sent.')


def inspect_checkout(app, receipt):
    if not receipt.get('execution'):
        return None
    checkout = app.worktrees.record(receipt['sessionId'], receipt['checkoutId'])
    execution = receipt['execution']
    if (checkout.get('status') != 'ready' or checkout.get('owned') is not True
            or checkout.get('mode') != 'clean'
            or checkout.get('path') != receipt['result']['workingDirectory']
            or checkout.get('source') != execution['repositoryPath']
            or checkout.get('sourceRevision') != execution.get('sourceRevision')
            or checkout.get('expectedCommit') != execution.get('expectedCommit')
            or execution.get('expectedCommit') is not None and checkout.get('head') != execution['expectedCommit']):
        raise ValueError('The original commissioned checkout is not confirmed ready.')
    app.worktrees.check_host(checkout)
    path = Path(checkout['path'])
    if path.is_symlink() or path.resolve() != path:
        raise ValueError('The commissioned checkout path changed.')
    current = app.worktrees.git.inspect(path)
    if (current['dirty'] or current['head'] != checkout['head']
            or current['root'] != checkout['path'] or current['repository'] != checkout['repository']
            or current['branch'] != (checkout.get('branch') or '')):
        raise ValueError('The commissioned checkout changed; retain its work before recovery.')
    return checkout


async def recover(owner, source, args, origin, identity):
    """Explicit new authority for an unsubmitted commission, never receipt repair."""
    app = owner.service
    if not isinstance(identity, str) or not identity or len(identity) > 190:
        owner.error('Commissioning recovery requires a stable command ID.', 400)
    digest = fingerprint(['coordination.recoverCreation', args, origin, source['id']])
    async with app.lock:
        if duplicate := owner.duplicate(identity, digest):
            return duplicate
        original = owner.receipt(args['requestId'])
        if (original.get('commandAction') != 'coordination.create' or original.get('creationVersion') != 1
                or original.get('delivery') != 'unknown' or original.get('phase') != 'installing_objective'
                or original.get('senderSessionId') != source['id'] or not original.get('objective')
                or original.get('recoveryOf') or original['requestId'] in owner.creating):
            owner.error('Recover only your settled commissioning attempt before its initial brief.', 409)
        if origin not in {'ui', 'user'} and args.get('senderSessionId') not in {None, source['id']}:
            owner.error('A model cannot impersonate a different commissioning owner.', 403)
        source_task = source.get('task') or app.coordination.task(source['id'])
        if source_task.get('status') in {'paused', 'completed'}:
            owner.error('The current requesting task is paused or completed.', 409)
        # The old receipt selects retained objects, never renewed execution
        # authority. Capture the deliberate current instruction before yielding;
        # Cancel during checkout inspection must fence a user request too.
        authority = {'sourceTaskId': source_task.get('id'),
                     'sourceTaskRevision': source_task.get('revision'),
                     'sourceTaskContinuationEpoch': continuation_epoch(source_task),
                     'sourceTaskStatus': source_task.get('status'), 'origin': origin,
                     **owner.lineage(source, origin)}
        if origin not in {'ui', 'user'} and not authority['sourceInputIds']:
            owner.error('Commissioning recovery requires current transport-bound input.', 409)
        current = {**original, **authority, 'recoveryOf': original['requestId']}
        current.pop('blockedCreationInput', None)
        if source_task.get('status') == 'blocked':
            owner.capture_blocked_creation(current, source, source_task)
            if current.get('blockedCreationInput'):
                authority['blockedCreationInput'] = copy.deepcopy(current['blockedCreationInput'])
        if reason := owner.creation_guard(current):
            owner.error(reason, 409)
    checkout = await asyncio.to_thread(inspect_checkout, app, original)
    async with app.lock, app.assignments.mutation(source, identity):
        if duplicate := owner.duplicate(identity, digest):
            return duplicate
        from .workspace_work_effects import guard as work_guard
        from .update_drain import wait_admission
        work_guard(app, 'coordination.recoverCreation', args, origin, source['id'], final=True)
        wait_admission(app, 'coordination.create', args, origin, source['id'])
        if original_binding(owner.receipt(original['requestId'])) != original_binding(original):
            owner.error('The original commissioning attempt changed.', 409)
        prior = app.db.execute("SELECT id FROM commands WHERE json_extract(receipt,'$.recoveryOf')=?",
                               (original['requestId'],)).fetchone()
        if prior:
            owner.error('This commission already has a recovery request. Inspect ' + prior[0] + '.', 409)
        if owner.lineage(source, origin) != {key: authority[key] for key in (
                'sourceGenerationId', 'sourceInputIds', 'sourceInterruptionRevision')}:
            owner.error('The current recovery instruction changed before admission.', 409)
        row = app.db.execute('SELECT configuration FROM collaboration_preparations WHERE request_id=?',
                             (original['requestId'],)).fetchone()
        config = json.loads(row[0]) if row else None
        if not config or fingerprint(config) != original['result']['configurationHash']:
            owner.error('The original commissioning plan is unavailable or changed.', 409)
        target = app._session(original['sessionId'])
        root = app.db.execute('SELECT receipt FROM commands WHERE id=?', (original['requestId'] + ':create',)).fetchone()
        created = json.loads(root[0]) if root else {}
        if (created.get('accepted') is not True or created.get('sessionId') != target['id']
                or app.db.execute("SELECT 1 FROM commands WHERE json_extract(receipt,'$.commandAction')='coordination.send' AND json_extract(receipt,'$.target.sessionId')=?", (target['id'],)).fetchone()
                or any(w.get('status') in {'queued', 'starting', 'running', 'working', 'stopping'} for w in target.get('workers', []))):
            owner.error('The root or its input ownership is not an unsubmitted commission.', 409)
        receipt = {key: copy.deepcopy(value) for key, value in original.items()
                   if key not in {'errorType', 'terminalOutcome', 'subscription', 'acceptedAt', 'detail', 'blockedCreationInput'}}
        receipt.update(requestId=identity, acceptedAt=time.time(), recoveryOf=original['requestId'],
                       recoveryOriginal=original_binding(original), recoveryCheckout=checkout,
                       recoveryInitialControl=task_continuity.command_fingerprint('commissioning.controls', config['controls']),
                       recoveryTarget={key: copy.deepcopy(target.get(key)) for key in (
                           'bundle', 'selection', 'nextMessageRevision', 'executionRevision',
                           'configurationPendingRevision', 'recoveryControlRevision')},
                       recoveryFailure=fingerprint(target.get('failure')),
                       delivery='created_initial_pending', initialInputId=identity + ':brief',
                       detail='Explicit recovery of the retained commission; original outcome stays unknown.',
                       **authority)
        if reason := owner.creation_guard(receipt):
            owner.error(reason, 409)
        if (target.get('interruptionRevision', 0) or target.get('collaborationGeneration') or target.get('generations')
                or target.get('messages') or target.get('status') not in {'idle', 'ready', 'error', 'interrupted'}
                or target.get('collaboration') != original['result']
                or target['workspace'] != original['workspace']
                or (target.get('workingDirectory') or target['workspace']) != original['result']['workingDirectory']
                or any(target.get(key) for key in ('configurationBusy', 'configurationPending', 'fileAccessPending'))
                or read_control_file(app, target, 'configuration.json') != config['plan']):
            owner.error('The retained worker changed before commissioning; no work was resumed.', 409)
        prove = getattr(app.runtime, 'stopped_boundary', None)
        if not callable(prove):
            owner.error('This runtime cannot prove settled commissioning ownership.', 409)
        with prove(target) as proof:
            if proof.get('workerAbsent') is not True or proof.get('sessionId') != target['id']:
                owner.error('The worker has not confirmed a settled boundary.', 409)
            # Missing task fields alone never mean empty. Either every original
            # initial control matches, or the native owner already committed the
            # exact objective. Normal task.create performs native CAS and dedup.
            saved = read_control_file(app, target, 'control-state.json')
            if saved == config['controls']:
                receipt['recoveryAuthority'] = {'kind': 'original-initial-controls', 'sha256': fingerprint(saved)}
            else:
                task = confirm_objective(app, original)
                receipt['recoveryAuthority'] = {'kind': 'committed-objective', 'taskId': task['id'], 'revision': task['revision']}
            receipt['recoveryBoundary'] = copy.deepcopy(proof)
            if original.get('subscription'):
                owner.require_inbox_slot(source['id'])
                receipt['subscription'] = owner.saved_wait(source, identity, status='reserved')
            recovery_guard(owner, receipt, config=config)
            app.db.execute('INSERT INTO collaboration_preparations(request_id,configuration) VALUES(?,?)',
                           (identity, json.dumps(config)))
            owner.insert(identity, digest, receipt)
            app.db.commit()
    app._task(owner.finish_create(identity))
    return receipt


async def finish_recovery(owner, identity, config):
    async with owner.service.lock:
        receipt = guard(owner, identity)
        target = owner.service._session(receipt['sessionId'])
        if target.get('status') == 'interrupted':
            # Host restart can interrupt an idle mount before its first input.
            # It is not user Stop (the unchanged zero revision is guarded), and
            # the old native owner must be absent before finishing this request.
            with owner.service.runtime.stopped_boundary(target) as proof:
                if proof.get('workerAbsent') is not True or proof.get('sessionId') != target['id']:
                    raise ValueError('The interrupted commissioning worker has not settled.')
    await asyncio.to_thread(inspect_checkout, owner.service, receipt)
    await prepare_objective(owner, identity)
    await asyncio.to_thread(inspect_checkout, owner.service, receipt)
    async with owner.service.lock:
        receipt = guard(owner, identity)
        confirm_objective(owner.service, receipt)
    await owner.send_initial(identity, config)


def guard(owner, identity):
    receipt = owner.receipt(identity)
    if reason := owner.creation_guard(receipt):
        raise ValueError(reason)
    target = owner.service._session(receipt['sessionId'])
    recovery_guard(owner, receipt)
    active = target.get('collaborationGeneration') or {}
    if (target.get('interruptionRevision', 0) or active.get('id')
            or target.get('messages') or target.get('status') in {'working', 'stopping', 'stopped'}
            or target.get('status') == 'error' and (not receipt.get('recoveryOf')
                or fingerprint(target.get('failure')) != receipt.get('recoveryFailure'))
            or any(target.get(key) for key in ('configurationBusy', 'configurationPending', 'fileAccessPending'))
            or target.get('collaboration') != receipt['result']
            or target['workspace'] != receipt['workspace']
            or (target.get('workingDirectory') or target['workspace']) != receipt['result']['workingDirectory']):
        raise ValueError('The worker changed before commissioning finished. No initial brief was sent.')
    return receipt


async def prepare_checkout(owner, identity):
    app = owner.service
    async with app.lock:
        receipt = guard(owner, identity)
        if receipt['phase'] not in {'root_retained', 'creating_checkout'}:
            return
        checkout_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'managed-worktree:' + identity + ':checkout'))
        if receipt['phase'] == 'creating_checkout':
            # No repeated Git effect after restart. Only its durable ready receipt
            # proves completion; a partial folder is not a successful checkout.
            try:
                checkout = app.worktrees.git.get(checkout_id)
            except ValueError:
                checkout = None
            if not checkout or checkout.get('status') != 'ready':
                owner.end_creation(receipt, 'unknown',
                    'Checkout preparation has no completed ownership receipt. Inspect retained files and the original operation; no work started.', notify=True)
                return
        else:
            checkout = None
            receipt.update(phase='creating_checkout', checkoutId=checkout_id)
            owner.save(identity, receipt)
            app.db.commit()
    if checkout is None:
        execution = receipt['execution']
        loop = asyncio.get_running_loop()
        cancelled = False

        def cancel():
            nonlocal cancelled
            cancelled = True

        async def admit(effect):
            async with app.lock:
                if cancelled:
                    raise ValueError('Worker commissioning was cancelled before checkout admission.')
                guard(owner, identity)
                return effect()

        checkout = await app.worktrees.finish_thread(app.worktrees.git.create,
            execution['repositoryPath'], command_id=identity + ':checkout',
            expected_revision=execution.get('sourceRevision'), expected_commit=execution.get('expectedCommit'), mode='clean',
            ref=execution.get('ref'), branch=execution.get('branch'),
            session_id=receipt['sessionId'],
            admit=lambda effect: asyncio.run_coroutine_threadsafe(admit(effect), loop).result(),
            on_cancel=cancel)
    async with app.lock:
        receipt = guard(owner, identity)
        if (checkout.get('id') != receipt['checkoutId'] or checkout.get('sessionId') != receipt['sessionId']
                or checkout.get('source') != receipt['execution']['repositoryPath']
                or checkout.get('sourceRevision') != receipt['execution'].get('sourceRevision')
                or checkout.get('expectedCommit') != receipt['execution'].get('expectedCommit')
                or (receipt['execution'].get('expectedCommit') is not None
                    and checkout.get('head') != receipt['execution']['expectedCommit'])
                or checkout.get('status') != 'ready'):
            raise ValueError('The prepared checkout does not match its commissioning receipt.')
        app.worktrees.check_host(checkout)
        receipt['result']['workingDirectory'] = checkout['path']
        receipt['result']['checkoutId'] = checkout['id']
        target = app._session(receipt['sessionId'])
        target['workingDirectory'] = checkout['path']
        target['executionHost'] = copy.deepcopy(checkout['executionHost'])
        target['collaboration'] = copy.deepcopy(receipt['result'])
        receipt['phase'] = 'checkout_ready'
        owner.save(identity, receipt)
        app.worktrees.changed({target['id']})


async def prepare_objective(owner, identity):
    app = owner.service

    def current():
        return guard(owner, identity)

    async with app.lock:
        receipt = current()
        if receipt['phase'] == 'objective_ready':
            confirm_objective(app, receipt)
            return
        receipt['phase'] = 'installing_objective'
        owner.save(identity, receipt)
        app.db.commit()
    # task.create already persists and deduplicates the exact command across
    # process restart. It also checks actual goal support and preserves inherited
    # limits. Do not manufacture a task record or pretend a model turn did this.
    result = await task_continuity.dispatch(app, 'task.create', {
        'sessionId': receipt['sessionId'], 'expectedRevision': 0, **receipt['objective'],
        **({'_commissioningInitialControl': receipt['recoveryInitialControl']} if receipt.get('recoveryOf') else {})},
        'agent', receipt.get('recoveryOf', identity) + ':objective', False, guard=current)
    async with app.lock:
        receipt = current()
        if not result.get('accepted'):
            raise ValueError('The commissioned objective is not confirmed active; no initial brief was sent.')
        task = confirm_objective(app, receipt)
        receipt['objectiveTaskId'] = task['id']
        receipt['phase'] = 'objective_ready'
        owner.save(identity, receipt)
        app.db.commit()


def confirm_objective(app, receipt):
    saved = task_continuity._load_control(app, app._session(receipt['sessionId']))
    task = saved.get('task') or {}
    command = saved.get('taskReceipts', {}).get(receipt.get('recoveryOf', receipt['requestId']) + ':objective', {}).get('receipt') or {}
    if (command.get('action') != 'task.create' or command.get('taskId') != task.get('id')
            or command.get('revision') != task.get('revision') or task.get('status') != 'active'
            or task.get('objective') != receipt['objective']['objective']
            or task.get('constraints') != receipt['objective']['constraints']
            or (saved.get('goal') or {}).get('task_id') != task.get('id')):
        raise ValueError('The commissioned objective changed or is not confirmed active; no initial brief was sent.')
    return task
