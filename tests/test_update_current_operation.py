"""Current update status is independent of historical attempts and review records."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from amplifier_web import update_health as health
from amplifier_web.attention import snapshot
from amplifier_web.update_diagnostics import UpdateDiagnostics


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



def test_settled_current_selection_needs_no_historical_review(manager):
    original = settled(manager)
    updates = manager.service.state['updates']
    before = copy.deepcopy(updates['diagnostics'])
    journal = manager.diagnostics.path.read_bytes()
    assert snapshot(manager.service.state)['badgeUnread'] == 0
    assert updates['currentStatus']['status'] == 'current'
    assert 'selectedFailure' not in updates['currentStatus']
    assert 'failureDisposition' not in updates['currentStatus']
    assert updates['diagnostics']['lastFailure'] == original
    assert health.retry_decision(before['componentPreparation'], 'f' * 64) == 'changed-inputs'
    UpdateDiagnostics(manager)
    assert manager.diagnostics.state == before
    assert manager.diagnostics.path.read_bytes() == journal
    assert health.projection(manager)['status'] == 'current'


@pytest.mark.parametrize('change', ['error', 'unknown-preparation', 'missing-proof', 'available',
                                    'changed-settings', 'pendingReplacement', 'pendingRestart'])
def test_present_problem_or_update_keeps_its_own_status(manager, change):
    original = settled(manager)
    state = manager.service.state['updates']
    if change == 'error': state.update(phase='error', error='A current failure.')
    elif change == 'unknown-preparation': manager.diagnostics.state['componentPreparation']['retry']['mode'] = 'inspect'
    elif change == 'missing-proof': manager._active_update_evidence = {}
    elif change == 'available': state['available'] = 1
    elif change == 'changed-settings': manager.service.state['configurationRevision'] += 1
    elif change.startswith('pending'): state[change] = {'unconfirmed': True}
    current = health.projection(manager)
    assert current['status'] == {'available': 'available', 'missing-proof': 'unverified',
        'changed-settings': 'unchecked', 'pendingReplacement': 'unverified',
        'pendingRestart': 'waiting'}.get(change, 'action-required')
    assert 'reviewedFailureId' not in current and 'failureDisposition' not in current
    assert state['diagnostics']['lastFailure'] == original


def test_new_failure_is_current_only_until_a_fresh_check_settles(manager):
    settled(manager)
    diagnostics = manager.diagnostics
    diagnostics.begin('ecosystem', 'd' * 32)
    failure = diagnostics.record('ecosystem-runtime-lock', 'failed', errorType='CommandFailure', exitCode=2)
    state = manager.service.state['updates']
    state.update(phase='error', error='The component update could not finish.')
    health.publish(manager)
    assert state['currentStatus']['selectedFailure']['id'] == failure['id']
    assert snapshot(manager.service.state)['badgeUnread'] == 1
    state.update(phase='checked', error=None)
    health.publish(manager)
    assert state['currentStatus']['status'] == 'current'
    assert snapshot(manager.service.state)['badgeUnread'] == 0
    assert diagnostics.state['lastFailure'] == failure
    assert failure in diagnostics.state['events']


def test_new_operation_cannot_borrow_a_historical_error(manager):
    original = settled(manager)
    manager.diagnostics.begin('application', 'e' * 40)
    state = manager.service.state['updates']
    state.update(phase='error', error='The application release could not be checked.')
    result = health.projection(manager)
    assert result['actionRequired']
    assert result['detail'] == state['error']
    assert 'selectedFailure' not in result
    assert manager.diagnostics.state['lastFailure'] == original


@pytest.mark.parametrize('boundary', ['application', 'tool', 'failed-tool', 'connection',
                                     'current-error', 'pending', 'working', 'no-candidate'])
def test_checked_component_retry_hold_does_not_displace_other_current_owners(manager, boundary):
    original = settled(manager)
    state = manager.service.state['updates']
    state.update(available=1, items=[{'id': 'component', 'kind': 'runtime dependency', 'status': 'update'}],
                 sequence={'stage': 'included'})
    connection = None
    expected = {'application': 'available', 'tool': 'available', 'failed-tool': 'action-required',
                'connection': 'waiting', 'current-error': 'action-required', 'pending': 'unverified',
                'working': 'working', 'no-candidate': 'current'}[boundary]
    if boundary == 'application':
        state.update(appAvailable=True, application={'status': 'update'})
    elif boundary == 'tool':
        state['items'].append({'id': 'tool', 'kind': 'smart tool', 'status': 'update'})
    elif boundary == 'failed-tool':
        state['pendingSmartTools'] = [{'failure': 'Tool did not qualify'}]
    elif boundary == 'connection':
        connection = {'needed': True}
    elif boundary == 'current-error':
        state.update(phase='error', error='The current check failed.', lastAttempt=original['at'] + 1)
    elif boundary == 'pending':
        state['pendingReplacement'] = {'unconfirmed': True}
    elif boundary == 'working':
        state['phase'] = 'checking'
    else:
        state.update(available=0, items=[], sequence={'stage': 'complete'})
    before = copy.deepcopy(state)
    result = health.current(state, manager._active_update_evidence,
                            retry_failure=original, connection=connection)
    assert result['status'] == expected
    assert 'selectedFailure' not in result
    assert state == before


def test_a_new_failed_check_cannot_reuse_the_last_operations_cause(manager):
    original = settled(manager)
    state = manager.service.state['updates']
    state.update(phase='error', error='The current release could not be checked.',
                 lastAttempt=original['at'] + 1)
    result = health.projection(manager)
    assert result['actionRequired'] and result['detail'] == state['error']
    assert 'selectedFailure' not in result
    assert state['diagnostics']['lastFailure'] == original


def test_present_error_text_precedes_details_from_the_same_attempt(manager):
    settled(manager)
    manager.diagnostics.begin('ecosystem', 'd' * 32)
    manager.diagnostics.record('ecosystem-runtime-lock', 'failed', reason='disk-full')
    state = manager.service.state['updates']
    state.update(phase='error', error='Free space on the installation drive, then try again.')
    result = health.projection(manager)
    assert result['detail'] == state['error']
    assert result['selectedFailure']['reason'] == 'disk-full'


@pytest.mark.parametrize('target', [None, 'b' * 32])
def test_an_old_rollback_intent_alone_is_not_current_activity_or_attention(manager, target):
    settled(manager)
    state = manager.service.state['updates']
    state['pendingRollback'] = target
    health.publish(manager)
    assert state['currentStatus']['status'] == 'current'
    assert not state['currentStatus']['actionRequired']
    assert snapshot(manager.service.state)['badgeUnread'] == 0
    assert state['pendingRollback'] == target  # Projection does not rewrite old evidence.
    state['phase'] = 'activating'
    assert health.projection(manager)['status'] == 'working'


def test_obsolete_public_review_action_is_not_an_update_capability():
    from amplifier_web.service import ACTION_DEFINITIONS
    assert 'updates.failureDisposition' not in ACTION_DEFINITIONS
