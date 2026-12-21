"""Saved external choices use the existing host config, authority and chat owners."""
import copy
import json

import pytest

from amplifier_web import external_agent_settings
from amplifier_web.deployment import config_path, load_server_config, save_server_config
from amplifier_web.errors import AppError
from test_acp_participant import operations, peer
from test_automatic_history import app_factory
from test_live_clients import command, snapshot
from test_configuration_authority import app, agent
from test_external_conversation import send, until


async def save(service, row, **kwargs):
    return (await service.dispatch('externalAgents.save', {'agent': row, **kwargs}))['result']


async def detail(service, identity):
    return (await service.dispatch('externalAgents.get', {'id': identity}))['result']


async def test_saved_choice_is_live_private_persistent_and_replayable(app_factory, tmp_path):
    service = app_factory()
    service.server_config = load_server_config(service.data_dir)
    # A newer unrelated file change must survive editing the connection.
    saved = load_server_config(service.data_dir)
    saved['futureExtension'] = {'keep': True}
    saved['runtime']['idle_timeout_hours'] = 5
    save_server_config(service.data_dir, saved)
    row = peer(tmp_path)
    row.pop('id')
    row.update(sessionCwd=service.default_workspace, includeChatWorkspace=True)
    args = {'agent': row}
    receipt = await service.dispatch('externalAgents.save', args, command_id='add-external')
    result = receipt['result']
    identity = result['savedId']
    assert result['agents'] == [{'id': identity, 'label': row['label'], 'revision': result['agents'][0]['revision']}]
    assert (await service.dispatch('externalAgents.save', args, command_id='add-external'))['duplicate']
    assert len(load_server_config(service.data_dir)['externalAgents']) == 1
    assert load_server_config(service.data_dir)['futureExtension'] == {'keep': True}
    assert load_server_config(service.data_dir)['runtime'] == saved['runtime']
    assert config_path(service.data_dir).stat().st_mode & 0o777 == 0o600
    inspected = await detail(service, identity)
    assert inspected['agent'] == {'id': identity, **row}
    read_receipt = await service.dispatch('externalAgents.get', {'id': identity}, command_id='private-read')
    assert 'state' not in read_receipt
    assert service.db.execute('SELECT 1 FROM commands WHERE id=?', ('private-read',)).fetchone() is None
    public = json.dumps([receipt, (await service.dispatch('externalAgents.list'))['result'], service.browser_state()])
    assert row['command'] not in public and row['args'][0] not in public
    stored_receipt = service.db.execute('SELECT receipt FROM commands WHERE id=?', ('add-external',)).fetchone()[0]
    assert row['args'][0] not in stored_receipt
    created = await service.dispatch('session.create', {'workspace': service.default_workspace, 'externalAgentId': identity})
    session = service._session(created['sessionId'])
    await send(service, session, 'first', 'settings-first')
    remote = session['externalAgent']['sessionId']
    await service.close()
    reopened = app_factory()
    reopened.server_config = load_server_config(reopened.data_dir)
    restored = reopened._session(session['id'])
    await send(reopened, restored, 'second', 'settings-second')
    assert restored['externalAgent']['sessionId'] == remote
    assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt', 'resume', 'prompt']


async def test_stale_editor_cannot_overwrite_or_remove_newer_entry(app_factory, tmp_path):
    service = app_factory()
    await save(service, peer(tmp_path))
    first = await detail(service, 'fixture')
    await save(service, {**first['agent'], 'label': 'Renamed'}, expectedRevision=first['revision'])
    for action, args in [
        ('externalAgents.save', {'agent': first['agent'], 'expectedRevision': first['revision']}),
        ('externalAgents.remove', {'id': 'fixture', 'expectedRevision': first['revision']}),
    ]:
        with pytest.raises(AppError, match='changed') as error:
            await service.dispatch(action, args)
        assert error.value.status == 409
    assert (await detail(service, 'fixture'))['agent']['label'] == 'Renamed'


@pytest.mark.parametrize('patch', [{'command': 'relative-command'}, {'cwd': 'relative-folder'},
                                  {'sessionCwd': 'relative-folder'}, {'includeChatWorkspace': True},
                                  {'label': '   '}, {'args': [1]}])
async def test_invalid_launch_does_not_save_or_start(app_factory, tmp_path, patch):
    service = app_factory()
    before = load_server_config(service.data_dir)
    with pytest.raises(AppError):
        await save(service, {**peer(tmp_path), **patch})
    assert load_server_config(service.data_dir) == before
    assert not (tmp_path / 'peer').exists() and not service.runtime.started


async def test_failed_private_write_keeps_live_selection_and_saved_config(app_factory, tmp_path, monkeypatch):
    service = app_factory()
    await save(service, peer(tmp_path))
    current = await detail(service, 'fixture')
    before = config_path(service.data_dir).read_bytes()
    live = copy.deepcopy(service.server_config)

    def fail(*_args, **_kwargs):
        raise OSError('fixture write failure')

    monkeypatch.setattr(external_agent_settings, 'save_server_config', fail)
    with pytest.raises(AppError, match='could not save'):
        await save(service, {**current['agent'], 'label': 'Not saved'}, expectedRevision=current['revision'])
    assert service.server_config == live and config_path(service.data_dir).read_bytes() == before


async def test_label_edit_preserves_binding_and_launch_edit_never_rebinds(app_factory, tmp_path):
    service = app_factory()
    await save(service, peer(tmp_path))
    created = await service.dispatch('session.create', {'workspace': service.default_workspace, 'externalAgentId': 'fixture'})
    session = service._session(created['sessionId'])
    await send(service, session, 'first', 'label-first')
    binding = copy.deepcopy(session['_externalAgentSource'])
    remote = session['externalAgent']['sessionId']
    first = await detail(service, 'fixture')
    await save(service, {**first['agent'], 'label': 'New display name'}, expectedRevision=first['revision'])
    await send(service, session, 'second', 'label-second')
    latest = await detail(service, 'fixture')
    await save(service, {**latest['agent'], 'args': latest['agent']['args'] + ['--no-resume']}, expectedRevision=latest['revision'])
    with pytest.raises(AppError, match='endpoint changed'):
        await service.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'must not send'}, command_id='changed-launch')
    assert session['_externalAgentSource'] == binding and session['externalAgent']['sessionId'] == remote
    assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == ['first', 'second']


async def test_removal_keeps_active_turn_and_history_then_prevents_later_send(app_factory, tmp_path):
    service = app_factory()
    await save(service, peer(tmp_path))
    created = await service.dispatch('session.create', {'workspace': service.default_workspace, 'externalAgentId': 'fixture'})
    session = service._session(created['sessionId'])
    await service.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'wait-for-stop'}, command_id='remove-running')
    await until(lambda: bool(session.get('streaming')))
    remote = session['externalAgent']['sessionId']
    current = await detail(service, 'fixture')
    receipt = await service.dispatch('externalAgents.remove', {'id': 'fixture', 'expectedRevision': current['revision']}, command_id='remove-choice')
    assert receipt['result'] == {'agents': []}
    assert session['id'] in service.external_conversations.turns and session['status'] == 'working'
    await service.dispatch('conversation.stop', {'sessionId': session['id']})
    await until(lambda: session['id'] not in service.external_conversations.turns)
    messages = copy.deepcopy(session['messages'])
    with pytest.raises(AppError, match='not configured'):
        await service.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'later'}, command_id='removed-later')
    assert session['messages'] == messages and session['externalAgent']['sessionId'] == remote
    assert service._session(session['id']) is session


async def test_private_get_and_writes_use_existing_full_authority(app, tmp_path):
    source = app.state['sessions'][0]
    await save(app, peer(tmp_path))
    assert (await agent(app, source, 'externalAgents.list', {}, 'list-choice'))['accepted']
    with pytest.raises(AppError, match='Configuration authority is required'):
        await agent(app, source, 'externalAgents.get', {'id': 'fixture'}, 'private-no-authority')
    access = (await app.dispatch('access.get', {'sessionId': source['id']}))['result']
    await app.dispatch('access.set', {'sessionId': source['id'], 'scope': 'session', 'mode': 'full', 'expectedRevision': access['revision']})
    current = (await agent(app, source, 'externalAgents.get', {'id': 'fixture'}, 'private-full'))['result']
    result = await agent(app, source, 'externalAgents.save', {'agent': {**current['agent'], 'label': 'Full saved'}, 'expectedRevision': current['revision']}, 'full-save')
    assert result['accepted'] and result['result']['agents'][0]['label'] == 'Full saved'
    assert not source['approvals']


async def test_private_new_chat_draft_carries_external_choice_without_native_configuration(app_factory, tmp_path):
    service = app_factory()
    service.clients.attach('web', kind='web')
    await save(service, peer(tmp_path))
    setup = {'title': 'External draft', 'workspace': service.default_workspace,
             'externalAgentId': 'fixture', 'location': {'kind': 'workspace'}}
    await command(service, 'web', 'session.draft')
    await command(service, 'web', 'view.update', {'patch': {'newSessionDraft': setup, 'draft': 'Later'}})
    assert snapshot(service, 'web')['view']['newSessionDraft'] == setup
    assert not service.state['sessions'] and not (tmp_path / 'peer').exists()
    created = await command(service, 'web', 'session.create', {**setup, 'fromDraft': True})
    session = service._session(created['sessionId'])
    assert session['externalAgent']['id'] == 'fixture' and session['bundle'] is None
    assert not {'runtimeSessionId', 'nativeProject', 'nativeIdentity', 'selection'} & session.keys()
    assert not service.runtime.started and not (tmp_path / 'peer').exists()


@pytest.mark.parametrize('location', ['managed', 'workspace'])
async def test_external_creation_never_allocates_a_new_folder(app_factory, tmp_path, location):
    service = app_factory()
    await save(service, peer(tmp_path))
    path = tmp_path / 'must-not-create'
    args = {'externalAgentId': 'fixture', 'location': {'kind': location}}
    if location == 'workspace':
        args['workspace'] = str(path)
    with pytest.raises(AppError, match='existing workspace'):
        await service.dispatch('session.create', args)
    assert not path.exists() and not service.state['sessions']


async def test_add_recovers_saved_config_after_command_receipt_failure(app_factory, tmp_path, monkeypatch):
    service = app_factory()
    row = peer(tmp_path)
    row.pop('id')
    args = {'agent': row}
    writes = []
    original_save = external_agent_settings.save_server_config

    def record_save(*values, **kwargs):
        result = original_save(*values, **kwargs)
        writes.append(copy.deepcopy(result['externalAgents']))
        return result

    def fail_receipt():
        raise RuntimeError('injected post-config receipt failure')

    monkeypatch.setattr(external_agent_settings, 'save_server_config', record_save)
    monkeypatch.setattr(service.shell, 'stage_action_receipt', fail_receipt)
    with pytest.raises(RuntimeError, match='post-config receipt failure'):
        await service.dispatch('externalAgents.save', args, command_id='recover-external-add')
    published = load_server_config(service.data_dir)['externalAgents']
    assert len(published) == 1 and len(writes) == 1
    assert service.db.execute('SELECT 1 FROM commands WHERE id=?', ('recover-external-add',)).fetchone() is None
    await service.close()
    reopened = app_factory()
    with pytest.raises(AppError, match='changed') as conflict:
        await reopened.dispatch('externalAgents.save', {'agent': {**row, 'label': 'Different'}},
                                command_id='recover-external-add')
    assert conflict.value.status == 409
    receipt = await reopened.dispatch('externalAgents.save', args, command_id='recover-external-add')
    assert receipt['accepted'] and receipt['result']['recovered']
    assert receipt['result']['savedId'] == published[0]['id']
    assert load_server_config(reopened.data_dir)['externalAgents'] == published
    assert reopened.server_config['externalAgents'] == published and len(writes) == 1
    assert (await reopened.dispatch('externalAgents.save', args, command_id='recover-external-add'))['duplicate']
    assert reopened.db.execute('SELECT 1 FROM commands WHERE id=?', ('recover-external-add',)).fetchone()
    assert not (tmp_path / 'peer').exists() and not reopened.runtime.started


async def test_external_settings_page_is_discoverable_and_opens_on_its_browser(app_factory):
    from amplifier_web.settings_navigation import settings_state

    service = app_factory()
    service.clients.attach('web', kind='web')
    pages = settings_state(service.state)['pages']
    assert {'id': 'external-agents', 'title': 'External agents'} in pages
    receipt = await command(service, 'web', 'settings.open',
                            {'page': 'external-agents', 'surface': 'dialog'})
    assert receipt['accepted']
    assert receipt['result']['page'] == 'external-agents'
    browser = snapshot(service, 'web')
    assert browser['view']['panel'] == 'settings'
    assert browser['view']['settingsExpanded'] == ['external-agents']
    assert not service.runtime.started and not load_server_config(service.data_dir).get('externalAgents')


async def test_legacy_server_yaml_outbox_keys_are_ignored_on_load_and_omitted_on_save(app_factory, tmp_path):
    from amplifier_web.acp_participant import endpoint

    service = app_factory()
    legacy_row = {
        **peer(tmp_path),
        'externalOutputs': True,
        'externalQuestions': True,
        'externalReturns': True,
        'externalOutbox': True,
        'outbox': {
            'enabled': True,
            'url': 'http://127.0.0.1:47821',
            'tokenFile': '/private/secrets/outbox-token',
            'pollIntervalSeconds': 15,
        },
        'futureKey': {'keep': True},
    }
    config = load_server_config(service.data_dir)
    config['externalAgents'] = [legacy_row]
    save_server_config(service.data_dir, config)

    # Loading a legacy server.yaml with retired externalOutbox/outbox keys succeeds cleanly.
    loaded = load_server_config(service.data_dir)
    service.server_config = loaded
    resolved = endpoint(loaded, 'fixture')
    assert 'externalOutbox' not in resolved and 'outbox' not in resolved
    assert (resolved['externalOutputs'] is True and resolved['externalQuestions'] is True
            and resolved['externalReturns'] is True)

    listed = (await service.dispatch('externalAgents.list'))['result']
    assert len(listed['agents']) == 1 and listed['agents'][0]['id'] == 'fixture'
    inspected = await detail(service, 'fixture')
    assert 'externalOutbox' not in inspected['agent'] and 'outbox' not in inspected['agent']
    assert (inspected['agent']['externalOutputs'] is True and inspected['agent']['externalQuestions'] is True
            and inspected['agent']['externalReturns'] is True)
    assert '/private/secrets/outbox-token' not in json.dumps(service.browser_state())

    # Existing chats work cleanly and saving omits the retired keys while preserving unknown extensions.
    created = await service.dispatch('session.create', {
        'externalAgentId': 'fixture', 'workspace': service.default_workspace})
    session = service._session(created['sessionId'])
    service.external_conversations.selected(session)

    await save(service, {**inspected['agent'], 'label': 'Migrated Peer'}, expectedRevision=inspected['revision'])
    persisted = load_server_config(service.data_dir)['externalAgents'][0]
    assert 'externalOutbox' not in persisted and 'outbox' not in persisted
    assert persisted['label'] == 'Migrated Peer'
    assert (persisted['externalOutputs'] is True and persisted['externalQuestions'] is True
            and persisted['externalReturns'] is True)
    assert persisted['futureKey'] == {'keep': True}


async def test_external_canvas_setting_validation_normalization_and_edit_preservation(app_factory, tmp_path):
    from amplifier_web.acp_participant import endpoint
    from amplifier_web.external_conversation import source_identity

    service = app_factory()
    base = peer(tmp_path)

    # Omitted externalCanvas and explicit True normalize to the same dict and fingerprint.
    omitted_ep = endpoint({'externalAgents': [base]}, 'fixture')
    true_ep = endpoint({'externalAgents': [{**base, 'externalCanvas': True}]}, 'fixture')
    assert 'externalCanvas' not in omitted_ep and 'externalCanvas' not in true_ep
    assert source_identity(omitted_ep) == source_identity(true_ep)

    # Reject non-boolean externalCanvas and invalid combinations with experience tools.
    for invalid in (
        {'externalCanvas': 'false'},
        {'externalCanvas': False, 'externalOutputs': True},
        {'externalCanvas': False, 'externalQuestions': True},
        {'externalCanvas': False, 'externalReturns': True},
    ):
        with pytest.raises(AppError):
            await save(service, {**base, **invalid})

    # Save with externalCanvas: False and create a chat.
    await save(service, {**base, 'externalCanvas': False})
    inspected = await detail(service, 'fixture')
    assert inspected['agent']['externalCanvas'] is False
    created = await service.dispatch(
        'session.create',
        {'workspace': service.default_workspace, 'externalAgentId': 'fixture'},
    )
    session = service._session(created['sessionId'])

    # A Settings edit payload that omits externalCanvas (e.g., rename from an older UI)
    # must preserve externalCanvas: False and keep the existing chat binding valid.
    edit_without_key = {k: v for k, v in inspected['agent'].items() if k != 'externalCanvas'}
    edit_without_key['label'] = 'Renamed Remote Peer'
    await save(service, edit_without_key, expectedRevision=inspected['revision'])
    after_rename = await detail(service, 'fixture')
    assert after_rename['agent']['label'] == 'Renamed Remote Peer'
    assert after_rename['agent']['externalCanvas'] is False
    service.external_conversations.selected(session)

    # Enabling externalOutputs while omitting externalCanvas on an externalCanvas: False row fails loudly.
    with pytest.raises(AppError, match='externalCanvas'):
        await save(
            service,
            {**{k: v for k, v in after_rename['agent'].items() if k != 'externalCanvas'}, 'externalOutputs': True},
            expectedRevision=after_rename['revision'],
        )

    # Explicitly setting externalCanvas: True clears False while keeping the existing chat binding valid.
    await save(service, {**after_rename['agent'], 'externalCanvas': True}, expectedRevision=after_rename['revision'])
    after_enable = await detail(service, 'fixture')
    assert 'externalCanvas' not in after_enable['agent']
    service.external_conversations.selected(session)

    # Toggling experience capabilities and adding/updating instanceId preserve the saved binding.
    await save(
        service,
        {
            **after_enable['agent'],
            'externalOutputs': True,
            'externalQuestions': True,
            'externalReturns': True,
            'instanceId': 'instance-alpha',
        },
        expectedRevision=after_enable['revision'],
    )
    after_caps = await detail(service, 'fixture')
    service.external_conversations.selected(session)

    # Changing execution identity (args, command, cwd, sessionCwd) still invalidates the binding with 409.
    for key, value in (
        ('args', [*after_caps['agent']['args'], '--changed']),
        ('command', '/bin/echo'),
        ('cwd', str(tmp_path)),
        ('sessionCwd', str(tmp_path)),
    ):
        candidate = endpoint({'externalAgents': [{**after_caps['agent'], key: value}]}, 'fixture')
        assert source_identity(candidate) != source_identity(endpoint({'externalAgents': [after_caps['agent']]}, 'fixture'))

    await save(
        service,
        {**after_caps['agent'], 'args': [*after_caps['agent']['args'], '--changed']},
        expectedRevision=after_caps['revision'],
    )
    with pytest.raises(AppError, match='endpoint changed') as changed:
        service.external_conversations.selected(session)
    assert changed.value.status == 409


async def test_legacy_persisted_fingerprints_survive_upgrade_for_direct_and_shared_chats(app_factory, tmp_path):
    import hashlib
    from amplifier_web.acp_participant import endpoint
    from amplifier_web.message_queue import _check_source, _source

    def legacy_fingerprint(ep):
        source = {k: v for k, v in ep.items() if k not in {'label', 'includeChatWorkspace'}}
        return hashlib.sha256(json.dumps(source, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    service = app_factory()
    base = peer(tmp_path)
    variants = [
        {**base, 'id': 'v-instance', 'instanceId': 'inst-legacy-1'},
        {**base, 'id': 'v-canvas-off', 'externalCanvas': False},
        {**base, 'id': 'v-caps-on', 'externalOutputs': True, 'externalQuestions': True, 'externalReturns': True, 'instanceId': 'inst-legacy-2'},
        {**base, 'id': 'v-caps-false', 'externalOutputs': False, 'externalQuestions': False, 'externalReturns': False},
    ]
    for row in variants:
        await save(service, row)

    # Create chats, then overwrite saved fingerprints with the legacy pre-upgrade hashes
    # (as persisted by earlier releases before capability flags / instanceId were excluded).
    for row in variants:
        ep = endpoint(service.server_config, row['id'])
        legacy_fp = legacy_fingerprint(ep)
        created = await service.dispatch(
            'session.create',
            {'workspace': service.default_workspace, 'externalAgentId': row['id']},
        )
        session = service._session(created['sessionId'])
        session['_externalAgentSource']['fingerprint'] = legacy_fp
        captured = {'queueSource': _source(session), 'queueEndpoint': dict(session['_externalAgentSource'])}

        # selected() succeeds without mutating the stored fingerprint so queued inputs remain valid.
        service.external_conversations.selected(session)
        assert session['_externalAgentSource']['fingerprint'] == legacy_fp
        _check_source(session, captured)

        # Execution-identity changes still reject legacy bindings with 409.
        target_row = next(r for r in service.server_config['externalAgents'] if r['id'] == row['id'])
        saved_args = list(target_row['args'])
        target_row['args'] = [*saved_args, '--different-binary-arg']
        try:
            with pytest.raises(AppError, match='endpoint changed') as exc:
                service.external_conversations.selected(session)
            assert exc.value.status == 409
        finally:
            target_row['args'] = saved_args

    # Shared rooms with legacy participant fingerprints also survive upgrade intact.
    shared_created = await service.dispatch(
        'session.create',
        {'workspace': service.default_workspace, 'externalAgentIds': ['v-instance', 'v-caps-on']},
    )
    shared_session = service._session(shared_created['sessionId'])
    for aid in ('v-instance', 'v-caps-on'):
        ep = endpoint(service.server_config, aid)
        shared_session['_externalAgentSource']['participants'][aid]['fingerprint'] = legacy_fingerprint(ep)
    for aid in ('v-instance', 'v-caps-on'):
        service.external_conversations.selected(shared_session, aid)
