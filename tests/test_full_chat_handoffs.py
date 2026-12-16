"""Headless Full creation uses truthful lineage and canonical exactly-once effects."""
import asyncio
import copy
import json

import pytest

from amplifier_web.access_mode import read_mode
from amplifier_web.new_chat_handoffs import NewChatHandoffs
from amplifier_web.schedule_handoff import latest_human
from amplifier_web.service import AppError
from test_access_mode import save
from test_new_chat_handoffs import handoff, start, finish, private_view, propose


async def headless(handoff, *, access='full'):
    app, runtime, source, peer, args = handoff
    await save(app, app._session(source), mode=access)
    app.queues.clear(); app.queue_clients.clear(); app.queue_sessions.clear()
    app.clients.records.clear(); app.clients.dirty.clear()
    args = {key: value for key, value in args.items() if key != 'clientId'}
    return app, runtime, source, peer, args


@pytest.mark.parametrize('origin', ['agent', 'system'])
async def test_full_headless_truthful_input_and_exact_retry(handoff, origin):
    app, runtime, source, peer, args = await headless(handoff)
    if origin == 'agent':
        row = await start(app, source, args)
    else:
        row = (await app.dispatch('session.handoff.start', args, origin='system', caller_session_id=source))['result']
    result = await finish(app, row)
    assert result['status'] == 'accepted', result
    assert result['mode'] == 'full'
    target = app._session(result['targetSessionId'])
    assert not target.get('collaboration') and not target.get('assignmentId')
    assert not target.get('parentSessionId')
    assert target['handoffOrigin'] == app.handoffs.lineage(result)
    assert app.access_mode.snapshot(target)['mode'] == 'full'
    assert app.access_mode.snapshot(target)['source'] == 'inherited'
    assert read_mode(app.data_dir, target['workspace'], target['id']) == 'full'
    message = next(m for m in target['messages'] if m.get('inputId') == result['inputId'])
    assert message['inputOrigin'] == origin
    assert message['inputActor']['origin'] == origin
    assert message['inputActor']['sessionId'] == source
    assert not message.get('navigationPost') and latest_human(target) is None
    assert not target['approvals'] and not target['questions']
    assert not app.clients.records
    assert len(runtime.sent) == 1
    authority = copy.deepcopy(result['authority'])
    app._session(source).setdefault('collaborationGeneration', {})['terminal'] = True
    await save(app, app._session(source), mode='ask')
    assert app.access_mode.snapshot(target)['mode'] == 'ask'
    duplicate = (await app.dispatch('session.handoff.start', args, origin='system', caller_session_id=source))['result']
    assert duplicate['status'] == 'accepted'
    assert app.handoffs.load(row['requestId'])['authority'] == authority
    assert len(runtime.sent) == 1 and len(app.state['sessions']) == 3
    with pytest.raises(AppError, match='different handoff'):
        await app.dispatch('session.handoff.start', {**args, 'text': 'Different'}, origin='system', caller_session_id=source)
    with pytest.raises(AppError, match='calling conversation'):
        await app.dispatch('session.handoff.read', {'requestId': row['requestId']}, origin='system', caller_session_id=peer)


async def test_full_preserves_client_drafts_and_cannot_upgrade_review(handoff):
    app, runtime, source, _, args = handoff
    reviewed = await propose(app, source, args)
    before = {client: private_view(app, client) for client in ('owner', 'other')}
    await save(app, app._session(source))
    with pytest.raises(AppError, match='different handoff'):
        await start(app, source, args)
    row = await start(app, source, {**args, 'requestId': 'autonomous'})
    assert (await finish(app, row))['status'] == 'accepted'
    assert app.handoffs.load(reviewed['requestId'])['status'] == 'pending'
    for client in before:
        assert private_view(app, client) == before[client]


@pytest.mark.parametrize('phase', ['session.create', 'conversation.send'])
@pytest.mark.parametrize('change', ['stop', 'revoke', 'off-on', 'owner', 'complete', 'placement'])
@pytest.mark.parametrize('access', ['ask', 'full'])
async def test_full_delayed_effect_guard(handoff, monkeypatch, phase, change, access):
    app, runtime, source, _, args = await headless(handoff, access=access)
    entered, release = asyncio.Event(), asyncio.Event()
    original = app.handoffs.perform
    async def delayed(row, action):
        if action == phase:
            entered.set()
            await release.wait()
        return await original(row, action)
    monkeypatch.setattr(app.handoffs, 'perform', delayed)
    row = await start(app, source, args)
    await asyncio.wait_for(entered.wait(), 5)
    source_row = app._session(source)
    if change == 'stop':
        await app.dispatch('conversation.stop', {'sessionId': source})
    elif change in {'revoke', 'off-on'}:
        await save(app, source_row, mode='ask' if access == 'full' else 'full')
        if change == 'off-on':
            await save(app, source_row, mode=access)
    elif change == 'owner':
        source_row['runtimeSessionId'] = 'replacement-root'
    elif change == 'placement':
        source_row.update(workingDirectory=source_row['workspace'] + '/another-checkout', executionRevision=1)
    else:
        source_row['collaborationGeneration']['terminal'] = True
    release.set()
    result = await finish(app, row)
    if change in {'complete', 'placement'}:
        assert result['status'] == 'accepted', result
        assert len(runtime.sent) == 1
    else:
        assert result['status'] == 'failed', result
        assert not runtime.sent
        assert len(app.state['sessions']) == (2 if phase == 'session.create' else 3)


async def test_full_target_stop_still_prevents_initial_delivery(handoff, monkeypatch):
    app, runtime, source, _, args = await headless(handoff)
    original = app.handoffs.perform
    async def stop_target(row, action):
        if action == 'conversation.send':
            await app.dispatch('conversation.stop', {'sessionId': row['targetSessionId']})
        return await original(row, action)
    monkeypatch.setattr(app.handoffs, 'perform', stop_target)
    result = await finish(app, await start(app, source, args))
    assert result['status'] == 'failed' and result['creation'] == 'created'
    assert not runtime.sent


async def test_full_native_stale_transport_cannot_restart_after_stop(handoff):
    app, runtime, source, _, args = await headless(handoff)
    app._session(source)['collaborationGeneration'] = {'id': 'human-turn', 'inputIds': ['user-request'], 'terminal': False}
    await app.dispatch('conversation.stop', {'sessionId': source})
    with pytest.raises(AppError):
        await start(app, source, args)
    assert not runtime.sent
    # A fresh system command is new authorized work, not stopped worker replay.
    row = (await app.dispatch('session.handoff.start', args, origin='system', caller_session_id=source))['result']
    assert (await finish(app, row))['status'] == 'accepted'


async def test_full_exact_lineage_restart_alias_and_destination_choice(handoff):
    app, runtime, source, _, args = await headless(handoff)
    row = await finish(app, await start(app, source, args))
    target = app._session(row['targetSessionId'])
    target['runtimeSessionId'] = 'native-target-alias'
    app._publish()
    app.handoffs = NewChatHandoffs(app)
    assert read_mode(app.data_dir, target['workspace'], 'native-target-alias', owner_session_id=target['id']) == 'full'
    assert read_mode(app.data_dir, target['workspace'], 'native-target-alias') == 'full'
    await save(app, target, mode='ask', scope='workspace')
    assert app.access_mode.snapshot(target)['mode'] == 'ask'
    await save(app, target, mode='inherit', scope='workspace')
    captured = app.access_mode.snapshot(target)['revision']
    await app.dispatch('conversation.stop', {'sessionId': source})
    assert app.access_mode.snapshot(target)['revision'] != captured
    assert app.access_mode.full(target)
    target['handoffOrigin']['requestId'] = 'invented'
    app._publish()
    assert app.access_mode.snapshot(target)['mode'] == 'ask'
    assert app.access_mode.snapshot(target)['source'] == 'unavailable'


@pytest.mark.parametrize('phase', ['session.create', 'conversation.send'])
async def test_full_lost_response_and_restart_do_not_replay(handoff, monkeypatch, phase):
    app, runtime, source, _, args = await headless(handoff)
    original = app.handoffs.perform
    async def lost(row, action):
        value = await original(row, action)
        if action == phase:
            raise RuntimeError('lost reply')
        return value
    monkeypatch.setattr(app.handoffs, 'perform', lost)
    result = await finish(app, await start(app, source, args))
    assert result['creation'] == 'created'
    assert result['status'] in {'unknown', 'accepted'}
    app.handoffs = NewChatHandoffs(app)
    count = len(runtime.sent)
    for _ in range(2):
        await app.dispatch('session.handoff.start', args, origin='system', caller_session_id=source)
        await app.dispatch('session.handoff.read', {'requestId': args['requestId']}, origin='system', caller_session_id=source)
    assert len(app.state['sessions']) == 3 and len(runtime.sent) == count


async def test_full_raw_create_and_peer_send_are_not_handoff_authority(handoff):
    app, runtime, source, _, args = await headless(handoff)
    with pytest.raises(AppError, match='raw agent session.create'):
        await app.dispatch('session.create', {'workspace': args['workspace']}, origin='system', caller_session_id=source)


@pytest.mark.parametrize('change', ['unchanged', 'complete', 'stop', 'revoke', 'off-on', 'target-stop', 'target-access', 'target-placement'])
@pytest.mark.parametrize('access', ['ask', 'full'])
async def test_full_final_native_write_rechecks_after_preparation(handoff, monkeypatch, change, access):
    from unittest.mock import AsyncMock
    from amplifier_web.runtime import RuntimeManager
    app, runtime, source, _, args = await headless(handoff, access=access)
    manager = RuntimeManager()
    entered, release = asyncio.Event(), asyncio.Event()
    prepared = []
    async def prepare(session, emit, **options):
        prepared.append(session['id'])
        entered.set()
        await release.wait()
        if options.get('guard'):
            options['guard']()
    monkeypatch.setattr(manager, 'start', prepare)
    admit = AsyncMock(return_value=('sid', 'request', 'waiter'))
    monkeypatch.setattr(manager, '_admit', admit)
    monkeypatch.setattr(manager, '_reply', AsyncMock(return_value={'accepted': True}))
    runtime.send = manager.send
    row = await start(app, source, args)
    await asyncio.wait_for(entered.wait(), 5)
    if change in {'stop', 'target-stop'}:
        await app.dispatch('conversation.stop', {'sessionId': source if change == 'stop' else row['targetSessionId']})
    elif change in {'revoke', 'off-on'}:
        await save(app, app._session(source), mode='ask' if access == 'full' else 'full')
        if change == 'off-on':
            await save(app, app._session(source), mode=access)
    elif change == 'complete':
        app._session(source)['collaborationGeneration']['terminal'] = True
    elif change == 'target-access':
        await save(app, app._session(row['targetSessionId']), mode='ask' if access == 'full' else 'full')
    elif change == 'target-placement':
        app._session(row['targetSessionId']).update(workingDirectory=args['workspace'] + '/moved', executionRevision=1)
    release.set()
    for _ in range(300):
        retained = app.handoffs.load(row['requestId'])
        if retained['delivery'] in {'accepted', 'failed'}:
            break
        await asyncio.sleep(.01)
    if change in {'unchanged', 'complete'}:
        assert retained['delivery'] == 'accepted', retained
        admit.assert_awaited_once()
        assert admit.call_args.args == (row['targetSessionId'], 'send', {
            'text': args['text'], 'input_id': row['inputId'], 'reply_context': None,
            'context_binding': {'clientId': None, 'targets': []}, 'attachments': []})
    else:
        assert retained['delivery'] == 'failed', retained
        admit.assert_not_awaited()
    assert prepared == [row['targetSessionId']]


@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('revoke', [False, True])
async def test_full_handoff_new_and_existing_process_final_write(handoff, tmp_path, monkeypatch, warm, revoke):
    """Actual process transport; scripted worker, no provider or installed runtime claim."""
    import sys
    from amplifier_web.runtime import RuntimeManager
    app, _, source, _, args = await headless(handoff)
    log = tmp_path / 'native-input.jsonl'
    script = r'''
import json,sys
for line in sys.stdin:
    row=json.loads(line)
    with open(sys.argv[1], 'a') as stream: stream.write(line)
    if row['op']=='start':
        print(json.dumps({'type':'runtime.ready','report':{'session_id':row['session']['id']}}),flush=True)
    elif row['op']=='send' and row.get('configuration_if_idle'):
        # Like the real worker: this idle owner declines, so that the host prepares first.
        print(json.dumps({'op':'reply','id':row['id'],'result':{'accepted':False,'effect':'none','configurationRequired':True}}),flush=True)
    elif row['op']=='send':
        print(json.dumps({'type':'input.delivered','input_id':row['input_id']}),flush=True)
        print(json.dumps({'op':'reply','id':row['id'],'result':{'accepted':True}}),flush=True)
    elif row['op']=='stop': break
    elif 'id' in row:
        print(json.dumps({'op':'reply','id':row['id'],'result':{}}),flush=True)
'''
    manager = RuntimeManager(command=[sys.executable, '-u', '-c', script, str(log)], startup_timeout=5)
    await app.replace_runtime(manager)
    entered, release = asyncio.Event(), asyncio.Event()
    request = manager._request
    async def delayed(sid, operation, **values):
        if operation == 'send':
            entered.set()
            await release.wait()
        return await request(sid, operation, **values)
    monkeypatch.setattr(manager, '_request', delayed)
    if warm:
        perform = app.handoffs.perform
        async def prewarm(row, action):
            receipt = await perform(row, action)
            if action == 'session.create':
                await manager.start(app._session(row['targetSessionId']), app.on_runtime_event)
            return receipt
        monkeypatch.setattr(app.handoffs, 'perform', prewarm)
    row = await start(app, source, args)
    try:
        await asyncio.wait_for(entered.wait(), 10)
        if revoke:
            await save(app, app._session(source), mode='ask')
        release.set()
        for _ in range(400):
            retained = app.handoffs.load(row['requestId'])
            if retained['delivery'] in {'accepted', 'failed'}:
                break
            await asyncio.sleep(.01)
        assert retained['delivery'] == ('failed' if revoke else 'accepted'), retained
        writes = [json.loads(line) for line in log.read_text().splitlines()]
        sends = [value for value in writes if value['op'] == 'send']
        # A warm owner is asked once before preparation and declines; that write submits nothing.
        asked = [value for value in sends if value.get('configuration_if_idle')]
        assert len(asked) == int(warm)
        sends = [value for value in sends if not value.get('configuration_if_idle')]
        assert len(sends) == (0 if revoke else 1)
        if sends:
            assert sends[0]['input_id'] == row['inputId'] and sends[0]['text'] == args['text']
        assert len([value for value in writes if value['op'] == 'start']) == 1
    finally:
        release.set()


async def test_full_source_stop_while_waiting_for_owner_lock(handoff):
    app, runtime, source, _, args = await headless(handoff)
    async with app.lock:
        pending = asyncio.create_task(start(app, source, args))
        await asyncio.sleep(0)
        app._session(source)['interruptionRevision'] = 1
    with pytest.raises(AppError, match='stopped'):
        await pending
    assert app.handoffs.load(args['requestId']) is None and not runtime.sent


@pytest.mark.parametrize('changed_configuration', [False, True])
async def test_native_send_composes_handoff_and_configuration_guards(tmp_path, monkeypatch, changed_configuration):
    from unittest.mock import AsyncMock
    from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
    manager = RuntimeManager()
    session = {'id': 'target', 'workspace': str(tmp_path), 'nextMessageRevision': 1}
    observed, current = [], True
    def configuration_guard():
        observed.append('configuration')
        if not current:
            raise ValueError('Configuration changed')
    def handoff_guard():
        observed.append('handoff')
    manager._input_configuration = AsyncMock(return_value=(session, configuration_guard))
    async def start(session, emit, **options):
        nonlocal current
        options['guard']()
        current = not changed_configuration
    monkeypatch.setattr(manager, 'start', start)
    admit = AsyncMock(return_value=('target', 'request', 'waiter'))
    monkeypatch.setattr(manager, '_admit', admit)
    monkeypatch.setattr(manager, '_reply', AsyncMock(return_value={'accepted': True}))
    emit = AsyncMock()
    if changed_configuration:
        with pytest.raises(RuntimeStartupError):
            await manager.send(session, 'brief', 'input', emit, admission_check=handoff_guard)
        admit.assert_not_awaited()
    else:
        await manager.send(session, 'brief', 'input', emit, admission_check=handoff_guard)
        admit.assert_awaited_once()
        emit.assert_awaited_once_with('runtime.nextMessageApplied', {'sessionId': 'target', 'revision': 1,
                                                                    'bundle': None, 'selection': None})
    assert observed[-2:] == ['handoff', 'configuration']


async def test_full_host_restart_retains_lineage_actor_and_exact_receipt(handoff):
    from amplifier_web.service import AppService
    from test_service import Runtime
    app, _, source, _, args = await headless(handoff)
    row = await finish(app, await start(app, source, args))
    authority = copy.deepcopy(row['authority'])
    target_id = row['targetSessionId']
    home, workspace = app.data_dir, app._session(source)['workspace']
    await app.close()
    runtime = Runtime()
    reopened = AppService(home, runtime, workspace=workspace)
    try:
        target = reopened._session(target_id, hydrate=False)
        assert reopened.access_mode.full(target)
        assert read_mode(home, args['workspace'], target_id) == 'full'
        assert reopened.handoffs.load(args['requestId'])['authority'] == authority
        result = await reopened.dispatch('session.handoff.start', args, origin='system', caller_session_id=source)
        assert result['duplicate'] and result['result']['status'] == 'accepted'
        assert result['result']['targetSessionId'] == target_id
        assert not runtime.sent
    finally:
        await reopened.close()


async def test_full_creation_respects_existing_destination_ask(handoff):
    app, runtime, source, _, args = await headless(handoff)
    made = await app.dispatch('session.create', {'title': 'Destination preference owner',
        'workspace': args['workspace'], 'select': False})
    destination = app._session(made['sessionId'])
    await save(app, destination, mode='ask', scope='workspace')
    result = await finish(app, await start(app, source, args))
    assert result['delivery'] == 'accepted'
    assert app.access_mode.snapshot(app._session(result['targetSessionId']))['mode'] == 'ask'
    assert len(runtime.sent) == 1


@pytest.mark.parametrize('change', ['complete', 'revoke', 'off-on', 'stop', 'target-ask', 'target-full'])
async def test_full_handoff_schedule_keeps_original_lineage_at_final_admission(handoff, monkeypatch, change):
    from unittest.mock import AsyncMock
    from test_full_schedules import preview, invoke
    from test_schedules import Runtime, attach

    app, handoff_runtime, source_id, _, args = await headless(handoff)
    handed = await finish(app, await start(app, source_id, args))
    assert handed['delivery'] == 'accepted'
    source, target = app._session(source_id), app._session(handed['targetSessionId'])
    assert app.access_mode.snapshot(target)['source'] == 'inherited'
    if change == 'target-full':
        await save(app, target)
    # Reuse the schedule owner's task/runtime fixture after the initial handoff.
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(app.data_dir))
    runtime, now = Runtime(), [1800000000.0]
    attach(app, runtime, now)
    # Stop's pending-action dispatcher compares against management.command.
    # The schedule-only fixture omits that interface; its AttributeError would
    # be caught as unknown before scheduled_input can observe the actual Stop.
    app.management.command = AsyncMock(side_effect=AssertionError('Unexpected management command'))
    await app.dispatch('task.create', {'sessionId': target['id'], 'expectedRevision': 0,
        'objective': 'Continue the independently handed-off report'}, command_id='target-task')
    request = await preview(app, target, now[0])
    record = (await invoke(app, target, 'schedule.create', request, 'target-schedule', 'system'))['schedule']
    authority = record['authorization']['authority']
    assert authority['sessionId'] == target['id']
    assert authority['accessRevision'] == app.access_mode.snapshot(target)['revision']
    assert 'generationId' not in authority and 'messageId' not in record['authorization']
    source['collaborationGeneration']['terminal'] = True
    target.pop('collaborationGeneration', None)
    original = runtime.scheduled_input
    admissions = []

    async def held(sid, values, guard):
        if change in {'revoke', 'off-on', 'target-full'}:
            await save(app, source, mode='ask')
            if change == 'off-on':
                await save(app, source)
        elif change == 'stop':
            before = source.get('interruptionRevision', 0)
            stopped = await app.dispatch('conversation.stop', {'sessionId': source_id})
            assert stopped['accepted'] and source['interruptionRevision'] == before + 1
        elif change == 'target-ask':
            await save(app, target, mode='ask')
        result = await original(sid, values, guard)
        admissions.append(result)
        return result

    runtime.scheduled_input = held
    now[0] += 61
    await app.schedules.tick()
    run = app.schedules.store.runs(target['id'])[0]
    assert run['authorizationCommandId'] == record['authorization']['commandId'] == 'target-schedule'
    assert len(handoff_runtime.sent) == 1
    assert len(admissions) == 1, run.get('detail')
    app.management.command.assert_not_awaited()
    if change in {'complete', 'target-full'}:
        assert run['phase'] == 'accepted', run
        assert len(runtime.inputs) == 1
        assert app.access_mode.full(target)
    else:
        assert admissions[0]['accepted'] is False
        assert run['phase'] == 'skipped', run.get('detail')
        assert not runtime.inputs
        assert app.schedules.store.get(target['id'], record['id'])['status'] == 'needs_review'
        if change == 'stop':
            assert 'Full schedule authority changed' in admissions[0]['reason']
            assert run['detail'] == admissions[0]['reason']
    assert app.schedules.store.get(target['id'], record['id'])['authorization']['authority'] == authority


async def test_handoff_visibility_modes_and_privacy_boundaries(handoff):
    from amplifier_web.chat_navigation import snapshot as nav_snapshot
    from amplifier_web.history_directory_query import chats as directory_chats
    from amplifier_web.session_navigation import is_agent_created
    from test_live_clients import command

    app, _, source, _, args = handoff
    # 0. Whitespace-only requestId rejected on both start and propose with no journal/session effects;
    #    system rejected in Ask mode even with root binding (403)
    before_sessions = len(app.state['sessions'])
    with pytest.raises(AppError, match='non-empty request ID'):
        await start(app, source, {**args, 'requestId': '   '})
    with pytest.raises(AppError, match='non-empty request ID'):
        await propose(app, source, {**args, 'requestId': '   '})
    assert app.handoffs.load('   ') is None and len(app.state['sessions']) == before_sessions
    from amplifier_web.collaboration import BINDING, PRINCIPAL
    tp = PRINCIPAL.set(source)
    tb = BINDING.set({'_runtimeSessionId': source, '_generationId': app._session(source)['collaborationGeneration']['id'],
                      '_inputBindings': [{'inputId': 'user-request'}]})
    try:
        with pytest.raises(AppError, match='System handoffs require Full access') as exc_info:
            await app.dispatch('session.handoff.start', {**args, 'requestId': 'sys-ask-reject'},
                               origin='system', caller_session_id=source)
        assert exc_info.value.status == 403
    finally:
        BINDING.reset(tb); PRINCIPAL.reset(tp)

    # 1. Ask-mode agent direct start -> user_directed (visible), rejects autonomous
    with pytest.raises(AppError, match='Ask mode does not authorize autonomous'):
        await start(app, source, {**args, 'requestId': 'ask-auto-reject', 'intent': 'autonomous'})
    ask_row = await start(app, source, {**args, 'requestId': 'ask-direct-1'})
    ask_res = await finish(app, ask_row)
    assert ask_res['status'] == 'accepted' and ask_res['mode'] == 'direct' and ask_res['intent'] == 'user_directed'
    ask_target = app._session(ask_res['targetSessionId'])
    assert not ask_target.get('handoffOrigin')
    assert ask_target['handoffProvenance'] == {
        'sessionId': source, 'requestId': 'ask-direct-1', 'createCommandId': ask_res['createCommandId'],
        'mode': 'direct', 'origin': 'agent', 'intent': 'user_directed'}
    assert is_agent_created(ask_target) is False

    # 2. Propose + human confirm (review) -> completes without KeyError, user_directed (visible)
    with pytest.raises(AppError):
        await propose(app, source, {**args, 'requestId': 'bad-propose', 'intent': 'autonomous'})
    prop_row = await propose(app, source, {**args, 'requestId': 'review-1'})
    assert prop_row['intent'] == 'user_directed'
    confirmed = (await command(app, 'owner', 'session.handoff.confirm',
                               {'requestId': 'review-1', 'reviewHash': prop_row['reviewHash']}))['result']
    rev_res = await finish(app, confirmed)
    assert rev_res['status'] == 'accepted' and rev_res['mode'] == 'review'
    rev_target = app._session(rev_res['targetSessionId'])
    assert not rev_target.get('handoffOrigin')
    assert rev_target['handoffProvenance']['mode'] == 'review'
    assert rev_target['handoffProvenance']['origin'] == 'ui'
    assert rev_target['handoffProvenance']['intent'] == 'user_directed'
    assert is_agent_created(rev_target) is False

    # 3. Enable Full access on source
    await save(app, app._session(source), mode='full')

    # 3a. Full-mode UI start -> user_directed (visible), rejects autonomous
    with pytest.raises(AppError, match='Human-initiated handoffs are user-directed'):
        await command(app, 'owner', 'session.handoff.start', {**args, 'requestId': 'ui-auto-reject', 'intent': 'autonomous'})
    ui_row = (await command(app, 'owner', 'session.handoff.start', {**args, 'requestId': 'full-ui-1'}))['result']
    ui_res = await finish(app, ui_row)
    assert ui_res['status'] == 'accepted' and ui_res['mode'] == 'full' and ui_res['intent'] == 'user_directed'
    ui_target = app._session(ui_res['targetSessionId'])
    assert ui_target['handoffOrigin'] == app.handoffs.lineage(ui_res)
    assert ui_target['handoffProvenance']['origin'] == 'ui'
    assert ui_target['handoffProvenance']['intent'] == 'user_directed'
    assert is_agent_created(ui_target) is False

    # 3b. Full-mode agent autonomous start (omitted intent defaults to autonomous -> hidden)
    before_full = len(app.state['sessions'])
    with pytest.raises(AppError, match='non-empty request ID'):
        await start(app, source, {**args, 'requestId': '   '})
    assert app.handoffs.load('   ') is None and len(app.state['sessions']) == before_full
    auto_row = await start(app, source, {**args, 'requestId': 'full-auto-agent-1'})
    auto_res = await finish(app, auto_row)
    assert auto_res['status'] == 'accepted' and auto_res['mode'] == 'full' and auto_res['intent'] == 'autonomous'
    auto_target = app._session(auto_res['targetSessionId'])
    assert auto_target['handoffOrigin'] == app.handoffs.lineage(auto_res)
    assert auto_target['handoffProvenance'] == {
        'sessionId': source, 'requestId': 'full-auto-agent-1', 'createCommandId': auto_res['createCommandId'],
        'mode': 'full', 'origin': 'agent', 'intent': 'autonomous'}
    assert is_agent_created(auto_target) is True
    assert app.access_mode.snapshot(auto_target)['mode'] == 'full'
    assert app.access_mode.snapshot(auto_target)['source'] == 'inherited'

    # 3c. Full-mode system start -> autonomous (hidden), rejects user_directed
    with pytest.raises(AppError, match='System handoffs cannot be marked user-directed'):
        await app.dispatch('session.handoff.start', {**args, 'requestId': 'sys-ud-reject', 'intent': 'user_directed'},
                           origin='system', caller_session_id=source)
    sys_row = (await app.dispatch('session.handoff.start', {**args, 'requestId': 'full-auto-sys-1'},
                                  origin='system', caller_session_id=source))['result']
    sys_res = await finish(app, sys_row)
    assert sys_res['status'] == 'accepted' and sys_res['intent'] == 'autonomous'
    sys_target = app._session(sys_res['targetSessionId'])
    assert is_agent_created(sys_target) is True

    # 4. Navigation parity (SQL directory vs in-memory) and browser privacy
    await app.dispatch('workspace.add', {'path': args['workspace']})
    app.state['view']['navChatScope'] = 'all'
    app.state['view']['navShowAgentCreated'] = False
    for page in (nav_snapshot(app.state, section='recent'), directory_chats(app.directory, app.state, section='recent')):
        visible_ids = {item['id'] for item in page['items']}
        assert {ask_target['id'], rev_target['id'], ui_target['id']} <= visible_ids
        assert auto_target['id'] not in visible_ids and sys_target['id'] not in visible_ids
        assert all('handoffProvenance' not in item for item in page['items'])
    app.state['view']['navShowAgentCreated'] = True
    for page in (nav_snapshot(app.state, section='recent'), directory_chats(app.directory, app.state, section='recent')):
        visible_ids = {item['id'] for item in page['items']}
        assert {auto_target['id'], sys_target['id']} <= visible_ids
    detail = app.session_state(auto_target['id'])['sessions'][0]
    assert 'handoffProvenance' not in detail
    await app.dispatch('session.select', {'id': auto_target['id']})
    browser = app.browser_state()
    browser_by_id = {s['id']: s for s in browser.get('sessions', [])}
    assert auto_target['id'] in browser_by_id
    assert 'handoffProvenance' not in browser_by_id[auto_target['id']]


async def test_full_user_directed_requires_current_root_human_input_and_preserves_immutability(handoff):
    from amplifier_web.collaboration import BINDING, PRINCIPAL
    from amplifier_web.session_navigation import is_agent_created

    app, _, source, _, args = await headless(handoff)
    source_row = app._session(source)
    # Fixture puts a user message with inputId='user-request'; verify non-human input is rejected first.
    source_row['messages'] = [{'id': 'm-peer', 'role': 'user', 'text': 'Peer prompt', 'inputId': 'peer-in', 'inputOrigin': 'peer'}]
    source_row['collaborationGeneration'] = {'id': 'gen-peer', 'inputIds': ['peer-in'], 'interruptionRevision': 0, 'terminal': False}
    token_p = PRINCIPAL.set(source)
    token_b = BINDING.set({'_runtimeSessionId': source, '_generationId': 'gen-peer', '_inputBindings': [{'inputId': 'peer-in'}]})
    try:
        with pytest.raises(AppError, match='admitted human request'):
            await app.dispatch('session.handoff.start', {**args, 'requestId': 'ud-peer-reject', 'intent': 'user_directed'},
                               origin='agent', caller_session_id=source)
    finally:
        BINDING.reset(token_b); PRINCIPAL.reset(token_p)

    # Agent-origin handoff input and scheduled input are also rejected
    for idx, msg in enumerate([
        {'id': 'm-agent', 'role': 'user', 'text': 'Handoff', 'inputId': 'in-a', 'inputOrigin': 'agent'},
        {'id': 'm-sched', 'role': 'user', 'text': 'Scheduled', 'inputId': 'in-s', 'inputOrigin': 'ui', 'scheduledRunId': 'run-1'},
    ]):
        source_row['messages'] = [msg]
        source_row['collaborationGeneration'] = {'id': f'gen-{idx}', 'inputIds': [msg['inputId']], 'interruptionRevision': 0, 'terminal': False}
        tp = PRINCIPAL.set(source)
        tb = BINDING.set({'_runtimeSessionId': source, '_generationId': f'gen-{idx}', '_inputBindings': [{'inputId': msg['inputId']}]})
        try:
            with pytest.raises(AppError, match='admitted human request'):
                await app.dispatch('session.handoff.start', {**args, 'requestId': f'ud-nonhuman-{idx}', 'intent': 'user_directed'},
                                   origin='agent', caller_session_id=source)
        finally:
            BINDING.reset(tb); PRINCIPAL.reset(tp)

    # Descendant principal is rejected even when root has a real human message in Full mode
    source_row['runtimeSessionId'] = 'native-root-alias'
    await save(app, source_row, mode='full')
    source_row['messages'] = [{'id': 'm-human', 'role': 'user', 'text': 'Start a new chat', 'inputId': 'human-in', 'inputOrigin': 'ui'}]
    source_row['collaborationGeneration'] = {'id': 'gen-human', 'inputIds': ['human-in'], 'interruptionRevision': 0, 'terminal': False}
    tp = PRINCIPAL.set('child-worker-id')
    tb = BINDING.set({'_runtimeSessionId': 'child-worker-id', '_generationId': 'gen-human', '_inputBindings': [{'inputId': 'human-in'}]})
    try:
        with pytest.raises(AppError):
            await app.dispatch('session.handoff.start', {**args, 'requestId': 'ud-child-reject', 'intent': 'user_directed'},
                               origin='agent', caller_session_id=source)
    finally:
        BINDING.reset(tb); PRINCIPAL.reset(tp)

    # Native-aliased root with genuine human input succeeds in Full mode
    tp = PRINCIPAL.set('native-root-alias')
    tb = BINDING.set({'_runtimeSessionId': 'native-root-alias', '_generationId': 'gen-human', '_inputBindings': [{'inputId': 'human-in'}]})
    try:
        ud_row = (await app.dispatch('session.handoff.start', {**args, 'requestId': 'ud-root-ok', 'intent': 'user_directed'},
                                     origin='agent', caller_session_id=source))['result']
    finally:
        BINDING.reset(tb); PRINCIPAL.reset(tp)
    assert ud_row['mode'] == 'full' and ud_row['intent'] == 'user_directed' and 'userDirectedSource' not in ud_row
    saved_journal = app.handoffs.load('ud-root-ok')
    assert saved_journal['userDirectedSource'] == {'sourceMessageId': 'm-human', 'sourceInputId': 'human-in'}
    ud_res = await finish(app, ud_row)
    assert ud_res['status'] == 'accepted'
    ud_target = app._session(ud_res['targetSessionId'])
    assert is_agent_created(ud_target) is False
    assert ud_target['handoffProvenance']['intent'] == 'user_directed'
    assert app.access_mode.snapshot(ud_target)['mode'] == 'full'

    # Conflicting intent on same requestId is rejected; exact retry succeeds even after revocation + turn finish
    source_row['collaborationGeneration']['terminal'] = True
    await save(app, source_row, mode='ask')
    with pytest.raises(AppError, match='different handoff'):
        await app.dispatch('session.handoff.start', {**args, 'requestId': 'ud-root-ok', 'intent': 'autonomous'},
                           origin='system', caller_session_id=source)
    dup = (await app.dispatch('session.handoff.start', {**args, 'requestId': 'ud-root-ok', 'intent': 'user_directed'},
                              origin='system', caller_session_id=source))
    assert dup['duplicate'] is True and dup['result']['intent'] == 'user_directed'


async def _seed_preupgrade_handoff_db(handoff):
    from test_live_clients import command

    app, _, source, peer, args = handoff
    await app.dispatch('workspace.add', {'path': args['workspace']})
    await save(app, app._session(source), mode='full')
    auto_res = await finish(app, await start(app, source, {**args, 'requestId': 'legacy-auto'}))
    sys_res = await finish(app, (await app.dispatch('session.handoff.start', {**args, 'requestId': 'legacy-sys'},
                                                    origin='system', caller_session_id=source))['result'])
    ui_res = await finish(app, (await command(app, 'owner', 'session.handoff.start',
                                              {**args, 'requestId': 'legacy-ui'}))['result'])
    int_res = await finish(app, await start(app, source, {**args, 'requestId': 'legacy-interrupted'}))
    pending_rev = await propose(app, source, {**args, 'requestId': 'legacy-pending-review'})
    await app.dispatch('session.create', {'title': 'Commissioned', 'select': False})
    comm_target = next(s for s in app.state['sessions'] if s.get('title') == 'Commissioned')
    comm_target['collaboration'] = {'creatorSessionId': source, 'requestId': 'comm-1'}
    app._save(session_ids={comm_target['id']})

    ids = {'auto': auto_res['targetSessionId'], 'sys': sys_res['targetSessionId'], 'ui': ui_res['targetSessionId'],
           'int': int_res['targetSessionId'], 'peer': peer, 'comm': comm_target['id'], 'source': source}
    # Select sys_id so restart exercises BOTH startup-warm admission (sys) AND dormant admission (auto/int)
    await app.dispatch('session.select', {'id': ids['sys']})
    for sid in (ids['auto'], ids['sys'], ids['ui'], ids['int']):
        app._session(sid).pop('handoffProvenance', None)
    app._save(session_ids={ids['auto'], ids['sys'], ids['ui'], ids['int']})
    for req_id in ('legacy-auto', 'legacy-sys', 'legacy-ui', 'legacy-interrupted'):
        jrow = app.handoffs.load(req_id)
        jrow.pop('intent', None)
        if req_id == 'legacy-interrupted':
            jrow.update(status='unknown', creation='unknown', delivery='unknown')
        app.db.execute('UPDATE new_chat_handoffs SET status=?, value=? WHERE id=?',
                       (jrow['status'], json.dumps(jrow), req_id))
    prow = app.handoffs.load('legacy-pending-review')
    prow.pop('mode', None); prow.pop('intent', None)
    app.db.execute('UPDATE new_chat_handoffs SET value=? WHERE id=?', (json.dumps(prow), 'legacy-pending-review'))
    # Inject ambiguous duplicate full handoff targeting peer, plus single contradictory records (all must stay visible!)
    extra_roots = {}
    for label in ('bad-auth', 'not-started'):
        await app.dispatch('session.create', {'title': f'Ordinary {label}', 'select': False})
        extra_roots[label] = next(s['id'] for s in app.state['sessions'] if s.get('title') == f'Ordinary {label}')
    ids.update(extra_roots)
    for dup_i in (1, 2):
        ambig = {'requestId': f'ambig-{dup_i}', 'sourceSessionId': source, 'targetSessionId': peer,
                 'createCommandId': f'ambig-cmd-{dup_i}', 'mode': 'full',
                 'authority': {'origin': 'agent', 'sessionId': source}, 'status': 'accepted'}
        app.db.execute('INSERT INTO new_chat_handoffs VALUES(?,?,?,?,?,?)',
                       (ambig['requestId'], 'conversation:' + source, source, 'accepted', 1.0, json.dumps(ambig)))
    for req_id, payload in [
        ('contra-auth', {'requestId': 'contra-auth', 'sourceSessionId': source, 'targetSessionId': extra_roots['bad-auth'],
                         'createCommandId': 'c-auth', 'mode': 'full', 'creation': 'created',
                         'authority': {'origin': 'agent', 'sessionId': peer}}),
        ('contra-self', {'requestId': 'contra-self', 'sourceSessionId': source, 'targetSessionId': source,
                         'createCommandId': 'c-self', 'mode': 'full', 'creation': 'created',
                         'authority': {'origin': 'agent', 'sessionId': source}}),
        ('contra-not-started', {'requestId': 'contra-not-started', 'sourceSessionId': source,
                                'targetSessionId': extra_roots['not-started'],
                                'createCommandId': 'c-ns', 'mode': 'full', 'creation': 'not_started',
                                'authority': {'origin': 'agent', 'sessionId': source}}),
    ]:
        app.db.execute('INSERT INTO new_chat_handoffs VALUES(?,?,?,?,?,?)',
                       (req_id, 'conversation:' + source, source, 'failed', 1.0, json.dumps(payload)))
    app.db.execute('INSERT INTO new_chat_handoffs VALUES(?,?,?,?,?,?)',
                   ('corrupt-non-object', 'conversation:other', 'other', 'unknown', 1.0, '[]'))
    for sid in (ids['auto'], ids['sys'], ids['ui'], ids['int']):
        app.db.execute(
            "UPDATE history_local_rows SET agent_created=0, summary=json_remove(summary,'$.handoffProvenance') WHERE id=?",
            (sid,))
    app.db.execute('DELETE FROM navigation_fact_versions WHERE version=4')
    app.db.commit()
    return app, ids, pending_rev


async def test_legacy_handoff_migration_hydration_observations_and_source_deletion(handoff, tmp_path, monkeypatch):
    import sqlite3
    import amplifier_web.history_directory as hd
    from amplifier_web.history_directory_query import chats as directory_chats
    from amplifier_web.service import AppService
    from amplifier_web.session_navigation import is_agent_created
    from test_live_clients import command
    from test_new_chat_handoffs import HandoffRuntime

    app, ids, pending_rev = await _seed_preupgrade_handoff_db(handoff)
    access_before = {k: app.access_mode.snapshot(app._session(ids[k])) for k in ('auto', 'sys', 'ui', 'int', 'peer')}
    await app.close()

    # Re-reset directory rows & v4 marker on the closed pre-upgrade DB (shutdown save wrote agent_created=0 already)
    db = sqlite3.connect(str(tmp_path / 'app' / 'app.sqlite3'))
    try:
        for sid in (ids['auto'], ids['sys'], ids['ui'], ids['int']):
            db.execute(
                "UPDATE history_local_rows SET agent_created=0, summary=json_remove(summary,'$.handoffProvenance') WHERE id=?",
                (sid,))
        db.execute('DELETE FROM navigation_fact_versions WHERE version=4')
        db.commit()
        obs_before = dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall())

        # Mid-migration failure rolls back flags, revisions and marker atomically
        real_apply = hd._apply_handoff_provenance
        calls = [0]
        def fail_second(conn, target_id, prov):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError('injected migration failure')
            return real_apply(conn, target_id, prov)
        with monkeypatch.context() as patch:
            patch.setattr(hd, '_apply_handoff_provenance', fail_second)
            with pytest.raises(RuntimeError, match='injected migration failure'):
                hd.refresh_handoff_provenance(db)
        assert not db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=4').fetchone()
        assert dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall()) == obs_before
        assert all(r[0] == 0 for r in db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id IN (?,?,?,?)',
            (ids['auto'], ids['sys'], ids['ui'], ids['int'])).fetchall())

        # Clean run with SQL trace: must never touch state_records or commands
        reads = []
        db.set_trace_callback(reads.append)
        hd.refresh_handoff_provenance(db)
        db.set_trace_callback(None)
        db.commit()
        assert not any('state_records' in sql or 'FROM commands' in sql for sql in reads)

        flags = dict(db.execute(
            'SELECT id, agent_created FROM history_local_rows WHERE id IN (?,?,?,?,?,?,?,?,?)',
            (ids['auto'], ids['sys'], ids['ui'], ids['int'], ids['peer'], ids['comm'],
             ids['source'], ids['bad-auth'], ids['not-started'])).fetchall())
        assert flags == {
            ids['auto']: 1, ids['sys']: 1, ids['ui']: 0, ids['int']: 1, ids['peer']: 0,
            ids['comm']: 1, ids['source']: 0, ids['bad-auth']: 0, ids['not-started']: 0}
        obs_after = dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall())
        for collection in ('sessions', 'attention', 'navigation', 'root_navigation'):
            assert obs_after[collection] > obs_before[collection], collection
        obs_session = json.loads(db.execute(
            'SELECT sessions FROM history_observation_rows WHERE id=?', (ids['auto'],)).fetchone()[0])[0]
        assert obs_session['agentCreated'] is True

        reads = []
        db.set_trace_callback(reads.append)
        hd.refresh_handoff_provenance(db)
        db.set_trace_callback(None)
        assert not any('history_local_rows' in sql or 'new_chat_handoffs' in sql for sql in reads)

        # Also test real startup wiring on dormant int_id (reset v4 marker & int_id row so AppService startup migrates it)
        # AND delete journal row for startup-resident selected sys_id (directly exercises _provenance_from_directory on startup!)
        db.execute("UPDATE history_local_rows SET agent_created=0, summary=json_remove(summary,'$.handoffProvenance') WHERE id=?", (ids['int'],))
        db.execute('DELETE FROM navigation_fact_versions WHERE version=4')
        db.execute('DELETE FROM new_chat_handoffs WHERE id IN (?,?)', ('legacy-auto', 'legacy-sys'))
        db.commit()
    finally:
        db.close()

    # Direct unit checks on centralized provenance validation and safe directory JSON decoding
    from amplifier_web.session_projection import _provenance_from_directory
    assert NewChatHandoffs.provenance({
        'sourceSessionId': ids['source'], 'requestId': 'r1', 'createCommandId': 'c1',
        'targetSessionId': ids['source'], 'mode': 'full', 'creation': 'created',
        'authority': {'origin': 'agent', 'sessionId': ids['source']}}) is None
    assert NewChatHandoffs.provenance({
        'sourceSessionId': ids['source'], 'requestId': 'r2', 'createCommandId': 'c2',
        'targetSessionId': ids['auto'], 'mode': 'full', 'creation': 'not_started',
        'authority': {'origin': 'agent', 'sessionId': ids['source']}}) is None
    probe_db = sqlite3.connect(':memory:')
    probe_db.execute('CREATE TABLE history_local_rows(id TEXT PRIMARY KEY, summary TEXT)')
    probe_db.execute('INSERT INTO history_local_rows VALUES(?,?)', ('bad-json', '{not valid json'))
    probe_db.execute('INSERT INTO history_local_rows VALUES(?,?)', ('double-encoded', json.dumps({
        'handoffProvenance': json.dumps({'sessionId': 's', 'requestId': 'r', 'createCommandId': 'c',
                                         'mode': 'full', 'origin': 'agent', 'intent': 'autonomous'})})))
    assert _provenance_from_directory(probe_db, 'bad-json') is None
    assert _provenance_from_directory(probe_db, 'double-encoded') is None
    # Competing Full and non-Full records targeting the same session are rejected regardless of row order
    probe_db.execute('CREATE TABLE new_chat_handoffs(id TEXT PRIMARY KEY, owner TEXT, source TEXT, status TEXT, updated REAL, value TEXT)')
    for tid in ('t-direct-first', 't-full-first', 't-clean'):
        probe_db.execute('INSERT INTO history_local_rows VALUES(?,?)', (tid, '{}'))
    def _hrow(req_id, tid, mode):
        return (req_id, 'conversation:s', 's', 'accepted', 1.0, json.dumps({
            'requestId': req_id, 'sourceSessionId': 's', 'targetSessionId': tid, 'createCommandId': 'c-' + req_id,
            'mode': mode, 'creation': 'created', **({'authority': {'origin': 'agent', 'sessionId': 's'}} if mode != 'review' else {})}))
    for row_tuple in [
        _hrow('a-direct', 't-direct-first', 'direct'), _hrow('b-full', 't-direct-first', 'full'),
        _hrow('c-full', 't-full-first', 'full'), _hrow('d-review', 't-full-first', 'review'),
        _hrow('e-full', 't-clean', 'full'),
    ]:
        probe_db.execute('INSERT INTO new_chat_handoffs VALUES(?,?,?,?,?,?)', row_tuple)
    collected = hd._collect_full_handoff_provenance(probe_db)
    assert set(collected) == {'t-clean'}
    probe_db.close()

    reopened = AppService(tmp_path / 'app', HandoffRuntime(), workspace=tmp_path)
    try:
        # Startup wiring automatically migrated dormant int_id and recorded v4 marker
        assert reopened.db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=4').fetchone()
        assert reopened.db.execute('SELECT agent_created FROM history_local_rows WHERE id=?', (ids['int'],)).fetchone()[0] == 1
        # Startup-resident selected sys_id recovered provenance via _provenance_from_directory despite deleted journal row!
        assert is_agent_created(reopened._session(ids['sys'])) is True
        reopened._save(session_ids={ids['sys']})
        assert reopened.db.execute('SELECT agent_created FROM history_local_rows WHERE id=?', (ids['sys'],)).fetchone()[0] == 1

        await reopened.dispatch('session.select', {'id': ids['peer']})
        reopened.state['view']['navChatScope'] = 'all'
        reopened.state['view']['navShowAgentCreated'] = False
        recent_ids = {item['id'] for item in directory_chats(reopened.directory, reopened.state, section='recent')['items']}
        assert {ids['ui'], ids['peer'], ids['source'], ids['bad-auth'], ids['not-started']} <= recent_ids
        assert ids['auto'] not in recent_ids and ids['sys'] not in recent_ids and ids['int'] not in recent_ids

        # Dormant auto_id survives source-journal deletion on admission and re-save
        admitted_auto = reopened._session(ids['auto'])
        assert is_agent_created(admitted_auto) is True
        assert admitted_auto['handoffProvenance']['intent'] == 'autonomous'
        reopened._save(session_ids={ids['auto']})
        assert reopened.db.execute('SELECT agent_created FROM history_local_rows WHERE id=?', (ids['auto'],)).fetchone()[0] == 1

        # Contradictory ordinary roots stay visible even after admission and re-save
        for key in ('bad-auth', 'not-started'):
            admitted_ordinary = reopened._session(ids[key])
            assert is_agent_created(admitted_ordinary) is False
            reopened._save(session_ids={ids[key]})
            assert reopened.db.execute('SELECT agent_created FROM history_local_rows WHERE id=?', (ids[key],)).fetchone()[0] == 0

        # Journal-PK hydrate fallback: strip summary provenance for dormant int_id; hydrate recovers from new_chat_handoffs!
        reopened.db.execute(
            "UPDATE history_local_rows SET summary=json_remove(summary,'$.handoffProvenance') WHERE id=?",
            (ids['int'],))
        reopened.db.commit()
        admitted_int = reopened._session(ids['int'])
        assert is_agent_created(admitted_int) is True
        assert admitted_int['handoffProvenance']['requestId'] == 'legacy-interrupted'

        for key in ('ui', 'int', 'peer'):
            assert reopened.access_mode.snapshot(reopened._session(ids[key])) == access_before[key]

        reopened.clients.attach('owner')
        await command(reopened, 'owner', 'session.select', {'id': ids['source']})
        confirm_res = (await command(reopened, 'owner', 'session.handoff.confirm',
                                     {'requestId': 'legacy-pending-review', 'reviewHash': pending_rev['reviewHash']}))['result']
        finished_rev = await finish(reopened, confirm_res)
        assert finished_rev['status'] == 'accepted'
        assert is_agent_created(reopened._session(finished_rev['targetSessionId'])) is False
    finally:
        await reopened.close()


def test_handoff_start_schema_clarifies_audience_based_visibility_intent():
    from amplifier_web.new_chat_handoffs import definitions

    def _schema(props, required):
        return {'type': 'object', 'properties': props, 'required': required, 'additionalProperties': False}

    def _string(limit):
        return {'type': 'string', 'maxLength': limit}

    start_desc, start_schema = definitions(_schema, _string)['session.handoff.start']
    intent_prop = start_schema['properties']['intent']
    assert intent_prop['enum'] == ['autonomous', 'user_directed']
    assert 'omit intent' in start_desc.casefold()
    assert 'direct participation' in start_desc.casefold()
    assert 'omit intent' in intent_prop['description'].casefold()
    assert 'direct participation' in intent_prop['description'].casefold()
    assert 'second opinions' in intent_prop['description'].casefold()


def test_unified_shell_skills_avoid_raw_git_urls():
    from pathlib import Path
    import yaml

    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / 'behaviors/unified-shell.yaml').read_text())
    tool = next(row for row in manifest['tools'] if row['module'] == 'tool-skills')
    assert not any(source.startswith(('git+', 'http://', 'https://')) for source in tool['config']['skills'])
