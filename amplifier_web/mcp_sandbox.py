"""An anonymous, separate-origin MCP App proxy, never a second app API.

The installed client owns the proxy/SDK code. This listener owns only delivery
and HTTP policy. Private documents reach it by the parent's bound postMessage
handshake, not by a bearer URL or a credentialed request to the proxy.

Default (``mcp_sandbox: None`` or ``{"mode": "auto"}``) runs automatically on a
separate local port and picks the strongest already-trusted, different-origin
address for each incoming client origin:
- Local loopback: ``mcp-sandbox.localhost`` when HTTP or covered by TLS SANs,
  otherwise the opposite already-certified loopback identity (``127.0.0.1`` <->
  ``localhost`` <-> ``[::1]``) so existing constrained/key-less CAs need zero
  re-trust, falling back to same host on the separate sandbox port.
- Remote / LAN / Tailscale / mobile: companion ``<name>-sandbox.local`` when
  covered by TLS SANs, otherwise the same hostname on the separate sandbox port
  (strict RFC 6454 different origin with zero extra domain or cert setup). On
  Windows, auto mode stays loopback-only unless ``mcp_sandbox.bind`` is
  explicitly configured, so it does not open an unallowed LAN port and trigger
  a Windows Defender Firewall Block rule.
"""
from __future__ import annotations

from contextlib import ExitStack
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
import sys
import uuid
from urllib.parse import urlencode, urlsplit

from aiohttp import web

from .deployment import canonical_host, is_loopback, resolve_path, validate_origin

LOG = logging.getLogger(__name__)
ASSET = re.compile(r"sandbox-[A-Za-z0-9_-]+\.js\Z")
PERMISSIONS = "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=(), payment=(), usb=()"
DEDICATED_LOCAL_HOST = "mcp-sandbox.localhost"


def _format_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _origin_for(scheme: str, host: str, port: int) -> str:
    return validate_origin(f"{scheme}://{_format_host(host)}:{port}")


def _auto_binds(setting, config_bind: list[str]) -> list[str]:
    """Return auto-mode listener addresses, keeping Windows loopback-only by default.

    On Windows, binding an unannounced second port (e.g. 8943 or an ephemeral
    port) on a non-loopback LAN address triggers Windows Defender Firewall
    Query User blanket Block rules for the per-generation pythonw.exe, which
    override port-based Allow rules and break the main app port. Explicit
    mcp_sandbox.bind is always honored.
    """
    if isinstance(setting, dict) and setting.get("bind"):
        return list(setting["bind"])
    if sys.platform == "win32":
        mapped: list[str] = []
        for host in config_bind:
            if is_loopback(host):
                mapped.append(host)
            elif host == "0.0.0.0":
                mapped.append("127.0.0.1")
            elif host == "::":
                mapped.append("::1")
        return list(dict.fromkeys(mapped)) or ["127.0.0.1"]
    return list(config_bind)


def validate(value, config):
    if value is None:
        return None
    if value is False:
        return {"mode": "off"}
    if not isinstance(value, dict):
        raise ValueError("mcp_sandbox accepts null, false, or a mapping.")
    mode = value.get("mode")
    if mode == "off":
        if set(value) - {"mode"}:
            raise ValueError("mcp_sandbox mode 'off' accepts no other keys.")
        return {"mode": "off"}
    if mode == "auto" or (mode is None and "origin" not in value):
        if set(value) - {"mode", "bind", "port", "tls"}:
            raise ValueError("mcp_sandbox auto mode accepts mode, bind, port, and tls.")
        result: dict = {"mode": "auto"}
        if "bind" in value and value["bind"] is not None:
            binds = value["bind"]
            if not isinstance(binds, list) or not binds or any(not isinstance(v, str) for v in binds):
                raise ValueError("mcp_sandbox.bind must name one or more listener addresses.")
            result["bind"] = list(dict.fromkeys(canonical_host(v) for v in binds))
        if "port" in value and value["port"] is not None:
            port = value["port"]
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("mcp_sandbox needs a valid port.")
            if port == config["port"]:
                raise ValueError("mcp_sandbox.port must differ from the main app port.")
            result["port"] = port
        if "tls" in value and value["tls"] is not None:
            secure = value["tls"]
            if type(secure) is not bool:
                raise ValueError("mcp_sandbox.tls must be a boolean.")
            if secure and config["tls"]["method"] == "none":
                raise ValueError("mcp_sandbox.tls requires the app's configured TLS certificate and key.")
            result["tls"] = secure
        binds = _auto_binds(result, config["bind"])
        secure = result.get("tls", config["tls"]["method"] != "none")
        if any(not is_loopback(v) for v in binds) and not secure:
            raise ValueError("A non-loopback MCP sandbox listener requires TLS.")
        return result
    if mode not in (None, "custom"):
        raise ValueError("mcp_sandbox.mode must be 'auto', 'custom', or 'off'.")
    if set(value) - {"mode", "origin", "bind", "port", "tls"}:
        raise ValueError("mcp_sandbox accepts origin, bind, port, and tls.")
    origin = validate_origin(value.get("origin", ""))
    binds = value.get("bind", ["127.0.0.1"])
    if not isinstance(binds, list) or not binds or any(not isinstance(v, str) for v in binds):
        raise ValueError("mcp_sandbox.bind must name one or more listener addresses.")
    binds = list(dict.fromkeys(canonical_host(v) for v in binds))
    port, secure = value.get("port", 8942), value.get("tls", False)
    if type(port) is not int or not 1 <= port <= 65535 or type(secure) is not bool:
        raise ValueError("mcp_sandbox needs a valid port and a boolean tls setting.")
    if origin in parent_origins(config):
        raise ValueError("Use a separate MCP sandbox origin from Amplifier.")
    host = canonical_host(urlsplit(origin).hostname)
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


def _read_cert_sans(data_dir: Path | None, config: dict) -> tuple[frozenset[str], frozenset[str]]:
    """Read served leaf SANs without failing startup if unavailable."""
    if data_dir is None or config["tls"]["method"] == "none" or not config["tls"].get("cert"):
        return frozenset(), frozenset()
    try:
        from cryptography import x509
        if os.name == "nt":
            from .windows_tls import keyless_identity
            identity = keyless_identity(data_dir)
            if identity is not None:
                leaf = x509.load_der_x509_certificate(identity[1])
            else:
                leaf = x509.load_pem_x509_certificates(
                    resolve_path(data_dir, config["tls"]["cert"]).read_bytes())[0]
        else:
            leaf = x509.load_pem_x509_certificates(
                resolve_path(data_dir, config["tls"]["cert"]).read_bytes())[0]
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        dns = frozenset(name.lower().rstrip(".") for name in san.get_values_for_type(x509.DNSName))
        ips = frozenset(str(addr) for addr in san.get_values_for_type(x509.IPAddress))
        return dns, ips
    except Exception:
        return frozenset(), frozenset()


def _dns_covered(host: str, dns_names: frozenset[str]) -> bool:
    target = host.lower().rstrip(".")
    for name in dns_names:
        if target == name:
            return True
        if (name.startswith("*.") and target.count(".") == name.count(".")
                and target.split(".", 1)[1] == name[2:]):
            return True
    return False


def _host_covered(host: str, dns_names: frozenset[str], ip_names: frozenset[str]) -> bool:
    try:
        return str(ipaddress.ip_address(host)) in ip_names
    except ValueError:
        return _dns_covered(host, dns_names)


def _auto_allowed_hosts(config: dict, cert_dns: frozenset[str], cert_ips: frozenset[str]) -> tuple[frozenset[str], frozenset[str]]:
    hosts = {DEDICATED_LOCAL_HOST, "localhost", "127.0.0.1", "::1"}
    wildcards: set[str] = set()
    for origin in config["public_origins"]:
        hostname = canonical_host(urlsplit(origin).hostname)
        hosts.add(hostname)
        if hostname.endswith(".local"):
            hosts.add(f"{hostname.removesuffix('.local')}-sandbox.local")
    for name in cert_dns:
        if name.startswith("*."):
            wildcards.add(name.lower().rstrip("."))
        else:
            try:
                hosts.add(canonical_host(name))
            except ValueError:
                pass
    for addr in cert_ips:
        try:
            hosts.add(canonical_host(addr))
        except ValueError:
            pass
    return frozenset(hosts), frozenset(wildcards)


def proxy_app(config, static_root, *, allowed_hosts: frozenset[str] | None = None,
              allowed_wildcards: frozenset[str] = frozenset()):
    """No service, auth store, API routes, redirects, CORS, or cookie writer."""
    setting = config.get("mcp_sandbox")
    if allowed_hosts is None:
        if isinstance(setting, dict) and "origin" in setting:
            allowed_hosts = frozenset({canonical_host(urlsplit(setting["origin"]).hostname)})
        else:
            allowed_hosts, allowed_wildcards = _auto_allowed_hosts(config, frozenset(), frozenset())
    roots = Path(static_root).resolve()
    parents = " ".join(sorted(parent_origins(config)))
    policy = ("default-src 'none'; script-src 'self' 'unsafe-inline'; "
              "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
              "media-src data: blob:; connect-src 'none'; frame-src 'none'; "
              "worker-src 'none'; object-src 'none'; base-uri 'self'; form-action 'none'; frame-ancestors " + parents)

    from .trusted_proxies import ProxyHeaderError, parse_trusted_networks, resolve_proxied_request
    trusted_networks = parse_trusted_networks(config.get("trusted_proxies", []))

    @web.middleware
    async def boundary(request, handler):
        try:
            request = resolve_proxied_request(request, trusted_networks)
        except ProxyHeaderError as exc:
            return web.Response(status=400, text=str(exc))
        try:
            host = canonical_host(urlsplit("//" + request.host).hostname or "")
        except ValueError:
            host = ""
        if host not in allowed_hosts and not (allowed_wildcards and _dns_covered(host, allowed_wildcards)):
            return web.Response(status=403, text="This sandbox Host is not configured.")
        # Credentials are neither inspected, logged, nor forwarded. This
        # application has no principal or capability they could authorize.
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        response.headers.update({
            "Content-Security-Policy": policy, "Permissions-Policy": PERMISSIONS,
            "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "cross-origin",
            "Origin-Agent-Cluster": "?1",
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


def _bind_auto_sockets(binds: list[str], app_port: int, preferred_port: int | None):
    """Bind the automatic sandbox listener on a free port without colliding with the app."""
    from .cli import _listener_sockets
    candidates: list[int] = []
    if preferred_port is not None:
        candidates.append(preferred_port)
    else:
        nxt = app_port + 1 if app_port < 65535 else 8942
        if nxt != app_port:
            candidates.append(nxt)
    # Try preferred port(s) first, then OS-assigned ephemeral port so startup never fails
    # and Windows never spawns netsh/64-port probes for a per-boot ephemeral listener.
    last_error: BaseException | None = None
    for candidate in candidates:
        stack = ExitStack()
        try:
            sockets = stack.enter_context(_listener_sockets(binds, candidate))
            return stack, sockets, sockets[0].getsockname()[1]
        except (OSError, SystemExit) as exc:
            stack.close()
            last_error = exc
            if preferred_port is not None:
                raise
    for _ in range(4):
        probe_family = socket.AF_INET6 if ":" in binds[0] and binds[0] != "0.0.0.0" else socket.AF_INET
        probe_addr = ("::" if binds[0] == "::" else "::1" if binds[0] == "::1" else "127.0.0.1", 0)
        try:
            with socket.socket(probe_family, socket.SOCK_STREAM) as probe:
                probe.bind(probe_addr)
                ephemeral = probe.getsockname()[1]
        except OSError as exc:
            last_error = exc
            continue
        if ephemeral == app_port:
            continue
        stack = ExitStack()
        try:
            sockets = stack.enter_context(_listener_sockets(binds, ephemeral))
            return stack, sockets, sockets[0].getsockname()[1]
        except (OSError, SystemExit) as exc:
            stack.close()
            last_error = exc
    raise RuntimeError(f"Could not bind MCP sandbox listener: {last_error}")


class Sandbox:
    def __init__(self, config, static_root=None):
        self.config = config
        self.root = Path(static_root) if static_root else Path(__file__).parent / "static"
        self.ready = False
        self.mode = self._mode(config.get("mcp_sandbox"))
        self.port: int | None = None
        self.secure: bool = config["tls"]["method"] != "none"
        self.cert_hosts: frozenset[str] = frozenset()
        self.cert_ips: frozenset[str] = frozenset()
        self.bound_families: frozenset[int] = frozenset()
        self.dropped_non_loopback_binds: frozenset[str] = frozenset()
        self.unavailable_reason: str | None = None

    @staticmethod
    def _mode(setting) -> str:
        if setting is None:
            return "auto"
        if isinstance(setting, dict) and setting.get("mode") == "off":
            return "off"
        if isinstance(setting, dict) and "origin" in setting:
            return "custom"
        return "auto"

    async def lifetime(self, app):
        setting = self.config.get("mcp_sandbox")
        self.mode = self._mode(setting)
        if self.mode == "off":
            self.unavailable_reason = "MCP App sandbox is disabled in server configuration."
            yield
            return
        if not (self.root / "sandbox.html").is_file():
            if self.mode == "custom":
                raise ValueError("This installed client does not contain the MCP sandbox proxy.")
            self.unavailable_reason = "This installed client does not contain the MCP sandbox proxy."
            LOG.warning("MCP sandbox disabled: %s", self.unavailable_reason)
            yield
            return
        from .cli import _listener_sockets
        from .tls import ssl_context
        data_dir = app["service"].data_dir if "service" in app else None
        if self.mode == "custom":
            self.secure = bool(setting["tls"])
            secure_ctx = ssl_context(data_dir, self.config) if self.secure else None
            with ExitStack() as owned:
                sockets = owned.enter_context(_listener_sockets(setting["bind"], setting["port"]))
                self.port = setting["port"]
                self.bound_families = frozenset(sock.family for sock in sockets)
                runner = web.AppRunner(proxy_app(self.config, self.root), access_log=None)
                try:
                    await runner.setup()
                    for sock in sockets:
                        await web.SockSite(runner, sock, ssl_context=secure_ctx).start()
                    self.ready = True
                    self.unavailable_reason = None
                    yield
                finally:
                    self.ready = False
                    await runner.cleanup()
            return

        # Automatic turnkey Option A mode: non-fatal if port/TLS cannot start so
        # the main Amplifier app always stays available.
        binds = _auto_binds(setting, self.config["bind"])
        explicit_bind = isinstance(setting, dict) and bool(setting.get("bind"))
        dropped_non_loopback = (
            frozenset()
            if explicit_bind
            else frozenset(
                host for host in self.config["bind"] if not is_loopback(host) and host not in binds
            )
        )
        preferred_port = setting.get("port") if isinstance(setting, dict) else None
        self.secure = (setting["tls"] if isinstance(setting, dict) and "tls" in setting
                       else self.config["tls"]["method"] != "none")
        try:
            secure_ctx = ssl_context(data_dir, self.config) if self.secure else None
            self.cert_hosts, self.cert_ips = _read_cert_sans(data_dir, self.config) if self.secure else (frozenset(), frozenset())
            owned, sockets, bound_port = _bind_auto_sockets(binds, self.config["port"], preferred_port)
        except (OSError, ValueError, RuntimeError, SystemExit, NotImplementedError) as exc:
            self.unavailable_reason = f"MCP App sandbox listener could not start: {exc}"
            LOG.warning("%s", self.unavailable_reason)
            yield
            return
        with owned:
            from .setup_proxy import register_amplifier_port, unregister_amplifier_port
            self.port = bound_port
            register_amplifier_port(bound_port)
            self.bound_families = frozenset(sock.family for sock in sockets)
            self.dropped_non_loopback_binds = dropped_non_loopback
            allowed, wildcards = _auto_allowed_hosts(self.config, self.cert_hosts, self.cert_ips)
            runner = web.AppRunner(
                proxy_app(self.config, self.root, allowed_hosts=allowed, allowed_wildcards=wildcards),
                access_log=None,
            )
            try:
                await runner.setup()
                for sock in sockets:
                    await web.SockSite(runner, sock, ssl_context=secure_ctx).start()
                self.ready = True
                self.unavailable_reason = None
                yield
            finally:
                self.ready = False
                unregister_amplifier_port(bound_port)
                self.dropped_non_loopback_binds = frozenset()
                await runner.cleanup()

    def resolve_candidates(self, host_origin: str) -> list[str]:
        host_origin = validate_origin(host_origin)
        if host_origin not in parent_origins(self.config):
            raise ValueError("This app origin is not configured for the MCP sandbox.")
        if self.mode == "custom":
            return [self.config["mcp_sandbox"]["origin"]]
        if self.port is None:
            raise ValueError("MCP App sandbox is not ready.")
        scheme = "https" if self.secure else "http"
        host = canonical_host(urlsplit(host_origin).hostname)
        if not is_loopback(host) and self.dropped_non_loopback_binds:
            raise ValueError(
                "The automatic MCP App sandbox listens on loopback only on Windows to avoid Windows Defender "
                "Firewall blocks (local access via https://127.0.0.1 still works on this PC). To open MCP Apps "
                "from another LAN device, add a Windows Defender Firewall TCP Allow rule for a fixed "
                "mcp_sandbox.port before restarting with mcp_sandbox.bind configured in server.yaml."
            )
        has_v4 = not self.bound_families or socket.AF_INET in self.bound_families
        has_v6 = not self.bound_families or socket.AF_INET6 in self.bound_families

        def _usable_cert(candidate_host: str) -> bool:
            if not self.secure:
                return True
            if not self.cert_hosts and not self.cert_ips:
                # If cert SAN inspection wasn't available (e.g. unit test), only
                # trust the host the client already reached.
                return candidate_host == host
            return _host_covered(candidate_host, self.cert_hosts, self.cert_ips)

        candidates: list[str] = []
        if is_loopback(host):
            # 1. Dedicated RFC 6761 subdomain when HTTP or covered by leaf cert.
            if (not self.secure) or _usable_cert(DEDICATED_LOCAL_HOST):
                candidates.append(DEDICATED_LOCAL_HOST)
            # 2. Opposite already-certified loopback identity (zero re-trust on
            # existing Windows key-less & macOS/Linux 4-name constrained CAs).
            if host == "127.0.0.1":
                candidates.extend(["localhost", *(["::1"] if has_v6 else [])])
            elif host == "localhost":
                candidates.extend([*(["127.0.0.1"] if has_v4 else []), *(["::1"] if has_v6 else [])])
            else:
                candidates.extend([*(["127.0.0.1"] if has_v4 else []), "localhost"])
            candidates.append(host)
        else:
            if host.endswith(".local"):
                lan_sandbox = f"{host.removesuffix('.local')}-sandbox.local"
                if _usable_cert(lan_sandbox):
                    candidates.append(lan_sandbox)
            candidates.append(host)

        resolved: list[str] = []
        for candidate in candidates:
            if not _usable_cert(candidate):
                continue
            origin = _origin_for(scheme, candidate, self.port)
            if origin != host_origin and origin not in resolved:
                resolved.append(origin)
        if not resolved:
            raise ValueError("Could not resolve a separate MCP sandbox origin for this host.")
        return resolved

    def resolve_origin(self, host_origin: str) -> str:
        return self.resolve_candidates(host_origin)[0]

    def status_for(self, host_origin: str) -> dict:
        if not self.ready:
            return {
                "ready": False,
                "mode": self.mode,
                "message": self.unavailable_reason or "MCP App sandbox is not ready.",
            }
        try:
            proxy_origin = self.resolve_origin(host_origin)
        except ValueError as exc:
            return {"ready": False, "mode": self.mode, "message": str(exc)}
        return {"ready": True, "mode": self.mode, "proxyOrigin": proxy_origin}

    def descriptor(self, host_origin):
        if not self.ready:
            raise ValueError(
                self.unavailable_reason
                or "MCP App views need a separate sandbox origin. Configure mcp_sandbox in server.yaml and restart Amplifier."
            )
        host_origin = validate_origin(host_origin)
        origins = self.resolve_candidates(host_origin)
        def _entry(origin: str) -> dict:
            nonce = uuid.uuid4().hex
            return {
                "proxyUrl": origin + "/sandbox.html#" + urlencode({"parentOrigin": host_origin, "nonce": nonce}),
                "proxyOrigin": origin,
                "nonce": nonce,
            }
        primary = _entry(origins[0])
        fallbacks = [_entry(origin) for origin in origins[1:]]
        return {**primary, "hostOrigin": host_origin,
                **({"fallbackProxies": fallbacks} if fallbacks else {}),
                # This first delivered profile denies requested network/device
                # grants. The client advertises these effective values, not the
                # resource's requests. Headers enforce the same restrictions.
                "csp": {}, "permissions": {}}
