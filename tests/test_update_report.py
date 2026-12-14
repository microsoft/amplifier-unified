import asyncio
import json
import shutil
import subprocess

import pytest

from amplifier_web import runtime_environment as environments, update_report
from test_update_wait_intent import prepared
from test_update_wait_operations import journal_bytes, legacy_ended, native_dependency


def _acknowledged_app_with_old_component_history():
    app_attempt, revision = '5' * 32, '2' * 40
    phases = ['ecosystem-source-policy', 'ecosystem-source-preflight', 'ecosystem-prepare',
              'ecosystem-runtime-lock', 'ecosystem-validation', 'ecosystem-source-preflight']
    packages = [None, 'amplifier-module-context-managed', 'amplifier-module-hook-computer-use',
                None, 'amplifier-module-tool-image', 'amplifier-bundle-context-intelligence']
    rows = [{'id': f'{i + 10:032x}', 'attemptId': f'{i + 20:032x}', 'kind': 'ecosystem',
             'status': 'failed', 'phase': phase, 'at': 1794230000 + i * 1000,
             **({'package': packages[i]} if packages[i] else {})} for i, phase in enumerate(phases)]
    rows[3]['at'] = 1794483000
    state = {'phase': 'checked', 'error': None, 'available': 0, 'items': [],
             'sequence': {'stage': 'complete', 'install': False},
             'application': {'status': 'current', 'current': '0.100.2', 'runningRevision': revision},
             'applicationResult': {'phase': 'restart-ack', 'attemptId': app_attempt,
                 'revision': revision, 'version': '0.100.2', 'verifiedAt': 1794821240.24},
             'diagnostics': {'lastFailure': {}, 'activeFailures': {
                 str(i): {'latest': row} for i, row in enumerate(rows)},
                 'completedBatches': [{'kind': 'application', 'phase': 'restart-ack',
                     'attemptId': app_attempt, 'revision': revision, 'startedAt': 1794821240.2,
                     'completedAt': 1794821240.3, 'applicationExtras': []}],
                 'events': [{'kind': 'application', 'phase': 'restart-ack', 'status': 'succeeded',
                     'attemptId': app_attempt, 'at': 1794821240.3} for _ in range(50)]}}
    proof = {'generation': '1' * 32, 'activationUnknown': True, 'qualifiedAt': 1794470895,
             'packages': set(filter(None, packages)), 'components': set(filter(None, packages))}
    return state, proof


@pytest.fixture
def changed_worker(tmp_path):
    from types import SimpleNamespace
    home = tmp_path / 'app'
    repo = tmp_path / 'fixture-runtime'
    repo.mkdir(parents=True)
    old = '1' * 40
    generation = 'a' * 32
    receipt = environments.receipt_directory(home, generation)
    receipt.mkdir(parents=True)
    for dst in ('runtime.toml', 'runtime-base.toml', 'runtime.lock'):
        (receipt / dst).write_text('')
    (receipt / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + 'b' * 32}))
    (home / 'updates/active.json').write_text(json.dumps({'current': generation}))
    project = environments.project_path(home, generation)
    project.mkdir(parents=True)
    (project / 'uv.lock').write_text('')
    (receipt / 'validated.json').write_text('{}')
    (receipt / 'runtime-sources.json').write_text(json.dumps({'fixture-runtime': {'url': repo.as_uri(), 'ref': 'main', 'subdirectory': ''}}))
    direct = {'url': repo.as_uri(), 'vcs_info': {'vcs': 'git', 'requested_revision': old, 'commit_id': old}}
    recorded = [{'name': 'fixture-runtime', 'version': '0.1.0', 'directUrl': direct}]
    (receipt / 'runtime-installed.json').write_text(json.dumps(recorded))
    metadata = project / '.venv/lib/python3.13/site-packages/fixture_runtime-0.1.0.dist-info'
    metadata.mkdir(parents=True)
    (metadata / 'METADATA').write_text('Name: fixture-runtime\nVersion: 0.1.0\n')
    (metadata / 'direct_url.json').write_text(json.dumps({'url': repo.as_uri(), 'dir_info': {'editable': True}}))
    manager = SimpleNamespace(home=home)
    return manager, project, receipt, metadata, {'package': 'fixture-runtime'}


def test_report_explains_drift_without_disclosing_sources(changed_worker):
    manager, project, receipt, metadata, row = changed_worker
    result = update_report.runtime_report(manager.home)
    assert result['sourceChanges'][0]['recorded']['kind'] == 'git'
    assert result['sourceChanges'][0]['installed']['kind'] == 'editable'
    assert str(manager.home.parent) not in json.dumps(result)
    assert 'file:' not in json.dumps(result)
    assert 'recovery' not in result


async def test_diagnostics_action_reads_without_changing_state(tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    service.update_manager = UpdateManager(service)
    before = service.state['revision']
    result = await service.dispatch('updates.diagnostics', {}, include_state=False)
    assert result['accepted'] and result['effects'] == []
    assert result['result']['schema'] == 'amplifier-update-diagnostics-v1'
    assert service.state['revision'] == before
    assert not service.update_manager.lock.locked()
    await service.close()


@pytest.mark.parametrize('proof,expected', [
    ({'packagedRuntime': {'bundleSha256': 'f' * 64, 'packageCount': 5}}, 'packaged-runtime'),
    ({'generation': 'a' * 32}, 'generation'),
    ({'setupRecord': True}, 'setup-record'),
    ({}, 'none'),
])
async def test_support_report_names_installed_proof_without_claiming_worker_readiness(tmp_path, monkeypatch, proof, expected):
    import copy
    from types import SimpleNamespace
    state = {'phase': 'checked', 'sequence': {'stage': 'complete'},
             'application': {'status': 'current'}, 'items': []}
    manager = SimpleNamespace(home=tmp_path, lock=asyncio.Lock(), requires_idle=lambda state: False,
        service=SimpleNamespace(state={'updates': state}), _active_update_evidence=proof)
    monkeypatch.setattr(update_report, 'runtime_report', lambda home: {})
    before = copy.deepcopy(state)
    report = await update_report.collect(manager)
    assert report['updateState']['healthProof'] == expected
    assert 'workerReady' not in report['updateState']
    assert 'bundleSha256' not in json.dumps(report)  # The category needs no extra inventory disclosure.
    assert state == before


async def test_support_report_includes_the_exact_health_selection_outside_recent_events(tmp_path, monkeypatch):
    import copy
    from types import SimpleNamespace
    from amplifier_web import update_health
    state, proof = _acknowledged_app_with_old_component_history()
    selected = state['diagnostics']['activeFailures']['3']['latest']
    selected.update(message='SECRET', path='/private/path', stderr='SECRET')
    m = SimpleNamespace(home=tmp_path, lock=asyncio.Lock(), requires_idle=lambda state: False,
        service=SimpleNamespace(state={'updates': state}), _active_update_evidence=proof)
    monkeypatch.setattr(update_report, 'runtime_report', lambda home: {})
    update_health.publish(m)
    before = copy.deepcopy(state)
    report = await update_report.collect(m)
    assert report['lastFailure'] == {}
    assert all(row['kind'] == 'application' for row in report['events'])
    assert report['selectedFailure'] == {}
    assert 'selectedFailure' not in state['currentStatus']
    assert any(row['id'] == selected['id'] for row in report['activeFailures'])
    assert report['activeFailureCount'] == 6
    assert report['activeFailuresOmitted'] == 0
    assert len(report['activeFailures']) == 6
    assert report['updateState']['activationUnknown'] is True
    assert report['updateState']['configurationChanged'] is False
    assert all(value not in json.dumps(report) for value in ('SECRET', '/private/path'))
    assert state == before


async def test_support_failure_list_is_bounded_without_changing_the_health_selection(tmp_path, monkeypatch):
    import copy
    from types import SimpleNamespace
    from amplifier_web import update_health
    state, proof = _acknowledged_app_with_old_component_history()
    row = state['diagnostics']['activeFailures']['3']['latest']
    state['diagnostics']['activeFailures'] = {str(i): {'latest': {
        **row, 'id': f'{i:032x}', 'attemptId': f'{i + 100:032x}', 'at': row['at'] + i}}
        for i in range(40)}
    state['diagnostics']['activeFailures']['39']['latest'].update(
        message='SECRET', path='/private/path')
    m = SimpleNamespace(home=tmp_path, lock=asyncio.Lock(), requires_idle=lambda state: False,
        service=SimpleNamespace(state={'updates': state}), _active_update_evidence=proof)
    monkeypatch.setattr(update_report, 'runtime_report', lambda home: {})
    before = copy.deepcopy(state)
    report = await update_report.collect(m)
    assert report['activeFailureCount'] == 40 and report['activeFailuresOmitted'] == 8
    assert len(report['activeFailures']) == 32
    assert report['selectedFailure'] == {}
    assert 'selectedFailure' not in update_health.projection(m)
    assert all(value not in json.dumps(report) for value in ('SECRET', '/private/path'))
    assert state == before


@pytest.mark.parametrize('stage,reason',[
    ('release_revision','git_missing'),('release_metadata','timeout'),
    ('SECRET','timeout'),('release_metadata','SECRET'),([],{}),
])
async def test_release_check_report_has_only_closed_boundary_facts(stage,reason,tmp_path,monkeypatch):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=service.update_manager=UpdateManager(service)
    service.state['updates']['application']={'status':'check_failed','checkStage':stage,'checkReason':reason,
        'detail':'SECRET stderr credential /private/path'}
    monkeypatch.setattr(update_report,'runtime_report',lambda home:{})
    try:
        before=json.dumps(service.state['updates'],sort_keys=True)
        result=await service.dispatch('updates.diagnostics',{},include_state=False)
        report=result['result']
        assert json.dumps(service.state['updates'],sort_keys=True)==before
        assert 'SECRET' not in json.dumps(report) and '/private/path' not in json.dumps(report)
        if isinstance(stage,str) and stage.startswith('release_') and reason in ('git_missing','timeout'):
            assert report['releaseCheck']=={'checkStage':stage,'checkReason':reason}
        else:assert 'releaseCheck' not in report
    finally:await service.close()


def test_source_redaction_handles_credential_urls_and_custom_hosts():
    source = update_report.source({'name': 'amplifier-fixture', 'version': '1.0', 'directUrl': {
        'url': 'https://private-account:secret@internal-host/private/repo?access_token=secret',
        'vcs_info': {'vcs': 'git', 'commit_id': 'f' * 40}}})
    text = json.dumps(source)
    assert all(value not in text for value in ('private-account', 'secret', 'internal-host', '/repo'))
    assert source['revision'] == 'f' * 40


async def test_failure_report_remains_available_when_runtime_cannot_be_inspected(changed_worker, monkeypatch):
    from types import SimpleNamespace
    from amplifier_web.updates import UpdateManager
    manager, *_ = changed_worker
    manager.requires_idle = UpdateManager.requires_idle
    manager.lock = asyncio.Lock()
    manager.service = SimpleNamespace(state={'updates': {'error': 'private exception', 'diagnostics': {
        'lastFailure': {'phase': 'ecosystem-runtime-preflight', 'errorType': 'ValueError', 'reason': 'protected-runtime-source',
                        'package': 'amplifier-fixture', 'message': 'secret', 'path': '/private/path'},
        'events': []}}})
    def fail(home): raise OSError('secret path')
    monkeypatch.setattr(update_report, 'runtime_report', fail)
    report = await update_report.collect(manager)
    assert report['runtime']['unavailable']
    assert report['lastFailure']['reason'] == 'protected-runtime-source'
    assert all(value not in json.dumps(report) for value in ('secret', '/private/path', 'private exception'))


async def test_report_contains_bounded_scheduler_state_and_check_history(tmp_path, monkeypatch):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = service.update_manager = UpdateManager(service)
    service.state['updates'].update(phase='installed', detail='private path', available=0, lastCheck=123,
        sequence={'stage':'included', 'nextStage':'other', 'install':True, 'private':'secret'},
        recentChecks=[{'startedAt': n, 'finishedAt': n+1, 'elapsedMs':1000, 'requests':2, 'secret':'private path'} for n in range(8)])
    monkeypatch.setattr(update_report, 'runtime_report', lambda home: {})
    report = await update_report.collect(manager)
    assert report['updateState']['nextStage'] == 'other'
    assert report['updateState']['installRequested'] is True
    assert report['updateState']['revision'] == service.state['revision']
    assert len(report['recentChecks']) == 5
    assert report['recentChecks'][0]['startedAt'] == 3
    assert 'private path' not in json.dumps(report) and 'secret' not in json.dumps(report)
    await service.close()


async def test_gate_observation_revision_precedes_async_inventory(tmp_path, monkeypatch):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = service.update_manager = UpdateManager(service)
    revision = service.state['revision']
    original_to_thread = asyncio.to_thread

    async def inventory_boundary(function, *args):
        service.state['revision'] += 1
        service.state['voicePreviewBusy'] = True
        return {}

    monkeypatch.setattr(update_report.asyncio, 'to_thread', inventory_boundary)
    try:
        report = await update_report.collect(manager)
    finally:
        monkeypatch.setattr(update_report.asyncio, 'to_thread', original_to_thread)
    assert report['activationGate']['stateRevision'] == revision
    assert report['activationGate']['blocked'] is False
    assert service.state['revision'] == revision + 1 and manager.busy()
    await service.close()


async def test_failed_gate_observation_is_unavailable_not_clear(tmp_path, monkeypatch):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = service.update_manager = UpdateManager(service)
    def fail():
        raise ValueError('SECRET_OBSERVER /private/path')
    service.runtime.has_pending_operations = fail
    monkeypatch.setattr(update_report, 'runtime_report', lambda home: {})
    report = await update_report.collect(manager)
    # The canonical gate now classifies a failed runtime sample as a blocker
    # rather than throwing away the complete assessment.
    assert report['activationGate']['initialRuntimeObservation'] == 'unavailable'
    assert report['activationGate']['blocked'] is True
    assert report['activationGate']['blockerCounts']['runtime'] == 1
    assert 'SECRET_OBSERVER' not in json.dumps(report) and '/private/path' not in json.dumps(report)
    assert manager.busy()  # Diagnostics did not weaken or replace admission.
    assert any(row.get('reasonCode') == 'runtime-observer-unavailable' for row in manager.blockers())
    service.runtime.has_pending_operations = lambda: False
    await service.close()


@pytest.mark.parametrize('other_pending', [None, 'pendingRelease', 'pendingRollback', 'pendingSmartTools'])
async def test_historical_operations_never_report_current_update_activity(
        prepared, native_dependency, monkeypatch, other_pending):
    import copy
    app, manager = prepared, prepared.update_manager
    sid = await legacy_ended(app)
    saved = journal_bytes(app)
    state = app.state['updates']
    state.pop('pendingApp')
    state.update(phase='installed')
    if other_pending:
        state[other_pending] = ([{'name': 'fixture-tool'}] if other_pending == 'pendingSmartTools'
                                else {'generation': 'd' * 32})
    monkeypatch.setattr(update_report, 'runtime_report', lambda home: {})
    manager._derive_state()
    before = copy.deepcopy(state)
    report = await update_report.collect(manager)
    assert state == before
    assert report['activationGate']['blocked'] is False
    assert report['activationGate']['blockerCounts'] == {}

    async with app.lock:
        manager._derive_state()
    before = copy.deepcopy(state)
    report = await update_report.collect(manager)
    assert state == before
    assert report['activationGate']['blocked'] is False
    assert report['activationGate']['blockerCounts'] == {}
    assert state['blockers'] == []
    assert report['pending']['pendingApp'] is False and 'pendingApp' not in state
    assert state['forceRestartTarget'] is None and state['safeResumeTarget'] is None
    action = state['updateAction']
    assert action['target'] is None and action['phase'] == 'unavailable'
    assert not any(action[key] for key in ('canApply', 'canWait', 'canSuspend', 'canCancelWait'))
    assert not manager.app_busy() and not manager.busy()
    assert not app.operations.active_session_ids()
    assert app.operations.status(sid, 'p1')['state'] == 'outcome_unknown'
    assert journal_bytes(app) == saved


async def test_bundle_integrity_failure_emits_structured_reason_and_top_summary(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from amplifier_web import consumer_bundles, update_diagnostics
    folder = tmp_path / 'secret-user-path' / 'bundle'
    (folder / 'python/bin').mkdir(parents=True)
    py = folder / 'python/bin/python3.13'
    py.write_bytes(b'py!')
    py.chmod(0o755)
    import hashlib
    (folder / 'bundle.json').write_text(json.dumps({
        'schema_version': 1, 'product': 'amplifier-unified', 'target': 'darwin-aarch64',
        'version': '0.143.4', 'source': 'a' * 40, 'python': 'python/bin/python3.13',
        'files': [{'path': 'python/bin/python3.13', 'size': 3,
                   'sha256': hashlib.sha256(b'py!').hexdigest(), 'mode': 0o755}],
    }))
    (folder / 'extra.txt').write_text('unexpected')
    captured = None
    try:
        consumer_bundles.validate_bundle(folder, target='darwin-aarch64')
    except ValueError as error:
        captured = update_diagnostics.exception_facts(error)
    assert captured is not None
    assert captured['errorType'] == 'ValueError'
    assert captured['reason'] == 'bundle-unlisted-file'
    assert captured['failureLocation'].startswith('amplifier_web.consumer_bundles:')
    assert 'secret-user-path' not in json.dumps(captured)

    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': '3' * 40, 'at': 100.0,
        'kind': 'application', 'phase': 'target-discovery', 'status': 'failed',
        **captured,
    }
    state = {
        'phase': 'error', 'sequence': {'stage': 'application'},
        'application': {'status': 'update', 'latest': 'v0.143.8'},
        'items': [], 'diagnostics': {'events': [failure], 'lastFailure': failure},
    }
    manager = SimpleNamespace(
        home=tmp_path, lock=asyncio.Lock(), requires_idle=lambda _s: False,
        service=SimpleNamespace(state={'updates': state}), _active_update_evidence={},
    )
    monkeypatch.setattr(update_report, 'runtime_report', lambda _home: {})
    report = await update_report.collect(manager)
    keys = list(report.keys())
    assert keys.index('summary') < keys.index('events')
    assert report['summary']['phase'] == 'target-discovery'
    assert report['summary']['reason'] == 'bundle-unlisted-file'
    assert report['summary']['targetVersion'] == '0.143.8'
    assert report['summary']['failureLocation'] == captured['failureLocation']
    assert 'Repair installation' in report['summary']['guidance']
    assert report['lastFailure']['reason'] == 'bundle-unlisted-file'
    assert report['lastFailure']['failureLocation'] == captured['failureLocation']
    assert 'secret-user-path' not in json.dumps(report)


def test_packaged_runtime_retires_stale_active_json_and_skips_legacy_report(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from amplifier_web import consumer_updates, execution_suspension, generation_leases, update_retention, updates

    active = tmp_path / 'updates' / 'active.json'
    active.parent.mkdir(parents=True)
    generation = 'a' * 32
    active.write_text(json.dumps({'current': generation, 'previous': None}))
    packaged = SimpleNamespace(manifest={'version': '0.143.26', 'target': 'darwin-aarch64'})

    # Non-packaged runtime leaves active.json intact.
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda _home: None)
    assert updates.retire_legacy_active_release(tmp_path) is False
    assert active.exists()

    # Packaged runtime reports packaged mode instead of stale legacy active.json.
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda _home: packaged)
    report = update_report.runtime_report(tmp_path)
    assert report['mode'] == 'packaged-runtime'
    assert report['version'] == '0.143.26'
    assert report['target'] == 'darwin-aarch64'
    assert report['generations'] == {'current': None, 'previous': None}
    assert report['sourceChangeCount'] == 0

    # Packaged runtime does not protect stale active.json in retention when unreferenced.
    manager = SimpleNamespace(
        home=tmp_path, directory=tmp_path / 'updates',
        service=SimpleNamespace(state={'updates': {}}),
    )
    assert generation not in update_retention.protected_generations(manager)

    # Active worker lease or suspended execution retains active.json.
    monkeypatch.setattr(generation_leases, 'references', lambda _home: {generation})
    assert updates.retire_legacy_active_release(tmp_path) is False
    assert active.exists()
    monkeypatch.setattr(generation_leases, 'references', lambda _home: set())
    monkeypatch.setattr(execution_suspension, 'generation_references', lambda _home: {generation})
    assert updates.retire_legacy_active_release(tmp_path) is False
    assert active.exists()

    # Once no legacy workers or suspensions remain, active.json is retired.
    monkeypatch.setattr(execution_suspension, 'generation_references', lambda _home: set())
    assert updates.retire_legacy_active_release(tmp_path) is True
    assert not active.exists()
    assert updates.retire_legacy_active_release(tmp_path) is False
