"""Production host/browser acceptance with local SDK OAuth and MCP servers."""
import os
import json
import hashlib
from contextlib import AsyncExitStack
from pathlib import Path
import sys
import tempfile

if not os.environ.get("AMPLIFIER_TEST_INSTALLED_PACKAGE"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
else:
    import amplifier_web
    actual = Path(amplifier_web.__file__).resolve().parent
    if actual != Path(os.environ["AMPLIFIER_TEST_INSTALLED_PACKAGE"]).resolve():
        raise ValueError("Connector fixture must import the exact installed package")
    print(json.dumps({"installedPackageVerified": True, "packageRoot": str(actual),
                      "version": amplifier_web.__version__}), file=sys.stderr, flush=True)
from aiohttp import web
from amplifier_web.server import create_app
from mcp_oauth_server import Fixture, LocalHttpPeer, ClientDocument


class Runtime:
    async def close(self): pass
    async def stop(self, *args, reason="stopped"): pass


async def main(home):
    cleanup = AsyncExitStack()
    try:
        app = await application(home, cleanup)
    except BaseException:
        await cleanup.aclose()
        raise
    async def close(app):
        await cleanup.aclose()
    app.on_cleanup.append(close)
    return app


async def application(home, cleanup):
    os.environ["AMPLIFIER_HOME"] = str(home / "native")
    os.environ["AMPLIFIER_WEB_HOME"] = str(home)
    os.environ["AMPLIFIER_UNIFIED_IMPORT_HOME"] = str(home / "legacy")
    workspace = home / "workspace"
    workspace.mkdir()
    fixture = await Fixture(identity=True).start()
    cleanup.push_async_callback(fixture.close)
    wire = await LocalHttpPeer().start()
    cleanup.push_async_callback(wire.close)
    client_document = await ClientDocument().start(home / "cimd-document",
        "http://127.0.0.1:8989/oauth/mcp/callback")
    cleanup.push_async_callback(client_document.close)
    cimd = Fixture()
    cimd.cimd_supported = False
    cimd.provider.client_document = client_document
    await cimd.start()
    cleanup.push_async_callback(cimd.close)
    oauth = fixture.preregister("http://127.0.0.1:8989/oauth/mcp/callback")
    app = await create_app(home, workspace=workspace, runtime=Runtime(), voice=False,
        preload_providers=False, background_updates=False, server_config={"port":8989})
    app["control_token"] = "fixture-browser-control-token"
    service = app["service"]
    await service.dispatch("session.create", {"title":"Connector acceptance", "workspace":str(workspace)})
    legacy_snapshot = None

    def legacy_facts():
        if legacy_snapshot is None:
            return None
        from amplifier_web.mcp_oauth import Storage
        storage = Storage(service.smart_tools.oauth, "legacy")
        return {"configurationUnchanged": storage.key == legacy_snapshot["key"],
                "fileUnchanged": storage.path.exists() and hashlib.sha256(
                    storage.path.read_bytes()).hexdigest() == legacy_snapshot["sha256"],
                "clientUnchanged": storage.data.get("client") == legacy_snapshot["client"],
                "tokensUnchanged": storage.data.get("tokens") == legacy_snapshot["tokens"],
                "noConfiguredOauth": "oauth" not in service.smart_tools._server("legacy")}

    async def info(request):
        return web.json_response({"endpoint":fixture.origin+"/mcp", "calls":fixture.calls, "oauth":oauth,
            "exchanges":fixture.provider.exchanges, "registrations":fixture.provider.registrations,
            "registrationRequests": fixture.registration_requests,
            "legacy": legacy_facts(),
            "wire": wire.facts(),
            "cimd": {"endpoint": cimd.origin + "/mcp", "clientMetadataUrl": client_document.url,
                     "supported": cimd.cimd_supported, "documentReads": client_document.reads,
                     "registrations": cimd.provider.registrations,
                     "registrationRequests": cimd.registration_requests,
                     "tokenRequests": cimd.token_requests,
                     "exchanges": cimd.provider.exchanges, "calls": cimd.calls},
            "packageExists":(service.smart_tools.root / "installs" / ("d"*16)).exists(),
            "externalWorkExists":(workspace / "saved-tool-work").exists()})

    async def principal(request):
        payload = await request.json()
        assert payload['subject'] in {'fixture-user', 'principal-two'}
        for token in fixture.provider.access.values():
            token.subject = payload['subject']
        return web.json_response({'changed': True})

    async def cimd_support(request):
        payload = await request.json()
        if type(payload.get("supported")) is not bool:
            raise web.HTTPBadRequest()
        cimd.cimd_supported = payload["supported"]
        return web.json_response({"supported": cimd.cimd_supported})

    async def legacy(request):
        """Seed only synthetic pre-migration data; UI must perform the edit/save."""
        nonlocal legacy_snapshot
        if legacy_snapshot is not None:
            raise web.HTTPConflict(text="Legacy fixture already seeded")
        from amplifier_web.mcp_oauth import Storage
        await service.smart_tools.configure({"id": "legacy", "name": "Legacy saved sign-in",
            "transport": "streamable-http", "url": fixture.origin + "/mcp", "auth": "oauth"})
        storage = Storage(service.smart_tools.oauth, "legacy")
        storage.data["redirectUri"] = "http://127.0.0.1:8989/oauth/mcp/callback"
        await storage.set_client_info(fixture.provider.clients[fixture.client_id])
        await storage.set_tokens(fixture.provider.mint(
            fixture.client_id, ["records:read"], fixture.origin + "/mcp"))
        legacy_snapshot = {"key": storage.key, "client": storage.data["client"],
                           "tokens": storage.data["tokens"],
                           "sha256": hashlib.sha256(storage.path.read_bytes()).hexdigest()}
        return web.json_response(legacy_facts())

    async def package(request):
        identity = "d"*16
        folder = service.smart_tools.root / "installs" / identity
        folder.mkdir(parents=True)
        (folder / "package.txt").write_text("Synthetic installed package")
        (workspace / "saved-tool-work").write_text("Preserve external work")
        await service.smart_tools._change(lambda state:state.update(installations=[{
            "id":identity,"name":"Fixture package","repository":"https://example.com/fixture-package",
            "ref":"main","path":".","status":"installed","binDir":str(folder)}]))
        await service.smart_tools.configure({"id":"package-dependency","name":"Package dependency",
            "command":sys.executable,"args":[],"installationId":identity})
        return web.json_response({"id":identity})

    async def agent(request):
        payload = await request.json()
        result = await service.app_bridge("dispatch", payload, service.state["selectedSessionId"])
        if result.get("operationId"):
            await service.wait_smart_tool(result["operationId"])
        return web.json_response({**result, "fixtureOperation":
            service.smart_tools.operation(result["operationId"]) if result.get("operationId") else None})

    app.router.add_get("/fixture/info", info)
    app.router.add_post("/fixture/agent", agent)
    app.router.add_post("/fixture/package", package)
    app.router.add_post("/fixture/principal", principal)
    app.router.add_post("/fixture/legacy", legacy)
    app.router.add_post("/fixture/cimd-support", cimd_support)

    return app


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="unified-connector-acceptance-") as temp:
        web.run_app(main(Path(temp)), host="127.0.0.1", port=8989, print=None, access_log=None)
