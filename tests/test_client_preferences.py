"""Tests for the generic host-side browser-local preference bridge."""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from amplifier_web.auth import SESSION_COOKIE, new_session
from amplifier_web.client_preferences import DEFAULTS, PREFERENCE_SPECS
from amplifier_web.errors import AppError
from amplifier_web.prompt_suggestions import BROWSER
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


@contextmanager
def signed_in(service: AppService, client_id: str, *, valid: bool = True):
    """The context the HTTP adapter sets for a cookie-authenticated browser request."""
    token = BROWSER.set({'principal': 'test-browser', 'valid': lambda: valid})
    try:
        with service.clients.bind(client_id):
            yield
    finally:
        BROWSER.reset(token)


async def _report(app: AppService, client_id: str, **args):
    with signed_in(app, client_id):
        return await app.dispatch(
            'client.preferences.report',
            {'generation': 1, 'revision': 1, 'values': {}, 'status': 'ready', **args},
            origin='ui',
        )


async def _agent(app: AppService, action: str, **args):
    return await app.app_bridge('dispatch', {'action': 'client.preferences.' + action, 'args': args}, session_id(app))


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
    with signed_in(app, client_id):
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
        'enterReturnKey': 'automatic',
        'sendScrollBehavior': 'pin',
        'chatWidth': 'fixed',
        'chatWidthPercent': 100,
    })
    assert ready['accepted'] is True
    assert ready['result']['reported'] is True
    assert ready['result']['values']['enterReturnKey'] == 'automatic'
    assert ready['result']['values']['sendScrollBehavior'] == 'pin'
    _drain(q_a)
    _drain(q_b)

    # Agent reads Browser A preferences through app_bridge.
    read_res = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a', 'keys': ['enterReturnKey', 'sendScrollBehavior']}},
        sid,
    )
    assert read_res['accepted'] is True
    assert read_res['result']['values'] == {'enterReturnKey': 'automatic', 'sendScrollBehavior': 'pin'}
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
                    'sendScrollBehavior': 'follow',
                    'chatWidth': 'percentage',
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
        'sendScrollBehavior': 'follow',
        'chatWidth': 'percentage',
        'chatWidthPercent': 85,
    }
    assert set(cmd['storageKeys']) == {
        'amplifier.composer.returnKey.v1',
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
    with signed_in(app, 'browser-a'):
        ack = await app.dispatch(
            'client.preferences.report',
            {
                'clientId': 'browser-a',
                'generation': 1,
                'revision': 2,
                'storageVersion': 'v2',
                'values': {
                    'enterReturnKey': 'newline',
                    'sendScrollBehavior': 'follow',
                    'chatWidth': 'percentage',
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
    assert ack_pushed_a[-1]['clientPreferences']['values']['sendScrollBehavior'] == 'follow'

    # Subsequent agent read sees the confirmed values and cleared pending command.
    after_read = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a'}},
        sid,
    )
    assert after_read['result']['values']['enterReturnKey'] == 'newline'
    assert after_read['result']['values']['sendScrollBehavior'] == 'follow'
    assert after_read['result']['values']['chatWidth'] == 'percentage'
    assert after_read['result']['values']['chatWidthPercent'] == 85
    assert after_read['result']['revision'] == 2
    assert after_read['result']['command'] is None


async def test_browser_local_preferences_isolation_between_clients(app):
    """Updates to browser-a never mutate browser-b."""
    sid = session_id(app)
    await _report_ready(app, 'browser-a', {'enterReturnKey': 'automatic', 'sendScrollBehavior': 'pin'})
    await _report_ready(app, 'browser-b', {'enterReturnKey': 'automatic', 'sendScrollBehavior': 'pin'})

    upd = await app.app_bridge(
        'dispatch',
        {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'enterReturnKey': 'newline'}}},
        sid,
    )
    cmd_id = upd['result']['command']['id']
    with signed_in(app, 'browser-a'):
        await app.dispatch(
            'client.preferences.report',
            {'clientId': 'browser-a', 'generation': 1, 'revision': 2, 'values': {'enterReturnKey': 'newline'}, 'commandId': cmd_id, 'status': 'stored'},
            origin='ui',
        )

    read_a = await app.app_bridge('dispatch', {'action': 'client.preferences.read', 'args': {'clientId': 'browser-a'}}, sid)
    read_b = await app.app_bridge('dispatch', {'action': 'client.preferences.read', 'args': {'clientId': 'browser-b'}}, sid)
    assert read_a['result']['values']['enterReturnKey'] == 'newline'
    assert read_b['result']['values']['enterReturnKey'] == 'automatic'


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

    # Values the shipped client never stores, and invented keys.
    for patch in ({'dictationVisibility': True}, {'sendScrollBehavior': 'bottom'}, {'chatWidth': 'custom'},
                  {'navigationStarts': 'collapsed'}, {'chatWidthPixels': 479}, {'dictationEnabled': True}):
        with pytest.raises(AppError) as exc_invented:
            await _agent(app, 'update', clientId='browser-a', patch=patch)
        assert exc_invented.value.status == 400, patch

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
        {'action': 'client.preferences.update', 'args': {'clientId': 'browser-a', 'patch': {'sendScrollBehavior': 'follow'}}},
        sid,
    )
    cmd_id = upd['result']['command']['id']
    with signed_in(app, 'browser-b'):
        with pytest.raises(AppError) as exc_wrong_ack:
            await app.dispatch(
                'client.preferences.report',
                {'clientId': 'browser-b', 'generation': 1, 'revision': 2, 'values': {'sendScrollBehavior': 'follow'}, 'commandId': cmd_id, 'status': 'stored'},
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
        cookie = f'{SESSION_COOKIE}={new_session(web_app["session_secret"])}'
        signed_in_headers = {'Authorization': '', 'Cookie': cookie}
        # The control token is not a browser, even when it names an attached client.
        res_bearer = await client.post(
            '/api/actions',
            headers={'X-Amplifier-Client': 'browser-a'},
            json={'action': 'client.preferences.report', 'args': {
                'generation': 1, 'revision': 1, 'values': {'enterReturnKey': 'send'}, 'status': 'ready'}},
        )
        assert res_bearer.status == 403
        # Legit bound signed-in browser HTTP report succeeds.
        res_ok = await client.post(
            '/api/actions',
            headers={'X-Amplifier-Client': 'browser-a', **signed_in_headers},
            json={
                'action': 'client.preferences.report',
                'args': {
                    'clientId': 'browser-a',
                    'generation': 1,
                    'revision': 1,
                    'storageVersion': 'v1',
                    'values': {'enterReturnKey': 'automatic', 'sendScrollBehavior': 'pin'},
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
            headers=signed_in_headers,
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
            headers={'X-Amplifier-Client': 'browser-b', **signed_in_headers},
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
        with signed_in(service, 'browser-a'):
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
        assert read['result']['values']['enterReturnKey'] == 'automatic'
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


async def test_unreported_browser_values_are_null_not_host_defaults(app):
    read = (await _agent(app, 'read', clientId='browser-a'))['result']
    assert read['values'] is None
    assert read['reported'] is False
    assert read['availability'] == 'awaiting_client_report'
    assert 'client-side preference bridge support' in read['note']
    assert read['defaults'] == DEFAULTS
    with app.clients.bind('browser-a'):
        assert app.get_state()['clientPreferences']['values'] is None


@pytest.mark.parametrize('report', [
    {'status': 'failed', 'error': 'Storage unavailable'},
    {'status': 'ready', 'values': {}},
])
async def test_failed_or_empty_initial_report_does_not_count_as_reported(app, report):
    result = (await _report(app, 'browser-a', **report))['result']
    assert result['reported'] is False and result['values'] is None
    assert result['lastError'] == report.get('error')
    with pytest.raises(AppError) as refused:
        await _agent(app, 'update', clientId='browser-a', patch={'enterReturnKey': 'send'})
    assert refused.value.code == 'client_preferences_unreported'


@pytest.mark.parametrize('report', [
    {'status': 'failed', 'error': 'Storage unavailable'},
    {'status': 'ready', 'values': {}},
    {'status': 'stored', 'values': {'enterReturnKey': 'send'}},  # Not a ready observation, no command.
])
async def test_failed_or_empty_report_after_ready_invalidates_until_a_fresh_ready_report(app, report):
    await _report_ready(app, 'browser-a', revision=3)
    result = (await _report(app, 'browser-a', revision=4, **report))['result']
    assert result['reported'] is False and result['values'] is None
    assert result['lastError'] == report.get('error')

    read = (await _agent(app, 'read', clientId='browser-a'))['result']
    assert read['reported'] is False and read['values'] is None
    assert read['connected'] is True and read['availability'] == 'awaiting_client_report'
    with app.clients.bind('browser-a'):
        assert app.get_state()['clientPreferences']['values'] is None
    with pytest.raises(AppError) as refused:
        await _agent(app, 'update', clientId='browser-a', patch={'enterReturnKey': 'send'})
    assert refused.value.status == 409 and refused.value.code == 'client_preferences_unreported'

    # A delayed report from before the failed observation is not a fresh one.
    with pytest.raises(AppError) as delayed:
        await _report_ready(app, 'browser-a', revision=3)
    assert delayed.value.code == 'stale_revision'

    fresh = (await _report(app, 'browser-a', revision=5, values={'canvasStarts': 'open'}))['result']
    assert fresh['reported'] is True and fresh['availability'] == 'reported_live'
    assert fresh['lastError'] is None
    # Nothing cached from before the failed observation comes back.
    assert fresh['values'] == {**{key: None for key in PREFERENCE_SPECS}, 'canvasStarts': 'open'}
    update = await _agent(app, 'update', clientId='browser-a', patch={'enterReturnKey': 'send'})
    assert update['result']['status'] == 'awaiting-storage'


async def test_only_observed_values_are_returned_and_a_new_document_starts_clean(app):
    await _report_ready(app, 'browser-a')
    result = (await _report(app, 'browser-a', generation=2, values={'enterReturnKey': 'send'}))['result']
    assert result['values'] == {**{key: None for key in PREFERENCE_SPECS}, 'enterReturnKey': 'send'}
    assert result['availability'] == 'reported_live'


async def test_session_only_subscription_is_not_a_live_browser_stream(app):
    await _report_ready(app, 'browser-a')
    app.unsubscribe(app._test_queues['browser-a'])
    with app.clients.bind('browser-a'):
        session_queue = app.subscribe(session_id=session_id(app))
    try:
        read = (await _agent(app, 'read', clientId='browser-a'))['result']
        assert read['connected'] is False and read['availability'] == 'reported_disconnected'
        with pytest.raises(AppError) as refused_update:
            await _agent(app, 'update', clientId='browser-a', patch={'enterReturnKey': 'send'})
        assert refused_update.value.code == 'client_disconnected'
        with pytest.raises(AppError) as refused_report:
            await _report(app, 'browser-a', revision=2, values=dict(DEFAULTS))
        assert refused_report.value.code == 'client_disconnected'
        assert session_queue.empty()
    finally:
        app.unsubscribe(session_queue)


async def test_acknowledgement_needs_every_patched_value_observed_in_the_command_generation(app):
    await _report_ready(app, 'browser-a')
    # The cached value already equals the patch; that is not evidence of a write.
    patch = {'enterReturnKey': 'automatic', 'canvasStarts': 'open'}
    command = (await _agent(app, 'update', clientId='browser-a', patch=patch))['result']['command']
    ack = {'revision': 2, 'commandId': command['id'], 'status': 'stored'}
    for values in ({}, {'canvasStarts': 'open'}):
        with pytest.raises(AppError) as unconfirmed:
            await _report(app, 'browser-a', values=values, **ack)
        assert unconfirmed.value.code == 'unconfirmed_preference_values'
    with pytest.raises(AppError) as other_document:
        await _report(app, 'browser-a', generation=2, values=patch, **ack)
    assert other_document.value.code == 'stale_command_generation'
    read = (await _agent(app, 'read', clientId='browser-a'))['result']
    assert read['command']['id'] == command['id'] and read['values']['canvasStarts'] == 'layout'
    result = (await _report(app, 'browser-a', values=patch, **ack))['result']
    assert result['stored'] is True and result['values']['canvasStarts'] == 'open'


async def test_report_requires_a_signed_in_browser_that_owns_the_client(app):
    args = {'generation': 1, 'revision': 1, 'values': dict(DEFAULTS), 'status': 'ready'}
    with app.clients.bind('browser-a'):
        with pytest.raises(AppError) as anonymous:
            await app.dispatch('client.preferences.report', args, origin='ui')
    assert anonymous.value.code == 'browser_report_only'
    with signed_in(app, 'browser-a', valid=False):
        with pytest.raises(AppError) as expired:
            await app.dispatch('client.preferences.report', args, origin='ui')
    assert expired.value.code == 'browser_report_only'
    app.clients.records['browser-a']['deviceOwner'] = 'paired-device'
    with pytest.raises(AppError) as device:
        await _report(app, 'browser-a', values=dict(DEFAULTS))
    assert device.value.code == 'client_ownership'
    assert (await _agent(app, 'read', clientId='browser-a'))['result']['reported'] is False


async def test_paired_device_client_projects_no_client_preferences(app):
    """Paired-device clients cannot report browser localStorage and get clientPreferences: None."""
    app.clients.attach('paired-web', kind='web', device='paired-device')
    assert app.client_preferences.project('paired-web') is None
    with app.clients.bind('paired-web'):
        assert app.get_state()['clientPreferences'] is None


async def test_http_projection_gates_client_preferences_by_browser_reportability(authenticated_client, tmp_path):
    """Bearer-authenticated web clients get clientPreferences: None; signed-in cookie browsers get the full bridge projection."""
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
    await service.dispatch('session.create', {'title': 'Projection gate test'})
    client = await authenticated_client(web_app)
    cookie = f'{SESSION_COOKIE}={new_session(web_app["session_secret"])}'
    signed_in_headers = {'Authorization': '', 'Cookie': cookie}

    # 1. Bearer-token HTTP client attaching, reading /api/state, and opening /api/events/ws gets clientPreferences: None.
    bearer_attach = await client.post('/api/clients/attach', json={'clientId': 'bearer-web', 'kind': 'web', 'protocolVersion': 1})
    assert bearer_attach.status == 200
    bearer_attach_body = await bearer_attach.json()
    assert bearer_attach_body['state']['clientPreferences'] is None
    assert 'browserReportable' not in service.clients.records['bearer-web']

    bearer_state = await client.get('/api/state', headers={'X-Amplifier-Client': 'bearer-web'})
    assert bearer_state.status == 200
    assert (await bearer_state.json())['clientPreferences'] is None

    async with client.ws_connect('/api/events/ws?clientId=bearer-web') as ws:
        frame = await ws.receive_json()
        assert frame['event'] == 'state'
        assert frame['data']['clientPreferences'] is None

    # 2. Signed-in cookie browser attaching, reading /api/state, opening /api/events/ws, and reporting succeeds.
    cookie_attach = await client.post(
        '/api/clients/attach',
        headers=signed_in_headers,
        json={'clientId': 'cookie-web', 'kind': 'web', 'protocolVersion': 1},
    )
    assert cookie_attach.status == 200
    cookie_attach_body = await cookie_attach.json()
    assert cookie_attach_body['state']['clientPreferences']['clientId'] == 'cookie-web'
    assert cookie_attach_body['state']['clientPreferences']['reported'] is False
    assert cookie_attach_body['state']['clientPreferences']['values'] is None
    assert 'browserReportable' not in service.clients.records['cookie-web']

    cookie_state = await client.get('/api/state', headers={'X-Amplifier-Client': 'cookie-web', **signed_in_headers})
    assert cookie_state.status == 200
    assert (await cookie_state.json())['clientPreferences']['clientId'] == 'cookie-web'

    async with client.ws_connect('/api/events/ws?clientId=cookie-web', headers=signed_in_headers) as ws:
        frame = await ws.receive_json()
        assert frame['event'] == 'state'
        assert frame['data']['clientPreferences']['clientId'] == 'cookie-web'

        report = await client.post(
            '/api/actions',
            headers={'X-Amplifier-Client': 'cookie-web', **signed_in_headers},
            json={
                'action': 'client.preferences.report',
                'args': {
                    'clientId': 'cookie-web',
                    'generation': 1,
                    'revision': 1,
                    'storageVersion': 'v1',
                    'values': {'enterReturnKey': 'send', 'sendScrollBehavior': 'follow'},
                    'status': 'ready',
                },
            },
        )
        assert report.status == 200
        report_body = await report.json()
        assert report_body['accepted'] is True
        assert report_body['result']['reported'] is True
        assert report_body['result']['values']['enterReturnKey'] == 'send'
        observed_prefs = None
        for _ in range(5):
            pushed = await ws.receive_json(timeout=2)
            if pushed.get('event') == 'state' and (pushed['data'].get('clientPreferences') or {}).get('reported'):
                observed_prefs = pushed['data']['clientPreferences']
                break
        assert observed_prefs is not None
        assert observed_prefs['values']['enterReturnKey'] == 'send'

    # 3. Switching auth context on an existing client does not leak or poison cached snapshots.
    downgraded = await client.get('/api/state', headers={'X-Amplifier-Client': 'cookie-web'})
    assert downgraded.status == 200
    assert (await downgraded.json())['clientPreferences'] is None
    restored = await client.get('/api/state', headers={'X-Amplifier-Client': 'cookie-web', **signed_in_headers})
    assert restored.status == 200
    assert (await restored.json())['clientPreferences']['values']['enterReturnKey'] == 'send'
    assert 'browserReportable' not in service.clients.records['cookie-web']


async def test_overlapping_bearer_ws_and_cookie_http_never_leaks_client_preferences(authenticated_client, tmp_path):
    """Concurrent cookie HTTP/WS activity for the same clientId never leaks clientPreferences onto an open Bearer WebSocket."""
    import asyncio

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
    await service.dispatch('session.create', {'title': 'Overlap test'})
    sid = session_id(service)
    client = await authenticated_client(web_app)
    cookie = f'{SESSION_COOKIE}={new_session(web_app["session_secret"])}'
    signed_in_headers = {'Authorization': '', 'Cookie': cookie}

    attach = await client.post('/api/clients/attach', json={'clientId': 'shared-web', 'kind': 'web', 'protocolVersion': 1})
    assert attach.status == 200
    assert (await attach.json())['state']['clientPreferences'] is None
    assert 'browserReportable' not in service.clients.records['shared-web']

    async def _drain_ws(ws):
        frames = []
        while True:
            try:
                frames.append(await ws.receive_json(timeout=0.15))
            except (TimeoutError, asyncio.TimeoutError):
                break
        return frames

    async with client.ws_connect('/api/events/ws?clientId=shared-web') as bearer_ws:
        initial_bearer = await bearer_ws.receive_json(timeout=2)
        assert initial_bearer['event'] == 'state'
        assert initial_bearer['data']['clientPreferences'] is None

        # A Bearer-only WebSocket does not count as an eligible browser-preferences stream.
        read_bearer_only = await service.app_bridge(
            'dispatch',
            {'action': 'client.preferences.read', 'args': {'clientId': 'shared-web'}},
            sid,
        )
        assert read_bearer_only['result']['connected'] is False

        # Concurrent cookie-authenticated HTTP /api/state for the SAME clientId gets full clientPreferences,
        # without flipping any shared field on the client record.
        cookie_state = await client.get('/api/state', headers={'X-Amplifier-Client': 'shared-web', **signed_in_headers})
        assert cookie_state.status == 200
        cookie_state_body = await cookie_state.json()
        assert isinstance(cookie_state_body['clientPreferences'], dict)
        assert cookie_state_body['clientPreferences']['clientId'] == 'shared-web'
        assert 'browserReportable' not in service.clients.records['shared-web']

        # Open a concurrent cookie WebSocket for the same clientId, report preferences,
        # queue a preference command push, and trigger both shared and client-local broadcasts.
        async with client.ws_connect('/api/events/ws?clientId=shared-web', headers=signed_in_headers) as cookie_ws:
            initial_cookie = await cookie_ws.receive_json(timeout=2)
            assert initial_cookie['event'] == 'state'
            assert initial_cookie['data']['clientPreferences']['clientId'] == 'shared-web'

            report = await client.post(
                '/api/actions',
                headers={'X-Amplifier-Client': 'shared-web', **signed_in_headers},
                json={
                    'action': 'client.preferences.report',
                    'args': {
                        'clientId': 'shared-web',
                        'generation': 1,
                        'revision': 1,
                        'storageVersion': 'v1',
                        'values': {'enterReturnKey': 'send', 'sendScrollBehavior': 'follow'},
                        'status': 'ready',
                    },
                },
            )
            assert report.status == 200
            assert (await report.json())['result']['reported'] is True

            # Queue a preference command push targeting shared-web.
            cmd_res = await service.app_bridge(
                'dispatch',
                {
                    'action': 'client.preferences.update',
                    'args': {
                        'clientId': 'shared-web',
                        'patch': {'enterReturnKey': 'newline'},
                        'expectedRevision': 1,
                        'expectedStorageVersion': 'v1',
                        'generation': 1,
                    },
                },
                sid,
            )
            assert cmd_res['accepted'] is True
            command_id = cmd_res['result']['command']['id']

            # Trigger a shared state broadcast via cookie HTTP /api/actions.
            broadcast = await client.post(
                '/api/actions',
                headers={'X-Amplifier-Client': 'shared-web', **signed_in_headers},
                json={'action': 'session.create', 'args': {'title': 'Broadcast check'}},
            )
            assert broadcast.status == 200
            broadcast_body = await broadcast.json()
            assert broadcast_body['state']['clientPreferences']['command']['id'] == command_id

            # Trigger a client-local presentation broadcast via cookie HTTP /api/actions.
            local_view = await client.post(
                '/api/actions',
                headers={'X-Amplifier-Client': 'shared-web', **signed_in_headers},
                json={'action': 'view.update', 'args': {'patch': {'navExpanded': True}}},
            )
            assert local_view.status == 200
            assert (await local_view.json())['state']['clientPreferences']['command']['id'] == command_id

            # Trigger a shared broadcast from a Bearer HTTP /api/actions request:
            # its HTTP response and Bearer WS stay masked, while the Cookie WS still keeps clientPreferences.
            bearer_action = await client.post(
                '/api/actions',
                headers={'X-Amplifier-Client': 'shared-web'},
                json={'action': 'session.rename', 'args': {'id': sid, 'title': 'Renamed by bearer'}},
            )
            assert bearer_action.status == 200
            assert (await bearer_action.json())['state']['clientPreferences'] is None

            bearer_frames = await _drain_ws(bearer_ws)
            cookie_frames = await _drain_ws(cookie_ws)

            # Confirm the Bearer WebSocket genuinely received pushed broadcast frames,
            # and NEVER received a non-None clientPreferences on ANY of them.
            bearer_state_frames = [f for f in bearer_frames if f.get('event') == 'state']
            assert len(bearer_state_frames) >= 2
            assert all(f['data']['clientPreferences'] is None for f in bearer_state_frames)

            # Confirm the Cookie WebSocket received pushed frames with the reported values + pending command,
            # including after the Bearer HTTP broadcast.
            cookie_state_frames = [f for f in cookie_frames if f.get('event') == 'state']
            assert len(cookie_state_frames) >= 2
            assert all(isinstance(f['data']['clientPreferences'], dict) for f in cookie_state_frames)
            assert any((f['data']['clientPreferences'].get('command') or {}).get('id') == command_id for f in cookie_state_frames)
            assert cookie_state_frames[-1]['data']['clientPreferences']['command']['id'] == command_id

    # Subscriptions clean up queue_browser_reportable entries on disconnect.
    for _ in range(50):
        if not service.queues:
            break
        await asyncio.sleep(0.02)
    assert service.queue_browser_reportable == {}
    assert 'browserReportable' not in service.clients.records['shared-web']
