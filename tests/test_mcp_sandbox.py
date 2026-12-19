"""The proxy listener owns neither user data nor application authentication."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

from amplifier_web.deployment import validate_server, setting_set
from amplifier_web.mcp_sandbox import Sandbox, proxy_app
from amplifier_web.service import AppService, AppError
from amplifier_web.smart_canvas import SmartCanvas
from amplifier_web.mcp_view_recovery import inspect as inspect_view, source as view_source
from amplifier_web.canvas_library import load as load_canvas


def configured(**overrides):
    return validate_server({"mcp_sandbox": {
        "origin": "http://mcp.localhost:8942", **overrides}})


@pytest.mark.parametrize("origin", [
    "http://localhost:8941", "http://127.0.0.1:8941", "http://[::1]:8941",
    "http://mcp.example", "https://u:p@mcp.example",
    "https://mcp.example/path", "https://mcp.example?token=secret",
])
def test_reject_same_origin_or_invalid_proxy_origin(origin):
    with pytest.raises(ValueError):
        configured(origin=origin)


def test_explicit_proxy_settings_and_off_mode_are_actionable():
    # None stays the canonical default (Option A automatic turnkey mode at runtime).
    assert validate_server({})["mcp_sandbox"] is None
    assert validate_server({"mcp_sandbox": False})["mcp_sandbox"] == {"mode": "off"}
    assert validate_server({"mcp_sandbox": {"mode": "off"}})["mcp_sandbox"] == {"mode": "off"}
    assert validate_server({"mcp_sandbox": {"mode": "auto"}})["mcp_sandbox"] == {"mode": "auto"}
    with pytest.raises(ValueError, match="differ from the main app port"):
        validate_server({"mcp_sandbox": {"mode": "auto", "port": 8941}})

    config = setting_set(validate_server({}), "mcp_sandbox",
                         {"origin": "http://mcp.localhost:8942"})
    sandbox = Sandbox(config)
    with pytest.raises(ValueError, match="Configure mcp_sandbox"):
        sandbox.descriptor("http://localhost:8941")
    sandbox.ready = True
    first, second = (sandbox.descriptor("http://localhost:8941") for _ in range(2))
    assert first["proxyOrigin"] != first["hostOrigin"]
    assert first["nonce"] != second["nonce"]
    assert parse_qs(urlsplit(first["proxyUrl"]).fragment) == {
        "parentOrigin": [first["hostOrigin"]], "nonce": [first["nonce"]]}
    assert first["csp"] == first["permissions"] == {}
    with pytest.raises(ValueError, match="origin"):
        sandbox.descriptor("https://unconfigured.example")


def test_remote_app_supports_distinct_host_or_port_without_weakening_tls_rules():
    config = validate_server({
        "bind": ["0.0.0.0"], "public_origins": ["https://app.example"],
        "tls": {"method": "ca", "cert": "cert.pem", "key": "key.pem"},
        "mcp_sandbox": {"origin": "https://tools.example", "bind": ["127.0.0.1"], "tls": False},
    })
    assert config["mcp_sandbox"]["bind"] == ["127.0.0.1"]
    # Option A: same hostname on a different port is a valid distinct RFC 6454 origin.
    same_host_port = validate_server({**config, "mcp_sandbox": {"origin": "https://app.example:8942", "tls": True}})
    assert same_host_port["mcp_sandbox"]["origin"] == "https://app.example:8942"
    # Same exact origin is still rejected.
    with pytest.raises(ValueError, match="separate MCP sandbox origin"):
        validate_server({**config, "mcp_sandbox": {"origin": "https://app.example", "tls": True}})
    with pytest.raises(ValueError, match="requires TLS"):
        configured(bind=["0.0.0.0"])
    with pytest.raises(ValueError, match="cannot embed"):
        validate_server({**config, "mcp_sandbox": {"origin": "http://mcp.localhost:8942"}})


def test_app_owned_tls_names_include_auto_sandbox_without_widening_constrained_ca():
    from amplifier_web.tls import _names
    config = validate_server({
        "tls": {"method": "ca", "cert": "cert.pem", "key": "key.pem"},
        "public_origins": ["https://app.example"],
        "mcp_sandbox": {"origin": "https://tools.example", "tls": True},
    })
    hosts, _ = _names(config, computer=False)
    assert "tools.example" in hosts
    assert config["public_origins"] == ["https://app.example"]

    # Unconstrained local CAs (computer=True) include mcp-sandbox.localhost for auto mode,
    # while constrained consumer CAs (computer=False) keep their exact 4-name set intact.
    default_https = validate_server({
        "tls": {"method": "ca", "cert": "cert.pem", "key": "key.pem"},
        "public_origins": ["https://localhost:8941", "https://amplifier-0123456789abcdef0123456789abcdef.local:8941"],
    })
    unconstrained_hosts, _ = _names(default_https, computer=True)
    constrained_hosts, constrained_ips = _names(default_https, computer=False)
    assert "mcp-sandbox.localhost" in unconstrained_hosts
    assert set(constrained_hosts) == {"localhost", "amplifier-0123456789abcdef0123456789abcdef.local"}
    assert set(constrained_ips) == {"127.0.0.1", "::1"}


def test_certificate_checks_validate_custom_sandbox_san(tmp_path):
    from amplifier_web.tls import setup_local_ca, certificate_checks
    config = validate_server({
        "public_origins": ["https://localhost:8941"],
        "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"},
    })
    setup_local_ca(tmp_path, config, constrain_names=False)
    # Adding a custom sandbox host not yet in leaf.crt must be flagged by certificate_checks.
    custom = validate_server({
        **config,
        "mcp_sandbox": {"origin": "https://sandbox.custom.test:8942", "tls": True},
    })
    checks = certificate_checks(tmp_path, custom)
    assert any(not c["ok"] and "sandbox.custom.test" in c["message"] for c in checks)
    # Rotating the leaf (preserving CA) covers the sandbox SAN cleanly.
    setup_local_ca(tmp_path, custom, force=True, constrain_names=False)
    checks_after = certificate_checks(tmp_path, custom)
    assert any(c["ok"] and "sandbox.custom.test" in c["message"] for c in checks_after)


async def test_only_proxy_assets_no_authenticated_routes_or_cookie_responses(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "sandbox.html").write_text("<!doctype html><script src='/assets/sandbox-proxy.js'></script>")
    (tmp_path / "assets/sandbox-proxy.js").write_text("// canonical client fixture")
    (tmp_path / "assets/main.js").write_text("private")
    (tmp_path / "outside").write_text("private")
    async with TestClient(TestServer(proxy_app(configured(), tmp_path))) as client:
        headers = {"Host": "mcp.localhost:8942", "Cookie": "amplifier_unified_session=not-authority",
                   "Authorization": "Bearer not-authority"}
        for path in ("/sandbox.html", "/assets/sandbox-proxy.js"):
            response = await client.get(path, headers=headers)
            assert response.status == 200
            assert "Set-Cookie" not in response.headers
            assert "Access-Control-Allow-Origin" not in response.headers
            assert response.headers["Origin-Agent-Cluster"] == "?1"
            csp = response.headers["Content-Security-Policy"]
            assert "connect-src 'none'" in csp and "frame-src 'none'" in csp
            assert "frame-ancestors http://127.0.0.1:8941" in csp
            assert response.headers["Referrer-Policy"] == "no-referrer"
        for path in ("/api/state", "/api/actions", "/login", "/sw.js", "/assets/main.js",
                     "/assets/../outside", "/sandbox.html/anything"):
            response = await client.get(path, headers=headers, allow_redirects=False)
            assert response.status == 404
            assert "Set-Cookie" not in response.headers
        assert (await client.post("/sandbox.html", headers=headers)).status == 405
        assert (await client.get("/sandbox.html", headers={"Host": "localhost:8942"})).status == 403
        assert not (set(client.server.app) & {"service", "sessions", "control_token", "session_secret"})


async def test_proxy_rejects_symlink_outside_selected_static_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "private.html"
    outside.write_text("private")
    (root / "sandbox.html").symlink_to(outside)
    async with TestClient(TestServer(proxy_app(configured(), root))) as client:
        assert (await client.get("/sandbox.html", headers={"Host": "mcp.localhost:8942"})).status == 404


async def test_off_mode_lifetime_does_not_start_listener():
    sandbox = Sandbox(validate_server({"mcp_sandbox": {"mode": "off"}}))
    life = sandbox.lifetime({})
    await anext(life)
    assert not sandbox.ready
    assert sandbox.status_for("http://localhost:8941")["ready"] is False
    with pytest.raises(StopAsyncIteration):
        await anext(life)


async def test_auto_mode_starts_turnkey_http_loopback_and_picks_mcp_sandbox_localhost(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "sandbox.html").write_text("<!doctype html><script src='/assets/sandbox-proxy.js'></script>")
    (tmp_path / "assets/sandbox-proxy.js").write_text("// proxy")
    config = validate_server({"port": 0 if False else 8941, "bind": ["127.0.0.1"]})
    sandbox = Sandbox(config, tmp_path)
    life = sandbox.lifetime({})
    await anext(life)
    try:
        assert sandbox.ready
        assert sandbox.port is not None and sandbox.port != config["port"]
        desc = sandbox.descriptor("http://localhost:8941")
        assert desc["proxyOrigin"] == f"http://mcp-sandbox.localhost:{sandbox.port}"
        assert sandbox.status_for("http://localhost:8941")["ready"] is True
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(life)
    assert not sandbox.ready


async def test_upgrade_cert_assumptions_constrained_and_unconstrained_cas(tmp_path):
    """Verify Option A origin selection against real X.509 local CAs without re-trust."""
    from amplifier_web.tls import setup_local_ca
    static_root = tmp_path / "static"
    (static_root / "assets").mkdir(parents=True)
    (static_root / "sandbox.html").write_text("<!doctype html>")
    (static_root / "assets/sandbox-proxy.js").write_text("// proxy")

    # 1. Existing constrained 4-name consumer CA (macOS/Linux upgrade): no mcp-sandbox.localhost SAN.
    constrained_dir = tmp_path / "constrained"
    stable = "amplifier-0123456789abcdef0123456789abcdef.local"
    constrained_cfg = validate_server({
        "bind": ["127.0.0.1"], "port": 8941,
        "public_origins": ["https://localhost:8941", f"https://{stable}:8941"],
        "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"},
    })
    setup_local_ca(constrained_dir, constrained_cfg, constrain_names=True)
    sandbox = Sandbox(constrained_cfg, static_root)
    life = sandbox.lifetime({"service": SimpleNamespace(data_dir=constrained_dir)})
    await anext(life)
    try:
        assert sandbox.ready
        # Existing desktop on localhost -> opposite certified loopback 127.0.0.1:<sandbox_port>
        assert sandbox.descriptor("https://localhost:8941")["proxyOrigin"] == f"https://127.0.0.1:{sandbox.port}"
        # Existing Windows-style desktop on 127.0.0.1 -> opposite certified loopback localhost:<sandbox_port>
        assert sandbox.descriptor("https://127.0.0.1:8941")["proxyOrigin"] == f"https://localhost:{sandbox.port}"
        # Remote/LAN client on amplifier-<uuid>.local -> same certified host on separate port
        assert sandbox.descriptor(f"https://{stable}:8941")["proxyOrigin"] == f"https://{stable}:{sandbox.port}"
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(life)

    # 2. Unconstrained local CA (spark-2 / spark-1 / fresh POSIX server): covers mcp-sandbox.localhost & ts.net.
    unconstrained_dir = tmp_path / "unconstrained"
    unconstrained_cfg = validate_server({
        "bind": ["127.0.0.1"], "port": 8443,
        "public_origins": ["https://spark-2.tail8f3c4e.ts.net:8443"],
        "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"},
    })
    setup_local_ca(unconstrained_dir, unconstrained_cfg, constrain_names=False)
    sandbox2 = Sandbox(unconstrained_cfg, static_root)
    life2 = sandbox2.lifetime({"service": SimpleNamespace(data_dir=unconstrained_dir)})
    await anext(life2)
    try:
        assert sandbox2.ready
        # Local browser gets dedicated mcp-sandbox.localhost SAN automatically.
        assert sandbox2.descriptor("https://localhost:8443")["proxyOrigin"] == f"https://mcp-sandbox.localhost:{sandbox2.port}"
        # Remote Tailscale/mobile browser gets same certified hostname on separate sandbox port.
        assert sandbox2.descriptor("https://spark-2.tail8f3c4e.ts.net:8443")["proxyOrigin"] == f"https://spark-2.tail8f3c4e.ts.net:{sandbox2.port}"
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(life2)


async def test_missing_installed_asset_fails_custom_but_degrades_gracefully_in_auto(tmp_path):
    sandbox_custom = Sandbox(configured(), tmp_path)
    with pytest.raises(ValueError, match="installed client"):
        await anext(sandbox_custom.lifetime({}))

    sandbox_auto = Sandbox(validate_server({}), tmp_path)
    life = sandbox_auto.lifetime({})
    await anext(life)
    assert not sandbox_auto.ready
    assert "installed client" in (sandbox_auto.unavailable_reason or "")
    with pytest.raises(StopAsyncIteration):
        await anext(life)


async def test_first_class_agent_authored_mcp_app_in_canvas(tmp_path):
    service = AppService(tmp_path, workspace=str(tmp_path))
    service.smart_canvas = SmartCanvas(service)
    try:
        await service.dispatch("session.create", {"title": "Agent UX"})
        sid = service.state["selectedSessionId"]
        html = "<!doctype html><html><body><div id='app'>Hello MCP App</div></body></html>"
        receipt = await service.app_bridge("dispatch", {
            "action": "canvas.show",
            "args": {
                "kind": "mcp-app",
                "title": "Budget Planner",
                "content": html,
                "data": {"currency": "USD", "items": [10, 20]},
            },
        }, sid)
        cid = receipt["result"]["id"]
        canvas = service.state["canvas"]
        assert canvas["kind"] == "mcp-app"
        assert canvas["mcp"]["author"] == "agent"
        assert canvas["mcp"]["allowedTools"] == []
        assert canvas["mcp"]["toolArguments"] == {"currency": "USD", "items": [10, 20]}

        status = inspect_view(service, cid)
        assert status["status"] == "ready"
        assert status["author"] == "agent"
        assert status["canReconnect"] is False
        assert view_source(service, cid) == html

        # Agent-authored MCP Apps cannot invoke external Smart Tools.
        with pytest.raises(AppError, match="not granted"):
            service.smart_canvas.admit_call({"canvasId": cid, "name": "any_tool"})
        assert await service.smart_canvas.resource(cid, "list") == {"resources": []}
        assert await service.smart_canvas.resource(cid, "templates") == {"resourceTemplates": []}

        # ui/update-model-context persists untrusted app context for the agent across reload.
        await service.dispatch("smartTools.context", {
            "canvasId": cid,
            "context": {"structuredContent": {"selectedItem": 20}},
        })
        await service.dispatch("canvas.close")
        load_canvas(service.state, service.db, cid)
        assert service.state["canvas"]["mcp"]["context"]["structuredContent"] == {"selectedItem": 20}
    finally:
        await service.close()


async def test_e2e_http_agent_authored_mcp_app_with_live_auto_sandbox(authenticated_client, tmp_path):
    """End-to-end HTTP proof: create_app auto-starts sandbox, serves descriptor + live proxy assets."""
    from amplifier_web.server import create_app
    from test_service import Runtime
    import aiohttp

    app = await create_app(tmp_path / "data", workspace=tmp_path, runtime=Runtime(), voice=False,
                           preload_providers=False, background_updates=False)
    client = await authenticated_client(app)
    service = app["service"]
    await service.dispatch("session.create", {"title": "E2E MCP App"})
    sid = service.state["selectedSessionId"]
    html = "<!doctype html><html><body><h1>Live Agent App</h1></body></html>"
    receipt = await service.app_bridge("dispatch", {
        "action": "canvas.show",
        "args": {"kind": "mcp-app", "title": "Live Dashboard", "content": html, "data": {"step": 1}},
    }, sid)
    cid = receipt["result"]["id"]

    # Adjust parent_origins to include aiohttp TestServer's dynamic port for this test.
    test_port = client.server.port
    app["server_config"]["port"] = test_port
    app["mcp_sandbox"].config["port"] = test_port

    status = await (await client.get(f"/api/canvas/{cid}/status")).json()
    assert status["status"] == "ready"
    assert status["author"] == "agent"
    assert status["sandbox"]["ready"] is True
    assert status["sandbox"]["mode"] == "auto"

    tools_resp = await (await client.get(f"/api/canvas/{cid}/tools")).json()
    assert tools_resp == {"tools": []}

    sb_resp = await client.get(f"/api/canvas/{cid}/sandbox")
    assert sb_resp.status == 200
    descriptor = await sb_resp.json()
    assert descriptor["html"] == html
    assert descriptor["proxyOrigin"] != descriptor["hostOrigin"]
    assert descriptor["proxyOrigin"].startswith("http://mcp-sandbox.localhost:")

    # Hit the actual live auto-started sandbox listener over loopback with the resolved Host header.
    sandbox_port = urlsplit(descriptor["proxyOrigin"]).port
    async with aiohttp.ClientSession() as raw:
        proxy_resp = await raw.get(
            f"http://127.0.0.1:{sandbox_port}/sandbox.html",
            headers={"Host": f"mcp-sandbox.localhost:{sandbox_port}"},
        )
        assert proxy_resp.status == 200
        assert proxy_resp.headers["Origin-Agent-Cluster"] == "?1"
        assert "connect-src 'none'" in proxy_resp.headers["Content-Security-Policy"]
        assert "sandbox-proxy.js" in await proxy_resp.text()
        # Unconfigured foreign Host header is rejected with 403.
        bad_host = await raw.get(
            f"http://127.0.0.1:{sandbox_port}/sandbox.html",
            headers={"Host": f"evil.example:{sandbox_port}"},
        )
        assert bad_host.status == 403
        # Descriptor also provides ordered fallbackProxies for loopback resilience.
        assert descriptor.get("fallbackProxies")
        assert all(fb["proxyOrigin"] != descriptor["hostOrigin"] for fb in descriptor["fallbackProxies"])


async def test_main_app_rejects_null_and_sandbox_origin_on_mutations(authenticated_client, tmp_path):
    """Fable/Astra security gate: main app rejects Origin: null and Origin: <sandbox_origin>."""
    from amplifier_web.server import create_app
    from test_service import Runtime

    app = await create_app(tmp_path / "data", workspace=tmp_path, runtime=Runtime(), voice=False,
                           preload_providers=False, background_updates=False)
    client = await authenticated_client(app)
    test_port = client.server.port
    app["server_config"]["port"] = test_port
    app["mcp_sandbox"].config["port"] = test_port
    sandbox_port = app["mcp_sandbox"].port
    assert sandbox_port is not None and sandbox_port != test_port

    for bad_origin in ("null", f"http://127.0.0.1:{sandbox_port}", f"http://mcp-sandbox.localhost:{sandbox_port}"):
        resp = await client.post(
            "/api/actions",
            json={"id": "csrf-probe", "action": "session.create", "args": {"title": "forged"}},
            headers={"Origin": bad_origin},
        )
        assert resp.status == 403, f"Expected 403 for Origin={bad_origin}, got {resp.status}"


async def test_legacy_unconstrained_leaf_without_sandbox_san_and_wildcard_cert(tmp_path):
    """Fable #3: pre-upgrade unconstrained leaf lacking mcp-sandbox.localhost causes no failure; wildcard SANs work."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    from datetime import UTC, datetime, timedelta
    from amplifier_web.tls import setup_local_ca, certificate_checks, tls_ready

    static_root = tmp_path / "static"
    (static_root / "assets").mkdir(parents=True)
    (static_root / "sandbox.html").write_text("<!doctype html>")
    (static_root / "assets/sandbox-proxy.js").write_text("// proxy")

    # 1. Pre-upgrade unconstrained leaf WITHOUT mcp-sandbox.localhost SAN
    legacy_dir = tmp_path / "legacy"
    cfg = validate_server({
        "bind": ["127.0.0.1"], "port": 8443,
        "public_origins": ["https://spark-2.tail8f3c4e.ts.net:8443"],
        "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"},
    })
    setup_local_ca(legacy_dir, cfg, constrain_names=False)
    # Re-sign leaf WITHOUT mcp-sandbox.localhost to simulate an untouched pre-upgrade installation
    ca_cert = x509.load_pem_x509_certificate((legacy_dir / "config/tls/ca.crt").read_bytes())
    ca_key = serialization.load_pem_private_key((legacy_dir / "config/tls/ca.key").read_bytes(), None)
    now = datetime.now(UTC)
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    import ipaddress
    sans = [
        x509.DNSName("localhost"), x509.DNSName("spark-2.tail8f3c4e.ts.net"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.IPAddress(ipaddress.ip_address("::1")),
    ]
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca_cert.subject).public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    (legacy_dir / "config/tls/leaf.crt").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (legacy_dir / "config/tls/leaf.key").write_bytes(
        leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))

    # Legacy leaf must still pass tls_ready() and certificate_checks() with zero errors.
    assert tls_ready(legacy_dir, cfg)
    assert all(c["ok"] for c in certificate_checks(legacy_dir, cfg))
    sb = Sandbox(cfg, static_root)
    life = sb.lifetime({"service": SimpleNamespace(data_dir=legacy_dir)})
    await anext(life)
    try:
        assert sb.ready
        # Falls back cleanly to opposite certified loopback (not missing mcp-sandbox.localhost).
        assert sb.descriptor("https://localhost:8443")["proxyOrigin"] == f"https://127.0.0.1:{sb.port}"
        assert sb.descriptor("https://spark-2.tail8f3c4e.ts.net:8443")["proxyOrigin"] == f"https://spark-2.tail8f3c4e.ts.net:{sb.port}"
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(life)

    # 2. Wildcard SAN support in proxy_app Host check
    async with TestClient(TestServer(proxy_app(
        validate_server({"public_origins": ["https://app.example.com"], "tls": {"method": "ca", "cert": "c", "key": "k"}}),
        static_root, allowed_hosts=frozenset({"localhost"}), allowed_wildcards=frozenset({"*.example.com"}),
    ))) as client:
        assert (await client.get("/sandbox.html", headers={"Host": "tools.example.com:8942"})).status == 200
        assert (await client.get("/sandbox.html", headers={"Host": "a.b.example.com:8942"})).status == 403
        assert (await client.get("/sandbox.html", headers={"Host": "evil.org:8942"})).status == 403


async def test_agent_authored_mcp_app_full_lifecycle_durability_and_versions(tmp_path):
    """Astra #5 + Fable #4: immediate context durability across restart, file-backed updates, read-only history, external gate."""
    data_dir = tmp_path / "data"
    ws = tmp_path / "ws"
    ws.mkdir()
    app_file = ws / "planner.html"
    v1_html = "<!doctype html><html><body>v1</body></html>"
    v2_html = "<!doctype html><html><body>v2</body></html>"
    app_file.write_text(v1_html)

    service = AppService(data_dir, workspace=str(ws))
    service.smart_canvas = SmartCanvas(service)
    try:
        await service.dispatch("session.create", {"title": "Lifecycle"})
        sid = service.state["selectedSessionId"]
        r1 = await service.app_bridge("dispatch", {
            "action": "canvas.show",
            "args": {"kind": "mcp-app", "title": "Planner", "path": "planner.html", "data": {"v": 1}},
        }, sid)
        cid = r1["result"]["id"]
        assert service.state["canvas"]["revision"] == 1

        # Update context WITHOUT closing canvas, then immediately close AppService (simulating restart).
        await service.dispatch("smartTools.context", {
            "canvasId": cid,
            "context": {"structuredContent": {"draft": "saved-immediately"}},
        })
    finally:
        await service.close()

    # Reopen AppService: context MUST be durable even without an intervening canvas.close().
    service2 = AppService(data_dir, workspace=str(ws))
    service2.smart_canvas = SmartCanvas(service2)
    try:
        load_canvas(service2.state, service2.db, cid)
        assert service2.state["canvas"]["mcp"]["author"] == "agent"
        assert service2.state["canvas"]["mcp"]["context"]["structuredContent"] == {"draft": "saved-immediately"}

        # File-backed update reuses tab and advances to version 2 while keeping author='agent', allowedTools=[],
        # and carrying forward the previous version's saved modelContext so apps can preserve compatible choices.
        app_file.write_text(v2_html)
        sid2 = service2.state["selectedSessionId"]
        r2 = await service2.app_bridge("dispatch", {
            "action": "canvas.show",
            "args": {"kind": "mcp-app", "title": "Planner", "path": "planner.html", "data": {"v": 2}},
        }, sid2)
        assert r2["result"]["id"] == cid
        assert r2["result"]["revision"] == 2
        assert service2.state["canvas"]["mcp"]["author"] == "agent"
        assert service2.state["canvas"]["mcp"]["allowedTools"] == []
        assert service2.state["canvas"]["mcp"]["context"]["structuredContent"] == {"draft": "saved-immediately"}
        assert view_source(service2, cid) == v2_html

        # Closing the tab collapses Canvas, and reopening via liveIfLatest canvas.select restores saved modelContext.
        await service2.dispatch("canvas.tabClose", {"id": cid})
        assert service2.state["canvas"]["open"] is False
        await service2.dispatch("canvas.select", {"id": cid, "version": 2, "liveIfLatest": True, "sessionId": sid2, "presentation": "canvas"})
        assert service2.state["canvas"]["open"] is True
        assert not service2.state["canvas"].get("readOnlyVersion")
        assert service2.state["canvas"]["mcp"]["context"]["structuredContent"] == {"draft": "saved-immediately"}

        # Stale liveIfLatest for historical v1 opens v1 read-only (no TOCTOU jump to v2 live).
        await service2.dispatch("canvas.select", {"id": cid, "version": 1, "liveIfLatest": True, "sessionId": sid2, "presentation": "canvas"})
        assert service2.state["canvas"]["readOnlyVersion"] is True
        assert service2.state["canvas"]["selectedVersion"] == 1
        await service2.dispatch("canvas.select", {"id": cid, "version": 2, "liveIfLatest": True, "sessionId": sid2, "presentation": "canvas"})
        assert not service2.state["canvas"].get("readOnlyVersion")

        # Explicitly clearing context to {} persists and is not overwritten by a subsequent passive remember().
        await service2.dispatch("smartTools.context", {"canvasId": cid, "context": {}})
        await service2.dispatch("canvas.tabClose", {"id": cid})
        await service2.dispatch("canvas.select", {"id": cid, "sessionId": sid2})
        assert service2.state["canvas"]["mcp"]["context"] == {}

        # Historical version 1 stays read-only and rejects context writes and tool calls.
        load_canvas(service2.state, service2.db, cid, version=1)
        assert service2.state["canvas"]["readOnlyVersion"] is True
        assert inspect_view(service2, cid)["status"] == "saved_version"
        with pytest.raises(AppError, match="read-only"):
            await service2.dispatch("smartTools.context", {"canvasId": cid, "context": {"text": "mutate-old"}})
        with pytest.raises(AppError, match="read-only"):
            service2.smart_canvas.admit_call({"canvasId": cid, "name": "any"})

        # Large >1 MB file-backed agent-authored MCP App stores body in contentResource cleanly.
        large_html = "<!doctype html><body>" + ("x" * 1_100_000) + "</body>"
        large_file = ws / "large-app.html"
        large_file.write_text(large_html)
        r_big = await service2.app_bridge("dispatch", {
            "action": "canvas.show",
            "args": {"kind": "mcp-app", "title": "Large", "path": "large-app.html"},
        }, sid2)
        big_id = r_big["result"]["id"]
        assert "contentResource" in service2.state["canvas"]
        assert view_source(service2, big_id) == large_html

        # External MCP App cannot write context when smart_tools is unavailable (Fable #4).
        service2.state["canvas"]["mcp"] = {
            "serverId": "ext", "configuration": "cfg", "catalogRevision": "rev",
            "resourceUri": "ui://ext", "tool": "t", "allowedTools": ["t"], "context": {},
        }
        service2.smart_tools = None
        with pytest.raises(AppError):
            await service2.dispatch("smartTools.context", {"canvasId": big_id, "context": {"text": "blocked"}})
    finally:
        await service2.close()


@pytest.mark.parametrize(
    ("platform", "config_bind", "setting", "expected"),
    [
        ("win32", ["127.0.0.1", "192.168.1.157"], None, ["127.0.0.1"]),
        ("win32", ["127.0.0.1", "::1", "192.168.1.157"], {"mode": "auto"}, ["127.0.0.1", "::1"]),
        ("win32", ["localhost", "192.168.1.157"], None, ["localhost"]),
        ("win32", ["192.168.1.157"], None, ["127.0.0.1"]),
        ("win32", ["0.0.0.0"], None, ["127.0.0.1"]),
        ("win32", ["::"], None, ["::1"]),
        ("win32", ["0.0.0.0", "::1"], None, ["127.0.0.1", "::1"]),
        ("win32", ["::", "0.0.0.0"], None, ["::1", "127.0.0.1"]),
        # Explicit mcp_sandbox.bind is always honored even on Windows.
        ("win32", ["127.0.0.1", "192.168.1.157"], {"mode": "auto", "bind": ["127.0.0.1", "192.168.1.157"]}, ["127.0.0.1", "192.168.1.157"]),
        # Non-Windows keeps inheriting config["bind"] in auto mode.
        ("linux", ["127.0.0.1", "192.168.1.157"], None, ["127.0.0.1", "192.168.1.157"]),
        ("darwin", ["127.0.0.1", "192.168.1.157"], {"mode": "auto"}, ["127.0.0.1", "192.168.1.157"]),
    ],
)
def test_auto_mode_binds_loopback_only_on_windows_unless_explicit(
    monkeypatch, platform, config_bind, setting, expected
):
    from amplifier_web import mcp_sandbox

    monkeypatch.setattr(mcp_sandbox.sys, "platform", platform)
    assert mcp_sandbox._auto_binds(setting, config_bind) == expected


def test_windows_auto_sandbox_validate_keeps_non_loopback_tls_invariant(monkeypatch):
    from amplifier_web import mcp_sandbox

    monkeypatch.setattr(mcp_sandbox.sys, "platform", "win32")
    base = {
        "bind": ["127.0.0.1", "192.168.1.157"],
        "port": 8942,
        "public_origins": ["https://127.0.0.1:8942", "https://192.168.1.157:8942"],
        "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"},
    }
    # Auto mode without explicit bind stays loopback-only on Windows, so tls: False is valid.
    assert validate_server({**base, "mcp_sandbox": {"mode": "auto", "tls": False}})["mcp_sandbox"] == {
        "mode": "auto",
        "tls": False,
    }
    # Explicit non-loopback mcp_sandbox.bind without TLS is still rejected on Windows.
    with pytest.raises(ValueError, match="requires TLS"):
        validate_server({**base, "mcp_sandbox": {"mode": "auto", "bind": ["192.168.1.157"], "tls": False}})


async def test_windows_auto_sandbox_lifetime_skips_lan_binds_and_reports_lan_unavailable(tmp_path, monkeypatch):
    from amplifier_web import mcp_sandbox
    from amplifier_web.tls import setup_local_ca

    static_root = tmp_path / "static"
    (static_root / "assets").mkdir(parents=True)
    (static_root / "sandbox.html").write_text("<!doctype html><script src='/assets/sandbox-proxy.js'></script>")
    (static_root / "assets/sandbox-proxy.js").write_text("// proxy")

    data_dir = tmp_path / "app"
    config = validate_server({
        "bind": ["127.0.0.1", "192.168.1.157"],
        "port": 8942,
        "public_origins": [
            "https://127.0.0.1:8942",
            "https://192.168.1.157:8942",
            "https://workstation.local:8942",
        ],
        "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"},
    })
    setup_local_ca(data_dir, config, constrain_names=False)

    monkeypatch.setattr(mcp_sandbox, "_auto_binds", lambda setting, cfg_bind: ["127.0.0.1"] if not (isinstance(setting, dict) and setting.get("bind")) else list(setting["bind"]))
    seen_binds = []
    real_bind = mcp_sandbox._bind_auto_sockets

    def capture_bind(binds, app_port, preferred_port):
        seen_binds.append(list(binds))
        return real_bind(binds, app_port, preferred_port)

    monkeypatch.setattr(mcp_sandbox, "_bind_auto_sockets", capture_bind)
    sandbox = Sandbox(config, static_root)
    life = sandbox.lifetime({"service": SimpleNamespace(data_dir=data_dir)})
    await anext(life)
    try:
        assert sandbox.ready
        assert seen_binds == [["127.0.0.1"]]
        # Local browser on 127.0.0.1 gets a working loopback sandbox.
        local_status = sandbox.status_for("https://127.0.0.1:8942")
        assert local_status["ready"] is True
        assert local_status["proxyOrigin"] == f"https://mcp-sandbox.localhost:{sandbox.port}"
        # Remote LAN clients (both IP literals and DNS aliases) must NOT get an unreachable sandbox origin.
        for lan_origin in ("https://192.168.1.157:8942", "https://workstation.local:8942"):
            lan_status = sandbox.status_for(lan_origin)
            assert lan_status["ready"] is False
            assert "mcp_sandbox.bind" in lan_status["message"]
            assert "Windows Defender Firewall" in lan_status["message"]
            with pytest.raises(ValueError, match="mcp_sandbox.bind"):
                sandbox.descriptor(lan_origin)
    finally:
        with pytest.raises(StopAsyncIteration):
            await anext(life)
    assert sandbox.dropped_non_loopback_binds == frozenset()

