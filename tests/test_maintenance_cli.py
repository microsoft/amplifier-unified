"""Installed maintenance uses the existing owner, without a second updater."""
import asyncio
import copy
import json
import sqlite3
from argparse import Namespace
from types import SimpleNamespace

from aiohttp import web
import pytest

from amplifier_web import __version__, cli, installation_health as health
from amplifier_web.auth import control_token, data_identity
from amplifier_web.deployment import load_server_config, save_server_config
from amplifier_web.tls import setup_local_ca, ssl_context


def test_maintenance_projection_is_current_state_not_old_failures_or_chat_scan():
    from amplifier_web.update_health import maintenance_view
    state = {'settings': {'updates': {'channel': 'preview'}}, 'updates': {
        'phase': 'idle', 'currentStatus': {'status': 'current', 'title': 'Up to date'},
        'application': {'current': '0.142.15', 'runningRevision': 'a' * 40},
        'items': [{'id': 'component', 'current': 'b' * 40, 'path': '/private/source'}],
        'diagnostics': {'lastFailure': {'error': 'old failure'}},
    }}
    before = copy.deepcopy(state)
    result = maintenance_view(SimpleNamespace(state=state))
    assert result['channel'] == 'preview'
    assert result['updates']['currentStatus']['status'] == 'current'
    assert result['parts'] == [
        {'id': 'application', 'name': 'Amplifier service and web interface',
         'version': '0.142.15', 'revision': 'a' * 40},
        {'id': 'component', 'current': 'b' * 40}]
    assert 'diagnostics' not in result['updates']
    result['updates']['currentStatus']['title'] = 'changed caller copy'
    assert state == before


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['accepted', 'refused', 'disconnected', 'redirect', 'other-host', 'stopped'])
async def test_maintenance_submits_once_only_after_matching_installed_health(tmp_path, monkeypatch, outcome):
    from amplifier_web import update_readiness
    config = setup_local_ca(tmp_path, load_server_config(tmp_path))
    token = control_token(tmp_path)
    calls = []
    observed = {'channel': 'recommended', 'updates': {'phase': 'idle'}, 'parts': []}

    async def healthy(request):
        assert request.headers['Authorization'] == 'Bearer ' + token
        assert request.query == {'maintenance': '1'}
        return web.json_response({'ok': True, 'app': 'amplifier-unified',
            'dataIdentity': 'other' if outcome == 'other-host' else data_identity(tmp_path),
            'version': __version__, 'maintenance': observed})

    async def action(request):
        calls.append(await request.json())
        assert request.headers['X-Amplifier-State-Transport'] == 'delta-v1'
        if outcome == 'refused':
            return web.json_response({'error': 'Let the current update finish.'}, status=409)
        if outcome == 'disconnected':
            request.transport.close()
            return web.Response()
        if outcome == 'redirect':
            raise web.HTTPTemporaryRedirect('/unexpected-replay')
        return web.json_response({'accepted': True, 'revision': 7})

    app = web.Application()
    app.router.add_get('/api/health', healthy)
    app.router.add_post('/api/actions', action)
    async def replay(request):
        pytest.fail('No redirect/replay')
    app.router.add_post('/unexpected-replay', replay)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0, ssl_context=ssl_context(tmp_path, config)).start()
        port = runner.addresses[0][1]
        save_server_config(tmp_path, {**config, 'port': port, 'bind': ['127.0.0.1'],
                                     'public_origins': [f'https://localhost:{port}']})
        monkeypatch.setattr(health, 'service_state', lambda home: 'stopped' if outcome == 'stopped' else 'running')
        monkeypatch.setattr(update_readiness, 'running_identity', lambda: {'version': __version__, 'revision': None})
        first = await health.status(tmp_path, maintenance=True)
        assert calls == []  # A status read never checks, downloads or starts work.
        result = await health.maintenance_command(tmp_path, 'updates.install', request_id='a' * 32)
    finally:
        await runner.cleanup()
    if outcome in {'other-host', 'stopped'}:
        assert calls == [] and 'command' not in result
    else:
        assert len(calls) == 1 and calls[0]['action'] == 'updates.install'
        assert result['command']['id'] == calls[0]['id'] == 'a' * 32
        assert result['command']['completed'] is False
        expected = {'accepted': 'accepted', 'refused': 'rejected',
                    'disconnected': 'unknown', 'redirect': 'unknown'}[outcome]
        assert result['command']['status'] == expected
        assert first['maintenance'] == observed


@pytest.mark.asyncio
async def test_channel_change_uses_existing_authenticated_settings_owner(monkeypatch, tmp_path):
    calls = []
    async def submit(home, action, values):
        calls.append((home, action, values))
        return {'ok': True, 'command': {'id': 'one', 'accepted': True,
            'completed': True, 'status': 'completed', 'message': 'Update channel saved.'}}
    monkeypatch.setattr(health, 'maintenance_command', submit)
    result = await cli._maintenance(Namespace(command='channel', name='preview'), tmp_path)
    assert calls == [(tmp_path, 'settings.update', {'patch': {'updates': {'channel': 'preview'}}})]
    assert result['channel'] == 'preview' and result['completed']

    async def unavailable(home, action, values):
        return {'ok': False, 'service': 'stopped'}
    monkeypatch.setattr(health, 'maintenance_command', unavailable)
    result = await cli._maintenance(Namespace(command='channel', name='experimental'), tmp_path)
    assert not result['ok'] and result['status'] == 'unavailable'
    assert len(calls) == 1
    assert not (tmp_path / 'app.sqlite3').exists()


def _saved_channel_settings(home, settings):
    from amplifier_web import state_records
    with sqlite3.connect(home / 'app.sqlite3') as db:
        state_records.initialize(db)
        db.execute(state_records.UPSERT, ('global', 'settings', json.dumps({'present': True, 'value': settings})))
        # Reading the preference must not hydrate unrelated conversation data.
        db.execute(state_records.UPSERT, ('session', 'not-read', 'not-json'))


@pytest.mark.asyncio
@pytest.mark.parametrize('chosen', [None, 'recommended', 'preview', 'experimental'])
async def test_channel_read_matches_saved_host_preference_without_service_or_catalog(monkeypatch, tmp_path, chosen):
    from amplifier_web import release_channels, release_channel_settings
    settings = {'updates': {'channel': chosen}} if chosen else {}
    if chosen:
        _saved_channel_settings(tmp_path, settings)
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}
    def unexpected(*args, **kwargs):
        pytest.fail('Reading the saved channel needs no service, credential or catalog request')
    monkeypatch.setattr(health, 'status', unexpected)
    monkeypatch.setattr(health, 'maintenance_command', unexpected)
    monkeypatch.setattr(release_channels, 'resolve', unexpected)
    result = await cli._maintenance(Namespace(command='channel', name=None), tmp_path)
    expected = release_channel_settings.selected(SimpleNamespace(state={'settings': settings}))
    assert result == {'ok': True, 'status': 'observed', 'channel': expected, 'message': expected}
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['darwin-aarch64', 'darwin-x86_64'])
async def test_channel_resolve_captures_exact_canonical_selection_once(monkeypatch, tmp_path, target):
    from amplifier_web import release_channels
    from test_release_channels import artifact, recipe
    _saved_channel_settings(tmp_path, {'updates': {'channel': 'preview'}})
    selected = {**recipe(), 'target': target}
    raw = json.dumps(selected).encode()
    item = artifact('recipe.json', raw)
    listing = {'schemaVersion': 1, 'kind': 'amplifier-release-channels', 'channels': {
        'recommended': {}, 'preview': {target: item}, 'experimental': {}}}
    reads, resolutions = [], []
    def read(url):
        reads.append(url)
        return json.dumps(listing).encode() if url == release_channels.CATALOG_URL else raw
    canonical = release_channels.resolve
    def resolve(channel):
        resolutions.append(channel)
        return canonical(channel, platform_target=target, read=read)
    def unexpected(*args, **kwargs):
        pytest.fail('Resolving a channel must not submit an update or start the service')
    monkeypatch.setattr(release_channels, 'resolve', resolve)
    monkeypatch.setattr(health, 'status', unexpected)
    monkeypatch.setattr(health, 'maintenance_command', unexpected)
    result = await cli._maintenance(Namespace(command='channel', name=None, resolve=True), tmp_path)
    assert result['ok'] and result['status'] == 'resolved'
    assert {key: result[key] for key in ('channel', 'artifact', 'recipe')} == {
        'channel': 'preview', 'artifact': item, 'recipe': selected}
    assert resolutions == ['preview']
    assert reads == [release_channels.CATALOG_URL, item['url']]


@pytest.mark.asyncio
@pytest.mark.parametrize('value', ['not-json', '[]', '{"updates":[]}', '{"updates":{"channel":"latest"}}'])
@pytest.mark.parametrize('resolve', [False, True])
async def test_invalid_saved_channel_is_not_defaulted_or_resolved(monkeypatch, tmp_path, value, resolve):
    from amplifier_web import release_channels, state_records
    _saved_channel_settings(tmp_path, {})
    with sqlite3.connect(tmp_path / 'app.sqlite3') as db:
        raw = 'not-json' if value == 'not-json' else '{"present":true,"value":' + value + '}'
        db.execute(state_records.UPSERT, ('global', 'settings', raw))
    def unexpected(*args, **kwargs):
        pytest.fail('Invalid saved choices never become Recommended or an update')
    monkeypatch.setattr(release_channels, 'resolve', unexpected)
    monkeypatch.setattr(health, 'status', unexpected)
    monkeypatch.setattr(health, 'maintenance_command', unexpected)
    result = await cli._maintenance(Namespace(command='channel', name=None, resolve=resolve), tmp_path)
    assert not result['ok'] and result['status'] == 'unavailable'
    assert 'channel' not in result and 'recipe' not in result


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [PermissionError('private path'), sqlite3.DatabaseError('private data')])
async def test_unreadable_saved_channel_is_unavailable(monkeypatch, tmp_path, failure):
    from amplifier_web import release_channels, release_channel_settings
    def unreadable(home):
        raise failure
    def unexpected(*args, **kwargs):
        pytest.fail('An unreadable preference never selects a default channel')
    monkeypatch.setattr(release_channel_settings, 'read_saved', unreadable)
    monkeypatch.setattr(release_channels, 'resolve', unexpected)
    result = await cli._maintenance(Namespace(command='channel', name=None, resolve=True), tmp_path)
    assert not result['ok'] and result['status'] == 'unavailable'
    assert 'channel' not in result and 'private' not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [OSError('private detail'), ValueError('private detail')])
async def test_channel_resolution_failure_keeps_choice_without_fallback(monkeypatch, tmp_path, failure):
    from amplifier_web import release_channels
    _saved_channel_settings(tmp_path, {'updates': {'channel': 'experimental'}})
    calls = []
    def resolve(channel):
        calls.append(channel)
        raise failure
    monkeypatch.setattr(release_channels, 'resolve', resolve)
    result = await cli._maintenance(Namespace(command='channel', name=None, resolve=True), tmp_path)
    assert calls == ['experimental']
    assert result['channel'] == 'experimental' and result['status'] == 'unavailable' and not result['ok']
    assert 'recipe' not in result and 'private detail' not in json.dumps(result)


def test_channel_resolve_cannot_also_change_preference(monkeypatch):
    import sys
    monkeypatch.setattr(sys, 'argv', ['amplifier', 'channel', 'preview', '--resolve', '--json'])
    with pytest.raises(SystemExit) as error:
        cli._parse()
    assert error.value.code == 2


@pytest.mark.parametrize('arguments,expected', [
    (['update'], ('update', False)), (['update', '--check'], ('update', True)),
    (['update', '--request-id', 'a' * 32], ('update', False)),
    (['channel'], ('channel', None)), (['channel', 'preview'], ('channel', 'preview')),
    (['channel', '--resolve', '--json'], ('channel', None)),
])
def test_cli_maintenance_arguments(monkeypatch, arguments, expected):
    import sys
    monkeypatch.setattr(sys, 'argv', ['amplifier', *arguments])
    args = cli._parse()
    assert (args.command, args.check if args.command == 'update' else args.name) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('check', [False, True])
@pytest.mark.parametrize('request_id', [None, 'b' * 32])
async def test_native_cli_uses_existing_maintenance_owner_once(monkeypatch, tmp_path, check, request_id):
    calls = []
    async def submit(home, action, values, **options):
        assert options == ({'request_id': request_id} if request_id else {})
        calls.append((home, action, values))
        return {'ok': True, 'command': {'id': 'original', 'accepted': None,
            'completed': False, 'status': 'unknown', 'message': 'Read the existing result.'}}
    monkeypatch.setattr(health, 'maintenance_command', submit)
    result = await cli._maintenance(Namespace(command='update', check=check, request_id=request_id), tmp_path)
    assert calls == [(tmp_path, 'updates.check' if check else 'updates.install', {})]
    assert result['id'] == 'original' and result['status'] == 'unknown' and not result['ok']


@pytest.mark.parametrize('arguments,valid', [
    (['--finish-native', 'a' * 32, '--parent-pid', '123', '--parent-created', '123456'], True),
    (['--finish-native', 'a' * 32], False),
    (['--finish-native', 'bad', '--parent-pid', '123', '--parent-created', '123456'], False),
    (['--finish-native', 'a' * 32, '--parent-pid', '0', '--parent-created', '123456'], False),
    (['--finish-native', 'a' * 32, '--parent-pid', '123', '--parent-created', '123456', '--native'], False),
    (['--finish-native', 'a' * 32, '--parent-pid', '123', '--parent-created', '123456', '--request-id', 'b' * 32], False),
    (['--request-id', 'invalid'], False),
    (['--parent-pid', '123'], False),
])
def test_native_finish_cli_only_accepts_fixed_operation_and_process(monkeypatch, arguments, valid):
    import sys
    monkeypatch.setattr(sys, 'argv', ['amplifier', 'update', *arguments])
    if not valid:
        with pytest.raises(SystemExit) as error:
            cli._parse()
        assert error.value.code == 2
    else:
        args = cli._parse()
        assert args.finish_native == 'a' * 32 and args.parent_pid == 123 and args.parent_created == '123456'
