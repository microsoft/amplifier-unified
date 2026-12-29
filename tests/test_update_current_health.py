"""Current installation evidence is distinct from immutable attempt history."""
import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import update_health as health
from amplifier_web.attention import snapshot
from amplifier_web.update_diagnostics import UpdateDiagnostics
from test_updates import app, prepare, repo  # noqa: F401 -- existing real manager fixture
from test_windows_launcher_follow import rig  # noqa: F401 -- stand-ins for the Windows parts of a launcher refresh

CAPTURE = Path(__file__).parent / 'fixtures/update-current-health-captured060.json'


def captured():
    value = json.loads(CAPTURE.read_text())
    observed = value['observedState']
    get = lambda path: observed[path]['value']
    state = {'phase': 'checked', 'error': None, 'available': 0,
             'release': value['active']['current'], 'sequence': get('/updates/sequence'),
             'applicationResult': get('/updates/applicationResult'),
             'diagnostics': {'events': [], 'activeFailures': get('/updates/diagnostics/activeFailures'),
                             'completedBatches': list(get('/updates/diagnostics/completedBatches').values())},
             'application': {'current': '0.60.0', 'runningRevision': get('/updates/applicationResult')['revision'], 'status': 'current'},
             'items': []}
    return value, state


def acknowledged_app_with_old_component_history():
    """App restart after newer component failures; selected activation history is absent."""
    app_attempt, revision = '5' * 32, '2' * 40
    phases = ['ecosystem-source-policy', 'ecosystem-source-preflight', 'ecosystem-prepare',
              'ecosystem-runtime-lock', 'ecosystem-validation', 'ecosystem-source-preflight']
    packages = [None, 'amplifier-module-context-managed', 'amplifier-module-hook-computer-use',
                None, 'amplifier-module-tool-image', 'amplifier-bundle-context-intelligence']
    rows = [{'id': f'{i + 10:032x}', 'attemptId': f'{i + 20:032x}', 'kind': 'ecosystem',
             'status': 'failed', 'phase': phase, 'at': 1794230000 + i * 1000,
             **({'package': packages[i]} if packages[i] else {})} for i, phase in enumerate(phases)]
    rows[3]['at'] = 1794483000  # After component qualification, before the app restart.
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


@pytest.mark.parametrize('case', ['old', 'newer', 'activation', 'invalid-ack', 'graph', 'config', 'later-installation'])
def test_app_success_and_selected_component_attention_are_distinct(case):
    state, proof = acknowledged_app_with_old_component_history()
    selected = state['diagnostics']['activeFailures']['3']['latest']
    if case == 'newer':
        selected['at'] = 1794822000
    elif case == 'activation':
        selected['phase'] = 'ecosystem-activation'
    elif case == 'invalid-ack':
        state['applicationResult']['attemptId'] = '7' * 32
    elif case == 'graph':
        proof = {}
    elif case == 'config':
        proof['configurationChanged'] = True
    elif case == 'later-installation':
        state['application'].update(current='0.100.3', runningRevision='3' * 40)
    before = copy.deepcopy(state)
    result = health.current(state, proof)
    assert result['status'] == ('unverified' if case == 'graph' else 'unchecked')
    assert result['actionRequired'] is (case == 'graph')
    assert 'selectedFailure' not in result
    if proof:
        assert result['proofLimitation']['activationUnknown'] is True
    assert state == before


def test_activation_retention_limit_alone_is_neutral_and_not_reinstallation():
    state, proof = acknowledged_app_with_old_component_history()
    state['diagnostics']['activeFailures'] = {}
    result = health.current(state, proof)
    assert result['status'] == 'unchecked' and not result['actionRequired']
    assert result['title'] == 'Application is up to date'
    assert result['proofLimitation'] == {'activationUnknown': True}
    assert 'No reinstall is requested' in result['detail']
    assert 'selectedFailure' not in result


@pytest.mark.parametrize('stage', ['application', 'included', 'other'])
@pytest.mark.parametrize('available', [0, 1])
def test_queued_update_continuation_is_progress_not_another_install_offer(stage, available):
    state, proof = acknowledged_app_with_old_component_history()
    state.update(phase='installed', available=available,
                 sequence={'stage': stage, 'nextStage': stage, 'install': True})
    before = copy.deepcopy(state)
    result = health.current(state, proof)
    assert result['status'] == 'working'
    assert result['title'] == 'Finishing your update'
    assert result['action'] is None and not result['actionRequired']
    assert state == before


def test_queued_continuation_never_hides_a_current_failure():
    state, proof = acknowledged_app_with_old_component_history()
    state.update(phase='error', error='The current update could not finish.',
                 sequence={'stage': 'included', 'nextStage': 'other', 'install': True})
    result = health.current(state, proof)
    assert result['status'] == 'action-required'
    assert result['title'] == 'Update could not finish'
    assert result['actionRequired']


@pytest.mark.parametrize('other_work', [None, 'conversation', 'runner', 'failed-tool'])
def test_staged_per_worker_components_continue_without_an_idle_wait(other_work):
    state, proof = acknowledged_app_with_old_component_history()
    state.update(phase='staged', pendingRelease='b' * 32,
                 plan={'activation': 'per-worker'})
    if other_work == 'conversation':
        state['blockers'] = [{'kind': 'conversation', 'label': 'Earlier conversation work'}]
    elif other_work == 'runner':
        state['pendingSmartTools'] = [{'runnerSource': True}]
    elif other_work == 'failed-tool':
        state['pendingSmartTools'] = [{'failure': {'status': 'failed'}}]
    before = copy.deepcopy(state)
    result = health.current(state, proof)
    assert result['status'] == 'working'
    assert result['title'] == 'Finishing your update'
    assert result['detail'] == 'You can keep working while Amplifier finishes the update.'
    assert not result['actionRequired'] and result['action'] is None
    assert state == before


@pytest.mark.parametrize('boundary,status', [
    ('app', 'waiting'), ('tool', 'waiting'), ('error', 'action-required'),
    ('replacement', 'unverified'), ('restart', 'waiting'),
    ('no-plan', 'waiting'), ('idle-plan', 'waiting'),
])
def test_per_worker_progress_preserves_other_current_boundaries(boundary, status):
    state, proof = acknowledged_app_with_old_component_history()
    state.update(phase='staged', pendingRelease='b' * 32,
                 plan={'activation': 'per-worker'})
    if boundary == 'app':
        state['pendingApp'] = {'revision': 'c' * 40}
    elif boundary == 'tool':
        state['pendingSmartTools'] = [{'id': 'unfinished-tool'}]
    elif boundary == 'error':
        state.update(phase='error', error='Current activation failed.')
    elif boundary == 'replacement':
        state['pendingReplacement'] = {'attemptId': 'd' * 32}
    elif boundary == 'restart':
        state['pendingRestart'] = {'requestStatus': 'uncertain'}
    elif boundary == 'no-plan':
        state['plan'] = None
    elif boundary == 'idle-plan':
        state['plan'] = {'activation': 'idle'}
    before = copy.deepcopy(state)
    result = health.current(state, proof)
    assert result['status'] == status
    assert result['title'] != 'Finishing your update'
    assert state == before


@pytest.mark.parametrize('boundary', ['unavailable', 'failed-operation', 'pending-replacement',
                                     'app-update', 'tool-update', 'no-installed-proof'])
def test_prebuilt_unavailable_preserves_failure_and_independent_update_priority(boundary):
    from amplifier_web.consumer_runtime import PREBUILT_UNAVAILABLE
    state, proof = acknowledged_app_with_old_component_history()
    proof.pop('activationUnknown')
    if boundary == 'failed-operation':
        state.update(phase='error', error='A current failure.')
        state['diagnostics']['lastFailure'] = state['diagnostics']['activeFailures']['3']['latest']
    state['items'] = [{'id': 'custom', 'kind': 'bundle / module', 'status': 'unavailable',
                       'current': 'old-qualified', 'eligible': False,
                       'prebuiltUnavailable': True, 'detail': PREBUILT_UNAVAILABLE}]
    if boundary == 'pending-replacement':
        state['pendingReplacement'] = {'unconfirmed': True}
    elif boundary == 'app-update':
        state.update(available=1, appAvailable=True)
        state['application']['status'] = 'update'
    elif boundary == 'tool-update':
        state['available'] = 1
        state['items'].append({'id': 'tool', 'kind': 'smart tool', 'status': 'update'})
    elif boundary == 'no-installed-proof':
        proof = {}
    before = copy.deepcopy(state)
    result = health.current(state, proof)
    if boundary == 'unavailable':
        assert result['status'] == 'unchecked'
        assert result['title'] == 'Application is up to date'
        assert result['detail'] == ('Your configured components are kept. '
                                    'No packaged component update is available for this setup.')
        assert not result['actionRequired'] and result['action'] is None
        assert settings_entry({'updates': {**state, 'currentStatus': result}}) == (0, 0, [])
    elif boundary == 'failed-operation':
        assert result.get('selectedFailure') and result['title'] != 'Component update unavailable'
    elif boundary == 'pending-replacement':
        assert result['status'] == 'unverified' and result['action'] == 'diagnostics'
    elif boundary == 'no-installed-proof':
        assert result['status'] == 'unverified' and result['actionRequired']
        assert result['title'] == 'Component verification is incomplete'
    else:
        assert result['status'] == 'available' and result['action'] == 'install'
    assert state == before


@pytest.mark.parametrize('limitation', ['activationUnknown', 'configurationChanged'])
def test_unavailable_package_keeps_current_installation_limits_without_attention(limitation):
    state, proof = acknowledged_app_with_old_component_history()
    proof.pop('activationUnknown')
    proof[limitation] = True
    expected = health.current(state, proof)
    state['items'] = [{'id': 'configured-behavior', 'kind': 'bundle / module',
                       'status': 'unavailable', 'eligible': False, 'prebuiltUnavailable': True}]
    before = copy.deepcopy(state)
    result = health.current(state, proof)
    assert result == expected
    assert result['proofLimitation'] == {limitation: True}
    assert settings_entry({'updates': {**state, 'currentStatus': result}}) == (0, 0, [])
    assert state == before




@pytest.mark.parametrize('failed_phase', [
    'stage', 'host-components', 'host-dependency-extras', 'host-components-record',
    'target-discovery', 'restart-capability', 'activation-validation', 'replacement-artifact',
    'bootstrap-artifact-compatibility',
    'candidate-artifact', 'candidate-install', 'candidate-probe', 'candidate-version',
    'candidate-components', 'candidate-dependencies', 'candidate-worker-start',
    'candidate-components-record', 'candidate-record', 'candidate-components-recheck',
])
@pytest.mark.parametrize('failed_revision', ['a' * 40, 'b' * 40])
def test_obsolete_candidate_failure_does_not_require_an_old_drain_or_restart_receipt(failed_phase, failed_revision):
    # An external install leaves the old updater's applicationResult and failed
    # preparations, including a failure to prepare the app now installed.
    # The current app check and selected component proof describe today's state.
    failure = {'id': '1' * 32, 'attemptId': '2' * 32, 'revision': failed_revision,
               'kind': 'application', 'phase': failed_phase, 'status': 'failed',
               'errorType': 'CommandFailure', 'at': 10, 'applicationExtras': []}
    state = {'phase': 'checked', 'error': None, 'available': 0, 'items': [],
             'sequence': {'stage': 'complete', 'install': False},
             'application': {'status': 'current', 'current': '0.140.2',
                             'revision': 'b' * 40, 'runningRevision': 'b' * 40},
             'applicationResult': {'phase': 'restart-ack', 'attemptId': '3' * 32,
                                   'revision': 'c' * 40, 'version': '0.140.0'},
             'diagnostics': {'lastFailure': failure, 'activeFailures': {'old': {'latest': failure}}}}
    evidence = {'generation': '4' * 32, 'startedAt': 20, 'verifiedAt': 21, 'packages': set()}
    for drain in (None, {'phase': 'released', 'result': 'withdrawn', 'attemptId': '5' * 32}):
        if drain is not None:
            state['drain'] = drain
        before = copy.deepcopy(state)
        value = health.current(state, evidence)
        assert value['status'] == 'current' and not value['actionRequired']
        assert 'selectedFailure' not in value
        assert not any(item['id'] == 'updates:current' for item in snapshot({
            'updates': {**state, 'currentStatus': value}})['items'])
        assert state == before


@pytest.mark.parametrize('case', [
    'missing-failed-revision', 'unchecked', 'failed-check', 'different-check',
    'missing-check-revision', 'error', 'interrupted-state', 'interrupted-candidate',
    'replacement-install', 'replacement-probe', 'restart-request', 'service-restart-request',
    'background-update', 'unknown-phase', 'component', 'pending-replacement',
    'pending-restart', 'pending-app', 'working', 'missing-components',
])
@pytest.mark.parametrize('failed_revision', ['a' * 40, 'b' * 40])
def test_candidate_history_does_not_hide_an_unresolved_or_uncertain_outcome(case, failed_revision):
    failure = {'id': '1' * 32, 'attemptId': '2' * 32, 'revision': failed_revision,
               'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed', 'at': 10,
               'applicationExtras': []}
    state = {'phase': 'checked', 'error': None, 'available': 0, 'items': [],
             'sequence': {'stage': 'complete'},
             'application': {'status': 'current', 'revision': 'b' * 40, 'runningRevision': 'b' * 40},
             'diagnostics': {'lastFailure': failure, 'activeFailures': {'old': {'latest': failure}}}}
    evidence = {'generation': '3' * 32, 'verifiedAt': 21, 'packages': set()}
    if case == 'missing-failed-revision':failure.pop('revision')
    elif case == 'unchecked':state['application']['status'] = 'not_checked'
    elif case == 'failed-check':state['application']['status'] = 'check_failed'
    elif case == 'different-check':state['application']['revision'] = 'c' * 40
    elif case == 'missing-check-revision':state['application'].pop('revision')
    elif case == 'error':state['error'] = 'Current operation failed.'
    elif case == 'interrupted-state':state['phase'] = 'interrupted'
    elif case == 'interrupted-candidate':failure['status'] = 'interrupted'
    elif case == 'component':failure['kind'] = 'ecosystem'
    elif case == 'pending-replacement':state['pendingReplacement'] = {'unconfirmed': True}
    elif case == 'pending-restart':state['pendingRestart'] = {'requestStatus': 'rejected'}
    elif case == 'pending-app':state['pendingApp'] = {'revision': 'c' * 40}
    elif case == 'working':state['phase'] = 'validating'
    elif case == 'missing-components':evidence = {}
    else:failure['phase'] = case
    before = copy.deepcopy(state)
    value = health.current(state, evidence)
    if case in {'pending-replacement', 'missing-components'}:
        assert value['status'] == 'unverified'
    elif case == 'pending-app':
        assert value['status'] == 'waiting'
    elif case == 'working':
        assert value['status'] == 'working'
    elif case in {'error', 'interrupted-state', 'failed-check', 'pending-restart'}:
        assert value['actionRequired']
    elif case == 'unchecked':
        assert value['status'] == 'unchecked'
    else:
        assert value['status'] == 'current' and 'selectedFailure' not in value
    assert state == before


@pytest.mark.parametrize('extras', [None, ['decisions-openai'], 'unknown'])
def test_current_app_revision_does_not_prove_failed_optional_features(extras):
    failure = {'id': '1' * 32, 'attemptId': '2' * 32, 'revision': 'b' * 40,
               'kind': 'application', 'phase': 'candidate-dependencies', 'status': 'failed', 'at': 10}
    if extras is not None:
        failure['applicationExtras'] = extras
    state = {'phase': 'error', 'error': 'The requested feature was not installed.', 'available': 0, 'items': [],
             'sequence': {'stage': 'complete'},
             'application': {'status': 'current', 'revision': 'b' * 40, 'runningRevision': 'b' * 40},
             'diagnostics': {'lastFailure': failure, 'activeFailures': {'old': {'latest': failure}}}}
    evidence = {'generation': '3' * 32, 'verifiedAt': 21, 'packages': set()}
    before = copy.deepcopy(state)
    value = health.current(state, evidence)
    assert value['actionRequired'] and value['failureAttemptId'] == failure['attemptId']
    assert state == before


def mounted_fixture(tmp_path, monkeypatch):
    value, state = captured()
    manager = SimpleNamespace(home=tmp_path, directory=tmp_path/'updates', closed=False,
        service=SimpleNamespace(closed=False, state={'updates': state, 'configurationRevision': 1}, _save_changes=lambda **kw: None))
    manager.directory.mkdir()
    (manager.directory/'active.json').write_text(json.dumps(value['active']))
    generation = value['active']['current'];source = value['generations'][generation]
    stage = manager.directory/'releases'/generation;stage.mkdir(parents=True)
    for name in ('plan.json','validated.json','profiles-qualified.json','runtime-installed.json'):
        (stage/name).write_text(json.dumps(source[name]))
    project = tmp_path/'runtime';project.mkdir();(project/'uv.lock').write_text('exact graph')
    (stage/'runtime.lock').write_text('exact graph')
    from amplifier_web import runtime_environment, runtime_qualification, runtime_profiles
    monkeypatch.setattr(runtime_environment, 'project_path', lambda *a: project)
    # Sanitized reference has names/versions, not host-private paths. The actual
    # recorded-graph comparator is exercised against the same synthetic graph.
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda p: source['runtime-installed.json'])
    monkeypatch.setattr(health, 'configuration', lambda m: ('fixture', SimpleNamespace(settings={})))
    monkeypatch.setattr(runtime_profiles, 'configuration_key', lambda *a: source['profiles-qualified.json']['configuration'])
    manager.diagnostics=UpdateDiagnostics(manager)
    return manager, stage, project, source


def test_a_generation_record_removed_during_verification_cannot_skip_the_package_comparison(tmp_path, monkeypatch):
    from amplifier_web import runtime_qualification
    manager, stage, project, source = mounted_fixture(tmp_path, monkeypatch)
    assert health.active_evidence(manager)
    changed = copy.deepcopy(source['runtime-installed.json'])
    changed[0]['version'] = '0.0.0+changed'
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda p: changed)
    assert health.active_evidence(manager) == {}  # Control: a changed package gives no proof.
    real = runtime_qualification.verify_recorded

    def verify(project, receipt, **options):
        (Path(receipt) / 'runtime-installed.json').unlink()  # Gone after the proof read it.
        return real(project, receipt, **options)
    monkeypatch.setattr(runtime_qualification, 'verify_recorded', verify)
    assert health.active_evidence(manager) == {}


def test_captured060_current_graph_removes_old_health_cards_not_history(tmp_path, monkeypatch):
    manager,stage,project,source=mounted_fixture(tmp_path,monkeypatch)
    original=copy.deepcopy(manager.diagnostics.state)
    evidence=health.active_evidence(manager)
    assert evidence and 'amplifier-foundation' in evidence['packages']
    manager._active_update_evidence=evidence
    health.publish(manager)
    status=manager.service.state['updates']['currentStatus']
    assert status['status']=='current' and not status['actionRequired']
    assert snapshot(manager.service.state)['pages'].get('updates',0)==0
    assert manager.diagnostics.state==original  # No resolve/delete/dismissal.
    manager.diagnostics=UpdateDiagnostics(manager)
    assert manager.diagnostics.state==original
    assert health.current(manager.service.state['updates'],health.active_evidence(manager))['status']=='current'


@pytest.mark.parametrize('case',['newer','missing-package','unrelated-domain','unknown-activation','config','graph','lock','partial','staged','app-unverified','rollback'])
def test_current_unknown_or_new_problem_is_not_hidden_by_old_success(tmp_path,monkeypatch,case):
    m,stage,project,source=mounted_fixture(tmp_path,monkeypatch);u=m.service.state['updates']
    if case=='newer':next(iter(u['diagnostics']['activeFailures'].values()))['latest']['at']=10**11
    elif case=='missing-package':source['runtime-installed.json'].pop()  # The recorded package is actually absent.
    elif case=='unrelated-domain':next(iter(u['diagnostics']['activeFailures'].values()))['latest']['kind']='application'
    elif case=='unknown-activation':u['diagnostics']['completedBatches']=[]
    elif case=='config':(stage/'profiles-qualified.json').write_text(json.dumps({'profiles':['work'],'configuration':'different'}))
    elif case=='graph':source['runtime-installed.json'][0]['version']='changed'
    elif case=='lock':(project/'uv.lock').write_text('changed')
    elif case=='partial':u['sequence']={'stage':'included'}
    elif case=='staged':u.update(phase='staged',pendingRelease='b'*32)
    elif case=='app-unverified':u['pendingReplacement']={'unqualified':True}
    elif case=='rollback':u['pendingRollback']='c'*32;u['phase']='error';u['error']='Rollback not confirmed'
    status=health.current(u,health.active_evidence(m))
    if case in {'newer', 'unrelated-domain'}:
        assert status['status']=='current' and not status['actionRequired']
    else:
        assert status['status']!='current'
        if case not in {'partial','staged','unknown-activation'}:assert status['actionRequired']


def test_render_projection_does_no_filesystem_work_and_config_revision_invalidates(tmp_path,monkeypatch):
    m,_,_,_=mounted_fixture(tmp_path,monkeypatch);m._active_update_evidence=health.active_evidence(m)
    m._update_health_configuration_revision=1
    monkeypatch.setattr(Path,'read_bytes',lambda *a:pytest.fail('render read'))
    monkeypatch.setattr(Path,'read_text',lambda *a:pytest.fail('render read'))
    for _ in range(100):health.publish(m)
    assert m.service.state['updates']['currentStatus']['status']=='current'
    m.service.state['configurationRevision']=2;health.publish(m)
    assert not m.service.state['updates']['currentStatus']['actionRequired']
    assert m.service.state['updates']['currentStatus']['title']=='Checking current configuration'


@pytest.mark.parametrize('blocker', [
    {'kind': 'checkout-handoff'},
    {'kind': 'configuration', 'reasonCode': 'management-tasks-unavailable'},
    {'kind': 'configuration', 'reasonCode': 'management-lock-unavailable'},
    {'kind': 'runtime', 'reasonCode': 'runtime-observer-unavailable'},
])
def test_unverified_activity_is_attention_not_an_endless_progress_wait(blocker):
    state = {'phase': 'app-staged', 'pendingApp': {'revision': 'a' * 40}, 'blockers': [blocker]}
    before = copy.deepcopy(state)
    projected = health.current(state)
    assert projected == {
        'status': 'action-required', 'actionRequired': True, 'title': 'Update needs attention',
        'detail': 'Automatic restart is paused because Amplifier cannot confirm earlier work has finished. The current app is kept.',
        'action': 'diagnostics', 'component': None}
    assert state == before
    state['blockers'] = [{'kind': 'configuration', 'reasonCode': 'configuration-task-pending'}]
    assert health.current(state)['status'] == 'waiting'
    state['blockers'] = []
    assert not health.current(state)['actionRequired']


def test_retry_witness_preserves_manual_and_unknown_boundaries():
    batch={};failure={'reason':'runtime-source-constraint','status':'failed'}
    health.record_retry(batch,'A',failure)
    assert health.retry_decision(batch,'A')=='changed-inputs'
    assert health.retry_decision(batch,'B') is None
    health.record_retry(batch,'A',{'status':'interrupted'})
    assert health.retry_decision(batch,'B')=='inspect'
    health.record_retry(batch,'A',{'status':'failed','errorType':'TimeoutError'})
    assert health.retry_decision(batch,'A')=='changed-inputs'
    assert batch['retry']=={'inputKey':'A','mode':'changed-inputs'}
    legacy={'retry':{'mode':'backoff','inputKey':'A','attempts':100,'retryAt':1}}
    assert health.retry_decision(legacy,'A')=='changed-inputs'
    assert health.retry_decision(legacy,'B') is None


def test_unknown_component_failure_keeps_app_ack_and_history_without_transient_claim():
    failure={'kind':'ecosystem','status':'failed','phase':'ecosystem-runtime-resolve',
             'at':200,'errorType':'CommandFailure','exitCode':1}
    state={'phase':'error','error':'Component preparation failed.',
           'application':{'status':'current','current':'0.80.1','runningRevision':'a'*40},
           'applicationResult':{'phase':'restart-ack','revision':'a'*40,'version':'0.80.1','verifiedAt':100},
           'diagnostics':{'lastFailure':failure,'activeFailures':{'component':{'latest':failure}},
                          'batch':{'kind':'ecosystem','retry':{'mode':'backoff','retryAt':10**12}}}}
    before=copy.deepcopy(state)
    current=health.current(state,{})
    assert current['status']=='action-required'
    assert current['title']=='Update could not finish'
    assert 'transient' not in current['detail'].lower()
    assert state==before


@pytest.mark.parametrize('phase,pending,status', [
    ('validating', {}, 'working'),
    ('staged', {'pendingRelease': 'b'*32}, 'waiting'),
    ('available', {'available': 1}, 'available'),
    ('installed', {}, 'action-required'),
])
def test_failed_application_check_does_not_replace_component_progress(phase, pending, status):
    app = {'id': 'application', 'kind': 'app', 'status': 'check_failed',
           'detail': 'Could not read published-release metadata.',
           'checkStage': 'release_metadata', 'checkReason': 'unavailable'}
    state = {'phase': phase, 'application': app, 'items': [app], 'available': 0,
             'sequence': {'stage': 'complete'}, **pending}
    before = copy.deepcopy(state)
    result = health.current(state, {'packages': ['component'], 'startedAt': 100})
    assert result['status'] == status
    assert state == before
    if status == 'action-required':
        assert result['title'] == 'Application check needs attention'
        assert result['action'] == 'check'
        assert result['component'] == 'Amplifier'
    if status == 'available':
        assert 'independently' in result['detail']


def test_failed_application_check_cannot_mask_component_failure_or_replace_its_retry():
    app = {'id': 'application', 'kind': 'app', 'status': 'check_failed'}
    failure = {'kind': 'ecosystem', 'status': 'failed', 'at': 200,
               'reason': 'runtime-source-constraint', 'package': 'protected-provider'}
    state = {'application': app, 'items': [app], 'phase': 'error',
             'diagnostics': {'lastFailure': failure, 'batch': {'retry': {'mode': 'changed-inputs'}}}}
    before = copy.deepcopy(state)
    result = health.current(state, {'packages': ['protected-provider'], 'startedAt': 100})
    assert result['status'] == 'protected'
    assert result['component'] == 'protected-provider'
    assert state == before


@pytest.mark.parametrize('reason',[None,'disk-full','bundle-load-failed','runtime-source-constraint'])
def test_later_complete_verified_graph_is_current_for_older_preparation_failures(tmp_path,monkeypatch,reason):
    m,_,_,_=mounted_fixture(tmp_path,monkeypatch)
    for group in m.diagnostics.state['activeFailures'].values():
        group['latest'].pop('reason',None)
        if reason:group['latest']['reason']=reason
    before=copy.deepcopy(m.diagnostics.state)
    assert health.current(m.service.state['updates'],health.active_evidence(m))['status']=='current'
    assert m.diagnostics.state==before








@pytest.mark.parametrize('automatic',[True,False])
async def test_interrupted_preparation_cannot_be_replayed_by_manual_intent(tmp_path,monkeypatch,automatic):
    from amplifier_web.updates import UpdateManager
    m,_,_,_=mounted_fixture(tmp_path,monkeypatch)
    m.lock=asyncio.Lock();m.awaiting_restart=lambda:False
    m.diagnostics.state['batch']={'retry':{'mode':'inspect','inputKey':'old'}}
    before=copy.deepcopy(m.diagnostics.state)
    if automatic:
        await UpdateManager.install(m,automatic=True)
    else:
        with pytest.raises(ValueError,match='interrupted'):
            await UpdateManager.install(m)
    assert m.diagnostics.state==before


@pytest.mark.parametrize('case',['local-only','mixed-check-failure','unknown-issue','new-conflict'])
def test_custom_source_is_information_without_hiding_current_conflicts(tmp_path,monkeypatch,case):
    m,_,_,_=mounted_fixture(tmp_path,monkeypatch);u=m.service.state['updates']
    u['items']=[{'id':'custom','label':'Custom module','status':'local_changes','updateTier':'included'}]
    u['sequence']={'stage':'included','included':{'issues':1}}
    if case=='mixed-check-failure':
        u['items'].append({'id':'broken','label':'Unavailable source','status':'check_failed'})
    elif case=='unknown-issue':u['sequence']['included']['issues']=2
    elif case=='new-conflict':
        next(iter(u['diagnostics']['activeFailures'].values()))['latest']['at']=10**11
    m._active_update_evidence=health.active_evidence(m);health.publish(m)
    assert u['currentStatus']['actionRequired']==(case not in {'local-only','new-conflict'})
    if case in {'local-only','new-conflict'}:
        assert u['currentStatus']['status']=='unchecked'
        notices=snapshot(m.service.state)
        assert notices['pages'].get('updates',0)==0
        assert [row['id'] for row in notices['items']]==['source:custom']
        assert notices['items'][0]['informational']


@pytest.mark.parametrize('case',['evicted','legacy-event','legacy-missing','newer','activation-failure','outside-graph','changed-graph'])
def test_history_retention_is_not_activation_authority(tmp_path,monkeypatch,case):
    m,stage,_,source=mounted_fixture(tmp_path,monkeypatch);u=m.service.state['updates']
    batches=u['diagnostics']['completedBatches']
    activation=next(row for row in batches if row.get('revision')==u['release'])
    if case.startswith('legacy'):
        activation.pop('revision')
        if case=='legacy-event':
            u['diagnostics']['events']=[{'revision':u['release'],'phase':'ecosystem-activation',
                'status':'succeeded','at':activation['completedAt'],'attemptId':activation['attemptId']}]
    else:
        # More than the retained eight later batches, none for this generation.
        batches[:]=[{'revision':str(i),'phase':'check','completedAt':activation['completedAt']+i} for i in range(10)]
        batches[:]=batches[-8:]
    failure=next(iter(u['diagnostics']['activeFailures'].values()))['latest']
    if case=='newer':failure['at']=10**11
    elif case=='activation-failure':failure['phase']='ecosystem-activation'
    elif case=='outside-graph':failure['package']='not-in-qualified-graph'
    elif case=='changed-graph':source['runtime-installed.json'][0]['version']='different'
    before=copy.deepcopy(m.diagnostics.state)
    evidence=health.active_evidence(m)
    value=health.current(u,evidence)
    if case=='legacy-event':
        assert value['status']=='current'
    elif case in {'evicted','legacy-missing','activation-failure','outside-graph','newer'}:
        assert value['status']=='unchecked' and not value['actionRequired']
        assert 'activation receipt' in value['detail']
        assert evidence['activationUnknown']
    else:
        assert value['actionRequired'] and value['status']!='current'
    assert m.diagnostics.state==before


async def test_configuration_revalidation_gap_is_neutral_but_failed_proof_is_not(tmp_path,monkeypatch):
    m,stage,_,_=mounted_fixture(tmp_path,monkeypatch)
    m._active_update_evidence=health.active_evidence(m);m._update_health_configuration_revision=1
    m.service.state['configurationRevision']=2
    health.publish(m)
    assert not m.service.state['updates']['currentStatus']['actionRequired']
    (stage/'profiles-qualified.json').write_text('{}')
    await health.refresh(m);health.publish(m)
    assert m.service.state['updates']['currentStatus']['actionRequired']


@pytest.mark.parametrize('race', ['configuration', 'pointer'])
def test_configuration_explanation_rejects_racing_observations(tmp_path, monkeypatch, race):
    from amplifier_web import runtime_profiles, runtime_qualification
    m, _, _, source = mounted_fixture(tmp_path, monkeypatch)
    calls = 0
    def key(*args):
        nonlocal calls
        calls += 1
        return 'changed' if calls == 1 or race == 'pointer' else 'changed-again'
    monkeypatch.setattr(runtime_profiles, 'configuration_key', key)
    if race == 'pointer':
        def graph(project):
            (m.directory / 'active.json').write_text(json.dumps({'current': 'b' * 32}))
            return source['runtime-installed.json']
        monkeypatch.setattr(runtime_qualification, 'installed_graph', graph)
    assert health.active_evidence(m, explain_configuration=True) == {}


@pytest.mark.parametrize('key', [None, {}, [], '', 'different', 'a' * 63, 'G' * 64])
def test_malformed_configuration_receipt_is_not_an_explained_change(tmp_path, monkeypatch, key):
    m, stage, _, _ = mounted_fixture(tmp_path, monkeypatch)
    (stage / 'profiles-qualified.json').write_text(json.dumps({
        'profiles': ['work'], 'configuration': key}))
    before = copy.deepcopy(m.diagnostics.state)
    assert health.active_evidence(m, explain_configuration=True) == {}
    assert m.diagnostics.state == before


@pytest.mark.parametrize('case', ['quiet', 'newer', 'inspection', 'replacement'])
def test_explained_configuration_change_stays_neutral_during_next_revalidation(tmp_path, monkeypatch, case):
    from amplifier_web import runtime_profiles
    m, _, _, source = mounted_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_profiles, 'configuration_key', lambda *args: 'b' * 64)
    m._active_update_evidence = health.active_evidence(m, explain_configuration=True)
    m._update_health_configuration_revision = 1
    assert m._active_update_evidence['configurationChanged']
    u = m.service.state['updates']
    if case == 'newer':
        next(iter(u['diagnostics']['activeFailures'].values()))['latest']['at'] = 10**11
    elif case == 'inspection':
        u['diagnostics']['componentPreparation'] = {'retry': {'mode': 'inspect'}}
    elif case == 'replacement':
        u['pendingReplacement'] = {'unconfirmed': True}
    before = copy.deepcopy(m.diagnostics.state)
    m.service.state['configurationRevision'] = 2
    health.publish(m)
    assert (u['currentStatus']['title'] == 'Checking current configuration') == (case in {'quiet', 'newer'})
    assert u['currentStatus']['actionRequired'] == (case not in {'quiet', 'newer'})
    assert m.diagnostics.state == before


# The installation matches its record, and the key of the settings is not the key
# in the record of the component check. A saved AI connection gives this state.
# Nothing failed, and nothing is required of the person.
NEW_CHECK = ('unchecked', 'The components need a new check for your current settings',
             'The components that Amplifier recorded are installed as recorded. Amplifier has no record that it '
             'checked them with your current AI connections and other settings. A new AI connection is one cause. '
             'The next update check looks for the components that your current settings need. To check now, select '
             'Check for updates.')
# What the state said before, with the unread mark.
ALARM = ('unverified', 'Component verification is incomplete',
         'The active installation still matches its recorded graph, but the current source configuration differs '
         'from its qualification. Current components are kept; earlier attempts remain in history. Check for '
         'updates and review the changed source choices before installing.')
QUALIFY_ROW = {'id': 'runtime:environment', 'kind': 'runtime environment', 'status': 'update', 'eligible': True,
               'label': 'Qualify current component configuration'}
CHECKING_SETTINGS = {'status': 'unchecked', 'title': 'Checking current configuration',
                     'detail': 'Update health will refresh against the changed settings. Existing components remain active.',
                     'actionRequired': False, 'action': None, 'component': None}
LOCAL_SOURCE = {'id': 'custom', 'label': 'Custom source', 'status': 'local_changes', 'updateTier': 'included'}


def settled(**changes):
    """A complete check that found nothing newer, on an app that is current."""
    return {'phase': 'checked', 'error': None, 'available': 0, 'items': [], 'sequence': {'stage': 'complete'},
            'application': {'status': 'current'}, 'diagnostics': {}, **changes}


def generation_proof(**limits):
    """What a health read holds when the selected generation's lock and recorded packages match."""
    return {'generation': 'a' * 32, 'verifiedAt': 20, 'startedAt': 10, 'qualifiedAt': 10, 'configuration': 'b' * 64,
            'attemptId': 'c' * 32, 'packages': {'recorded'}, 'components': {'recorded'}, **limits}


def receipt_gone(**limits):
    """The same, when the bounded history no longer holds the activation of that generation."""
    return {'generation': 'a' * 32, 'activationUnknown': True, 'qualifiedAt': 10, 'configuration': 'b' * 64,
            'packages': {'recorded'}, 'components': {'recorded'}, **limits}


def component_failure(at):
    return {'activeFailures': {'one': {'latest': {
        'id': 'd' * 32, 'attemptId': 'e' * 32, 'kind': 'ecosystem', 'status': 'failed',
        'phase': 'ecosystem-stage', 'package': 'recorded', 'at': at}}}}


def settings_entry(state):
    """What the Settings entry "Updates" counts, and the item that an alarm adds."""
    attention = snapshot(state)
    return (attention['pages'].get('updates', 0), attention['settingsUnread'],
            [item['id'] for item in attention['items'] if item['id'] == 'updates:current'])


@pytest.mark.parametrize('also', ['nothing', 'receipt-gone', 'local-source', 'local-source-no-complete-check',
                                  'covered-failure'])
def test_settings_with_another_key_on_an_installation_that_matches_its_record_are_no_alarm(also):
    state, proof = settled(), generation_proof(configurationChanged=True)
    if also == 'receipt-gone':
        proof = receipt_gone(configurationChanged=True)
    elif also == 'local-source':
        state = settled(items=[dict(LOCAL_SOURCE)])
    elif also == 'local-source-no-complete-check':
        # A listed local source change reaches the same rule without a complete check.
        state = settled(items=[dict(LOCAL_SOURCE)], sequence={})
    elif also == 'covered-failure':
        state = settled(diagnostics=component_failure(at=5))  # Before the activation of this generation.
    before = copy.deepcopy(state)
    value = health.current(state, proof)
    assert (value['status'], value['title'], value['detail']) == NEW_CHECK
    assert value['actionRequired'] is False
    assert value['action'] == 'check' and value['component'] is None
    # The support report still gets the limit of the proof.
    assert value['proofLimitation'] == {'configurationChanged': True,
                                        **({'activationUnknown': True} if also == 'receipt-gone' else {})}
    assert 'selectedFailure' not in value and 'failureKind' not in value
    text = (value['title'] + ' ' + value['detail']).lower()
    assert not any(word in text for word in ('qualif', 'graph', 'source configuration', 'verif', 'incomplete'))
    # The proof says that two keys differ. It does not say that the person changed a setting,
    # so the text does not say it either.
    assert 'chang' not in text
    assert settings_entry({'updates': {**state, 'currentStatus': value}}) == (0, 0, [])
    assert state == before


@pytest.mark.parametrize('neighbour', ['no-proof', 'receipt-gone', 'local-source', 'setup-record', 'settings-equal',
                                       'a-listed-update', 'not-checked', 'later-failure', 'later-failure-no-proof'])
def test_the_states_beside_it_keep_their_text_and_their_mark(neighbour):
    state, proof, expected, mark, action = {
        'no-proof': (settled(), {}, ('unverified', 'Component verification is incomplete',
            'The active component graph or configuration could not be verified. Current components are kept. '
            'Check for updates and inspect diagnostics if this remains.'), True, 'check'),
        'receipt-gone': (settled(), receipt_gone(), ('unchecked', 'Application is up to date',
            'The installed graph matches its recorded qualification. Its older activation receipt is no longer '
            'retained, so full activation verification is unavailable. No reinstall is requested.'), False, None),
        'local-source': (settled(items=[dict(LOCAL_SOURCE)]), generation_proof(), ('unchecked', 'Custom sources kept',
            'Local source changes are kept as configured and are not replaced automatically. Source details remain '
            'available; no repair is required for intentional customization.'), False, None),
        # A new installation never reaches the state: setup's record carries no settings key.
        'setup-record': (settled(), {'setupRecord': True, 'packageCount': 3}, ('current', 'You\u2019re up to date',
            'No newer version of the app or its components was found. The components that setup recorded are '
            'installed as recorded.'), False, None),
        'settings-equal': (settled(), generation_proof(), ('current', 'You\u2019re up to date',
            'The current application and qualified components are ready.'), False, None),
        # A listed update ends the state. (The journey case below takes the row from the real inventory.)
        'a-listed-update': (settled(available=1, items=[dict(QUALIFY_ROW)]),
                            generation_proof(configurationChanged=True),
            ('available', 'Updates available',
             'The app and eligible components can update while preserving configured pins and local sources.'),
            False, 'install'),
        'not-checked': (settled(sequence={}), generation_proof(configurationChanged=True), ('unchecked',
            'Check for updates', 'The full desired component state has not been checked.'), False, 'check'),
        # A component failure after the activation is not covered by the proof, with changed settings or without.
        'later-failure': (settled(phase='error', diagnostics=component_failure(at=30)), generation_proof(configurationChanged=True),
            ('action-required', 'Update could not finish', 'The update did not finish. Your current installation is kept. Check for updates to try again.'), True, 'diagnostics'),
        'later-failure-no-proof': (settled(phase='error', diagnostics=component_failure(at=30)), {},
            ('action-required', 'Update could not finish', 'The update did not finish. Your current installation is kept. Check for updates to try again.'), True, 'diagnostics'),
    }[neighbour]
    value = health.current(state, proof)
    assert (value['status'], value['title'], value['detail']) == expected
    assert (value['actionRequired'], value['action']) == (mark, action)
    count, unread, item = settings_entry({'updates': {**state, 'currentStatus': value}})
    assert item == (['updates:current'] if mark else [])
    # A local source is information and counts nothing. With automatic installation
    # (the default) the row of a listed update is progress and counts nothing either.
    assert (count, unread) == ((1, 1) if mark else (0, 0))
    if neighbour == 'a-listed-update':
        # With "Keep Amplifier up to date" off, that row is an unread item of its own. Not changed.
        off = snapshot({'updates': {**state, 'currentStatus': value},
                        'settings': {'updates': {'autoInstall': False}}})
        assert [row['id'] for row in off['items']] == ['source:runtime:environment']
        assert (off['pages']['updates'], off['settingsUnread']) == (1, 1)


def test_earlier_component_history_does_not_override_current_settings_limitation():
    state, proof = acknowledged_app_with_old_component_history()
    value = health.current(state, {**proof, 'configurationChanged': True})
    assert (value['status'], value['title'], value['detail']) == NEW_CHECK
    assert not value['actionRequired'] and 'selectedFailure' not in value


async def test_a_key_that_only_the_app_computes_differently_gives_the_same_text(tmp_path, monkeypatch):
    """The settings file is the same. The key function gives another value, as a new app version can.

    Health cannot tell this from a saved connection, so its text must be true for both.
    """
    from amplifier_web import runtime_profiles
    m, stage, _, source = mounted_fixture(tmp_path, monkeypatch)
    u = m.service.state['updates']
    await health.refresh(m)
    health.publish(m)
    assert (u['currentStatus']['status'], u['currentStatus']['title']) == ('current', 'You\u2019re up to date')
    recorded = source['profiles-qualified.json']['configuration']
    monkeypatch.setattr(runtime_profiles, 'configuration_key', lambda *a: recorded[::-1])
    assert recorded[::-1] != recorded
    await health.refresh(m)
    health.publish(m)
    status = u['currentStatus']
    assert (status['status'], status['title'], status['detail']) == NEW_CHECK
    assert 'chang' not in (status['title'] + ' ' + status['detail']).lower()
    assert settings_entry(m.service.state) == (0, 0, [])


def this_state(rig, phase, *, alarm=False):
    """The real `current()` value of this state, then the real launcher step over it."""
    from amplifier_web import windows_launcher_follow as follow
    value = health.current(settled(), generation_proof(configurationChanged=True))
    if alarm:
        # The value that the state had: its status, its title, its text, and the mark.
        value = {**value, 'status': ALARM[0], 'title': ALARM[1], 'detail': ALARM[2], 'actionRequired': True}
    m = rig.m
    m._launcher_follow.phase = phase
    m.state['launcherRefresh'] = {**(m.state.get('launcherRefresh') or {}), 'phase': phase,
                                  'launcher': {'version': '1.0.0'}, 'app': follow._target(rig.target)}
    m.state['currentStatus'] = copy.deepcopy(value)
    follow.project(m)
    return value, m.state['currentStatus'], m._launcher_follow.button_generation


@pytest.mark.parametrize('automatic', [True, False])
@pytest.mark.parametrize('phase', [None, 'waiting', 'ready', 'failed', 'failed-unchanged', 'done'])
def test_the_launcher_step_reads_this_state_as_a_quiet_state(rig, phase, automatic):  # noqa: F811
    """On Windows the launcher's text shows over a quiet health state, and in three phases its button.

    The six phases that the launcher step has with no open request. The real `current()` and the real
    `windows_launcher_follow.project`. With the alarm status that this state had, the step only added one
    sentence to the alarm text in four phases, and kept no generation for the button.
    """
    from amplifier_web import windows_launcher_follow as follow
    from test_windows_launcher_follow import TEXTS
    rig.m.service.state['settings']['updates']['autoInstall'] = automatic
    value, row, button = this_state(rig, phase)
    assert (value['status'], value['title']) == NEW_CHECK[:2]
    if phase in {None, 'done'}:
        # No launcher text for this state: its own text, with nothing added.
        assert row == value and button is None
    else:
        status, title, detail, action = TEXTS[phase]
        if phase in {'failed', 'failed-unchanged'}:
            detail += (' Amplifier tries again after the next app update. To try now, select Update Amplifier.'
                       if automatic else ' To try again, select Update Amplifier.')
        assert row == {'status': status, 'title': title, 'detail': detail, 'action': action,
                       'actionRequired': False, 'component': None}
        # A click on that button asks for a launcher refresh of this app generation.
        assert button == (rig.target['generation'] if phase in {'ready', 'failed', 'failed-unchanged'} else None)
    assert settings_entry(rig.m.service.state) == (0, 0, [])
    follow.project(rig.m)
    assert rig.m.state['currentStatus'] == row
    # What the step did with the alarm value: the alarm stays, with one sentence more and no button.
    value, row, button = this_state(rig, phase, alarm=True)
    suffix = {'waiting': ' The program that starts Amplifier still has version 1.0.0.',
              'ready': ' The program that starts Amplifier still has version 1.0.0.',
              'failed': ' The program that starts Amplifier still has version 1.0.0. Its update did not finish.',
              'failed-unchanged': ' The program that starts Amplifier still has version 1.0.0. Its update did not finish.',
              }.get(phase, '')
    assert row == {**value, 'detail': value['detail'] + suffix} and button is None


@pytest.mark.parametrize('phase', ['waiting', 'restarting', 'finishing', 'repairing', 'needs-repair'])
def test_an_open_launcher_request_shows_its_text_over_this_state_as_it_did(rig, phase):  # noqa: F811
    """A control: it passes with and without the change.

    Four of these phases exist only while a launcher request is open. With an open request the launcher's
    text shows over every health value, so the status word of this state changes nothing there.
    """
    from test_windows_launcher_follow import TEXTS, request
    status, title, detail, action = TEXTS[phase]
    expected = {'status': status, 'title': title, 'detail': detail, 'action': action,
                'actionRequired': phase == 'needs-repair', 'component': None}
    for alarm in (False, True):
        request(rig)
        _, row, button = this_state(rig, phase, alarm=alarm)
        assert row == expected and button is None


@pytest.mark.parametrize('setting', ['off', 'on-after-a-refusal'])
async def test_the_button_over_this_state_asks_for_a_launcher_refresh(rig, setting):  # noqa: F811
    """The one decision that the status word moves: a click on the launcher's button in this state.

    Real: the launcher step's own pass (`consider`), `project`, `request_by_button`. The Windows parts of a
    refresh are the stand-ins of `test_windows_launcher_follow.rig`.
    """
    from amplifier_web import windows_launcher_follow as follow
    m = rig.m
    if setting == 'off':
        m.service.state['settings']['updates']['autoInstall'] = False
    else:
        m.state['launcherRefresh'] = {'attempt': {'generation': rig.target['generation'], 'result': 'refused'}}
    await follow.consider(m)
    phase = m.state['launcherRefresh']['phase']
    assert phase == ('ready' if setting == 'off' else 'failed-unchanged')
    assert 'request' not in rig.records
    # With the alarm value that this state had, the button is not the launcher's: a click asks for nothing.
    _, row, button = this_state(rig, phase, alarm=True)
    assert (row['status'], row['title'], row['action'], button) == (*ALARM[:2], 'check', None)
    assert not await follow.request_by_button(m)
    await follow.consider(m)
    assert 'request' not in rig.records
    # With this state's value the launcher's row and its button show, and a click opens one request.
    _, row, button = this_state(rig, phase)
    assert (row['status'], row['action'], button) == ('available', 'install', rig.target['generation'])
    assert await follow.request_by_button(m)
    assert not await follow.request_by_button(m)
    await follow.consider(m)
    assert rig.records['request']['status'] == 'open'
    assert rig.records['request']['target']['generation'] == rig.target['generation']
    assert m.state['launcherRefresh']['attempt']['automatic'] is False


@pytest.mark.parametrize('case',['available','invalid-graph','local-only'])
def test_local_customization_does_not_mask_available_updates_or_invalid_graph(tmp_path,monkeypatch,case):
    m,stage,_,_=mounted_fixture(tmp_path,monkeypatch);u=m.service.state['updates']
    u['diagnostics']['activeFailures']={}
    u['items']=[{'id':'custom','label':'Custom source','status':'local_changes','updateTier':'included'}]
    if case=='available':u['available']=1
    elif case=='invalid-graph':(stage/'runtime-installed.json').write_text('[]')
    value=health.current(u,health.active_evidence(m))
    assert value['status']=={'available':'available','invalid-graph':'unverified','local-only':'unchecked'}[case]
    assert value['actionRequired']==(case=='invalid-graph')


async def test_inspection_fence_quietly_waits_through_ten_actual_automatic_ticks(tmp_path,monkeypatch):
    from amplifier_web.updates import UpdateManager
    import time
    m,_,_,_=mounted_fixture(tmp_path,monkeypatch)
    m.service.state['settings']={'updates':{'autoInstall':True,'autoCheck':True}}
    m.service.state['updates'].update(phase='available',available=1,lastCheck=time.time(),
                                    adoption={'activeWorkers':0,'pendingWorkers':0})
    m.diagnostics.state['batch']={'retry':{'mode':'inspect'}}
    m.awaiting_restart=lambda:False
    m.lock=asyncio.Lock();m.cleanup_task=None;m._storage_last_pass=time.time()
    m.service.runtime=SimpleNamespace(generation_usage=lambda:[])
    m.requires_idle=lambda state:False
    # Any further work is a defect: tick must wait before checks/staging or its
    # exception handler can create another background-update failure.
    async def forbidden(*a,**kw):pytest.fail('automatic retry work')
    m.check=m.publish=forbidden
    m.install=lambda **kw:UpdateManager.install(m,**kw)
    # The owner's real rule for a check that time causes. The last check was just
    # now, so it names no reason. A rule that named one would run the forbidden check.
    m.check_due=lambda:UpdateManager.check_due(m)
    before=copy.deepcopy(m.service.state)
    for _ in range(10):await UpdateManager.tick(m)
    assert m.service.state==before


async def test_component_fence_allows_health_storage_adoption_and_independent_app(tmp_path,monkeypatch):
    from amplifier_web.updates import UpdateManager
    m,_,_,_=mounted_fixture(tmp_path,monkeypatch)
    m.service.state['settings']={'updates':{'autoCheck':False,'autoInstall':True}}
    m.diagnostics.state['batch']={'kind':'ecosystem','attemptId':'a'*32,'retry':{'mode':'inspect'}}
    m.awaiting_restart=lambda:False;m.requires_idle=lambda u:False
    m.service.runtime=SimpleNamespace(generation_usage=lambda:[])
    m.cleanup_task=None;m._storage_policy_due=True;m._update_health_initial=True
    calls={'health':0,'storage':0,'app':0}
    async def refresh(manager):calls['health']+=1
    async def retire():calls['storage']+=1
    async def app():
        calls['app']+=1
        m.diagnostics.begin('application','e'*40)
    async def publish(**kw):m.service.state['updates'].update(kw)
    m.publish=publish;m.retire_storage=retire;m.app=app
    # The owner's real rule for a check that time causes. Automatic checks are off,
    # so it names no reason. A rule that named one would run this check.
    async def forbidden(*a,**kw):pytest.fail('a check although automatic checks are off')
    m.check=forbidden
    m.check_due=lambda:UpdateManager.check_due(m)
    m.service.state['updates']['appAvailable']=True
    monkeypatch.setattr(health,'refresh',refresh)
    await UpdateManager.tick(m)
    await m.cleanup_task
    assert calls=={'health':1,'storage':1,'app':1}
    assert m.service.state['updates']['adoption']=={'activeWorkers':0,'pendingWorkers':0}
    assert health.pending_preparation(m.diagnostics.state)


# Follow-up A35: "Update could not finish" for a component update that did not fail.

# What the page gets while the proof of a new selection is not read yet.
CHECKING_COMPONENTS = {'status': 'working', 'title': 'Checking components',
                       'detail': 'Amplifier is checking the components that it uses now.',
                       'actionRequired': False, 'action': None, 'component': None}
# The record of mounted_fixture already names the package of the PC
# (amplifier-module-provider-chat-completions), so another provider is the added one.
ADDED_PACKAGE = {'name': 'amplifier-module-provider-ollama', 'version': '1.0.0'}


def command_failures(updates):
    """A generic old command failure does not dictate the current desired graph."""
    for group in updates['diagnostics']['activeFailures'].values():
        for key in ('reason', 'package'):
            group['latest'].pop(key, None)
        group['latest'].update(phase='ecosystem-runtime-lock', errorType='CommandFailure')
    return max((group['latest'] for group in updates['diagnostics']['activeFailures'].values()),
               key=lambda row: row['at'])


@pytest.mark.parametrize('recorded_package', ['changed', 'missing'])
async def test_a_changed_or_missing_recorded_package_ends_the_health_proof_beside_an_added_one(
        tmp_path, monkeypatch, recorded_package):
    from amplifier_web import runtime_qualification
    m, _, _, source = mounted_fixture(tmp_path, monkeypatch)
    u = m.service.state['updates']
    newest = command_failures(u)
    installed = copy.deepcopy(source['runtime-installed.json'])
    installed.insert(4, dict(ADDED_PACKAGE))
    if recorded_package == 'changed':
        installed[0]['version'] = '0.0.0+changed'
    else:
        del installed[1]
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda p: copy.deepcopy(installed))
    await health.refresh(m)
    health.publish(m)
    status = u['currentStatus']
    assert m._active_update_evidence == {}
    assert status['status'] != 'current' and status['actionRequired']
    assert status['title'] == 'Component verification is incomplete'
    assert 'selectedFailure' not in status
    assert any(item.get('id') == 'updates:current' for item in snapshot(m.service.state)['items'])


@pytest.mark.parametrize('case', ['record', 'source-record', 'after-app-update', 'error', 'phase-error',
                                  'phase-interrupted', 'application-record', 'no-record'])
def test_an_unread_proof_holds_back_quiet_health_but_not_current_operations(case):
    failure = {'id': '1' * 32, 'attemptId': '2' * 32, 'kind': 'ecosystem', 'status': 'failed',
               'phase': 'ecosystem-runtime-lock', 'at': 10}
    state = {'phase': 'installed', 'error': None, 'release': 'a' * 32, 'available': 0, 'items': [],
             'sequence': {'stage': 'complete', 'install': False}, 'application': {'status': 'current'},
             'diagnostics': {'lastFailure': failure,
                 'activeFailures': {'ecosystem:' + 'f' * 64: {'latest': failure}}}}
    evidence = {}
    if case == 'source-record':
        failure['reason'] = 'runtime-source-conflict'
    elif case == 'after-app-update':
        state, evidence = acknowledged_app_with_old_component_history()
    elif case == 'error':
        state['error'] = 'Could not activate the ecosystem update; review its diagnostic receipt before retrying.'
    elif case == 'phase-error':
        state['phase'] = 'error'
    elif case == 'phase-interrupted':
        state['phase'] = 'interrupted'
    elif case == 'application-record':
        failure['kind'] = 'application'
    elif case == 'no-record':
        state['diagnostics']['activeFailures'] = {}
        state['available'] = 1
    manager = SimpleNamespace(service=SimpleNamespace(state={'updates': state}), _active_update_evidence=evidence)
    health.publish(manager)
    plain = copy.deepcopy(state['currentStatus'])
    present_failure = case in {'error', 'phase-error', 'phase-interrupted'}
    assert plain['title'] == ('Update could not finish' if present_failure else {
        'no-record': 'Updates available', 'after-app-update': 'Application is up to date'
    }.get(case, 'Component verification is incomplete'))
    assert plain.get('failureKind') == ('ecosystem' if present_failure else None)
    manager._update_proof_unread = True
    health.publish(manager)
    if not present_failure and case != 'no-record':
        assert state['currentStatus'] == CHECKING_COMPONENTS
    else:
        # A current failure or an available update has its own result.
        assert state['currentStatus'] == plain
    # The support report's selection is the same with the mark.
    assert health.projection(manager) == plain


@pytest.mark.parametrize('read', ['proof', 'nothing', 'raises'])
async def test_a_health_read_does_not_end_the_unread_mark(tmp_path, monkeypatch, read):
    """Only the switch ends the mark. Another read (the owner's pass) did not read the new selection."""
    m, _, project, _ = mounted_fixture(tmp_path, monkeypatch)
    u = m.service.state['updates']
    command_failures(u)
    m._update_proof_unread = True
    health.publish(m)  # No proof is held, and none is read yet.
    assert u['currentStatus'] == CHECKING_COMPONENTS
    if read == 'raises':
        def broken(manager, **options):
            raise RuntimeError('the read ended with an error')
        monkeypatch.setattr(health, 'active_evidence', broken)
        with pytest.raises(RuntimeError):
            await health.refresh(m)
    else:
        if read == 'nothing':
            (project / 'uv.lock').write_text('changed')
        await health.refresh(m)
    assert m._update_proof_unread is True
    health.publish(m)
    status = u['currentStatus']
    assert status == CHECKING_COMPONENTS


async def earlier_failed_attempt(app, repo):
    """The real owner with a prepared update, and one earlier failed component attempt in its record."""
    manager, _ = await prepare(app, repo)

    async def validate(stage, release):
        pass
    manager.validate = validate
    app.state['updates']['sequence'] = {'stage': 'other', 'install': True}
    app.state['updates']['application']['status'] = 'current'
    manager.diagnostics.begin('ecosystem', components=['repo'])
    failure = manager.diagnostics.record('ecosystem-runtime-lock', 'failed', errorType='CommandFailure')
    await manager.publish(phase='error', error='Component preparation failed.')
    assert app.state['updates']['currentStatus']['title'] == 'Update could not finish'
    return manager, failure


# The first read of a host's proof, when a hold kept the owner's passes from it.

def new_host(c, monkeypatch, *, hold_returns=False, hold_stays=False, real_waits=1):
    """A second manager for the same saved state, as a host start makes it, with a hold on its passes.

    The loop and the pass are the real ones. Three stand-ins: the hold (on
    Windows an open launcher request; ``fenced`` is false elsewhere), the step
    after a pass that ends it (``consider``), and the clock. ``wait_for_work``
    records each wait and whether the wake was set, and it does not wait. The
    case ends at the wait number ``real_waits`` that would take its 60 seconds.
    """
    from amplifier_web import windows_launcher_follow as follow
    from amplifier_web.updates import UpdateManager
    import time
    manager = UpdateManager(c.service)
    manager._storage_last_pass = time.time()  # No storage pass: it is not the subject.
    hold, waits, passes, tick = {'on': True}, [], [], manager.tick
    monkeypatch.setattr(follow, 'fenced', lambda manager: hold['on'])

    async def consider(manager):
        hold['on'] = hold_stays

    async def held_pass():
        passes.append(len(waits))
        if hold_returns and len(passes) > 1:
            hold['on'] = True  # The hold is on again inside the next pass.
        await tick()

    async def wait(delay):
        woken = manager.wakeup.is_set()
        waits.append((delay, woken))
        if delay == 60 and not woken:
            real = sum(1 for seconds, wake in waits if seconds == 60 and not wake)
            manager.closed = real >= real_waits
        manager.closed = manager.closed or len(waits) > 12  # A loop that never waits ends here.

    monkeypatch.setattr(follow, 'consider', consider)
    monkeypatch.setattr(manager, 'tick', held_pass)
    monkeypatch.setattr(manager, 'wait_for_work', wait)
    return manager, waits, passes


async def checked_new_installation(c):
    await c.manager.check()
    assert c.state['currentStatus']['detail'] == UP_TO_DATE


def incomplete(c):
    status = c.state['currentStatus']
    return (status['status'], status['title'], status['detail'], status['actionRequired']) == (
        'unverified', 'Component verification is incomplete', INCOMPLETE, True)


@pytest.mark.parametrize('extras', [[], ['decisions-openai']])
@pytest.mark.parametrize('packaged', [True, False])
def test_stale_candidate_probe_failure_for_already_running_revision_is_not_live_failure(extras, packaged):
    """#2800: pre-migration/pre-upgrade candidate-probe failure for the already-running revision."""
    revision = 'e303ad3e' + '0' * 32
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': revision,
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': extras,
    }
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 0, 'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'application': {
            'status': 'current', 'current': '0.142.2', 'latest': '0.142.2',
            'revision': revision, 'runningRevision': revision,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': revision,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': extras},
            'lastFailure': failure,
        },
    }
    evidence = (
        {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
        if packaged
        else {'generation': '4' * 32, 'startedAt': 20, 'verifiedAt': 21, 'packages': set()}
    )
    before = copy.deepcopy(state)
    value = health.current(state, evidence)
    assert value['status'] == 'current'
    assert value['actionRequired'] is False
    assert value['title'] != 'Update could not finish'
    assert 'selectedFailure' not in value
    assert state == before
    assert state['diagnostics']['lastFailure'] == failure


def test_stale_candidate_probe_failure_for_older_revision_is_not_live_failure():
    """#2800: historical candidate-probe failure targeting a strictly older version."""
    older_rev = 'a' * 40
    running_rev = 'b' * 40
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': older_rev,
        'expectedVersion': '0.141.9',
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': ['decisions-openai'],
    }
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 0, 'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'application': {
            'status': 'current', 'current': '0.142.2', 'latest': '0.142.2',
            'revision': running_rev, 'runningRevision': running_rev,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': older_rev,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': ['decisions-openai']},
            'lastFailure': failure,
        },
    }
    evidence = {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
    before = copy.deepcopy(state)
    value = health.current(state, evidence)
    assert value['status'] == 'current'
    assert value['actionRequired'] is False
    assert value['title'] != 'Update could not finish'
    assert 'selectedFailure' not in value
    assert state == before


@pytest.mark.parametrize('phase', ['replacement-artifact', 'host-dependency-extras', 'host-components-record', 'candidate-dependencies'])
def test_replacement_artifact_and_feature_phases_are_never_superseded(phase):
    """#2800: replacement-* and feature-only phases must never be superseded."""
    revision = 'e303ad3e' + '0' * 32
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': revision,
        'expectedVersion': '0.141.0',
        'kind': 'application', 'phase': phase, 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': [],
    }
    state = {
        'phase': 'error',
        'error': f'Application update failed during {phase.replace("-", " ")}. The running host was retained.',
        'available': 0, 'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'application': {
            'status': 'current', 'current': '0.142.2', 'latest': '0.142.2',
            'revision': revision, 'runningRevision': revision,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': revision,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': []},
            'lastFailure': failure,
        },
    }
    evidence = {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
    assert health.superseded_application_failure(state, failure, evidence=evidence, packaged=True) is False
    value = health.current(state, evidence)
    assert value['status'] == 'action-required'
    assert value['actionRequired'] is True
    assert value['title'] == 'Update could not finish'


def test_same_revision_never_overrides_known_newer_expected_version():
    """#2800: version ordering takes precedence over revision equality."""
    revision = 'b' * 40
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': revision,
        'expectedVersion': '1.1.0',
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': [],
    }
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 0, 'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'application': {
            'status': 'current', 'current': '1.0.0', 'latest': '1.0.0',
            'revision': revision, 'runningRevision': revision,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': revision,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': []},
            'lastFailure': failure,
        },
    }
    evidence = {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
    assert health.superseded_application_failure(state, failure, evidence=evidence, packaged=True) is False
    value = health.current(state, evidence)
    assert value['status'] == 'action-required'
    assert value['actionRequired'] is True
    assert value['title'] == 'Update could not finish'


@pytest.mark.parametrize('expected_version', [None, 'unknown', '1.0.0-rc1'])
def test_unknown_expected_version_on_different_revision_is_not_superseded(expected_version):
    """#2800: different revisions without strictly older version proof must not supersede."""
    failed_rev = 'a' * 40
    running_rev = 'b' * 40
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': failed_rev,
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': [],
    }
    if expected_version is not None:
        failure['expectedVersion'] = expected_version
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 0, 'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'application': {
            'status': 'current', 'current': '1.0.0', 'latest': '1.0.0',
            'revision': running_rev, 'runningRevision': running_rev,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': failed_rev,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': []},
            'lastFailure': failure,
        },
    }
    evidence = {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
    assert health.superseded_application_failure(state, failure, evidence=evidence, packaged=True) is False
    value = health.current(state, evidence)
    assert value['status'] == 'action-required'
    assert value['actionRequired'] is True
    assert value['title'] == 'Update could not finish'


@pytest.mark.parametrize('packaged', [True, False])
@pytest.mark.parametrize('extras', [[], ['decisions-openai']])
def test_feature_results_phase_error_on_same_revision_is_not_superseded(packaged, extras):
    """#2800: app_features.record stores outcomes under 'phase'; phase='error' must not be superseded."""
    revision = 'e303ad3e' + '0' * 32
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': revision,
        'expectedVersion': '0.142.2',
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': extras,
    }
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 0, 'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'featureResults': {
            'req-1': {'requestId': 'req-1', 'feature': 'decisions-openai', 'phase': 'error'},
        },
        'application': {
            'status': 'current', 'current': '0.142.2', 'latest': '0.142.2',
            'revision': revision, 'runningRevision': revision,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': revision,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': extras},
            'lastFailure': failure,
        },
    }
    evidence = (
        {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
        if packaged
        else {'generation': '4' * 32, 'startedAt': 20, 'verifiedAt': 21, 'packages': set()}
    )
    assert health.superseded_application_failure(state, failure, evidence=evidence, packaged=packaged) is False
    value = health.current(state, evidence)
    assert value['status'] == 'action-required'
    assert value['actionRequired'] is True
    assert value['title'] == 'Update could not finish'


@pytest.mark.parametrize('offer_mode', ['status-update', 'app-available'])
def test_packaged_same_revision_active_update_offer_is_not_superseded(offer_mode):
    """#2800: a live same-revision update offer (e.g. different runtime bytes) must not be superseded."""
    revision = 'e303ad3e' + '0' * 32
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': revision,
        'expectedVersion': '0.142.2',
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': [],
    }
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 1 if offer_mode == 'app-available' else 0,
        'appAvailable': offer_mode == 'app-available',
        'items': [],
        'sequence': {'stage': 'application', 'install': False},
        'application': {
            'status': 'update' if offer_mode == 'status-update' else 'current',
            'current': '0.142.2', 'latest': '0.142.2',
            'revision': revision, 'runningRevision': revision,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': revision,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': []},
            'lastFailure': failure,
        },
    }
    evidence = {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
    assert health.superseded_application_failure(state, failure, evidence=evidence, packaged=True) is False
    value = health.current(state, evidence)
    assert value['status'] == 'action-required'
    assert value['actionRequired'] is True
    assert value['title'] == 'Update could not finish'


async def test_stage_failure_records_expected_version_before_journaling(tmp_path, monkeypatch):
    """#2800: expectedVersion must be present on both in-memory lastFailure and the JSONL journal."""
    from amplifier_web import app_updates
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime

    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    revision = 'b' * 40
    service.state['updates']['application'] = {
        'status': 'update', 'current': '0.142.2', 'latest': '0.143.0',
        'revision': revision, 'runningRevision': 'a' * 40, 'canInstall': True,
    }

    async def failing_stage(mgr, *, selected=None, extras):
        async def boom():
            raise RuntimeError('synthetic probe failure')
        await mgr.diagnostics.run('candidate-probe', boom)

    monkeypatch.setattr(app_updates, '_stage', failing_stage)
    monkeypatch.setattr(app_updates, 'installed_extras', lambda: [])
    try:
        with pytest.raises(RuntimeError, match='synthetic probe failure'):
            await app_updates.stage(manager)
        last_failure = manager.diagnostics.state['lastFailure']
        assert last_failure['phase'] == 'candidate-probe'
        assert last_failure['expectedVersion'] == '0.143.0'
        journal_lines = [
            json.loads(line)
            for line in manager.diagnostics.path.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        failed_entries = [row for row in journal_lines if row.get('status') == 'failed']
        assert len(failed_entries) == 1
        assert failed_entries[0]['id'] == last_failure['id']
        assert failed_entries[0]['expectedVersion'] == '0.143.0'
        assert failed_entries[0] == last_failure
    finally:
        await service.close()


def test_genuine_candidate_probe_failure_for_newer_revision_still_shows_warning():
    """#2800: genuine failed attempt targeting a newer release keeps the live failure warning."""
    running_rev = 'b' * 40
    newer_rev = 'c' * 40
    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': newer_rev,
        'expectedVersion': '0.143.0',
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': [],
    }
    state = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'available': 1, 'appAvailable': True, 'items': [],
        'sequence': {'stage': 'application', 'install': False},
        'application': {
            'status': 'update', 'current': '0.142.2', 'latest': '0.143.0',
            'revision': newer_rev, 'runningRevision': running_rev,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': newer_rev,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': []},
            'lastFailure': failure,
        },
    }
    evidence = {'packagedRuntime': {'bundleSha256': 'a' * 64, 'packageCount': 10}}
    value = health.current(state, evidence)
    assert value['status'] == 'action-required'
    assert value['title'] == 'Update could not finish'
    assert value['actionRequired'] is True
    assert value['failureAttemptId'] == failure['attemptId']


@pytest.mark.parametrize('scenario', ['same-running-revision', 'older-version', 'newer-version'])
def test_update_manager_startup_reconciles_superseded_candidate_failure_only(tmp_path, monkeypatch, scenario):
    """#2800: UpdateManager startup clears stale candidate-probe error while preserving history and live errors."""
    import amplifier_web
    from amplifier_web import update_readiness
    from amplifier_web.updates import UpdateManager

    running_rev = 'e303ad3e' + '0' * 32
    older_rev = 'a' * 40
    newer_rev = 'c' * 40
    monkeypatch.setattr(update_readiness, 'running_identity', lambda: {
        'version': amplifier_web.__version__,
        'revision': running_rev,
        'instanceId': 'host-test',
    })

    if scenario == 'same-running-revision':
        failed_rev, target_ver = running_rev, amplifier_web.__version__
    elif scenario == 'older-version':
        failed_rev, target_ver = older_rev, '0.1.0'
    else:
        failed_rev, target_ver = newer_rev, '99.0.0'

    failure = {
        'id': '1' * 32, 'attemptId': '2' * 32, 'revision': failed_rev,
        'expectedVersion': target_ver,
        'kind': 'application', 'phase': 'candidate-probe', 'status': 'failed',
        'errorType': 'ValueError', 'at': 10, 'applicationExtras': ['decisions-openai'],
    }
    persisted = {
        'phase': 'error',
        'error': 'Application update failed during candidate probe. The running host was retained.',
        'lastCheck': 100.0,
        'available': 0,
        'items': [],
        'sequence': {'stage': 'complete', 'install': False},
        'application': {
            'status': 'update', 'current': '0.1.0', 'latest': target_ver,
            'revision': failed_rev, 'runningRevision': older_rev,
        },
        'diagnostics': {
            'attemptId': '2' * 32, 'kind': 'application', 'revision': failed_rev,
            'batch': {'attemptId': '2' * 32, 'kind': 'application', 'applicationExtras': ['decisions-openai']},
            'lastFailure': failure,
            'events': [failure],
        },
    }
    service = SimpleNamespace(
        data_dir=tmp_path,
        instance_id='host-test',
        closed=False,
        runtime=SimpleNamespace(workers={}),
        state={'updates': persisted, 'configurationRevision': 1},
        _save_changes=lambda **kw: None,
    )
    UpdateManager(service)
    state = service.state['updates']
    # Immutable diagnostic history is always preserved.
    assert state['diagnostics']['lastFailure'] == failure
    assert failure in state['diagnostics']['events']
    if scenario in {'same-running-revision', 'older-version'}:
        assert state['phase'] != 'error'
        assert state['error'] is None
        assert state['currentStatus']['title'] != 'Update could not finish'
        assert state['currentStatus']['actionRequired'] is False or state['currentStatus']['status'] == 'unverified'
    else:
        assert state['phase'] == 'error'
        assert state['error'] is not None
        assert state['currentStatus']['status'] == 'action-required'
        assert state['currentStatus']['title'] == 'Update could not finish'
        assert state['currentStatus']['actionRequired'] is True


