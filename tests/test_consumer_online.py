from unittest.mock import AsyncMock
import hashlib
import json
import errno
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_online, consumer_online_setup
from amplifier_web import consumer_setup_operations as operations
from test_consumer_setup_operations import selected, privacy_request  # noqa: F401
from test_consumer_setup_discovery import account, script  # noqa: F401
from test_consumer_installation import delivery  # noqa: F401


@pytest.mark.skipif(os.name == "nt", reason="POSIX discovery")
@pytest.mark.parametrize("name", ["amplifier", "amplifier-unified", "amplifier-host"])
def test_default_folder_is_not_ownership_or_permission_for_a_parallel_install(account, name):
    from amplifier_web import consumer_setup_discovery
    root = account / ".local/share" / name
    root.mkdir(parents=True)
    foreign = root / "foreign.txt"
    foreign.write_text("keep this")
    destination = consumer_online.default_destination()
    assert destination == root
    found = consumer_setup_discovery.discover(destination)
    assert found["kind"] == "blocked" and not found["selection"]
    assert foreign.read_text() == "keep this"
    assert sorted(path.name for path in root.parent.iterdir()) == [name]


def offered(request, *, kind="fresh", status="available", channel="recommended", privacy=False):
    found = {"schemaVersion": 1, "ok": True, "kind": kind, "status": status,
             "selection": {"schemaVersion": 1, "identity": "a" * 64}, "channel": channel}
    if privacy:
        found['sharedFolderPrivacy'] = {'path': '/owned/shared', 'mode': '0o775'}
    if request["action"] != "plan":
        return found
    return consumer_online_setup.plan_result(request, found, {"test": "original"}, None)


@pytest.mark.parametrize("response,exit_code", [
    ({"schemaVersion": 1, "ok": True, "status": "installed"}, 0),
    ({"schemaVersion": 1, "ok": False, "status": "unknown"}, 1),
])
def test_backend_keeps_its_result_after_multiple_valid_phases(monkeypatch, tmp_path, response, exit_code):
    # Both backend phases fit their own 1800-second bounds; their sum does not.
    phase_seconds = (1500, 600)

    def completed(command, **kwargs):
        budget = kwargs.get("timeout")
        if budget is not None and sum(phase_seconds) > budget:
            raise subprocess.TimeoutExpired(command, budget)
        return subprocess.CompletedProcess(command, exit_code, json.dumps(response), "")

    monkeypatch.setattr(consumer_online.subprocess, "run", completed)
    request = {"schemaVersion": 1, "action": "install"}
    assert consumer_online._backend(tmp_path / "python", request, tmp_path / "request.json") == response


@pytest.mark.skipif(os.name != 'nt', reason='Actual Windows temporary-directory long-path cleanup')
@pytest.mark.parametrize('failure', ['returned', 'raised'])
def test_windows_setup_cleanup_keeps_original_plan_failure_with_long_payload(
        bootstrap_inputs, monkeypatch, tmp_path, capsys, failure):
    owned = tmp_path / 'setup-temporary'
    owned.mkdir()
    monkeypatch.setattr(consumer_online.tempfile, 'tempdir', str(owned))
    stages = []

    def native(path):
        return Path('\\\\?\\' + str(path))

    def prepare(selection, folder):
        assert not str(folder).startswith('\\\\?\\')
        stages.append(folder)
        leaf = folder / ('nested-package/' * 18) / 'module.py'
        native(leaf.parent).mkdir(parents=True)
        native(leaf).write_bytes(b'original sealed payload member')
        try:
            leaf.read_bytes()
        except OSError as error:
            assert error.winerror in (3, 206) or error.errno == 2
        else:
            pytest.skip('This Windows process accepts ordinary paths above 260 characters')
        return tmp_path, {'python': str(folder / 'python.exe'), 'directory': str(folder)}

    calls = []
    def backend(python, request, request_path):
        calls.append(request['action'])
        if request['action'] == 'discover':
            return offered(request)
        assert request['action'] == 'plan'
        if failure == 'raised':
            raise PermissionError(errno.EACCES, 'private plan failure')
        return {'schemaVersion': 1, 'ok': False, 'status': 'unknown', 'message': 'Original plan refusal'}

    monkeypatch.setattr(consumer_online, '_prepare', prepare)
    monkeypatch.setattr(consumer_online, '_backend', backend)
    try:
        assert consumer_online.main(bootstrap_inputs) == 1
        result = json.loads(capsys.readouterr().out)
        assert result['failurePhase'] == 'plan'
        if failure == 'raised':
            assert result['errorType'] == 'PermissionError' and result['osError'] == 'EACCES'
        else:
            assert result['status'] == 'unknown' and result['message'] == 'Original plan refusal'
        assert calls == ['discover', 'plan']
        assert len(stages) == 1 and list(owned.iterdir()) == []
    finally:
        # Remove only this fixture's tree even when testing the old cleanup.
        shutil.rmtree(native(owned))


@pytest.mark.skipif(os.name == "nt", reason="POSIX temporary-directory aliases")
@pytest.mark.parametrize("saved_channel", ["recommended", "preview"])
@pytest.mark.parametrize("discovery_status", ["ready", "repair-available"])
def test_online_setup_composes_under_an_aliased_system_temp(monkeypatch, tmp_path, saved_channel, discovery_status):
    from test_consumer_composition import selected as package

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    app, runtime, manifest, recipe, _, _ = package(inputs, target="darwin-aarch64")
    physical = tmp_path.resolve() / "private-tmp"
    physical.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(physical, target_is_directory=True)
    # The composition boundary must still reject a caller-supplied linked parent.
    with pytest.raises(ValueError, match="Composition parent cannot contain links"):
        consumer_online.compose(app, runtime, manifest, alias / "unsafe", recipe=recipe)

    monkeypatch.setattr(consumer_online.tempfile, "tempdir", str(alias))
    monkeypatch.setattr(consumer_online.channels, "resolve", lambda channel: {
        "channel": channel, "recipe": recipe, "artifact": recipe["application"]})

    def download(_, folder):
        folder.mkdir()
        for original, name in ((app, "application.zip"), (runtime, "runtime.zip"),
                               (manifest, "manifest.json")):
            shutil.copyfile(original, folder / name)
        return folder

    monkeypatch.setattr(consumer_online.channels, "download", download)
    calls = []

    def backend(python, request, request_path):
        # Real composition has completed before discovery or installation is called.
        assert Path(python).is_file()
        assert Path(python).resolve() == Path(python)
        assert Path(python).is_relative_to(physical)
        calls.append(dict(request))
        if request["action"] == "discover":
            return {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": discovery_status,
                    "channel": saved_channel}
        if request["action"] == "plan":
            return offered(request, kind="consumer", status=discovery_status, channel=saved_channel)
        assert request['yes'] is True and request['repair'] is True
        return {"schemaVersion": 1, "ok": True, "status": "installed"}

    monkeypatch.setattr(consumer_online, "_backend", backend)
    destination = str(tmp_path / "existing-installation")
    result = consumer_online.install(SimpleNamespace(channel=None, destination=destination,
        yes=True, json=True, repair=True, adopt_existing=False, make_shared_private=False,
        no_start=False, no_open=True))
    assert result["status"] == "installed" and result["channel"] == saved_channel
    assert [call["action"] for call in calls] == ["discover", "plan", "install"]
    assert all(call["destination"] == destination for call in calls)
    assert alias.is_symlink() and list(physical.iterdir()) == []


async def test_reopening_unknown_setup_never_activates(monkeypatch):
    found = {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": "unknown", "operation": {"id": "a" * 32}}
    monkeypatch.setattr(operations, "discover", AsyncMock(return_value=found))
    monkeypatch.setattr(operations, '_handle', lambda _: (None, {'releaseChannel': 'recommended'}))
    monkeypatch.setattr(operations, "prepare", AsyncMock(side_effect=AssertionError("must not prepare")))
    result = await consumer_online_setup.run({"schemaVersion": 1, "action": "install", "destination": "/owned",
        "channel": "recommended", "yes": True})
    assert result["status"] == "unknown"


async def test_setup_offer_is_required_and_privacy_is_separate(monkeypatch):
    found = {"schemaVersion": 1, "ok": True, "kind": "script", "status": "available", "sharedFolderPrivacy": {"path": "/owned/shared"}}
    monkeypatch.setattr(operations, "discover", AsyncMock(return_value=found))
    monkeypatch.setattr(operations, "prepare", AsyncMock(side_effect=AssertionError("must not prepare")))
    value = {"schemaVersion": 1, "action": "install", "destination": "/owned", "channel": "recommended"}
    assert (await consumer_online_setup.run(value))["status"] == "confirmation-required"
    result = await consumer_online_setup.run({**value, "yes": True})
    assert result["status"] == "confirmation-required" and "private" in result["message"]


def test_json_result_is_one_private_new_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(consumer_online, "install", lambda args: {"schemaVersion": 1, "ok": True, "status": "installed"})
    result = tmp_path / "result.json"
    assert consumer_online.main(["--yes", "--json", "--result-file", str(result)]) == 0
    assert result.read_text() == capsys.readouterr().out
    original = result.read_bytes()
    assert consumer_online.main(["--yes", "--json", "--result-file", str(result)]) == 1
    output = capsys.readouterr()
    outcome = json.loads(output.out)
    assert outcome['ok'] is True and outcome['status'] == 'installed'
    assert outcome['resultFileError']['failurePhase'] == 'result-write'
    assert outcome['resultFileError']['osError'] == 'EEXIST'
    assert output.err.startswith('AmplifierSetupFailure|result-write|')
    assert result.read_bytes() == original


@pytest.mark.parametrize("status", ["unknown", "waiting", "confirmation-required"])
def test_unfinished_setup_is_not_exit_success(monkeypatch, status):
    monkeypatch.setattr(consumer_online, "install", lambda args: {"schemaVersion": 1, "ok": True, "status": status})
    assert consumer_online.main(["--json"]) == 2


async def test_explicit_reopen_continues_only_same_known_prepared_release(selected):
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {'schemaVersion': 1, 'action': 'install', 'destination': str(root),
             'channel': 'preview', 'yes': True, 'noOpen': True,
             **{key: request[key] for key in ('version', 'revision', 'delivery')}}
    changed = await consumer_online_setup.run({**value, 'revision': '0' * 40})
    assert changed['status'] == 'prepared'
    assert changed['channel'] == 'preview'
    result = await consumer_online_setup.run(value)
    assert result['status'] == 'installed'
    assert result['operation'] == prepared['operation']
    assert len(calls) == 2


@pytest.fixture
def bootstrap_inputs(monkeypatch, tmp_path):
    if hasattr(os, 'getuid'):
        monkeypatch.setattr(consumer_online.os, 'getuid', lambda: tmp_path.stat().st_uid)
    recipe = {'version': '1.2.3', 'revision': 'a' * 40, 'target': 'windows-x86_64', 'sequence': 3}
    selection = {'channel': 'recommended', 'recipe': recipe, 'artifact': {'url': 'unused'}}
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda _: selection)
    monkeypatch.setattr(consumer_online.channels, 'delivery', lambda _: {})
    monkeypatch.setattr(consumer_online, '_prepare', lambda *args:
                        (tmp_path, {'python': str(tmp_path / 'python'), 'directory': str(tmp_path)}))
    return ['--yes', '--json', '--destination', str(tmp_path / 'installed'),
            '--result-file', str(tmp_path / 'result.json')]


@pytest.fixture
def complete_inputs(monkeypatch, tmp_path):
    from scripts.package_consumer_archive import seal
    from test_consumer_bundles import fixture_bundle

    if sys.platform != 'linux':
        pytest.skip('Complete Ubuntu setup uses the Linux installation owner')
    folder, manifest, checksum = fixture_bundle(tmp_path)
    package = seal(folder, tmp_path / 'complete', expected_sha256=checksum, target=manifest['target'])
    monkeypatch.setattr(consumer_online.sys, 'platform', 'linux')
    monkeypatch.setattr(consumer_online.channels, 'target', lambda: manifest['target'])
    if hasattr(os, 'getuid'):
        monkeypatch.setattr(consumer_online.os, 'getuid', lambda: tmp_path.stat().st_uid)
    for name in ('resolve', 'download', '_open'):
        monkeypatch.setattr(consumer_online.channels, name, lambda *a, **kw: pytest.fail('Complete setup must not acquire online inputs'))
    arguments = ['--host-archive', package['archive'], '--host-archive-sha256', package['sha256'],
                 '--host-manifest-sha256', checksum, '--yes', '--json', '--no-open', '--native-client',
                 '--destination', str(tmp_path / 'installed')]
    return manifest, package, arguments


@pytest.mark.parametrize('repair,stopped', [(False, False), (True, False), (True, True)])
def test_complete_native_setup_reuses_confirmed_backend_and_preserves_channel(
        complete_inputs, monkeypatch, tmp_path, capsys, repair, stopped):
    import asyncio
    from amplifier_web import consumer_browser_setup, release_channel_settings, consumer_setup

    manifest, package, arguments = complete_inputs
    home = tmp_path / 'data'
    home.mkdir(mode=0o700)
    protected = home / 'keep'
    protected.write_bytes(b'person-owned data')
    preference = 'preview' if repair else None
    found = {'schemaVersion': 1, 'ok': True, 'kind': 'consumer' if repair else 'fresh',
             'status': 'installed' if repair else 'available', 'home': str(home) if repair else None,
             'root': str(tmp_path / 'installed'), 'selection': {'schemaVersion': 1, 'identity': 'a' * 64}}
    monkeypatch.setattr(operations, 'discover', AsyncMock(return_value=found))
    monkeypatch.setattr(operations, 'online_confirmation', lambda _: {'original': 'authority'})
    monkeypatch.setattr(release_channel_settings, 'read_saved', lambda _: preference)
    monkeypatch.setattr(consumer_online_setup, '_posix_current', lambda *a: {'version': manifest['version']} if repair else None)
    operation = {'id': 'b' * 32, 'root': found['root']}
    requests, finished = [], []

    async def prepare(request):
        payload = {key: request[key] for key in ('schemaVersion', 'archive', 'destination', 'delivery', 'revision', 'version', 'target')}
        consumer_setup.request(payload)  # The ordinary complete-delivery contract.
        requests.append(request)
        return {'status': 'prepared', 'canActivate': True, 'operation': operation}

    monkeypatch.setattr(operations, 'prepare', prepare)
    activated = {'schemaVersion': 1, 'ok': True, 'status': 'installed' if stopped else 'ready',
                 'operation': operation, 'service': {'requested': not stopped, 'ready': not stopped}}
    activate = AsyncMock(return_value=activated)
    monkeypatch.setattr(operations, 'activate', activate)

    def finish(result, **options):
        finished.append(options)
        return {**result, 'nativeClient': options['native_client']}

    monkeypatch.setattr(consumer_browser_setup, 'finish', finish)
    calls = []
    def backend(python, request, path):
        assert Path(python).is_file()  # Real full-inventory staging precedes every backend call.
        assert Path(python).read_bytes() == b'fixture executable, never invoked'
        calls.append(request['action'])
        return asyncio.run(consumer_online_setup.run(request))
    monkeypatch.setattr(consumer_online, '_backend', backend)
    if repair:
        arguments += ['--repair', '--adopt-existing', '--existing-home', str(home)]
    if stopped:
        arguments.append('--no-start')
    assert consumer_online.main(arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == ['discover', 'plan', 'install'] and activate.await_count == 1
    assert result['nativeClient'] is True and result['operation'] == operation
    assert result['channel'] == (preference or 'recommended') and 'release' not in result
    assert result['completeHost'] == {'version': manifest['version'], 'revision': manifest['source'],
        'target': manifest['target'], 'sha256': package['sha256'], 'manifestSha256': package['manifestSha256']}
    assert requests[0]['archive'] == package['archive'] and requests[0]['selection'] == found['selection']
    assert requests[0]['releaseChannel'] == (preference or 'recommended')
    assert requests[0].get('startup') is (False if stopped else None)
    assert finished == [{'no_open': True, 'native_client': True}]
    assert protected.read_bytes() == b'person-owned data' and preference == ('preview' if repair else None)


@pytest.mark.parametrize('failure', ['missing', 'corrupt', 'invalid-zip', 'manifest', 'target', 'linked', 'hardlink', 'partial', 'channel'])
def test_complete_setup_invalid_media_never_reaches_backend_or_network(
        complete_inputs, monkeypatch, tmp_path, capsys, failure):
    manifest, package, arguments = complete_inputs
    archive = Path(package['archive'])
    if failure == 'missing':
        archive.unlink()
    elif failure == 'corrupt':
        archive.write_bytes(b'changed')
    elif failure == 'invalid-zip':
        import hashlib
        archive.write_bytes(b'not a ZIP')
        arguments[arguments.index('--host-archive-sha256') + 1] = hashlib.sha256(archive.read_bytes()).hexdigest()
    elif failure == 'manifest':
        arguments[arguments.index('--host-manifest-sha256') + 1] = '0' * 64
    elif failure == 'target':
        monkeypatch.setattr(consumer_online.channels, 'target', lambda: 'linux-x86_64')
    elif failure == 'linked':
        link = tmp_path / 'linked.zip'
        link.symlink_to(archive)
        arguments[arguments.index('--host-archive') + 1] = str(link)
    elif failure == 'hardlink':
        (tmp_path / 'second-name.zip').hardlink_to(archive)
    elif failure == 'partial':
        offset = arguments.index('--host-archive-sha256')
        del arguments[offset:offset + 2]
    elif failure == 'channel':
        arguments += ['--channel', 'experimental']
    monkeypatch.setattr(consumer_online, '_backend', lambda *a: pytest.fail('Invalid media must not execute code'))
    assert consumer_online.main(arguments) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['ok'] is False and not (tmp_path / 'installed').exists()


def test_complete_setup_keeps_unknown_original_operation_without_replay(complete_inputs, monkeypatch, capsys):
    _, _, arguments = complete_inputs
    result = {'schemaVersion': 1, 'ok': True, 'status': 'unknown', 'operation': {'id': 'c' * 32}}
    calls = []
    def backend(python, request, path):
        assert Path(python).is_file()
        calls.append(request['action'])
        return result
    monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(arguments) == 2
    assert json.loads(capsys.readouterr().out) == {**result, 'failurePhase': 'discover'}
    assert calls == ['discover']


@pytest.fixture
def windows_complete_media(tmp_path, monkeypatch):
    from scripts.package_consumer_archive import seal
    from tests.test_windows_packaged_host import payload
    from amplifier_web import consumer_bundles
    folder = tmp_path / 'windows-host'
    payload(folder, '2.0.0', 'd' * 40)
    backend = folder / 'python/Lib/site-packages/amplifier_web/windows_consumer_desktop.py'
    backend.write_bytes(b'# fixture native-selection backend')
    backend.chmod(0o644)
    manifest = json.loads((folder / 'bundle.json').read_bytes())
    manifest['files'].append({'path': backend.relative_to(folder).as_posix(), 'size': backend.stat().st_size,
        'mode': 0o644, 'sha256': hashlib.sha256(backend.read_bytes()).hexdigest()})
    (folder / 'bundle.json').write_text(json.dumps(manifest))
    selected = seal(folder, tmp_path / 'windows-media',
        expected_sha256=consumer_bundles.manifest_digest(folder), target='windows-x86_64')
    monkeypatch.setattr(consumer_online, 'sys', SimpleNamespace(platform='win32', stdin=sys.stdin, stderr=sys.stderr))
    monkeypatch.setattr(consumer_online.channels, 'target', lambda: 'windows-x86_64')
    if hasattr(os, 'getuid'):
        monkeypatch.setattr(consumer_online.os, 'getuid', lambda: tmp_path.stat().st_uid)
    for name in ('resolve', 'download', '_open'):
        monkeypatch.setattr(consumer_online.channels, name, lambda *a, **kw: pytest.fail('Complete media must not acquire software'))
    arguments = ['--host-archive', selected['archive'], '--host-archive-sha256', selected['sha256'],
        '--host-manifest-sha256', selected['manifestSha256'], '--destination', str(tmp_path / 'installed'),
        '--yes', '--json', '--windows-desktop', str(tmp_path / 'selected-native'),
        '--windows-desktop-sha256', 'b' * 64]
    return selected, arguments


@pytest.mark.parametrize('repair,stopped', [(False, False), (True, False), (True, True)])
def test_complete_windows_reader_preserves_backend_channel_and_start_intent(
        windows_complete_media, monkeypatch, capsys, repair, stopped):
    from amplifier_web import consumer_bundles, consumer_updates
    selected, arguments = windows_complete_media
    saved_channel = 'experimental' if repair else 'recommended'
    calls = []
    def backend(python, value, request_path):
        manifest = consumer_bundles.validate_bundle(Path(python).parent.parent,
            expected_sha256=selected['manifestSha256'], target='windows-x86_64')
        assert manifest['source'] == selected['source']
        calls.append(dict(value))
        if value['action'] != 'install':
            return offered(value, kind='consumer' if repair else 'fresh',
                           status='installed' if repair else 'available', channel=saved_channel)
        assert value['confirmation'] and value['selection']['identity']
        consumer_updates.validate_delivery(value['delivery'], version=value['version'], target=value['target'])
        assert value['delivery']['sha256'] == selected['sha256']
        return {'schemaVersion': 1, 'ok': True, 'status': 'installed' if stopped else 'ready'}
    monkeypatch.setattr(consumer_online, '_backend', backend)
    if repair: arguments.append('--repair')
    if stopped: arguments.append('--no-start')
    assert consumer_online.main(arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['channel'] == saved_channel and result['completeHost']['revision'] == selected['source']
    assert [call['action'] for call in calls] == ['discover', 'plan', 'install']
    assert calls[-1]['channel'] == saved_channel and calls[-1]['repair'] is repair
    assert calls[-1].get('startup') is (False if stopped else None)
    assert calls[-1]['windowsDesktop'] == {'directory': str(Path(selected['archive']).parents[1] / 'selected-native'), 'sha256': 'b' * 64}
    assert 'nativeClient' not in calls[-1]  # The Windows owner receives its existing native selection.


@pytest.mark.parametrize('change', ['archive', 'manifest', 'target', 'partial', 'channel', 'alias'])
def test_complete_windows_media_refuses_before_backend_or_network(windows_complete_media, monkeypatch, capsys, change):
    selected, arguments = windows_complete_media
    if change == 'archive': Path(selected['archive']).write_bytes(b'changed')
    elif change == 'manifest': arguments[arguments.index('--host-manifest-sha256') + 1] = '0' * 64
    elif change == 'target': monkeypatch.setattr(consumer_online.channels, 'target', lambda: 'windows-aarch64')
    elif change == 'partial':
        offset = arguments.index('--host-archive-sha256'); del arguments[offset:offset + 2]
    elif change == 'channel': arguments += ['--channel', 'preview']
    elif change == 'alias':
        alias = Path(selected['archive']).with_name('alias.zip'); alias.symlink_to(selected['archive'])
        arguments[arguments.index('--host-archive') + 1] = str(alias)
    monkeypatch.setattr(consumer_online, '_backend', lambda *a: pytest.fail('Invalid media must not execute the backend'))
    assert consumer_online.main(arguments) == 1
    assert json.loads(capsys.readouterr().out)['ok'] is False
    assert not (Path(selected['archive']).parents[1] / 'installed').exists()


@pytest.mark.parametrize('action', ['observe', 'remove-observe'])
def test_complete_media_supplies_existing_operation_backend_without_online_acquisition(
        complete_inputs, monkeypatch, tmp_path, action):
    _, package, _ = complete_inputs
    args = SimpleNamespace(channel=None, host_archive=Path(package['archive']),
        host_archive_sha256=package['sha256'], host_manifest_sha256=package['manifestSha256'],
        result_file=None, _pipe_result_directory=None)
    request = {'action': action}
    calls = []
    def backend(python, value, path, **options):
        assert Path(python).is_file()
        calls.append((value, options))
        return {'schemaVersion': 1, 'ok': True, 'status': 'observed'}
    monkeypatch.setattr(consumer_online, '_backend', backend)
    result = (consumer_online._operation(args, request, lambda: None) if action == 'observe'
              else consumer_online._remove(args, request))
    assert result['status'] == 'observed'
    assert calls == [(request, {'operation_mode': True} if action == 'observe' else {})]


@pytest.fixture
def repair_entry(bootstrap_inputs, monkeypatch, tmp_path):
    if os.name != 'posix':
        pytest.skip('Bound shell Repair is a POSIX entry')
    home = tmp_path.resolve() / 'existing-data'
    home.mkdir(mode=0o700)
    original = {'kind': 'consumer', 'status': 'installed', 'root': str(tmp_path / 'installed'),
                'home': str(home), 'operation': None,
                'selection': {'schemaVersion': 1, 'identity': 'a' * 64}}
    calls, changes = [], {}
    recipe = {'version': '1.2.3', 'revision': 'a' * 40, 'target': 'linux-aarch64', 'sequence': 3}
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda channel: {
        'channel': channel, 'recipe': recipe, 'artifact': {'url': 'unused'}})
    def backend(python, request, path):
        calls.append(dict(request))
        action = request['action']
        change = changes.get(action)
        if callable(change):
            change()
            change = None
        if action == 'install':
            return {'schemaVersion': 1, 'ok': True, 'status': 'installed'}
        result = {'schemaVersion': 1, 'ok': True, **original, 'channel': 'preview', **(change or {})}
        if action == 'plan':
            return consumer_online_setup.plan_result(request, result, {'test': 'original'}, None)
        return result
    monkeypatch.setattr(consumer_online, '_backend', backend)
    return home, original, calls, changes, [*bootstrap_inputs, '--repair', '--adopt-existing']


@pytest.mark.parametrize('no_start', [False, True])
def test_repair_entry_preserves_home_channel_and_start_intent(repair_entry, capsys, no_start):
    home, original, calls, _, arguments = repair_entry
    if no_start:
        arguments.append('--no-start')
    assert consumer_online.main(arguments, expected_home=home) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['channel'] == 'preview'
    assert [call['action'] for call in calls] == ['discover', 'plan', 'install']
    final = calls[-1]
    assert final['selection'] == original['selection']
    assert final['repair'] and final['adoptExisting']
    assert final['channel'] == 'preview'
    assert final.get('startup') is (False if no_start else None)
    assert final['makeSharedPrivate'] is False and 'privateFolderConsent' not in final


def test_native_repair_can_require_the_same_existing_home(repair_entry, capsys):
    home, original, calls, _, arguments = repair_entry
    assert consumer_online.main([*arguments, '--existing-home', str(home)]) == 0
    assert json.loads(capsys.readouterr().out)['channel'] == 'preview'
    assert calls[-1]['selection'] == original['selection']
    assert calls[-1]['repair'] is True and calls[-1]['adoptExisting'] is True


@pytest.mark.parametrize('omitted', ['--repair', '--adopt-existing'])
def test_existing_home_never_authorizes_a_fresh_install(repair_entry, monkeypatch, capsys, omitted):
    home, _, calls, _, arguments = repair_entry
    arguments.remove(omitted)
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda *_: pytest.fail('No acquisition'))
    assert consumer_online.main([*arguments, '--existing-home', str(home)]) == 1
    assert json.loads(capsys.readouterr().out)['failurePhase'] == 'validate'
    assert calls == []


def test_existing_home_cannot_be_overridden_by_another_entry(repair_entry, capsys):
    home, _, calls, _, arguments = repair_entry
    with pytest.raises(SystemExit) as refused:
        consumer_online.main([*arguments, '--existing-home', str(home)], expected_home=home)
    assert refused.value.code == 2 and calls == []
    capsys.readouterr()


@pytest.mark.parametrize('change', [
    {'kind': 'fresh'}, {'home': '/another-home'}, {'root': 'relative'}, {'selection': None},
])
def test_repair_entry_refuses_another_or_missing_installation_before_plan(repair_entry, capsys, change):
    home, _, calls, changes, arguments = repair_entry
    changes['discover'] = change
    assert consumer_online.main(arguments, expected_home=home) == 1
    assert json.loads(capsys.readouterr().out)['failurePhase'] == 'discover'
    assert [call['action'] for call in calls] == ['discover']


@pytest.mark.parametrize('change', [
    {'root': '/another-root'}, {'kind': 'script'}, {'home': '/another-home'},
    {'selection': {'schemaVersion': 1, 'identity': 'b' * 64}},
    {'operation': {'id': 'b' * 32, 'root': '/another-root'}},
])
def test_repair_entry_refuses_changed_discovery_before_confirmation(repair_entry, capsys, change):
    home, _, calls, changes, arguments = repair_entry
    changes['plan'] = change
    assert consumer_online.main(arguments, expected_home=home) == 1
    assert json.loads(capsys.readouterr().out)['failurePhase'] == 'plan'
    assert [call['action'] for call in calls] == ['discover', 'plan']


@pytest.mark.parametrize('moment', ['discover', 'plan', 'confirmation'])
def test_repair_entry_keeps_original_folder_pinned_through_confirmation(repair_entry, monkeypatch, capsys, moment):
    home, _, calls, changes, arguments = repair_entry
    def replace():
        home.rename(home.with_name('original-data'))
        home.mkdir(mode=0o700)
    if moment == 'confirmation':
        arguments.remove('--yes')
        arguments.remove('--json')
        monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
        monkeypatch.setattr('builtins.input', lambda _: (replace() or 'yes'))
    else:
        changes[moment] = replace
    assert consumer_online.main(arguments, expected_home=home) == 1
    capsys.readouterr()
    result = json.loads(Path(arguments[arguments.index('--result-file') + 1]).read_text())
    assert result['failurePhase'] == ('confirm' if moment == 'confirmation' else moment)
    assert all(call['action'] != 'install' for call in calls)
    assert home.with_name('original-data').is_dir()


@pytest.mark.parametrize('condition', ['missing', 'symlink', 'writable', 'foreign'])
def test_repair_entry_refuses_unowned_target_before_acquisition(repair_entry, monkeypatch, capsys, condition):
    home, _, calls, _, arguments = repair_entry
    if condition == 'missing':
        home.rmdir()
    elif condition == 'symlink':
        home.rmdir()
        home.symlink_to(home.parent, target_is_directory=True)
    elif condition == 'writable':
        home.chmod(0o775)
    else:
        monkeypatch.setattr(consumer_online.os, 'getuid', lambda: home.stat().st_uid + 1)
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda *_: pytest.fail('No acquisition'))
    assert consumer_online.main(arguments, expected_home=home) == 1
    assert json.loads(capsys.readouterr().out)['failurePhase'] == 'validate'
    assert calls == []


@pytest.mark.parametrize('phase', ['resolve', 'prepare', 'discover', 'plan', 'install'])
def test_bootstrap_reports_actual_phase_without_private_error_text(bootstrap_inputs, monkeypatch, tmp_path, capsys, phase):
    def fail(*args):
        raise PermissionError(errno.EACCES, 'secret-token=https://account:secret@private.example', '/private/person')

    if phase == 'resolve':
        monkeypatch.setattr(consumer_online.channels, 'resolve', fail)
    elif phase == 'prepare':
        monkeypatch.setattr(consumer_online, '_prepare', fail)
    else:
        def backend(python, request, path):
            if request['action'] == phase:
                fail()
            return offered(request)
        monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(bootstrap_inputs) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert json.loads((tmp_path / 'result.json').read_bytes()) == result
    assert result['failurePhase'] == phase and result['errorType'] == 'PermissionError'
    assert result['osError'] == 'EACCES'
    owner = {'prepare': 'prepare', 'resolve': '_selection'}.get(phase, '_install')
    assert result['failureLocation'].startswith(f'amplifier_web.consumer_online:{owner}:')
    assert output.err.startswith(f'AmplifierSetupFailure|{phase}|PermissionError|EACCES|')
    assert output.err.count('\n') == 1
    for private in ('secret-token', 'private.example', '/private/person'):
        assert private not in output.out + output.err


@pytest.mark.parametrize('action', ['discover', 'install'])
def test_backend_exception_facts_reach_bootstrap_log(bootstrap_inputs, monkeypatch, tmp_path, capsys, action):
    async def failed(value):
        raise PermissionError(errno.EACCES, 'private-message', '/private/file')
    monkeypatch.setattr(consumer_online_setup, 'run', failed)
    request = tmp_path / 'backend.json'
    request.write_text(json.dumps({'schemaVersion': 1, 'action': action}))
    assert consumer_online_setup.main(['--request', str(request)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['failurePhase'] == action and result['osError'] == 'EACCES'

    def child(command, **kwargs):
        body = json.loads(Path(command[-1]).read_bytes())
        response = result if body['action'] == action else offered(body)
        return subprocess.CompletedProcess(command, 1 if response is result else 0, json.dumps(response), 'private stderr')
    # Keep the real request/result subprocess boundary for the backend facts.
    monkeypatch.setattr(consumer_online.subprocess, 'run', child)
    assert consumer_online.main(bootstrap_inputs) == 1
    output = capsys.readouterr()
    forwarded = json.loads(output.out)
    assert all(forwarded[key] == result[key] for key in result)
    assert output.err.startswith(f'AmplifierSetupFailure|{action}|PermissionError|EACCES|')
    assert 'private' not in output.err


@pytest.mark.parametrize('value', [None, [], 'private-value', 'EACCES\nsecret', 'amplifier_web.x:fn:1|secret'])
def test_failure_log_projection_excludes_noncanonical_values(value):
    assert consumer_online._failure_line({'failurePhase': 'install', 'errorType': value,
        'osError': value, 'failureLocation': value, 'message': 'private', 'stdout': 'private'}) == (
        'AmplifierSetupFailure|install|-|-|-')
    assert consumer_online._failure_line({'failurePhase': value}) is None


def test_reporting_failure_keeps_prior_failed_outcome_and_never_replays(monkeypatch, tmp_path, capsys):
    calls = []
    original = {'schemaVersion': 1, 'ok': False, 'status': 'unknown', 'failurePhase': 'install',
                'operation': {'id': 'a' * 32}, 'errorType': 'RuntimeError'}
    def install(args):
        calls.append('install')
        return original
    monkeypatch.setattr(consumer_online, 'install', install)
    path = tmp_path / 'existing.json'
    path.write_text('earlier result')
    assert consumer_online.main(['--json', '--result-file', str(path)]) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert all(result[key] == value for key, value in original.items())
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert output.err.startswith('AmplifierSetupFailure|result-write|')
    assert path.read_text() == 'earlier result' and calls == ['install']


def test_human_entry_without_result_file_does_not_show_diagnostic_marker(monkeypatch, capsys):
    def failed(args):
        raise OSError(errno.EACCES, 'private-message')
    monkeypatch.setattr(consumer_online, 'install', failed)
    assert consumer_online.main(['--yes']) == 1
    output = capsys.readouterr()
    assert output.err == '' and 'private-message' not in output.out


@pytest.fixture
def pipe_exchange(bootstrap_inputs, monkeypatch, tmp_path):
    """Drive actual OS stdin/stdout pipes while keeping acquisition synthetic."""
    if os.name != 'posix':
        pytest.skip('Private confirmation pipes are a POSIX installer boundary.')
    import threading
    import sys
    tmp_path.chmod(0o700)
    acquired, requests = [], []
    recipe = {'version': '1.2.3', 'revision': 'a' * 40, 'target': 'windows-x86_64', 'sequence': 3}
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda chosen: {
        'channel': chosen, 'recipe': recipe, 'artifact': {'url': 'unused'}})
    def prepare(selection, folder):
        acquired.append(selection['recipe'])
        return tmp_path, {'python': str(tmp_path / 'python'), 'directory': str(tmp_path)}
    monkeypatch.setattr(consumer_online, '_prepare', prepare)
    def backend(python, value, request_path):
        requests.append(dict(value))
        if value['action'] == 'install':
            assert value['selection'] == {'schemaVersion': 1, 'identity': 'a' * 64}
            assert value['confirmation']['schemaVersion'] == 1
            return {'schemaVersion': 1, 'ok': True, 'status': 'installed'}
        return offered(value)
    monkeypatch.setattr(consumer_online, '_backend', backend)

    def exchange(decisions, *, saved_result=True):
        result_parent = tmp_path / 'pipe-results'
        result_parent.mkdir(mode=0o700)
        result_path = result_parent / 'pipe-result.json'
        choice_read, choice_write = os.pipe()
        frame_read, frame_write = os.pipe()
        frames, peer_errors = [], []
        def peer():
            try:
                with os.fdopen(frame_read, 'rb') as incoming, os.fdopen(choice_write, 'wb', buffering=0) as outgoing:
                    for line in incoming:
                        frame = json.loads(line)
                        frames.append(frame)
                        if frame['event'] == 'plan':
                            decision = decisions(frame, frames)
                            if decision is None:
                                outgoing.close()
                            else:
                                outgoing.write(decision if isinstance(decision, bytes) else
                                               (json.dumps(decision) + '\n').encode())
            except BaseException as error:
                peer_errors.append(error)
        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        original_in, original_out = sys.stdin, sys.stdout
        try:
            with os.fdopen(choice_read, 'r', encoding='utf-8') as incoming, os.fdopen(frame_write, 'w', encoding='utf-8') as outgoing:
                sys.stdin, sys.stdout = incoming, outgoing
                code = consumer_online.main(['--confirm-pipe', '--destination', str(tmp_path / 'installed'),
                                             '--result-file', str(result_path)])
        finally:
            sys.stdin, sys.stdout = original_in, original_out
        thread.join(5)
        assert not thread.is_alive() and not peer_errors
        result = json.loads(result_path.read_bytes()) if saved_result else frames[-1]['result']
        assert frames[-1] == {'schemaVersion': 1, 'event': 'result', 'result': result}
        return code, frames, result, requests, acquired
    return exchange


def answer(frame, decision='confirm', **extra):
    return {'schemaVersion': 1, 'token': frame['token'], 'decision': decision, **extra}


def test_private_pipe_reuses_matching_recipe_after_channel_choice_and_installs_once(pipe_exchange):
    def choose(frame, frames):
        return answer(frame, 'choose-channel', channel='preview') if len(frames) == 1 else answer(frame)
    code, frames, result, requests, acquired = pipe_exchange(choose)
    assert code == 0 and result['channel'] == 'preview'
    assert len(acquired) == 1
    assert [request['action'] for request in requests] == ['discover', 'plan', 'plan', 'install']
    assert [frame['channel'] for frame in frames[:-1]] == ['recommended', 'preview']
    assert frames[0]['token'] != frames[1]['token']


@pytest.mark.parametrize('eof', [False, True])
def test_private_pipe_cancel_and_eof_are_completed_no_effect_outcomes(pipe_exchange, eof):
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: None if eof else answer(frame, 'cancel'))
    assert code == 2 and result['ok'] is True and result['status'] == 'cancelled'
    assert result['operation'] is None
    assert [request['action'] for request in requests] == ['discover', 'plan']


@pytest.mark.parametrize('invalid', ['oversize', 'wrong-token', 'extra-key', 'wrong-type', 'partial', 'object-decision'])
def test_private_pipe_rejects_ambiguous_input_without_installing(pipe_exchange, invalid):
    def choice(frame, _):
        if invalid == 'oversize':
            return b'x' * 4097 + b'\n'
        if invalid == 'partial':
            return b'{}' + b'x' * 4095
        result = answer(frame)
        if invalid == 'wrong-token':
            result['token'] = '0' * 32
        elif invalid == 'extra-key':
            result['yes'] = True
        elif invalid == 'object-decision':
            result['decision'] = {'confirm': True}
        else:
            result['schemaVersion'] = True
        return result
    code, _, result, requests, _ = pipe_exchange(choice)
    assert code == 1 and result['status'] == 'failed'
    assert not any(request['action'] == 'install' for request in requests)


def test_old_plan_token_cannot_confirm_changed_channel(pipe_exchange):
    def choice(frame, frames):
        return (answer(frame, 'choose-channel', channel='preview') if len(frames) == 1 else
                answer(frames[0]))
    code, _, result, requests, _ = pipe_exchange(choice)
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert not any(request['action'] == 'install' for request in requests)


def test_backend_plan_capability_is_a_pre_effect_cli_fence(monkeypatch, tmp_path):
    commands = []
    def old_backend(command, **kwargs):
        commands.append(command)
        assert '--confirm-plan' in command
        return subprocess.CompletedProcess(command, 2, '', 'unrecognized arguments: --confirm-plan')
    monkeypatch.setattr(consumer_online.subprocess, 'run', old_backend)
    with pytest.raises(RuntimeError, match='saved operation'):
        consumer_online._backend(tmp_path / 'python', {'schemaVersion': 1, 'action': 'install',
            'confirmPlan': True}, tmp_path / 'request.json')
    assert len(commands) == 1


def test_pipe_refuses_existing_result_before_any_acquisition(bootstrap_inputs, monkeypatch, tmp_path):
    import io
    monkeypatch.setattr(consumer_online.sys, 'stdin', io.TextIOWrapper(io.BytesIO(b'')))
    monkeypatch.setattr(consumer_online.sys, 'stdout', io.StringIO())
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda *a: pytest.fail('must not acquire'))
    result = tmp_path / 'prior.json'
    result.write_text('original saved result')
    assert consumer_online.main(['--confirm-pipe', '--result-file', str(result)]) == 1
    assert result.read_text() == 'original saved result'


def test_private_pipe_is_not_a_windows_acl_claim(bootstrap_inputs, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(consumer_online.sys, 'platform', 'win32')
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda *a: pytest.fail('must not acquire'))
    result = tmp_path / 'windows-result.json'
    assert consumer_online.main(['--confirm-pipe', '--result-file', str(result)]) == 1
    assert not result.exists()
    frame = json.loads(capsys.readouterr().out)
    assert frame['result']['failurePhase'] == 'validate'
    assert 'Mac and Linux' in frame['result']['message']


@pytest.mark.parametrize('replacement', ['directory', 'link', 'permissions'])
def test_private_result_parent_change_during_choice_has_no_install(pipe_exchange, tmp_path, replacement):
    def choice(frame, _):
        parent = tmp_path / 'pipe-results'
        if replacement == 'permissions':
            parent.chmod(0o755)
        else:
            parent.rename(tmp_path / 'original-results')
            if replacement == 'directory':
                parent.mkdir(mode=0o700)
            else:
                parent.symlink_to(tmp_path / 'original-results', target_is_directory=True)
        return answer(frame)
    code, _, result, requests, _ = pipe_exchange(choice, saved_result=False)
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert not (tmp_path / 'pipe-results' / 'pipe-result.json').exists()
    assert not any(request['action'] == 'install' for request in requests)


def test_private_result_parent_change_after_install_keeps_actual_outcome(pipe_exchange, monkeypatch, tmp_path):
    original = consumer_online._backend
    def backend(python, request, path):
        result = original(python, request, path)
        if request['action'] == 'install':
            parent = tmp_path / 'pipe-results'
            parent.rename(tmp_path / 'original-results')
            parent.mkdir(mode=0o700)
        return result
    monkeypatch.setattr(consumer_online, '_backend', backend)
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: answer(frame), saved_result=False)
    assert code == 1 and result['ok'] is True and result['status'] == 'installed'
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert not (tmp_path / 'pipe-results' / 'pipe-result.json').exists()
    assert [request['action'] for request in requests].count('install') == 1


def test_private_result_write_uses_held_parent_if_name_changes_after_check(pipe_exchange, monkeypatch, tmp_path):
    original = consumer_online._write_new
    def changed(path, value, *, directory=None):
        if directory is not None:
            parent = tmp_path / 'pipe-results'
            parent.rename(tmp_path / 'original-results')
            parent.mkdir(mode=0o700)
        original(path, value, directory=directory)
    monkeypatch.setattr(consumer_online, '_write_new', changed)
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: answer(frame), saved_result=False)
    assert code == 1 and result['ok'] is True and result['status'] == 'installed'
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert not (tmp_path / 'pipe-results' / 'pipe-result.json').exists()
    saved = json.loads((tmp_path / 'original-results' / 'pipe-result.json').read_bytes())
    assert saved['ok'] is True and saved['status'] == 'installed'
    assert [request['action'] for request in requests].count('install') == 1


@pytest.fixture
def canonical_selected(account, delivery, monkeypatch):
    import functools
    from amplifier_web import consumer_installation as installation, consumer_setup_discovery as discovery
    from test_consumer_updates import fake_runner, SOURCE, TARGET, VERSION
    root = account / 'new-parent' / 'Amplifier'
    runner, calls = fake_runner(delivery[2])
    monkeypatch.setattr(installation, 'prepare', functools.partial(installation.prepare, run=runner))
    request = {'schemaVersion': 1, 'action': 'prepare', 'archive': str(delivery[0]),
               'destination': str(root), 'delivery': delivery[1], 'revision': SOURCE,
               'version': VERSION, 'target': TARGET, 'selection': discovery.discover(root)['selection'],
               'startup': False}
    return root, request, calls


def planned_install(value, plan):
    return {**value, 'action': 'install', 'yes': True, 'selection': plan.get('selection'),
            'confirmation': plan['confirmation']}


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
async def test_bound_backend_keeps_original_fresh_selection_and_stopped_intent(canonical_selected):
    root, request, calls = canonical_selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'preview', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    assert plan['plan'] == {'action': 'install', 'channel': 'preview', 'version': request['version'],
        'installedVersion': None, 'canConfirm': True, 'requiresPrivateFolder': False,
        'message': 'Install Amplifier and keep your chats and settings.'}
    assert not root.exists() and calls == []
    result = await consumer_online_setup.run(planned_install(value, plan))
    assert result['status'] == 'installed' and result['service']['requested'] is False
    assert len(calls) == 2


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
@pytest.mark.parametrize('race', ['service', 'manager', 'parent', 'root', 'file', 'lock-link', 'lock-replaced'])
async def test_bound_fresh_reservation_rechecks_canonical_identity_inside_lock(canonical_selected, monkeypatch, race):
    from contextlib import contextmanager
    from amplifier_web import consumer_setup_discovery as discovery, deployment_service as services
    root, request, calls = canonical_selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original = operations.FileLock
    @contextmanager
    def changed(*args, **kwargs):
        with original(*args, **kwargs) as held:
            if race == 'service':
                path = services.unit_path()
                path.parent.mkdir(parents=True, mode=0o700)
                path.write_text('new service; must not be used')
                path.chmod(0o600)
            elif race == 'manager':
                monkeypatch.setattr(discovery, '_manager', lambda _: 'running')
            elif race in {'parent', 'root'}:
                path = root if race == 'root' else Path.home()
                saved = path.with_name(path.name + '-original')
                path.rename(saved)
                path.mkdir(mode=0o700)
                if race == 'parent':
                    root.mkdir(parents=True, mode=0o700)
                (root / '.consumer-setup-operation.lock').touch(mode=0o600)
            elif race == 'file':
                (root / 'foreign').write_text('keep this')
            elif race == 'lock-link':
                lock = root / '.consumer-setup-operation.lock'
                lock.rename(root / 'original-lock')
                lock.symlink_to(root / 'original-lock')
            else:
                lock = root / '.consumer-setup-operation.lock'
                lock.unlink()
                lock.touch(mode=0o600)
            yield held
    monkeypatch.setattr(operations, 'FileLock', changed)
    with pytest.raises(ValueError, match='changed|appeared|Another service'):
        await consumer_online_setup.run(planned_install(value, plan))
    assert calls == []
    assert not (root / operations.RECORD).exists() and not (root / 'bootstrap').exists()
    if race == 'file':
        assert (root / 'foreign').read_text() == 'keep this'
    if race == 'service':
        assert services.unit_path().read_text() == 'new service; must not be used'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
async def test_bound_backend_refuses_new_original_target_without_preparing(selected, monkeypatch):
    from amplifier_web import consumer_setup_discovery as discovery
    root, request, calls = selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original = discovery.discover(root)
    monkeypatch.setattr(discovery, 'discover', lambda _: {**original, 'selection': {'schemaVersion': 1, 'identity': 'c' * 64}})
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await consumer_online_setup.run(planned_install(value, plan))
    assert not root.exists() and calls == []


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-operation backend')
async def test_bound_prepared_continuation_uses_same_saved_operation(selected):
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'preview', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    assert plan['plan']['canConfirm'] and plan['operation'] == prepared['operation']
    result = await consumer_online_setup.run(planned_install(value, plan))
    assert result['status'] == 'installed' and result['operation'] == prepared['operation']
    assert len(calls) == 2


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-operation backend')
async def test_prepared_operation_change_inside_lock_prevents_activation(selected, monkeypatch):
    from contextlib import contextmanager
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'preview', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original_lock = operations.FileLock
    @contextmanager
    def changed(*args, **kwargs):
        with original_lock(*args, **kwargs):
            saved = operations.read(root / operations.RECORD)
            operations._save(root, {**saved, 'phase': 'unknown', 'message': 'another uncertain action'})
            yield
    monkeypatch.setattr(operations, 'FileLock', changed)
    with pytest.raises(ValueError, match='saved setup operation or update channel changed'):
        await consumer_online_setup.run(planned_install(value, plan))
    assert operations.read(root / operations.RECORD)['phase'] == 'unknown'
    assert len(calls) == 2


@pytest.mark.parametrize('mode', [1, 'true', None])
async def test_backend_refuses_nonboolean_plan_mode_before_discovery(monkeypatch, mode):
    monkeypatch.setattr(operations, 'discover', AsyncMock(side_effect=AssertionError('no discovery')))
    with pytest.raises(ValueError, match='confirmation mode'):
        await consumer_online_setup.run({'schemaVersion': 1, 'action': 'install', 'confirmPlan': mode})


def test_changed_saved_channel_during_acquisition_is_not_silently_substituted(bootstrap_inputs, monkeypatch, tmp_path):
    requests = []
    def backend(python, value, path):
        requests.append(value['action'])
        return offered(value, channel='recommended' if value['action'] == 'discover' else 'experimental')
    monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(bootstrap_inputs) == 1
    result = json.loads((tmp_path / 'result.json').read_bytes())
    assert result['status'] == 'failed' and 'saved update channel changed' in result['message']
    assert requests == ['discover', 'plan']


def test_pipe_acquires_each_changed_recipe_only_once(pipe_exchange, monkeypatch):
    original = consumer_online.channels.resolve
    def resolve(channel):
        selected = original(channel)
        return {**selected, 'recipe': {**selected['recipe'], 'version': '1.2.4', 'sequence': 4}} if channel == 'preview' else selected
    monkeypatch.setattr(consumer_online.channels, 'resolve', resolve)
    def choose(frame, frames):
        if len(frames) <= 2:
            return answer(frame, 'choose-channel', channel='preview' if len(frames) == 1 else 'recommended')
        return answer(frame)
    code, frames, result, requests, acquired = pipe_exchange(choose)
    assert code == 0 and result['channel'] == 'recommended'
    assert [entry['version'] for entry in acquired] == ['1.2.3', '1.2.4']
    assert [frame['version'] for frame in frames[:-1]] == ['1.2.3', '1.2.4', '1.2.3']
    assert sum(request['action'] == 'install' for request in requests) == 1


@pytest.mark.parametrize('change', ['extra-field', 'wrong-version', 'wrong-channel', 'nonboolean',
                                  'unavailable-action', 'object-action', 'missing-privacy', 'invalid-privacy',
                                  'incompatible-privacy'])
def test_bootstrap_refuses_misbound_or_open_plan_shape(bootstrap_inputs, monkeypatch, change):
    requests = []
    def backend(python, request, path):
        requests.append(request['action'])
        result = offered(request)
        if request['action'] == 'plan':
            if change == 'extra-field':
                result['plan']['token'] = 'forged'
            elif change == 'wrong-version':
                result['plan']['version'] = '99.0.0'
            elif change == 'wrong-channel':
                result['plan']['channel'] = 'experimental'
            elif change == 'nonboolean':
                result['plan']['canConfirm'] = 1
            elif change == 'object-action':
                result['plan']['action'] = {'install': True}
            elif change == 'missing-privacy':
                del result['plan']['requiresPrivateFolder']
            elif change == 'invalid-privacy':
                result['plan']['requiresPrivateFolder'] = 1
            elif change == 'incompatible-privacy':
                result['plan']['requiresPrivateFolder'] = True
            else:
                result['plan']['action'] = None
        return result
    monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(bootstrap_inputs) == 1
    assert requests == ['discover', 'plan']


@pytest.fixture
def privacy_pipe(pipe_exchange, monkeypatch):
    original = consumer_online._backend
    def backend(python, request, path):
        result = original(python, request, path)
        return (offered(request, kind='script', privacy=True)
                if request['action'] in {'discover', 'plan'} else result)
    monkeypatch.setattr(consumer_online, '_backend', backend)
    return pipe_exchange


def test_pipe_privacy_choice_keeps_the_original_offer_and_prepares_once(privacy_pipe):
    code, frames, _, requests, acquired = privacy_pipe(
        lambda frame, _: answer(frame, privateFolderConsent=True))
    assert code == 0 and len(acquired) == 1
    plan = frames[0]
    assert plan['action'] == 'update' and plan['canConfirm'] and plan['requiresPrivateFolder'] is True
    assert 'private to your account and continue' in plan['message']
    assert [request['action'] for request in requests] == ['discover', 'plan', 'install']
    planned, installed = requests[1:]
    assert planned['makeSharedPrivate'] is installed['makeSharedPrivate'] is False
    assert 'privateFolderConsent' not in planned and installed['privateFolderConsent'] is True
    assert installed['confirmation'] == offered(planned, kind='script', privacy=True)['confirmation']


@pytest.mark.parametrize('consent', ['absent', False, 1, 'true'])
def test_pipe_privacy_needs_explicit_true_on_its_offered_confirm(privacy_pipe, consent):
    def choose(frame, _):
        return answer(frame) if consent == 'absent' else answer(frame, privateFolderConsent=consent)
    code, _, result, requests, _ = privacy_pipe(choose)
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert [request['action'] for request in requests] == ['discover', 'plan']


@pytest.mark.parametrize('eof', [False, True])
def test_cancelled_privacy_offer_leaves_no_consent_or_install(privacy_pipe, eof):
    code, _, result, requests, _ = privacy_pipe(lambda frame, _: None if eof else answer(frame, 'cancel'))
    assert code == 2 and result['status'] == 'cancelled' and result['ok'] is True
    assert not any('privateFolderConsent' in request or request['action'] == 'install' for request in requests)


@pytest.mark.parametrize('decision', ['confirm', 'cancel', 'choose-channel'])
def test_unoffered_privacy_consent_is_not_an_extra_general_permission(pipe_exchange, decision):
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: answer(frame, decision,
        privateFolderConsent=True, **({'channel': 'preview'} if decision == 'choose-channel' else {})))
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert [request['action'] for request in requests] == ['discover', 'plan']


def test_privacy_choice_cannot_reuse_the_old_channel_token(privacy_pipe):
    def choose(frame, frames):
        return (answer(frame, 'choose-channel', channel='preview') if len(frames) == 1 else
                answer(frames[0], privateFolderConsent=True))
    code, _, result, requests, acquired = privacy_pipe(choose)
    assert code == 1 and result['failurePhase'] == 'confirm' and len(acquired) == 1
    assert [request['action'] for request in requests] == ['discover', 'plan', 'plan']


def test_privacy_consent_does_not_survive_result_parent_replacement(privacy_pipe, tmp_path):
    def choose(frame, _):
        parent = tmp_path / 'pipe-results'
        parent.rename(tmp_path / 'original-results')
        parent.mkdir(mode=0o700)
        return answer(frame, privateFolderConsent=True)
    code, _, result, requests, _ = privacy_pipe(choose, saved_result=False)
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert [request['action'] for request in requests] == ['discover', 'plan']


@pytest.mark.parametrize('mode', ['yes-only', 'explicit-flag', 'interactive'])
def test_shell_privacy_is_explicit_without_another_installer_invocation(bootstrap_inputs, monkeypatch, tmp_path, mode):
    requests, prompts = [], []
    def backend(python, request, path):
        requests.append(dict(request))
        if request['action'] == 'install':
            return {'schemaVersion': 1, 'ok': True, 'status': 'installed'}
        return offered(request, kind='script', privacy=True)
    monkeypatch.setattr(consumer_online, '_backend', backend)
    arguments = list(bootstrap_inputs)
    if mode == 'explicit-flag':
        arguments.append('--make-shared-private')
    elif mode == 'interactive':
        arguments.remove('--yes'); arguments.remove('--json')
        monkeypatch.setattr(consumer_online.sys.stdin, 'isatty', lambda: True)
        monkeypatch.setattr('builtins.input', lambda question: prompts.append(question) or '')
    code = consumer_online.main(arguments)
    result = json.loads((tmp_path / 'result.json').read_bytes())
    if mode == 'yes-only':
        assert code == 2 and result['status'] == 'confirmation-required'
        assert '--make-shared-private' in result['message']
        assert [request['action'] for request in requests] == ['discover', 'plan']
    else:
        assert code == 0 and [request['action'] for request in requests] == ['discover', 'plan', 'install']
        installed = requests[-1]
        assert installed['confirmation'] == offered(requests[1], kind='script', privacy=True)['confirmation']
        if mode == 'interactive':
            assert len(prompts) == 1 and prompts[0].startswith('Make this Amplifier folder private to your account')
            assert installed['privateFolderConsent'] is True and installed['makeSharedPrivate'] is False
        else:
            assert installed['makeSharedPrivate'] is True and 'privateFolderConsent' not in installed


@pytest.fixture
def privacy_plan(privacy_request):
    script, request = privacy_request
    return script, {**request, 'action': 'plan', 'confirmPlan': True, 'makeSharedPrivate': False,
                    'channel': 'recommended', 'startup': False, 'noOpen': True}


@pytest.mark.skipif(sys.platform != 'linux', reason='Existing native Linux private-folder recovery')
async def test_bound_privacy_consent_uses_the_existing_journal_and_nonrecursive_owner(privacy_plan, monkeypatch):
    from amplifier_web import consumer_adoption as adoption, consumer_installation as installation
    from amplifier_web import consumer_setup_discovery as discovery
    script, value = privacy_plan
    shared, root = script.paths['shared'], script.destination
    kept = shared / 'history.txt'
    kept.write_text('synthetic retained chats'); kept.chmod(0o600)
    before = (shared.stat().st_ino, kept.read_bytes(), kept.stat().st_ino, kept.stat().st_mode)
    plan = await consumer_online_setup.run(value)
    assert plan['plan']['requiresPrivateFolder'] is True and plan['plan']['canConfirm']
    assert plan['plan']['action'] == 'update' and shared.stat().st_mode & 0o777 == 0o775
    original = discovery.make_shared_private
    effects, preparations = [], []
    def make_private(selection, destination):
        saved = installation._read(root / operations.RECORD)
        assert saved['phase'] == 'securing-shared-folder' and saved['sharedFolderPrivacy']['status'] == 'started'
        effects.append(selection)
        return original(selection, destination)
    async def prepare(archive, destination, **kwargs):
        saved = installation._read(root / operations.RECORD)
        assert saved['sharedFolderPrivacy']['status'] == 'completed'
        preparations.append(destination)
        return {'home': str(script.paths['home']), 'launcher': str(root / 'bin/amplifier-unified'),
                'network': {'mode': 'retained-loopback-http', 'origin': 'http://127.0.0.1:18462'}}
    monkeypatch.setattr(discovery, 'make_shared_private', make_private)
    monkeypatch.setattr(adoption, 'prepare_existing', prepare)
    activate = AsyncMock(return_value={'schemaVersion': 1, 'ok': True, 'status': 'waiting'})
    monkeypatch.setattr(operations, 'activate', activate)
    request = {**planned_install(value, plan), 'privateFolderConsent': True}
    assert request['makeSharedPrivate'] is False and request['confirmation'] == plan['confirmation']
    result = await consumer_online_setup.run(request)
    assert result['status'] == 'waiting' and activate.await_count == 1
    assert len(effects) == len(preparations) == 1 and effects[0] == plan['selection']
    assert shared.stat().st_mode & 0o777 == 0o700
    assert (shared.stat().st_ino, kept.read_bytes(), kept.stat().st_ino, kept.stat().st_mode) == before


@pytest.mark.skipif(sys.platform != 'linux', reason='Existing native Linux private-folder recovery')
@pytest.mark.parametrize('consent', ['absent', False, 1, 'true'])
async def test_backend_yes_is_not_private_folder_consent(privacy_plan, monkeypatch, consent):
    script, value = privacy_plan
    plan = await consumer_online_setup.run(value)
    monkeypatch.setattr(operations, 'prepare', AsyncMock(side_effect=AssertionError('no preparation')))
    request = planned_install(value, plan)
    if consent == 'absent':
        result = await consumer_online_setup.run(request)
        assert result['status'] == 'confirmation-required'
    else:
        with pytest.raises(ValueError, match='private-folder choice'):
            await consumer_online_setup.run({**request, 'privateFolderConsent': consent})
    assert not script.destination.exists() and script.paths['shared'].stat().st_mode & 0o777 == 0o775


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
async def test_fresh_backend_refuses_a_privacy_decision_that_was_not_offered(canonical_selected):
    root, request, calls = canonical_selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    assert plan['plan']['requiresPrivateFolder'] is False
    with pytest.raises(ValueError, match='private-folder choice'):
        await consumer_online_setup.run({**planned_install(value, plan), 'privateFolderConsent': True})
    assert not root.exists() and calls == []


@pytest.mark.parametrize('consent', [1, 'true', None])
async def test_predeclared_privacy_flag_is_strictly_boolean(monkeypatch, consent):
    monkeypatch.setattr(operations, 'discover', AsyncMock(side_effect=AssertionError('No discovery')))
    with pytest.raises(ValueError, match='privacy choice must be true or false'):
        await consumer_online_setup.run({'schemaVersion': 1, 'action': 'install', 'makeSharedPrivate': consent})


@pytest.mark.skipif(sys.platform != 'linux', reason='Existing native Linux private-folder recovery')
@pytest.mark.parametrize('changed', ['folder', 'parent', 'service', 'already-private'])
async def test_private_folder_decision_revalidates_original_offer_before_any_effect(privacy_plan, monkeypatch, changed):
    script, value = privacy_plan
    plan = await consumer_online_setup.run(value)
    shared = script.paths['shared']
    if changed == 'folder':
        shared.rename(shared.with_name('original-shared'))
        shared.mkdir(mode=0o775); shared.chmod(0o775)
    elif changed == 'parent':
        shared.parent.chmod(0o775)
    elif changed == 'service':
        script.service.write_text('different registration')
    else:
        shared.chmod(0o700)
    before = (shared.stat().st_ino, shared.stat().st_mode)
    monkeypatch.setattr(operations, 'prepare', AsyncMock(side_effect=AssertionError('no preparation')))
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await consumer_online_setup.run({**planned_install(value, plan), 'privateFolderConsent': True})
    assert not script.destination.exists() and (shared.stat().st_ino, shared.stat().st_mode) == before
