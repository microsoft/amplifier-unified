"""Tests for the generic host-side browser-local preference bridge."""
from __future__ import annotations

import pytest

from amplifier_web.client_preferences import DEFAULTS, PREFERENCE_SPECS
from amplifier_web.errors import AppError
from amplifier_web.server import create_app
from amplifier_web.service import AppService
from test_service import Runtime


@pytest.fixture
async def app(tmp_path):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    await service.dispatch('session.create', {'title': 'Main chat'})
    service.clients.attach('browser-a', kind='web')
    service.clients.attach('browser-b', kind='web')
    with service.clients.bind('browser-a'):
        q_a = service.subscribe()
    with service.clients.bind('browser-b'):
        q_b = service.subscribe()
    service._test_queues = {'browser-a': q_a, 'browser-b': q_b}
    yield service
    service.unsubscribe(q_a)
    service.unsubscribe(q_b)
    await service.close()


def session_id(service: AppService) -> str:
    return service.state['sessions'][0]['id']


def _drain(queue) -> list:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


async def _report_ready(
    app: AppService,
    client_id: str,
    values: dict | None = None,
    *,
    generation: int = 1,
    revision: int = 1,
    storage_version: str = 'v1',
):
    with app.clients.bind(client_id):
        return await app.dispatch(
            'client.preferences.report',
            {
                'clientId': client_id,
                'generation': generation,
                'revision': revision,
                'storageVersion': storage_version,
                'values': values if values is not None else dict(DEFAULTS),
                'status': 'ready',
            },
            origin='ui',
        )


async def test_browser_local_preferences_end_to_end_round_trip_and_sse_delivery(app):
    """Full host-to-browser-to-host round-trip covering Enter/Return key, send-scroll, chat width, and live SSE delivery."""
    sid = session_id(app)
    q_a = app._test_queues['browser-a']
    q_b = app._test_queues['browser-b']

    # Browser A reports initial localStorage preferences.
    ready = await _report_ready(app, 'browser-a', {
        'enterReturnKey': 'send',
        'sendScrollBehavior': 'bottom',
        'chatWidth': 'normal',
        'chatWidthPercent': 72,
    })
    assert ready['accepted'] is True
    assert ready['result']['reported'] is True
    assert ready['result']['values']['enterReturnKey'] == 'send'
    assert ready['result']['values']['sendScrollBehavior'] == 'bottom'
    _drain(q_a)
    _drain(q_b)

    # Agent reads Browser A preferences through app_bridge.
    read_res = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a', 'keys': ['enterReturnKey', 'sendScrollBehavior']}},
        sid,
    )
    assert read_res['accepted'] is True
    assert read_res['result']['values'] == {'enterReturnKey': 'send', 'sendScrollBehavior': 'bottom'}
    assert read_res['result']['revision'] == 1

    # Agent requests updating Enter/Return key + scroll behavior + chat width on Browser A.
    update_res = await app.app_bridge(
        'dispatch',
        {
            'action': 'client.preferences.update',
            'args': {
                'clientId': 'browser-a',
                'patch': {
                    'enterReturnKey': 'newline',
                    'sendScrollBehavior': 'top',
                    'chatWidth': 'custom',
                    'chatWidthPercent': 85,
                },
                'expectedRevision': 1,
                'expectedStorageVersion': 'v1',
                'generation': 1,
            },
        },
        sid,
    )
    assert update_res['accepted'] is True
    assert update_res['result']['status'] == 'awaiting-storage'
    assert update_res['result']['stored'] is False
    cmd = update_res['result']['command']
    assert cmd['clientId'] == 'browser-a'
    assert cmd['patch'] == {
        'enterReturnKey': 'newline',
        'sendScrollBehavior': 'top',
        'chatWidth': 'custom',
        'chatWidthPercent': 85,
    }
    assert set(cmd['storageKeys']) == {
        'amplifier.chat.return.v1',
        'amplifier.chat.sendScroll.v1',
        'amplifier.chat.layout.v1',
    }

    # Live SSE delivery: browser-a's subscribed queue receives the pending command snapshot;
    # browser-b's queue receives nothing.
    pushed_a = _drain(q_a)
    pushed_b = _drain(q_b)
    assert pushed_a, 'browser-a SSE queue must receive queued preference command'
    assert pushed_a[-1]['clientPreferences']['command']['id'] == cmd['id']
    assert pushed_a[-1]['clientPreferences']['command']['patch'] == cmd['patch']
    assert pushed_b == [], 'browser-b SSE queue must not receive browser-a commands'

    # Client snapshot exposes the pending command ONLY to browser-a, never browser-b.
    with app.clients.bind('browser-a'):
        snap_a = app.get_state()
    with app.clients.bind('browser-b'):
        snap_b = app.get_state()
    assert snap_a['clientPreferences']['command']['id'] == cmd['id']
    assert snap_b['clientPreferences']['command'] is None

    # Browser A writes localStorage and acknowledges with observed values.
    with app.clients.bind('browser-a'):
        ack = await app.dispatch(
            'client.preferences.report',
            {
                'clientId': 'browser-a',
                'generation': 1,
                'revision': 2,
                'storageVersion': 'v2',
                'values': {
                    'enterReturnKey': 'newline',
                    'sendScrollBehavior': 'top',
                    'chatWidth': 'custom',
                    'chatWidthPercent': 85,
                },
                'commandId': cmd['id'],
                'status': 'stored',
            },
            origin='ui',
        )
    assert ack['accepted'] is True
    assert ack['result']['stored'] is True
    assert ack['result']['acknowledged'] is True
    assert ack['result']['command'] is None

    # Acknowledgement also pushes cleared command + updated values to browser-a's SSE queue.
    ack_pushed_a = _drain(q_a)
    assert ack_pushed_a, 'browser-a SSE queue must receive cleared command snapshot on ACK'
    assert ack_pushed_a[-1]['clientPreferences']['command'] is None
    assert ack_pushed_a[-1]['clientPreferences']['values']['enterReturnKey'] == 'newline'
    assert ack_pushed_a[-1]['clientPreferences']['values']['sendScrollBehavior'] == 'top'

    # Subsequent agent read sees the confirmed values and cleared pending command.
    after_read = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a'}},
        sid,
    )
    assert after_read['result']['values']['enterReturnKey'] == 'newline'
    assert after_read['result']['values']['sendScrollBehavior'] == 'top'
    assert after_read['result']['values']['chatWidth'] == 'custom'
    assert after_read['result']['values']['chatWidthPercent'] == 85
    assert after_read['result']['revision'] == 2
    assert after_read['result']['command'] is None


async def test_browser_local_preferences_isolation_between_clients(app):
    """Updates to browser-a never mutate browser-b."""
    sid = session_id(app)
    await _report_ready(app, 'browser-a', {'enterReturnKey': 'send', 'sendScrollBehavior': 'bottom'})
    await _report_ready(app, 'browser-b', {'enterReturnKey': 'send', 'sendScrollBehavior': 'bottom'})

    upd = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}}},
        sid,
    )
    cmd_id = upd['result']['command']['id']
    with app.clients.bind('browser-a'):
        await app.dispatch(
            'client.preferences.report',
            {'clientId': 'browser-a', 'generation': 1, 'revision': 2, 'values': {'enterReturnKey': 'newline'}, 'commandId': cmd_id, 'status': 'stored'},
            origin='ui',
        )

    read_a = await app.app_bridge('dispatch', {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a'}}, sid)
    read_b = await app.app_bridge('dispatch', {'action': 'client.preferences.read', 'args': {'clientId': 'browser-b'}}, sid)
    assert read_a['result']['values']['enterReturnKey'] == 'newline'
    assert read_b['result']['values']['enterReturnKey'] == 'send'


async def test_fail_closed_refusal_on_unknown_preference_keys_and_invalid_values(app):
    """Negative control: unknown preference keys and out-of-range/wrong-type values must fail closed."""
    sid = session_id(app)
    await _report_ready(app, 'browser-a')

    # Unknown preference key in update.
    with pytest.raises(AppError) as exc_unknown:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'nonexistentKey': 'foo'}}},
            sid,
        )
    assert exc_unknown.value.status == 400

    # Unknown preference key in read keys filter.
    with pytest.raises(AppError) as exc_read_unknown:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a', 'keys': ['bogusPreference']}},
            sid,
        )
    assert exc_read_unknown.value.status == 400

    # Invalid enum value for enterReturnKey.
    with pytest.raises(AppError) as exc_bad_enum:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'tab'}}},
            sid,
        )
    assert exc_bad_enum.value.status == 400

    # Invalid enum value for sendScrollBehavior.
    with pytest.raises(AppError) as exc_bad_scroll:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'sendScrollBehavior': 'middle'}}},
            sid,
        )
    assert exc_bad_scroll.value.status == 400

    # Out-of-bounds integer for chatWidthPercent.
    with pytest.raises(AppError) as exc_bad_width:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'chatWidthPercent': 10}}},
            sid,
        )
    assert exc_bad_width.value.status == 400

    # Wrong type (string for boolean).
    with pytest.raises(AppError) as exc_bad_bool:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'dictationEnabled': 'yes'}}},
            sid,
        )
    assert exc_bad_bool.value.status == 400

    # Empty patch rejected.
    with pytest.raises(AppError) as exc_empty:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {}}},
            sid,
        )
    assert exc_empty.value.status == 400

    # Verify zero mutations leaked to state.
    read = await app.app_bridge('dispatch', {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a'}}, sid)
    assert read['result']['command'] is None
    assert read['result']['values'] == DEFAULTS


async def test_fail_closed_refusal_on_unattached_missing_wrong_or_non_web_client(app):
    """Negative control: unattached, missing, mismatched, and non-web clients fail closed."""
    sid = session_id(app)
    await _report_ready(app, 'browser-a')
    await _report_ready(app, 'browser-b')

    # Unattached client ID on read and update.
    with pytest.raises(AppError) as exc_unattached_read:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.read', 'args': {'clientId': 'ghost-browser'}},
            sid,
        )
    assert exc_unattached_read.value.status == 409
    assert exc_unattached_read.value.code == 'client_unattached'

    with pytest.raises(AppError) as exc_unattached_update:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'ghost-browser', 'patch': {'enterReturnKey': 'newline'}}},
            sid,
        )
    assert exc_unattached_update.value.status == 409
    assert exc_unattached_update.value.code == 'client_unattached'

    # Non-web client (e.g. kind='tui') fails closed on read and update.
    app.clients.attach('tui-1', kind='tui')
    with pytest.raises(AppError) as exc_tui_read:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.read', 'args': {'clientId': 'tui-1'}},
            sid,
        )
    assert exc_tui_read.value.status == 409
    assert exc_tui_read.value.code == 'unsupported_client_kind'

    with pytest.raises(AppError) as exc_tui_update:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'tui-1', 'patch': {'enterReturnKey': 'newline'}}},
            sid,
        )
    assert exc_tui_update.value.status == 409
    assert exc_tui_update.value.code == 'unsupported_client_kind'

    # Missing clientId with no bound client fails closed.
    with pytest.raises(AppError) as exc_missing:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.read', 'args': {}},
            sid,
        )
    assert exc_missing.value.status == 409
    assert exc_missing.value.code == 'client_required'

    # Originating client mismatch through _app_bridge fails closed.
    with pytest.raises(AppError) as exc_origin_mismatch:
        await app._app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-b', 'patch': {'enterReturnKey': 'newline'}}},
            sid,
            input_origin={'clientId': 'browser-a', 'status': 'client'},
        )
    assert exc_origin_mismatch.value.status == 409
    assert exc_origin_mismatch.value.code == 'client_mismatch'

    # Bound client mismatch through app_bridge when input_origin is None also fails closed.
    with app.clients.bind('browser-a'):
        with pytest.raises(AppError) as exc_bound_bridge_mismatch:
            await app.app_bridge(
                'dispatch',
                {'action': 'client.preferences.update', 'args': {'clientId': 'browser-b', 'patch': {'enterReturnKey': 'newline'}}},
                sid,
            )
    assert exc_bound_bridge_mismatch.value.status == 409
    assert exc_bound_bridge_mismatch.value.code == 'client_mismatch'

    # Direct dispatch with bound client mismatch (bound browser-a, requesting browser-b).
    with app.clients.bind('browser-a'):
        with pytest.raises(AppError) as exc_mismatch:
            await app.dispatch(
                'client.preferences.update',
                {'clientId': 'browser-b', 'patch': {'enterReturnKey': 'newline'}},
                origin='ui',
            )
    assert exc_mismatch.value.status == 409
    assert exc_mismatch.value.code == 'client_mismatch'

    # Wrong client attempting to report/acknowledge browser-a's command fails closed.
    upd = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'sendScrollBehavior': 'top'}}},
        sid,
    )
    cmd_id = upd['result']['command']['id']
    with app.clients.bind('browser-b'):
        with pytest.raises(AppError) as exc_wrong_ack:
            await app.dispatch(
                'client.preferences.report',
                {'clientId': 'browser-b', 'generation': 1, 'revision': 2, 'values': {'sendScrollBehavior': 'top'}, 'commandId': cmd_id, 'status': 'stored'},
                origin='ui',
            )
    assert exc_wrong_ack.value.status == 409
    assert exc_wrong_ack.value.code == 'unknown_command_ack'


async def test_fail_closed_when_sole_browser_disconnects_empty_queue_clients(app):
    """Negative control: disconnecting all browsers (queue_clients == {}) must fail closed on update."""
    sid = session_id(app)
    await _report_ready(app, 'browser-a')
    # Disconnect both subscribed browsers so queue_clients is completely empty.
    app.unsubscribe(app._test_queues['browser-a'])
    app.unsubscribe(app._test_queues['browser-b'])
    assert app.queue_clients == {}

    with pytest.raises(AppError) as exc_disconnected:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}}},
            sid,
        )
    assert exc_disconnected.value.status == 409
    assert exc_disconnected.value.code == 'client_disconnected'

    # Even origin='ui' update must fail closed when target browser has no live queue.
    with app.clients.bind('browser-a'):
        with pytest.raises(AppError) as exc_ui_disconnected:
            await app.dispatch(
                'client.preferences.update',
                {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}},
                origin='ui',
            )
    assert exc_ui_disconnected.value.status == 409
    assert exc_ui_disconnected.value.code == 'client_disconnected'


async def test_fail_closed_on_unbound_http_or_non_ui_report_spoofing(authenticated_client, tmp_path):
    """Negative control: live HTTP POST /api/actions without X-Amplifier-Client and origin='user' reports fail closed with 403."""
    web_app = await create_app(
        tmp_path / 'data',
        preload_providers=False,
        workspace=tmp_path,
        runtime=Runtime(),
        voice=False,
        background_updates=False,
        background_work=False,
    )
    service = web_app['service']
    await service.dispatch('session.create', {'title': 'HTTP test'})
    service.clients.attach('browser-a', kind='web')
    with service.clients.bind('browser-a'):
        q_a = service.subscribe()
    try:
        client = await authenticated_client(web_app)
        # Legit bound browser HTTP report succeeds.
        res_ok = await client.post(
            '/api/actions',
            headers={'X-Amplifier-Client': 'browser-a'},
            json={
                'action': 'client.preferences.report',
                'args': {
                    'clientId': 'browser-a',
                    'generation': 1,
                    'revision': 1,
                    'storageVersion': 'v1',
                    'values': {'enterReturnKey': 'send', 'sendScrollBehavior': 'bottom'},
                    'status': 'ready',
                },
            },
        )
        assert res_ok.status == 200
        body_ok = await res_ok.json()
        assert body_ok['accepted'] is True

        # Queue an update from agent and confirm live SSE delivery on q_a.
        _drain(q_a)
        sid = session_id(service)
        upd = await service.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}}},
            sid,
        )
        cmd_id = upd['result']['command']['id']
        delivered = _drain(q_a)
        assert delivered and delivered[-1]['clientPreferences']['command']['id'] == cmd_id

        # Unbound HTTP POST /api/actions (no X-Amplifier-Client) attempting to forge ACK fails closed with 403.
        res_unbound = await client.post(
            '/api/actions',
            json={
                'action': 'client.preferences.report',
                'args': {
                    'clientId': 'browser-a',
                    'generation': 1,
                    'revision': 2,
                    'values': {'enterReturnKey': 'newline'},
                    'commandId': cmd_id,
                    'status': 'stored',
                },
            },
        )
        assert res_unbound.status == 403
        body_unbound = await res_unbound.json()
        assert body_unbound['accepted'] is False

        # Bound browser-b attempting to spoof browser-a's report fails closed with 403.
        service.clients.attach('browser-b', kind='web')
        res_cross = await client.post(
            '/api/actions',
            headers={'X-Amplifier-Client': 'browser-b'},
            json={
                'action': 'client.preferences.report',
                'args': {
                    'clientId': 'browser-a',
                    'generation': 1,
                    'revision': 2,
                    'values': {'enterReturnKey': 'newline'},
                    'commandId': cmd_id,
                    'status': 'stored',
                },
            },
        )
        assert res_cross.status == 403

        # Direct origin='user' report (even with bound client) fails closed with 403.
        with service.clients.bind('browser-a'):
            with pytest.raises(AppError) as exc_user:
                await service.dispatch(
                    'client.preferences.report',
                    {
                        'clientId': 'browser-a',
                        'generation': 1,
                        'revision': 2,
                        'values': {'enterReturnKey': 'newline'},
                        'commandId': cmd_id,
                        'status': 'stored',
                    },
                    origin='user',
                )
        assert exc_user.value.status == 403
        assert exc_user.value.code == 'browser_report_only'

        # Verify browser-a's pending command and values were untouched by spoof attempts.
        read = await service.app_bridge('dispatch', {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a'}}, sid)
        assert read['result']['values']['enterReturnKey'] == 'send'
        assert read['result']['command']['id'] == cmd_id
    finally:
        service.unsubscribe(q_a)


async def test_fail_closed_on_unreported_client_stale_revision_and_agent_report(app):
    """Negative control: unreported client, CAS mismatch, and agent spoofing report fail closed."""
    sid = session_id(app)

    # Client attached but never reported its localStorage state yet.
    with pytest.raises(AppError) as exc_unreported:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}}},
            sid,
        )
    assert exc_unreported.value.status == 409
    assert exc_unreported.value.code == 'client_preferences_unreported'

    # Agent cannot spoof client.preferences.report.
    with pytest.raises(AppError) as exc_agent_report:
        await app.app_bridge(
            'dispatch',
            {
                'action': 'client.preferences.report',
                'args': {'clientId': 'browser-a', 'generation': 1, 'revision': 1, 'values': {'enterReturnKey': 'newline'}, 'status': 'ready'},
            },
            sid,
        )
    assert exc_agent_report.value.status == 403
    assert exc_agent_report.value.code == 'browser_report_only'

    # After report, stale expectedRevision / generation / storageVersion fail closed.
    await _report_ready(app, 'browser-a', generation=2, revision=5, storage_version='sv5')
    with pytest.raises(AppError) as exc_rev:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}, 'expectedRevision': 4}},
            sid,
        )
    assert exc_rev.value.status == 409 and exc_rev.value.code == 'stale_revision'

    with pytest.raises(AppError) as exc_gen:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}, 'generation': 1}},
            sid,
        )
    assert exc_gen.value.status == 409 and exc_gen.value.code == 'stale_generation'

    with pytest.raises(AppError) as exc_sv:
        await app.app_bridge(
            'dispatch',
            {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}, 'expectedStorageVersion': 'sv4'}},
            sid,
        )
    assert exc_sv.value.status == 409 and exc_sv.value.code == 'stale_storage_version'


async def test_all_documented_preference_keys_are_schema_advertised(app):
    actions = {item['name']: item for item in app.get_actions()}
    assert 'client.preferences.read' in actions
    assert 'client.preferences.update' in actions
    assert 'client.preferences.report' in actions
    update_props = actions['client.preferences.update']['inputSchema']['properties']['patch']['properties']
    assert set(update_props) == set(PREFERENCE_SPECS)
