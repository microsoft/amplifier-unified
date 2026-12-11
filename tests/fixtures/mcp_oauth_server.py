"""Local OAuth + MCP fixture. Real SDK servers, synthetic credentials only."""
import asyncio
import json
import secrets
import socket
import time
from urllib.parse import urlencode

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.extension import Extension
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import HTMLResponse, RedirectResponse
import uvicorn


ACCOUNT_URI = "amplifier-account://current"


class AccountExtension(Extension):
    identifier = "io.amplifier/account-identity"

    def settings(self):
        return {"version": 1, "resourceUri": ACCOUNT_URI}


class Provider:
    def __init__(self, origin):
        self.origin = origin
        self.clients, self.pending, self.codes, self.access, self.refresh = {}, {}, {}, {}, {}
        self.exchanges = self.refreshes = 0
        self.registrations = 0
        self.principal = "fixture-user"
        self.client_document = None

    async def get_client(self, identity):
        if self.client_document is not None and identity == self.client_document.url:
            return await self.client_document.resolve()
        return self.clients.get(identity)

    async def register_client(self, info):
        self.registrations += 1
        self.clients[info.client_id] = info

    async def authorize(self, client, params):
        assert params.resource == self.origin + "/mcp"
        assert params.code_challenge
        pending = secrets.token_urlsafe(24)
        self.pending[pending] = (client, params)
        return self.origin + "/consent?request=" + pending

    async def load_authorization_code(self, client, code):
        return self.codes.get(code)

    def mint(self, client_id, scopes, resource):
        token, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[token] = AccessToken(token=token, client_id=client_id, scopes=scopes,
            expires_at=int(time.time())+3600, resource=resource, subject=self.principal)
        self.refresh[refresh] = RefreshToken(token=refresh, client_id=client_id, scopes=scopes, resource=resource)
        return OAuthToken(access_token=token, refresh_token=refresh, expires_in=3600, scope=" ".join(scopes))

    async def exchange_authorization_code(self, client, code):
        assert self.codes.pop(code.code)
        self.exchanges += 1
        return self.mint(client.client_id, code.scopes, code.resource)

    async def load_refresh_token(self, client, token):
        return self.refresh.get(token)

    async def exchange_refresh_token(self, client, token, scopes):
        self.refresh.pop(token.token)
        self.refreshes += 1
        return self.mint(client.client_id, scopes, token.resource)

    async def load_access_token(self, token):
        return self.access.get(token)

    async def revoke_token(self, token):
        self.access.pop(token.token, None)
        self.refresh.pop(token.token, None)


class Fixture:
    def __init__(self, *, identity=False):
        self.identity_override = None
        self.cimd_supported = None
        self.registration_requests = self.token_requests = 0
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.provider = Provider(self.origin)
        self.client_id = "fixture-unified"
        self.calls = 0
        self.mcp = MCPServer("Local account fixture", auth_server_provider=self.provider,
            extensions=[AccountExtension()] if identity else [],
            auth=AuthSettings(issuer_url=self.origin, resource_server_url=self.origin + "/mcp",
                validate_token_resource=True, required_scopes=["records:read"],
                client_registration_options=ClientRegistrationOptions(enabled=True,
                    valid_scopes=["records:read"], default_scopes=["records:read"])))

        if identity:
            @self.mcp.resource(ACCOUNT_URI, mime_type="application/json")
            def account_identity() -> str:
                token = get_access_token()
                assert token is not None
                value = {"schemaVersion": 1, "issuer": self.origin,
                         "subject": token.subject, "displayName": "Fixture " + token.subject}
                return json.dumps(self.identity_override if self.identity_override is not None else value)

        @self.mcp.tool(structured_output=True)
        def read_record(key: str) -> dict[str, str]:
            """Read one fixture record by its key."""
            self.calls += 1
            return {"key":key, "value":"fixture data"}

        @self.mcp.tool()
        async def change_tools(ctx: Context) -> str:
            """Announce a changed tool list without silently reloading schemas."""
            await ctx.notify_tools_changed()
            return "changed"

        @self.mcp.custom_route("/consent", methods=["GET", "POST"])
        async def consent(request):
            key = request.query_params.get("request")
            if key not in self.provider.pending:
                return HTMLResponse("Expired request", status_code=400)
            if request.method == "GET":
                return HTMLResponse('<!doctype html><h1>Local fixture consent</h1><p>Grant records:read to Amplifier Unified?</p><form method="post"><button name="decision" value="approve">Approve fixture access</button><button name="decision" value="deny">Deny fixture access</button></form>')
            form = await request.form()
            client, params = self.provider.pending.pop(key)
            result = {"state":params.state, "iss":self.origin}
            if form.get("decision") == "approve":
                code = secrets.token_urlsafe(32)
                self.provider.codes[code] = AuthorizationCode(code=code, scopes=params.scopes or [],
                    expires_at=time.time()+60, client_id=client.client_id, code_challenge=params.code_challenge,
                    redirect_uri=params.redirect_uri, redirect_uri_provided_explicitly=True, resource=params.resource)
                result["code"] = code
            else:
                result["error"] = "access_denied"
            return RedirectResponse(str(params.redirect_uri) + "?" + urlencode(result), status_code=303)

    def preregister(self, redirect_uri="http://127.0.0.1:8941/oauth/mcp/callback"):
        """Synthetic administrator registration, not the deprecated DCR endpoint."""
        self.provider.clients[self.client_id] = OAuthClientInformationFull(
            client_id=self.client_id, client_name="Amplifier fixture",
            redirect_uris=[redirect_uri], token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"], scope="records:read")
        return {"issuer": self.origin, "clientId": self.client_id}

    async def start(self):
        application = self.mcp.streamable_http_app()
        async def with_metadata(scope, receive, send):
            if scope["type"] == "http" and scope.get("method") == "POST":
                if scope["path"] == "/register":
                    self.registration_requests += 1
                elif scope["path"] == "/token":
                    self.token_requests += 1
            if scope["type"] != "http" or not scope.get("path", "").startswith("/.well-known/oauth-authorization-server"):
                return await application(scope, receive, send)
            start, chunks = None, []
            async def metadata_send(message):
                nonlocal start
                if message["type"] == "http.response.start":
                    start = message
                elif message["type"] == "http.response.body":
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body"):
                        raw = b"".join(chunks)
                        if start["status"] == 200 and self.cimd_supported is not None:
                            metadata = json.loads(raw)
                            metadata["client_id_metadata_document_supported"] = self.cimd_supported
                            raw = json.dumps(metadata).encode()
                        start["headers"] = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]
                        await send(start)
                        await send({"type": "http.response.body", "body": raw})
            await application(scope, receive, metadata_send)
        self.server = uvicorn.Server(uvicorn.Config(with_metadata, log_level="critical", access_log=False, lifespan="on", timeout_graceful_shutdown=1))
        self.task = asyncio.create_task(self.server.serve(sockets=[self.socket]))
        for _ in range(200):
            if self.server.started:
                return self
            if self.task.done():
                await self.task
            await asyncio.sleep(.01)
        raise TimeoutError("Local MCP fixture did not start")

    async def close(self):
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 5)


class ClientDocument:
    """Local HTTPS CIMD document; only the fixture AS trusts its private CA.

    The host sends the public URL as its client ID. The authorization server
    resolves it over real TLS, without disabling verification or external I/O.
    """
    async def start(self, folder, redirect_uri):
        from datetime import datetime, timedelta, timezone
        import ipaddress
        import ssl
        from aiohttp import web
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "MCP fixture only")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
                .sign(key, hashes.SHA256()))
        folder.mkdir(mode=0o700)
        certificate, private_key = folder / "fixture.pem", folder / "fixture.key"
        certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        private_key.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        private_key.chmod(0o600)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(certificate, private_key)
        self.trust = ssl.create_default_context(cafile=str(certificate))
        self.reads = 0
        self.redirect_uri = redirect_uri
        async def document(request):
            self.reads += 1
            return web.json_response({"client_id": self.url, "client_name": "Local CIMD fixture",
                "redirect_uris": [self.redirect_uri], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "scope": "records:read"})
        app = web.Application()
        app.router.add_get("/client.json", document)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=server_tls)
        await site.start()
        self.url = f"https://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/client.json"
        return self

    async def resolve(self):
        import httpx
        async with httpx.AsyncClient(verify=self.trust, trust_env=False, timeout=3) as client:
            response = await client.get(self.url)
            response.raise_for_status()
        value = response.json()
        assert value["client_id"] == self.url
        return OAuthClientInformationFull.model_validate(value)

    async def close(self):
        await self.runner.cleanup()


class LocalHttpPeer:
    """Finite wire peer for installed-host paging, TTL-zero and failure journeys.

    Only the server responses are scripted. Unified's transport, catalog,
    schema validation, operation recording and recovery run unchanged.
    """
    def __init__(self):
        self.requests, self.calls = [], []
        self.slow_finished = 0

    async def start(self):
        from aiohttp import web
        app = web.Application()
        app.router.add_route("*", "/mcp", self.request)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        self.port = self.site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        return self

    def facts(self):
        return {"url": self.url, "requests": self.requests,
                "calls": self.calls, "slowFinished": self.slow_finished}

    async def request(self, request):
        from aiohttp import web
        if request.method == "DELETE":
            return web.Response(status=200)
        if request.method != "POST":
            return web.Response(status=405)
        body = await request.json()
        method, params = body.get("method"), body.get("params", {})
        self.requests.append({"method": method, "cursorPresent": "cursor" in params,
                              "cursor": params.get("cursor")})
        if "id" not in body:
            return web.Response(status=202)
        capabilities = {"tools": {}, "resources": {}}
        if method == "server/discover":
            result = {"supportedVersions": ["2026-07-28"], "capabilities": capabilities,
                      "serverInfo": {"name": "Installed HTTP journey peer", "version": "1"}}
        elif method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": capabilities,
                      "serverInfo": {"name": "Installed HTTP journey peer", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": description,
                                "inputSchema": {"type": "object", "properties": {}}}
                       for name, description in [
                           ("read_value", "Read a finite value"),
                           ("recover_value", "Fail once then return a finite result"),
                           ("slow_value", "Wait longer than the caller's timeout")]], "ttlMs": 0}
        elif method in {"resources/list", "resources/templates/list"}:
            field = "resources" if method == "resources/list" else "resourceTemplates"
            # An empty string is an opaque *present* cursor, not the first page.
            if "cursor" not in params:
                row = ({"uri": "fixture://one", "name": "First resource"} if field == "resources"
                       else {"uriTemplate": "fixture://{name}", "name": "First template"})
                result = {field: [row], "nextCursor": ""}
            elif params["cursor"] == "":
                row = ({"uri": "fixture://two", "name": "Second resource"} if field == "resources"
                       else {"uriTemplate": "fixture://second/{name}", "name": "Second template"})
                result = {field: [row]}
            else:
                return web.json_response({"jsonrpc": "2.0", "id": body["id"],
                    "error": {"code": -32602, "message": "Unexpected fixture cursor"}})
        elif method == "resources/read":
            result = {"contents": [{"uri": params["uri"], "mimeType": "text/plain",
                                   "text": "Installed resource read"}]}
        elif method == "tools/call":
            name = params["name"]
            self.calls.append(name)
            if name == "slow_value":
                await asyncio.sleep(2.5)
                self.slow_finished += 1
            failed = name == "recover_value" and self.calls.count(name) == 1
            result = {"content": [{"type": "text", "text": "Deliberate HTTP tool failure" if
                                  failed else "Installed HTTP result"}],
                      "isError": failed,
                      "structuredContent": {"name": name, "calls": len(self.calls)}}
        else:
            return web.json_response({"jsonrpc": "2.0", "id": body["id"],
                "error": {"code": -32601, "message": "Unsupported fixture method"}})
        result = {"cacheScope": "private", "ttlMs": 60000, "resultType": "complete", **result}
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": result})

    async def close(self):
        await self.runner.cleanup()
