"""Review one settled component failure without manufacturing recovery."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from amplifier_web import update_health as health
from amplifier_web.attention import snapshot
from amplifier_web.update_diagnostics import UpdateDiagnostics, disposition_occurrence
from amplifier_web.update_report import disposition, event


def failed_preparation(manager):
    diagnostics = manager.diagnostics
    candidate = 'c' * 32
    diagnostics.begin('ecosystem', candidate)
    batch = diagnostics.state['batch']
    batch['preparation'] = {'candidate': candidate, 'boundary': 'preparing', 'copySettled': True}
    original = diagnostics.record('ecosystem-compatibility', 'failed', errorType='CommandFailure',
                                  probe={'ok': False, 'stage': 'prepare', 'errorType': 'Exception'})
    health.record_retry(batch, 'f' * 64, original)
    diagnostics.record('ecosystem-stage', 'failed', preserve_last_failure=True)
    health.retain_preparation(diagnostics.state)
    return original


def settled(manager):
    state = manager.service.state['updates']
    original = failed_preparation(manager)
    state.update(phase='checked', error=None, available=0, items=[], release='a' * 32,
                 application={'status': 'current'}, sequence={'stage': 'complete', 'install': False})
    manager._active_update_evidence = {'generation': 'a' * 32, 'startedAt': 1, 'verifiedAt': 2,
                                      'packages': set(), 'components': set()}
    manager._update_health_configuration_revision = manager.service.state.get('configurationRevision')
    health.publish(manager)
    return original


@pytest.fixture
def manager(tmp_path):
    service = SimpleNamespace(state={'updates': {}, 'configurationRevision': 1}, _save_changes=lambda **kw: None)
    value = SimpleNamespace(service=service, directory=tmp_path, lock=asyncio.Lock(), check_task=None)
    value.diagnostics = UpdateDiagnostics(value)
    return value


def target(manager):
    return health.projection(manager)['failureDisposition']


def review(manager, captured=None):
    captured = captured or target(manager)
    return manager.diagnostics.dispose(captured['id'], captured['dispositionOccurrence'])


def test_exact_review_quiets_attention_without_rewriting_failure_or_retry(manager):
    original = settled(manager)
    updates = manager.service.state['updates']
    before = copy.deepcopy(updates['diagnostics'])
    journal = manager.diagnostics.path.read_bytes()
    assert snapshot(manager.service.state)['badgeUnread'] == 1
    receipt = review(manager)
    health.publish(manager)
    assert snapshot(manager.service.state)['badgeUnread'] == 0
    assert updates['currentStatus']['status'] == 'current'
    assert updates['currentStatus']['reviewedFailureId'] == original['id']
    assert 'selectedFailure' not in updates['currentStatus']
    assert not updates['diagnostics']['activeFailures']
    for key in ('lastFailure', 'events', 'componentPreparation', 'batch'):
        assert updates['diagnostics'][key] == before[key]
    assert manager.diagnostics.path.read_bytes().startswith(journal)
    assert receipt['latestFailure'] == event(original)
    assert receipt['status'] == 'acknowledged-uncertainty' and receipt['recoveryVerified'] is False
    assert disposition(receipt)['target'] == receipt['target']
    assert health.retry_decision(before['componentPreparation'], 'f' * 64) == 'changed-inputs'
    UpdateDiagnostics(manager)  # Reload preserves the exact original and acknowledgment.
    assert health.projection(manager)['status'] == 'current'


@pytest.mark.parametrize('change', [
    'error', 'working', 'pendingApp', 'pendingRelease', 'pendingRollback', 'pendingRestart',
    'pendingReplacement', 'pendingSmartTools', 'applicationCheckPending', 'drain', 'install',
    'no-proof', 'malformed-proof', 'unknown-activation', 'changed-config', 'different-generation', 'same-candidate',
    'unknown-preparation', 'unsettled-copy', 'wrong-terminal', 'wrong-failure', 'no-preparation',
    'storage', 'stale-config', 'locked', 'checking', 'unknown-commit', 'unread-proof', 'closed', 'restart',
    'malformed-event', 'activation-failure',
])
def test_changed_conditions_refuse_captured_review_without_effects(manager, change):
    settled(manager)
    captured = target(manager)
    updates = manager.service.state['updates']
    diagnostics = manager.diagnostics.state
    if change == 'error': updates['error'] = 'A current failure needs attention.'
    elif change == 'working': updates['phase'] = 'staging'
    elif change.startswith('pending'): updates[change] = {} if change == 'pendingReplacement' else {'unknown': True}
    elif change == 'applicationCheckPending': updates[change] = True
    elif change == 'drain': updates['drain'] = {'phase': 'waiting'}
    elif change == 'install': updates['sequence']['install'] = True
    elif change == 'no-proof': manager._active_update_evidence = {}
    elif change == 'malformed-proof': manager._active_update_evidence['generation'] = 123
    elif change == 'unknown-activation': manager._active_update_evidence['activationUnknown'] = True
    elif change == 'changed-config': manager._active_update_evidence['configurationChanged'] = True
    elif change == 'different-generation': updates['release'] = 'b' * 32
    elif change == 'same-candidate':
        updates['release'] = manager._active_update_evidence['generation'] = 'c' * 32
    elif change == 'unknown-preparation': diagnostics['componentPreparation']['retry']['mode'] = 'inspect'
    elif change == 'unsettled-copy': diagnostics['componentPreparation']['preparation']['copySettled'] = False
    elif change == 'wrong-terminal': diagnostics['componentPreparation']['terminal']['attemptId'] = 'b' * 32
    elif change == 'wrong-failure': diagnostics['componentPreparation']['failure']['id'] = 'b' * 32
    elif change == 'no-preparation': diagnostics.pop('componentPreparation')
    elif change == 'storage': diagnostics['storageUnavailable'] = True
    elif change == 'stale-config': manager.service.state['configurationRevision'] += 1
    elif change == 'locked': manager.lock = SimpleNamespace(locked=lambda: True)
    elif change == 'checking': manager.check_task = SimpleNamespace(done=lambda: False)
    elif change == 'unknown-commit': manager._manual_handoff_commit_unknown = True
    elif change == 'unread-proof': manager._update_proof_unread = True
    elif change == 'closed': manager.closed = True
    elif change == 'restart': manager.awaiting_restart = lambda: True
    elif change == 'malformed-event': diagnostics['lastFailure']['id'] = 123
    elif change == 'activation-failure':
        diagnostics['lastFailure']['phase'] = 'ecosystem-activation'
        diagnostics['componentPreparation']['failure']['phase'] = 'ecosystem-activation'
    before = copy.deepcopy(manager.service.state)
    journal = manager.diagnostics.path.read_bytes()
    with pytest.raises(ValueError): review(manager, captured)
    assert manager.service.state == before
    assert manager.diagnostics.path.read_bytes() == journal


@pytest.mark.parametrize('review_first', [False, True])
def test_repeated_failure_reopens_and_rejects_old_confirmation(manager, review_first):
    old = settled(manager)
    captured = target(manager)
    if review_first: review(manager, captured)
    newer = settled(manager)
    assert newer['id'] != old['id']
    assert target(manager)['id'] == captured['id']  # Same cause, different occurrence.
    assert target(manager)['dispositionOccurrence'] != captured['dispositionOccurrence']
    assert health.projection(manager)['actionRequired']
    assert 'reviewedFailureId' not in health.projection(manager)
    with pytest.raises(ValueError): review(manager, captured)
    review(manager)
    assert health.projection(manager)['status'] == 'current'


def test_unrelated_acknowledgments_do_not_resurrect_last_failure_at_retention_limit(manager):
    diagnostics = manager.diagnostics
    for index in range(25):
        diagnostics.begin('application', f'{index:040x}')
        diagnostics.record('candidate-install', 'failed')
    original = settled(manager)
    component_receipt = review(manager)
    for key, group in list(diagnostics.state['activeFailures'].items()):
        identity = 'updates:failure:' + key
        diagnostics.dispose(identity, disposition_occurrence(identity, group))
    assert len(diagnostics.state['failureDispositions']) == 20
    assert component_receipt in diagnostics.state['failureDispositions']
    assert diagnostics.state['lastFailure'] == original
    UpdateDiagnostics(manager)
    assert health.projection(manager)['status'] == 'current'
    assert health.projection(manager)['reviewedFailureId'] == original['id']
    assert len(health.failure_events(manager.service.state['updates'])) == 0


@pytest.mark.parametrize('change', ['different-event', 'verified', 'wrong-target', 'wrong-token'])
def test_malformed_or_unrelated_disposition_never_hides_original_failure(manager, change):
    settled(manager)
    receipt = review(manager)
    if change == 'different-event': receipt['latestFailure']['id'] = 'b' * 32
    elif change == 'verified': receipt['recoveryVerified'] = True
    elif change == 'wrong-target': receipt['target'] = 'unrelated'
    elif change == 'wrong-token': receipt['occurrence'] = 'malformed'
    assert health.projection(manager)['actionRequired']
    assert 'reviewedFailureId' not in health.projection(manager)


@pytest.mark.parametrize('change', ['error', 'unknown-preparation', 'missing-proof', 'available', 'changed-settings'])
def test_review_never_suppresses_later_current_health_or_a_new_update(manager, change):
    original = settled(manager)
    review(manager)
    state = manager.service.state['updates']
    if change == 'error': state.update(phase='error', error='A current failure.')
    elif change == 'unknown-preparation': manager.diagnostics.state['componentPreparation']['retry']['mode'] = 'inspect'
    elif change == 'missing-proof': manager._active_update_evidence = {}
    elif change == 'available': state['available'] = 1
    elif change == 'changed-settings': manager.service.state['configurationRevision'] += 1
    current = health.projection(manager)
    assert current['reviewedFailureId'] == original['id']
    assert current['status'] == {'available': 'available', 'missing-proof': 'unverified',
                                'changed-settings': 'unchecked'}.get(change, 'action-required')
    assert 'selectedFailure' not in current


def test_pending_health_refresh_does_not_resurrect_a_reviewed_banner(manager):
    manager.diagnostics.begin('ecosystem', 'b' * 32)
    earlier = manager.diagnostics.record('ecosystem-source-preflight', 'failed')
    original = settled(manager)
    review(manager)
    assert health.projection(manager)['selectedFailure']['id'] == earlier['id']
    manager._update_proof_unread = True
    health.publish(manager)
    current = manager.service.state['updates']['currentStatus']
    assert current['status'] == 'working'
    assert current['reviewedFailureId'] == original['id']
    assert len(manager.diagnostics.state['activeFailures']) == 1


@pytest.mark.parametrize('origin', ['ui', 'user', 'agent'])
async def test_public_action_is_user_only_and_publishes_exact_review(tmp_path, origin):
    from amplifier_web.service import AppError, AppService
    from amplifier_web.updates import UpdateManager
    from test_service import Runtime
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    try:
        service.update_manager = manager = UpdateManager(service)
        original = settled(manager)
        captured = target(manager)
        before = copy.deepcopy(manager.diagnostics.state)
        args = {'id': captured['id'], 'expectedOccurrence': captured['dispositionOccurrence'],
                'disposition': 'acknowledged-uncertainty'}
        if origin == 'agent':
            with pytest.raises(AppError, match='explicit user action'):
                await service.dispatch('updates.failureDisposition', args, origin=origin)
            assert manager.diagnostics.state == before
        else:
            result = await service.dispatch('updates.failureDisposition', args, origin=origin)
            assert result['accepted'] and result['result']['recoveryVerified'] is False
            assert result['state']['updates']['currentStatus']['reviewedFailureId'] == original['id']
            assert result['state']['attention']['badgeUnread'] == 0
            assert manager.diagnostics.state['lastFailure'] == before['lastFailure']
            assert manager.diagnostics.state['events'] == before['events']
            assert 'succeeded' not in json.dumps(result['result'])
    finally:
        await service.close()
