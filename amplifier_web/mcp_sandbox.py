"""An anonymous, separate-origin MCP App proxy, never a second app API.

The installed client owns the proxy/SDK code. This listener owns only delivery
and HTTP policy. Private documents reach it by the parent's bound postMessage
handshake, not by a bearer URL or a credentialed request to the proxy.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import re
import uuid
from urllib.parse import urlencode, urlsplit

from aiohttp import web

from .deployment import canonical_host, is_loopback, validate_origin

ASSET = re.compile(r"sandbox-[A-Za-z0-9_-]+\.js\Z")
PERMISSIONS = "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=(), payment=(), usb=()"


def validate(value, config):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"origin", "bind", "port", "tls"}:
        raise ValueError("mcp_sandbox accepts origin, bind, port, and tls.")
    origin = validate_origin(value.get("origin", ""))
    binds = value.get("bind", ["127.0.0.1"])
    if not isinstance(binds, list) or not binds or any(not isinstance(v, str) for v in binds):
        raise ValueError("mcp_sandbox.bind must name one or more listener addresses.")
    binds = list(dict.fromkeys(canonical_host(v) for v in binds))
    port, secure = value.get("port", 8942), value.get("tls", False)
    if type(port) is not int or not 1 <= port <= 65535 or type(secure) is not bool:
        raise ValueError("mcp_sandbox needs a valid port and a boolean tls setting.")
    host = canonical_host(urlsplit(origin).hostname)
    main_hosts = {"localhost", "127.0.0.1", "::1"}
    main_hosts.update(canonical_host(urlsplit(o).hostname) for o in config["public_origins"])
    if host in main_hosts:
        raise ValueError("Use a dedicated MCP sandbox hostname, not an app hostname on another port.")
    if any(not is_loopback(v) for v in binds) and not secure:
        raise ValueError("A non-loopback MCP sandbox listener requires TLS.")
    if secure and config["tls"]["method"] == "none":
        raise ValueError("mcp_sandbox.tls requires the app's configured TLS certificate and key.")
    if secure and not origin.startswith("https://"):
        raise ValueError("A TLS MCP sandbox needs an HTTPS public origin.")
    # HTTP development is local only. Remote deployments use HTTPS, optionally
    # terminated by an explicitly configured reverse proxy onto a loopback port.
    if origin.startswith("http://") and not (is_loopback(host) or host.endswith(".localhost")):
        raise ValueError("The MCP sandbox public origin requires HTTPS except for localhost development.")
    if config["tls"]["method"] != "none" and not origin.startswith("https://"):
        raise ValueError("An HTTPS app cannot embed an HTTP MCP sandbox.")
    return {"origin": origin, "bind": binds, "port": port, "tls": secure}


def parent_origins(config):
    scheme = "https" if config["tls"]["method"] != "none" else "http"
    return frozenset(config["public_origins"]) | frozenset(
        validate_origin(f"{scheme}://{host}:{config['port']}")
        for host in ("localhost", "127.0.0.1", "[::1]"))


def proxy_app(config, static_root):
    """No service, auth store, API routes, redirects, CORS, or cookie writer."""
    setting = config["mcp_sandbox"]
    expected_host = urlsplit(setting["origin"]).hostname
    roots = Path(static_root).resolve()
    parents = " ".join(sorted(parent_origins(config)))
    policy = ("default-src 'none'; script-src 'self' 'unsafe-inline'; "
              "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
              "media-src data: blob:; connect-src 'none'; frame-src 'none'; "
              "worker-src 'none'; object-src 'none'; base-uri 'self'; form-action 'none'; frame-ancestors " + parents)

    @web.middleware
    async def boundary(request, handler):
        try:
            host = canonical_host(urlsplit("//" + request.host).hostname or "")
        except ValueError:
            host = ""
        if host != expected_host:
            return web.Response(status=403, text="This sandbox Host is not configured.")
        # Credentials are neither inspected nor forwarded. This application has
        # no principal or capability they could authorize.
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        response.headers.update({
            "Content-Security-Policy": policy, "Permissions-Policy": PERMISSIONS,
            "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "cross-origin",
        })
        return response

    app = web.Application(middlewares=[boundary], client_max_size=1024)

    async def asset(request):
        name = request.match_info.get("name")
        relative = "sandbox.html" if name is None else "assets/" + name
        if name is not None and not ASSET.fullmatch(name):
            raise web.HTTPNotFound()
        path = roots / relative
        if not path.is_file() or not path.resolve().is_relative_to(roots):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={
            "Content-Type": "text/html; charset=utf-8" if name is None else "text/javascript; charset=utf-8"})

    app.router.add_get("/sandbox.html", asset)
    app.router.add_get("/assets/{name}", asset)
    return app


class Sandbox:
    def __init__(self, config, static_root=None):
        self.config = config
        self.root = Path(static_root) if static_root else Path(__file__).parent / "static"
        self.ready = False

    async def lifetime(self, app):
        setting = self.config.get("mcp_sandbox")
        if setting is None:
            yield
            return
        if not (self.root / "sandbox.html").is_file():
            raise ValueError("This installed client does not contain the MCP sandbox proxy.")
        from .cli import _listener_sockets
        from .tls import ssl_context
        secure = ssl_context(app["service"].data_dir, self.config) if setting["tls"] else None
        with ExitStack() as owned:
            sockets = owned.enter_context(_listener_sockets(setting["bind"], setting["port"]))
            runner = web.AppRunner(proxy_app(self.config, self.root), access_log=None)
            try:
                await runner.setup()
                for sock in sockets:
                    await web.SockSite(runner, sock, ssl_context=secure).start()
                self.ready = True
                yield
            finally:
                self.ready = False
                await runner.cleanup()

    def descriptor(self, host_origin):
        if not self.ready:
            raise ValueError("MCP App views need a separate sandbox origin. Configure mcp_sandbox in server.yaml and restart Amplifier.")
        host_origin = validate_origin(host_origin)
        if host_origin not in parent_origins(self.config):
            raise ValueError("This app origin is not configured for the MCP sandbox.")
        origin = self.config["mcp_sandbox"]["origin"]
        nonce = uuid.uuid4().hex
        return {"proxyUrl": origin + "/sandbox.html#" + urlencode({"parentOrigin": host_origin, "nonce": nonce}),
                "proxyOrigin": origin, "hostOrigin": host_origin, "nonce": nonce,
                # This first delivered profile denies requested network/device
                # grants. The client advertises these effective values, not the
                # resource's requests. Headers enforce the same restrictions.
                "csp": {}, "permissions": {}}