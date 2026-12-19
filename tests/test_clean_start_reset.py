"""A clean start clears named owners without changing chats or replaying uncertainty."""
import copy
import hashlib
import json
import os
import tarfile
from pathlib import Path

import pytest
import yaml

from amplifier_web import clean_start_reset as reset
from amplifier_web.auth import control_token, session_secret
from amplifier_web.management import Management
from amplifier_web.preferences import SettingsStore
from amplifier_web.reset_retention import Retention
from amplifier_web.service import AppService
from amplifier_web.setup import SetupManager
from test_service import Runtime

pytestmark = pytest.mark.skipif(os.name == 'nt', reason='POSIX fixture paths; real native combined cases live in test_windows_clean_start_reset.py')
SOURCE = {'clientId': 'one', 'origin': 'ui', 'callerSessionId': None}


@pytest.fixture
async def app(tmp_path, monkeypatch):
    account = tmp_path / 'account'
    account.mkdir(mode=0o700)
    monkeypatch.setenv('HOME', str(account))
    monkeypatch.setenv('USERPROFILE', str(account))
    shared = account / '.amplifier'
    shared.mkdir(mode=0o700)
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared))
    from amplifier_web.host import config
    monkeypatch.setattr(config, '_KEY_FILE_VALUES', {})
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    service.management = Management(service)
    service.management.settings = SettingsStore(service.data_dir, shared_home=shared)
    service.clients.attach('one')
    service.clients.attach('two')
    yield service
    await service.close()


async def preview(app, *, consent=True, source=SOURCE):
    await app.management.perform('maintenance.reset', {'parts': ['cleanStart'], 'sharedHome': consent}, source=source)
    return copy.deepcopy(app.state['maintenance']['resetPreview'])


async def apply(app, shown, *, source=SOURCE):
    return await app.management.perform('maintenance.reset', {'parts': ['cleanStart'], 'sharedHome': shown['sharedHome'],
        'apply': True, 'confirmation': 'RESET', 'operationId': shown['operationId'],
        'confirmationToken': shown['confirmationToken']}, command_id='clean-start', source=source)


def private(path, content):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    path.chmod(0o600)


def setup_values(app, monkeypatch):
    store = app.management.settings
    settings = {'config': {'providers': [{'id': 'openai', 'module': 'provider-openai',
        'config': {'api_key': '${RESET_TEST_KEY}'}}], 'keep': {'unchanged': True}},
        'decision_models': {'connections': {}}, 'image_generation': {'mode': 'provider'},
        'module_sources': {'keep-source': 'unchanged'}, 'unknownSetting': {'keep': True}}
    private(store.shared_home / 'settings.yaml', yaml.safe_dump(settings))
    private(store.shared_home / 'keys.env', 'RESET_TEST_KEY=private-api-value\nEXPLICIT_TEST_KEY=saved-other-value\n')
    monkeypatch.delenv('RESET_TEST_KEY', raising=False)
    monkeypatch.setenv('EXPLICIT_TEST_KEY', 'explicit-external-override')
    from amplifier_web.host.config import _load_keys
    _load_keys(store.shared_home / 'keys.env')
    app.management.notifications.save({'enabled': True, 'topic': 'private-topic', 'token': 'private-delivery-secret'})
    app.state['settings'].update(updates={'autoCheck': False}, workspace='keep-workspace')
    return settings


async def test_preview_has_explicit_cross_app_scope_and_no_effect(app, monkeypatch):
    setup_values(app, monkeypatch)
    before = reset._snapshot(app.management)
    shown = await preview(app, consent=False)
    assert shown['allowed'] is False and shown['requiresSharedHomeConsent'] is True
    assert 'confirmationToken' not in shown
    assert shown['sharedScope']['path'] == str(app.management.settings.shared_home)
    assert 'other Amplifier apps' in shown['sharedScope']['detail']
    assert reset._snapshot(app.management) == before
    assert not (app.data_dir / 'reset-recovery').exists()
    assert 'private-api-value' not in json.dumps(app.state['maintenance'])


async def test_full_reset_keeps_chats_identity_unknown_settings_and_external_keys(app, monkeypatch):
    settings = setup_values(app, monkeypatch)
    await app.dispatch('session.create', {})
    session = app._session()
    session.update(status='stopped', stopRequested=True, inputQueue=[{'text': 'held'}])
    app._save_changes(sessions={session['id']}, globals={'settings'})
    sessions = copy.deepcopy(app.state['sessions'])
    workspace = app.state['settings']['workspace']
    identity = (control_token(app.data_dir), session_secret(app.data_dir))
    private(app.data_dir / 'config' / 'server.yaml', 'unchanged-tls-and-service')
    private(app.data_dir / 'sessions' / session['id'] / 'configuration.json', '{"model":"retained"}')
    shown = await preview(app)
    assert await apply(app, shown) is True
    assert app.state['sessions'] == sessions
    assert identity == (control_token(app.data_dir), session_secret(app.data_dir))
    after = app.management.settings.read(app.data_dir)
    assert 'providers' not in after['config']
    assert after['config']['keep'] == settings['config']['keep']
    assert after['module_sources'] == settings['module_sources']
    assert after['unknownSetting'] == settings['unknownSetting']
    assert 'decision_models' not in after and 'image_generation' not in after
    assert (app.management.settings.shared_home / 'keys.env').read_bytes() == b''
    assert 'RESET_TEST_KEY' not in os.environ
    assert os.environ['EXPLICIT_TEST_KEY'] == 'explicit-external-override'
    assert app.management.notifications.read()['token'] == ''
    assert app.management.notifications.read()['topic'] == ''
    assert not app.management.notifications.read()['enabled']
    assert app.state['settings']['updates'] == {'autoCheck': False}
    assert app.state['settings']['workspace'] == workspace
    assert (app.data_dir / 'config' / 'server.yaml').read_text() == 'unchanged-tls-and-service'
    assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one')['phase'] == 'ready'
    with tarfile.open(app.data_dir / 'backups' / shown['operationId'] / 'private-state.tar.gz') as archive:
        assert archive.getnames() == ['clean-start.json']
        content = archive.extractfile('clean-start.json').read()
        assert b'private-api-value' not in content and b'private-delivery-secret' not in content
        assert json.loads(content)['credentialPreimagesRetained'] is False
    ledger = (app.data_dir / 'reset-recovery' / 'state.json').read_text()
    assert shown['confirmationToken'] not in ledger and 'private-api-value' not in ledger


async def test_start_fresh_removes_settings_backups_and_retains_no_preimages(app, monkeypatch):
    setup_values(app, monkeypatch)
    shared = app.management.settings.shared_home
    workspace = Path(app.state['settings']['workspace'])
    # Rotate multiple global settings writes so .bak.1..bak.3 exist with prior provider config.
    for rev in (1, 2, 3):
        app.management.settings.update(
            workspace, 'global',
            lambda value, r=rev: value.setdefault('revision_marker', {}) .update({'step': r}),
        )
    assert (shared / 'settings.yaml.bak.1').is_file()
    assert (shared / 'settings.yaml.bak.2').is_file()
    assert (shared / 'settings.yaml.bak.3').is_file()
    orphan_stage = shared / '.settings.yaml.bak.1-orphaned'
    private(orphan_stage, 'orphaned staging payload\n')
    manual_backup = shared / 'settings.yaml.bak.manual'
    private(manual_backup, 'user-maintained backup\n')

    shown = await preview(app)
    assert await apply(app, shown) is True
    for name in ('settings.yaml.bak.1', 'settings.yaml.bak.2', 'settings.yaml.bak.3', '.settings.yaml.bak.1-orphaned'):
        assert not (shared / name).exists()
    # User-maintained backups outside Unified's 3 managed slots must be preserved.
    assert manual_backup.is_file()
    assert manual_backup.read_text() == 'user-maintained backup\n'
    after = app.management.settings.read(app.data_dir)
    assert 'providers' not in after.get('config', {})
    with tarfile.open(app.data_dir / 'backups' / shown['operationId'] / 'private-state.tar.gz') as archive:
        content = json.loads(archive.extractfile('clean-start.json').read())
        assert content['credentialPreimagesRetained'] is False


@pytest.mark.parametrize('workspace_override,release_default', [
    (False, None), (True, None), (False, 'amplifier-development')])
async def test_reset_clears_durable_global_voice_and_bundle_defaults(app, workspace_override, release_default):
    store = app.management.settings
    workspace = Path(app.state['settings']['workspace'])
    retained = {'voice': {'extension': {'keep': True}},
        'bundle': {'added': {'custom': 'retained-source'}, 'app': ['retained-behavior']},
        'module_sources': {'custom': 'retained-source'}, 'policies': {'keep': True}}
    if release_default:
        retained['bundle']['releaseDefault'] = release_default
    store.update(workspace, 'global', lambda value: value.update(copy.deepcopy(retained)))
    await app.dispatch('settings.update', {'patch': {
        'preferredVoice': 'gpt-realtime-2.1', 'fallbackVoice': '',
        'voiceName': 'sage', 'fallbackVoiceName': '', 'voiceInterruptions': False,
        'bundle': 'foundation'}})
    await app.dispatch('bundle.default', {'scope': 'shared', 'bundle': 'amplifier-dev'})
    configured = store.read(workspace)
    assert configured['voice']['preferred_model'] == 'gpt-realtime-2.1'
    assert configured['voice']['fallback_model'] == ''
    assert configured['bundle']['active'] == 'amplifier-dev'
    expected = {'preferredVoice': 'gpt-live-1', 'fallbackVoice': 'gpt-realtime-2.1',
        'voiceName': 'marin', 'fallbackVoiceName': '', 'voiceInterruptions': True,
        'bundle': 'work-amp-dev' if release_default else 'work'}
    scoped_files = {}
    if workspace_override:
        store.update(workspace, 'project', lambda value: value.update(
            voice={'preferred_model': 'gpt-live-1', 'extension': 'project'},
            bundle={'active': 'foundation'}, policies={'project': True}))
        store.update(workspace, 'local', lambda value: value.update(
            voice={'preferred_model': 'gpt-realtime-2.1', 'fallback_model': 'gpt-live-1',
                   'voice': 'sage', 'fallback_voice': 'willow', 'interruptions': False}))
        await app.dispatch('bundle.default', {'scope': 'workspace', 'bundle': 'anchors'})
        scoped_files = {store.path(workspace, scope): store.path(workspace, scope).read_bytes()
                        for scope in ('project', 'local')}
        expected = {'preferredVoice': 'gpt-realtime-2.1', 'fallbackVoice': 'gpt-live-1',
            'voiceName': 'sage', 'fallbackVoiceName': 'willow', 'voiceInterruptions': False,
            'bundle': 'anchors'}
    shown = await preview(app)
    assert await apply(app, shown) is True
    assert store.read(workspace) == retained
    assert all(path.read_bytes() == content for path, content in scoped_files.items())
    persisted = json.loads(app.db.execute(
        "SELECT value FROM state_records WHERE kind='global' AND id='settings'").fetchone()[0])['value']
    assert {key: persisted[key] for key in expected} == expected
    app._refresh_shared_preferences()
    refreshed = app.get_state()['settings']
    assert {key: refreshed[key] for key in expected} == expected
    await app.close()
    reopened = AppService(app.data_dir, Runtime(), workspace=workspace)
    try:
        reloaded = reopened.get_state()['settings']
        assert {key: reloaded[key] for key in expected} == expected
        await reopened.dispatch('session.create', {'workspace': str(workspace)})
        assert reopened._session()['bundle'] == expected['bundle']
        assert store.read(workspace) == retained
        assert all(path.read_bytes() == content for path, content in scoped_files.items())
    finally:
        await reopened.close()


@pytest.mark.parametrize('after_commit', [False, True])
async def test_reset_shared_preference_projection_tracks_sqlite_commit(app, monkeypatch, after_commit):
    await app.dispatch('settings.update', {'patch': {
        'preferredVoice': 'gpt-realtime-2.1', 'voiceName': 'sage', 'voiceInterruptions': False}})
    await app.dispatch('bundle.default', {'scope': 'shared', 'bundle': 'foundation'})
    before = {key: copy.deepcopy(app.state[key]) for key in ('settings', 'bundleDefaults')}
    shown = await preview(app)
    publish = app._publish_changes

    def fail(*args, **kwargs):
        if (app.state.get('maintenance', {}).get('scope') == 'cleanStart'
                and app.state['maintenance']['phase'] == 'ready'):
            if after_commit:
                publish(*args, **kwargs)
            raise OSError('synthetic SQLite publication failure')
        return publish(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(app, '_publish_changes', fail)
        if after_commit:
            assert await apply(app, shown) is True
        else:
            with pytest.raises(ValueError, match='saved outcome'):
                await apply(app, shown)
    outcome = reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one')
    assert outcome['phase'] == ('ready' if after_commit else 'unknown')
    if not after_commit:
        assert {key: app.state[key] for key in before} == before
        assert app._shared_preferences_stamp is None
        with pytest.raises(reset.CleanStartUnchanged, match='unverified'):
            await apply(app, await preview(app))
    settings = app.get_state()['settings']
    assert settings['preferredVoice'] == 'gpt-live-1'
    assert settings['voiceName'] == 'marin' and settings['voiceInterruptions'] is True
    assert settings['bundle'] == 'work'
    assert app.state['bundleDefaults']['shared'] is None


@pytest.mark.parametrize('change', ['client', 'source', 'shared-consent', 'settings', 'keys', 'identity', 'active'])
async def test_changed_owner_preimage_or_admission_refuses_before_effect(app, monkeypatch, change):
    setup_values(app, monkeypatch)
    shown = await preview(app)
    source = dict(SOURCE)
    if change == 'client':
        source['clientId'] = 'two'
    elif change == 'source':
        source['origin'] = 'agent'
    elif change == 'shared-consent':
        shown['sharedHome'] = False
    elif change in {'settings', 'keys'}:
        path = app.management.settings.shared_home / ('settings.yaml' if change == 'settings' else 'keys.env')
        path.write_bytes(path.read_bytes() + b'\n')
    elif change == 'identity':
        app.data_dir.chmod(0o750)
    else:
        await app.dispatch('session.create', {})
        app._session()['status'] = 'running'
    with pytest.raises(reset.CleanStartUnchanged):
        await apply(app, shown, source=source)
    assert 'RESET_TEST_KEY' in os.environ
    assert app.management.notifications.read()['token'] == 'private-delivery-secret'
    assert not (app.data_dir / 'reset-recovery').exists()


async def test_partial_effect_retains_unknown_and_blocks_new_confirmation(app, monkeypatch):
    setup_values(app, monkeypatch)
    shown = await preview(app)
    original = app.management.notifications.clean_start
    def interrupted(expected):
        original(expected)
        raise OSError('not safe to assume no effect')
    monkeypatch.setattr(app.management.notifications, 'clean_start', interrupted)
    with pytest.raises(ValueError, match='saved outcome'):
        await apply(app, shown)
    assert (app.management.settings.shared_home / 'keys.env').read_bytes() == b''
    assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one')['phase'] == 'unknown'
    next_preview = await preview(app)
    with pytest.raises(reset.CleanStartUnchanged, match='unverified'):
        await apply(app, next_preview)
    assert app.state['maintenance'].get('phase') != 'ready'


async def test_no_new_default_files_or_external_token_traversal(app, tmp_path):
    shared = app.management.settings.shared_home
    external = tmp_path / 'external-provider.json'
    private(external, '{"access_token":"external-token"}')
    token = app.data_dir / 'config' / 'chatgpt-sign-in' / 'own' / ('a' * 32 + '.json')
    private(token, '{"access_token":"local-token"}')
    value = {'config': {'providers': [
        {'id': 'external', 'module': 'provider-openai-chatgpt', 'config': {'token_file_path': str(external)}},
        {'id': 'own', 'module': 'provider-openai-chatgpt', 'config': {'token_file_path': str(token)}}]}}
    private(shared / 'settings.yaml', yaml.safe_dump(value))
    shown = await preview(app)
    assert len(shown['externalCredentialsRetained']) == 1
    await apply(app, shown)
    assert not token.exists()
    assert external.read_text() == '{"access_token":"external-token"}'
    assert not (shared / 'keys.env').exists()


async def test_symlink_credential_refused_without_read_or_write(app, tmp_path):
    target = tmp_path / 'not-owned'
    private(target, 'do-not-touch')
    (app.management.settings.shared_home / 'keys.env').symlink_to(target)
    shown = await preview(app)
    assert not shown['allowed'] and not shown['requiresSharedHomeConsent']
    assert 'confirmationToken' not in shown
    assert target.read_text() == 'do-not-touch'
    assert not (app.data_dir / 'reset-recovery').exists()


async def test_mixed_scopes_and_non_ui_callers_cannot_clean_start(app):
    for parts in (['preferences', 'cleanStart'], ['cleanStart', 'cleanStart']):
        with pytest.raises(reset.CleanStartUnchanged):
            await app.management.perform('maintenance.reset', {'parts': parts}, source=SOURCE)
    with pytest.raises(reset.CleanStartUnchanged):
        await preview(app, source={**SOURCE, 'callerSessionId': 'a-chat'})


async def test_same_command_remains_observational_after_success(app):
    shown = await preview(app)
    await apply(app, shown)
    result = reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one')
    with pytest.raises(reset.CleanStartUnchanged):
        await apply(app, shown)
    assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one') == result


@pytest.mark.parametrize('result', ['retired', 'new-work', 'unknown'])
async def test_idle_worker_retirement_uses_existing_owner_and_rechecks_before_credentials(app, monkeypatch, result):
    setup_values(app, monkeypatch)
    await app.dispatch('session.create', {})
    session = app._session()
    session.update(status='idle', stopRequested=True, inputQueue=[{'text': 'held'}])
    before_chat = copy.deepcopy(session)
    class Warm(Runtime):
        def __init__(self):
            super().__init__()
            self.workers = {session['id']: {'runtimeOwnerId': 'exact-owner'}}
            self.pending = False
            self.retirements = []
        def has_pending_operations(self):
            return self.pending
        async def retire_idle(self, identity, owner, *, guard):
            self.retirements.append((identity, owner))
            # Model the existing RuntimeManager admission lock while it calls
            # its guard; this operation must not diagnose itself as new work.
            self.pending = True
            assert guard() is False
            ledger = json.loads((app.data_dir / 'reset-recovery/state.json').read_text())
            assert ledger['operations'][shown['operationId']]['cleanStartEffect'] == 'none'
            assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one',
                active_operation=app.management.clean_start_active)['phase'] == 'accepted'
            assert 'RESET_TEST_KEY' in os.environ
            self.pending = False
            if result == 'unknown':
                self.pending = True  # The original retirement still awaits its reply.
                return False
            self.workers.clear()
            if result == 'new-work':
                session['status'] = 'running'
            return True
    app.runtime = Warm()
    shown = await preview(app)
    if result == 'retired':
        await apply(app, shown)
        assert 'RESET_TEST_KEY' not in os.environ
        assert session == before_chat
    else:
        with pytest.raises(ValueError, match='active work' if result == 'new-work' else 'saved outcome'):
            await apply(app, shown)
        assert 'RESET_TEST_KEY' in os.environ
        assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one')['phase'] == 'unchanged'
        original = Retention(app.data_dir).load()['operations'][shown['operationId']]
        assert original['state'] == 'unresolved' and original['cleanStartEffect'] == 'none'
        if result == 'unknown':
            refused = await preview(app)
            assert not refused['allowed'] and 'pending runtime' in refused['message']
    assert app.runtime.retirements == [(session['id'], 'exact-owner')]
    assert app.runtime.stopped == [] and app.runtime.sent == []


@pytest.mark.parametrize('change', ['settings', 'new-work'])
async def test_retired_then_changed_before_participant_allows_fresh_reset_after_settlement(app, monkeypatch, change):
    setup_values(app, monkeypatch)
    await app.dispatch('session.create', {})
    session = app._session()
    session.update(status='idle', stopRequested=True, inputQueue=[{'text': 'held'}])
    preserved = copy.deepcopy(session)
    settings = app.management.settings.shared_home / 'settings.yaml'
    keys = app.management.settings.shared_home / 'keys.env'
    credentials = keys.read_bytes()
    notification = app.management.notifications.path.read_bytes()

    class Warm(Runtime):
        def __init__(self):
            super().__init__()
            self.workers = {session['id']: {'runtimeOwnerId': 'original-owner'}}
            self.retirements = []
        async def retire_idle(self, identity, owner, *, guard):
            assert guard() is False
            self.retirements.append((identity, owner))
            self.workers.clear()  # Acknowledged retirement, then a real competing intent.
            if change == 'settings':
                settings.write_bytes(settings.read_bytes() + b'\n# New owner setting\n')
            else:
                session['status'] = 'working'
            return True

    app.runtime = Warm()
    shown = await preview(app)
    with pytest.raises(ValueError):
        await apply(app, shown)
    original = Retention(app.data_dir).load()['operations'][shown['operationId']]
    assert original['state'] == 'unresolved' and original['cleanStartEffect'] == 'none'
    assert keys.read_bytes() == credentials
    assert app.management.notifications.path.read_bytes() == notification
    assert 'RESET_TEST_KEY' in os.environ
    assert session['stopRequested'] and session['inputQueue'] == preserved['inputQueue']
    assert app.runtime.retirements == [(session['id'], 'original-owner')]
    if change == 'new-work':
        assert not (await preview(app))['allowed']
        session['status'] = 'idle'  # The runtime owner settles the competing work.
    fresh = await preview(app)
    assert fresh['allowed'] and fresh['operationId'] != shown['operationId']
    assert await apply(app, fresh) is True
    assert Retention(app.data_dir).load()['operations'][shown['operationId']] == original
    assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one')['phase'] == 'unchanged'
    assert reset.observation(app.data_dir, fresh['operationId'], fresh['confirmationToken'], 'one')['phase'] == 'ready'
    assert session == preserved
    assert app.runtime.sent == [] and app.runtime.stopped == []


@pytest.mark.parametrize('phase', ['started', 'committed'])
async def test_interrupted_participant_journal_still_fences_a_new_reset(app, monkeypatch, phase):
    setup_values(app, monkeypatch)
    interrupted = await preview(app)
    owner = Retention(app.data_dir).acquire()
    try:
        operation = owner.begin('in-app', coverage='cleanStart', operation=interrupted['operationId'],
            receipt={'clientId': 'one', 'tokenHash': hashlib.sha256(interrupted['confirmationToken'].encode()).hexdigest()})
        owner.clean_start_effect(operation, 'started')
        if phase == 'committed':
            owner.clean_start_effect(operation, 'committed')
        original = copy.deepcopy(owner.state['operations'][operation])
    finally:
        owner.close()  # A dead process left no caught-failure/terminal receipt.
    fresh = await preview(app)
    with pytest.raises(reset.CleanStartUnchanged, match='unverified'):
        await apply(app, fresh)
    assert Retention(app.data_dir).load()['operations'][operation] == original
    assert reset.observation(app.data_dir, operation, interrupted['confirmationToken'], 'one')['phase'] == 'unknown'
    assert 'RESET_TEST_KEY' in os.environ


async def test_inactive_tool_credentials_removed_and_active_tools_refused(app):
    from amplifier_web.smart_tools import SmartToolsManager, configuration_key
    app.smart_tools = SmartToolsManager(app)
    await app.smart_tools.configure({'id': 'owned', 'name': 'Owned test', 'transport': 'streamable-http',
        'url': 'https://example.invalid/mcp', 'auth': 'oauth'})
    row = app.smart_tools._server('owned')
    credential = app.smart_tools.root / 'credentials' / (configuration_key(row) + '.json')
    private(credential, '{"tokens":{"access_token":"tool-private-secret"}}')
    app.smart_tools.connections['owned'] = object()
    shown = await preview(app)
    assert not shown['allowed'] and 'Disconnect active tools' in shown['message']
    app.smart_tools.connections.clear()
    shown = await preview(app)
    await apply(app, shown)
    assert app.smart_tools.state['servers'] == []
    assert not credential.exists()
    assert 'tool-private-secret' not in json.dumps(app.state['maintenance'])


async def test_installation_link_reset_keeps_identity_and_past_results_but_revokes_local_access(app):
    links = app.linked_instances
    grant = 'a' * 32
    with links.store.transaction() as state:
        original_identity = state['instanceId']
        state['links'][grant] = {'grantId': grant, 'instanceId': 'b' * 32, 'direction': 'outgoing',
            'scope': 'status', 'origin': 'https://example.invalid', 'revoked': False,
            'credential': 'retire-link-credential', 'fingerprint': 'c' * 64}
        state['commands']['old-offer'] = {'digest': 'd' * 64, 'offer': {'secret': 'retire-offer-secret'}, 'expiresAt': 99}
        state['commands']['old-result'] = {'digest': 'e' * 64, 'result': {'kept': True}}
    shown = await preview(app)
    await apply(app, shown)
    with links.store.transaction() as state:
        assert state['instanceId'] == original_identity
        assert state['links'][grant]['revoked']
        assert 'credential' not in state['links'][grant]
        assert 'secret' not in state['commands']['old-offer']['offer']
        assert state['commands']['old-offer']['resetRevoked'] is True
        assert state['commands']['old-result']['result'] == {'kept': True}
    assert 'retire-link-credential' not in links.store.path.read_text()


async def test_unresolved_peer_join_is_a_refusal_not_revocation(app):
    with app.linked_instances.store.transaction() as state:
        state['commands']['unknown'] = {'digest': 'a' * 64,
            'pending': {'credential': 'must-keep', 'id': 'b' * 32}}
    before = app.linked_instances.store.path.read_bytes()
    shown = await preview(app)
    assert not shown['allowed'] and not shown['requiresSharedHomeConsent']
    assert app.linked_instances.store.path.read_bytes() == before
    assert not (app.data_dir / 'reset-recovery').exists()


def test_snapshot_parent_swap_cannot_read_replacement_credentials(tmp_path, monkeypatch):
    root, outside = tmp_path / 'owned', tmp_path / 'outside'
    token = root / 'sign-in' / 'token.json'
    private(token, 'original-credential')
    private(outside / token.name, 'unrelated-credential')
    opened = []
    original_open = os.open

    def swapped(name, flags, *args, **kwargs):
        if name == token.name:
            token.parent.rename(root / 'moved')
            token.parent.symlink_to(outside, target_is_directory=True)
            assert kwargs.get('dir_fd') is not None
            descriptor = original_open(name, flags, *args, **kwargs)
            opened.append(os.fstat(descriptor).st_ino)
            return descriptor
        return original_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', swapped)
    with pytest.raises(ValueError, match='folder changed'):
        reset.private_snapshot(token, root)
    assert opened == [(root / 'moved' / token.name).stat().st_ino]
    assert (outside / token.name).read_text() == 'unrelated-credential'


def test_unlink_parent_swap_keeps_replacement_credentials_and_reports_uncertainty(tmp_path, monkeypatch):
    root, outside = tmp_path / 'owned', tmp_path / 'outside'
    token = root / 'sign-in' / 'token.json'
    private(token, 'original-credential')
    private(outside / token.name, 'unrelated-credential')
    expected = reset.private_snapshot(token, root)
    original_unlink = os.unlink

    def swapped(name, *args, **kwargs):
        assert name == token.name and kwargs.get('dir_fd') is not None
        token.parent.rename(root / 'moved')
        token.parent.symlink_to(outside, target_is_directory=True)
        return original_unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, 'unlink', swapped)
    with pytest.raises(ValueError, match='folder changed'):
        reset.forget_file(token, root, expected)
    assert not (root / 'moved' / token.name).exists()
    assert (outside / token.name).read_text() == 'unrelated-credential'


def test_absent_parent_snapshot_is_read_only_and_new_parent_refuses_apply(tmp_path):
    root = tmp_path / 'owned'
    root.mkdir(mode=0o700)
    token = root / 'missing' / 'nested' / 'token.json'
    expected = reset.private_snapshot(token, root)
    assert expected['content'] is None and not token.parent.exists()
    private(token, 'new-credential')
    with pytest.raises(ValueError, match='changed'):
        reset.forget_file(token, root, expected)
    assert token.read_text() == 'new-credential'


def test_replaced_file_after_read_is_not_removed(tmp_path, monkeypatch):
    from contextlib import contextmanager
    root = tmp_path / 'owned'
    token = root / 'token.json'
    private(token, 'original-credential')
    replacement = root / 'new.json'
    private(replacement, 'new-credential')
    expected = reset.private_snapshot(token, root)
    original = reset._private_file

    @contextmanager
    def replaced(*args):
        with original(*args) as opened:
            replacement.replace(token)
            yield opened

    monkeypatch.setattr(reset, '_private_file', replaced)
    with pytest.raises(ValueError, match='credential changed'):
        reset.forget_file(token, root, expected)
    assert token.read_text() == 'new-credential'


async def test_journal_failure_after_sqlite_ready_is_not_success_or_replay(app, monkeypatch):
    shown = await preview(app)

    def failed_completion(self, operation):
        assert app.state['maintenance']['phase'] == 'ready'
        assert app.state['maintenance']['operationId'] == operation
        raise OSError('completion write failed')

    monkeypatch.setattr(Retention, 'succeed', failed_completion)
    with pytest.raises(ValueError, match='saved outcome'):
        await apply(app, shown)
    assert reset.observation(app.data_dir, shown['operationId'], shown['confirmationToken'], 'one') == {
        'operationId': shown['operationId'], 'scope': 'cleanStart', 'phase': 'unknown'}
    again = await preview(app)
    with pytest.raises(reset.CleanStartUnchanged, match='unverified'):
        await apply(app, again)


async def test_result_after_signout_is_proof_bound_observation_not_authentication(app, aiohttp_client, tmp_path):
    from amplifier_web import auth
    from amplifier_web.server import create_app
    served = await create_app(tmp_path / 'served', workspace=tmp_path, runtime=Runtime(),
        voice=False, preload_providers=False, background_updates=False, background_work=False)
    service = served['service']
    service.clients.attach('one')
    client = await aiohttp_client(served)
    session = {'Cookie': 'amplifier_unified_session=' + auth.new_session(served['session_secret'])}
    assert (await client.get('/api/state', headers=session)).status == 200
    shown = await preview(service)
    await apply(service, shown)
    assert (await client.get('/api/state', headers=session)).status == 401
    before = copy.deepcopy(service.clients.records)
    headers = {'X-Amplifier-Client': 'one', 'X-Amplifier-Reset-Token': shown['confirmationToken']}
    path = reset.RESULT_PATH + shown['operationId']
    response = await client.get(path, headers=headers)
    assert response.status == 200
    assert response.headers['Cache-Control'] == 'no-store'
    assert not response.cookies
    assert await response.json() == {'operationId': shown['operationId'], 'scope': 'cleanStart', 'phase': 'ready'}
    for changed in ({}, {**headers, 'X-Amplifier-Reset-Token': '0' * 32},
                    {**headers, 'X-Amplifier-Client': 'other'}):
        assert (await client.get(path, headers=changed)).status == 404
    assert (await client.get(path, headers={**headers, 'Origin': 'https://other.invalid'})).status == 403
    assert (await client.post(path, headers=headers)).status in {401, 403}
    assert (await client.get('/api/state', headers=headers)).status == 401
    assert service.clients.records == before


async def test_http_phase_keeps_active_and_uncertain_operations_distinct_from_unchanged(app, aiohttp_client, tmp_path):
    from amplifier_web.server import create_app
    served = await create_app(tmp_path / 'served', workspace=tmp_path, runtime=Runtime(),
        voice=False, preload_providers=False, background_updates=False, background_work=False)
    service = served['service']
    client = await aiohttp_client(served)
    token = 'b' * 32
    clients = copy.deepcopy(service.clients.records)
    for effect, state, active, phase in [
            ('none', 'pending', True, 'accepted'),
            ('none', 'pending', False, 'unchanged'),
            ('none', 'unresolved', False, 'unchanged'),
            ('started', 'pending', True, 'accepted'),
            ('started', 'pending', False, 'unknown'),
            ('started', 'unresolved', False, 'unknown'),
            ('committed', 'pending', False, 'unknown')]:
        owner = Retention(service.data_dir).acquire()
        try:
            operation = owner.begin('in-app', coverage='cleanStart',
                receipt={'clientId': 'one', 'tokenHash': hashlib.sha256(token.encode()).hexdigest()})
            if effect != 'none':
                owner.clean_start_effect(operation, 'started')
            if effect == 'committed':
                owner.clean_start_effect(operation, 'committed')
            if state == 'unresolved':
                owner.fail(operation)
        finally:
            owner.close()
        service.management.clean_start_active = operation if active else None
        before = (service.data_dir / 'reset-recovery/state.json').read_bytes()
        headers = {'X-Amplifier-Client': 'one', 'X-Amplifier-Reset-Token': token}
        response = await client.get(reset.RESULT_PATH + operation, headers=headers)
        assert response.status == 200
        assert await response.json() == {'operationId': operation, 'scope': 'cleanStart', 'phase': phase}
        assert (service.data_dir / 'reset-recovery/state.json').read_bytes() == before
        assert (await client.get('/api/state', headers=headers)).status == 401
        assert service.clients.records == clients
    # Malformed/unverifiable evidence cannot become the no-participant result.
    owner = Retention(service.data_dir).acquire()
    try:
        owner.state['operations'][operation].pop('cleanStartEffect')
        owner.save()
    finally:
        owner.close()
    response = await client.get(reset.RESULT_PATH + operation, headers=headers)
    assert response.status == 404
