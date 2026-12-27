"""Unit and live HTTP tests for trusted reverse-proxy support (`trusted_proxies`)."""
from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
import sys

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
import pytest

from amplifier_web import app_updates, auth, browser_entry, cli, deployment, ink_overlay, mcp_sandbox, server, terminal_setup
from amplifier_web.trusted_proxies import (
    ProxyHeaderError,
    is_proxied,
    parse_trusted_networks,
    resolve_proxied_request,
    validate_trusted_proxies,
    validate_trusted_proxy_entry,
)


def _mock_request(
    method: str = "GET",
    path: str = "/api/state",
    *,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
    peername: tuple | str | None = ("127.0.0.1", 55000),
    sockname: tuple | str | None = ("127.0.0.1", 8941),
    scheme: str = "http",
    remote: str | None = None,
):
    transport = SimpleNamespace(
        get_extra_info=lambda key, default=None: (
            peername if key == "peername" else sockname if key == "sockname" else default
        )
    )
    req = make_mocked_request(method, path, headers=headers or {"Host": "127.0.0.1:8941"}, transport=transport)
    clone_kwargs = {}
    if scheme != "http":
        clone_kwargs["scheme"] = scheme
    if remote is not None:
        clone_kwargs["remote"] = remote
    if clone_kwargs:
        req = req.clone(**clone_kwargs)
    return req


async def _make_app(tmp_path: Path, **config_overrides):
    from test_service import Runtime

    config = deployment.validate_server({**copy.deepcopy(deployment.DEFAULT_SERVER), **config_overrides})
    deployment.save_server_config(tmp_path, config)
    return await server.create_app(
        tmp_path,
        workspace=tmp_path,
        runtime=Runtime(),
        voice=False,
        background_updates=False,
        background_work=False,
        preload_providers=False,
    )


# ---------------------------------------------------------------------------
# 1. Configuration validation & CLI / config / restart preservation
# ---------------------------------------------------------------------------


def test_default_server_trusted_proxies_is_empty_and_preserves_existing_configs(tmp_path):
    assert deployment.DEFAULT_SERVER["trusted_proxies"] == []
    loaded = deployment.load_server_config(tmp_path)
    assert loaded["trusted_proxies"] == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        (["127.0.0.1"], ["127.0.0.1"]),
        (["::1"], ["::1"]),
        (["127.0.0.1", "127.0.0.1", "::1"], ["127.0.0.1", "::1"]),
        (["::ffff:127.0.0.1"], ["127.0.0.1"]),
        (["::ffff:10.0.0.0/104"], ["10.0.0.0/8"]),
        (["10.0.0.0/8", "172.16.0.0/12", "fd00::/8"], ["10.0.0.0/8", "172.16.0.0/12", "fd00::/8"]),
    ],
)
def test_validate_trusted_proxies_accepts_and_canonicalizes_valid_ips_and_cidrs(raw, expected):
    assert validate_trusted_proxies(raw) == expected
    cfg = deployment.validate_server({
        **copy.deepcopy(deployment.DEFAULT_SERVER),
        "public_origins": ["https://unified.example"],
        "trusted_proxies": raw,
    })
    assert cfg["trusted_proxies"] == expected


@pytest.mark.parametrize(
    "bad",
    [
        "127.0.0.1",            # not a list
        [123],                  # non-string
        [True],                 # bool
        [""],                   # empty
        [" 127.0.0.1 "],        # whitespace
        ["localhost"],          # hostname
        ["proxy.example.com"],  # hostname
        ["*"],                  # wildcard
        ["0.0.0.0/0"],              # IPv4 wildcard CIDR
        ["::/0"],                   # IPv6 wildcard CIDR
        ["::ffff:0:0/96"],          # IPv4-mapped IPv6 wildcard CIDR (non-canonical)
        ["::ffff:0.0.0.0/96"],      # IPv4-mapped IPv6 wildcard CIDR (canonical)
        ["::/1"],                   # overlaps ::ffff:0:0/96
        ["0.0.0.0"],                # unspecified IPv4
        ["::"],                     # unspecified IPv6
        ["::ffff:0.0.0.0"],         # unspecified IPv4-mapped IPv6
        ["10.0.0.5/8"],             # host bits set (strict=True)
        ["10.0.0.0/255.0.0.0"],     # netmask syntax instead of canonical prefix length
        ["10.0.0.0/0.255.255.255"], # hostmask syntax
        ["10.0.0.0/08"],            # leading-zero prefix length
        ["2001:0db8::/32"],         # non-canonical IPv6 CIDR
        ["2001:db8::/032"],         # leading-zero IPv6 prefix length
        ["2001:0db8::1"],           # non-canonical IPv6 address
        ["2001:DB8::1"],            # uppercase non-canonical IPv6 address
        ["0000::1"],                # uncompressed non-canonical IPv6 loopback
        ["::ffff:7f00:1"],          # non-canonical hex IPv4-mapped IPv6
        ["::ffff:a00:0/104"],       # non-canonical hex IPv4-mapped IPv6 CIDR
        ["fe80::1%eth0"],           # IPv6 zone/scope ID
        ["127.0.0.1:8080"],         # port attached
        ["http://127.0.0.1"],       # URL
    ],
)
def test_validate_trusted_proxies_rejects_invalid_and_wildcard_entries(bad):
    with pytest.raises(ValueError):
        validate_trusted_proxies(bad)


def test_trusted_proxies_rejects_cleartext_non_loopback_public_origin():
    with pytest.raises(ValueError, match="HTTPS"):
        deployment.validate_server({
            **copy.deepcopy(deployment.DEFAULT_SERVER),
            "public_origins": ["http://unified.example"],
            "trusted_proxies": ["127.0.0.1"],
        })


def test_trusted_proxies_allowed_on_loopback_without_local_tls():
    cfg = deployment.validate_server({
        **copy.deepcopy(deployment.DEFAULT_SERVER),
        "bind": ["127.0.0.1"],
        "tls": {"method": "none", "cert": "", "key": ""},
        "public_origins": ["https://unified.example"],
        "trusted_proxies": ["127.0.0.1"],
    })
    assert cfg["trusted_proxies"] == ["127.0.0.1"]
    assert cfg["public_origins"] == ["https://unified.example"]


def test_config_cli_get_set_reset_and_serve_flags_for_trusted_proxies(tmp_path, monkeypatch, capsys):
    # config set / get / reset
    cli._config(
        SimpleNamespace(
            config_command="set",
            key="public_origins",
            value='["https://unified.example"]',
            more=["trusted_proxies", '["127.0.0.1", "10.0.0.0/8"]'],
        ),
        tmp_path,
    )
    capsys.readouterr()
    cli._config(SimpleNamespace(config_command="get", key="trusted_proxies"), tmp_path)
    assert "127.0.0.1" in capsys.readouterr().out

    # Repeatable --trusted-proxy serve override
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "amplifier",
            "--data-dir",
            str(tmp_path),
            "--public-origin",
            "https://proxy.example",
            "--trusted-proxy",
            "127.0.0.1",
            "--trusted-proxy",
            "10.0.0.0/8",
            "serve",
        ],
    )
    parsed = cli._parse()
    overrides = cli._server_overrides(parsed)
    assert overrides["trusted_proxies"] == ["127.0.0.1", "10.0.0.0/8"]
    loaded = deployment.load_server_config(tmp_path, overrides=overrides)
    assert loaded["trusted_proxies"] == ["127.0.0.1", "10.0.0.0/8"]

    # config reset clears trusted_proxies
    cli._config(SimpleNamespace(config_command="reset", key="trusted_proxies"), tmp_path)
    assert deployment.load_server_config(tmp_path)["trusted_proxies"] == []


def test_restart_arguments_preserve_trusted_proxy_flags(tmp_path, monkeypatch):
    config = deployment.validate_server({
        **copy.deepcopy(deployment.DEFAULT_SERVER),
        "public_origins": ["https://unified.example"],
        "trusted_proxies": ["127.0.0.1", "10.0.0.0/8", "::1"],
    })
    manager = SimpleNamespace(
        home=tmp_path,
        service=SimpleNamespace(
            port=8941,
            default_workspace=str(tmp_path),
            server_config=config,
        ),
    )
    options = app_updates.restart_arguments(manager, "/fixture/amplifier")
    monkeypatch.setattr(sys, "argv", options)
    parsed = cli._parse()
    overrides = cli._server_overrides(parsed)
    assert overrides["trusted_proxies"] == ["127.0.0.1", "10.0.0.0/8", "::1"]
    assert deployment.load_server_config(tmp_path, overrides=overrides)["trusted_proxies"] == [
        "127.0.0.1",
        "10.0.0.0/8",
        "::1",
    ]


# ---------------------------------------------------------------------------
# 2. Unit tests for resolve_proxied_request (fail-closed parsing & spoofing)
# ---------------------------------------------------------------------------


def test_untrusted_peer_ignores_all_forwarding_headers():
    networks = parse_trusted_networks(["10.0.0.1"])
    req = _mock_request(
        peername=("198.51.100.7", 40000),
        headers={
            "Host": "127.0.0.1:8941",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "unified.example",
            "X-Forwarded-For": "127.0.0.1",
        },
    )
    resolved = resolve_proxied_request(req, networks)
    assert resolved is req
    assert not is_proxied(resolved)
    assert resolved.scheme == "http"
    assert resolved.host == "127.0.0.1:8941"
    assert resolved.remote == "198.51.100.7"


def test_empty_trusted_proxies_ignores_all_forwarding_headers_even_from_loopback():
    req = _mock_request(
        peername=("127.0.0.1", 40000),
        headers={
            "Host": "127.0.0.1:8941",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "unified.example",
            "X-Forwarded-For": "203.0.113.5",
        },
    )
    resolved = resolve_proxied_request(req, ())
    assert resolved is req
    assert not is_proxied(resolved)
    assert resolved.scheme == "http"
    assert resolved.host == "127.0.0.1:8941"


def test_trusted_loopback_peer_without_forwarding_headers_stays_direct_local():
    networks = parse_trusted_networks(["127.0.0.1"])
    req = _mock_request(peername=("127.0.0.1", 40000), headers={"Host": "127.0.0.1:8941"})
    resolved = resolve_proxied_request(req, networks)
    assert resolved is req
    assert not is_proxied(resolved)
    assert resolved.scheme == "http"
    assert resolved.host == "127.0.0.1:8941"
    assert resolved.remote == "127.0.0.1"


def test_trusted_proxy_resolves_proto_host_port_and_right_to_left_xff():
    networks = parse_trusted_networks(["127.0.0.1", "10.0.0.0/8"])
    req = _mock_request(
        peername=("::ffff:127.0.0.1", 40000),
        headers={
            "Host": "127.0.0.1:8941",
            "X-Forwarded-Proto": "HTTPS",
            "X-Forwarded-Host": "Unified.Example:443",
            "X-Forwarded-For": "127.0.0.1, 203.0.113.42, 10.1.2.3",
        },
    )
    resolved = resolve_proxied_request(req, networks)
    assert is_proxied(resolved)
    assert resolved.scheme == "https"
    assert resolved.secure is True
    assert resolved.host == "unified.example"
    assert resolved.headers["Host"] == "unified.example"
    # Raw headers also updated so ASGI bridges (external_canvas / room_context) see unified.example.
    raw_hosts = [v.decode() for k, v in resolved.raw_headers if k.lower() == b"host"]
    assert raw_hosts == ["unified.example"]
    # Right-to-left peeled 10.1.2.3 (trusted), stopped at 203.0.113.42 (real client), ignoring spoofed 127.0.0.1!
    assert resolved.remote == "203.0.113.42"


def test_trusted_proxy_without_xff_sets_empty_remote_never_loopback():
    networks = parse_trusted_networks(["127.0.0.1"])
    req = _mock_request(
        peername=("127.0.0.1", 40000),
        headers={
            "Host": "unified.example",
            "X-Forwarded-Proto": "https",
        },
    )
    resolved = resolve_proxied_request(req, networks)
    assert is_proxied(resolved)
    assert resolved.scheme == "https"
    assert resolved.host == "unified.example"
    assert resolved.remote == ""
    assert not deployment.is_loopback(resolved.remote)


def test_trusted_proxy_uses_x_forwarded_port_for_non_default_port():
    networks = parse_trusted_networks(["127.0.0.1"])
    req = _mock_request(
        peername=("127.0.0.1", 40000),
        headers={
            "Host": "127.0.0.1:8941",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "unified.example",
            "X-Forwarded-Port": "8443",
            "X-Forwarded-For": "203.0.113.5",
        },
    )
    resolved = resolve_proxied_request(req, networks)
    assert resolved.host == "unified.example:8443"
    assert resolved.headers["Host"] == "unified.example:8443"


@pytest.mark.parametrize(
    "headers",
    [
        # RFC 7239 Forwarded rejected fail-closed (prevents asymmetric stripping smuggling)
        {"Host": "unified.example", "Forwarded": "proto=https;host=unified.example;for=203.0.113.5"},
        # Conflicting/multi-value X-Forwarded-Proto (comma-separated or duplicate header lines)
        {"Host": "unified.example", "X-Forwarded-Proto": "https, http"},
        [("Host", "unified.example"), ("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
        # Unknown scheme
        {"Host": "unified.example", "X-Forwarded-Proto": "javascript"},
        # Multi-value X-Forwarded-Host
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example, evil.example"},
        # Userinfo / path / injection in X-Forwarded-Host
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "user@unified.example"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example/evil"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example;evil"},
        # Conflicting explicit port vs X-Forwarded-Port
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example:8443", "X-Forwarded-Port": "9443"},
        # Invalid X-Forwarded-Port (non-ASCII digits, signs, leading zeros, out-of-range, oversized)
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "abc"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "0"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "0443"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "080"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "+443"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "-443"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "65536"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "99999"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "9" * 5000},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "\u0664\u0664\u0663"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example", "X-Forwarded-Port": "\uff14\uff14\uff13"},
        # Invalid explicit port in X-Forwarded-Host
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example:\u0664\u0664\u0663"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example:0443"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example:+443"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example:"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "unified.example:" + "9" * 5000},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "[2001:db8::1]:08443"},
        {"Host": "127.0.0.1:8941", "X-Forwarded-Host": "2001:db8::1"},
        # Malformed IP in X-Forwarded-For (single hop, trailing comma, or malformed early hop in multi-hop chain)
        {"Host": "unified.example", "X-Forwarded-Proto": "https", "X-Forwarded-For": "not-an-ip"},
        {"Host": "unified.example", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.5, "},
        {"Host": "unified.example", "X-Forwarded-Proto": "https", "X-Forwarded-For": "not-an-ip, 203.0.113.42, 127.0.0.1"},
        {"Host": "unified.example", "X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.1, bad-hop, 203.0.113.42"},
        [("Host", "unified.example"), ("X-Forwarded-Proto", "https"), ("X-Forwarded-For", "garbage"), ("X-Forwarded-For", "203.0.113.42")],
    ],
)
def test_trusted_proxy_fails_closed_on_malformed_or_ambiguous_headers(headers):
    networks = parse_trusted_networks(["127.0.0.1"])
    req = _mock_request(peername=("127.0.0.1", 40000), headers=headers)
    with pytest.raises(ProxyHeaderError):
        resolve_proxied_request(req, networks)


@pytest.mark.parametrize(
    "headers,expected_host,expected_remote",
    [
        # ::1 peer + IPv6 X-Forwarded-For + bracketed IPv6 X-Forwarded-Host with explicit port
        (
            {
                "Host": "[::1]:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "[2001:db8::10]:8443",
                "X-Forwarded-For": "2001:db8::5, ::1",
            },
            "[2001:db8::10]:8443",
            "2001:db8::5",
        ),
        # ::1 peer + bracketed IPv6 X-Forwarded-Host + X-Forwarded-Port (default 443 normalized away)
        (
            {
                "Host": "[::1]:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "[2001:db8::10]",
                "X-Forwarded-Port": "443",
                "X-Forwarded-For": "2001:db8::99, fd00::2",
            },
            "[2001:db8::10]",
            "2001:db8::99",
        ),
        # Repeated X-Forwarded-For header lines with trusted proxy peeling right-to-left
        (
            [
                ("Host", "[::1]:8941"),
                ("X-Forwarded-Proto", "https"),
                ("X-Forwarded-Host", "unified.example"),
                ("X-Forwarded-For", "198.51.100.1, 203.0.113.42"),
                ("X-Forwarded-For", "fd00::1, ::1"),
            ],
            "unified.example",
            "203.0.113.42",
        ),
        # All-trusted X-Forwarded-For chain returns leftmost trusted hop (still marked proxied)
        (
            {
                "Host": "[::1]:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "X-Forwarded-For": "fd00::1, ::1",
            },
            "unified.example",
            "fd00::1",
        ),
    ],
)
def test_trusted_proxy_ipv6_peer_repeated_xff_and_all_trusted_chain(headers, expected_host, expected_remote):
    networks = parse_trusted_networks(["::1", "fd00::/8"])
    req = _mock_request(peername=("::1", 40000, 0, 0), sockname=("::1", 8941, 0, 0), headers=headers)
    resolved = resolve_proxied_request(req, networks)
    assert is_proxied(resolved)
    assert resolved.scheme == "https"
    assert resolved.host == expected_host
    assert resolved.headers["Host"] == expected_host
    assert resolved.remote == expected_remote
    assert browser_entry._local_sockets(resolved) is False
    assert ink_overlay._loopback(resolved) is False


# ---------------------------------------------------------------------------
# 3. Live HTTP integration tests: reverse proxy end-to-end & negative controls
# ---------------------------------------------------------------------------


async def test_live_https_reverse_proxy_login_secure_cookie_origin_csrf_and_api(tmp_path, monkeypatch):
    """Full end-to-end flow: loopback HTTP backend behind a trusted HTTPS reverse proxy."""
    monkeypatch.setattr(
        "amplifier_web.auth.authenticate_pam",
        lambda username, password: username == "owner" and password == "correct",
    )
    app = await _make_app(
        tmp_path,
        bind=["127.0.0.1"],
        tls={"method": "none", "cert": "", "key": ""},
        public_origins=["https://unified.example"],
        trusted_proxies=["127.0.0.1"],
    )
    proxy_headers = {
        "Host": "127.0.0.1:8941",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "unified.example",
        "X-Forwarded-For": "203.0.113.10",
    }
    async with TestClient(TestServer(app)) as client:
        # 1. GET /login through trusted proxy sets Secure CSRF cookie and allows login form
        resp = await client.get("/login", headers=proxy_headers)
        assert resp.status == 200
        set_cookies = resp.headers.getall("Set-Cookie", [])
        assert any(auth.CSRF_COOKIE in c and "Secure" in c for c in set_cookies)

        # Extract CSRF cookie value (TestClient cookie jar does not send Secure cookies over HTTP)
        csrf_value = resp.cookies[auth.CSRF_COOKIE].value

        # 2. POST /login with matching HTTPS Origin + CSRF succeeds and sets Secure session cookie
        login_resp = await client.post(
            "/login",
            headers={
                **proxy_headers,
                "Origin": "https://unified.example",
                "Cookie": f"{auth.CSRF_COOKIE}={csrf_value}",
            },
            data={"username": "owner", "password": "correct", "csrf": csrf_value},
            allow_redirects=False,
        )
        assert login_resp.status == 303
        login_cookies = login_resp.headers.getall("Set-Cookie", [])
        assert any(auth.SESSION_COOKIE in c and "Secure" in c for c in login_cookies)
        session_value = login_resp.cookies[auth.SESSION_COOKIE].value

        # 3. Authenticated GET /api/state succeeds with CSP referencing wss://unified.example
        state_resp = await client.get(
            "/api/state",
            headers={
                **proxy_headers,
                "Origin": "https://unified.example",
                "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
            },
        )
        assert state_resp.status == 200
        csp = state_resp.headers["Content-Security-Policy"]
        assert "wss://unified.example" in csp

        # 4. Authenticated mutation with wrong Origin rejected 403
        bad_origin_resp = await client.post(
            "/api/workspaces",
            headers={
                **proxy_headers,
                "Origin": "https://evil.example",
                "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
            },
            json={"path": str(tmp_path)},
        )
        assert bad_origin_resp.status == 403

        # 5. Terminal setup accepts HTTPS-proxied request (request.secure is True)
        setup_resp = await client.get(
            "/setup",
            headers={
                **proxy_headers,
                "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
            },
        )
        assert setup_resp.status == 200

        # 6. Direct unproxied local health check still works on 127.0.0.1 with no forwarding headers
        health_resp = await client.get("/api/health", headers={"Host": "127.0.0.1:8941"})
        assert health_resp.status == 200

        # 7. Attach a client, then open WebSocket through trusted HTTPS reverse proxy with matching Origin
        attach_resp = await client.post(
            "/api/clients/attach",
            headers={
                **proxy_headers,
                "Origin": "https://unified.example",
                "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
            },
            json={"clientId": "browser-proxy-test", "kind": "web", "includeState": False},
        )
        assert attach_resp.status == 200
        async with client.ws_connect(
            "/api/events/ws?clientId=browser-proxy-test",
            headers={
                **proxy_headers,
                "Origin": "https://unified.example",
                "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
            },
        ) as ws:
            first = await ws.receive_json(timeout=5)
            assert first["event"] == "state"
            await ws.close()

        # 8. WebSocket with mismatched Origin is rejected 403
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
            async with client.ws_connect(
                "/api/events/ws?clientId=browser-proxy-test",
                headers={
                    **proxy_headers,
                    "Origin": "https://evil.example",
                    "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
                },
            ):
                pass
        assert exc_info.value.status == 403

        # 9. SSE stream through trusted HTTPS reverse proxy succeeds
        async with client.get(
            "/api/events",
            headers={
                **proxy_headers,
                "Origin": "https://unified.example",
                "Cookie": f"{auth.SESSION_COOKIE}={session_value}",
            },
        ) as sse_resp:
            assert sse_resp.status == 200
            assert "text/event-stream" in sse_resp.headers.get("Content-Type", "")
            sse_resp.close()


async def test_live_https_reverse_proxy_preserves_host_without_x_forwarded_host(tmp_path, monkeypatch):
    """Reverse proxy passing Host: unified.example + X-Forwarded-Proto: https (no X-Forwarded-Host)."""
    monkeypatch.setattr(
        "amplifier_web.auth.authenticate_pam",
        lambda username, password: username == "owner" and password == "correct",
    )
    app = await _make_app(
        tmp_path,
        bind=["127.0.0.1"],
        tls={"method": "none", "cert": "", "key": ""},
        public_origins=["https://unified.example"],
        trusted_proxies=["127.0.0.1"],
    )
    proxy_headers = {
        "Host": "unified.example",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "203.0.113.11",
    }
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/login", headers=proxy_headers)
        assert resp.status == 200
        assert any(auth.CSRF_COOKIE in c and "Secure" in c for c in resp.headers.getall("Set-Cookie", []))
        assert "wss://unified.example" in resp.headers["Content-Security-Policy"]


async def test_live_https_reverse_proxy_with_non_default_port(tmp_path):
    """Reverse proxy on a custom HTTPS port (e.g. https://unified.example:8443)."""
    app = await _make_app(
        tmp_path,
        bind=["127.0.0.1"],
        tls={"method": "none", "cert": "", "key": ""},
        public_origins=["https://unified.example:8443"],
        trusted_proxies=["127.0.0.1"],
    )
    proxy_headers = {
        "Host": "127.0.0.1:8941",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "unified.example",
        "X-Forwarded-Port": "8443",
        "X-Forwarded-For": "203.0.113.12",
    }
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(
            "/api/state",
            headers={
                **proxy_headers,
                "Origin": "https://unified.example:8443",
                "Authorization": f"Bearer {app['control_token']}",
            },
        )
        assert resp.status == 200
        assert "wss://unified.example:8443" in resp.headers["Content-Security-Policy"]

        # Same host with wrong port fails origin/public_origins check -> 403
        wrong_port = await client.get(
            "/api/state",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "X-Forwarded-Port": "9443",
                "Authorization": f"Bearer {app['control_token']}",
            },
        )
        assert wrong_port.status == 403


async def test_live_http_negative_controls_spoofed_and_untrusted_headers(tmp_path, monkeypatch):
    """Negative controls: untrusted peer, wrong scheme, wrong host, malformed headers."""
    monkeypatch.setattr("amplifier_web.auth.authenticate_pam", lambda username, password: True)
    # Case A: default config (trusted_proxies=[]) ignores X-Forwarded-* even from 127.0.0.1
    app_default = await _make_app(
        tmp_path / "default",
        public_origins=["https://unified.example"],
        trusted_proxies=[],
    )
    async with TestClient(TestServer(app_default)) as client:
        # Sending Host: 127.0.0.1 + X-Forwarded-Proto: https + Origin: https://unified.example
        # must NOT treat request as https://unified.example -> Origin mismatch -> 403
        resp = await client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "Origin": "https://unified.example",
            },
        )
        assert resp.status == 403
        # /login with X-Forwarded-Proto: https must NOT mark CSRF cookie Secure when untrusted
        login_resp = await client.get(
            "/login",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
            },
        )
        assert login_resp.status == 200
        assert all("Secure" not in c for c in login_resp.headers.getall("Set-Cookie", []))
        assert "127.0.0.1:8941" in login_resp.headers["Content-Security-Policy"]
        assert "unified.example" not in login_resp.headers["Content-Security-Policy"]
        # POST /login claiming Origin: https://unified.example fails Origin check because scheme is still http
        csrf_val = login_resp.cookies[auth.CSRF_COOKIE].value
        post_resp = await client.post(
            "/login",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "Origin": "https://unified.example",
                "Cookie": f"{auth.CSRF_COOKIE}={csrf_val}",
            },
            data={"username": "owner", "password": "correct", "csrf": csrf_val},
        )
        assert post_resp.status == 403

    # Case B: trusted_proxies=["10.0.0.1"] (does NOT include 127.0.0.1) ignores headers from 127.0.0.1
    app_other = await _make_app(
        tmp_path / "other",
        public_origins=["https://unified.example"],
        trusted_proxies=["10.0.0.1"],
    )
    async with TestClient(TestServer(app_other)) as client:
        login_resp = await client.get(
            "/login",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
            },
        )
        assert login_resp.status == 200
        assert all("Secure" not in c for c in login_resp.headers.getall("Set-Cookie", []))
        assert "unified.example" not in login_resp.headers["Content-Security-Policy"]

    # Case C: trusted_proxies=["127.0.0.1"] rejects unconfigured host, cleartext http, and malformed headers
    app_trusted = await _make_app(
        tmp_path / "trusted",
        public_origins=["https://unified.example"],
        trusted_proxies=["127.0.0.1"],
    )
    async with TestClient(TestServer(app_trusted)) as client:
        # Proxied request claiming http (cleartext) for public origin -> 403
        r_http = await client.get(
            "/login",
            headers={
                "Host": "unified.example",
                "X-Forwarded-Proto": "http",
                "X-Forwarded-For": "203.0.113.5",
            },
        )
        assert r_http.status == 403

        # Proxied request claiming loopback Host (not in public_origins) -> 403 (prevents X-Forwarded-Host spoofing!)
        r_loopback_spoof = await client.get(
            "/login",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "127.0.0.1:8941",
                "X-Forwarded-For": "203.0.113.5",
            },
        )
        assert r_loopback_spoof.status == 403

        # Proxied request with unconfigured host -> 403
        r_evil_host = await client.get(
            "/login",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-For": "203.0.113.5",
            },
        )
        assert r_evil_host.status == 403

        # Proxied request with conflicting X-Forwarded-Proto -> 400
        r_conflict = await client.get(
            "/login",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https, http",
                "X-Forwarded-Host": "unified.example",
                "X-Forwarded-For": "203.0.113.5",
            },
        )
        assert r_conflict.status == 400

        # Proxied request with RFC 7239 Forwarded -> 400
        r_rfc7239 = await client.get(
            "/login",
            headers={
                "Host": "unified.example",
                "Forwarded": "proto=https;host=unified.example;for=203.0.113.5",
            },
        )
        assert r_rfc7239.status == 400

        # Proxied request with non-ASCII Unicode digits in X-Forwarded-Port -> 400
        r_unicode_port = await client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "X-Forwarded-Port": "\u0664\u0664\u0663",
            },
        )
        assert r_unicode_port.status == 400

        # Proxied request with malformed X-Forwarded-Port (leading zero, sign, oversized digits) -> 400 (never 500)
        for bad_port in ("0443", "+443", "0", "99999", "9" * 5000):
            r_bad_port = await client.get(
                "/api/health",
                headers={
                    "Host": "127.0.0.1:8941",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "unified.example",
                    "X-Forwarded-Port": bad_port,
                },
            )
            assert r_bad_port.status == 400

        # Proxied request with malformed early hop in multi-hop X-Forwarded-For -> 400
        r_bad_early_xff = await client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "X-Forwarded-For": "not-an-ip, 203.0.113.42, 127.0.0.1",
            },
        )
        assert r_bad_early_xff.status == 400

        # Proxied request with valid ASCII X-Forwarded-Port: 443 -> 200
        r_ascii_port = await client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "unified.example",
                "X-Forwarded-Port": "443",
            },
        )
        assert r_ascii_port.status == 200


# ---------------------------------------------------------------------------
# 4. Loopback-only privilege gates MUST deny proxied requests from 127.0.0.1
# ---------------------------------------------------------------------------


def test_proxied_request_from_loopback_never_gets_loopback_privileges():
    """Even if a reverse proxy connects on 127.0.0.1 and omits or spoofs XFF=127.0.0.1,
    browser_entry, auth._other_device_address, terminal_setup, and ink_overlay MUST treat it as non-local.
    """
    networks = parse_trusted_networks(["127.0.0.1"])

    for xff in (None, "127.0.0.1", "203.0.113.9"):
        headers = {
            "Host": "127.0.0.1:8941",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Host": "127.0.0.1:8941",
        }
        if xff is not None:
            headers["X-Forwarded-For"] = xff
        req = _mock_request(
            peername=("127.0.0.1", 55000),
            sockname=("127.0.0.1", 8941),
            headers=headers,
        )
        proxied = resolve_proxied_request(req, networks)
        assert is_proxied(proxied)

        # 1. browser_entry local socket & this-computer gates MUST deny
        assert browser_entry._local_sockets(proxied) is False
        assert browser_entry._on_this_computer(proxied) is False

        # 2. auth._other_device_address MUST return True (never local launcher UI)
        assert auth._other_device_address(proxied) is True

        # 3. terminal_setup.require_safe_transport MUST refuse cleartext HTTP even with loopback Host/XFF
        with pytest.raises(web.HTTPForbidden):
            terminal_setup.require_safe_transport(proxied)

        # 4. ink_overlay._loopback MUST deny
        assert ink_overlay._loopback(proxied) is False


async def test_live_proxied_request_denied_on_ink_overlay_and_windows_local_entry(tmp_path, monkeypatch):
    """Live HTTP verification that proxied requests cannot invoke loopback-only endpoints."""
    monkeypatch.setattr(browser_entry, "is_windows", lambda: True)
    app = await _make_app(
        tmp_path,
        bind=["127.0.0.1"],
        tls={"method": "none", "cert": "", "key": ""},
        public_origins=["https://unified.example", "https://127.0.0.1:8941"],
        trusted_proxies=["127.0.0.1"],
    )
    proxy_headers = {
        "Host": "127.0.0.1:8941",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "unified.example",
        "X-Forwarded-For": "127.0.0.1",  # Even if proxy sent 127.0.0.1 in XFF
    }
    owner_auth = {"Authorization": f"Bearer {app['control_token']}"}
    async with TestClient(TestServer(app)) as client:
        # Windows local browser entry ticket issuance with owner bearer token must be rejected by
        # local_origin/_local_sockets (not missing auth), both for public host and proxied loopback origin.
        issue_resp = await client.post(
            browser_entry.ISSUE_PATH,
            headers={**proxy_headers, **owner_auth, "Origin": "https://unified.example"},
            json={},
        )
        assert issue_resp.status == 403
        assert (await issue_resp.json())["error"] == "Use the exact HTTPS local owner origin."

        issue_loopback_proxied = await client.post(
            browser_entry.ISSUE_PATH,
            headers={
                **owner_auth,
                "Host": "127.0.0.1:8941",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "127.0.0.1:8941",
                "X-Forwarded-For": "127.0.0.1",
                "Origin": "https://127.0.0.1:8941",
            },
            json={},
        )
        assert issue_loopback_proxied.status == 403
        assert (await issue_loopback_proxied.json())["error"] == "Use the exact HTTPS local owner origin."

        # Windows /login through proxy must render remote login page (not local launcher page)
        login_resp = await client.get("/login", headers=proxy_headers)
        assert login_resp.status == 200
        body = await login_resp.text()
        assert 'src="/browser-entry.js"' not in body

        # Attach a real native client and confirm direct unproxied loopback /api/ink/windows succeeds
        attach_resp = await client.post(
            "/api/clients/attach",
            headers={**owner_auth, "Host": "127.0.0.1:8941"},
            json={"clientId": "native-proxy-test", "kind": "native", "includeState": False},
        )
        assert attach_resp.status == 200
        direct_ink = await client.post(
            "/api/ink/windows",
            headers={**owner_auth, "Host": "127.0.0.1:8941", "X-Amplifier-Client": "native-proxy-test"},
            json={"deviceId": "local", "windowIds": [1]},
        )
        assert direct_ink.status == 200

        # Same authenticated native client through the trusted proxy passes require_native and hits
        # ink_overlay._loopback, which refuses deviceId="local" with 403.
        ink_resp = await client.post(
            "/api/ink/windows",
            headers={
                **proxy_headers,
                **owner_auth,
                "Origin": "https://unified.example",
                "X-Amplifier-Client": "native-proxy-test",
            },
            json={"deviceId": "local", "windowIds": [1]},
        )
        assert ink_resp.status == 403
        assert (await ink_resp.json())["error"] == "Remote native clients must supply an explicit computer deviceId."


# ---------------------------------------------------------------------------
# 5. MCP sandbox proxy_app honors trusted_proxies X-Forwarded-Host cleanly
# ---------------------------------------------------------------------------


async def test_mcp_sandbox_proxy_app_honors_trusted_proxy_forwarded_host(tmp_path):
    static_root = tmp_path / "static"
    static_root.mkdir()
    (static_root / "sandbox.html").write_text("<!doctype html><html><body>sandbox</body></html>")
    cfg = deployment.validate_server({
        **copy.deepcopy(deployment.DEFAULT_SERVER),
        "public_origins": ["https://unified.example"],
        "trusted_proxies": ["127.0.0.1"],
        "mcp_sandbox": {
            "mode": "custom",
            "origin": "https://sandbox.unified.example",
            "bind": ["127.0.0.1"],
            "port": 8942,
            "tls": False,
        },
    })
    sandbox_app = mcp_sandbox.proxy_app(cfg, static_root)
    async with TestClient(TestServer(sandbox_app)) as client:
        # Proxied with X-Forwarded-Host succeeds
        ok = await client.get(
            "/sandbox.html",
            headers={
                "Host": "127.0.0.1:8942",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "sandbox.unified.example",
            },
        )
        assert ok.status == 200
        assert "https://unified.example" in ok.headers["Content-Security-Policy"]

        # Unconfigured host still rejected 403
        bad = await client.get(
            "/sandbox.html",
            headers={
                "Host": "127.0.0.1:8942",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "evil.example",
            },
        )
        assert bad.status == 403


# ---------------------------------------------------------------------------
# 6. app_control cannot mutate trusted_proxies
# ---------------------------------------------------------------------------


async def test_trusted_proxies_cannot_be_mutated_via_app_control(tmp_path):
    import json
    app = await _make_app(
        tmp_path,
        public_origins=["https://unified.example"],
        trusted_proxies=["127.0.0.1"],
    )
    service = app["service"]
    try:
        actions = service.get_actions()
        action_names = [a["name"] if isinstance(a, dict) else str(a) for a in actions]
        # setupProxy.* manages temporary browser setup handoff proxies, never server trusted_proxies.
        non_setup_proxy = [name for name in action_names if not name.startswith("setupProxy.")]
        assert not any("proxy" in name.lower() or "trusted_prox" in name.lower() for name in non_setup_proxy)
        assert not any(
            "trusted_prox" in json.dumps(a).lower() or "trustedprox" in json.dumps(a).lower()
            for a in actions
        )
        assert service.server_config["trusted_proxies"] == ["127.0.0.1"]
        assert deployment.load_server_config(tmp_path)["trusted_proxies"] == ["127.0.0.1"]
    finally:
        await service.close()
