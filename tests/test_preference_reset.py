"""Preference Reset retains other owners and never guesses past a partial effect."""
import asyncio
from copy import deepcopy
import hashlib
import json
import os
import tarfile
import threading
from types import SimpleNamespace

import pytest

from amplifier_web import recovery
from amplifier_web.appearance_preferences import DEFAULTS, PREFERENCES_KEY
from amplifier_web.management import Management
from amplifier_web.notifications import PRESENTATION_DEFAULTS
from amplifier_web.reset_retention import Retention
from amplifier_web.service import ACTION_DEFINITIONS, ACTION_POLICIES, AppService
from test_service import Runtime

pytestmark = pytest.mark.skipif(os.name == 'nt', reason='POSIX preference transaction; Windows is refused')
SOURCE = {'clientId': 'one', 'origin': 'ui', 'callerSessionId': None}


@pytest.fixture
async def app(tmp_path):
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    service.management = Management(service)
    service.clients.attach('one')
    service.clients.attach('two')
    yield service
    await service.close()


async def preview(app, *, source=None):
    await app.management.perform('maintenance.reset', {'parts': ['preferences']}, source=source or SOURCE)
    return {'parts': ['preferences'], 'apply': True, 'confirmation': 'RESET',
            'confirmationToken': app.state['maintenance']['resetPreview']['confirmationToken']}


async def apply(app, args, *, source=None, command='preference-reset'):
    return await app.management.perform('maintenance.reset', args, command_id=command, source=source or SOURCE)


def nondefaults(app):
    app.appearance.update({'scope': 'shared', 'expectedRevision': app.appearance.shared()['revision'],
        'patch': {'scheme': 'dark', 'accent': '#123456', 'executionVisibility': {'step': False},
                  'density': 'compact'}}, None)
    app.state['settings'].update(suggestedMessages=True, suggestedMessagesRevision=8,
                                focusOnMyChats=True, focusOnMyChatsRevision=5)
    app.management.notifications.save({'preview': True, 'completionBadge': True, 'needsInput': True,
        'desktop': False, 'enabled': True, 'server': 'https://notify.example.com',
        'topic': 'keep-topic', 'token': 'keep-private-token'})
    path = app.management.notifications.path
    value = json.loads(path.read_text())
    value['futureDeliveryOption'] = {'keep': True}
    path.write_text(json.dumps(value))
    app._save_changes(globals={'settings'})


def ledger(app):
    from amplifier_web.reset_retention import lease
    with lease(app.data_dir) as owner:
        return deepcopy(owner.state)


def durable(app, name):
    row = app.db.execute("SELECT value FROM state_records WHERE kind='global' AND id=?", (name,)).fetchone()
    return json.loads(row[0])['value'] if row else None


async def test_preview_is_explicit_and_does_not_create_recovery_or_change_preferences(app):
    nondefaults(app)
    before = recovery._preference_snapshot(app.management)
    args = await preview(app)
    shown = app.state['maintenance']['resetPreview']
    assert len(args['confirmationToken']) == 32
    assert shown['parts'] == ['preferences']
    assert 'Chats and history' in shown['retained']
    assert recovery._preference_snapshot(app.management) == before
    assert not (app.data_dir / 'reset-recovery').exists()
    assert not (app.data_dir / 'backups').exists()


async def test_reset_scopes_preimages_and_preserves_running_work_and_other_owners(app, monkeypatch):
    from amplifier_web.updates import UpdateManager
    app.update_manager = UpdateManager(app)
    nondefaults(app)
    await app.dispatch('session.create', {})
    session = app._session()
    session.update(status='running', stopRequested=True, inputQueue=[{'text': 'held'}])
    app.state['settings']['updates'] = {'autoCheck': False, 'autoInstall': False, 'intervalHours': 12}
    app.state['updates'].update(pendingApp={'unchanged': True}, release='keep-release')
    app._save_changes(sessions={session['id']}, globals={'settings', 'updates'})
    app.appearance.mirrors['one'] = {'activeScope': 'client', 'values': {'sentinel': 'browser'}}
    app.shell.put('appearance-client-v2', 'one', {'sentinel': 'browser persisted'})
    app.shell.put('theme-library', 'keep', {'sentinel': 'saved look'})
    secret = app.data_dir / 'config' / 'keys.env'
    secret.write_bytes(b'RETAIN_PRIVATE_KEY=untouched')
    before = recovery._preference_snapshot(app.management)
    old_sessions = deepcopy(app.state['sessions'])
    old_updates = deepcopy(app.state['updates'])
    old_settings = deepcopy(app.state['settings'])
    old_shell = {(k, i): v for k, i, v in app.db.execute('SELECT kind,id,value FROM shell_records')
                 if k not in {'preferences', 'change'}}
    old_mirrors, old_runtime = deepcopy(app.appearance.mirrors), app.runtime
    def forbidden(*args, **kwargs):
        pytest.fail('Preference Reset reached an unrelated bulk/runtime owner')
    monkeypatch.setattr(recovery, 'bulk_sessions', forbidden)
    monkeypatch.setattr(recovery, 'backup', forbidden)
    monkeypatch.setattr(app, 'runtime_candidate', forbidden)
    invalidations = []
    monkeypatch.setattr(app.prompt_suggestions, 'invalidate', lambda **kw: invalidations.append(kw))
    assert await apply(app, await preview(app)) is True
    after = app.appearance.shared()['values']
    assert after == {**DEFAULTS, 'executionVisibility': {'step': True, 'turn': True, 'conversation': True}}
    assert app.state['settings'] == {**old_settings, 'suggestedMessages': False, 'suggestedMessagesRevision': 9,
                                    'focusOnMyChats': False, 'focusOnMyChatsRevision': 6}
    notification = app.management.notifications.read()
    assert all(notification[key] == value for key, value in PRESENTATION_DEFAULTS.items())
    assert notification['enabled'] is True and notification['token'] == 'keep-private-token'
    assert notification['topic'] == 'keep-topic' and notification['futureDeliveryOption'] == {'keep': True}
    assert notification['server'] == 'https://notify.example.com'
    assert secret.read_bytes() == b'RETAIN_PRIVATE_KEY=untouched'
    assert app.state['sessions'] == old_sessions and app.state['updates'] == old_updates
    assert app.appearance.mirrors == old_mirrors and app.runtime is old_runtime
    assert {(k, i): v for k, i, v in app.db.execute('SELECT kind,id,value FROM shell_records')
            if k not in {'preferences', 'change'}} == old_shell
    assert invalidations == [{'clear_cache': False}]
    assert durable(app, 'managementResults')['preference-reset']['phase'] == 'ready'
    state = ledger(app)
    assert state['version'] == 2 and len(state['operations']) == 1
    operation, row = next(iter(state['operations'].items()))
    assert row['coverage'] == 'preferences' and row['preferenceEffect'] == 'committed'
    assert row['state'] == 'successful'
    archive = app.data_dir / 'backups' / operation / 'private-state.tar.gz'
    assert archive.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive) as saved:
        assert saved.getnames() == ['preferences.json']
        payload = saved.extractfile('preferences.json').read()
        preimages = json.loads(payload)['before']
        assert {key: value for key, value in preimages.items() if key != 'notifications'} == {
            key: value for key, value in before.items() if key != 'notifications'}
        selected = preimages['notifications']
        assert set(selected) == {'present', 'parent', 'identity', 'sha256', 'presentation'}
        assert selected['sha256'] == hashlib.sha256(before['notifications']['text'].encode()).hexdigest()
        original_notification = json.loads(before['notifications']['text'])
        assert selected['presentation'] == {key: {'present': True, 'value': original_notification[key]}
                                             for key in PRESENTATION_DEFAULTS}
        assert all(value not in payload for value in (b'keep-private-token', b'keep-topic',
            b'notify.example.com', b'futureDeliveryOption', b'"token"', b'"server"'))
    assert not (archive.parent / 'app.sqlite3').exists()


async def test_default_absence_is_retained(app):
    before = recovery._preference_snapshot(app.management)
    assert not before['appearance']['present'] and not before['notifications']['present']
    await apply(app, await preview(app))
    after = recovery._preference_snapshot(app.management)
    assert after == before
    assert not app.management.notifications.path.exists()
    operation = app.state['maintenance']['operationId']
    with tarfile.open(app.data_dir / 'backups' / operation / 'private-state.tar.gz') as saved:
        preimage = json.load(saved.extractfile('preferences.json'))['before']['notifications']
    assert preimage['present'] is False and preimage['sha256'] is None
    assert preimage['presentation'] == {key: {'present': False} for key in PRESENTATION_DEFAULTS}


@pytest.mark.parametrize('change', ['appearance', 'suggestions', 'focus', 'notifications', 'notification-absence',
                                  'client', 'origin', 'caller', 'restart', 'home-mode', 'token', 'confirmation'])
async def test_stale_or_unconfirmed_preview_refuses_before_recovery_creation(app, change):
    args = await preview(app)
    source = dict(SOURCE)
    if change == 'appearance':
        app.appearance.update({'scope': 'shared', 'expectedRevision': 0, 'patch': {'scheme': 'dark'}}, None)
    elif change == 'suggestions':
        app.state['settings']['suggestedMessagesRevision'] = 1
    elif change == 'focus':
        app.state['settings']['focusOnMyChatsRevision'] = 1
    elif change == 'notifications':
        app.management.notifications.save({'preview': True})
    elif change == 'notification-absence':
        app.management.notifications.save({'preview': False})
    elif change in {'client', 'origin', 'caller'}:
        source[{'client': 'clientId', 'origin': 'origin', 'caller': 'callerSessionId'}[change]] = 'other'
    elif change == 'restart':
        app.management = Management(app)
    elif change == 'home-mode':
        app.data_dir.chmod(0o750)
    elif change == 'token':
        args['confirmationToken'] = '0' * 32
    else:
        args.pop('confirmation')
    with pytest.raises(ValueError, match='Preview|preview|changed'):
        await apply(app, args, source=source)
    assert not (app.data_dir / 'backups').exists()


@pytest.mark.parametrize('parts', [['preferences', 'settings'], ['preferences', 'preferences']])
async def test_mixed_scope_is_refused(app, parts):
    with pytest.raises(ValueError, match='separately'):
        await app.management.perform('maintenance.reset', {'parts': parts}, source=SOURCE)
    assert not (app.data_dir / 'backups').exists()


@pytest.mark.parametrize('when', ['before', 'after'])
async def test_notification_write_failure_is_unknown_never_replayed(app, monkeypatch, when):
    nondefaults(app)
    old = recovery._preference_snapshot(app.management)
    args = await preview(app)
    original = app.management.notifications.save
    def fail(patch, **kwargs):
        if when == 'after':
            original(patch, **kwargs)
        raise OSError('synthetic notification write failure')
    monkeypatch.setattr(app.management.notifications, 'save', fail)
    with pytest.raises(OSError, match='notification write'):
        await apply(app, args)
    row = next(iter(ledger(app)['operations'].values()))
    assert row['preferenceEffect'] == 'started' and row['state'] == 'unresolved'
    assert app.state['maintenance']['phase'] == 'unknown'
    assert app.appearance.reset_snapshot() == old['appearance']
    assert app.state['settings']['suggestedMessages'] is True
    with pytest.raises(ValueError, match='unverified outcome'):
        await apply(app, await preview(app))
    assert len(ledger(app)['operations']) == 1


@pytest.mark.parametrize('after_commit', [False, True])
async def test_database_failure_distinguishes_durable_outcome(app, monkeypatch, after_commit):
    nondefaults(app)
    args = await preview(app)
    old = app.appearance.reset_snapshot()
    publish = app._publish_changes
    def fail(*args, **kwargs):
        if app.state.get('maintenance', {}).get('scope') == 'preferences' and app.state['maintenance']['phase'] == 'ready':
            if after_commit:
                publish(*args, **kwargs)
            raise OSError('synthetic database/publication failure')
        return publish(*args, **kwargs)
    monkeypatch.setattr(app, '_publish_changes', fail)
    if after_commit:
        assert await apply(app, args) is True
        assert durable(app, 'maintenance')['phase'] == 'ready'
        assert ledger(app)['operations'][app.state['maintenance']['operationId']]['state'] == 'successful'
        assert app.state['settings']['suggestedMessages'] is False
        assert app.state['settings']['focusOnMyChats'] is False
        assert app.state['settings']['focusOnMyChatsRevision'] == 6
    else:
        with pytest.raises(OSError, match='database/publication'):
            await apply(app, args)
        assert app.appearance.reset_snapshot() == old
        assert app.state['settings']['suggestedMessages'] is True
        assert app.state['settings']['focusOnMyChats'] is True
        assert app.state['settings']['focusOnMyChatsRevision'] == 5
        assert app.state['maintenance']['phase'] == 'unknown'
        assert durable(app, 'managementResults') is None or 'preference-reset' not in durable(app, 'managementResults')
        # A successful file participant is retained, not silently rolled back.
        assert app.management.notifications.read()['preview'] is False


async def test_archive_failure_has_no_effect_and_does_not_block_new_reset(app, monkeypatch):
    nondefaults(app)
    args = await preview(app)
    before = recovery._preference_snapshot(app.management)
    original = recovery._preference_archive
    def fail(*args):
        raise OSError('archive not durable')
    monkeypatch.setattr(recovery, '_preference_archive', fail)
    with pytest.raises(OSError, match='archive not durable'):
        await apply(app, args)
    assert recovery._preference_snapshot(app.management) == before
    row = next(iter(ledger(app)['operations'].values()))
    assert row['state'] == 'unresolved' and row['preferenceEffect'] == 'none'
    monkeypatch.setattr(recovery, '_preference_archive', original)
    assert await apply(app, await preview(app)) is True
    assert len(ledger(app)['operations']) == 2


async def test_archive_await_rechecks_owner_inputs(app, monkeypatch):
    args = await preview(app)
    original = recovery._preference_archive
    def archive(*values):
        original(*values)
        app.state['settings']['suggestedMessagesRevision'] = 8
    monkeypatch.setattr(recovery, '_preference_archive', archive)
    with pytest.raises(ValueError, match='changed'):
        await apply(app, args)
    assert next(iter(ledger(app)['operations'].values()))['preferenceEffect'] == 'none'


@pytest.mark.parametrize('key,value', [
    ('focusOnMyChats', 1), ('focusOnMyChats', None),
    ('focusOnMyChatsRevision', True), ('focusOnMyChatsRevision', -1),
])
async def test_invalid_focus_preference_refuses_reset_without_recovery(app, key, value):
    app.state['settings'][key] = value
    with pytest.raises(ValueError, match='Focus on my chats preferences are invalid'):
        await preview(app)
    assert not (app.data_dir / 'backups').exists()
    assert not (app.data_dir / 'reset-recovery').exists()


async def test_public_queue_captures_client_and_duplicate_does_not_repeat(app):
    with app.clients.bind('one'):
        receipt = await app.dispatch('maintenance.reset', {'parts': ['preferences']}, command_id='preview-reset')
    for _ in range(300):
        if app.state.get('managementResults', {}).get('preview-reset', {}).get('phase') == 'ready':
            break
        await asyncio.sleep(.01)
    assert receipt['accepted']
    assert receipt['operationId'] == 'preview-reset'
    args = {'parts': ['preferences'], 'apply': True, 'confirmation': 'RESET',
            'confirmationToken': app.state['maintenance']['resetPreview']['confirmationToken']}
    with app.clients.bind('one'):
        first = await app.dispatch('maintenance.reset', args, command_id='apply-reset')
    for _ in range(300):
        if app.state.get('managementResults', {}).get('apply-reset', {}).get('phase') == 'ready' and not app.management.lock.locked():
            break
        await asyncio.sleep(.01)
    assert app.state['managementResults']['apply-reset']['phase'] == 'ready'
    with app.clients.bind('one'):
        duplicate = await app.dispatch('maintenance.reset', args, command_id='apply-reset')
    assert first['accepted'] and duplicate['duplicate']
    assert first['operationId'] == duplicate['operationId'] == 'apply-reset'
    assert len(ledger(app)['operations']) == 1


@pytest.mark.parametrize('scope', ['preferences', 'cleanStart'])
async def test_http_reset_preview_receipt_binds_the_original_command(
        authenticated_client, tmp_path, monkeypatch, scope):
    from amplifier_web.server import create_app
    account = tmp_path / 'account'
    account.mkdir(mode=0o700)
    monkeypatch.setenv('HOME', str(account))
    monkeypatch.setenv('USERPROFILE', str(account))
    served = await create_app(tmp_path / 'served', workspace=tmp_path, runtime=Runtime(),
        voice=False, preload_providers=False, background_updates=False, background_work=False)
    service = served['service']
    service.clients.attach('one')
    client = await authenticated_client(served)
    headers = {'X-Amplifier-Client': 'one', 'X-Amplifier-State-Transport': 'delta-v1'}
    command = 'review-' + scope
    request = {'action': 'maintenance.reset', 'id': command,
               'args': {'parts': [scope], **({'sharedHome': True} if scope == 'cleanStart' else {})}}
    before = recovery._preference_snapshot(service.management)
    response = await client.post('/api/actions', headers=headers, json=request)
    assert response.status == 200
    receipt = await response.json()
    assert receipt['accepted'] is True and receipt['operationId'] == command
    assert 'state' not in receipt
    assert receipt['hostInstanceId'] == service.instance_id
    assert type(receipt['stateRevision']) is int
    saved = json.loads(service.db.execute('SELECT receipt FROM commands WHERE id=?', (command,)).fetchone()[0])
    assert saved['accepted'] is True and saved['operationId'] == command
    assert (await original_result(service, command))['phase'] == 'ready'
    shown = deepcopy(service.state['maintenance']['resetPreview'])
    assert shown['parts'] == [scope] and len(shown['confirmationToken']) == 32
    repeated = await (await client.post('/api/actions', headers=headers, json=request)).json()
    assert repeated['accepted'] is True and repeated['duplicate'] is True
    assert repeated['operationId'] == command
    assert service.state['maintenance']['resetPreview'] == shown
    assert recovery._preference_snapshot(service.management) == before
    assert not (service.data_dir / 'backups').exists()
    assert not (service.data_dir / 'reset-recovery').exists()


async def original_result(app, command):
    for _ in range(300):
        result = app.state.get('managementResults', {}).get(command)
        if result and not app.management.lock.locked():
            return result
        await asyncio.sleep(.01)
    pytest.fail('The original management command did not settle')


async def queued_preview(app, command):
    with app.clients.bind('one'):
        receipt = await app.dispatch('maintenance.reset', {'parts': ['preferences']}, command_id=command)
    assert receipt['accepted'] is True
    assert (await original_result(app, command))['phase'] == 'ready'
    return {'parts': ['preferences'], 'apply': True, 'confirmation': 'RESET',
            'confirmationToken': app.state['maintenance']['resetPreview']['confirmationToken']}


async def test_queued_stale_apply_records_no_effect_and_reloads_original_result(tmp_path):
    home = tmp_path / 'app'
    app = AppService(home, Runtime(), workspace=tmp_path)
    app.management = Management(app)
    app.clients.attach('one')
    try:
        args = await queued_preview(app, 'review-original')
        await app.management.lock.acquire()
        try:
            with app.clients.bind('one'):
                receipt = await app.dispatch('maintenance.reset', args, command_id='stale-original')
                await app.dispatch('appearance.preferences.update', {'scope': 'shared',
                    'expectedRevision': app.appearance.shared()['revision'], 'patch': {'scheme': 'dark'}})
            assert receipt['accepted'] is True  # Admission preceded asynchronous refusal.
            changed = recovery._preference_snapshot(app.management)
        finally:
            app.management.lock.release()
        result = await original_result(app, 'stale-original')
        assert result == {'phase': 'error', 'error': 'Preferences or installation identity changed. Preview Reset again.',
                          'preferenceEffect': 'none'}
        assert app.state['actionStatus']['maintenance.reset']['preferenceEffect'] == 'none'
        assert durable(app, 'managementResults')['stale-original'] == result
        assert recovery._preference_snapshot(app.management) == changed
        assert not (home / 'backups').exists() and not (home / 'reset-recovery').exists()
        await app.close()
        app = AppService(home, Runtime(), workspace=tmp_path)
        app.management = Management(app)
        app.clients.attach('one')
        assert app.state['managementResults']['stale-original'] == result
        assert recovery._preference_snapshot(app.management) == changed
        with app.clients.bind('one'):
            duplicate = await app.dispatch('maintenance.reset', args, command_id='stale-original')
        assert duplicate['duplicate'] is True
        fresh = await queued_preview(app, 'review-new')
        assert fresh['confirmationToken'] != args['confirmationToken']
        assert app.state['managementResults']['stale-original'] == result
        assert not (home / 'backups').exists()
    finally:
        await app.close()


async def test_second_snapshot_refusal_records_no_preference_effect(app, monkeypatch):
    args = await queued_preview(app, 'review-before-archive')
    original = recovery._preference_archive
    def archive(*values):
        original(*values)
        app.state['settings']['suggestedMessagesRevision'] += 1
    monkeypatch.setattr(recovery, '_preference_archive', archive)
    with app.clients.bind('one'):
        assert (await app.dispatch('maintenance.reset', args, command_id='stale-after-archive'))['accepted']
    result = await original_result(app, 'stale-after-archive')
    assert result['phase'] == 'error' and result['preferenceEffect'] == 'none'
    assert durable(app, 'managementResults')['stale-after-archive'] == result
    assert next(iter(ledger(app)['operations'].values()))['preferenceEffect'] == 'none'


@pytest.mark.parametrize('when', ['before', 'after'])
async def test_queued_notification_write_error_never_claims_no_effect(app, monkeypatch, when):
    nondefaults(app)
    args = await queued_preview(app, 'review-write')
    original = app.management.notifications.save
    def fail(patch, **kwargs):
        if when == 'after':
            original(patch, **kwargs)
        raise OSError('synthetic notification write failure')
    monkeypatch.setattr(app.management.notifications, 'save', fail)
    with app.clients.bind('one'):
        assert (await app.dispatch('maintenance.reset', args, command_id='unknown-write'))['accepted']
    result = await original_result(app, 'unknown-write')
    assert result == {'phase': 'error', 'error': 'synthetic notification write failure'}
    assert 'preferenceEffect' not in app.state['actionStatus']['maintenance.reset']
    assert durable(app, 'managementResults')['unknown-write'] == result
    assert app.state['maintenance']['phase'] == 'unknown'
    row = next(iter(ledger(app)['operations'].values()))
    assert row['preferenceEffect'] == 'started' and row['state'] == 'unresolved'
    with app.clients.bind('one'):
        duplicate = await app.dispatch('maintenance.reset', args, command_id='unknown-write')
    assert duplicate['duplicate'] is True and len(ledger(app)['operations']) == 1


def test_repair_info_is_an_empty_read_schema():
    assert ACTION_DEFINITIONS['maintenance.repairInfo'][1]['properties'] == {}
    assert ACTION_POLICIES['maintenance.repairInfo']['access'] == 'peer_read'


async def test_windows_refuses_before_snapshot_or_recovery(app, monkeypatch):
    monkeypatch.setattr(recovery, 'os', SimpleNamespace(name='nt'))
    with pytest.raises(ValueError, match='not available on Windows'):
        await preview(app)
    assert not (app.data_dir / 'backups').exists()


@pytest.mark.parametrize('malformed', ['symlink', 'hardlink', 'public', 'oversize', 'nonboolean', 'parent-mode', 'parent-read-mode',
                                      'invalid-delivery'])
async def test_private_notification_preimage_refuses_unsafe_or_malformed_files(app, malformed):
    app.management.notifications.save({'preview': True})
    path = app.management.notifications.path
    if malformed == 'symlink':
        original = path.with_suffix('.retained')
        path.rename(original)
        path.symlink_to(original)
    elif malformed == 'hardlink':
        os.link(path, path.with_suffix('.alias'))
    elif malformed == 'public':
        path.chmod(0o644)
    elif malformed == 'oversize':
        path.write_bytes(b' ' * (1024 * 1024 + 1))
    elif malformed == 'nonboolean':
        path.write_text('{"preview":1}')
    elif malformed == 'invalid-delivery':
        path.write_text('{"preview":true,"server":"http://insecure.example"}')
    elif malformed == 'parent-read-mode':
        path.parent.chmod(0o750)
    else:
        path.parent.chmod(0o775)
    with pytest.raises((ValueError, OSError)):
        await preview(app)
    assert not (app.data_dir / 'backups').exists()


async def test_notification_durability_failure_never_commits_reset_success(app, monkeypatch):
    from amplifier_web import reset_retention as policy
    nondefaults(app)
    args = await preview(app)
    original = policy._sync_directory
    def sync(path):
        if path == app.management.notifications.path.parent:
            raise OSError('notification directory sync failed')
        return original(path)
    monkeypatch.setattr(policy, '_sync_directory', sync)
    with pytest.raises(OSError, match='notification directory sync failed'):
        await apply(app, args)
    assert app.management.notifications.read()['preview'] is False
    assert app.state['maintenance']['phase'] == 'unknown'
    assert durable(app, 'managementResults') is None or 'preference-reset' not in durable(app, 'managementResults')
    assert next(iter(ledger(app)['operations'].values()))['state'] == 'unresolved'


async def test_notification_parent_replacement_invalidates_even_equal_bytes(app):
    nondefaults(app)
    args = await preview(app)
    path = app.management.notifications.path
    original = path.parent.with_name('original-config')
    path.parent.rename(original)
    path.parent.mkdir(mode=0o700)
    path.write_bytes((original / path.name).read_bytes())
    path.chmod(0o600)
    with pytest.raises(ValueError, match='changed'):
        await apply(app, args)
    assert not (app.data_dir / 'backups').exists()


async def test_cancelled_archive_settles_before_releasing_existing_lease(app, monkeypatch):
    args = await preview(app)
    entered, release = threading.Event(), threading.Event()
    original = recovery._preference_archive
    def archive(*values):
        entered.set()
        assert release.wait(5)
        original(*values)
    monkeypatch.setattr(recovery, '_preference_archive', archive)
    task = asyncio.create_task(apply(app, args))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(.02)
    task.cancel()
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = next(iter(ledger(app)['operations'].values()))
    assert row['state'] == 'unresolved' and row['preferenceEffect'] == 'none'
    assert app.appearance.shared()['revision'] == 0


async def test_cancellation_after_database_commit_finishes_retention_without_replay(app, monkeypatch):
    args = await preview(app)
    entered, release = threading.Event(), threading.Event()
    original = Retention.succeed
    def succeed(owner, operation):
        entered.set()
        assert release.wait(5)
        return original(owner, operation)
    monkeypatch.setattr(Retention, 'succeed', succeed)
    task = asyncio.create_task(apply(app, args))
    assert await asyncio.to_thread(entered.wait, 5)
    assert durable(app, 'maintenance')['phase'] == 'ready'
    task.cancel()
    await asyncio.sleep(.02)
    assert not task.done()
    release.set()
    assert await task is True
    row = next(iter(ledger(app)['operations'].values()))
    assert row['state'] == 'successful' and row['preferenceEffect'] == 'committed'


async def test_transient_suggestion_cleanup_cannot_reclassify_committed_reset(app, monkeypatch):
    args = await preview(app)
    def fail(**kwargs):
        raise RuntimeError('transient suggestion cleanup')
    with monkeypatch.context() as patch:
        patch.setattr(app.prompt_suggestions, 'invalidate', fail)
        assert await apply(app, args) is True
    assert durable(app, 'maintenance')['phase'] == 'ready'
    assert next(iter(ledger(app)['operations'].values()))['state'] == 'successful'


async def test_save_hook_failure_after_commit_keeps_reset_receipt_and_narrow_scope(app, monkeypatch):
    nondefaults(app)
    args = await preview(app)
    original = app._save
    scopes = []
    def save_then_fail():
        scopes.append((app._publish_save_scope, app._publish_global_keys))
        original()
        raise OSError('after actual SQLite commit')
    with monkeypatch.context() as patch:
        patch.setattr(app, '_save', save_then_fail)
        assert await apply(app, args) is True
    assert scopes and all(scope == set() for scope, _ in scopes)
    assert durable(app, 'maintenance')['phase'] == 'ready'
    assert durable(app, 'managementResults')['preference-reset']['phase'] == 'ready'
    assert next(iter(ledger(app)['operations'].values()))['state'] == 'successful'


def test_preference_effect_journal_is_ordered_and_unknown_values_refuse(tmp_path):
    from amplifier_web import reset_retention as policy
    with policy.lease(tmp_path) as owner:
        operation = owner.begin('in-app', coverage='preferences')
        with pytest.raises(ValueError, match='cannot be replayed'):
            owner.preference_effect(operation, 'committed')
        owner.preference_effect(operation, 'started')
        with pytest.raises(ValueError, match='cannot be replayed'):
            owner.preference_effect(operation, 'started')
        owner.preference_effect(operation, 'committed')
        owner.state['operations'][operation]['preferenceEffect'] = 'guessed-success'
        owner.save()
    with pytest.raises(ValueError, match='Unrecognized preference reset effect'):
        with policy.lease(tmp_path):
            pass
