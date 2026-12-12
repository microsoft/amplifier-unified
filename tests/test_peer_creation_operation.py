"""One commissioned-task handle, pre-admission returns and evidence-based recovery."""
from amplifier_web import test_execution_settings as execution_settings

import asyncio
import copy
import json
import sqlite3

import pytest

from amplifier_web.service import AppError, AppService
from test_collaborative_workspaces import app, Runtime, agent_action, finish, generation, settled, until


def plan(app, source):
    directory = app.data_dir / 'sessions' / source['id']
    directory.mkdir(parents=True, exist_ok=True)
    configuration = {'providers': [], 'tools': [], 'hooks': []}
    (directory / 'effective-configuration.json').write_text(json.dumps(configuration))
    return configuration


async def commission(app, source, identity='commission', **options):
    return await agent_action(app, source, 'coordination.create',
                              {'title': 'Reviewer', 'text': 'Check the candidate once', **options}, identity)


async def initial_accepted(app, identity):
    await until(lambda: app.db.execute('SELECT 1 FROM commands WHERE id=?', (identity,)).fetchone())
    return await settled(app, identity, 'accepted')


async def test_initial_admission_observes_committed_wait_and_public_operation(app):
    source = app.state['sessions'][0]
    plan(app, source)
    original = app.runtime.collaboration_input
    async def observe(session, args, guard, emit):
        with sqlite3.connect(app.db.execute('PRAGMA database_list').fetchone()[2]) as db:
            operation = json.loads(db.execute("SELECT receipt FROM commands WHERE id='commission'").fetchone()[0])
            request = json.loads(db.execute('SELECT receipt FROM commands WHERE id=?', (args['inputId'],)).fetchone()[0])
            assert operation['phase'] == 'input_committed' and operation['delivery'] == 'created'
            assert operation['subscription']['status'] == 'linked'
            assert request['subscription']['status'] == 'waiting'
            assert request['subscription']['requestId'] == args['inputId']
            assert request['subscription']['continuationId'] == operation['subscription']['continuationId']
            assert not db.execute('SELECT 1 FROM collaboration_preparations').fetchone()
        return await original(session, args, guard, emit)
    app.runtime.collaboration_input = observe
    created = await commission(app, source)
    await initial_accepted(app, created['initialInputId'])
    result = await agent_action(app, source, 'coordination.result', {'requestId': created['requestId']}, 'inspect')
    assert result['result']['initialRequest']['requestId'] == created['initialInputId']
    assert 'configuration' not in result['result']['receipt']
    repeated = await commission(app, source)
    assert repeated['duplicate'] and len(app.runtime.inputs) == 1


async def test_root_is_published_at_captured_placement_before_preparation_resumes(app, tmp_path, monkeypatch):
    source = app.state['sessions'][0]
    plan(app, source)
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    source['workingDirectory'] = str(checkout)
    original = app.dispatch
    async def observe(action, *args, **kwargs):
        result = await original(action, *args, **kwargs)
        if action == 'session.create':
            peer = app._session(result['sessionId'])
            assert peer['workingDirectory'] == str(checkout)
            assert peer['workspace'] == source['workspace']
        return result
    monkeypatch.setattr(app, 'dispatch', observe)
    created = await commission(app, source)
    await initial_accepted(app, created['initialInputId'])


async def located_manager(app, tmp_path, kind):
    """Use public creation, including a real managed allocation record."""
    created = await app.dispatch('session.create', {
        'title': 'Location manager', 'location': {'kind': kind}, 'select': False,
        **({'workspace': str(tmp_path / 'chosen-workspace')} if kind == 'workspace' else {}),
    }, origin='ui', command_id='location-manager', include_state=False)
    source = app._session(created['sessionId'])
    plan(app, source)
    await generation(app, source, 'location-manager-generation', ['manager-input'])
    return source


@pytest.mark.parametrize('kind', ['managed', 'workspace'])
async def test_commissioned_location_is_correct_at_root_creation(app, tmp_path, monkeypatch, kind):
    from amplifier_web.peer_scope import location

    source = await located_manager(app, tmp_path, kind)
    checkout = tmp_path / 'captured-execution'
    checkout.mkdir()
    source['workingDirectory'] = str(checkout)
    dispatch = app.dispatch
    observed = []

    async def observe(action, *args, **kwargs):
        result = await dispatch(action, *args, **kwargs)
        if action == 'session.create':
            target = app._session(result['sessionId'])
            observed.append(location(target))
            assert target['workspace'] == source['workspace']
            assert target['workingDirectory'] == str(checkout)
        return result

    monkeypatch.setattr(app, 'dispatch', observe)
    request = await commission(app, source, returnNotification=False)
    await initial_accepted(app, request['initialInputId'])
    assert observed == [location(source)]
    assert not (app.data_dir / 'chats' / request['sessionId']).exists()
    assert app.collaboration.receipt(request['initialInputId'])['recipientLocation'] == location(source)
    assert (await commission(app, source, returnNotification=False))['duplicate']
    assert len(app.runtime.inputs) == 1


@pytest.mark.parametrize('kind', ['managed', 'workspace'])
@pytest.mark.parametrize('cold', [False, True], ids=['resident', 'cold'])
async def test_commissioned_request_survives_catalog_refresh(app, tmp_path, kind, cold):
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.peer_scope import location

    source = await located_manager(app, tmp_path, kind)
    request = await commission(app, source, returnNotification=False)
    initial = request['initialInputId']
    await initial_accepted(app, initial)
    target = app._session(request['sessionId'])
    frozen = copy.deepcopy(app.collaboration.receipt(initial))
    expected = location(source)
    envelope = copy.deepcopy(next(row['peerEnvelope'] for row in target['messages']
                                  if row.get('inputId') == initial))
    # Scripted runtime admission does not write native history. Use its real
    # storage owner so refresh observes the actual path and allocation marker.
    SessionStore.for_app(app.data_dir, target['workspace']).save(
        target['id'], [{'role': 'user', 'content': 'Check the candidate once'}],
        {'working_dir': target['workspace'], 'session_id': target['id']})
    service = app
    if cold:
        await app.on_runtime_event('runtime.status', {'sessionId': target['id'], 'status': 'idle'})
        app._save()
        await app.close()
        runtime = Runtime()
        service = runtime.app = AppService(app.data_dir, runtime, workspace=app.default_workspace)
    try:
        if cold:
            assert target['id'] not in {row['id'] for row in service.state['sessions']}
        for _ in range(64):
            await service.history.refresh()
            current = service.directory.resolve(target['id'])
            if service.directory.native_counts([target['id']]).get(target['id']) == 1:
                break
        assert service.directory.native_counts([target['id']]) == {target['id']: 1}
        assert location(current) == expected
        if cold:
            assert target['id'] not in {row['id'] for row in service.state['sessions']}
            assert not service.runtime.inputs
        assert service.collaboration.receipt(initial)['target'] == frozen['target']
        assert service.collaboration.receipt(initial)['recipientLocation'] == frozen['recipientLocation']
        target = service._session(target['id'])
        source = service._session(source['id'])
        await generation(service, target, 'recipient-' + initial, [initial])
        reply = await agent_action(service, target, 'coordination.reply', {
            'requestId': initial, 'kind': 'result', 'outcome': 'success',
            'text': 'The retained candidate was checked.', 'references': ['urn:fixture:placement'],
        }, 'location-reply')
        assert reply['result']['status'] == 'staged'
        await finish(service, target, initial)
        before_read = len(service.runtime.inputs)
        for reader in (source, target):
            read = await agent_action(service, reader, 'coordination.result',
                                      {'requestId': request['requestId']}, 'location-read-' + reader['id'])
            assert read['result']['qualified']
            assert read['result']['initialRequest']['requestId'] == initial
        assert len(service.runtime.inputs) == before_read
        assert frozen['recipientLocation'] == frozen['senderLocation'] == expected
        if kind == 'managed':
            assert source['workspace'] not in json.dumps(envelope)
        assert not (service.data_dir / 'chats' / target['id']).exists()
    finally:
        if cold:
            await service.close()


@pytest.mark.parametrize('changed', ['sender-workspace', 'recipient-workspace', 'sender-kind',
                                   'recipient-kind', 'foreign', 'revoked-observer'])
async def test_managed_commission_still_refuses_changed_participants(app, tmp_path, changed):
    source = await located_manager(app, tmp_path, 'managed')
    request = await commission(app, source, returnNotification=False)
    initial = request['initialInputId']
    await initial_accepted(app, initial)
    target = app._session(request['sessionId'])
    await generation(app, target, 'recipient-' + initial, [initial])
    frozen = copy.deepcopy(app.collaboration.receipt(initial))
    reader, producer = source, target
    if changed in {'foreign', 'revoked-observer'}:
        reader = producer = next(row for row in app.state['sessions']
                                 if row['id'] not in {source['id'], target['id']})
        await generation(app, producer, 'foreign-generation', ['foreign-input'])
        if changed == 'revoked-observer':
            from test_access_mode import save
            await save(app, reader)
            observed = await agent_action(app, reader, 'coordination.result',
                {'requestId': initial, 'scope': 'all'}, 'authorized-observation')
            assert observed['result']['receipt']['requestId'] == initial
            await save(app, reader, mode='ask')
    else:
        participant = source if changed.startswith('sender') else target
        if changed.endswith('workspace'):
            participant['workspace'] += '/relocated'
        else:
            participant['location'] = {'kind': 'workspace'}
    with pytest.raises(AppError, match='location changed|exact delivered request'):
        await agent_action(app, producer, 'coordination.reply', {
            'requestId': initial, 'kind': 'result', 'outcome': 'success',
            'text': 'Must not be accepted.',
        }, 'refused-location-reply')
    with pytest.raises(AppError, match='scope'):
        await agent_action(app, reader, 'coordination.result',
                           {'requestId': initial, 'scope': 'all'}, 'refused-location-read')
    assert app.collaboration.receipt(initial) == frozen
    assert len(app.runtime.inputs) == 1


@pytest.mark.parametrize('outcome', ['success', 'failed', 'declined'])
async def test_creation_handle_resolves_exact_outcome_and_returns_once(app, outcome):
    source = app.state['sessions'][0]
    plan(app, source)
    created = await commission(app, source)
    request = created['initialInputId']
    await initial_accepted(app, request)
    target = app._session(created['sessionId'])
    await generation(app, target, 'recipient-' + request, [request])
    await agent_action(app, target, 'coordination.reply', {
        'requestId': request, 'kind': 'decline' if outcome == 'declined' else 'result',
        'outcome': outcome, 'text': 'Observed result', 'references': ['urn:fixture:candidate'],
    }, 'reply')
    await finish(app, target, request)
    await finish(app, target, request)
    result = await agent_action(app, source, 'coordination.result', {'requestId': created['requestId']}, 'read')
    assert result['result']['qualified'] is (outcome == 'success')
    assert result['result']['initialRequest']['response']['outcome'] == outcome
    continuation = created['subscription']['continuationId']
    assert app.collaboration.pending_continuation(source['id'])['requestId'] == continuation
    assert app.collaboration.receipt(continuation)['dependencySatisfied'] is (outcome == 'success')
    assert len([row for row in source['messages'] if row.get('inputId') == continuation]) == 1


async def test_peer_woken_manager_commissions_headless_once_with_durable_return(app):
    source = app.state['sessions'][0]
    expected_plan = plan(app, source)
    # The shared fixture's current root generation is peer-woken, not human.
    assert source['collaborationGeneration']['inputIds'] == ['incoming-peer']
    assert app.collaboration.current_human_input(source) is None
    app.queues.clear(); app.queue_clients.clear(); app.queue_sessions.clear()
    app.clients.records.clear(); app.clients.dirty.clear()
    selected, view = app.state['selectedSessionId'], copy.deepcopy(app.state['view'])
    roots = len(app.state['sessions'])
    created = await commission(app, source, 'background-manager')
    assert (await commission(app, source, 'background-manager'))['duplicate']
    request = created['initialInputId']
    await initial_accepted(app, request)
    target = app._session(created['sessionId'])
    assert target['workspace'] == source['workspace']
    assert target['workingDirectory'] == (source.get('workingDirectory') or source['workspace'])
    assert target['collaboration']['creatorSessionId'] == source['id']
    assert target['collaboration']['assignmentId'] == created['assignmentId']
    assert json.loads((app.data_dir / 'sessions' / target['id'] / 'configuration.json').read_text()) == expected_plan
    assert len(app.state['sessions']) == roots + 1
    assert len([row for row in app.runtime.inputs if row[0] == target['id']]) == 1
    assert len([row for row in target['messages'] if row.get('inputId') == request]) == 1
    assert app.collaboration.receipt(request)['subscription']['continuationId'] == created['subscription']['continuationId']
    await generation(app, target, 'recipient-' + request, [request])
    declared = await agent_action(app, target, 'coordination.reply', {
        'requestId': request, 'kind': 'result', 'outcome': 'success',
        'text': 'The assigned result is ready.',
        'references': ['urn:fixture:background-manager-result']}, 'background-reply')
    assert declared['result']['status'] == 'staged' and declared['result']['qualified'] is False
    await finish(app, target, request)
    await finish(app, target, request)
    response = app.collaboration.receipt(request)['response']
    assert response['status'] == 'sealed' and response['qualified'] is True, response
    assert response['nativeTerminal']['generationId'] == 'recipient-' + request
    assert response['references'] == ['urn:fixture:background-manager-result']
    continuation = created['subscription']['continuationId']
    assert app.collaboration.receipt(continuation)['dependencySatisfied'] is True
    assert len([row for row in source['messages'] if row.get('inputId') == continuation]) == 1
    result = await agent_action(app, source, 'coordination.result',
        {'requestId': created['requestId']}, 'background-read')
    assert result['result']['qualified'] is True
    assert result['result']['initialRequest']['response']['outcome'] == 'success'
    assert len(app.state['sessions']) == roots + 1
    assert len([row for row in app.runtime.inputs if row[0] == target['id']]) == 1
    assert app.state['selectedSessionId'] == selected and app.state['view'] == view
    assert not app.clients.records


async def test_independent_creation_can_explicitly_omit_automatic_return(app):
    source = app.state['sessions'][0]
    plan(app, source)
    created = await commission(app, source, returnNotification=False)
    await initial_accepted(app, created['initialInputId'])
    assert 'subscription' not in created
    assert 'subscription' not in app.collaboration.receipt(created['initialInputId'])


@pytest.mark.parametrize('failure', ['unknown', 'not_sent', 'cancelled'])
async def test_pre_generation_admission_outcome_returns_without_model_reply(app, failure):
    from amplifier_web.runtime import RuntimePreparationCancelled
    source = app.state['sessions'][0]
    plan(app, source)
    app.runtime.unavailable_boundaries.add(source['id'])
    original = app.runtime.collaboration_input
    async def unavailable(session, *args):
        if session['id'] == source['id']:
            return await original(session, *args)
        if failure == 'unknown':
            raise ConnectionError('Lost admission acknowledgment')
        if failure == 'cancelled':
            raise RuntimePreparationCancelled()
        return {'accepted': False, 'delivery': 'not_sent', 'reason': 'No worker was admitted'}
    app.runtime.collaboration_input = unavailable
    created = await commission(app, source)
    request = created['initialInputId']
    await until(lambda: app.db.execute('SELECT 1 FROM commands WHERE id=?', (request,)).fetchone())
    await settled(app, request, 'unknown' if failure == 'unknown' else 'not_sent')
    receipt = app.collaboration.receipt(request)
    assert receipt['terminalOutcome']['qualified'] is False
    assert receipt['terminalOutcome']['kind'] == 'admission'
    assert receipt['subscription']['status'] == 'claimed'
    continuation = created['subscription']['continuationId']
    assert app.collaboration.pending_continuation(source['id'])['requestId'] == continuation
    assert app.collaboration.receipt(continuation)['dependencySatisfied'] is False
    assert not app.runtime.inputs


async def test_return_capacity_reserved_before_root_effect_and_transferred_once(app, monkeypatch):
    source = app.state['sessions'][0]
    plan(app, source)
    monkeypatch.setitem(execution_settings.CONCURRENCY_DEFAULTS, 'maxPendingPeerInputs', 1)
    release = asyncio.Event()
    original = app.collaboration._finish_create
    async def delayed(*args):
        await release.wait()
        return await original(*args)
    monkeypatch.setattr(app.collaboration, '_finish_create', delayed)
    try:
        created = await commission(app, source)
        assert len(app.state['sessions']) == 2
        assert (await commission(app, source))['duplicate']
        with pytest.raises(AppError, match='inbox is full'):
            await commission(app, source, 'second')
        assert not app.db.execute("SELECT 1 FROM commands WHERE id='second'").fetchone()
    finally:
        release.set()
    await initial_accepted(app, created['initialInputId'])
    with pytest.raises(AppError, match='inbox is full'):
        await commission(app, source, 'third')
    # Explicitly independent work consumes no return slot.
    independent = await commission(app, source, 'independent', returnNotification=False)
    await initial_accepted(app, independent['initialInputId'])


@pytest.mark.parametrize('phase', ['planned', 'creating_root', 'root_acknowledged', 'root_retained'])
@pytest.mark.parametrize('stop', [False, True])
async def test_restart_reconciles_only_proven_phases(app, monkeypatch, phase, stop):
    source = app.state['sessions'][0]
    original_plan = plan(app, source)
    entered, release = asyncio.Event(), asyncio.Event()
    original_finish, original_dispatch, original_send = app.collaboration._finish_create, app.dispatch, app.collaboration.dispatch
    async def suspend():
        entered.set()
        await release.wait()
    if phase == 'planned':
        async def delayed(*args):
            await suspend()
            return await original_finish(*args)
        monkeypatch.setattr(app.collaboration, '_finish_create', delayed)
    elif phase in {'creating_root', 'root_acknowledged'}:
        async def delayed(action, *args, **kwargs):
            if action == 'session.create' and phase == 'creating_root':
                await suspend()
            result = await original_dispatch(action, *args, **kwargs)
            if action == 'session.create' and phase == 'root_acknowledged':
                await suspend()
            return result
        monkeypatch.setattr(app, 'dispatch', delayed)
    else:
        async def delayed(action, *args, **kwargs):
            if action == 'coordination.send':
                await suspend()
            return await original_send(action, *args, **kwargs)
        monkeypatch.setattr(app.collaboration, 'dispatch', delayed)
    created = await commission(app, source)
    await asyncio.wait_for(entered.wait(), 5)
    # The live source config can change while a captured creation is pending.
    directory = app.data_dir / 'sessions' / source['id']
    (directory / 'effective-configuration.json').write_text(json.dumps({'tools': [{'module': 'different'}]}))
    if stop:
        source['interruptionRevision'] = source.get('interruptionRevision', 0) + 1
    app._publish()
    await app.close()
    reopened = AppService(app.data_dir, Runtime(), workspace=app.default_workspace)
    reopened.runtime.app = reopened
    try:
        assert not reopened.runtime.inputs
        reopened.collaboration.start()
        reopened.collaboration.start()  # Repeated startup cannot duplicate a preparation.
        expected = 'suppressed' if stop else 'unknown' if phase == 'creating_root' else 'created'
        await settled(reopened, created['requestId'], expected)
        peer_inputs = [row for row in reopened.runtime.inputs if row[0] == created['sessionId']]
        if expected == 'created':
            await settled(reopened, created['initialInputId'], 'accepted')
            peer = reopened._session(created['sessionId'])
            assert len(peer['messages']) == 1
            assert json.loads((reopened.data_dir / 'sessions' / peer['id'] / 'configuration.json').read_text()) == original_plan
            assert len([row for row in reopened.runtime.inputs if row[0] == peer['id']]) == 1
        else:
            assert not peer_inputs
            assert not reopened.db.execute('SELECT 1 FROM commands WHERE id=?', (created['initialInputId'],)).fetchone()
            if not stop:
                retained = reopened.collaboration.receipt(created['requestId'])
                assert retained['terminalOutcome']['outcome'] == 'unknown'
                assert retained['subscription']['status'] == 'claimed'
    finally:
        await reopened.close()


async def test_lost_ack_after_input_commit_never_downgrades_or_repeats(app, monkeypatch):
    source = app.state['sessions'][0]
    plan(app, source)
    original = app.collaboration.dispatch
    async def lost_ack(action, *args, **kwargs):
        result = await original(action, *args, **kwargs)
        if action == 'coordination.send':
            raise ConnectionError('Lost receipt after commit')
        return result
    monkeypatch.setattr(app.collaboration, 'dispatch', lost_ack)
    created = await commission(app, source)
    await initial_accepted(app, created['initialInputId'])
    assert app.collaboration.receipt(created['requestId'])['delivery'] == 'created'
    await app.collaboration.finish_create(created['requestId'])
    assert len(app.runtime.inputs) == 1
