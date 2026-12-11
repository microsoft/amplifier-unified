import asyncio
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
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


@pytest.mark.parametrize('no_open', [False, True])
def test_native_entry_keeps_guide_and_leaves_all_launching_to_app(tmp_path, monkeypatch, no_open):
    from amplifier_web import consumer_online_setup
    bound = []
    monkeypatch.setattr(consumer_online_setup, 'bind_linux_native', lambda home: bound.append(home))
    monkeypatch.setattr(browser.sys, 'platform', 'linux')
    monkeypatch.setenv('DISPLAY', ':8')
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'desktop'))
    guidance = {'guide': str(tmp_path / 'guide.html'), 'trustChanged': False}
    monkeypatch.setattr(browser, 'browser_guidance', lambda value: guidance)
    monkeypatch.setattr(browser, 'open_browser', lambda *_: pytest.fail('native app owns launching'))
    value = {'ok': True, 'status': 'ready', 'home': str(tmp_path), 'launcher': str(tmp_path / 'bin/amplifier'),
             'network': {'origin': 'https://localhost:8941'}, 'service': {'ready': True}}
    result = browser.finish(value, no_open=no_open, native_client=True)
    assert result['nativeClient'] is True and result['browserSetup'] == guidance
    assert bound == [tmp_path]
    assert result['browserTrustVerified'] is False
    assert not (tmp_path / 'desktop').exists()
    assert 'shortcut' not in result and 'browserLaunchRequested' not in result


@pytest.mark.parametrize('kind', ['current', 'previous', 'branded', 'custom', 'symlink', 'foreign', 'writable', 'hardlink'])
def test_native_retires_only_exact_ordinary_owned_browser_shortcut(tmp_path, monkeypatch, kind):
    launcher = tmp_path / 'installed/bin/amplifier-unified'
    target = tmp_path / 'desktop/amplifier-unified.desktop'
    browser.desktop_entry(launcher, target)
    icon, content, recognized = browser._desktop_contents(launcher, target)
    if kind == 'previous':
        target.write_text(next(text for text in recognized if 'Icon=applications-development' in text))
    elif kind == 'branded':
        target.write_text(next(text for text in recognized if ' open\n' in text and 'Icon=applications-development' not in text))
    elif kind == 'custom':
        target.write_text(content + 'Actions=UserChoice;\n')
    elif kind == 'symlink':
        target.rename(tmp_path / 'keep.desktop')
        target.symlink_to(tmp_path / 'keep.desktop')
    elif kind == 'foreign':
        monkeypatch.setattr(browser.os, 'getuid', lambda: target.stat().st_uid + 1)
    elif kind == 'writable':
        target.chmod(0o666)
    elif kind == 'hardlink':
        os.link(target, tmp_path / 'keep.desktop')
    before, icon_before = target.read_bytes(), icon.read_bytes()
    removed = browser.retire_browser_shortcut(launcher, target)
    assert removed is (kind in {'current', 'previous', 'branded'})
    if not removed:
        assert target.read_bytes() == before
    else:
        assert not target.exists()
    assert icon.read_bytes() == icon_before


def test_explicit_native_backend_mode_rejects_mismatch_before_discovery(tmp_path, monkeypatch, capsys):
    request = tmp_path / 'request.json'
    request.write_text(json.dumps({'schemaVersion': 1, 'action': 'install', 'nativeClient': True}))
    async def unexpected(value):
        pytest.fail('mismatched native mode must not execute setup')
    monkeypatch.setattr(backend, 'run', unexpected)
    assert backend.main(['--request', str(request)]) == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'failed'


def test_older_selected_backend_rejects_native_option_before_effect(tmp_path, monkeypatch):
    """An actual old argparse process cannot silently ignore the new JSON mode."""
    old = tmp_path / 'old-backend.py'
    effect = tmp_path / 'should-not-exist'
    old.write_text('import argparse,pathlib\np=argparse.ArgumentParser()\np.add_argument("--request", required=True)\n'
                   'p.parse_args()\npathlib.Path(' + repr(str(effect)) + ').write_text("effect")\n')
    original = subprocess.run
    calls = []
    def selected(command, **options):
        assert command[1:5] == ['-B', '-I', '-m', 'amplifier_web.consumer_online_setup']
        calls.append(command)
        return original([sys.executable, '-B', '-I', str(old), *command[5:]], **options)
    monkeypatch.setattr(bootstrap.subprocess, 'run', selected)
    with pytest.raises(RuntimeError, match='did not return a result'):
        bootstrap._backend(sys.executable, {'schemaVersion': 1, 'action': 'install', 'nativeClient': True},
                           tmp_path / 'request.json')
    assert '--native-client' in calls[0] and len(calls) == 1
    assert not effect.exists()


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


def _previous_guide_text(origin, fingerprint):
    """Frozen authored bytes from before the Ubuntu system-trust instructions."""
    return ("<!doctype html><meta charset=utf-8><title>Amplifier browser setup</title>"
            "<h1>Your Amplifier host uses HTTPS</h1><p>The host is installed. This installer has not changed your computer's certificate trust.</p>"
            '<p><a href="amplifier-ca.crt">Open or save this host’s public certificate</a> and use your operating system or browser certificate settings to trust it for websites. '
            "Your system may ask you to approve that change. Linux browsers differ in which certificate store they use.</p>"
            "<p>Compare the certificate’s SHA-256 fingerprint with this value before adding it:</p><pre>" + html.escape(fingerprint) + "</pre>"
            '<p><a href="' + html.escape(origin, quote=True) + '">Open Amplifier</a> after setup. Do not bypass a certificate warning. '
            "PWA installation is available when your browser accepts the secure connection.</p>"
            "<p>This file contains public certificate material only. It does not sign you in or establish that another device can reach this host.</p>")


def test_ubuntu_guide_uses_exact_public_certificate_with_shell_and_html_escaping(tmp_path, monkeypatch):
    value, result = _local_https_guide(tmp_path / "Ubuntu user's \"$HOME\" $(echo no) & <notes>")
    guide = Path(result['guide']).read_text()
    commands = [html.unescape(text) for text in re.findall(r'<pre><code>(.*?)</code></pre>', guide, re.S)]
    assert len(commands) == 3
    assert shlex.split(commands[0].splitlines()[0]) == ['ca_file=' + result['publicCertificate']]
    fingerprint = value['network']['caFingerprint'].replace(':', '').lower()
    assert shlex.split(commands[1].splitlines()[0]) == [
        'ca_dest=/usr/local/share/ca-certificates/amplifier-' + fingerprint + '.crt']
    assert str(Path(result['publicCertificate'])) not in guide
    assert 'sudo' not in commands[0]
    assert 'Compare the SHA-256 fingerprint' in guide and 'Enter your Ubuntu password' in guide
    assert 'fully quit Amplifier' in guide and 'not a Windows browser' in guide
    assert shlex.split(commands[2]) == [
        'openssl', 'verify', '-CAfile', '/etc/ssl/certs/ca-certificates.crt', '$ca_file']
    monkeypatch.setattr(browser.subprocess, 'run', lambda *_args, **_kwargs: pytest.fail('guide generation must not change trust'))
    assert browser.browser_guidance(value) == result
    assert result['trustChanged'] is False and result['browserVerified'] is False


@pytest.mark.parametrize('fingerprint', ['AA:BB', 'AA:' * 32 + 'AA', '../other', '<script>'])
def test_ubuntu_guide_refuses_a_fingerprint_that_cannot_name_the_exact_ca(fingerprint):
    with pytest.raises(ValueError, match='fingerprint'):
        browser._guide_text('https://localhost:8941', fingerprint, Path('/public/amplifier-ca.crt'))


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('port', [8941, 18465])
def test_normal_address_change_refreshes_only_generated_guide(tmp_path, legacy, port):
    from amplifier_web.consumer_network import existing_network
    from amplifier_web.deployment import load_server_config, save_server_config
    value, first = _local_https_guide(tmp_path)
    home = Path(value['home'])
    guide, certificate = Path(first['guide']), Path(first['publicCertificate'])
    before_certificate = certificate.read_bytes()
    before_key = (home / 'config/tls/ca.key').read_bytes()
    if legacy:
        guide.write_text(_previous_guide_text(value['network']['origin'], first['caFingerprint']))
    config = load_server_config(home)
    config.update(port=port, public_origins=[f'https://localhost:{port}'])
    save_server_config(home, config)
    value['network'] = existing_network(home)
    result = browser.browser_guidance(value)
    assert f'href="https://localhost:{port}"' in guide.read_text()
    if port != 8941:
        assert 'href="https://localhost:8941"' not in guide.read_text()
    assert 'Ubuntu: allow Amplifier’s secure connection' in guide.read_text()
    assert certificate.read_bytes() == before_certificate
    assert (home / 'config/tls/ca.key').read_bytes() == before_key
    assert result['caFingerprint'] == first['caFingerprint']
    assert result['trustChanged'] is False and result['browserVerified'] is False
    assert guide.stat().st_mode & 0o777 == 0o600
    after = guide.stat()
    browser.browser_guidance(value)
    assert guide.stat().st_ino == after.st_ino and guide.stat().st_mtime_ns == after.st_mtime_ns


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('change', ['edited', 'invalid-origin', 'fingerprint', 'certificate', 'symlink', 'hardlink', 'foreign'])
def test_guide_refresh_preserves_unrecognized_or_unowned_files(tmp_path, monkeypatch, change, legacy):
    value, result = _local_https_guide(tmp_path)
    guide, certificate = Path(result['guide']), Path(result['publicCertificate'])
    if legacy:
        guide.write_text(_previous_guide_text(value['network']['origin'], result['caFingerprint']))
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


def test_guide_from_a_different_export_path_is_not_rewritten(tmp_path):
    value, result = _local_https_guide(tmp_path)
    guide = Path(result['guide'])
    other = browser._guide_text(value['network']['origin'], result['caFingerprint'],
                                tmp_path / 'other/amplifier-ca.crt')
    guide.write_text(other)
    with pytest.raises(ValueError, match='guide differs'):
        browser.browser_guidance(value)
    assert guide.read_text() == other


def test_legacy_guide_upgrade_preserves_an_edit_between_private_reads(tmp_path, monkeypatch):
    from amplifier_web import consumer_setup_discovery as discovery
    value, result = _local_https_guide(tmp_path)
    guide = Path(result['guide'])
    previous = _previous_guide_text(value['network']['origin'], result['caFingerprint'])
    guide.write_text(previous)
    original_read, reads = discovery._read, []
    def changing(path):
        if path == guide:
            reads.append(path)
            if len(reads) == 2:
                guide.write_text(previous + 'User notes')
        return original_read(path)
    monkeypatch.setattr(discovery, '_read', changing)
    with pytest.raises(ValueError, match='guide changed'):
        browser.browser_guidance(value)
    assert guide.read_text() == previous + 'User notes'


@pytest.mark.parametrize('platform,native_mode', [('posix', False), ('nt', False), ('posix', True)])
def test_shared_bootstrap_routes_exact_selected_request_to_canonical_backend(tmp_path, monkeypatch, platform, native_mode):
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
    if native_mode:
        monkeypatch.setattr(bootstrap.sys, 'platform', 'linux')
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
        if request['action'] == 'plan':
            return backend.plan_result(request, found, {'original': 'native'}, None)
        requests.append(request)
        return outcome
    monkeypatch.setattr(operations, 'discover', discover)
    monkeypatch.setattr(operations, 'prepare', prepare_owner)
    monkeypatch.setattr(operations, 'activate', activate)
    monkeypatch.setattr(backend, 'bind_linux_native', lambda home: None)
    monkeypatch.setattr(windows, 'run', native)
    monkeypatch.delenv('DISPLAY', raising=False); monkeypatch.delenv('WAYLAND_DISPLAY', raising=False)
    calls = []
    def process(command, **options):
        assert command[1:5] == ['-B', '-I', '-m', 'amplifier_web.consumer_online_setup']
        request = json.loads(Path(command[-1]).read_bytes())
        assert ('--native-client' in command) is (request.get('nativeClient') is True)
        assert ('--confirm-plan' in command) is (request.get('confirmPlan') is True)
        calls.append(request)
        response = asyncio.run(backend.run(request))
        return SimpleNamespace(returncode=0, stdout=json.dumps(response))
    monkeypatch.setattr(bootstrap.subprocess, 'run', process)
    args = SimpleNamespace(destination=str(destination), channel='preview', yes=True, json=True,
        repair=True, adopt_existing=False, make_shared_private=False, no_open=True, no_start=True,
        native_client=native_mode)
    result = bootstrap.install(args)
    assert result['status'] == 'installed'
    assert [row['action'] for row in calls] == ['discover', 'plan', 'install']
    assert calls[-1]['delivery']['recipe'] == recipe
    assert calls[-1]['startup'] is False and calls[-1]['noOpen'] is True and calls[-1]['repair'] is True
    assert calls[-1].get('nativeClient', False) is native_mode
    if native_mode:
        assert result['nativeClient'] is True
        assert 'shortcut' not in result and 'browserLaunchRequested' not in result
    assert requests[-1]['releaseChannel' if platform == 'posix' else 'channel'] == 'preview'
    if platform == 'posix':
        assert requests[-1]['selection'] == witness
        assert requests[-1]['selection'] is not witness  # Original serialized offer, not substituted rediscovery.
    assert not destination.exists()
