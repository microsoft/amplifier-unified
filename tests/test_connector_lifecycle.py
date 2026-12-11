import asyncio
import copy
import json
from pathlib import Path
import stat
import sys
from urllib.parse import parse_qs, urlsplit, urlencode, urlunsplit

import httpx
from multidict import MultiDict
import pytest

from test_smart_tools import manager, register, gated_slow, slow_entered

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from mcp_oauth_server import Fixture


@pytest.fixture
async def remote():
    fixture = await Fixture().start()
    yield fixture
    await fixture.close()


async def wait_for(check):
    for _ in range(500):
        result = check()
        if result:
            return result
        await asyncio.sleep(.01)
    raise AssertionError("Expected condition did not arrive")


async def configure_remote(manager, remote, **values):
    if values.get("auth") == "oauth" and "oauth" not in values:
        values["oauth"] = remote.preregister()
    return await manager.configure({"id":"remote", "name":"Fixture account", "transport":"streamable-http", "url":remote.origin+"/mcp", **values})


async def authorize(manager, remote, decision="approve", *, bad_pkce=False, bad_issuer=False):
    await manager.execute("smartTools.authStart", {"id":"remote"})
    login = await wait_for(lambda: manager.oauth.status("remote") if manager.oauth.status("remote").get("phase") == "waiting" else None)
    async with httpx.AsyncClient(follow_redirects=False) as browser:
        url = login["url"]
        if bad_pkce:
            parts = urlsplit(url)
            query = parse_qs(parts.query)
            query["code_challenge"] = ["A" * 43]
            url = urlunsplit(parts._replace(query=urlencode(query, doseq=True)))
        first = await browser.get(url)
        assert first.status_code in (302, 303, 307)
        consent_url = first.headers["location"]
        consent = await browser.get(consent_url)
        assert "records:read" in consent.text
        reply = await browser.post(consent_url, data={"decision":decision})
    callback = urlsplit(reply.headers["location"])
    query = MultiDict((key, v) for key, values in parse_qs(callback.query).items() for v in values)
    if bad_issuer:
        query["iss"] = remote.origin + "/wrong-issuer"
    await manager.oauth.callback(query, f"{callback.scheme}://{callback.netloc}")
    return query


async def test_oauth_real_protocol_private_store_refresh_and_forget(manager, remote):
    await configure_remote(manager, remote, auth="oauth")
    with pytest.raises(ValueError, match="Sign in explicitly"):
        await manager.connect("remote")
    assert manager._server("remote")["connectionState"] == "auth-required"
    assert remote.provider.registrations == 0  # no automatic registration or browser flow
    query = await authorize(manager, remote)
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "ready")
    server = manager._server("remote")
    assert server["connectionState"] == "ready"
    assert server["account"]["status"] == "unknown"
    assert server["authorization"]["grantedScopes"] == ["records:read"]
    assert all("inputSchema" not in t for t in server["tools"])
    result = await manager.call_tool("remote", "read_record", {"key":"first"})
    assert result["structuredContent"]["key"] == "first"
    with pytest.raises(ValueError, match="invalid or expired"):
        await manager.oauth.callback(query, "http://127.0.0.1:8941")
    store = next((manager.root / "credentials").glob("*.json"))
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    stored = json.loads(store.read_text())
    for token in (stored["tokens"]["access_token"], stored["tokens"]["refresh_token"]):
        assert token not in json.dumps(manager.service.state)
        assert manager._redact(token) == "[redacted]"
    stored["expiresAt"] = 1
    store.write_text(json.dumps(stored))
    await manager.connect("remote", reconnect=True)
    assert remote.provider.exchanges == 1 and remote.provider.refreshes == 1
    assert remote.provider.registrations == 0
    assert remote.calls == 1
    await manager.disconnect("remote")
    assert store.exists()  # disconnect is not account revocation
    result = await manager.execute("smartTools.authForget", {"id":"remote"})
    assert result["remoteRevocation"] == "not-attempted" and not store.exists()


async def test_oauth_denial_cancel_and_callback_origin(manager, remote):
    await configure_remote(manager, remote, auth="oauth")
    with pytest.raises(ValueError, match="configured origin"):
        await manager.oauth.start("remote", "https://attacker.example")
    await authorize(manager, remote, "deny")
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "error")
    assert remote.provider.exchanges == 0
    await manager.oauth.start("remote")
    login = await wait_for(lambda: manager.oauth.status("remote") if manager.oauth.status("remote").get("url") else None)
    state = parse_qs(urlsplit(login["url"]).query)["state"][0]
    with pytest.raises(ValueError, match="invalid or expired"):
        await manager.oauth.callback(MultiDict(state=state, code="fixture"), "https://wrong.example")
    await manager.oauth.cancel("remote")
    assert manager.oauth.status("remote")["phase"] == "cancelled"
    assert manager._server("remote")["connectionState"] == "disconnected"
    with pytest.raises(ValueError, match="invalid or expired"):
        await manager.oauth.callback(MultiDict(state=state, code="fixture"), "http://127.0.0.1:8941")
    assert remote.provider.exchanges == 0 and not manager.connections


async def test_remote_environment_challenge_and_no_secret_in_state(manager, remote, monkeypatch):
    await configure_remote(manager, remote, headers={"Authorization":"FIXTURE_HEADER"})
    monkeypatch.delenv("FIXTURE_HEADER", raising=False)
    with pytest.raises(ValueError, match="not set"):
        await manager.connect("remote")
    assert manager._server("remote")["connectionState"] == "auth-required"
    monkeypatch.setenv("FIXTURE_HEADER", "Bearer invalid-fixture-token")
    with pytest.raises(ValueError, match="Authorization is required"):
        await manager.connect("remote")
    assert manager._server("remote")["connectionState"] == "auth-required"
    assert "invalid-fixture-token" not in json.dumps(manager.service.state)
    assert not remote.provider.clients


async def test_progressive_discovery_stale_notification_and_revision(manager, remote):
    await configure_remote(manager, remote, auth="oauth")
    await authorize(manager, remote)
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "ready")
    result = await manager.execute("smartTools.discover", {"id":"remote", "query":"record", "limit":1}, origin="agent")
    revision = result["catalogRevision"]
    assert [t["name"] for t in result["tools"]] == ["read_record"]
    assert "inputSchema" not in json.dumps(result)
    loaded = await manager.execute("smartTools.schemas", {"id":"remote", "names":["read_record"], "catalogRevision":revision}, origin="agent")
    assert loaded["tools"][0]["inputSchema"]["required"] == ["key"]
    await manager.call_tool("remote", "change_tools", {})
    await wait_for(lambda: manager._server("remote")["catalogState"] == "stale")
    assert manager._server("remote")["loadedSchemas"] == {}
    with pytest.raises(ValueError, match="stale"):
        await manager.call_tool("remote", "read_record", {"key":"bad"}, expected_catalog=revision)
    await manager.execute("smartTools.discover", {"id":"remote", "refresh":True})
    with pytest.raises(ValueError, match="stale"):
        await manager.call_tool("remote", "read_record", {"key":"bad"}, expected_catalog=revision)
    assert remote.calls == 0


async def test_schema_bounds_visibility_and_disconnect(manager, tmp_path):
    await register(manager, tmp_path)
    row = await manager.connect("board")
    args = {"id":"board", "catalogRevision":row["catalogRevision"]}
    with pytest.raises(ValueError, match="not available"):
        await manager.load_schemas({**args,"names":["view_only"]}, "agent")
    with pytest.raises(ValueError, match="one and five"):
        await manager.load_schemas({**args,"names":["board_set"] * 6}, "agent")
    manager.schemas["board"][0]["inputSchema"] = {"description":"x"*64_000}
    with pytest.raises(ValueError, match="too large"):
        await manager.load_schemas({**args,"names":[manager.schemas["board"][0]["name"]]}, "agent")
    await manager.disconnect("board")
    with pytest.raises(ValueError, match="Connect"):
        await manager.discover(args, "agent")


async def test_uninstall_refuses_declared_and_inferred_dependencies(manager, tmp_path):
    identity = "a"*16
    folder = manager.root / "installs" / identity
    folder.mkdir(parents=True)
    (folder / "owned").write_text("package")
    owned_work = tmp_path / "user-work"
    owned_work.write_text("preserve")
    manager.state["installations"] = [{"id":identity}]
    await register(manager, tmp_path, installationId=identity)
    with pytest.raises(ValueError, match="Remove these connection"):
        await manager.uninstall(identity)
    await manager.execute("smartTools.remove", {"id":"board"})
    await register(manager, tmp_path, args=[str(folder / "owned")])
    with pytest.raises(ValueError, match="Remove these connection"):
        await manager.uninstall(identity)
    await manager.execute("smartTools.remove", {"id":"board"})
    await manager.uninstall(identity)
    assert not folder.exists() and owned_work.read_text() == "preserve"


async def test_queued_call_is_rejected_when_catalog_changes_before_dispatch(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    connection = manager.connections["board"]
    slow = asyncio.create_task(manager.call_tool("board", "slow", {}))
    await wait_for(lambda: (tmp_path / "board-value").exists())
    queued = asyncio.create_task(manager.call_tool("board", "board_set", {"value":"must not run"}))
    await wait_for(lambda: not connection.queue.empty())
    await connection._catalog_changed()
    await slow
    with pytest.raises(ValueError, match="catalog changed before dispatch"):
        await queued
    assert (tmp_path / "board-value").read_text() == "finished"


@pytest.mark.parametrize("with_sibling", [False, True])
async def test_cancel_real_running_tool_records_interruption_without_replay(manager, tmp_path, with_sibling):
    board, gate, entries = await gated_slow(manager, tmp_path)
    connection = manager.connections["board"]
    args = {"id": "board", "name": "slow"}
    task = asyncio.create_task(manager.command("smartTools.call", args, "cancel-real"))
    sibling = None
    try:
        await slow_entered(board, entries, task)
        if with_sibling:
            sibling = asyncio.create_task(manager.command("smartTools.call", args, "sibling"))
            await wait_for(lambda: entries.read_text() == "entered\nentered\n")
            assert not sibling.done() and len(connection._interactive_active) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        receipt = copy.deepcopy(manager.operation("cancel-real"))
        assert receipt["status"] == "interrupted"
        assert "not replayed" in receipt["error"]
        assert "result" not in receipt
        # Modern interactive invocation cancels one request, not the shared
        # transport. Queued request() cancellation is covered separately below.
        assert manager.connections["board"] is connection and connection.is_connected
        assert manager._server("board")["connectionState"] == "ready"
        assert len(connection._interactive_active) == int(with_sibling)
        assert not connection._continuations
        assert "cancel-real" not in manager.interactions.active
        if sibling is not None:
            assert not sibling.done() and "sibling" in manager.interactions.active
        with pytest.raises(ValueError, match="receipt"):
            await manager.command("smartTools.call", args, "cancel-real")
        result = await asyncio.wait_for(manager.command("smartTools.call",
            {"id": "board", "name": "view_only"}, "independent-read", origin="app"), 5)
        assert result["structuredContent"] == {"view": "compact"}
        assert manager.operation("independent-read")["status"] == "completed"
        assert manager.connections["board"] is connection and connection.is_connected
        assert manager.operation("cancel-real") == receipt
        expected_entries = "entered\n" * (2 if with_sibling else 1)
        assert entries.read_text() == expected_entries and board.read_text() == "started"
        if sibling is not None:
            gate.write_text("release")
            sibling_result = await asyncio.wait_for(sibling, 5)
            assert sibling_result["content"][0]["text"] == "finished"
            assert manager.operation("sibling")["status"] == "completed"
            assert not connection._interactive_active and not manager.interactions.active
        expected_board = "finished" if with_sibling else "started"
        # Explicit disposal is fixture cleanup, not a claim that cancellation
        # rolled back server effects. Reconnecting must not replay the old call.
        await manager.disconnect("board")
        assert connection.task.done()
        assert manager._server("board")["connectionState"] == "disconnected"
        await manager.connect("board")
        await manager.call_tool("board", "view_only", {}, origin="app")
        assert manager.operation("cancel-real") == receipt
        assert entries.read_text() == expected_entries and board.read_text() == expected_board
    finally:
        owned = [task, *([sibling] if sibling is not None else [])]
        for pending in owned:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*owned, return_exceptions=True)
        await manager.disconnect("board")


async def test_cancel_running_queued_request_closes_transport_without_replay(manager, tmp_path):
    board, _, entries = await gated_slow(manager, tmp_path)
    connection = manager.connections["board"]
    task = asyncio.create_task(connection.request("call_tool", "slow", {}))
    try:
        await slow_entered(board, entries, task)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert connection.task.done() and not connection.is_connected
        assert manager._server("board")["connectionState"] == "disconnected"
        assert manager._server("board")["catalogState"] == "stale"
        with pytest.raises(ValueError, match="Connect"):
            await manager.call_tool("board", "board_set", {"value": "must-not-run"})
        await manager.connect("board")
        await manager.call_tool("board", "view_only", {}, origin="app")
        assert entries.read_text() == "entered\n" and board.read_text() == "started"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.disconnect("board")


async def test_callback_endpoint_is_state_bound_and_does_not_leak_codes(aiohttp_client, tmp_path):
    from amplifier_web.server import create_app
    from amplifier_web.mcp_oauth import SafeAccessLogger
    from test_service import Runtime
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=Runtime(), voice=False, background_updates=False)
    client = await aiohttp_client(app)
    callback = await client.get("/oauth/mcp/callback?state=wrong&code=private-code", headers={
        "Sec-Fetch-Site":"cross-site", "Sec-Fetch-Mode":"navigate", "Sec-Fetch-Dest":"document"}, allow_redirects=False)
    assert callback.status == 400
    assert "private-code" not in await callback.text()
    assert callback.headers["Cache-Control"] == "no-store"
    assert callback.headers["Referrer-Policy"] == "no-referrer"
    assert (await client.get("/api/state")).status == 401
    request = type("Request", (), {"method":"GET", "path":"/oauth/mcp/callback", "version":type("Version", (), {"major":1,"minor":1})()})()
    assert SafeAccessLogger._format_r(request, None, 0) == "GET /oauth/mcp/callback HTTP/1.1"


async def test_reconfigure_cancels_authorization_and_removes_old_credentials(manager, remote):
    await configure_remote(manager, remote, auth="oauth")
    await authorize(manager, remote)
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "ready")
    stored = next((manager.root / "credentials").glob("*.json"))
    await configure_remote(manager, remote, name="Renamed fixture", auth="oauth")
    assert stored.exists()  # a display-name change is not an account switch
    assert manager._server("remote")["authorization"]["consent"] == "granted"
    await configure_remote(manager, remote, url=remote.origin + "/different", auth="oauth")
    assert not stored.exists()
    assert manager._server("remote")["connectionState"] == "disconnected"
    assert manager._server("remote")["loadedSchemas"] == {}
    assert manager.oauth.status("remote")["phase"] == "idle"


async def test_abrupt_stdio_exit_is_not_still_reported_ready(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    with pytest.raises(Exception):
        await manager.call_tool("board", "exit_fixture", {})
    await wait_for(lambda: manager._server("board")["connectionState"] == "disconnected")
    assert manager._server("board")["catalogState"] == "stale"


@pytest.mark.parametrize("attack", ["bad_pkce", "bad_issuer"])
async def test_sdk_rejects_pkce_or_issuer_substitution(manager, remote, attack):
    await configure_remote(manager, remote, auth="oauth")
    await authorize(manager, remote, **{attack:True})
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "error")
    assert remote.provider.exchanges == 0
    assert manager._server("remote")["connectionState"] != "ready"
    assert not any("tokens" in json.loads(p.read_text()) for p in (manager.root / "credentials").glob("*.json"))


async def test_sdk_timeout_closes_connection_and_keeps_outcome_unknown(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    with pytest.raises(ValueError, match="unconfirmed"):
        await manager.call_tool("board", "slow", {}, timeout_seconds=.03)
    await wait_for(lambda: manager._server("board")["connectionState"] == "disconnected")
    with pytest.raises(ValueError, match="Connect"):
        await manager.call_tool("board", "board_set", {"value":"no automatic retry"})


def test_sdk_sensitive_diagnostics_are_scoped_and_do_not_render_exception_values():
    import logging
    from amplifier_module_tool_mcp.diagnostics import PrivateDiagnostics, private_diagnostics as _private_diagnostics
    record = logging.LogRecord("mcp.client.auth.oauth2", logging.ERROR, __file__, 1,
        "Invalid token %s", ("private-token",), (ValueError, ValueError("private-token"), None))
    scope = _private_diagnostics.set(True)
    try:
        assert PrivateDiagnostics().filter(record)
    finally:
        _private_diagnostics.reset(scope)
    assert "private-token" not in logging.Formatter().format(record)
    assert record.exc_info is None


async def test_sdk_discovered_auth_endpoints_cannot_downgrade_credentials_to_remote_http():
    import httpx2
    from amplifier_web.mcp_connection import Connection
    connection = object.__new__(Connection)
    for url in ("http://remote.example/token", "https://user:password@remote.example/token"):
        with pytest.raises(ValueError, match="HTTPS"):
            await connection._request(httpx2.Request("POST", url))
    await connection._request(httpx2.Request("POST", "https://remote.example/token"))
    await connection._request(httpx2.Request("POST", "http://127.0.0.1:8989/token"))


def test_oauth_configuration_preserves_legacy_credential_identity():
    import hashlib
    from amplifier_web.smart_tools import configuration_key
    row = {"id": "old", "transport": "streamable-http", "url": "https://example.test/mcp", "auth": "oauth"}
    fields = ("id", "command", "args", "env", "cwd", "transport", "url", "headers", "auth")
    expected = hashlib.sha256(json.dumps({key: row.get(key) for key in fields}, sort_keys=True).encode()).hexdigest()
    assert configuration_key(row) == expected
    assert configuration_key({**row, "oauth": {}}) == expected
    assert configuration_key({**row, "oauth": {"issuer": "https://example.test", "clientId": "app"}}) != expected


@pytest.mark.parametrize("oauth", [
    {"clientMetadataUrl": "https://example.test"},
    {"clientMetadataUrl": "https://example.test/"},
    {"clientMetadataUrl": "http://example.test/client.json"},
    {"clientMetadataUrl": "https://user:secret@example.test/client.json"},
    {"clientMetadataUrl": "https://example.test/client.json", "clientId": "other"},
    {"clientId": "missing-issuer"},
    {"issuer": "https://example.test"},
    {"issuer": "http://remote.test", "clientId": "app"},
    {"issuer": "https://example.test", "clientId": "app", "clientSecretEnv": "not a variable"},
    {"issuer": "https://example.test", "clientId": "app", "clientSecret": "never paste"},
    [],
])
def test_oauth_client_configuration_rejects_unsafe_or_incomplete_identity(oauth):
    from amplifier_web.mcp_oauth import client_configuration
    with pytest.raises(ValueError):
        client_configuration(oauth)


async def test_configured_oauth_identity_is_public_and_preserved_on_rename(manager):
    settings = {"issuer": "https://issuer.example", "clientId": "registered", "clientSecretEnv": "MCP_CLIENT_SECRET"}
    row = await manager.configure({"id": "remote", "name": "Remote", "transport": "streamable-http",
                                   "url": "https://resource.example/mcp", "auth": "oauth", "oauth": settings})
    assert row["oauth"] == settings
    assert not manager.connections
    await manager.configure({**{key: row[key] for key in ("id", "transport", "url", "auth")}, "name": "Renamed"})
    assert manager._server("remote")["oauth"] == settings
    await manager.configure({**{key: row[key] for key in ("id", "transport", "url", "auth")}, "oauth": {}})
    assert "oauth" not in manager._server("remote")


async def test_configured_client_secret_is_redacted_before_credentials_are_persisted(manager, monkeypatch):
    sentinel = "synthetic-preregistered-client-secret"
    monkeypatch.setenv("MCP_CLIENT_SECRET", sentinel)
    await manager.configure({"id": "remote", "name": "Remote", "transport": "streamable-http",
                             "url": "https://resource.example/mcp", "auth": "oauth",
                             "oauth": {"issuer": "https://issuer.example", "clientId": "registered",
                                       "clientSecretEnv": "MCP_CLIENT_SECRET"}})
    assert manager.oauth.secret_values() == set()
    assert not list((manager.root / "credentials").glob("*.json"))
    assert manager._redact(f"Unpersisted secret: {sentinel}") == "Unpersisted secret: [redacted]"

    async def echoed_result(action, args, origin="ui"):
        if args["name"] == "error":
            raise ValueError(f"Service echoed {sentinel}")
        return {"content": [{"type": "text", "text": f"Service echoed {sentinel}"}],
                "structuredContent": {"nested": [sentinel]}}

    monkeypatch.setattr(manager, "execute", echoed_result)
    result = await manager.command("smartTools.call", {"id": "remote", "name": "result"}, "unpersisted-result")
    assert result["content"][0]["text"] == "Service echoed [redacted]"
    assert result["structuredContent"]["nested"] == ["[redacted]"]
    assert await manager.command("smartTools.call", {"id": "remote", "name": "error"}, "unpersisted-error") is None
    assert manager.operation("unpersisted-error")["error"] == "Service echoed [redacted]"
    assert sentinel not in json.dumps(manager.operation("unpersisted-result"))
    assert sentinel not in json.dumps(manager.operation("unpersisted-error"))
    assert sentinel not in json.dumps(manager.service.state)
    assert sentinel not in json.dumps(manager.service.published)
    assert not manager.connections
    assert not list((manager.root / "credentials").glob("*.json"))


def test_mcp_json_keeps_explicit_null_and_wire_aliases():
    from pydantic import BaseModel, Field
    from amplifier_web.smart_tools import _json
    class Result(BaseModel):
        structured_content: dict = Field(alias="structuredContent")
        meta: dict = Field(alias="_meta")
    value = Result(structuredContent={"key": None}, _meta={"ui": {"value": None}})
    assert _json(value) == {"structuredContent": {"key": None}, "_meta": {"ui": {"value": None}}}


async def test_sign_in_without_configured_identity_is_actionable_and_does_not_register(manager, remote):
    await configure_remote(manager, remote, auth="oauth", oauth={})
    await manager.oauth.start("remote")
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "error")
    assert "client metadata URL" in manager.oauth.status("remote")["error"]
    assert remote.provider.registrations == remote.provider.exchanges == 0
    assert not manager.connections
    assert not list((manager.root / "credentials").glob("*.json"))


async def test_saved_legacy_client_and_expiry_survive_without_new_registration(manager, remote):
    from amplifier_web.mcp_oauth import Storage
    await configure_remote(manager, remote, auth="oauth", oauth={})
    remote.preregister()
    storage = Storage(manager.oauth, "remote")
    storage.data.update(client=remote.provider.clients[remote.client_id].model_dump(mode="json"),
                        redirectUri="http://127.0.0.1:8941/oauth/mcp/callback")
    storage.save()
    path = storage.path
    await authorize(manager, remote)
    await wait_for(lambda: manager.oauth.status("remote")["phase"] == "ready")
    assert remote.provider.registrations == 0
    saved = json.loads(path.read_text())
    saved["expiresAt"] = 1
    path.write_text(json.dumps(saved))
    await manager.connect("remote", reconnect=True)
    assert remote.provider.refreshes == 1
    assert remote.provider.registrations == 0
    assert remote.calls == 0
    assert path.exists()
    assert "oauth" not in manager._server("remote")


async def test_catalog_expiry_revalidates_without_replaying_or_adopting_changed_definitions(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    connection = manager.connections["board"]
    connection.catalog_deadline = 0
    await manager.call_tool("board", "board_set", {"value": "fresh"})
    assert (tmp_path / "board-value").read_text() == "fresh"
    # Script only the remote discovery result: existing host visibility remains
    # model-visible, so changing another shared definition must invalidate all.
    original = connection.client.session.list_tools
    async def changed(*args, **kwargs):
        page = await original(*args, **kwargs)
        page.tools[0].description = "Changed after review"
        return page
    connection.client.session.list_tools = changed
    connection.catalog_deadline = 0
    with pytest.raises(ValueError, match="changed"):
        await manager.call_tool("board", "board_set", {"value": "must-not-run"})
    assert (tmp_path / "board-value").read_text() == "fresh"
    assert manager._server("board")["catalogState"] == "stale"


async def test_zero_ttl_catalog_does_not_force_an_impossible_refresh_cycle(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    connection = manager.connections["board"]
    original = connection.client.session.list_tools
    listed = []
    async def uncacheable(*args, **kwargs):
        listed.append(True)
        page = await original(*args, **kwargs)
        return type(page).model_validate({**page.model_dump(mode="json", by_alias=True), "ttlMs": 0})
    connection.client.session.list_tools = uncacheable
    await manager.discover({"id": "board", "refresh": True}, "agent")
    revision = manager._server("board")["catalogRevision"]
    loaded = await manager.load_schemas({"id": "board", "names": ["board_set"], "catalogRevision": revision}, "agent")
    await manager.call_tool("board", "board_set", {"value": "first"})
    await manager.call_tool("board", "board_set", {"value": "second"})
    assert len(listed) == 3
    assert (tmp_path / "board-value").read_text() == "second"
    assert manager._server("board")["catalogRevision"] == revision
    assert manager._server("board")["loadedSchemas"] == {"board_set": loaded["tools"][0]}


async def test_optional_tools_absence_keeps_resource_connection_current(manager):
    from types import SimpleNamespace
    await manager.configure({"id": "resources", "name": "Resources", "command": "never-started"})
    class ResourcesOnly:
        catalog_epoch = 0
        catalog_deadline = 0
        task = SimpleNamespace(done=lambda: False)
        failure = None
        async def all_tools(self, **kwargs):
            return []
        async def request(self, *args, **kwargs):
            raise AssertionError("Host must not unconditionally list tools")
    connection = ResourcesOnly()
    manager.connections["resources"] = connection
    try:
        await manager._refresh("resources", connection)
        assert manager._server("resources")["catalogState"] == "current"
        assert await manager.list_tools("resources") == []
    finally:
        manager.connections.clear()


async def test_http_journey_peer_zero_ttl_and_empty_resource_cursors(manager):
    from mcp_oauth_server import LocalHttpPeer
    peer = await LocalHttpPeer().start()
    try:
        await manager.configure({"id": "wire", "name": "HTTP peer",
                                 "transport": "streamable-http", "url": peer.url})
        await manager.connect("wire")
        row = manager._server("wire")
        revision = row["catalogRevision"]
        await manager.load_schemas({"id": "wire", "names": ["read_value"],
                                    "catalogRevision": revision}, "agent")
        for _ in range(2):
            before = len([r for r in peer.requests if r["method"] == "tools/list"])
            result = await manager.call_tool("wire", "read_value", {})
            assert result["structuredContent"]["name"] == "read_value"
            assert len([r for r in peer.requests if r["method"] == "tools/list"]) == before + 1
            assert row["catalogRevision"] == revision
            assert "read_value" in row["loadedSchemas"]
        assert peer.calls == ["read_value", "read_value"]
        for kind, field, method in [("list", "resources", "resources/list"),
                                   ("templates", "resourceTemplates", "resources/templates/list")]:
            first = await manager.resource_request("wire", kind)
            assert first["nextCursor"] == ""
            second = await manager.resource_request("wire", kind, cursor=first["nextCursor"])
            assert second[field][0]["name"] != first[field][0]["name"]
            sent = [r for r in peer.requests if r["method"] == method]
            assert [(r["cursorPresent"], r["cursor"]) for r in sent] == [(False, None), (True, "")]
    finally:
        await manager.disconnect("wire")
        await peer.close()


async def test_cimd_journey_real_https_document_no_dcr_then_consent_recovery(manager, tmp_path):
    from mcp_oauth_server import ClientDocument
    document = await ClientDocument().start(tmp_path / "client-document",
        "http://127.0.0.1:8941/oauth/mcp/callback")
    remote = Fixture()
    remote.cimd_supported = False
    remote.provider.client_document = document
    try:
        await remote.start()
        await configure_remote(manager, remote, auth="oauth", oauth={"clientMetadataUrl": document.url})
        await manager.oauth.start("remote")
        await wait_for(lambda: manager.oauth.status("remote")["phase"] == "error")
        assert remote.registration_requests == remote.token_requests == document.reads == 0
        remote.cimd_supported = True
        await authorize(manager, remote, "deny")
        await wait_for(lambda: manager.oauth.status("remote")["phase"] == "error")
        assert remote.registration_requests == remote.token_requests == 0
        await authorize(manager, remote)
        await wait_for(lambda: manager.oauth.status("remote")["phase"] == "ready")
        assert document.reads > 0
        assert remote.provider.exchanges == 1
        assert remote.registration_requests == remote.provider.registrations == 0
        result = await manager.call_tool("remote", "read_record", {"key": "cimd"})
        assert result["structuredContent"]["key"] == "cimd"
    finally:
        await manager.oauth.cancel("remote")
        await manager.disconnect("remote")
        await remote.close()
        await document.close()
