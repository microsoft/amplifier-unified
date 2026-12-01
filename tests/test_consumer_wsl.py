"""WSL sign-in keeps one existing service alive without reviving a stopped run."""
import asyncio
import json
import os
from pathlib import Path
import runpy
import subprocess
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from amplifier_web import consumer_installation as setup, consumer_wsl as wsl
from amplifier_web import consumer_setup, deployment_service as services

pytestmark = pytest.mark.skipif(os.name == 'nt', reason='Linux-side WSL owner; Windows COM has a separate native trial')


def test_native_failure_retains_operation_and_exact_error_without_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(wsl.shutil, 'which', lambda name: '/mnt/c/Windows/powershell.exe')
    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=1, stdout=json.dumps({'schemaVersion': 1, 'error': 'not confirmed',
            'phase': 'registration', 'hresult': -2147024894, 'detail': 'Fixture native failure'}).encode())
    monkeypatch.setattr(wsl.subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='registration') as failure:
        wsl.call({'op': 'register'})
    assert 'Fixture native failure' in str(failure.value) and len(calls) == 1


def test_adopted_binding_reads_retained_home_without_relocating_history(tmp_path, monkeypatch):
    root = tmp_path / 'new-package'; root.mkdir()
    locations = {key: str(tmp_path / ('existing-' + key))
                 for key in ('home', 'shared', 'ownership', 'workspace')}
    setup._write(root / setup.RECORD, {'paths': locations})
    monkeypatch.setenv('WSL_DISTRO_NAME', 'Existing Ubuntu')
    monkeypatch.setattr(wsl.sys, 'platform', 'linux')
    read_text = Path.read_text
    monkeypatch.setattr(Path, 'read_text', lambda path, *args, **kwargs:
                        'microsoft-standard-WSL2' if str(path) == '/proc/sys/kernel/osrelease'
                        else read_text(path, *args, **kwargs))
    seen = []
    def record(home):
        seen.append(home)
        return {'launcher': str(root / 'bin/amplifier-unified'),
                'network': {'installationId': 'a' * 32}}
    monkeypatch.setattr(setup, 'record', record)
    result = wsl.binding(root)
    assert seen == [Path(locations['home'])]
    assert result['distro'] == 'Existing Ubuntu'
    assert result['launcher'] == str(root / 'bin/amplifier-unified')
    assert not (root / 'app').exists()


@pytest.fixture
def installed(tmp_path, monkeypatch):
    locations = {key: tmp_path / ('retained-' + key)
                 for key in ('home', 'shared', 'ownership', 'workspace')}
    for folder in locations.values():
        folder.mkdir()
    setup._write(tmp_path / setup.RECORD, {'paths': {key: str(path) for key, path in locations.items()}})
    value = {'installationId': 'a' * 32, 'distro': 'My Ubuntu', 'user': 'alice', 'uid': 1000,
             'launcher': str(tmp_path / 'Amplifier Host/bin/amplifier-unified')}
    monkeypatch.setattr(wsl, 'binding', lambda root: value)
    def managed(home):
        assert home == locations['home'], 'Adoption keeps its original service data home'
        return True
    monkeypatch.setattr(services, 'managed', managed)
    calls = []
    windows = {'sid': 'S-1-5-21-123-456-789-1000', 'system': 'C:\\Windows\\System32'}
    def invoke(payload):
        calls.append(payload)
        if payload['op'] == 'probe':
            return windows
        return {'schemaVersion': 1, 'registered': payload['op'] != 'remove', 'state': 'keepalive-stopped',
                'helper': 'C:\\Users\\alice\\AppData\\Local\\Amplifier\\WSL\\AmplifierWSL.ps1',
                'hostReady': False, 'alwaysOn': False}
    monkeypatch.setattr(wsl, 'call', invoke)
    return tmp_path, value, windows, calls


def test_task_uses_exact_distro_account_launcher_without_restart_or_elevation(installed):
    _, value, windows, _ = installed
    root = ET.fromstring(wsl.task_xml(value, windows))
    ns = {'s': wsl.NAMESPACE}
    command = root.findtext('s:Actions/s:Exec/s:Command', namespaces=ns)
    args = root.findtext('s:Actions/s:Exec/s:Arguments', namespaces=ns)
    assert command == 'C:\\Windows\\System32\\wsl.exe'
    assert '--distribution "My Ubuntu" --user alice --exec ' in args
    assert value['launcher'] in args and args.endswith('--consumer-wsl-keepalive')
    assert root.findtext('s:Principals/s:Principal/s:LogonType', namespaces=ns) == 'InteractiveToken'
    assert root.findtext('s:Principals/s:Principal/s:RunLevel', namespaces=ns) == 'LeastPrivilege'
    assert root.find('s:Settings/s:RestartOnFailure', ns) is None
    assert root.find('s:Triggers/s:BootTrigger', ns) is None


def test_register_and_repeat_keep_same_binding_and_explicit_start(installed):
    root, value, windows, calls = installed
    result = wsl.configure(root, 'register')
    assert [call['op'] for call in calls] == ['probe', 'register', 'start']
    assert result['registered'] and result['alwaysOn'] is False and result['hostReady'] is False
    saved = setup._read(root / wsl.RECORD)
    assert saved == {'binding': value, 'sid': windows['sid'], 'enabled': True}
    calls.clear()
    wsl.configure(root, 'register')
    assert setup._read(root / wsl.RECORD) == saved
    assert [call['op'] for call in calls] == ['probe', 'register', 'start']


def test_unknown_register_does_not_enable_a_new_keepalive(installed, monkeypatch):
    root, _, windows, _ = installed
    def invoke(payload):
        if payload['op'] == 'probe':
            return windows
        raise TimeoutError('unknown external effect')
    monkeypatch.setattr(wsl, 'call', invoke)
    with pytest.raises(TimeoutError):
        wsl.configure(root, 'register')
    assert setup._read(root / wsl.RECORD)['enabled'] is False


def test_other_binding_is_not_adopted_or_started(installed):
    root, value, windows, calls = installed
    setup._write(root / wsl.RECORD, {'binding': {**value, 'user': 'bob'}, 'sid': windows['sid'], 'enabled': True})
    with pytest.raises(ValueError, match='different installation or account'):
        wsl.configure(root, 'register')
    assert [call['op'] for call in calls] == ['probe']


def test_status_is_read_only_and_remove_disables_keeper_before_task_mutation(installed, monkeypatch):
    root, value, windows, calls = installed
    setup._write(root / wsl.RECORD, {'binding': value, 'sid': windows['sid'], 'enabled': True})
    before = (root / wsl.RECORD).read_bytes()
    result = wsl.configure(root, 'status')
    assert (root / wsl.RECORD).read_bytes() == before
    assert [call['op'] for call in calls] == ['probe', 'status']
    assert result['windowsStatusCommand'][-4:] == ['-Action', 'status', '-Installation', value['installationId']]
    original = wsl.call
    def invoke(payload):
        if payload['op'] in {'status', 'remove'}:
            assert setup._read(root / wsl.RECORD)['enabled'] is False
        return original(payload)
    monkeypatch.setattr(wsl, 'call', invoke)
    calls.clear()
    result = wsl.configure(root, 'remove')
    assert not result['registered']
    assert [call['op'] for call in calls] == ['probe', 'status', 'remove']


@pytest.mark.parametrize('ending', ['service-stopped', 'disabled', 'identity-changed'])
async def test_keepalive_exits_without_restarting_after_shutdown(installed, monkeypatch, ending):
    root, value, windows, calls = installed
    setup._write(root / wsl.RECORD, {'binding': value, 'sid': windows['sid'], 'enabled': True})
    starts, observations = [], []
    async def start(path):
        starts.append(path)
        return {'ready': True}
    monkeypatch.setattr(consumer_setup, 'start_installed', start)
    def status(command, **kwargs):
        observations.append(command)
        return SimpleNamespace(returncode=0 if len(observations) == 1 or ending != 'service-stopped' else 3)
    monkeypatch.setattr(wsl.subprocess, 'run', status)
    async def idle(_):
        if ending != 'service-stopped':
            changed = {'binding': value, 'sid': windows['sid'], 'enabled': ending != 'disabled'}
            if ending == 'identity-changed':
                changed['binding'] = {**value, 'user': 'bob'}
            setup._write(root / wsl.RECORD, changed)
    await asyncio.wait_for(wsl.keepalive(root, sleep=idle), timeout=2)
    assert starts == [root]
    assert (root / 'retained-ownership/wsl-keepalive.lock').exists()
    assert not (root / 'ownership').exists()
    assert len(observations) == (2 if ending == 'service-stopped' else 1)
    assert all(command == ['systemctl', '--user', 'is-active', '--quiet', services.UNIT_NAME] for command in observations)
    assert not calls  # no Windows retry, distro command or task restart


async def test_disabled_keepalive_does_not_start_service(installed, monkeypatch):
    root, value, windows, _ = installed
    setup._write(root / wsl.RECORD, {'binding': value, 'sid': windows['sid'], 'enabled': False})
    monkeypatch.setattr(consumer_setup, 'start_installed', lambda *args: pytest.fail('Explicit disable stays in place'))
    await wsl.keepalive(root)


@pytest.mark.parametrize('option', ['--foreground', '--no-start'])
def test_installer_rejects_conflicting_windows_startup_before_effects(monkeypatch, option):
    entry = runpy.run_path(str(Path(__file__).parents[1] / 'packaging/consumer/linux/setup.py'))
    monkeypatch.setenv('WSL_DISTRO_NAME', 'My Ubuntu')
    monkeypatch.setattr(os, 'getuid', lambda: 1000)
    with pytest.raises(ValueError, match='background operation'):
        entry['main'](['--windows-sign-in', '--headless', option])


@pytest.mark.parametrize('outcome', ['success', 'timeout', 'malformed', 'not-confirmed', 'stopped'])
def test_installer_preserves_installed_host_but_requires_confirmed_windows_startup(tmp_path, monkeypatch, capsys, outcome):
    entry = runpy.run_path(str(Path(__file__).parents[1] / 'packaging/consumer/linux/setup.py'))
    scope = entry['main'].__globals__
    monkeypatch.setitem(scope, '__file__', str(tmp_path / 'setup.py'))
    monkeypatch.setitem(scope, 'browser_guidance', lambda result: {'guide': str(tmp_path / 'guide.html')})
    monkeypatch.setenv('WSL_DISTRO_NAME', 'My Ubuntu')
    monkeypatch.setattr(os, 'getuid', lambda: 1000)
    machine = entry['platform'].machine().lower()
    machine = {'arm64': 'aarch64', 'amd64': 'x86_64'}.get(machine, machine)
    (tmp_path / 'delivery.json').write_text(json.dumps({'target': 'linux-' + machine, 'version': '1.0',
        'revision': 'a' * 40, 'delivery': {'sha256': 'b' * 64, 'manifestSha256': 'c' * 64}}))
    monkeypatch.setattr(runpy, 'run_path', lambda *args: {'stage_archive': lambda *args, **kwargs: {'python': 'included-python'}})
    commands = []
    host = {'schemaVersion': 1, 'ok': True, 'status': 'ready', 'launcher': str(tmp_path / 'installed/bin/amplifier-unified'),
            'service': {'ready': True}, 'network': {'origin': 'https://localhost:8941'}}
    if outcome == 'stopped':
        host.update(status='installed', service={'requested': False, 'ready': False})
    monkeypatch.setitem(scope, 'perform_setup', lambda *args: dict(host))
    def run(command, **kwargs):
        commands.append(command)
        assert command[-2:] == ['--consumer-wsl-startup', 'register']
        if outcome == 'timeout':
            raise subprocess.TimeoutExpired(command, 90)
        result = {'schemaVersion': 1, 'registered': outcome == 'success'}
        return SimpleNamespace(returncode=0, stdout='not JSON' if outcome == 'malformed' else json.dumps(result))
    monkeypatch.setattr(subprocess, 'run', run)
    result_file = tmp_path / 'result.json'
    code = entry['main'](['--headless', '--windows-sign-in', '--destination', str(tmp_path / 'installed'),
                          '--result', str(result_file)])
    result = json.loads(result_file.read_bytes())
    assert result['service']['ready'] is (outcome != 'stopped')
    assert len(commands) == (0 if outcome == 'stopped' else 1)  # no retry, cleanup or browser launch
    if outcome == 'success':
        assert code == 0 and result['windowsStartup']['registered'] is True
    elif outcome == 'stopped':
        assert code == 1 and result['windowsStartup'] == {'registered': False, 'outcome': 'not-requested'}
        assert 'remains stopped' in capsys.readouterr().err
    else:
        assert code == 1 and result['windowsStartup'] == {'registered': None, 'outcome': 'unknown'}
        assert 'host is installed' in capsys.readouterr().err
