"""Post-ack uv consolidation keeps serving B and durable work admission intact.

The official wheel, installation metadata, active pointer and saved database are
real fixture files. uv, package probes and service restart are isolated doubles;
this does not claim native installer or live-service acceptance.
"""
import asyncio
import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_updates, application_generations as generations
from amplifier_web import deployment_service as services, update_retention
from amplifier_web.shared_state import shared_state_home
from amplifier_web.updates import work_paused
from test_app_features import managed  # noqa: F401
from test_update_replacement import stage_replacement, saved_updates
from test_update_wait_operations import journal_bytes, legacy_ended

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='POSIX uv service fixture')


@pytest.fixture
async def running(managed, monkeypatch, tmp_path):
    case = managed
    stable = tmp_path / 'tools/amplifier-unified'
    case.previous['installation'] = str(stable)
    await stage_replacement(case, 'app')
    pending = case.service.state['updates']['pendingApp']
    folder = generations.directory(case.manager.home, pending['revision'], pending['generation'])
    receipt = json.loads((folder / 'validated.json').read_bytes())
    prefix = folder / 'tools/amplifier-unified'
    # A really differs from B; synthetic uv replaces its metadata below.
    info = stable / 'lib/python3.13/site-packages/amplifier_unified-0.0.1.dist-info'
    info.mkdir(parents=True)
    (info / 'METADATA').write_text('Name: amplifier-unified\nVersion: 0.0.1\n')
    selected = generations.promote(case.manager.home, receipt, stable)
    case.stable, case.prefix, case.folder, case.receipt = stable, prefix, folder, receipt
    case.selected, case.pointer = selected, generations.binding_bytes(case.manager.home)
    case.process = SimpleNamespace(prefix=str(prefix), platform='linux', _base_executable=sys._base_executable)
    monkeypatch.setattr(app_updates, 'sys', case.process)
    monkeypatch.setattr(app_updates, '__file__', str(prefix / 'lib/python3.13/site-packages/amplifier_web/app_updates.py'))
    launcher = tmp_path / 'bin/amplifier-unified'
    monkeypatch.setattr(app_updates, 'installed_target', AsyncMock(return_value=(
        '/fixture/uv', str(launcher), prefix / 'bin/python', case.previous)))
    command = [str(launcher), '--no-open', '--data-dir', str(case.manager.home),
               '--workspace', str(case.service.default_workspace), 'serve']
    ownership = str(shared_state_home()).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    case.registration = tmp_path / 'amplifier-unified.service'
    case.registration.write_text(services.MARKER + '\nExecStart=' + ' '.join(map(shlex.quote, command))
        + f'\nEnvironment="AMPLIFIER_SESSION_STATE_HOME={ownership}"\n')
    monkeypatch.setattr(services, 'registration', lambda _: (case.registration, case.registration.read_bytes()))
    updates = case.service.state['updates']
    updates.update(phase='installed', pendingApp=None, pendingRestart=None, pendingReplacement=None,
        applicationResult={'phase': 'restart-ack', **{k: case.manager.running_identity[k] for k in ('version', 'revision')}})
    case.service._publish_changes(globals={'updates'})
    case.protected, case.processes, case.on_probe = [], [], lambda: None
    async def probe(kind, values, *, timeout):
        assert values['paths'] == [str(stable)]
        case.on_probe()
        return {'witnesses': [], 'protected': case.protected} if kind == 'application-references' else case.processes
    monkeypatch.setattr(update_retention, '_probe', probe)
    case.installs, case.before_install = [], lambda: None
    original = app_updates.process
    async def process(*args, **kwargs):
        if 'tool' in args and 'install' in args:
            marker = saved_updates(case.service)['pendingReplacement']
            assert marker == case.service.state['updates']['pendingReplacement']
            assert marker['stableInstallation']['prefix'] == str(stable)
            assert work_paused(case.service.state) and generations.active(case.manager.home) == selected
            case.installs.append((args, kwargs))
            case.before_install()
            shutil.rmtree(stable)
        return await original(*args, **kwargs)
    monkeypatch.setattr(app_updates, 'process', process)
    case.calls.clear()
    return case


async def test_healthy_B_finishes_exact_stable_install_once_with_saved_fence(running):
    case = running
    sessions, settings = copy.deepcopy(case.service.state['sessions']), copy.deepcopy(case.service.state['settings'])
    pointer_receipt = (case.folder / 'validated.json').read_bytes()
    assert await app_updates.settle_uv_running(case.manager)
    assert len(case.installs) == 1
    args, options = case.installs[0]
    assert args[-1] == app_updates.install_requirement(case.receipt['revision'], ['tui'], case.artifact)
    assert '--upgrade' not in args and args[args.index('--link-mode') + 1] == 'copy'
    assert args[args.index('--overrides') + 1] == args[args.index('--with-requirements') + 1]
    assert options['env']['UV_TOOL_DIR'] == str(case.stable.parent)
    assert options['env']['UV_NO_CONFIG'] == '1'
    assert generations.binding_bytes(case.manager.home) is None
    state = saved_updates(case.service)
    assert not state['pendingReplacement'] and state['pendingRestart']['qualification']['artifact'] == case.artifact
    assert state['pendingRestart']['stableInstallation'] == generations.bootstrap_identity(case.stable)
    assert case.service.state['sessions'] == sessions and case.service.state['settings'] == settings
    assert (case.folder / 'validated.json').read_bytes() == pointer_receipt
    assert generations.bootstrap_identity(case.prefix) == case.receipt['installation']
    case.restart.assert_awaited_once_with(case.manager)
    assert not await app_updates.settle_uv_running(case.manager)
    assert len(case.installs) == 1


@pytest.mark.parametrize('change', ['unacknowledged', 'wrong-version', 'busy', 'consumer', 'unmanaged',
                                  'artifact', 'graph', 'extras', 'bootstrap', 'registration', 'no-wheel-receipt'])
async def test_preflight_refusal_never_changes_stable_or_pointer(running, monkeypatch, change):
    case = running
    if change == 'unacknowledged':
        case.service.state['updates']['applicationResult']['phase'] = 'restart_pending'
    elif change == 'wrong-version':
        case.manager.running_identity['version'] = '99.9.9'
    elif change == 'busy':
        monkeypatch.setattr(case.manager, 'app_blockers', lambda: ['work'])
    elif change == 'consumer':
        from amplifier_web.consumer_installation import BINDING
        (case.manager.home / BINDING).touch()
    elif change == 'unmanaged':
        monkeypatch.setattr(services, 'current_process_is_unit_managed', lambda _: False)
    elif change == 'artifact':
        Path(case.artifact['path']).write_bytes(b'corrupt retained artifact')
    elif change == 'graph':
        monkeypatch.setattr(app_updates.components, 'read_graph', AsyncMock(return_value=[]))
    elif change == 'extras':
        monkeypatch.setattr(app_updates, 'installed_extras', lambda: [])
    elif change == 'bootstrap':
        next(case.stable.rglob('METADATA')).write_text('manual upgrade')
    elif change == 'registration':
        case.registration.write_text('custom service')
    else:
        receipt = dict(case.receipt)
        receipt.pop('artifact')
        (case.folder / 'validated.json').write_text(json.dumps(receipt))
    old = generations.bootstrap_identity(case.stable)
    assert not await app_updates.settle_uv_running(case.manager)
    assert generations.bootstrap_identity(case.stable) == old
    assert generations.binding_bytes(case.manager.home) == case.pointer
    assert not case.installs and not saved_updates(case.service).get('pendingReplacement')
    case.restart.assert_not_awaited()


@pytest.mark.parametrize('change', ['references', 'process', 'registration', 'pointer', 'new-dependency', 'intent', 'work'])
async def test_final_admission_defers_when_evidence_changes(running, monkeypatch, change):
    case = running
    def mutate():
        if change == 'references':
            case.protected.append('saved worker')
        elif change == 'process':
            case.processes.append('old program')
        elif change == 'registration':
            case.registration.write_text(case.registration.read_text() + '# changed\n')
        elif change == 'pointer':
            value = json.loads(case.pointer)
            value['extra'] = True
            (case.manager.home / 'updates/application-active.json').write_text(json.dumps(value))
        elif change == 'new-dependency':
            site = next((case.prefix / 'lib').glob('python*/site-packages'))
            (site / 'new_dependency-1.dist-info').mkdir(exist_ok=True)
        elif change == 'intent':
            case.service.state['updates']['applicationIntent'] = {'changed': True}
        else:
            monkeypatch.setattr(case.manager, 'app_blockers', lambda: ['work'])
    case.on_probe = mutate
    assert not await app_updates.settle_uv_running(case.manager)
    assert not case.installs
    assert not saved_updates(case.service).get('pendingReplacement')


async def test_absent_exact_wheel_reacquired_without_rewriting_receipt(running, monkeypatch):
    case = running
    path = Path(case.artifact['path'])
    raw = path.read_bytes()
    path.unlink()
    async def prepare(folder, version, revision, *, delivery):
        assert folder == case.folder and version == case.receipt['version'] and revision == case.receipt['revision']
        assert delivery == {key: case.artifact[key] for key in ('url', 'sha256')}
        path.write_bytes(raw)
        return dict(case.artifact)
    download = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(app_updates.artifacts, 'prepare', download)
    assert await app_updates.settle_uv_running(case.manager)
    download.assert_awaited_once()


@pytest.mark.parametrize('failure', ['install', 'cancel', 'probe', 'graph', 'pointer', 'restart'])
async def test_uncertain_effect_keeps_durable_gate_and_never_replays(running, monkeypatch, failure):
    case = running
    original = app_updates.process
    async def process(*args, **kwargs):
        if 'install' in args and failure in {'install', 'cancel'}:
            assert saved_updates(case.service)['pendingReplacement']
            raise asyncio.CancelledError() if failure == 'cancel' else RuntimeError('unknown uv result')
        if Path(args[0]) == case.stable / 'bin/python' and failure == 'probe':
            raise RuntimeError('failed installed probe')
        return await original(*args, **kwargs)
    monkeypatch.setattr(app_updates, 'process', process)
    if failure == 'graph':
        graph = copy.deepcopy(case.receipt['componentGraph'])
        monkeypatch.setattr(app_updates.components, 'read_graph', AsyncMock(side_effect=[graph, []]))
    if failure == 'pointer':
        monkeypatch.setattr(generations, 'settle_at_bootstrap', lambda *a: (_ for _ in ()).throw(ValueError('changed pointer')))
    if failure == 'restart':
        case.restart.side_effect = RuntimeError('unknown restart')
    if failure == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await app_updates.settle_uv_running(case.manager)
    else:
        assert await app_updates.settle_uv_running(case.manager)
    state = saved_updates(case.service)
    assert state.get('pendingReplacement') or state.get('pendingRestart')
    assert work_paused(case.service.state)
    calls = list(case.calls)
    assert not await app_updates.settle_uv_running(case.manager)
    assert case.calls == calls


async def test_same_version_B_cannot_acknowledge_but_stable_successor_can(running, monkeypatch):
    case = running
    assert await app_updates.settle_uv_running(case.manager)
    target = saved_updates(case.service)['pendingRestart']
    assert not await app_updates.verify_uv_settlement(case.manager, target)
    case.process.prefix = str(case.stable)
    monkeypatch.setattr(app_updates, '__file__', str(case.stable / 'lib/python3.13/site-packages/amplifier_web/app_updates.py'))
    app_updates.installed_target.return_value = ('/fixture/uv', '/fixture/launcher', case.stable / 'bin/python', case.previous)
    assert await app_updates.verify_uv_settlement(case.manager, target)
    assert await app_updates.verify_uv_settlement(case.manager, {})
    (case.manager.home / 'updates/application-active.json').write_bytes(case.pointer)
    assert not await app_updates.verify_uv_settlement(case.manager, target)


async def test_original_host_graph_is_historical_not_reactivation_authority(running):
    case = running
    receipt = dict(case.receipt, hostGraph=[{'not': 'current B'}], hostDigest='old A')
    (case.folder / 'validated.json').write_text(json.dumps(receipt))
    assert await app_updates.settle_uv_running(case.manager)
    assert saved_updates(case.service)['pendingRestart']['qualification']['dependencyDigest'] == app_updates.components.digest(
        [row for row in case.receipt['componentGraph'] if row['name'] != 'amplifier-unified'])


@pytest.fixture
async def ended_operation(running, monkeypatch):
    from amplifier_foundation.session import SharedSessionStore
    from amplifier_web.runtime import RuntimeManager
    case = running
    runtime = RuntimeManager(command=['unused'])
    runtime.home = case.service.data_dir
    monkeypatch.setattr(case.service, 'runtime', runtime)
    sid = await legacy_ended(case.service, 'original-child')
    session = case.service._session(sid)
    session.update(status='stopped', interruptionRevision=3,
        queuedMessages={'revision': 4, 'status': 'held',
                        'items': [{'id': 'held-input', 'text': 'Do not send this'}]})
    case.service.state['view']['draft'] = 'Keep this draft'
    case.service.state['updates'].pop('pendingApp')
    case.service.state['updates']['application']['waitingForSettlement'] = True
    assert case.manager.app_busy()
    async with case.service.lock:
        case.service.operations.reconcile_app_dependencies()
    assert not case.manager.app_busy() and case.manager.busy()
    case.native_stores = [SharedSessionStore(session['workspace'], identity)
                          for identity in (sid, 'original-child')]
    case.original_journal = journal_bytes(case.service)
    case.original_user_state = {key: copy.deepcopy(case.service.state[key])
                               for key in ('sessions', 'settings', 'view')}
    yield case
    runtime.workers.clear()
    runtime._preparations.clear()
    runtime._locks.clear()


@pytest.mark.parametrize('outcome', ['success', 'cancel', 'unknown'])
async def test_ended_owner_exclusion_spans_uv_install_probe_and_restart(
        ended_operation, monkeypatch, outcome):
    from amplifier_foundation.session import SessionBusyError
    case = ended_operation
    phases = []

    async def boundary(phase):
        assert 'pendingApp' not in case.service.state['updates']
        for _ in range(2):
            for store in case.native_stores:
                try:
                    acquired = store.acquire(app='competing-native-writer')
                except SessionBusyError:
                    pass
                else:
                    acquired.release()
                    pytest.fail('Native ownership was released during settlement')
            await asyncio.sleep(0)
        phases.append(phase)

    process = app_updates.process
    async def observed_process(*args, **kwargs):
        if 'tool' in args and 'install' in args:
            await boundary('install')
        elif Path(args[0]) == case.stable / 'bin/python':
            await boundary('probe')
        return await process(*args, **kwargs)
    monkeypatch.setattr(app_updates, 'process', observed_process)

    async def restart(manager):
        assert manager is case.manager
        await boundary('restart')
        if outcome == 'cancel':
            raise asyncio.CancelledError()
        if outcome == 'unknown':
            raise RuntimeError('Restart result is unknown')
    case.restart.side_effect = restart
    if outcome == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await app_updates.settle_uv_running(case.manager)
    else:
        assert await app_updates.settle_uv_running(case.manager)
    assert phases == ['install', 'probe', 'restart']
    assert len(case.installs) == 1
    case.restart.assert_awaited_once_with(case.manager)
    for store in case.native_stores:
        store.acquire(app='after-settlement-attempt').release()
    assert saved_updates(case.service)['pendingRestart']
    assert work_paused(case.service.state)
    assert journal_bytes(case.service) == case.original_journal
    assert {key: case.service.state[key] for key in case.original_user_state} == case.original_user_state
    assert case.service.operations.active_session_ids() == {case.service._session()['id']}
    calls = list(case.calls)
    assert not await app_updates.settle_uv_running(case.manager)
    assert case.calls == calls  # No second install or replay after any outcome.


@pytest.mark.parametrize('identity', ['current', 'original'])
async def test_late_native_writer_prevents_uv_settlement_without_effects(ended_operation, identity):
    case = ended_operation
    held = None
    def arrive():
        nonlocal held
        if held is None:
            held = case.native_stores[0 if identity == 'current' else 1].acquire(app='late-native-writer')
    case.on_probe = arrive
    try:
        assert not await app_updates.settle_uv_running(case.manager)
        assert held is not None
        assert not case.installs and not saved_updates(case.service).get('pendingReplacement')
        assert generations.binding_bytes(case.manager.home) == case.pointer
        case.restart.assert_not_awaited()
    finally:
        if held:
            held.release()
    assert journal_bytes(case.service) == case.original_journal
    assert {key: case.service.state[key] for key in case.original_user_state} == case.original_user_state
