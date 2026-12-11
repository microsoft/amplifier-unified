"""Real local OAuth/MCP identity binding; no external account or token claims."""
import asyncio
from contextlib import asynccontextmanager
import copy
import json
from types import SimpleNamespace
import pytest

from test_smart_tools import manager, Service
from test_connector_lifecycle import authorize, configure_remote, wait_for
from mcp_oauth_server import Fixture, ACCOUNT_URI
from amplifier_web.mcp_account import AccountReviewRequired, parse_result
from amplifier_web.smart_tools import SmartToolsManager


@pytest.fixture
async def remote(request):
    fixture = await Fixture(identity=getattr(request, "param", True)).start()
    yield fixture
    await fixture.close()


@pytest.fixture
async def listener_order(manager, monkeypatch):
    """Hold the host check while the actual shared listener task is scheduled."""
    from mcp import Client
    from amplifier_web.mcp_connection import Connection

    state = SimpleNamespace(binding=asyncio.Event(), release=asyncio.Event(),
        scheduled=asyncio.Event(), listening=asyncio.Event(), checked=False,
        calls=[], connection=None, task=None)
    bind, listen, sdk_listen = manager.accounts.bind, Connection._listen, Client.listen

    async def held_bind(row, connection, info):
        state.connection = connection
        state.binding.set()
        await state.release.wait()
        await bind(row, connection, info)
        state.checked = True

    async def scheduled_listener(connection):
        state.task = asyncio.current_task()
        state.scheduled.set()
        await listen(connection)

    @asynccontextmanager
    async def observed_listen(client, *args, **kwargs):
        state.calls.append(state.checked)
        async with sdk_listen(client, *args, **kwargs) as events:
            state.listening.set()
            yield events

    monkeypatch.setattr(manager.accounts, "bind", held_bind)
    monkeypatch.setattr(Connection, "_listen", scheduled_listener)
    monkeypatch.setattr(Client, "listen", observed_listen)
    try:
        yield state
    finally:
        # Release the test barrier and settle the real connection even when an
        # assertion fails. No synthetic task replaces the shared lifetime.
        state.release.set()
        if state.connection is not None:
            await manager.disconnect("remote")


async def pending_account_check(manager, remote, order):
    await configure_remote(manager, remote, auth="oauth")
    await authorize(manager, remote)
    await asyncio.wait_for(asyncio.gather(order.binding.wait(), order.scheduled.wait()), 5)
    assert not order.checked
    assert order.calls == [], "Subscription listening preceded the host account decision"
    assert not order.connection.failure
    assert remote.calls == 0


@pytest.mark.parametrize("remote,expected_account", [(True, "verified"), (False, "unknown")],
    indirect=["remote"], ids=["verified", "optional-identity-unavailable"])
async def test_initial_listener_waits_for_account_check_and_still_observes_catalog(manager, remote, listener_order, expected_account):
    await pending_account_check(manager, remote, listener_order)
    listener_order.release.set()
    await wait_for(lambda: manager.oauth.status("remote")["phase"] in {"ready", "error"})
    assert manager.oauth.status("remote")["phase"] == "ready"
    await asyncio.wait_for(listener_order.listening.wait(), 5)
    assert listener_order.calls == [True]
    row = manager._server("remote")
    assert row["account"]["status"] == expected_account
    # Delaying the listener must not silently disable catalog invalidation.
    await manager.call_tool("remote", "change_tools", {})
    await wait_for(lambda: row["catalogState"] == "stale")
    assert remote.calls == 0


@pytest.mark.parametrize("outcome", ["invalid-identity", "cancel"])
async def test_failed_initial_account_check_never_starts_listener(manager, remote, listener_order, outcome):
    remote.identity_override = {"schemaVersion": 1, "issuer": "https://wrong.example", "subject": "other"}
    await pending_account_check(manager, remote, listener_order)
    if outcome == "cancel":
        await manager.execute("smartTools.authCancel", {"id": "remote"})
        assert manager.oauth.status("remote")["phase"] == "cancelled"
    else:
        listener_order.release.set()
        await wait_for(lambda: manager.oauth.status("remote")["phase"] == "error")
        assert manager._server("remote")["connectionState"] == "account-review"
    assert listener_order.calls == []
    assert not listener_order.checked
    assert listener_order.connection.task.done()
    assert listener_order.task.done()
    assert listener_order.task.cancelled()
    assert not manager.connections and remote.calls == 0


@pytest.mark.parametrize("changed", [False, True])
async def test_reconnect_rechecks_account_before_starting_new_listener(manager, remote, listener_order, changed):
    order = listener_order
    order.release.set()
    await connected(manager, remote)
    await asyncio.wait_for(order.listening.wait(), 5)
    old_connection, old_listener = order.connection, order.task
    await manager.execute("smartTools.authForget", {"id": "remote"})
    assert old_connection.task.done() and old_listener.done()
    order.checked = False
    order.calls.clear()
    for event in (order.binding, order.release, order.scheduled, order.listening):
        event.clear()
    if changed:
        remote.provider.principal = "principal-two"
    await pending_account_check(manager, remote, order)
    assert order.connection is not old_connection
    order.release.set()
    await wait_for(lambda: manager.oauth.status("remote")["phase"] in {"ready", "error"})
    if changed:
        assert manager._server("remote")["connectionState"] == "account-review"
        assert manager._server("remote")["account"]["candidate"]["subject"] == "principal-two"
        assert order.calls == [] and order.task.done() and order.connection.task.done()
    else:
        assert manager.oauth.status("remote")["phase"] == "ready"
        await asyncio.wait_for(order.listening.wait(), 5)
        assert order.calls == [True]
    assert manager._server("remote")["accountBinding"]["subject"] == "fixture-user"
    assert remote.calls == 0


async def connected(manager, remote):
    await configure_remote(manager, remote, auth='oauth')
    await authorize(manager, remote)
    await wait_for(lambda: manager.oauth.status('remote')['phase'] in {'ready', 'error'})
    assert manager.oauth.status('remote')['phase'] == 'ready', manager._server('remote').get('error')
    return manager._server('remote')


async def test_verified_account_reconnect_refresh_and_restart(manager, remote):
    row = await connected(manager, remote)
    assert row['account']['status'] == 'verified'
    assert row['account']['subject'] == 'fixture-user'
    assert row['account']['provenance']['kind'] == 'authenticated-connector-resource'
    original = manager.connections['remote']
    live_binding = original.source_binding
    durable_binding = original.durable_source_binding
    await manager.call_tool('remote', 'read_record', {'key':'first'})
    store = next((manager.root / 'credentials').glob('*.json'))
    saved = json.loads(store.read_text()); saved['expiresAt'] = 1; store.write_text(json.dumps(saved))
    await manager.connect('remote', reconnect=True)
    assert remote.provider.refreshes == 1 and row['account']['subject'] == 'fixture-user'
    assert manager.connections['remote'].source_binding != live_binding
    assert manager.connections['remote'].durable_source_binding == durable_binding
    old = copy.deepcopy(manager.service.state)
    await manager.close()
    restarted = SmartToolsManager(Service(manager.service.data_dir, old))
    try:
        assert restarted._server('remote')['account']['status'] == 'unconfirmed'
        assert not restarted.connections and remote.calls == 1
        await restarted.connect('remote')
        assert restarted._server('remote')['account']['subject'] == 'fixture-user'
        assert restarted.connections['remote'].durable_source_binding == durable_binding
        assert remote.calls == 1 and remote.provider.exchanges == 1
        await restarted.execute('smartTools.authForget', {'id':'remote'})
        assert restarted._server('remote')['account']['status'] == 'unconfirmed'
        assert restarted._server('remote')['accountBinding']['subject'] == 'fixture-user'
        assert not store.exists()
    finally:
        await restarted.close()


async def test_same_authorization_reattestation_keeps_durable_identity_while_waiting(manager, remote, monkeypatch):
    await connected(manager, remote)
    connection = manager.connections["remote"]
    original = connection.durable_source_binding
    entered, release = asyncio.Event(), asyncio.Event()
    read = connection.client.read_resource
    async def held(uri, **kwargs):
        entered.set()
        await release.wait()
        return await read(uri, **kwargs)
    monkeypatch.setattr(connection.client, "read_resource", held)
    checking = asyncio.create_task(connection.account_guard(connection.client))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert connection.durable_source_binding == original
        assert connection._verified_account_identity
    finally:
        release.set()
        await checking
    assert connection.durable_source_binding == original and remote.calls == 0


async def test_mid_connection_refresh_keeps_verified_skill_binding_but_not_live_invocation(manager, remote):
    from amplifier_web.smart_tools import configuration_key
    from amplifier_web.mcp_view_recovery import account
    row = await connected(manager, remote)
    connection = manager.connections["remote"]
    bound = {"server": "remote", "connection": connection, "connectionSession": connection.session,
             "configuration": configuration_key(row), "account": account(row),
             "source": connection.source_binding, "durableSource": connection.durable_source_binding}
    durable = manager.skills_bridge.source_binding(bound)
    connection.auth.context.token_expiry_time = 1
    # A real SDK token refresh and authenticated identity read, on the SAME
    # connection. No reconnect, replacement Worker, or synthetic response.
    await connection.account_guard(connection.client)
    assert remote.provider.refreshes == 1 and remote.calls == 0
    assert connection.source_binding != bound["source"]
    assert connection.durable_source_binding == bound["durableSource"]
    manager.skills_bridge.guard(bound)
    assert manager.skills_bridge.source_binding(bound) == durable
    assert manager.connections["remote"] is connection and connection.session is bound["connectionSession"]
    # A newly attested different principal still refuses the old binding.
    remote.identity_override = {"schemaVersion": 1, "issuer": row["accountBinding"]["issuer"], "subject": "other"}
    with pytest.raises(AccountReviewRequired):
        await connection.account_guard(connection.client)
    with pytest.raises((AccountReviewRequired, ValueError)):
        _ = connection.durable_source_binding
    from amplifier_web.errors import AppError
    with pytest.raises((AccountReviewRequired, ValueError, AppError)):
        manager.skills_bridge.guard(bound)
    assert remote.calls == 0


async def test_identity_switch_blocks_calls_and_requires_exact_shared_accept(manager, remote):
    row = await connected(manager, remote)
    for token in remote.provider.access.values():
        token.subject = 'principal-two'
    with pytest.raises(AccountReviewRequired, match='account changed'):
        await manager.call_tool('remote', 'read_record', {'key':'must-not-run'})
    assert remote.calls == 0
    assert row['account']['status'] == 'changed'
    assert row['accountBinding']['subject'] == 'fixture-user'
    candidate = row['account']['candidate']
    args = dict(id='remote', expectedRevision=row['accountRevision'], issuer=candidate['issuer'], subject=candidate['subject'])
    with pytest.raises(ValueError, match='review changed'):
        await manager.execute('smartTools.accountAccept', {**args, 'subject':'forged'}, origin='agent')
    result = await manager.command('smartTools.accountAccept', args, 'accept-second', origin='agent')
    assert result['decision']['origin'] == 'agent' and result['connected'] is False
    assert remote.calls == 0
    # Same command receipt is idempotent; accepting never connects or executes.
    with pytest.raises(ValueError, match='already has a receipt'):
        await manager.command('smartTools.accountAccept', args, 'accept-second', origin='agent')
    assert manager.operation('accept-second')['result'] == result
    await manager.connect('remote')
    assert row['account']['status'] == 'verified' and row['account']['subject'] == 'principal-two'
    await manager.call_tool('remote', 'read_record', {'key':'explicit-new-account'})
    assert remote.calls == 1


async def test_identity_refresh_change_and_missing_attestation_block_reconnect(manager, remote):
    row = await connected(manager, remote)
    remote.provider.principal = 'principal-two'
    store = next((manager.root / 'credentials').glob('*.json'))
    saved = json.loads(store.read_text()); saved['expiresAt'] = 1; store.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="account|Account"):
        await manager.connect('remote', reconnect=True)
    assert row['account']['candidate']['subject'] == 'principal-two'
    assert remote.calls == 0 and row['connectionState'] == 'account-review'
    remote.identity_override = {'schemaVersion':1, 'issuer':'https://wrong.example/', 'subject':'principal-two'}
    with pytest.raises(ValueError, match="account|Account"):
        await manager.connect('remote', reconnect=True)
    assert row['account']['status'] == 'unconfirmed'
    assert row['accountBinding']['subject'] == 'fixture-user'
    assert remote.calls == 0


@pytest.mark.parametrize('changes', [{'issuer':'https://wrong.example/'}, {'subject':''}, {'displayName':'a\nforged'}, {'displayName':'x'*201}, {'schemaVersion':2}, {'schemaVersion':True}])
def test_assertion_is_bounded_and_issuer_bound(changes):
    value = dict(schemaVersion=1, issuer='https://issuer.example/', subject='one', displayName='<script>literal</script>')
    good = dict(contents=[dict(uri=ACCOUNT_URI, mimeType='application/json', text=json.dumps(value))])
    assert parse_result(good, ACCOUNT_URI, value['issuer'])['displayName'] == '<script>literal</script>'
    value.update(changes); good['contents'][0]['text'] = json.dumps(value)
    with pytest.raises(ValueError):
        parse_result(good, ACCOUNT_URI, 'https://issuer.example/')


@pytest.mark.parametrize("method", ["tools/call", "subscriptions/listen", "skills/list", "events/stream"])
async def test_sdk_refresh_cannot_dispatch_with_an_unattested_authorization(method):
    import httpx2
    from amplifier_web.mcp_connection import Connection
    from unittest.mock import AsyncMock
    connection = object.__new__(Connection)
    connection.config = {'url':'https://connector.example/mcp'}
    connection.account_resource_uri = ACCOUNT_URI
    connection.account_authorization = 'Bearer synthetic-one'
    connection._message = AsyncMock()
    def request(token, method=method, params=None):
        return httpx2.Request('POST', connection.config['url'], headers={'Authorization':token},
                              json={'method':method, 'params':params or {'name':'read_record'}})
    await connection._request(request('Bearer synthetic-one'))
    with pytest.raises(AccountReviewRequired, match='request was not sent'):
        await connection._request(request('Bearer synthetic-two'))
    assert connection._message.await_count == 1
    # A new explicit attestation may use refreshed credentials; its result must
    # still pass issuer/subject binding before the transport can use them.
    await connection._request(request('Bearer synthetic-two', 'resources/read', {'uri':ACCOUNT_URI}))
    assert connection.last_identity_authorization == 'Bearer synthetic-two'
    assert connection.account_authorization == 'Bearer synthetic-one'
