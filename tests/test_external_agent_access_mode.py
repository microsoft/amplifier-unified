"""Regression tests for persistent per-external-agent standing access mode."""
from argparse import Namespace
import asyncio
import copy
import json
from unittest.mock import AsyncMock

import pytest

from amplifier_web import headless, server
from amplifier_web.access_mode import external_agent_key
from amplifier_web.deployment import load_server_config, save_server_config
from amplifier_web.errors import AppError
from amplifier_web.external_conversation import Turn
from test_acp_participant import operations, peer
from test_automatic_history import app_factory
from test_external_approvals import choice, offer
from test_external_conversation import create, send, until


async def _grant_external_agent(app, agent_id='fixture', mode='full'):
    report = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': agent_id}))['result']
    return (await app.dispatch('access.set', {
        'scope': 'externalAgent',
        'externalAgentId': agent_id,
        'mode': mode,
        'expectedRevision': report['revision'],
    }))['result']


async def _set_session_access(app, session, mode, scope='session'):
    report = (await app.dispatch('access.get', {'sessionId': session['id']}))['result']
    return (await app.dispatch('access.set', {
        'sessionId': session['id'],
        'scope': scope,
        'mode': mode,
        'expectedRevision': report['revision'],
    }))['result']


async def test_external_agent_full_persists_across_new_chats_and_restarts(app_factory, tmp_path):
    app = app_factory()
    first_peer = peer(tmp_path)
    second_peer = {**peer(tmp_path / 'other'), 'id': 'other-agent', 'label': 'Other Agent'}
    app.server_config = {'externalAgents': [first_peer, second_peer]}
    save_server_config(app.data_dir, {**load_server_config(app.data_dir), 'externalAgents': [first_peer, second_peer]})

    # Before granting, direct external chat revision matches generic snapshot revision.
    chat1 = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace, 'externalAgentId': 'fixture'}))['sessionId'])
    native = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace}))['sessionId'])
    native_before = (await app.dispatch('access.get', {'sessionId': native['id']}))['result']
    chat1_before = (await app.dispatch('access.get', {'sessionId': chat1['id']}))['result']
    assert chat1_before['revision'] == app.access_mode.snapshot(chat1)['revision']
    assert chat1_before['mode'] == 'ask' and chat1_before['externalAgentStatus'] == 'default'

    # Grant standing Full access to 'fixture' only.
    granted = await _grant_external_agent(app, 'fixture', 'full')
    assert granted['mode'] == 'full' and granted['source'] == 'externalAgent'
    assert granted['externalAgentStatus'] == 'active'

    # Native chat is completely unaffected (identical overrides & revision).
    native_after = (await app.dispatch('access.get', {'sessionId': native['id']}))['result']
    assert native_after == native_before
    assert 'externalAgent' not in native_after['overrides']

    # Generic host Full authority is NOT widened by externalAgent scope.
    assert app.access_mode.full(chat1) is False
    assert app.access_mode.capture_full(chat1, 'ui') is None

    # A brand new chat with 'fixture' automatically uses allow_once without prompting.
    chat2 = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace, 'externalAgentId': 'fixture'}))['sessionId'])
    await send(app, chat2, 'permission-options', 'ext-full-chat2')
    assert [row['outcome'] for row in operations(tmp_path) if row['kind'] == 'permission'] == [
        {'outcome': 'selected', 'optionId': 'allow-this'}]
    assert chat2['approvals'] == []

    # Requests without allow_once still remain pending (never synthesizes allow_always).
    card = await offer(app, chat2, 'permission-always-only')
    assert card['status'] == 'pending'
    await app.dispatch('approval.respond', choice(chat2, card, 'remember-this'))
    await until(lambda: chat2['id'] not in app.external_conversations.turns)

    # Another external agent ('other-agent') still prompts.
    other_chat = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace, 'externalAgentId': 'other-agent'}))['sessionId'])
    other_card = await offer(app, other_chat)
    assert other_card['status'] == 'pending'
    await app.dispatch('approval.respond', choice(other_chat, other_card, 'deny-this'))
    await until(lambda: other_chat['id'] not in app.external_conversations.turns)

    # Survives host restart and applies to new chats created after restart.
    await app.close()
    reopened = app_factory()
    reopened.server_config = {'externalAgents': [first_peer, second_peer]}
    chat3 = reopened._session((await reopened.dispatch('session.create', {
        'workspace': reopened.default_workspace, 'externalAgentId': 'fixture'}))['sessionId'])
    report3 = (await reopened.dispatch('access.get', {'sessionId': chat3['id']}))['result']
    assert report3['mode'] == 'full' and report3['source'] == 'externalAgent'
    await send(reopened, chat3, 'permission-options', 'ext-full-chat3')
    assert [row['outcome'] for row in operations(tmp_path) if row['kind'] == 'permission'][-1] == {
        'outcome': 'selected', 'optionId': 'allow-this'}
    await reopened.close()


async def test_precedence_session_override_and_settlement(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)

    # Set explicit workspace=ask; externalAgent=full still takes precedence over workspace=ask.
    await _set_session_access(app, session, 'ask', scope='workspace')
    await _grant_external_agent(app, 'fixture', 'full')
    report = (await app.dispatch('access.get', {'sessionId': session['id']}))['result']
    assert report['mode'] == 'full' and report['source'] == 'externalAgent'

    # Explicit session=ask overrides externalAgent=full (using the same revision basis without 409).
    overridden = await _set_session_access(app, session, 'ask', scope='session')
    assert overridden['mode'] == 'ask' and overridden['source'] == 'session'

    # While session=ask, a permission request prompts and stays pending.
    card = await offer(app, session)
    assert card['status'] == 'pending'

    # Removing session=ask (setting session=inherit) reveals externalAgent=full and settles pending card.
    restored = await _set_session_access(app, session, 'inherit', scope='session')
    assert restored['mode'] == 'full' and restored['source'] == 'externalAgent'
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert card['selectedOptionKind'] == 'allow_once'
    assert [row['outcome'] for row in operations(tmp_path) if row['kind'] == 'permission'] == [
        {'outcome': 'selected', 'optionId': 'allow-this'}]


async def test_granting_external_agent_full_settles_pending_card_and_revocation_fences_delivery(
        app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    card = await offer(app, session)
    assert card['status'] == 'pending'

    # Hold deliver() so we can revoke externalAgent between commit and deliver.
    entered, release = asyncio.Event(), asyncio.Event()
    approvals = app.external_conversations.approvals
    original_deliver = approvals.deliver

    async def held_deliver(*args):
        entered.set()
        await release.wait()
        await original_deliver(*args)

    monkeypatch.setattr(approvals, 'deliver', held_deliver)
    await _grant_external_agent(app, 'fixture', 'full')
    await asyncio.wait_for(entered.wait(), 5)
    assert card['status'] == 'allow'

    # Revoke externalAgent to inherit before delivery completes -> must fence and expire card!
    await _grant_external_agent(app, 'fixture', 'inherit')
    release.set()
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert card['status'] == 'expired'
    assert [row['outcome'] for row in operations(tmp_path) if row['kind'] == 'permission'] == [
        {'outcome': 'cancelled'}]


async def test_endpoint_fingerprint_binding_and_permanent_revocation(app_factory, tmp_path):
    app = app_factory()
    base = peer(tmp_path)
    await app.dispatch('externalAgents.save', {'agent': base})
    await _grant_external_agent(app, 'fixture', 'full')

    # 1. Harmless label edit preserves trust.
    detail = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.save', {
        'agent': {**detail['agent'], 'label': 'Renamed Assistant'},
        'expectedRevision': detail['revision'],
    })
    status = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert status['mode'] == 'full' and status['externalAgentStatus'] == 'active'

    # 2. Stale standalone revision is rejected if endpoint changes between get and set (even from default).
    await _grant_external_agent(app, 'fixture', 'inherit')
    stale_before = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    detail = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.save', {
        'agent': {**detail['agent'], 'args': detail['agent']['args'] + ['--extra']},
        'expectedRevision': detail['revision'],
    })
    with pytest.raises(AppError, match='changed') as exc_info:
        await app.dispatch('access.set', {
            'scope': 'externalAgent', 'externalAgentId': 'fixture',
            'mode': 'full', 'expectedRevision': stale_before['revision'],
        })
    assert exc_info.value.status == 409

    # 3. Identity-changing in-place edit permanently revokes trust (even if reverted A -> B -> A!).
    await _grant_external_agent(app, 'fixture', 'full')
    detail_a = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.save', {
        'agent': {**detail_a['agent'], 'args': detail_a['agent']['args'] + ['--v2']},
        'expectedRevision': detail_a['revision'],
    })
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', (external_agent_key('fixture'),)).fetchone() is None
    detail_b = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.save', {
        'agent': {**detail_a['agent']},
        'expectedRevision': detail_b['revision'],
    })
    after_aba = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert after_aba['mode'] == 'ask' and after_aba['externalAgentStatus'] == 'default'

    # 4. externalAgents.remove permanently revokes trust (even if identical endpoint is recreated).
    await _grant_external_agent(app, 'fixture', 'full')
    detail = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.remove', {'id': 'fixture', 'expectedRevision': detail['revision']})
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', (external_agent_key('fixture'),)).fetchone() is None
    await app.dispatch('externalAgents.save', {'agent': base})
    after_recreate = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert after_recreate['mode'] == 'ask' and after_recreate['externalAgentStatus'] == 'default'

    # 5. Out-of-band server_config change suspends trust as 'stale' and allows clearing via inherit.
    await _grant_external_agent(app, 'fixture', 'full')
    app.server_config['externalAgents'][0]['args'] = app.server_config['externalAgents'][0]['args'] + ['--hand-edited']
    stale_status = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert stale_status['mode'] == 'ask' and stale_status['externalAgentStatus'] == 'stale'
    # Even if removed out-of-band, leftover record can still be inspected and cleared to inherit.
    app.server_config['externalAgents'] = []
    unconfigured = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert unconfigured['mode'] == 'ask' and unconfigured['externalAgentStatus'] == 'unconfigured'
    cleared = await _grant_external_agent(app, 'fixture', 'inherit')
    assert cleared['mode'] == 'ask' and cleared['overrides']['externalAgent']['mode'] == 'inherit'


async def test_shared_room_ignores_external_agent_scope(app_factory, tmp_path):
    app = app_factory()
    first_peer = {**peer(tmp_path / 'alpha'), 'id': 'alpha', 'label': 'Alpha'}
    second_peer = {**peer(tmp_path / 'beta'), 'id': 'beta', 'label': 'Beta'}
    app.server_config = {'externalAgents': [first_peer, second_peer]}
    await _grant_external_agent(app, 'alpha', 'full')

    room = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace, 'externalAgentIds': ['alpha', 'beta']}))['sessionId'])
    report = (await app.dispatch('access.get', {'sessionId': room['id']}))['result']
    assert report['mode'] == 'ask' and 'externalAgent' not in report['overrides']
    assert app.access_mode.external_approval_full(room, human_origin=True) is False

    # Directed multi-party room (participants list without shared marker) also ignores externalAgent.
    room['externalAgent'].pop('participation', None)
    await app.dispatch('conversation.send', {
        'sessionId': room['id'], 'text': 'permission-options', 'recipientAgentId': 'alpha'})
    await until(lambda: len(room['approvals']) == 1)
    card = room['approvals'][-1]
    assert card['status'] == 'pending'
    await app.dispatch('approval.respond', choice(room, card, 'deny-this'))
    await until(lambda: room['id'] not in app.external_conversations.turns)


async def test_non_human_turns_do_not_inherit_external_agent_full(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    await _grant_external_agent(app, 'fixture', 'full')

    # Direct check: Turn defaults to human_origin=False (covers requested-return, peer, missing/unknown).
    assert Turn('input-1', 0, None, 'fixture').human_origin is False
    assert app.access_mode.external_approval_full(session, human_origin=False) is False
    assert app.access_mode.external_approval_full(session, human_origin=True) is True

    # Peer-originated turn (inputOrigin='peer') must prompt even when externalAgent=full.
    with monkeypatch.context() as patch:
        patch.setattr(app, 'collaboration', None)
        peer_input_id = 'peer-turn-1'
        app._message(session, 'user', 'permission-options', 'peer',
                     inputId=peer_input_id, inputOrigin='peer',
                     recipientAgentId='fixture', recipientAgentLabel='External fixture',
                     delivery={'status': 'sending'})
        app.external_conversations.admit(session, session['messages'][-1])
        await app.external_conversations.send(session, 'permission-options', peer_input_id)
        await until(lambda: len(session['approvals']) == 1)
        card = session['approvals'][-1]
        assert card['status'] == 'pending'
        await app.dispatch('approval.respond', choice(session, card, 'deny-this'))
        await until(lambda: session['id'] not in app.external_conversations.turns)

    # Missing / unknown inputOrigin must also prompt.
    unknown_input_id = 'unknown-turn-1'
    app._message(session, 'user', 'permission-options', 'chat',
                 inputId=unknown_input_id,
                 recipientAgentId='fixture', recipientAgentLabel='External fixture',
                 delivery={'status': 'sending'})
    app.external_conversations.admit(session, session['messages'][-1])
    await app.external_conversations.send(session, 'permission-options', unknown_input_id)
    await until(lambda: len(session['approvals']) == 2)
    card2 = session['approvals'][-1]
    assert card2['status'] == 'pending'
    await app.dispatch('approval.respond', choice(session, card2, 'deny-this'))
    await until(lambda: session['id'] not in app.external_conversations.turns)

    # Requested-return turn (no user message) must also prompt.
    app.server_config['externalAgents'][0]['externalReturns'] = True
    ret_turn = app.external_conversations.begin_requested_return(session, {
        'id': 'ret-1', 'participant_id': 'fixture',
        'interruption_revision': session.get('interruptionRevision', 0),
    })
    assert ret_turn.human_origin is False
    ret_task = asyncio.create_task(
        app.external_conversations.run_requested_return(session['id'], 'permission-options', ret_turn))
    try:
        await until(lambda: len(session['approvals']) == 3)
        card3 = session['approvals'][-1]
        assert card3['status'] == 'pending'
        await app.dispatch('approval.respond', choice(session, card3, 'deny-this'))
        await ret_task
    finally:
        if not ret_task.done():
            ret_task.cancel()
            await asyncio.gather(ret_task, return_exceptions=True)

    # Explicit session=full still applies to non-human turns (unchanged existing behavior).
    await _set_session_access(app, session, 'full', scope='session')
    assert app.access_mode.external_approval_full(session, human_origin=False) is True


async def test_api_guards_and_user_only_enforcement(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)

    # Non-user origin gets 403 on standalone externalAgent get and set.
    with pytest.raises(AppError, match='Only the user') as err:
        await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}, origin='agent')
    assert err.value.status == 403
    with pytest.raises(AppError, match='Only the user') as err:
        await app.dispatch('access.set', {
            'scope': 'externalAgent', 'externalAgentId': 'fixture',
            'mode': 'full', 'expectedRevision': '0' * 64,
        }, origin='agent')
    assert err.value.status == 403

    # mode='ask' is rejected for scope='externalAgent'.
    report = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    with pytest.raises(AppError, match='Full access or Inherit') as err:
        await app.dispatch('access.set', {
            'scope': 'externalAgent', 'externalAgentId': 'fixture',
            'mode': 'ask', 'expectedRevision': report['revision'],
        })
    assert err.value.status == 400

    # Ambiguous combinations rejected.
    with pytest.raises(AppError) as err:
        await app.dispatch('access.get', {
            'scope': 'externalAgent', 'sessionId': session['id'], 'externalAgentId': 'fixture'})
    assert err.value.status == 400
    with pytest.raises(AppError) as err:
        await app.dispatch('access.get', {'scope': 'app', 'externalAgentId': 'fixture'})
    assert err.value.status == 400
    with pytest.raises(AppError) as err:
        await app.dispatch('access.get', {'scope': 'externalAgent'})
    assert err.value.status == 400

    # Unconfigured externalAgentId returns 404.
    with pytest.raises(AppError, match='not configured') as err:
        await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'missing-agent'})
    assert err.value.status == 404


async def test_cold_cli_external_agent_access(tmp_path, monkeypatch, capsys):
    home = tmp_path / 'home'
    home.mkdir()
    save_server_config(home, {**load_server_config(home), 'externalAgents': [peer(tmp_path)]})

    create_app = server.create_app

    async def cold_app(*args, **kwargs):
        kwargs.setdefault('preload_providers', False)
        kwargs.setdefault('voice', False)
        return await create_app(*args, **kwargs)

    monkeypatch.setattr(headless, '_existing_host', AsyncMock(return_value=None))
    monkeypatch.setattr(server, 'create_app', cold_app)

    for mode, expected_mode, expected_source in [
        ('status', 'ask', 'default'),
        ('full', 'full', 'externalAgent'),
        ('inherit', 'ask', 'default'),
    ]:
        args = Namespace(
            port=18978, data_dir=str(home), workspace=str(tmp_path),
            command='access', mode=mode, scope='externalAgent',
            session=None, external_agent='fixture', json=True,
        )
        assert await headless.run(args) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload['externalAgentId'] == 'fixture'
        assert payload['mode'] == expected_mode
        assert payload['source'] == expected_source


async def test_null_external_agents_in_server_config_does_not_break_access_set(app_factory, tmp_path):
    app = app_factory()
    ext_chat = await create(app, tmp_path)
    native = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace}))['sessionId'])
    # Simulate server.yaml with a bare `externalAgents:` line (loads as None).
    app.server_config = {**app.server_config, 'externalAgents': None}

    app_report = (await app.dispatch('access.get', {'scope': 'app'}))['result']
    saved_app = (await app.dispatch('access.set', {
        'scope': 'app', 'mode': 'full', 'expectedRevision': app_report['revision'],
    }))['result']
    assert saved_app['mode'] == 'full'

    native_report = (await app.dispatch('access.get', {'sessionId': native['id']}))['result']
    saved_native = (await app.dispatch('access.set', {
        'sessionId': native['id'], 'scope': 'session', 'mode': 'ask',
        'expectedRevision': native_report['revision'],
    }))['result']
    assert saved_native['mode'] == 'ask' and ext_chat['id']


async def test_true_default_stale_standalone_revision_rejects_endpoint_change(app_factory, tmp_path):
    app = app_factory()
    base = peer(tmp_path)
    await app.dispatch('externalAgents.save', {'agent': base})
    # True default: no access-policy record has EVER been written for 'fixture'.
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', (external_agent_key('fixture'),)).fetchone() is None
    before = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert before['overrides']['externalAgent']['revision'] == 0

    detail = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.save', {
        'agent': {**detail['agent'], 'args': detail['agent']['args'] + ['--replaced']},
        'expectedRevision': detail['revision'],
    })
    with pytest.raises(AppError, match='changed') as exc_info:
        await app.dispatch('access.set', {
            'scope': 'externalAgent', 'externalAgentId': 'fixture',
            'mode': 'full', 'expectedRevision': before['revision'],
        })
    assert exc_info.value.status == 409


async def test_granting_trust_does_not_settle_pending_peer_card_or_non_external_card(
        app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)

    # Start a peer-originated turn while externalAgent is NOT yet trusted.
    with monkeypatch.context() as patch:
        patch.setattr(app, 'collaboration', None)
        peer_input_id = 'peer-pending-1'
        app._message(session, 'user', 'permission-options', 'peer',
                     inputId=peer_input_id, inputOrigin='peer',
                     recipientAgentId='fixture', recipientAgentLabel='External fixture',
                     delivery={'status': 'sending'})
        app.external_conversations.admit(session, session['messages'][-1])
        await app.external_conversations.send(session, 'permission-options', peer_input_id)
        await until(lambda: len(session['approvals']) == 1)
    peer_card = session['approvals'][-1]
    assert peer_card['status'] == 'pending'

    # Also plant a non-external pending approval card on the same session to verify
    # trust-only _settle_once skips non-external cards.
    native_card = {'id': 'native-approval-1', 'status': 'pending', 'options': ['allow', 'deny']}
    session['approvals'].append(native_card)

    # Grant externalAgent=full and run settle explicitly.
    await _grant_external_agent(app, 'fixture', 'full')
    await app.access_mode.settle(session['id'], wait=True)

    assert peer_card['status'] == 'pending' and 'approvedBy' not in peer_card
    assert native_card['status'] == 'pending' and 'approvedBy' not in native_card

    await app.dispatch('approval.respond', choice(session, peer_card, 'deny-this'))
    await until(lambda: session['id'] not in app.external_conversations.turns)


@pytest.mark.parametrize('origin,extra', [
    ('agent', {}),
    ('acp', {}),
    ('voice', {}),
    ('scheduler', {}),
    ('ui', {'questionId': 'q-1'}),
    ('ui', {'scheduledRunId': 'run-1'}),
])
async def test_question_scheduled_and_other_non_human_origins_do_not_inherit_trust(
        app_factory, tmp_path, origin, extra):
    app = app_factory()
    session = await create(app, tmp_path)
    await _grant_external_agent(app, 'fixture', 'full')

    input_id = f'non-human-{origin}-{len(extra)}'
    app._message(session, 'user', 'permission-options', 'chat',
                 inputId=input_id, inputOrigin=origin,
                 recipientAgentId='fixture', recipientAgentLabel='External fixture',
                 delivery={'status': 'sending'}, **extra)
    app.external_conversations.admit(session, session['messages'][-1])
    await app.external_conversations.send(session, 'permission-options', input_id)
    await until(lambda: len(session['approvals']) == 1)
    card = session['approvals'][-1]
    assert card['status'] == 'pending'
    await app.dispatch('approval.respond', choice(session, card, 'deny-this'))
    await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_unpinned_active_turn_does_not_receive_trust_granted_to_newly_pinned_instance(
        app_factory, tmp_path):
    app = app_factory()
    base = peer(tmp_path)
    await app.dispatch('externalAgents.save', {'agent': base})
    session = app._session((await app.dispatch('session.create', {
        'workspace': app.default_workspace, 'externalAgentId': 'fixture'}))['sessionId'])

    # Start an unpinned turn and pause at a pending permission request.
    card = await offer(app, session)
    assert card['status'] == 'pending'
    assert not session.get('_externalAgentPins')

    # User adds an instanceId pin while the unpinned turn is awaiting permission,
    # then grants standing Full access to the newly pinned configuration.
    detail = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    await app.dispatch('externalAgents.save', {
        'agent': {**detail['agent'], 'instanceId': 'verified-instance-1'},
        'expectedRevision': detail['revision'],
    })
    await _grant_external_agent(app, 'fixture', 'full')
    await app.access_mode.settle(session['id'], wait=True)

    # The unverified unpinned connection MUST NOT be settled or auto-approved.
    assert card['status'] == 'pending' and 'approvedBy' not in card
    report = (await app.dispatch('access.get', {'sessionId': session['id']}))['result']
    assert report['mode'] == 'ask' and report['externalAgentStatus'] == 'stale'

    await app.dispatch('approval.respond', choice(session, card, 'deny-this'))
    await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_queued_message_with_missing_origin_remains_pending_under_external_agent_full(
        app_factory, tmp_path):
    from amplifier_web import external_queue
    from amplifier_web.message_queue import enqueue

    app = app_factory()
    session = await create(app, tmp_path)
    await _grant_external_agent(app, 'fixture', 'full')

    # Plant a queued item missing queueOrigin (simulating legacy/corrupted queue entry).
    enqueue(app, session, {'text': 'permission-options'}, 'queued-missing-origin', 'ui')
    session['_queuedMessageInputs']['queued-missing-origin'].pop('queueOrigin', None)
    await external_queue.drain(app, session['id'])
    await until(lambda: len(session['approvals']) == 1)
    card = session['approvals'][-1]
    assert card['status'] == 'pending'
    assert session['messages'][-1]['inputOrigin'] == 'unknown'
    await app.dispatch('approval.respond', choice(session, card, 'deny-this'))
    await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_failed_save_server_config_still_leaves_standing_grant_durably_revoked(
        app_factory, tmp_path, monkeypatch):
    from amplifier_web import external_agent_settings

    app = app_factory()
    base = peer(tmp_path)
    await app.dispatch('externalAgents.save', {'agent': base})
    await _grant_external_agent(app, 'fixture', 'full')

    detail = (await app.dispatch('externalAgents.get', {'id': 'fixture'}))['result']

    def fail_write(*_args, **_kwargs):
        raise OSError('synthetic config write failure')

    monkeypatch.setattr(external_agent_settings, 'save_server_config', fail_write)
    with pytest.raises(AppError, match='could not save'):
        await app.dispatch('externalAgents.remove', {
            'id': 'fixture', 'expectedRevision': detail['revision'],
        })
    # Even though server.yaml failed to write, the standing grant was already durably revoked.
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', (external_agent_key('fixture'),)).fetchone() is None
    status = (await app.dispatch('access.get', {'scope': 'externalAgent', 'externalAgentId': 'fixture'}))['result']
    assert status['mode'] == 'ask' and status['externalAgentStatus'] == 'default'


def test_cli_access_external_agent_argument_parsing(monkeypatch):
    import sys
    from amplifier_web import cli

    monkeypatch.setattr(sys, 'argv', [
        'amplifier-unified', 'access', 'full', '--scope', 'externalAgent', '--external-agent', 'spader', '--json',
    ])
    parsed = cli._parse()
    assert parsed.command == 'access' and parsed.mode == 'full'
    assert parsed.scope == 'externalAgent' and parsed.external_agent == 'spader' and parsed.json is True

    for bad_argv in [
        ['amplifier-unified', 'access', 'full', '--scope', 'externalAgent'],
        ['amplifier-unified', 'access', 'full', '--scope', 'externalAgent', '--external-agent', 'spader', '--session', 's1'],
        ['amplifier-unified', 'access', 'ask', '--scope', 'externalAgent', '--external-agent', 'spader'],
        ['amplifier-unified', 'access', 'full', '--scope', 'app', '--external-agent', 'spader'],
    ]:
        monkeypatch.setattr(sys, 'argv', bad_argv)
        with pytest.raises(SystemExit) as exc_info:
            cli._parse()
        assert exc_info.value.code == 2

