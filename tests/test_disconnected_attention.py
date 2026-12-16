import copy
import hashlib
import json

import pytest

from amplifier_web.attention import snapshot
from amplifier_web.service import AppError
from amplifier_web.smart_tools import configuration_key
from test_interactive_publication import arguments, interactive  # noqa: F401


async def test_disconnected_read_polling_is_rejected_before_admission(interactive):
    service = interactive
    server = service.state['smartTools']['servers'][0]
    # Mixed read/write tool declarations cannot identify harmless polling.
    server['tools'][0]['annotations'] = {'readOnlyHint': False}
    # A retained canvas can still have its old catalog after transport loss.
    server.update(status='disconnected', connectionState='disconnected')
    before = copy.deepcopy(service.state['smartTools']['operations'])
    for index in range(20):
        with pytest.raises(AppError, match='Reconnect'):
            await service.dispatch('smartTools.appCall', arguments(service),
                                   command_id=f'poll-{index}', include_state=False)
    assert service.state['smartTools']['operations'] == before
    assert service.db.execute('SELECT COUNT(*) FROM smart_tool_operations').fetchone()[0] == len(before)
    assert not service.smart_tool_requests


async def test_disconnect_keeps_previously_admitted_request_receipt(interactive):
    service = interactive
    args = arguments(service)
    accepted = await service.dispatch('smartTools.appCall', args, command_id='accepted', include_state=False)
    await service.wait_smart_tool(accepted['operationId'])
    original = copy.deepcopy(service.smart_tools.operation('accepted'))
    service.state['smartTools']['servers'][0]['status'] = 'disconnected'
    duplicate = await service.dispatch('smartTools.appCall', args, command_id='accepted', include_state=False)
    assert duplicate['duplicate']
    assert service.smart_tools.operation('accepted') == original


async def test_connected_denial_retains_failed_receipt_without_transport(interactive, monkeypatch):
    service = interactive
    calls = []

    async def unexpected_transport(*args, **kwargs):
        calls.append(args)
        raise AssertionError('Ungranted tool must never reach transport')

    monkeypatch.setattr(service.smart_tools, 'execute', unexpected_transport)
    args = {**arguments(service), 'name': 'ungranted'}
    accepted = await service.dispatch('smartTools.appCall', args,
                                      command_id='denied', include_state=False)
    receipt = await service.wait_smart_tool(accepted['operationId'])
    assert receipt['status'] == 'failed'
    assert 'not granted' in receipt['error']
    assert service.db.execute('SELECT COUNT(*) FROM smart_tool_operations').fetchone()[0] == 1
    service.state['smartTools']['servers'][0]['status'] = 'disconnected'
    duplicate = await service.dispatch('smartTools.appCall', args,
                                       command_id='denied', include_state=False)
    assert duplicate['duplicate']
    assert await service.wait_smart_tool('denied') == receipt
    assert not calls


async def test_connection_loss_after_admission_retains_not_sent_receipt(interactive, monkeypatch):
    from amplifier_web.smart_tool_lifecycle import ConnectionUnavailable, CONNECTION_UNAVAILABLE
    service = interactive

    async def disconnected(*args, **kwargs):
        raise ConnectionUnavailable(CONNECTION_UNAVAILABLE)

    monkeypatch.setattr(service.smart_tools, 'execute', disconnected)
    accepted = await service.dispatch('smartTools.appCall', arguments(service),
                                      command_id='lost-before-dispatch', include_state=False)
    await service.wait_smart_tool(accepted['operationId'])
    operation = service.smart_tools.operation(accepted['operationId'])
    assert operation['status'] == 'failed'
    assert operation['failureReason'] == 'connection_unavailable'
    assert operation['requestState'] == 'not_sent'
    assert service.db.execute('SELECT COUNT(*) FROM smart_tool_operations').fetchone()[0] == 1


def test_equivalent_read_connection_alerts_group_without_hiding_other_failures():
    server = {'id': 'one', 'command': 'fixture', 'tools': [
        {'name': 'read', 'annotations': {'readOnlyHint': True}},
        {'name': 'write', 'annotations': {'readOnlyHint': False}}]}
    base = {'action': 'smartTools.call', 'origin': 'app', 'status': 'failed',
            'target': {'id': 'one', 'name': 'read'}, 'configuration': configuration_key(server),
            'error': 'Connect this tool before using it. Previous requests are never replayed.'}
    rows = [{**base, 'id': str(index), 'updatedAt': index} for index in range(50)]
    rows += [{**base, 'id': 'write', 'target': {'id': 'one', 'name': 'write'},
              'result': {'isError': True}, 'error': 'Write failed after dispatch'},
             {**base, 'id': 'unknown', 'error': 'The request timed out.'},
             {**base, 'id': 'interrupted', 'status': 'interrupted'}]
    state = {'smartTools': {'servers': [server], 'operations': rows}}
    original = copy.deepcopy(state)
    result = snapshot(state)
    assert result['unread'] == 4
    group = next(item for item in result['items'] if item.get('operationIds'))
    assert len(group['operationIds']) == 50
    assert '50' in group['detail']
    assert state == original
    legacy_read = {'smart-tool:'+op['id']: hashlib.sha256(json.dumps(
        ['smart-tool:'+op['id'], 'Smart Tool needs attention', op['error'], op.get('updatedAt')],
        sort_keys=True).encode()).hexdigest()[:24] for op in rows[:50]}
    state['attentionRead'] = legacy_read
    assert snapshot(state)['unread'] == 3
    state['attentionRead'] = {group['id']: group['fingerprint']}
    assert snapshot(state)['unread'] == 3
    state['smartTools']['operations'].append({**base, 'id': 'new', 'updatedAt': 100})
    assert snapshot(state)['unread'] == 4


def test_missing_connection_identity_does_not_group_historical_operations():
    base = {'id': 'one', 'action': 'smartTools.call', 'origin': 'app', 'status': 'failed',
            'target': {'name': 'read'}, 'configuration': 'old',
            'error': 'Connect this tool before using it. Previous requests are never replayed.'}
    state = {'smartTools': {'servers': [], 'operations': [base, {**base, 'id': 'two'}]}}
    assert snapshot(state)['unread'] == 2


def test_agent_and_schema_connection_alerts_group_name_server_and_clear_on_recovery_or_removal():
    server = {'id': 'oreilly-expert', 'name': "O'Reilly Expert MCP", 'status': 'disconnected'}
    reach = {'id': 'reach-local', 'name': 'This device', 'status': 'disconnected'}
    ops = [
        {'id': 'schema-1', 'action': 'smartTools.schemas', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'oreilly-expert', 'names': ['search']}, 'configuration': None,
         'failureReason': 'connection_unavailable', 'requestState': 'not_sent',
         'error': 'Connect this tool before using it. Previous requests are never replayed.', 'updatedAt': 1},
        {'id': 'call-1', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'reach-local', 'name': 'call'}, 'configuration': 'cfg-1',
         'failureReason': 'connection_unavailable', 'requestState': 'not_sent',
         'error': 'Connect this tool before using it. Previous requests are never replayed.', 'updatedAt': 2},
        {'id': 'call-2', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'reach-local', 'name': 'call'}, 'configuration': 'cfg-1',
         'failureReason': 'connection_unavailable', 'requestState': 'not_sent',
         'error': 'Connect this tool before using it. Previous requests are never replayed.', 'updatedAt': 3},
    ]
    state = {'smartTools': {'servers': [server, reach], 'operations': ops}}
    result = snapshot(state)
    assert result['unread'] == 2
    by_server = {item['serverId']: item for item in result['items']}
    assert "O'Reilly Expert MCP" in by_server['oreilly-expert']['detail']
    assert 'This device' in by_server['reach-local']['detail']
    assert len(by_server['reach-local']['operationIds']) == 2

    # CX6: reconnecting a server clears its stale connection banner without deleting receipts.
    server['status'] = 'connected'
    after_connect = snapshot(state)
    assert after_connect['unread'] == 1
    assert [item['serverId'] for item in after_connect['items']] == ['reach-local']
    assert len(state['smartTools']['operations']) == 3

    # Removing a server clears its stale connection banner too.
    state['smartTools']['servers'] = [server]
    after_remove = snapshot(state)
    assert after_remove['unread'] == 0
    assert after_remove['items'] == []


def test_internal_reach_operations_stay_out_of_smart_tool_settings_attention():
    reach_integrated = {'id': 'reach-local', 'name': 'This device', 'integration': 'amplifier-reach',
                        'status': 'disconnected', 'tools': []}
    ordinary_server = {'id': 'custom-mcp', 'name': 'Custom MCP', 'status': 'connected',
                       'tools': [{'name': 'amplifier_reach_call'}]}
    ops = [
        {'id': 'reach-json', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'reach-local', 'name': 'amplifier_reach_call', 'sessionId': 'chat-1'},
         'result': {'isError': True, 'content': [{'type': 'text', 'text': '{"error":{"code":"unknown_method"}}'}]},
         'error': '{"error":{"code":"unknown_method"}}', 'updatedAt': 1},
        {'id': 'reach-resource', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'reach-local', 'name': 'amplifier_reach_call', 'sessionId': 'chat-1'},
         'result': {'$resource': 'res-1', 'bytes': 24000, 'summary': 'Stored tool data'},
         'error': '{"request_id":"unified-1"}', 'updatedAt': 2},
        {'id': 'reach-disconnect', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'reach-local', 'name': 'call'},
         'failureReason': 'connection_unavailable', 'requestState': 'not_sent',
         'error': 'Connect this tool before using it. Previous requests are never replayed.', 'updatedAt': 3},
        {'id': 'reach-connect-fail', 'action': 'smartTools.connect', 'origin': 'ui', 'status': 'failed',
         'target': {'id': 'reach-local'}, 'error': 'Reach not running', 'updatedAt': 4},
        {'id': 'reach-removed', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'removed-device', 'name': 'amplifier_reach_perform'},
         'error': 'Timed out', 'updatedAt': 5},
        # A non-Reach MCP server exposing an identically named tool must keep its manual failure visible.
        {'id': 'ordinary-same-name', 'action': 'smartTools.call', 'origin': 'ui', 'status': 'failed',
         'target': {'id': 'custom-mcp', 'name': 'amplifier_reach_call'},
         'result': {'isError': True}, 'error': 'Custom MCP manual call failed', 'updatedAt': 6},
    ]
    state = {'smartTools': {'servers': [reach_integrated, ordinary_server], 'operations': ops}}
    original = copy.deepcopy(state)
    result = snapshot(state)
    assert [item['id'] for item in result['items']] == ['smart-tool:ordinary-same-name']
    assert result['unread'] == 1
    assert state == original


def test_agent_tool_result_errors_stay_out_of_smart_tool_settings_attention():
    server = {'id': 'work-iq', 'name': 'Microsoft Work IQ', 'status': 'connected', 'tools': []}
    ops = [
        {'id': 'agent-inline', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Invalid query'}]},
         'error': 'Invalid query', 'updatedAt': 1},
        {'id': 'agent-resource', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'result': {'$resource': 'res-2', 'bytes': 20000, 'summary': 'Stored tool data'},
         'error': 'Large error payload', 'updatedAt': 2},
        {'id': 'agent-expired', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'failureReason': 'tool_error', 'resultExpired': True,
         'error': 'Old tool error', 'updatedAt': 3},
        {'id': 'agent-timeout', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'error': 'The request timed out.', 'updatedAt': 4},
        {'id': 'agent-interrupted', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'interrupted',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'error': 'The request was interrupted.', 'updatedAt': 5},
        {'id': 'ui-error', 'action': 'smartTools.call', 'origin': 'ui', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search'},
         'result': {'isError': True}, 'error': 'Manual call failed', 'updatedAt': 6},
        {'id': 'app-error', 'action': 'smartTools.call', 'origin': 'app', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search'},
         'result': {'isError': True}, 'error': 'App call failed', 'updatedAt': 7},
        {'id': 'batch-error', 'action': 'smartTools.installBatch', 'origin': 'ui', 'status': 'failed',
         'result': {'isError': True}, 'error': '0 installed; 1 need attention.', 'updatedAt': 8},
    ]
    state = {'smartTools': {'servers': [server], 'operations': ops}}
    result = snapshot(state)
    ids = {item['id'] for item in result['items']}
    assert ids == {
        'smart-tool:agent-timeout',
        'smart-tool:agent-interrupted',
        'smart-tool:ui-error',
        'smart-tool:app-error',
        'smart-tool:batch-error',
    }
    assert result['unread'] == 5


async def test_smart_tool_call_records_tool_error_failure_reason(interactive, monkeypatch):
    service = interactive
    server = service.state['smartTools']['servers'][0]

    async def tool_error(*args, **kwargs):
        return {'isError': True, 'content': [{'type': 'text', 'text': 'Query syntax error'}]}

    monkeypatch.setattr(service.smart_tools, 'execute', tool_error)
    await service.smart_tools.command(
        'smartTools.call', {'id': server['id'], 'name': 'read', 'arguments': {}},
        'agent-tool-err', origin='agent',
    )
    failed_op = service.smart_tools.operation('agent-tool-err')
    assert failed_op['status'] == 'failed'
    assert failed_op['failureReason'] == 'tool_error'
    assert [item for item in snapshot(service.state)['items'] if item['page'] == 'smart-tools'] == []

    async def tool_ok(*args, **kwargs):
        return {'isError': False, 'content': [{'type': 'text', 'text': 'ok'}]}

    monkeypatch.setattr(service.smart_tools, 'execute', tool_ok)
    await service.smart_tools.command(
        'smartTools.call', {'id': server['id'], 'name': 'read', 'arguments': {}},
        'agent-tool-ok', origin='agent',
    )
    ok_op = service.smart_tools.operation('agent-tool-ok')
    assert ok_op['status'] == 'completed'
    assert 'failureReason' not in ok_op


def test_legacy_agent_tool_errors_stay_suppressed_after_result_expiry():
    import sqlite3
    import time
    from amplifier_web.storage_migration import RESULT_DAYS, index_operations, trim_operations

    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE smart_tool_operations (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    index_operations(db)
    expired_at = time.time() - (RESULT_DAYS + 1) * 86400
    server = {'id': 'work-iq', 'name': 'Microsoft Work IQ', 'status': 'connected', 'tools': []}
    ops = [
        {'id': 'legacy-inline', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Bad query'}]},
         'error': 'Bad query', 'updatedAt': expired_at},
        {'id': 'legacy-resource', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'result': {'$resource': 'res-old', 'bytes': 24000, 'summary': 'Stored tool data'},
         'error': 'Large error', 'updatedAt': expired_at},
        {'id': 'legacy-timeout', 'action': 'smartTools.call', 'origin': 'agent', 'status': 'failed',
         'target': {'id': 'work-iq', 'name': 'search', 'sessionId': 'chat-1'},
         'arguments': {'query': 'slow'}, 'error': 'The request timed out.', 'updatedAt': expired_at},
    ]
    for op in ops:
        db.execute('INSERT INTO smart_tool_operations VALUES (?, ?)', (op['id'], json.dumps(op)))
    state = {'smartTools': {'servers': [server], 'operations': copy.deepcopy(ops)}}
    assert [item['id'] for item in snapshot(state)['items']] == ['smart-tool:legacy-timeout']

    trimmed = trim_operations(db, state)
    assert trimmed['expired'] == 3
    by_id = {op['id']: op for op in state['smartTools']['operations']}
    assert by_id['legacy-inline']['failureReason'] == 'tool_error'
    assert by_id['legacy-resource']['failureReason'] == 'tool_error'
    assert 'failureReason' not in by_id['legacy-timeout']
    assert 'result' not in by_id['legacy-inline'] and 'result' not in by_id['legacy-resource']
    assert [item['id'] for item in snapshot(state)['items']] == ['smart-tool:legacy-timeout']
