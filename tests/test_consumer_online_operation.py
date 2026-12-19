"""External Setup observes an original operation; only explicit Start may start it."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from amplifier_web import consumer_online as online, consumer_online_setup as backend
from amplifier_web import consumer_setup as setup, consumer_setup_operations as operations
from amplifier_web import consumer_installation as installation, consumer_uninstall as removal
from amplifier_web import consumer_updates, deployment_service as services, installation_health
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_setup import background  # noqa: F401
from test_consumer_uninstall import installed  # noqa: F401
from test_consumer_updates import fake_runner, SOURCE, VERSION, TARGET

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX external Setup operation route")


@pytest.fixture
def native_stage(tmp_path, monkeypatch):
    """Real private operation files; the OS package boundary is simulated."""
    import copy
    from types import SimpleNamespace
    from test_release_channels import linux_native_recipe, artifact
    from amplifier_web import release_channels
    root, home = tmp_path / 'installation', tmp_path / 'installation/app'
    home.mkdir(parents=True, mode=0o700)
    selected = linux_native_recipe(sequence=3, version='0.2.0')
    selected['native']['installer'] = artifact('Amplifier.deb', b'original native package')
    previous = {'source': 'a' * 40, 'version': '0.1.0', 'target': selected['target'],
                'manifestSha256': 'd' * 64, 'entrypoint': '/usr/bin/amplifier-desktop'}
    value = {'root': str(root), 'target': selected['target'], 'nativeDesktop': previous, 'startupRegistered': False,
             'installation': {'prefix': str(root / 'bootstrap/python')}}
    installation._write(root / installation.RECORD, value)
    observed = {'desktop': copy.deepcopy(previous), 'downloads': [], 'packages': [], 'effects': [], 'launches': [],
                'host': {'installation': value['installation'], 'serviceSha256': 'e' * 64, 'pointerSha256': 'f' * 64}}
    monkeypatch.setattr(backend, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(installation, 'record', lambda _: installation._read(root / installation.RECORD))
    monkeypatch.setattr(backend, 'linux_native_installed', lambda target, **kw: copy.deepcopy(observed['desktop']))
    monkeypatch.setattr(backend, '_native_host', lambda *_: copy.deepcopy(observed['host']))
    def package(path, recipe, *, shell=None):
        assert shell is None
        observed['packages'].append(str(path))
    monkeypatch.setattr(backend, '_native_package', package)
    def fetch(artifact, path, *, cancelled):
        observed['downloads'].append(artifact)
        path.write_bytes(b'original native package')
    monkeypatch.setattr(release_channels, 'fetch', fetch)
    return root, home, selected, release_channels.delivery({'recipe': selected}), previous, observed


async def test_linux_native_prepares_original_once_and_ordinary_observation_does_not_install(native_stage):
    root, home, recipe, delivery, previous, calls = native_stage
    operation = 'a' * 32
    original = await backend.prepare_native_update(home, delivery, 'recommended', operation)
    assert original['status'] == 'native-ready' and original['readyToExit']
    assert len(calls['downloads']) == 1 and len(calls['packages']) == 1
    request = (home / 'temp' / ('native-' + operation) / 'request.json').read_bytes()
    for _ in range(3):
        assert backend.read_native_update_completion(home, operation) is None
    repeated = await backend.prepare_native_update(home, delivery, 'recommended', operation)
    assert repeated == original and len(calls['downloads']) == 1
    assert len(calls['packages']) == 1 and calls['effects'] == [] and calls['launches'] == []
    assert (home / 'temp' / ('native-' + operation) / 'request.json').read_bytes() == request
    assert installation._read(root / installation.RECORD)['nativeDesktop'] == previous
    calls['host']['pointerSha256'] = '0' * 64
    assert (await backend.observe_native_update(home, operation))['status'] == 'current'
    assert (home / 'temp' / ('native-' + operation) / 'request.json').read_bytes() == request
    assert calls['effects'] == []


async def test_linux_native_cancelled_preparation_waits_for_its_package_reader(native_stage, monkeypatch):
    import threading
    from filelock import FileLock, Timeout
    root, home, _recipe, delivery, _previous, calls = native_stage
    entered, finish = threading.Event(), threading.Event()
    def inspect(*_, shell=None):
        assert shell is None
        entered.set()
        assert finish.wait(3)
    monkeypatch.setattr(backend, '_native_package', inspect)
    operation = 'c' * 32
    task = asyncio.create_task(backend.prepare_native_update(home, delivery, 'recommended', operation))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(Timeout):
            FileLock(root / '.consumer-install.lock', timeout=0).acquire()
    finally:
        finish.set()
        with pytest.raises(backend.NativePreparationCancelled):
            await task
    result = installation._read(home / 'temp' / ('native-' + operation) / 'result.json')
    assert result == {'status': 'cancelled'}
    assert calls['effects'] == calls['launches'] == []


@pytest.mark.parametrize('outcome', ['installed', 'os-cancelled', 'os-unknown', 'os-changed', 'changed-package',
                                   'no-commit', 'wrong-commit', 'changed-host', 'wrong-parent'])
async def test_linux_native_finish_waits_for_own_app_then_uses_fixed_package_manager_once(native_stage, monkeypatch, outcome):
    import io
    import copy
    from types import SimpleNamespace
    root, home, recipe, delivery, previous, calls = native_stage
    operation = 'a' * 32
    prepared = await backend.prepare_native_update(home, delivery, 'recommended', operation)
    incoming = {key: recipe['native'][key] for key in ('source', 'version', 'manifestSha256')} | {
        'target': recipe['target'], 'entrypoint': '/usr/bin/amplifier-desktop'}
    def parent(*_):
        if outcome == 'wrong-parent':
            raise ValueError('other app')
        return lambda: None  # Simulated confirmed original exit; no real process effect.
    monkeypatch.setattr(backend, '_native_parent', parent)
    def package(command, descriptor):
        assert command == ['/usr/bin/pkexec', '/usr/bin/dpkg', '--force-confdef', '--force-confold', '--install',
            str(home / 'temp' / ('native-' + operation) / 'installer.deb')]
        assert os.fstat(descriptor)
        calls['effects'].append(command)
        if outcome in {'installed', 'os-changed'}:
            calls['desktop'] = copy.deepcopy(incoming)
        if outcome == 'os-changed':
            calls['desktop']['manifestSha256'] = '0' * 64
        return 0 if outcome in {'installed', 'os-changed'} else 126 if outcome == 'os-cancelled' else 1
    monkeypatch.setattr(backend, '_native_locked_run', package)
    monkeypatch.setattr(subprocess, 'Popen', lambda command, **kw: calls['launches'].append(command))
    commit = {'schemaVersion': 1, 'action': 'commit', 'operation': operation,
              'requestSha256': prepared['requestSha256']}
    if outcome == 'wrong-commit':
        commit['requestSha256'] = '0' * 64
    if outcome == 'changed-host':
        calls['host']['pointerSha256'] = '1' * 64
    if outcome == 'changed-package':
        def changed(*_):
            raise ValueError('Changed package')
        monkeypatch.setattr(backend, '_native_package', changed)
    source = io.BytesIO(b'' if outcome == 'no-commit' else (json.dumps(commit) + '\n').encode())
    output = io.BytesIO()
    result = await asyncio.to_thread(backend.apply_native_update_after_exit, home, operation, 123, '123', source, output)
    expected = {'installed': 'installed', 'os-cancelled': 'cancelled', 'os-unknown': 'unknown', 'os-changed': 'unknown',
                'changed-package': 'rejected',
                'no-commit': 'cancelled', 'wrong-commit': 'rejected', 'changed-host': 'unknown', 'wrong-parent': 'rejected'}[outcome]
    assert result['status'] == expected
    assert len(calls['effects']) == (1 if outcome in {'installed', 'os-cancelled', 'os-unknown', 'os-changed'} else 0)
    assert calls['launches'] == ([['/usr/bin/amplifier-desktop']] if outcome in {'installed', 'os-cancelled'} else [])
    assert installation._read(root / installation.RECORD)['startupRegistered'] is False
    if outcome == 'installed':
        witness = backend.read_native_update_completion(home, operation)
        assert witness['requestSha256'] == prepared['requestSha256']
        assert backend.verify_native_update_completion(home, operation)['status'] == 'installed'
        saved = installation._read(root / installation.RECORD)['nativeDesktop']
        assert saved == {**incoming, 'releaseSelection': {'sequence': recipe['sequence'], 'native': recipe['native']}}
    else:
        assert installation._read(root / installation.RECORD)['nativeDesktop'] == previous
    if outcome in {'installed', 'os-cancelled', 'os-unknown', 'os-changed'}:
        repeat = await asyncio.to_thread(backend.apply_native_update_after_exit, home, operation, 123, '123',
                                         io.BytesIO((json.dumps(commit) + '\n').encode()), io.BytesIO())
        assert repeat['status'] == 'unknown' and len(calls['effects']) == 1


def test_linux_headless_association_requires_explicit_native_setup(native_stage, monkeypatch):
    root, home, recipe, _delivery, previous, calls = native_stage
    value = installation._read(root / installation.RECORD)
    value.pop('nativeDesktop')
    installation._write(root / installation.RECORD, value)
    assert backend.native_application(recipe, home=home) is None
    with pytest.raises(ValueError, match='no native'):
        backend._native_folder(home, 'a' * 32)
    backend.bind_linux_native(home)
    assert installation._read(root / installation.RECORD) == {**value, 'nativeDesktop': previous}
    assert backend.native_application(recipe, home=home)['status'] == 'update'
    assert calls['downloads'] == calls['effects'] == calls['launches'] == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Actual Linux process identity refusal')
def test_linux_native_parent_refuses_other_python_without_touching_it():
    import os
    created = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
    with pytest.raises(ValueError, match='installed app'):
        backend._native_parent(os.getpid(), created)
    assert Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19] == created


@pytest.mark.parametrize('fault', [None, 'absent-result', 'absent-request', 'package-incomplete', 'host-unverified', 'active-install'])
async def test_linux_native_current_check_ends_old_dependency_without_rewriting_unknown(native_stage, monkeypatch, fault):
    from filelock import FileLock
    root, home, recipe, delivery, previous, calls = native_stage
    operation = 'a' * 32
    await backend.prepare_native_update(home, delivery, 'recommended', operation)
    folder = home / 'temp' / ('native-' + operation)
    original_request = (folder / 'request.json').read_bytes()
    installation._write(folder / 'result.json', {'status': 'installing'})
    original_result = (folder / 'result.json').read_bytes()
    if fault == 'absent-result':
        (folder / 'result.json').unlink()
    if fault == 'absent-request':
        (folder / 'request.json').unlink()
    def refused(*_, **__):
        raise ValueError('Current installation not verified')
    if fault == 'package-incomplete':
        monkeypatch.setattr(backend, 'linux_native_installed', refused)
    if fault == 'host-unverified':
        monkeypatch.setattr(backend, '_native_host', refused)
    lock = FileLock(root / '.consumer-install.lock', timeout=0, mode=0o600)
    if fault == 'active-install':
        lock.acquire()
    try:
        if fault != 'absent-request':
            assert backend.read_native_update_completion(home, operation) is None
            assert backend.verify_native_update_completion(home, operation)['status'] == 'unknown'
        result = await backend.observe_native_update(home, operation)
        assert result['status'] == ('current' if fault in {None, 'absent-result', 'absent-request'} else 'unknown')
        assert result['readyToExit'] is False
    finally:
        lock.release()
    if fault == 'absent-request':
        assert not (folder / 'request.json').exists()
    else:
        assert (folder / 'request.json').read_bytes() == original_request
    if fault == 'absent-result':
        assert not (folder / 'result.json').exists()
    else:
        assert (folder / 'result.json').read_bytes() == original_result
    assert calls['effects'] == calls['launches'] == []
    assert installation._read(root / installation.RECORD)['startupRegistered'] is False


@pytest.mark.skipif(sys.platform != 'linux', reason='Actual inherited Linux install lock')
def test_linux_native_package_wait_keeps_install_lock_after_finisher_exits(tmp_path):
    """A harmless original child stands in for an unresolved OS consent prompt."""
    import time
    from filelock import FileLock, Timeout
    ready, release = tmp_path / 'ready', tmp_path / 'release'
    child = ('import pathlib,sys,time; r=pathlib.Path(sys.argv[1]); '
             'pathlib.Path(sys.argv[2]).write_text("ready"); deadline=time.monotonic()+10\n'
             'while not r.exists() and time.monotonic()<deadline: time.sleep(.01)\n')
    helper = ('import sys\nfrom amplifier_web.consumer_online_setup import _native_install_lock, _native_locked_run\n'
              'with _native_install_lock(sys.argv[1]) as fd:\n'
              ' _native_locked_run([sys.executable,"-c",sys.argv[2],sys.argv[3],sys.argv[4]],fd)\n')
    process = subprocess.Popen([sys.executable, '-c', helper, str(tmp_path), child, str(release), str(ready)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    lock = FileLock(tmp_path / '.consumer-install.lock', timeout=0)
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists(), process.communicate(timeout=1)
        process.terminate()  # Only this test's known helper; its harmless child keeps waiting.
        process.wait(timeout=2)
        with pytest.raises(Timeout):
            lock.acquire()
    finally:
        release.touch()
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=3)
        deadline = time.monotonic() + 3
        while True:
            try:
                lock.acquire()
                lock.release()
                break
            except Timeout:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.01)


@pytest.mark.parametrize('package,state,architecture,valid', [
    ('amplifier-setup', 'installed', 'arm64', True),
    ('amplifier-desktop', 'installed', 'all', True),
    ('amplifier-setup', 'unpacked', 'arm64', False),
    ('amplifier-setup', 'half-configured', 'arm64', False),
    ('amplifier-setup', 'installed', 'amd64', False),
    ('unrelated', 'installed', 'arm64', False),
])
def test_linux_native_recovery_requires_configured_package_manager_owner(monkeypatch, package, state, architecture, valid):
    from types import SimpleNamespace
    from amplifier_web.consumer_composition import LINUX_NATIVE_IDENTITY
    def query(command, **options):
        assert command[0] == '/usr/bin/dpkg-query' and options['check'] is True
        if command[1] == '--search':
            return SimpleNamespace(stdout=package + ': ' + LINUX_NATIVE_IDENTITY + '\n')
        assert command[-1] == package
        return SimpleNamespace(stdout=state + '\t' + architecture)
    monkeypatch.setattr(subprocess, 'run', query)
    if valid:
        backend._native_package_state('linux-aarch64')
    else:
        with pytest.raises(ValueError):
            backend._native_package_state('linux-aarch64')


def request_for(root, *, action="observe", identity="a" * 32):
    return {"schemaVersion": 1, "action": action, "operation": {"id": identity, "root": str(root)}}


@pytest.fixture
def prepared(monkeypatch):
    state = {"resolved": [], "prepared": [], "calls": [], "result": {
        "schemaVersion": 1, "ok": True, "status": "installed", "canStart": True}}
    def resolve(channel):
        state["resolved"].append(channel)
        return {"channel": channel, "recipe": {"version": "1.2.3", "revision": "b" * 40,
                                                "target": "linux-x86_64"}}
    def prepare(selection, folder):
        state["prepared"].append(folder)
        return folder, {"python": str(folder / "verified-python"), "directory": str(folder / "payload")}
    def call(python, value, path, *, operation_mode=False):
        state["calls"].append((str(python), value, path, operation_mode))
        assert operation_mode is True, "The downloaded backend must explicitly understand this route"
        return state["dispatch"](value) if "dispatch" in state else dict(state["result"])
    monkeypatch.setattr(online.channels, "resolve", resolve)
    monkeypatch.setattr(online, "_prepare", prepare)
    monkeypatch.setattr(online, "_backend", call)
    monkeypatch.setattr(online, "install", lambda *_: pytest.fail("No install or rediscovery route"))
    monkeypatch.setattr(online, "remove", lambda *_: pytest.fail("No removal route"))
    return state


def invoke(tmp_path, value, *, name="operation", extra=()):
    path, result = tmp_path / f"{name}.json", tmp_path / f"{name}-result.json"
    online._write_new(path, value)
    code = online.main(["--operation-request", str(path), "--json", "--result-file", str(result), *extra])
    return code, result, path


@pytest.fixture
async def reinstalled(installed, delivery, monkeypatch):
    root, value, _ = installed
    removed = await removal.remove(root, removal.plan(root)["plan"])
    found = await operations.discover(root)
    assert found["removed"] is True
    runner, calls = fake_runner(delivery[2])
    original = consumer_updates.qualify_runtime
    async def qualify(runtime, *, run=None):
        return await original(runtime, run=runner)
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    monkeypatch.setattr(setup, "_start", lambda *_: pytest.fail("Reinstall keeps the stopped preference"))
    prepared = await operations.prepare({
        "schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(root), "delivery": delivery[1], "revision": SOURCE,
        "version": VERSION, "target": TARGET, "selection": found["selection"],
    })
    assert prepared["status"] == "prepared"
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "installed"
    assert result["service"] == {"requested": False, "registered": False, "ready": False}
    saved = operations.read(root / operations.RECORD)
    assert saved["reinstall"] and saved["repair"]["completedRemoval"]["id"] == removed["operation"]["id"]
    assert len(calls) == 2
    return root, value, result


@pytest.mark.skipif(sys.platform != "linux", reason="Real Linux removal/reinstall and service composition")
def test_reinstalled_stopped_host_observes_then_explicitly_registers_and_starts(
        reinstalled, background, prepared, monkeypatch, tmp_path, capsys):
    root, value, installed = reinstalled
    launches = []
    async def health(home, *, wait):
        assert home == root / "app"
        running = services.managed(home)
        return {"ok": running, "responding": running, "service": "running" if running else "stopped"}
    monkeypatch.setattr(installation_health, "status", health)
    async def start(launcher):
        assert launcher == value["launcher"]
        assert operations.read(root / operations.RECORD)["phase"] == "starting"
        launches.append(launcher)
        return await setup.start_installed(root)
    async def observe(launcher):
        assert launcher == value["launcher"]
        return await setup.observe_installed(root)
    monkeypatch.setattr(setup, "_start", start)
    monkeypatch.setattr(setup, "_observe", observe)
    monkeypatch.setattr(operations, "discover", AsyncMock(side_effect=AssertionError("No rediscovery")))
    monkeypatch.setattr(operations, "activate", AsyncMock(side_effect=AssertionError("No activation replay")))
    prepared["dispatch"] = lambda value: asyncio.run(backend.run(value, operation_mode=True))
    saved = (root / operations.RECORD).read_bytes()
    selected = installed["operation"]

    code, result_path, _ = invoke(tmp_path, {"schemaVersion": 1, "action": "observe", "operation": selected})
    observed = json.loads(capsys.readouterr().out)
    assert code == 0 and observed == json.loads(result_path.read_bytes())
    assert observed["status"] == "installed" and observed["canStart"]
    assert observed["service"]["registered"] is False and observed["service"]["ready"] is False
    assert not launches and not background and not services.unit_path().exists()
    assert (root / operations.RECORD).read_bytes() == saved

    code, result_path, _ = invoke(tmp_path, {"schemaVersion": 1, "action": "start", "operation": selected}, name="start")
    started = json.loads(capsys.readouterr().out)
    assert code == 0 and started == json.loads(result_path.read_bytes())
    assert started["operation"] == selected and started["status"] == "ready" and not started["canStart"]
    assert started["service"]["registered"] is True and started["service"]["ready"] is True
    assert launches == [value["launcher"]]
    assert value["launcher"] in services.unit_path().read_text()
    assert background[-1] == ("restart", services.UNIT_NAME)
    assert installation.record(root / "app")["startupRegistered"] is True
    assert [call[1]["action"] for call in prepared["calls"]] == ["observe", "start"]
    assert all(not folder.exists() for folder in prepared["prepared"])


@pytest.mark.skipif(sys.platform != "linux", reason="Real Linux no-start reinstall journal")
async def test_unknown_original_start_cannot_be_replayed_by_start_or_observe(reinstalled, monkeypatch):
    root, value, installed = reinstalled
    starts = []
    async def lost(launcher):
        starts.append(launcher)
        raise TimeoutError("The original service start result was lost")
    monkeypatch.setattr(setup, "_start", lost)
    monkeypatch.setattr(setup, "_observe", AsyncMock(return_value={
        "ok": False, "service": {"requested": True, "registered": None, "ready": False}}))
    original = {"schemaVersion": 1, "action": "start", "operation": installed["operation"]}
    result = await backend.run(original, operation_mode=True)
    assert result["status"] == "unknown" and not result["canStart"]
    saved = (root / operations.RECORD).read_bytes()
    for action in ("observe", "start"):
        result = await backend.run({**original, "action": action}, operation_mode=True)
        assert result["status"] == "unknown" and result["operation"] == installed["operation"]
        assert not result["canStart"] and (root / operations.RECORD).read_bytes() == saved
    assert starts == [value["launcher"]]


@pytest.mark.parametrize("change", [
    {"action": "activate"}, {"action": "remove"}, {"action": "install"},
    {"action": ["start"]}, {"repair": True}, {"schemaVersion": True},
    {"operation": {"id": "a" * 31, "root": "/host"}},
    {"operation": {"id": "A" * 32, "root": "/host"}},
    {"operation": {"id": "a" * 32, "root": "relative"}},
    {"operation": {"id": "a" * 32, "root": "/host\nother"}},
    {"operation": {"id": "a" * 32, "root": "/host", "start": True}},
])
def test_malformed_operation_refused_before_runtime_acquisition(prepared, tmp_path, capsys, change):
    code, _, _ = invoke(tmp_path, {**request_for(tmp_path / "host"), **change})
    assert code == 1 and json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("bad", ["mode", "symlink", "hardlink", "foreign", "fifo", "oversize"])
def test_operation_request_must_be_private_and_owned(prepared, monkeypatch, tmp_path, capsys, bad):
    path = tmp_path / "request.json"
    online._write_new(path, request_for(tmp_path / "host"))
    if bad == "mode":
        path.chmod(0o640)
    elif bad == "symlink":
        path.rename(tmp_path / "original.json")
        path.symlink_to(tmp_path / "original.json")
    elif bad == "hardlink":
        os.link(path, tmp_path / "second-name.json")
    elif bad == "foreign":
        monkeypatch.setattr(online.os, "getuid", lambda: path.stat().st_uid + 1)
    elif bad == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    else:
        path.write_bytes(b" " * (128 * 1024 + 1))
    assert online.main(["--operation-request", str(path), "--json", "--result-file", str(tmp_path / "result.json")]) == 1
    assert json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("change", ["replace", "rewrite", "mode", "hardlink"])
def test_request_change_while_runtime_is_prepared_refuses_dispatch(prepared, monkeypatch, tmp_path, capsys, change):
    path = tmp_path / "request.json"
    online._write_new(path, request_for(tmp_path / "host", action="start"))
    original = online._prepare
    def prepare(selection, folder):
        result = original(selection, folder)
        if change == "replace":
            path.rename(tmp_path / "old-request.json")
            online._write_new(path, request_for(tmp_path / "host", action="start"))
        elif change == "rewrite":
            path.write_text(json.dumps(request_for(tmp_path / "another-host", action="start")))
        elif change == "mode":
            path.chmod(0o640)
        else:
            os.link(path, tmp_path / "second-name.json")
        return result
    monkeypatch.setattr(online, "_prepare", prepare)
    assert online.main(["--operation-request", str(path), "--json", "--result-file", str(tmp_path / "result.json")]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert not prepared["calls"] and all(not folder.exists() for folder in prepared["prepared"])


@pytest.mark.parametrize("option", ["--yes", "--repair", "--adopt-existing", "--no-start", "--no-open", "--native-client"])
def test_operation_route_does_not_accept_installation_choices(prepared, tmp_path, capsys, option):
    code, _, _ = invoke(tmp_path, request_for(tmp_path / "host"), extra=[option])
    assert code == 1 and json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("action", ["observe", "start"])
def test_old_backend_rejects_explicit_operation_flag_before_effects(monkeypatch, tmp_path, action):
    calls = []
    def old(command, **kwargs):
        calls.append(command)
        assert "--operation-mode" in command and "--remove-mode" not in command
        return subprocess.CompletedProcess(command, 2, "", "unrecognized arguments: --operation-mode")
    monkeypatch.setattr(online.subprocess, "run", old)
    with pytest.raises(RuntimeError, match="saved operation"):
        online._backend(tmp_path / "verified-python", request_for(tmp_path / "host", action=action),
                        tmp_path / "request.json", operation_mode=True)
    assert len(calls) == 1


@pytest.mark.parametrize("action", ["observe", "start"])
async def test_operation_backend_refuses_removal_journal(monkeypatch, tmp_path, action):
    monkeypatch.setattr(operations, "_handle", lambda _: (tmp_path, {"operationType": "remove", "phase": "removed"}))
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No dispatch")))
    monkeypatch.setattr(operations, "observe", AsyncMock(side_effect=AssertionError("No removal observation")))
    monkeypatch.setattr(operations, "start", AsyncMock(side_effect=AssertionError("No removal restart")))
    with pytest.raises(ValueError):
        await backend.run(request_for(tmp_path, action=action), operation_mode=True)


async def test_removal_backend_cannot_observe_an_installation_operation(monkeypatch, tmp_path):
    monkeypatch.setattr(operations, "_handle", lambda _: (tmp_path, {"phase": "installed", "kind": "consumer"}))
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No operation dispatch")))
    with pytest.raises(ValueError, match="original saved removal"):
        await backend.run(request_for(tmp_path), remove_mode=True)


@pytest.mark.skipif(sys.platform != "linux", reason="Real completed setup identity")
@pytest.mark.parametrize("change", ["id", "root"])
async def test_original_operation_identity_must_still_match(reinstalled, monkeypatch, tmp_path, change):
    root, _, installed = reinstalled
    operation = dict(installed["operation"])
    if change == "id":
        operation["id"] = "f" * 32
    else:
        other = tmp_path / "another-host"
        other.mkdir(mode=0o700)
        installation._write(other / operations.RECORD, operations.read(root / operations.RECORD))
        operation["root"] = str(other)
    monkeypatch.setattr(setup, "_start", AsyncMock(side_effect=AssertionError("No start")))
    monkeypatch.setattr(setup, "_observe", AsyncMock(side_effect=AssertionError("No launcher observation")))
    saved = (root / operations.RECORD).read_bytes()
    with pytest.raises(ValueError):
        await backend.run({"schemaVersion": 1, "action": "start", "operation": operation}, operation_mode=True)
    assert (root / operations.RECORD).read_bytes() == saved


@pytest.mark.parametrize("status,ok,expected", [
    ("installed", True, 0), ("ready", True, 0), ("unknown", True, 2), ("failed", False, 1),
])
def test_operation_result_file_and_stdout_preserve_original_outcome(
        prepared, tmp_path, capsys, status, ok, expected):
    original = {"schemaVersion": 1, "ok": ok, "status": status,
                "operation": request_for(tmp_path / "host")["operation"]}
    prepared["result"] = original
    code, result, _ = invoke(tmp_path, request_for(tmp_path / "host"))
    assert code == expected
    assert json.loads(capsys.readouterr().out) == json.loads(result.read_bytes()) == original
    assert result.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_backend_operation_entry_rechecks_private_request_and_dispatches_exact_handle(
        monkeypatch, tmp_path, capsys, mode):
    value = request_for(tmp_path / "host", action="start")
    path = tmp_path / "request.json"
    online._write_new(path, value)
    path.chmod(mode)
    result = {"schemaVersion": 1, "ok": True, "status": "ready", "operation": value["operation"]}
    called = AsyncMock(return_value=result)
    monkeypatch.setattr(operations, "_handle", lambda _: (tmp_path, {"kind": "consumer", "phase": "installed"}))
    monkeypatch.setattr(operations, "request", called)
    code = backend.main(["--operation-mode", "--request", str(path)])
    observed = json.loads(capsys.readouterr().out)
    if mode == 0o600:
        assert code == 0 and observed == result
        called.assert_awaited_once_with(value)
    else:
        assert code == 1 and observed["ok"] is False and observed["failurePhase"] == "validate"
        called.assert_not_awaited()
