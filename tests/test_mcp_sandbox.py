"""The proxy listener owns neither user data nor application authentication."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

from amplifier_web.deployment import validate_server, setting_set
from amplifier_web.mcp_sandbox import Sandbox, proxy_app


def configured(**overrides):
    return validate_server({"mcp_sandbox": {
        "origin": "http://mcp.localhost:8942", **overrides}})


@pytest.mark.parametrize("origin", [
    "http://localhost:8942", "http://127.0.0.1:8942", "http://[::1]:8942",
    "https://localhost", "http://mcp.example", "https://u:p@mcp.example",
    "https://mcp.example/path", "https://mcp.example?token=secret",
])
def test_reject_auth_hostname_or_invalid_proxy_origin(origin):
    with pytest.raises(ValueError):
        configured(origin=origin)


def test_explicit_proxy_settings_and_missing_config_are_actionable():
    assert validate_server({})["mcp_sandbox"] is None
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


def test_remote_app_can_use_distinct_https_reverse_proxy_without_new_pki():
    config = validate_server({
        "bind": ["0.0.0.0"], "public_origins": ["https://app.example"],
        "tls": {"method": "ca", "cert": "cert.pem", "key": "key.pem"},
        "mcp_sandbox": {"origin": "https://tools.example", "bind": ["127.0.0.1"], "tls": False},
    })
    assert config["mcp_sandbox"]["bind"] == ["127.0.0.1"]
    with pytest.raises(ValueError, match="dedicated"):
        validate_server({**config, "mcp_sandbox": {"origin": "https://app.example:8942"}})
    with pytest.raises(ValueError, match="requires TLS"):
        configured(bind=["0.0.0.0"])
    with pytest.raises(ValueError, match="cannot embed"):
        validate_server({**config, "mcp_sandbox": {"origin": "http://mcp.localhost:8942"}})


def test_app_owned_tls_names_do_not_expand_main_auth_origins():
    from amplifier_web.tls import _names
    config = validate_server({
        "tls": {"method": "ca", "cert": "cert.pem", "key": "key.pem"},
        "public_origins": ["https://app.example"],
        "mcp_sandbox": {"origin": "https://tools.example", "tls": True},
    })
    hosts, _ = _names(config, computer=False)
    assert "tools.example" in hosts
    assert config["public_origins"] == ["https://app.example"]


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


async def test_no_config_lifetime_does_not_start_listener():
    sandbox = Sandbox(validate_server({}))
    life = sandbox.lifetime({})
    await anext(life)
    assert not sandbox.ready
    with pytest.raises(StopAsyncIteration):
        await anext(life)


async def test_missing_installed_asset_fails_before_listener(tmp_path):
    sandbox = Sandbox(configured(), tmp_path)
    with pytest.raises(ValueError, match="installed client"):
        await anext(sandbox.lifetime({}))