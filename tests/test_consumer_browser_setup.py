import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_browser_setup as browser
from amplifier_web import consumer_online as bootstrap, consumer_online_setup as backend
from amplifier_web import consumer_setup_operations as operations, consumer_online_windows as windows


@pytest.mark.parametrize('status,no_open,display,opens,shortcut', [
    ('ready', False, True, True, True), ('ready', True, True, False, True),
    ('installed', False, True, False, True), ('ready', False, False, False, False),
    ('unknown', False, True, False, False),
])
def test_browser_completion_honors_ready_display_and_no_open(tmp_path, monkeypatch, status, no_open, display, opens, shortcut):
    monkeypatch.setattr(browser.sys, 'platform', 'linux')
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'desktop'))
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    monkeypatch.setenv('DISPLAY', ':8' if display else '')
    calls = []
    monkeypatch.setattr(browser, 'open_browser', lambda url: calls.append(url) or True)
    value = {'ok': True, 'status': status, 'root': str(tmp_path / 'installed'),
             'home': str(tmp_path / 'kept'), 'launcher': str(tmp_path / 'installed/bin/amplifier-unified'),
             'network': {'mode': 'retained-loopback-http', 'origin': 'http://127.0.0.1:8941'},
             'service': {'ready': status == 'ready'}}
    result = browser.finish(value, no_open=no_open)
    assert calls == ([value['network']['origin']] if opens else [])
    assert (tmp_path / 'desktop/applications/amplifier-unified.desktop').exists() is shortcut
    assert 'browserSetup' not in result and 'browserTrustVerified' not in result
    assert 'browserLaunchRequested' not in value


def test_https_opens_local_instructions_not_untrusted_https_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(browser.sys, 'platform', 'linux')
    monkeypatch.setenv('DISPLAY', ':8')
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'desktop'))
    guide = tmp_path / 'owned/index.html'; guide.parent.mkdir(); guide.write_text('fixture guide')
    monkeypatch.setattr(browser, 'browser_guidance', lambda result: {'guide': str(guide), 'trustChanged': False})
    calls = []
    monkeypatch.setattr(browser, 'open_browser', lambda url: calls.append(url) or True)
    value = {'ok': True, 'status': 'ready', 'launcher': str(tmp_path / 'bin/amplifier'),
             'service': {'ready': True}, 'network': {'origin': 'https://localhost:8941'}}
    result = browser.finish(value)
    assert calls == [guide.as_uri()] and result['browserEntry'] == 'setup-guide'
    assert result['browserTrustVerified'] is False


@pytest.mark.parametrize('status', ['ready', 'installed'])
def test_plain_online_completion_gives_entry_and_browser_setup(tmp_path, monkeypatch, capsys, status):
    """A terminal user needs the next step without opting into JSON output."""
    monkeypatch.setattr(browser.sys, 'platform', 'linux')
    monkeypatch.delenv('DISPLAY', raising=False)
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    guide = tmp_path / 'browser-setup/index.html'
    guidance = {'guide': str(guide), 'trustChanged': False}
    monkeypatch.setattr(browser, 'browser_guidance', lambda result: guidance)
    launcher = tmp_path / 'Amplifier installation/bin/amplifier-unified'
    value = {'ok': True, 'status': status, 'launcher': str(launcher),
             'message': 'Amplifier is ready.' if status == 'ready' else 'Amplifier is installed.',
             'service': {'ready': status == 'ready'}, 'network': {'origin': 'https://localhost:18465'}}
    result = browser.finish(value)
    monkeypatch.setattr(bootstrap, 'install', lambda args: result)
    assert bootstrap.main(['--yes', '--no-open']) == 0
    output = capsys.readouterr().out
    assert f'Browser setup: {guide}' in output
    assert result['network'] == value['network'] and result['browserSetup'] == guidance
    assert 'browserLaunchRequested' not in result
    if status == 'ready':
        assert 'Open Amplifier: https://localhost:18465' in output
        assert 'Start Amplifier:' not in output
    else:
        import shlex
        start = next(line.removeprefix('Start Amplifier: ') for line in output.splitlines()
                     if line.startswith('Start Amplifier: '))
        assert shlex.split(start) == [str(launcher)]
        assert 'Open Amplifier:' not in output


def test_local_http_completion_has_address_without_certificate_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(browser.sys, 'platform', 'linux')
    monkeypatch.delenv('DISPLAY', raising=False)
    monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    value = {'ok': True, 'status': 'ready', 'launcher': str(tmp_path / 'amplifier'),
             'message': 'Amplifier is ready.', 'service': {'ready': True},
             'network': {'mode': 'retained-loopback-http', 'origin': 'http://127.0.0.1:8941'}}
    result = browser.finish(value)
    monkeypatch.setattr(bootstrap, 'install', lambda args: result)
    assert bootstrap.main(['--yes', '--no-open']) == 0
    output = capsys.readouterr().out
    assert 'Open Amplifier: http://127.0.0.1:8941' in output
    assert 'Browser setup:' not in output


@pytest.mark.parametrize('platform', ['darwin', 'win32'])
def test_native_completion_remains_with_native_owner(monkeypatch, platform):
    monkeypatch.setattr(browser.sys, 'platform', platform)
    value = {'ok': True, 'status': 'ready', 'message': 'Native setup complete'}
    assert browser.finish(value) is value


def _local_https_guide(tmp_path):
    from amplifier_web.consumer_network import prepare_consumer_network
    root = tmp_path / 'installed'
    home = root / 'app'
    home.mkdir(parents=True)
    value = {'root': str(root), 'home': str(home), 'network': prepare_consumer_network(home)}
    result = browser.browser_guidance(value)
    return value, result


def test_normal_address_change_refreshes_only_generated_guide(tmp_path):
    from amplifier_web.consumer_network import existing_network
    from amplifier_web.deployment import load_server_config, save_server_config
    value, first = _local_https_guide(tmp_path)
    home = Path(value['home'])
    guide, certificate = Path(first['guide']), Path(first['publicCertificate'])
    before_certificate = certificate.read_bytes()
    before_key = (home / 'config/tls/ca.key').read_bytes()
    config = load_server_config(home)
    config.update(port=18465, public_origins=['https://localhost:18465'])
    save_server_config(home, config)
    value['network'] = existing_network(home)
    result = browser.browser_guidance(value)
    assert 'href="https://localhost:18465"' in guide.read_text()
    assert 'href="https://localhost:8941"' not in guide.read_text()
    assert certificate.read_bytes() == before_certificate
    assert (home / 'config/tls/ca.key').read_bytes() == before_key
    assert result['caFingerprint'] == first['caFingerprint']
    assert result['trustChanged'] is False and result['browserVerified'] is False
    assert guide.stat().st_mode & 0o777 == 0o600
    after = guide.stat()
    browser.browser_guidance(value)
    assert guide.stat().st_ino == after.st_ino and guide.stat().st_mtime_ns == after.st_mtime_ns


@pytest.mark.parametrize('change', ['edited', 'invalid-origin', 'fingerprint', 'certificate', 'symlink', 'hardlink', 'foreign'])
def test_guide_refresh_preserves_unrecognized_or_unowned_files(tmp_path, monkeypatch, change):
    value, result = _local_https_guide(tmp_path)
    guide, certificate = Path(result['guide']), Path(result['publicCertificate'])
    if change == 'edited':
        guide.write_text(guide.read_text() + 'User notes')
    elif change == 'invalid-origin':
        guide.write_text(guide.read_text().replace('https://localhost:8941', 'https://localhost:8941/elsewhere'))
    elif change == 'fingerprint':
        guide.write_text(guide.read_text().replace(value['network']['caFingerprint'], 'different certificate'))
    elif change == 'certificate':
        certificate.write_text('Another public certificate')
    elif change == 'symlink':
        other = tmp_path / 'other.html'
        guide.rename(other)
        guide.symlink_to(other)
    elif change == 'hardlink':
        os.link(guide, tmp_path / 'other.html')
    value['network']['origin'] = 'https://localhost:18465'
    before_guide, before_certificate = guide.read_bytes(), certificate.read_bytes()
    if change == 'foreign':
        monkeypatch.setattr(os, 'getuid', lambda: guide.stat().st_uid + 1)
    with pytest.raises(ValueError):
        browser.browser_guidance(value)
    assert guide.read_bytes() == before_guide and certificate.read_bytes() == before_certificate


@pytest.mark.parametrize('platform', ['posix', 'nt'])
def test_shared_bootstrap_routes_exact_selected_request_to_canonical_backend(tmp_path, monkeypatch, platform):
    """Real bootstrap request serialization + backend dispatch, fake OS effects."""
    target = 'windows-x86_64' if platform == 'nt' else 'linux-aarch64'
    def artifact(name):
        return {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/' + name,
                'sha256': 'f' * 64, 'size': 1}
    recipe = {'schemaVersion': 1, 'kind': 'amplifier-release', 'version': '1.2.3',
              'revision': 'a' * 40, 'target': target, 'sequence': 7,
              'application': artifact('application.zip'), 'runtime': artifact('runtime.zip'),
              'manifest': artifact('manifest.json')}
    selection = {'channel': 'preview', 'recipe': recipe, 'artifact': artifact('recipe.json')}
    monkeypatch.setattr(bootstrap.channels, 'resolve', lambda channel: selection)
    def prepare(selection, folder):
        inputs = folder / 'inputs'; inputs.mkdir(parents=True)
        return inputs, {'directory': str(folder / 'payload'), 'python': str(folder / 'payload/python/python.exe')}
    monkeypatch.setattr(bootstrap, '_prepare', prepare)
    monkeypatch.setattr(backend, 'os', SimpleNamespace(name=platform))
    destination = tmp_path / 'destination'
    witness = {'exact': 'saved service and user paths'}
    found = {'schemaVersion': 1, 'ok': True, 'kind': 'fresh', 'status': 'available',
             'selection': witness, 'operation': None, 'root': str(destination), 'channel': 'preview'}
    requests = []
    async def discover(root):
        return found
    async def prepare_owner(request):
        requests.append(request)
        return {'status': 'prepared', 'canActivate': True, 'operation': {'id': 'b' * 32, 'root': str(destination)}}
    outcome = {'schemaVersion': 1, 'ok': True, 'status': 'installed', 'root': str(destination),
               'home': str(destination / 'app'), 'launcher': str(destination / 'bin/amplifier'),
               'network': {'mode': 'retained-loopback-http', 'origin': 'http://127.0.0.1:8941'},
               'service': {'requested': False, 'ready': False}}
    async def activate(operation):
        assert operation['id'] == 'b' * 32
        return outcome
    async def native(request):
        if request['action'] == 'discover':
            return found
        requests.append(request)
        return outcome
    monkeypatch.setattr(operations, 'discover', discover)
    monkeypatch.setattr(operations, 'prepare', prepare_owner)
    monkeypatch.setattr(operations, 'activate', activate)
    monkeypatch.setattr(windows, 'run', native)
    monkeypatch.delenv('DISPLAY', raising=False); monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    calls = []
    def process(command, **options):
        assert command[1:5] == ['-B', '-I', '-m', 'amplifier_web.consumer_online_setup']
        request = json.loads(Path(command[-1]).read_bytes())
        calls.append(request)
        response = asyncio.run(backend.run(request))
        return SimpleNamespace(returncode=0, stdout=json.dumps(response))
    monkeypatch.setattr(bootstrap.subprocess, 'run', process)
    args = SimpleNamespace(destination=str(destination), channel='preview', yes=True, json=True,
        repair=True, adopt_existing=False, make_shared_private=False, no_open=True, no_start=True)
    result = bootstrap.install(args)
    assert result['status'] == 'installed'
    assert [row['action'] for row in calls] == ['discover', 'install']
    assert calls[-1]['delivery']['recipe'] == recipe
    assert calls[-1]['startup'] is False and calls[-1]['noOpen'] is True and calls[-1]['repair'] is True
    assert requests[-1]['releaseChannel' if platform == 'posix' else 'channel'] == 'preview'
    if platform == 'posix':
        assert requests[-1]['selection'] is witness
    assert not destination.exists()
