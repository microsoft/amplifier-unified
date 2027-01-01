"""A complete payload joins the existing guarded replacement/recovery owner."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sysconfig
from types import SimpleNamespace
from unittest.mock import AsyncMock
import venv

import pytest

from amplifier_web import app_updates, application_generations as generations, consumer_updates
from amplifier_web.updates import process as PROCESS, work_paused
from test_app_features import managed
from test_app_promotion_recovery import promoted

READ_CANDIDATE = generations.can_read_candidate  # Fixtures replace the module attribute.


@pytest.mark.parametrize('readable', [True, False])
async def test_consumer_probe_failure_leaves_old_selection_without_rollback(promoted, monkeypatch, readable):
    manager = promoted.manager
    pending = manager.service.state['updates']['pendingApp']
    folder = generations.directory(manager.home, pending['revision'], pending['generation'])
    marker = folder / 'validated.json'
    record = json.loads(marker.read_text())
    record.pop('artifact', None)
    record.pop('installation', None)
    delivery = {'url': f"{app_updates.SOURCE}/releases/download/v{record['version']}/amplifier-unified-{record['version']}-linux-aarch64.zip",
                'sha256': '1'*64, 'manifestSha256': '2'*64, 'target': 'linux-aarch64'}
    record['consumerBundle'] = pending['consumerBundle'] = delivery
    graph = copy.deepcopy(record['componentGraph'])
    for row in graph: row.pop('delivery', None)
    record['componentGraph'] = graph
    record['componentDigest'] = app_updates.components.digest(graph)
    marker.write_text(json.dumps(record))
    python = folder / 'payload/python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.touch()
    runtime = SimpleNamespace(folder=folder/'payload', python=python, environment=lambda: {'FIXTURE_CONSUMER_PROBE':'1'})
    monkeypatch.setattr(consumer_updates, 'selected_runtime', lambda *args, **kwargs: runtime)
    async def read(*args): return graph
    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    monkeypatch.setattr(generations, 'can_read_candidate', AsyncMock(return_value=readable))
    if not readable:
        with pytest.raises(ValueError, match='launcher cannot select'):
            await app_updates.activate(manager)
        assert not promoted.probe_calls
        assert generations.active(manager.home) is None
        assert not manager.service.state['updates'].get('pendingReplacement')
        promoted.restart.assert_not_awaited()
        return
    await app_updates.activate(manager)
    assert generations.active(manager.home) is None
    assert not work_paused(promoted.service.state)
    assert manager.service.state['updates']['phase'] == 'error'
    assert 'No application was replaced' in manager.service.state['updates']['detail']
    assert promoted.probe_calls == [python]
    promoted.restart.assert_not_awaited()
    assert not any('install' in args and not options.get('env',{}).get('UV_TOOL_DIR')
                   for args,options in promoted.calls)


async def test_activate_consumer_selected_runtime_runs_off_event_loop_with_live_health(promoted, monkeypatch):
    import asyncio
    import threading
    from aiohttp import web, ClientSession, ClientTimeout
    from test_update_readiness import HeldOwner, listener

    manager = promoted.manager
    pending = manager.service.state['updates']['pendingApp']
    folder = generations.directory(manager.home, pending['revision'], pending['generation'])
    marker = folder / 'validated.json'
    record = json.loads(marker.read_text())
    record.pop('artifact', None)
    record.pop('installation', None)
    delivery = {'url': f"{app_updates.SOURCE}/releases/download/v{record['version']}/amplifier-unified-{record['version']}-linux-aarch64.zip",
                'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': 'linux-aarch64'}
    record['consumerBundle'] = pending['consumerBundle'] = delivery
    graph = copy.deepcopy(record['componentGraph'])
    for row in graph:
        row.pop('delivery', None)
    record['componentGraph'] = graph
    record['componentDigest'] = app_updates.components.digest(graph)
    marker.write_text(json.dumps(record))
    python = folder / 'payload/python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.touch()
    runtime = SimpleNamespace(folder=folder / 'payload', python=python, environment=lambda: {'FIXTURE_CONSUMER_PROBE': '1'})

    loop_thread = threading.get_ident()
    held = HeldOwner(None, questions=1)
    observed = {}

    def slow_selected_runtime(target_folder, validated, *, check_cancelled=None, verify_files=True):
        observed['thread'] = threading.get_ident()
        observed['has_check_cancelled'] = callable(check_cancelled)
        observed['verify_files'] = verify_files
        held(None)
        return runtime

    monkeypatch.setattr(consumer_updates, 'selected_runtime', slow_selected_runtime)

    async def read(*args):
        return graph

    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    monkeypatch.setattr(generations, 'can_read_candidate', AsyncMock(return_value=False))

    service = SimpleNamespace()

    async def health(request):
        return web.json_response({'ok': True})

    runner, site, sock = await listener(SimpleNamespace(service=service), health)
    await site.start()
    task = asyncio.create_task(app_updates.activate(manager))
    try:
        await held.started(0)
        async with ClientSession(timeout=ClientTimeout(total=1)) as client:
            async with client.get(f'http://127.0.0.1:{service.port}/api/health') as response:
                assert response.status == 200 and (await response.json())['ok']
        held.go()
        with pytest.raises(ValueError, match='launcher cannot select'):
            await asyncio.wait_for(task, 5)
        assert observed['thread'] != loop_thread
        assert observed['has_check_cancelled'] is True
        assert observed['verify_files'] is True
        assert not any(held.on_loop)
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
        sock.close()


async def test_stage_runs_cold_cache_runtime_checks_off_event_loop(managed, tmp_path, monkeypatch):
    import threading

    consumer_updates._observed_runtime.cache_clear()
    loop_thread = threading.get_ident()
    observed = {'installed_extras': [], 'running_runtime': [], 'installed_graph': []}

    def fake_extras():
        observed['installed_extras'].append(threading.get_ident())
        return []

    def fake_running_runtime(home=None):
        observed['running_runtime'].append(threading.get_ident())
        return SimpleNamespace(folder=tmp_path / 'payload', sha256='0' * 64)

    def fake_installed_graph():
        observed['installed_graph'].append(threading.get_ident())
        return [{'name': 'amplifier-core', 'version': '1.0.0'}]

    monkeypatch.setattr(app_updates, 'installed_extras', fake_extras)
    monkeypatch.setattr(consumer_updates, 'running_runtime', fake_running_runtime)
    monkeypatch.setattr(app_updates.components, 'installed_graph', fake_installed_graph)

    async def fail_download(*args, **kwargs):
        raise ValueError('stop after host-components')

    monkeypatch.setattr(consumer_updates, 'download', fail_download)

    revision = 'a' * 40
    version = '0.145.26'
    delivery = {
        'url': f'{app_updates.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-linux-aarch64.zip',
        'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': 'linux-aarch64',
    }
    manager = managed.manager
    manager.service.state['updates']['application'] = {
        'status': 'update', 'latest': f'v{version}', 'revision': revision,
        'canInstall': True, 'consumerBundle': delivery,
    }
    with pytest.raises(ValueError, match='stop after host-components'):
        await app_updates.stage(manager)

    for key, threads in observed.items():
        assert threads, f'{key} was not called'
        assert all(tid != loop_thread for tid in threads), f'{key} ran on the event loop'


def prepared_payload(promoted, monkeypatch):
    """Turn the prepared candidate into a complete payload; return its interpreter and graph."""
    manager = promoted.manager
    pending = manager.service.state['updates']['pendingApp']
    folder = generations.directory(manager.home, pending['revision'], pending['generation'])
    marker = folder / 'validated.json'
    record = json.loads(marker.read_text())
    record.pop('artifact', None)
    record.pop('installation', None)
    delivery = {'url': f"{app_updates.SOURCE}/releases/download/v{record['version']}/amplifier-unified-{record['version']}-linux-aarch64.zip",
                'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': 'linux-aarch64'}
    record['consumerBundle'] = pending['consumerBundle'] = delivery
    graph = copy.deepcopy(record['componentGraph'])
    for row in graph:
        row.pop('delivery', None)
    record['componentGraph'] = graph
    record['componentDigest'] = app_updates.components.digest(graph)
    marker.write_text(json.dumps(record))
    python = folder / 'payload/python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.touch()
    runtime = SimpleNamespace(folder=folder / 'payload', python=python, environment=lambda: {})
    monkeypatch.setattr(consumer_updates, 'selected_runtime', lambda *args, **kwargs: runtime)

    async def read(*args):
        return graph

    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    return python


def record_drain_admission(monkeypatch, events):
    from amplifier_web import update_drain
    original = update_drain.prepare

    async def prepare(manager, release):
        events.append('drain')
        return await original(manager, release)

    monkeypatch.setattr(update_drain, 'prepare', prepare)


async def test_unreadable_payload_is_refused_before_the_active_work_wait(promoted, monkeypatch):
    manager, service = promoted.manager, promoted.service
    prepared_payload(promoted, monkeypatch)
    events = []
    record_drain_admission(monkeypatch, events)
    monkeypatch.setattr(generations, 'can_read_candidate', AsyncMock(return_value=False))
    service._session()['status'] = 'working'
    assert manager.app_busy()

    with pytest.raises(ValueError, match='launcher cannot select'):
        await app_updates.activate(manager)

    state = service.state['updates']
    assert events == []
    assert state['phase'] == 'error' and state['pendingApp'] is None
    assert 'Re-run the Amplifier installer' in state['error']
    assert manager.diagnostics.state['lastFailure']['reason'] == 'native-installer-required'
    assert not state.get('drain') and not state.get('pendingReplacement') and not state.get('pendingRestart')
    assert generations.active(manager.home) is None and not work_paused(service.state)
    assert service._session()['status'] == 'working'
    assert not promoted.probe_calls
    promoted.restart.assert_not_awaited()


async def test_readable_payload_is_proven_once_then_waits_for_work(promoted, monkeypatch):
    manager, service = promoted.manager, promoted.service
    python = prepared_payload(promoted, monkeypatch)
    promoted.candidate_failure = None
    events = []
    record_drain_admission(monkeypatch, events)

    async def read_candidate(*args, **kwargs):
        events.append('compatibility')
        return True

    monkeypatch.setattr(generations, 'can_read_candidate', read_candidate)
    status = service._session()['status']
    service._session()['status'] = 'working'
    pending = copy.deepcopy(service.state['updates']['pendingApp'])

    await app_updates.activate(manager)
    await app_updates.activate(manager)  # The next idle tick asks the same candidate again.

    assert events == ['compatibility', 'drain', 'drain']
    state = service.state['updates']
    assert state['phase'] == 'app-staged' and state['pendingApp'] == pending
    assert not state.get('pendingReplacement') and generations.active(manager.home) is None
    promoted.restart.assert_not_awaited()

    service._session()['status'] = status
    events.clear()
    await app_updates.activate(manager)
    # The check after the wait stays authoritative for the actual selection.
    assert events == ['drain', 'compatibility']
    assert promoted.probe_calls == [python]
    promoted.restart.assert_awaited_once_with(manager)


@pytest.mark.parametrize('readable', [False, True])
async def test_staging_offers_only_a_payload_that_the_launcher_reads(managed, monkeypatch, tmp_path, readable):
    from amplifier_web import release_channels
    from test_release_channels import recipe

    manager, service = managed.manager, managed.service
    prefix = tmp_path / 'installed'
    site = prefix / 'lib/python3.13/site-packages'
    (site / 'amplifier_web').mkdir(parents=True)
    (site / 'amplifier_web/application_generations.py').touch()
    selected = recipe()
    delivery = release_channels.delivery({'recipe': selected})
    service.state['updates']['application'] = {'status': 'update', 'latest': selected['version'],
        'revision': selected['revision'], 'consumerBundle': delivery}
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', AsyncMock(return_value=True))
    monkeypatch.setattr(consumer_updates, 'download', AsyncMock(return_value=tmp_path / 'download'))

    async def stage_candidate(home, archive, *, delivery, revision, version, generation, **kwargs):
        folder = generations.directory(home, revision, generation)
        folder.mkdir(parents=True)
        return {'revision': revision, 'generation': generation, 'version': version, 'extras': ['tui'],
                'consumerBundle': delivery, 'componentGraph': [], 'componentDigest': 'd' * 64,
                'folder': folder, 'prefix': folder / 'payload/python'}

    monkeypatch.setattr(consumer_updates, 'stage_candidate', stage_candidate)
    launcher_calls = []

    async def process(*args, **kwargs):
        launcher_calls.append(str(args[0]))
        return 'compatible\n' if readable else 'unsupported\n'

    monkeypatch.setattr(app_updates, 'process', process)
    phases = []
    publish = service._publish_changes

    def observe(*args, **kwargs):
        phases.append(service.state['updates'].get('phase'))
        return publish(*args, **kwargs)

    monkeypatch.setattr(service, '_publish_changes', observe)
    events = []
    record_drain_admission(monkeypatch, events)
    service._session()['status'] = 'working'

    if not readable:
        with pytest.raises(ValueError, match='launcher cannot select'):
            await app_updates.stage(manager)
        state = service.state['updates']
        assert state['phase'] == 'error' and not state.get('pendingApp')
        assert 'app-staged' not in phases
        assert 'Re-run the Amplifier installer' in state['error']
        assert manager.diagnostics.state['lastFailure']['reason'] == 'native-installer-required'
    else:
        await app_updates.stage(manager)
        assert service.state['updates']['phase'] == 'app-staged'
    assert launcher_calls == [str(prefix / 'bin/python')]
    assert events == []
    assert service._session()['status'] == 'working'
    assert not service.state['updates'].get('drain') and not service.state['updates'].get('pendingReplacement')


async def test_payload_not_verified_at_staging_is_still_checked_before_the_active_work_wait(
        managed, monkeypatch, tmp_path):
    from test_app_features import BASELINE, CANDIDATE

    manager, service = managed.manager, managed.service
    prefix = tmp_path / 'installed'
    site = prefix / 'lib/python3.13/site-packages'
    (site / 'amplifier_web').mkdir(parents=True)
    (site / 'amplifier_web/application_generations.py').touch()
    version = next(row['version'] for row in CANDIDATE if row['name'] == 'amplifier-unified')
    revision = 'a' * 40
    delivery = {'url': f'{app_updates.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-linux-aarch64.zip',
                'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': 'linux-aarch64'}
    service.state['updates']['application'] = {'status': 'update', 'latest': version,
        'revision': revision, 'consumerBundle': delivery}
    graph = copy.deepcopy(CANDIDATE)
    for row in graph:
        row.pop('delivery', None)
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda home=None: None)
    monkeypatch.setattr(consumer_updates, 'download', AsyncMock(return_value=tmp_path / 'download'))
    python = tmp_path / 'payload-python'

    async def stage_candidate(home, archive, *, delivery, revision, version, generation, **kwargs):
        folder = generations.directory(home, revision, generation)
        folder.mkdir(parents=True)
        (folder / 'components.txt').write_text(app_updates.components.requirements(graph))
        return {'revision': revision, 'generation': generation, 'version': version, 'extras': ['tui'],
                'consumerBundle': delivery, 'componentGraph': graph,
                'componentDigest': app_updates.components.digest(graph),
                'folder': folder, 'prefix': folder / 'payload/python'}

    monkeypatch.setattr(consumer_updates, 'stage_candidate', stage_candidate)
    monkeypatch.setattr(consumer_updates, 'selected_runtime', lambda *args, **kwargs: SimpleNamespace(
        folder=tmp_path / 'payload', python=python, environment=lambda: {}))
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(generations, 'can_read_candidate', check)
    events = []
    record_drain_admission(monkeypatch, events)
    service._session()['status'] = 'working'
    assert app_updates.components.installed_graph() == BASELINE

    resolve = app_updates.installed_target
    discovery = AsyncMock(side_effect=ValueError('not resolvable yet'))
    monkeypatch.setattr(app_updates, 'installed_target', discovery)
    await app_updates.stage(manager)
    assert service.state['updates']['phase'] == 'app-staged'
    # Unpackaged and not composed: staging does no launcher discovery at all.
    discovery.assert_not_awaited()
    assert getattr(manager, '_bootstrap_read', None) is None
    check.assert_not_awaited()

    monkeypatch.setattr(app_updates, 'installed_target', resolve)
    assert manager.app_busy()
    with pytest.raises(ValueError, match='launcher cannot select'):
        await app_updates.activate(manager)

    check.assert_awaited_once()
    assert events == []
    state = service.state['updates']
    assert state['phase'] == 'error' and state['pendingApp'] is None
    assert not state.get('drain') and not state.get('pendingReplacement')
    assert service._session()['status'] == 'working'


def on_disk_launcher(folder, *, before_0_145_31):
    """A separate launcher environment with this app's real reader, or the reader rule before 0.145.31."""
    package = Path(app_updates.__file__).parent
    venv.EnvBuilder(with_pip=False, symlinks=True).create(folder)
    site = next(folder.glob('lib/python*/site-packages'))
    shutil.copytree(package, site / 'amplifier_web', ignore=shutil.ignore_patterns('static', '__pycache__'))
    (site / 'dependencies.pth').write_text(sysconfig.get_paths()['purelib'] + '\n')
    info = site / 'amplifier_unified-0.1.0.dist-info'
    info.mkdir()
    (info / 'METADATA').write_text('Name: amplifier-unified\nVersion: 0.1.0\n')
    if before_0_145_31:
        reader = site / 'amplifier_web/consumer_runtime.py'
        current = 'runtime/(?:sources/[a-f0-9]{24}|[a-f0-9]{8})'
        assert reader.read_text().count(current) == 1
        reader.write_text(reader.read_text().replace(current, 'runtime/sources/[a-f0-9]{24}'))
    return folder


def compact_windows_candidate(promoted, tmp_path):
    """Replace the prepared candidate with a payload in a Windows build's default source layout."""
    from test_consumer_runtime_sources import source_builder, source_input

    manager = promoted.manager
    pending = manager.service.state['updates']['pendingApp']
    folder = generations.directory(manager.home, pending['revision'], pending['generation'])
    marker = folder / 'validated.json'
    record = json.loads(marker.read_text())
    record.pop('artifact', None)
    record.pop('installation', None)
    version, revision, target = record['version'], record['revision'], 'windows-x86_64'
    (tmp_path / 'source').mkdir()
    _, selection, _, source_wheel, bindings = source_input(tmp_path / 'source')
    payload = folder / 'payload'
    shutil.rmtree(payload, ignore_errors=True)
    descriptor, _ = source_builder.capture_sources(
        selection, payload, {'packaged-example': source_wheel}, bindings,
        compact_roots=source_builder.default_compact_roots(target))
    wheels = [{'name': name, 'version': number, 'sha256': 'c' * 64}
              for name, number in (('amplifier-unified', version), ('packaged-example', '1.0.0'))]
    direct = {'url': 'file:///build/wheel.whl', 'archive_info': {'hashes': {'sha256': 'c' * 64}}}
    rows = [{'name': row['name'], 'version': row['version'], 'direct': direct} for row in wheels]
    rows[0]['stamp'] = {'schema': 1, 'repository': consumer_updates.artifacts.REPOSITORY,
                        'version': version, 'revision': revision}
    (payload / 'python/Lib/site-packages').mkdir(parents=True)
    # Stands in for the payload interpreter: it answers the installed-package probe.
    python = payload / 'python/python.exe'
    python.write_text(f"#!/bin/sh\necho '{json.dumps(rows)}'\n")
    python.chmod(0o755)
    files = []
    for path in sorted(payload.rglob('*')):
        if path.is_file():
            mode = 0o755 if path == python else 0o644
            path.chmod(mode)
            files.append({'path': path.relative_to(payload).as_posix(), 'size': path.stat().st_size,
                          'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'mode': mode})
    manifest = {'schema_version': 1, 'product': 'amplifier-unified', 'version': version, 'source': revision,
                'target': target, 'python': 'python/python.exe', 'files': files,
                'runtime': {**descriptor, 'local_roots': ['python/Lib/site-packages']},
                'build_inputs': {'wheels': wheels}}
    raw = json.dumps(manifest).encode()
    (payload / 'bundle.json').write_bytes(raw)
    delivery = {'url': f'{app_updates.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-{target}.zip',
                'sha256': '1' * 64, 'manifestSha256': hashlib.sha256(raw).hexdigest(), 'target': target}
    record['consumerBundle'] = pending['consumerBundle'] = delivery
    runtime = consumer_updates.selected_runtime(folder, record)
    assert all(re.fullmatch(r'runtime/[a-f0-9]{8}', row['root']) for row in runtime.sources)
    record['componentGraph'] = consumer_updates.component_graph(rows, runtime)
    record['componentDigest'] = app_updates.components.digest(record['componentGraph'])
    (folder / 'components.txt').write_text(app_updates.components.requirements(record['componentGraph']))
    marker.write_text(json.dumps(record))
    return record


@pytest.mark.skipif(os.name == 'nt', reason='the payload interpreter of this fixture is a POSIX script')
@pytest.mark.parametrize('before_0_145_31', [True, False], ids=['old-launcher', 'refreshed-launcher'])
async def test_windows_compact_payload_needs_a_launcher_that_reads_it(
        promoted, monkeypatch, tmp_path, before_0_145_31):
    manager, service = promoted.manager, promoted.service
    record = compact_windows_candidate(promoted, tmp_path)
    launcher = on_disk_launcher(tmp_path / 'launcher', before_0_145_31=before_0_145_31)
    promoted.previous['installation'] = str(launcher)  # The installation's launcher.
    monkeypatch.setattr(generations, 'can_read_candidate', READ_CANDIDATE)
    fixture_process = app_updates.process

    async def process(*args, **kwargs):
        real = Path(args[0]).is_relative_to(launcher)
        return await (PROCESS if real else fixture_process)(*args, **kwargs)

    monkeypatch.setattr(app_updates, 'process', process)

    async def read(*args):
        return copy.deepcopy(record['componentGraph'])

    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    promoted.candidate_failure = None
    events = []
    record_drain_admission(monkeypatch, events)
    status = service._session()['status']
    service._session()['status'] = 'working'

    if before_0_145_31:
        with pytest.raises(ValueError, match='launcher cannot select'):
            await app_updates.activate(manager)
        state = service.state['updates']
        assert events == []  # Refused before the wait for active work.
        assert state['phase'] == 'error' and state['pendingApp'] is None
        assert 'Re-run the Amplifier installer' in state['error']
        assert manager.diagnostics.state['lastFailure']['reason'] == 'native-installer-required'
        assert generations.active(manager.home) is None and not work_paused(service.state)
        assert service._session()['status'] == 'working'
        promoted.restart.assert_not_awaited()
        return

    await app_updates.activate(manager)
    assert events == ['drain'] and service.state['updates']['phase'] == 'app-staged'
    service._session()['status'] = status
    await app_updates.activate(manager)
    assert generations.active(manager.home)['generation'] == record['generation']
    promoted.restart.assert_awaited_once_with(manager)
