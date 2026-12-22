"""Tests for U-2: locality-safe computer resolution and per-client defaults."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.computer_resolution import is_host_computer
from amplifier_web.errors import AppError
from amplifier_web.runtime_worker import Worker
from amplifier_web.service import ACTION_POLICIES, AppService
from amplifier_web.smart_tools import SmartToolsManager
from test_runtime_worker import coordinator


def _add_reach_row(
    app: AppService,
    device_id: str,
    *,
    name: str,
    reach_local: bool,
    connection_state: str = 'ready',
    managed_browser_only: bool = False,
    verified_id: str | None = None,
    access_mode: str = 'full-computer',
):
    row = {
        'id': device_id,
        'name': name,
        'transport': 'stdio',
        'command': '/usr/bin/true',
        'args': ['--local', 'mcp'] if reach_local else ['--device', device_id, 'mcp'],
        'env': {},
        'headers': {},
        'url': None,
        'auth': 'environment',
        'integration': 'amplifier-reach',
        'reachDevice': '' if reach_local else device_id,
        'reachLocal': reach_local,
        'status': connection_state,
        'connectionState': connection_state,
        'tools': [
            {'name': 'amplifier_reach_call'},
            {'name': 'amplifier_reach_interrupt'},
            {'name': 'amplifier_reach_methods'},
        ],
    }
    if managed_browser_only:
        row['managedBrowserOnly'] = True
    app.smart_tools.state['servers'] = [
        item for item in app.smart_tools.state['servers'] if item['id'] != device_id
    ] + [row]
    if verified_id is not None:
        app.computers.readiness[device_id] = {
            'ready': connection_state == 'ready',
            'status': 'ready' if connection_state == 'ready' else 'offline',
            'device': {'device_id': verified_id, 'access_mode': access_mode},
            'issues': [],
        }
    return row


@pytest.fixture
async def env(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    if app.smart_tools is None:
        app.smart_tools = SmartToolsManager(app)
    await app.dispatch('session.create', {})
    sid = app.state['selectedSessionId']

    for cid, remote, host, ua in (
        ('local-client', '127.0.0.1', '127.0.0.1:8765', 'Mozilla/5.0 (X11; Linux x86_64)'),
        ('remote-client', '100.64.0.12', 'thinkstation.ts.net:8765', 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'),
        ('other-remote', '100.64.0.19', 'thinkstation.ts.net:8765', 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'),
    ):
        app.clients.attach(cid)
        app.clients.observe_transport(cid, remote=remote, host=host, user_agent=ua)
        with app.clients.bind(cid):
            app.subscribe()

    _add_reach_row(app, 'host-computer', name='ThinkStation', reach_local=True, verified_id='verified-host-1')
    _add_reach_row(app, 'macbook-computer', name='MacBook Pro', reach_local=False, verified_id='verified-mac-1')
    _add_reach_row(
        app,
        'offline-computer',
        name='Offline Desktop',
        reach_local=False,
        connection_state='disconnected',
        verified_id='verified-offline-1',
    )

    def make_bridge(client_ids, input_bindings=None, runtime_birth_client='local-client'):
        worker = Worker()
        worker.session = SimpleNamespace(coordinator=coordinator(sid))
        if input_bindings is None:
            ids = [f'in-{idx}' for idx in range(len(client_ids))]
            worker.context_inputs = ids
            worker.context_bindings = {iid: {'clientId': cid, 'targets': []} for iid, cid in zip(ids, client_ids)}
        else:
            ids = [row['inputId'] for row in input_bindings]
            worker.context_inputs = ids
            worker.context_bindings = {
                row['inputId']: {'clientId': row.get('clientId'), 'targets': []}
                for row in input_bindings
            }
        worker.runtime = SimpleNamespace(generation={'id': 'gen-1', 'input_ids': ids})

        async def raw_bridge(operation, args):
            with app.clients.bind(runtime_birth_client):
                return await app.app_bridge(operation, args, sid)

        worker.bridge = raw_bridge
        return worker.app_access_bridge(worker.session.coordinator)

    yield app, sid, make_bridge
    for q in list(app.queues):
        app.unsubscribe(q)
    await app.close()


async def test_remote_origin_refuses_host_default_and_lists_only_ready_authorized_computers(env, monkeypatch):
    app, sid, make_bridge = env
    app.computers._guest_bridges['sandbox-disp-1'] = SimpleNamespace(device_id='sandbox-disp-1')
    called = []
    monkeypatch.setattr(app.computers, 'call', AsyncMock(side_effect=lambda *a, **k: called.append((a, k))))

    with pytest.raises(AppError) as err:
        await make_bridge(['remote-client'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})

    assert err.value.status == 409
    assert err.value.code == 'computer_not_selected'
    assert not called
    assert err.value.receipt == {
        'reason': 'client',
        'readyComputers': [
            {'id': 'host-computer', 'name': 'ThinkStation'},
            {'id': 'macbook-computer', 'name': 'MacBook Pro'},
        ],
        'linkComputerGuidance': False,
    }
    assert 'Offline Desktop' not in str(err.value)
    assert 'sandbox-disp-1' not in str(err.value)


async def test_remote_origin_with_no_linked_computers_guides_link_computer(env):
    app, sid, make_bridge = env
    app.smart_tools.state['servers'] = []
    with pytest.raises(AppError) as err:
        await make_bridge(['remote-client'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'
    assert 'Link computer' in str(err.value)
    assert err.value.receipt['readyComputers'] == []
    assert err.value.receipt['linkComputerGuidance'] is True


async def test_local_origin_defaults_to_sole_host_computer_and_refuses_when_two_host_computers_ready(env, monkeypatch):
    app, sid, make_bridge = env
    monkeypatch.setattr(
        app.computers,
        'call',
        AsyncMock(return_value={'structuredContent': {'targets': [{'id': 'tab-1', 'kind': 'browser', 'title': 'Home'}]}}),
    )

    local_bridge = make_bridge(['local-client'])
    res = await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert res['result']['deviceId'] == 'host-computer'
    assert sid not in app.computers.selections

    _add_reach_row(
        app,
        'host-separate-browser',
        name='Separate browser',
        reach_local=True,
        managed_browser_only=True,
        verified_id='verified-sep-1',
        access_mode='browser-only',
    )
    assert is_host_computer(app.computers, app.smart_tools._server('host-separate-browser'))
    with pytest.raises(AppError) as err:
        await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'
    assert {row['id'] for row in err.value.receipt['readyComputers']} == {
        'host-computer',
        'host-separate-browser',
        'macbook-computer',
    }


async def test_default_resolved_call_and_target_select_do_not_pin_host_across_local_to_remote_switch(env, monkeypatch):
    app, sid, make_bridge = env

    async def fake_tool(identity, name, arguments, **kwargs):
        return {'structuredContent': {'ok': True, 'target': {'id': 'tab-99', 'kind': 'browser', 'title': 'Docs'}}}

    monkeypatch.setattr(app.computers, 'tool', fake_tool)

    local_bridge = make_bridge(['local-client'])
    call_res = await local_bridge(
        'dispatch',
        {
            'action': 'computers.call',
            'args': {
                'sessionId': sid,
                'name': 'amplifier_reach_call',
                'arguments': {'method': 'browser.observe', 'params': {'target': {'id': 'tab-99', 'kind': 'browser'}}},
            },
        },
    )
    assert call_res['accepted']
    assert sid not in app.computers.selections

    await local_bridge(
        'dispatch',
        {'action': 'computers.select', 'args': {'sessionId': sid, 'target': {'id': 'tab-99', 'kind': 'browser'}}},
    )
    assert app.computers.selections[sid].get('defaultResolved') is True

    with pytest.raises(AppError) as err:
        await make_bridge(['remote-client'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'


async def test_conflicting_disconnected_post_restart_and_peer_origins_refuse_host_default(env, monkeypatch):
    app, sid, make_bridge = env
    monkeypatch.setattr(app.computers, 'call', AsyncMock(return_value={'structuredContent': {'targets': []}}))

    with pytest.raises(AppError) as err:
        await make_bridge(['local-client', 'remote-client'])(
            'dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}
        )
    assert err.value.code == 'computer_not_selected'
    assert err.value.receipt['reason'] == 'conflicting'

    session = app._session(sid)
    app._message(session, 'user', 'Check browser', 'peer', inputId='peer-in-1', inputOrigin='peer')
    peer_bridge = make_bridge([], input_bindings=[{'inputId': 'peer-in-1', 'clientId': 'local-client'}])
    with pytest.raises(AppError) as err:
        await peer_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'
    assert err.value.receipt['reason'] == 'peer'

    for q in list(app.queues):
        if app.queue_clients.get(q) == 'local-client':
            app.unsubscribe(q)
    local_bridge = make_bridge(['local-client'])
    with pytest.raises(AppError) as err:
        await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'

    with app.clients.bind('local-client'):
        app.subscribe()
    app.clients.clear_transport_metadata()
    with pytest.raises(AppError) as err:
        await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'


async def test_explicit_device_and_conversation_selection_work_for_host_targets_and_never_substitute_unavailable(env, monkeypatch):
    app, sid, make_bridge = env
    monkeypatch.setattr(
        app.computers,
        'call',
        AsyncMock(return_value={'structuredContent': {'targets': [{'id': 'tab-1', 'kind': 'browser', 'title': 'OK'}]}}),
    )

    remote_bridge = make_bridge(['remote-client'])
    res = await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid, 'deviceId': 'host-computer'}})
    assert res['result']['deviceId'] == 'host-computer'
    assert sid not in app.computers.selections

    await app.dispatch('computers.select', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    assert app.computers.selections[sid] == {'deviceId': 'macbook-computer', 'explicit': True}
    assert (await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}))['result']['deviceId'] == 'macbook-computer'
    assert (await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid, 'deviceId': 'host-computer'}}))['result']['deviceId'] == 'host-computer'
    assert app.computers.selections[sid] == {'deviceId': 'macbook-computer', 'explicit': True}

    app.smart_tools.state['servers'] = [row for row in app.smart_tools.state['servers'] if row['id'] != 'macbook-computer']
    with pytest.raises(AppError, match='no longer connected'):
        await make_bridge(['local-client'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})

    # Legacy pre-U-2 saved {'deviceId': host, 'target': ...} without explicit=True must NOT pin the host for remote clients,
    # even after a local computers.call or computers.preview runs on that same conversation!
    app.computers.selections[sid] = {'deviceId': 'host-computer', 'target': {'id': 'old-tab', 'kind': 'browser'}}
    monkeypatch.setattr(
        app.computers,
        'tool',
        AsyncMock(return_value={'structuredContent': {'ok': True, 'target': {'id': 'old-tab', 'kind': 'browser'}}}),
    )
    local_bridge = make_bridge(['local-client'])
    await local_bridge(
        'dispatch',
        {
            'action': 'computers.call',
            'args': {
                'sessionId': sid,
                'name': 'amplifier_reach_call',
                'arguments': {'method': 'browser.observe', 'params': {'target': {'id': 'old-tab', 'kind': 'browser'}}},
            },
        },
    )
    assert app.computers.selections[sid].get('explicit') is not True
    with pytest.raises(AppError) as err:
        await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'


async def test_per_client_default_is_owner_only_scoped_to_client_and_distinct_from_composer(env, monkeypatch):
    app, sid, make_bridge = env
    assert ACTION_POLICIES['computers.setClientDefault']['access'] == 'caller_controlled'
    monkeypatch.setattr(
        app.computers,
        'call',
        AsyncMock(return_value={'structuredContent': {'targets': [{'id': 'mac-tab', 'kind': 'browser', 'title': 'Mac'}]}}),
    )

    remote_bridge = make_bridge(['remote-client'])
    with pytest.raises(AppError) as err:
        await remote_bridge(
            'dispatch',
            {'action': 'computers.setClientDefault', 'args': {'sessionId': sid, 'deviceId': 'macbook-computer'}},
        )
    assert err.value.status == 403

    _add_reach_row(app, 'unverified-peer', name='Unverified', reach_local=False, verified_id=None)
    with app.clients.bind('remote-client'), pytest.raises(AppError) as err:
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'unverified-peer'}, origin='ui')
    assert err.value.code == 'computer_unverified'

    with app.clients.bind('remote-client'):
        set_res = await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
        assert set_res['result']['clientDefaultDeviceId'] == 'macbook-computer'
        assert app.computers.project(sid)['clientDefaultDeviceId'] == 'macbook-computer'
    assert sid not in app.computers.selections

    assert (await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}))['result']['deviceId'] == 'macbook-computer'
    with pytest.raises(AppError) as err:
        await make_bridge(['other-remote'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.code == 'computer_not_selected'

    app.clients.attach('remote-client-resumed', resume='remote-client')
    with app.clients.bind('remote-client-resumed'):
        app.subscribe()
    assert (await make_bridge(['remote-client-resumed'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}))['result']['deviceId'] == 'macbook-computer'

    with app.clients.bind('remote-client'):
        cleared = await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': None}, origin='ui')
        assert cleared['result']['clientDefaultDeviceId'] is None
        assert 'defaultComputer' not in app.clients.records['remote-client']


async def test_per_client_default_permanently_invalidated_on_unlink_revoke_or_replace(env, monkeypatch):
    app, sid, make_bridge = env
    monkeypatch.setattr(app.computers, 'call', AsyncMock(return_value={'structuredContent': {'targets': []}}))
    remote_bridge = make_bridge(['remote-client'])
    local_bridge = make_bridge(['local-client'])

    # 1) Unlink via smartTools.remove writes durable tombstone; re-linking NEVER restores it, and local-client NEVER falls back to host (even across repeated calls!).
    with app.clients.bind('local-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    await app.smart_tools.execute('smartTools.remove', {'id': 'macbook-computer'})
    assert app.clients.records['local-client']['defaultComputer']['status'] == 'invalidated'
    _add_reach_row(app, 'macbook-computer', name='MacBook Pro', reach_local=False, verified_id='verified-mac-1')
    for _ in range(2):
        with pytest.raises(AppError) as err:
            await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
        assert err.value.code == 'computer_not_selected'
        assert err.value.receipt['reason'] == 'client_default_invalidated'
    # Explicit owner clear restores ordinary behavior.
    with app.clients.bind('local-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': None}, origin='ui')
    assert (await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}))['result']['deviceId'] == 'host-computer'

    # 2) Real Reach MCP revocation error shape (isError with text-only content) during probe_readiness
    # tombstones association AND marks readiness revoked so the computer is excluded from readyComputers.
    with app.clients.bind('local-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    revoked_mcp = {'isError': True, 'content': [{'type': 'text', 'text': 'unauthorized: connection revoked by peer'}]}
    monkeypatch.setattr(app.smart_tools, 'call_tool', AsyncMock(return_value=revoked_mcp))
    with pytest.raises(AppError):
        await app.computers.probe_readiness('macbook-computer', passive=True)
    assert app.clients.records['local-client']['defaultComputer']['status'] == 'invalidated'
    assert app.computers.readiness['macbook-computer']['ready'] is False
    assert app.computers.readiness['macbook-computer']['status'] == 'revoked'
    with pytest.raises(AppError) as err:
        await local_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert err.value.receipt['reason'] == 'client_default_invalidated'
    assert 'macbook-computer' not in {row['id'] for row in err.value.receipt['readyComputers']}

    # 2b) Ordinary computers.call error containing web page prose ('401 Unauthorized') confirms readiness
    # passively and must NOT falsely tombstone an active healthy computer's default.
    app.computers.readiness['macbook-computer'] = {
        'ready': True,
        'status': 'ready',
        'device': {'device_id': 'verified-mac-1', 'access_mode': 'full-computer'},
        'issues': [],
    }
    with app.clients.bind('remote-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    monkeypatch.setattr(
        app.computers,
        'tool',
        AsyncMock(return_value={'isError': True, 'content': [{'type': 'text', 'text': 'fetch /api/me returned 401 Unauthorized'}]}),
    )
    monkeypatch.setattr(
        app.computers,
        'probe_readiness',
        AsyncMock(return_value={'ready': True, 'status': 'ready', 'device': {'device_id': 'verified-mac-1'}, 'issues': []}),
    )
    await remote_bridge(
        'dispatch',
        {
            'action': 'computers.call',
            'args': {
                'sessionId': sid,
                'name': 'amplifier_reach_call',
                'arguments': {'method': 'browser.observe', 'params': {}},
            },
        },
    )
    assert app.clients.records['remote-client']['defaultComputer']['status'] == 'active'

    # 3) Verified device_id replacement invalidates permanently.
    with app.clients.bind('remote-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    app.computers.readiness['macbook-computer']['device']['device_id'] = 'verified-mac-REPLACED'
    for _ in range(2):
        with pytest.raises(AppError) as err:
            await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
        assert err.value.receipt['reason'] == 'client_default_invalidated'

    # 4) Caller binary path upgrade preserves valid default AND triggers oauth.forget (never oauth.cancel).
    forget_mock = AsyncMock()
    cancel_mock = AsyncMock()
    monkeypatch.setattr(app.smart_tools.oauth, 'forget', forget_mock)
    monkeypatch.setattr(app.smart_tools.oauth, 'cancel', cancel_mock)
    with app.clients.bind('remote-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    await app.smart_tools.configure({
        'id': 'macbook-computer',
        'name': 'MacBook Pro',
        'command': '/opt/reach-0.6.11/amplifier-reach',
        'args': ['--device', 'macbook-computer', 'mcp'],
        'integration': 'amplifier-reach',
        'reachDevice': 'macbook-computer',
        'reachLocal': False,
    })
    assert forget_mock.await_count == 1
    assert cancel_mock.await_count == 0
    app.smart_tools._server('macbook-computer')['connectionState'] = 'ready'
    assert app.clients.records['remote-client']['defaultComputer']['status'] == 'active'
    assert (await remote_bridge('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}))['result']['deviceId'] == 'macbook-computer'

    await app.smart_tools.configure({
        'id': 'macbook-computer',
        'name': 'MacBook Pro',
        'command': '/opt/reach-0.6.11/amplifier-reach',
        'args': ['--device', 'macbook-replaced', 'mcp'],
        'integration': 'amplifier-reach',
        'reachDevice': 'macbook-replaced',
        'reachLocal': False,
    })
    assert app.clients.records['remote-client']['defaultComputer']['status'] == 'invalidated'


async def test_effective_readiness_excludes_needs_setup_and_project_read_never_mutates(env, monkeypatch):
    app, sid, make_bridge = env
    monkeypatch.setattr(app.computers, 'call', AsyncMock(return_value={'structuredContent': {'targets': []}}))

    # Connected host-separate-browser with ready=False (needs_setup) must NOT cause ambiguity or appear in readyComputers.
    _add_reach_row(
        app,
        'host-needs-setup',
        name='Needs Setup Browser',
        reach_local=True,
        managed_browser_only=True,
        verified_id='verified-ns-1',
    )
    app.computers.readiness['host-needs-setup']['ready'] = False
    app.computers.readiness['host-needs-setup']['status'] = 'needs_setup'

    assert (await make_bridge(['local-client'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}))['result']['deviceId'] == 'host-computer'
    with pytest.raises(AppError) as err:
        await make_bridge(['remote-client'])('dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}})
    assert 'host-needs-setup' not in {row['id'] for row in err.value.receipt['readyComputers']}

    # Read-only project() when smart_tools is temporarily None must NEVER delete or tombstone defaultComputer.
    with app.clients.bind('remote-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
        saved_smart_tools = app.smart_tools
        app.smart_tools = None
        try:
            assert app.computers.project(sid)['clientDefaultDeviceId'] is None
        finally:
            app.smart_tools = saved_smart_tools
        assert app.clients.records['remote-client']['defaultComputer']['status'] == 'active'


async def test_client_default_commit_failure_rolls_back_and_tombstone_survives_restart(tmp_path, monkeypatch):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    app.smart_tools = SmartToolsManager(app)
    await app.dispatch('session.create', {})
    sid = app.state['selectedSessionId']
    app.clients.attach('local-client')
    app.clients.observe_transport('local-client', remote='127.0.0.1', host='127.0.0.1:8765')
    _add_reach_row(app, 'host-computer', name='ThinkStation', reach_local=True, verified_id='v-host')
    _add_reach_row(app, 'macbook-computer', name='MacBook Pro', reach_local=False, verified_id='v-mac')

    # Simulate SQLite commit failure: setClientDefault must fail cleanly and roll back in-memory state.
    real_db = app.db

    class FailingCommitDB:
        def __getattr__(self, name):
            return getattr(real_db, name)

        def commit(self):
            raise RuntimeError('disk full')

    app.db = FailingCommitDB()
    with app.clients.bind('local-client'), pytest.raises(AppError) as err:
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    assert err.value.status == 500
    assert 'defaultComputer' not in app.clients.records['local-client']
    assert 'local-client' in app.clients.dirty
    app.db = real_db

    # Save default, invalidate via unlink, then restart AppService from SQLite -> tombstone persists and blocks host fallback!
    with app.clients.bind('local-client'):
        await app.dispatch('computers.setClientDefault', {'sessionId': sid, 'deviceId': 'macbook-computer'}, origin='ui')
    await app.smart_tools.execute('smartTools.remove', {'id': 'macbook-computer'})
    await app.close()

    restarted = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        restarted.smart_tools = SmartToolsManager(restarted)
        _add_reach_row(restarted, 'host-computer', name='ThinkStation', reach_local=True, verified_id='v-host')
        restarted.clients.observe_transport('local-client', remote='127.0.0.1', host='127.0.0.1:8765')
        with restarted.clients.bind('local-client'):
            restarted.subscribe()
            assert restarted.clients.records['local-client']['defaultComputer']['status'] == 'invalidated'
            with pytest.raises(AppError) as err:
                restarted.computers.selected(sid, {})
            assert err.value.code == 'computer_not_selected'
            assert err.value.receipt['reason'] == 'client_default_invalidated'
    finally:
        for q in list(restarted.queues):
            restarted.unsubscribe(q)
        await restarted.close()


async def test_schedule_creation_locality_allows_local_schedule_default_and_refuses_remote_or_legacy_schedules(env, monkeypatch):
    from test_schedules import Runtime as ScheduleRuntime, attach as attach_schedule_runtime
    app, sid, make_bridge = env
    attach_schedule_runtime(app, ScheduleRuntime(), [1800000000.0])
    await app.dispatch('task.create', {'sessionId': sid, 'expectedRevision': 0, 'objective': 'Run checks'}, command_id='task-1')
    monkeypatch.setattr(
        app.computers,
        'call',
        AsyncMock(return_value={'structuredContent': {'targets': [{'id': 'host-tab', 'kind': 'browser', 'title': 'Host'}]}}),
    )
    spec = {'kind': 'interval', 'timezone': 'UTC', 'startAt': '2030-01-01T00:00:00+00:00', 'intervalSeconds': 3600}

    async def create_schedule(client_id, prompt, cmd_id):
        base = {
            'sessionId': sid,
            'prompt': prompt,
            'spec': spec,
            'kind': 'task',
            'missedRunPolicy': 'skip',
            'notificationPolicy': 'changes',
        }
        with app.clients.bind(client_id):
            prev = await app.dispatch('schedule.preview', base, origin='ui')
            created = await app.dispatch(
                'schedule.create',
                {**base, 'expectedRevision': 0, 'previewHash': prev['result']['previewHash']},
                origin='ui',
                command_id=cmd_id,
            )
            return created['result']['schedule']

    local_sched = await create_schedule('local-client', 'Local check', 'sched-cmd-1')
    assert local_sched['originLocality'] == 'local'
    remote_sched = await create_schedule('remote-client', 'Remote check', 'sched-cmd-2')
    assert remote_sched['originLocality'] == 'remote'

    # Updating a locally-created schedule from a remote browser drops its local originLocality,
    # while updating a remotely-created schedule from a local browser NEVER upgrades it to local!
    update_base = {
        'sessionId': sid,
        'prompt': 'Edited remotely',
        'spec': spec,
        'kind': 'task',
        'missedRunPolicy': 'skip',
        'notificationPolicy': 'changes',
    }
    with app.clients.bind('remote-client'):
        prev = await app.dispatch('schedule.preview', update_base, origin='ui')
        updated = await app.dispatch(
            'schedule.update',
            {**update_base, 'id': local_sched['id'], 'expectedRevision': local_sched['revision'], 'previewHash': prev['result']['previewHash']},
            origin='ui',
            command_id='sched-cmd-3',
        )
    assert updated['result']['schedule']['originLocality'] == 'remote'

    with app.clients.bind('local-client'):
        prev2 = await app.dispatch('schedule.preview', {**update_base, 'prompt': 'Edited locally'}, origin='ui')
        updated_remote = await app.dispatch(
            'schedule.update',
            {**update_base, 'prompt': 'Edited locally', 'id': remote_sched['id'], 'expectedRevision': remote_sched['revision'], 'previewHash': prev2['result']['previewHash']},
            origin='ui',
            command_id='sched-cmd-4',
        )
    assert updated_remote['result']['schedule']['originLocality'] == 'remote'

    session = app._session(sid)
    app._message(session, 'user', 'Local check', 'schedule', inputId='sched-local', inputOrigin='scheduler', scheduledRunId='run-local', scheduleOriginLocality='local')
    res = await make_bridge([], input_bindings=[{'inputId': 'sched-local', 'clientId': None}])(
        'dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}
    )
    assert res['result']['deviceId'] == 'host-computer'

    for iid, run_id, extra in (
        ('sched-remote', 'run-remote', {'scheduleOriginLocality': 'remote'}),
        ('sched-legacy', 'run-legacy', {}),
    ):
        app._message(session, 'user', 'Check', 'schedule', inputId=iid, inputOrigin='scheduler', scheduledRunId=run_id, **extra)
        with pytest.raises(AppError) as err:
            await make_bridge([], input_bindings=[{'inputId': iid, 'clientId': None}])(
                'dispatch', {'action': 'computers.targets', 'args': {'sessionId': sid}}
            )
        assert err.value.code == 'computer_not_selected'
        assert err.value.receipt['reason'] == 'schedule'
