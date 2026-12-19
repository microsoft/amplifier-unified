"""Exact configured sockets, phase-bound failures and deterministic ownership."""
import asyncio
from contextlib import nullcontext
import errno
import os
import socket
from types import SimpleNamespace

from aiohttp import web
import pytest

from amplifier_web import cli
from amplifier_web.deployment import load_server_config, save_server_config
from test_onboarding_listener_readiness import _minimal_cli


def _info(host="127.0.0.1", port=8941, *, family=socket.AF_INET, scope=0):
    address = (host, port, 0, scope) if family == socket.AF_INET6 else (host, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)


@pytest.fixture
def network(monkeypatch):
    net = SimpleNamespace(infos={"fixture": [_info()]}, errors={}, sockets=[], resolutions=[])

    def resolve(host, port, **kwargs):
        net.resolutions.append((host, port, kwargs))
        value = net.infos[host]
        if isinstance(value, BaseException):
            raise value
        return value

    class Socket:
        def __init__(self, family, kind, protocol):
            error = net.errors.get(("create", family))
            if error:
                raise error
            self.family, self.options, self.address = family, [], None
            self.closed, self.listening, self.blocking = False, False, True
            net.sockets.append(self)

        def close(self):
            self.closed = True

        def setsockopt(self, *option):
            self.options.append(option)

        def bind(self, address):
            self.address = address
            error = net.errors.get(("bind", address))
            if error:
                raise error

        def listen(self, backlog):
            assert backlog == 128
            error = net.errors.get(("listen", self.address))
            if error:
                raise error
            self.listening = True

        def setblocking(self, value):
            self.blocking = value

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "socket", Socket)
    return net


def test_passive_resolution_once_dedup_options_and_scope(network):
    v4, v6 = _info(), _info("fe80::1", family=socket.AF_INET6, scope=7)
    network.infos["fixture"] = [v4, v4, v6]
    with cli._listener_sockets(["fixture"], 8941) as sockets:
        assert len(sockets) == 2 and sockets == network.sockets
        assert all(sock.listening and not sock.blocking and not sock.closed for sock in sockets)
        assert sockets[1].address == ("fe80::1", 8941, 0, 7)
        assert (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, True) in sockets[1].options
        if os.name == "posix":
            assert (socket.SOL_SOCKET, socket.SO_REUSEADDR, True) in sockets[0].options
        assert all(option[1] != getattr(socket, "SO_REUSEPORT", None)
                   for sock in sockets for option in sock.options)
    assert all(sock.closed for sock in network.sockets)
    assert network.resolutions == [("fixture", 8941, {"type": socket.SOCK_STREAM, "flags": socket.AI_PASSIVE})]


def test_windows_never_enables_posix_reuse(network, monkeypatch):
    # Restore os.name before pytest/pathlib observes the synthetic platform.
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "nt")
        with cli._listener_sockets(["fixture"], 8941) as sockets:
            assert not sockets[0].options


@pytest.mark.parametrize("code", [errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL])
@pytest.mark.parametrize("missing_first", [True, False])
def test_only_unavailable_family_can_yield_within_same_name(network, code, missing_first):
    v4, v6 = _info(), _info("::1", family=socket.AF_INET6)
    network.infos["fixture"] = [v6, v4] if missing_first else [v4, v6]
    phase, key = ("bind", v6[4]) if code == errno.EADDRNOTAVAIL else ("create", socket.AF_INET6)
    network.errors[(phase, key)] = OSError(code, "unavailable family")
    with cli._listener_sockets(["fixture"], 8941) as sockets:
        assert [sock.address for sock in sockets] == [v4[4]]
    assert all(sock.closed for sock in network.sockets)


@pytest.mark.parametrize("phase", ["create", "bind", "listen"])
@pytest.mark.parametrize("code", [errno.EADDRINUSE, errno.EACCES, errno.EMFILE, errno.EIO])
def test_conflict_permission_and_resource_errors_never_degrade(network, phase, code):
    v4, v6 = _info(), _info("::1", family=socket.AF_INET6)
    network.infos["fixture"] = [v4, v6]
    error = OSError(code, "specific OS failure")
    network.errors[(phase, socket.AF_INET6 if phase == "create" else v6[4])] = error
    expected = SystemExit if code in {errno.EADDRINUSE, errno.EACCES} else OSError
    with pytest.raises(expected) as captured:
        with cli._listener_sockets(["fixture"], 8941):
            pytest.fail("silently degraded")
    if expected is OSError:
        assert captured.value is error
    assert all(sock.closed for sock in network.sockets)


@pytest.mark.parametrize("code", [None, errno.EIO, errno.EAFNOSUPPORT])
def test_listen_failures_are_not_skipped_as_bind_unavailability(network, code):
    error = OSError("untyped failure") if code is None else OSError(code, "listen failure")
    network.infos["fixture"] += [_info("127.0.0.2")]
    network.errors[("listen", _info()[4])] = error
    with pytest.raises(SystemExit if code == errno.EAFNOSUPPORT else OSError):
        with cli._listener_sockets(["fixture"], 8941):
            pytest.fail("listen failure ignored")
    assert len(network.sockets) == 1 and network.sockets[0].closed


@pytest.mark.parametrize("infos", [[], socket.gaierror(errno.EACCES, "synthetic EAI collision")])
def test_dns_has_own_guidance_and_closes_prior_entry(network, infos):
    network.infos["unresolved"] = infos
    with pytest.raises(SystemExit, match="resolve configured bind address unresolved") as captured:
        with cli._listener_sockets(["fixture", "unresolved"], 8941):
            pytest.fail("unresolved bind admitted")
    assert "Permission was denied" not in str(captured.value)
    assert all(sock.closed for sock in network.sockets)


@pytest.mark.parametrize("phase", ["create", "bind"])
def test_no_listener_in_one_entry_fails_despite_other_entry_success(network, phase):
    network.infos["missing"] = [_info("2001:db8::254", family=socket.AF_INET6)]
    key = socket.AF_INET6 if phase == "create" else network.infos["missing"][0][4]
    code = errno.EAFNOSUPPORT if phase == "create" else errno.EADDRNOTAVAIL
    network.errors[(phase, key)] = OSError(code, "no listener")
    with pytest.raises(SystemExit, match="missing, port"):
        with cli._listener_sockets(["fixture", "missing"], 8941):
            pytest.fail("one configured entry substituted for another")
    assert all(sock.closed for sock in network.sockets)


def test_separate_alias_entries_are_not_silently_deduplicated(network):
    network.infos["alias"] = network.infos["fixture"]
    with cli._listener_sockets(["fixture", "alias"], 8941) as sockets:
        # OS owns overlap policy, not a cross-entry identity registry.
        assert len(sockets) == 2 and len(network.resolutions) == 2


@pytest.mark.parametrize("failure", [None, RuntimeError("factory"), asyncio.CancelledError()])
def test_real_sockets_remain_held_and_close_on_body_exit(failure):
    with pytest.raises(type(failure)) if failure else nullcontext():
        with cli._listener_sockets(["127.0.0.1", "127.0.0.2"], 0) as sockets:
            held = list(sockets)
            assert len(held) == 2
            assert all(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) for sock in held)
            for sock in held:
                with socket.socket() as competitor:
                    with pytest.raises(OSError) as conflict:
                        competitor.bind(sock.getsockname())
                    assert conflict.value.errno == errno.EADDRINUSE
            if failure:
                raise failure
    assert all(sock.fileno() == -1 for sock in held)


async def test_socksite_receives_same_real_socket_and_later_site_failure_closes_every_fd(monkeypatch):
    original = web.SockSite.start
    for fail_second in (False, True):
        attached = []
        runner = web.AppRunner(web.Application())
        with cli._listener_sockets(["127.0.0.1", "127.0.0.2"], 0) as sockets:
            held = list(sockets)
            addresses = [sock.getsockname() for sock in held]
            await runner.setup()

            async def start(site):
                attached.append(site._sock)
                if fail_second and len(attached) == 2:
                    raise OSError(errno.EIO, "second attach failed")
                await original(site)

            with monkeypatch.context() as patch:
                patch.setattr(web.SockSite, "start", start)
                try:
                    for sock in sockets:
                        await web.SockSite(runner, sock).start()
                    assert not fail_second
                    assert runner.addresses == addresses
                    assert attached == held
                except OSError:
                    assert fail_second
                finally:
                    await runner.cleanup()
            assert attached == held
        assert all(sock.fileno() == -1 for sock in held)


@pytest.mark.parametrize("error", [RuntimeError("factory"), asyncio.CancelledError(),
                                 OSError(errno.EADDRINUSE, "application failure")])
def test_cli_releases_exact_handoff_sockets_without_classifying_body_failure(tmp_path, monkeypatch, error):
    from amplifier_web import server
    _minimal_cli(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.threading, "Timer", lambda *a, **kw: pytest.fail("Browser scheduled"))
    held = []

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(server, "create_app", fail)
    run_app = web.run_app

    def run(app, **kwargs):
        assert "host" not in kwargs and "port" not in kwargs
        held.extend(kwargs["sock"])
        assert all(sock.fileno() != -1 for sock in held)
        return run_app(app, **kwargs)

    monkeypatch.setattr(web, "run_app", run)
    with pytest.raises(type(error)) as captured:
        cli._serve_unlocked(cli._parse(), tmp_path)
    assert captured.value is error
    assert held and all(sock.fileno() == -1 for sock in held)


def test_tls_failure_precedes_socket_acquisition_and_migration(tmp_path, monkeypatch):
    from amplifier_web import tls
    _minimal_cli(monkeypatch, tmp_path)
    error = PermissionError(errno.EACCES, "TLS key failure")
    def fail(*a, **kw):
        raise error
    monkeypatch.setattr(tls, "ssl_context", fail)
    monkeypatch.setattr(cli, "_listener_sockets", lambda *a: pytest.fail("TLS failed before bind"))
    monkeypatch.setattr("amplifier_web.settings_migration.migrate_settings", lambda *a: pytest.fail("migration before TLS"))
    with pytest.raises(PermissionError) as captured:
        cli._serve_unlocked(cli._parse(), tmp_path)
    assert captured.value is error


def test_literal_duplicates_stay_canonical_and_real_ipv6_stays_v6_only(tmp_path):
    config = save_server_config(tmp_path, {**load_server_config(tmp_path), "bind": ["127.0.0.1", "127.0.0.1"]})
    assert config["bind"] == ["127.0.0.1"]
    if not socket.has_ipv6:
        pytest.skip("IPv6 unavailable")
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError as exc:
        if exc.errno not in {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT}:
            raise
        pytest.skip("IPv6 loopback not enabled on this test host")
    with cli._listener_sockets(["::1"], 0) as sockets:
        assert len(sockets) == 1
        assert sockets[0].getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        assert sockets[0].getsockname()[0] == "::1"


@pytest.mark.parametrize("binds", [["0.0.0.0", "127.0.0.1"], ["127.0.0.1", "0.0.0.0"]])
async def test_real_wildcard_overlap_matches_platform_tcpsite_policy(binds):
    # macOS and Linux need not agree about overlaps. Compare on this OS to the
    # previous TCPSite path, rather than asserting Linux policy for every host.
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    runner = web.AppRunner(web.Application())
    await runner.setup()
    try:
        for host in binds:
            await web.TCPSite(runner, host, port).start()
        old_conflict = False
    except OSError as exc:
        assert exc.errno == errno.EADDRINUSE
        old_conflict = True
    finally:
        await runner.cleanup()
    try:
        with cli._listener_sockets(binds, port):
            assert not old_conflict
    except SystemExit as exc:
        assert old_conflict and "already in use" in str(exc)


def test_real_localhost_resolution_uses_only_its_resolved_addresses():
    infos = socket.getaddrinfo("localhost", 0, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    candidates = {info[4][0] for info in infos}
    with cli._listener_sockets(["localhost"], 0) as sockets:
        assert sockets
        assert all(sock.getsockname()[0] in candidates for sock in sockets)


@pytest.mark.parametrize("binds", [["100.64.0.1", "127.0.0.1"], ["127.0.0.1", "100.64.0.1"]])
def test_deferred_secondary_eaddrnotavail_falls_back_to_loopback(network, binds):
    network.infos["100.64.0.1"] = [_info("100.64.0.1")]
    network.infos["127.0.0.1"] = [_info("127.0.0.1")]
    network.errors[("bind", ("100.64.0.1", 8941))] = OSError(errno.EADDRNOTAVAIL, "interface down")
    deferred = []
    with cli._listener_sockets(binds, 8941, deferred=deferred) as sockets:
        assert [sock.address for sock in sockets] == [("127.0.0.1", 8941)]
        assert deferred == ["100.64.0.1"]
    assert all(sock.closed for sock in network.sockets)


@pytest.mark.parametrize("binds,error", [
    (["100.64.0.1"], OSError(errno.EADDRNOTAVAIL, "only address unavailable")),
    (["100.64.0.1", "10.0.0.2"], OSError(errno.EADDRNOTAVAIL, "no loopback fallback")),
    (["127.0.0.1", "100.64.0.1"], OSError(errno.EADDRINUSE, "port conflict")),
    (["127.0.0.1", "100.64.0.1"], OSError(errno.EACCES, "denied")),
    (["127.0.0.1", "100.64.0.1"], OSError(errno.EAFNOSUPPORT, "no family")),
])
def test_deferred_mode_stays_strict_for_non_fallback_failures(network, binds, error):
    network.infos["100.64.0.1"] = [_info("100.64.0.1")]
    network.infos["10.0.0.2"] = [_info("10.0.0.2")]
    network.infos["127.0.0.1"] = [_info("127.0.0.1")]
    phase = "create" if error.errno == errno.EAFNOSUPPORT else "bind"
    key = socket.AF_INET if phase == "create" else ("100.64.0.1", 8941)
    if phase == "create":
        network.infos["100.64.0.1"] = [_info("2001:db8::1", family=socket.AF_INET6)]
        key = socket.AF_INET6
    network.errors[(phase, key)] = error
    deferred = []
    with pytest.raises(SystemExit):
        with cli._listener_sockets(binds, 8941, deferred=deferred):
            pytest.fail("unexpected fallback")
    assert deferred == []
    assert all(sock.closed for sock in network.sockets)


def test_deferred_mode_never_defers_loopback_eaddrnotavail(network):
    network.infos["127.0.0.1"] = [_info("127.0.0.1")]
    network.infos["127.0.0.2"] = [_info("127.0.0.2")]
    network.errors[("bind", ("127.0.0.1", 8941))] = OSError(errno.EADDRNOTAVAIL, "loopback unavailable")
    deferred = []
    with pytest.raises(SystemExit, match="127.0.0.1, port 8941"):
        with cli._listener_sockets(["127.0.0.1", "127.0.0.2"], 8941, deferred=deferred):
            pytest.fail("loopback address should not be deferred")
    assert deferred == []
    assert all(sock.closed for sock in network.sockets)


async def test_deferred_bind_recovery_attaches_listener_when_address_returns(monkeypatch, caplog):
    import aiohttp
    from amplifier_web.mcp_oauth import SafeAccessLogger

    monkeypatch.setattr(cli, "_DEFERRED_BIND_DELAYS", (0.01, 0.01, 0.01))
    with socket.socket() as probe_primary, socket.socket() as probe_secondary:
        probe_primary.bind(("127.0.0.1", 0))
        probe_secondary.bind(("127.0.0.2", 0))
        primary_port = probe_primary.getsockname()[1]
        recovery_port = probe_secondary.getsockname()[1]

    attempts = {"count": 0}
    original_bind = cli._bind_recovery_sockets

    async def flaky_bind(host, port):
        attempts["count"] += 1
        if attempts["count"] < 2:
            raise OSError(errno.EADDRNOTAVAIL, "still disconnected")
        return await original_bind("127.0.0.2", recovery_port)

    monkeypatch.setattr(cli, "_bind_recovery_sockets", flaky_bind)

    async def ping(request):
        return web.Response(text="pong")

    app = web.Application()
    app.router.add_get("/ping", ping)
    app.cleanup_ctx.append(cli._deferred_bind_recovery(["100.64.0.1"], recovery_port, None, SafeAccessLogger))

    runner = web.AppRunner(app)
    await runner.setup()
    try:
        with caplog.at_level("INFO", logger="amplifier_web.cli"):
            site = web.TCPSite(runner, "127.0.0.1", primary_port)
            await site.start()
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{primary_port}/ping") as resp:
                    assert resp.status == 200 and await resp.text() == "pong"
                for _ in range(50):
                    if attempts["count"] >= 2:
                        try:
                            async with session.get(f"http://127.0.0.2:{recovery_port}/ping") as resp:
                                if resp.status == 200:
                                    assert await resp.text() == "pong"
                                    break
                        except aiohttp.ClientError:
                            pass
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("deferred bind recovery did not attach listener")
        recovered = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovered"]
        assert len(recovered) == 1
        assert recovered[0].host == "100.64.0.1"
        assert recovered[0].attempt == 2
    finally:
        await runner.cleanup()

    # After cleanup, the dynamically recovered socket is closed and re-bindable.
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
        check.bind(("127.0.0.2", recovery_port))


async def test_deferred_bind_recovery_stops_after_bounded_attempts(monkeypatch, caplog, capsys):
    from amplifier_web.mcp_oauth import SafeAccessLogger

    monkeypatch.setattr(cli, "_DEFERRED_BIND_DELAYS", (0.01, 0.01, 0.01))
    attempts = {"count": 0}

    async def always_unavailable(host, port):
        attempts["count"] += 1
        raise OSError(errno.EADDRNOTAVAIL, "still disconnected")

    monkeypatch.setattr(cli, "_bind_recovery_sockets", always_unavailable)

    app = web.Application()
    app.cleanup_ctx.append(cli._deferred_bind_recovery(["100.64.0.1"], 8941, None, SafeAccessLogger))
    runner = web.AppRunner(app)
    with caplog.at_level("WARNING", logger="amplifier_web.cli"):
        await runner.setup()
        try:
            for _ in range(50):
                exhausted = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovery_exhausted"]
                if exhausted:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("bounded recovery did not terminate")
            await asyncio.sleep(0.05)
            assert attempts["count"] == 3
        finally:
            await runner.cleanup()

    exhausted = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovery_exhausted"]
    assert len(exhausted) == 1
    assert exhausted[0].deferred_binds == ["100.64.0.1"]
    assert exhausted[0].attempts == 3
    assert "3 retry attempts" in capsys.readouterr().err


async def test_deferred_bind_recovery_abandons_permanent_errors_immediately(monkeypatch, caplog):
    from amplifier_web.mcp_oauth import SafeAccessLogger

    monkeypatch.setattr(cli, "_DEFERRED_BIND_DELAYS", (0.01, 0.01, 0.01))
    attempts = {"count": 0}

    async def conflict(host, port):
        attempts["count"] += 1
        raise OSError(errno.EADDRINUSE, "taken")

    monkeypatch.setattr(cli, "_bind_recovery_sockets", conflict)

    app = web.Application()
    app.cleanup_ctx.append(cli._deferred_bind_recovery(["100.64.0.1"], 8941, None, SafeAccessLogger))
    runner = web.AppRunner(app)
    with caplog.at_level("WARNING", logger="amplifier_web.cli"):
        await runner.setup()
        try:
            for _ in range(50):
                abandoned = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovery_abandoned"]
                if abandoned:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("permanent error was not abandoned")
            await asyncio.sleep(0.05)
            assert attempts["count"] == 1
        finally:
            await runner.cleanup()

    abandoned = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovery_abandoned"]
    assert len(abandoned) == 1
    assert abandoned[0].errno == errno.EADDRINUSE


async def test_deferred_bind_recovery_teardown_completes_promptly_with_live_client_connection(monkeypatch):
    """Regression: Python 3.13 srv.wait_closed() hangs if awaited before closing client connections."""
    import aiohttp
    from amplifier_web.mcp_oauth import SafeAccessLogger

    monkeypatch.setattr(cli, "_DEFERRED_BIND_DELAYS", (0.01,))
    with socket.socket() as probe_primary, socket.socket() as probe_secondary:
        probe_primary.bind(("127.0.0.1", 0))
        probe_secondary.bind(("127.0.0.1", 0))
        primary_port = probe_primary.getsockname()[1]
        recovery_port = probe_secondary.getsockname()[1]

    original_bind = cli._bind_recovery_sockets
    recovered_ready = asyncio.Event()

    async def bind_secondary(host, port):
        sockets = await original_bind("127.0.0.1", recovery_port)
        recovered_ready.set()
        return sockets

    monkeypatch.setattr(cli, "_bind_recovery_sockets", bind_secondary)

    cleanup_events: list[str] = []

    async def on_service_close(_app):
        cleanup_events.append("service_closed")

    async def ping(_request):
        return web.Response(text="pong")

    app = web.Application()
    app.router.add_get("/ping", ping)
    app.on_cleanup.append(on_service_close)
    app.cleanup_ctx.append(cli._deferred_bind_recovery(["100.64.0.1"], recovery_port, None, SafeAccessLogger))

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", primary_port)
    await site.start()

    raw_writer = None
    session = aiohttp.ClientSession()
    try:
        await asyncio.wait_for(recovered_ready.wait(), timeout=2.0)
        # Exercise a live keep-alive HTTP client AND a live raw TCP connection
        # held open on the recovered listener while teardown runs.
        for _ in range(50):
            try:
                async with session.get(f"http://127.0.0.1:{recovery_port}/ping") as resp:
                    if resp.status == 200:
                        assert await resp.text() == "pong"
                        break
            except aiohttp.ClientError:
                await asyncio.sleep(0.01)
        else:
            pytest.fail("recovered listener never answered /ping")

        _raw_reader, raw_writer = await asyncio.open_connection("127.0.0.1", recovery_port)
        await asyncio.sleep(0.02)

        # Must finish promptly even while both client connections remain open.
        await asyncio.wait_for(runner.cleanup(), timeout=3.0)
    finally:
        if raw_writer is not None:
            raw_writer.close()
        await session.close()

    assert cleanup_events == ["service_closed"]
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
        check.bind(("127.0.0.1", recovery_port))


async def test_deferred_bind_recovery_cleans_up_host_a_when_host_b_attach_fails(monkeypatch, caplog):
    """Host A recovers cleanly; Host B fails during create_server attach; Host A and on_cleanup still run."""
    import aiohttp
    from amplifier_web.mcp_oauth import SafeAccessLogger

    monkeypatch.setattr(cli, "_DEFERRED_BIND_DELAYS", (0.01,))
    with socket.socket() as probe_a, socket.socket() as probe_b:
        probe_a.bind(("127.0.0.1", 0))
        probe_b.bind(("127.0.0.1", 0))
        port_a = probe_a.getsockname()[1]
        port_b = probe_b.getsockname()[1]

    original_bind = cli._bind_recovery_sockets

    async def bind_for_host(host, port):
        target_port = port_a if host == "100.64.0.1" else port_b
        return await original_bind("127.0.0.1", target_port)

    monkeypatch.setattr(cli, "_bind_recovery_sockets", bind_for_host)

    loop = asyncio.get_running_loop()
    original_create_server = loop.create_server
    attach_calls = {"count": 0}
    host_b_failed = asyncio.Event()

    async def flaky_create_server(protocol_factory, *args, **kwargs):
        attach_calls["count"] += 1
        sock = kwargs.get("sock")
        if sock is not None and sock.getsockname()[1] == port_b:
            host_b_failed.set()
            raise RuntimeError("simulated attach failure on host B")
        return await original_create_server(protocol_factory, *args, **kwargs)

    monkeypatch.setattr(loop, "create_server", flaky_create_server)

    cleanup_events: list[str] = []

    async def on_service_close(_app):
        cleanup_events.append("service_closed")

    async def ping(_request):
        return web.Response(text="pong-a")

    app = web.Application()
    app.router.add_get("/ping", ping)
    app.on_cleanup.append(on_service_close)
    app.cleanup_ctx.append(
        cli._deferred_bind_recovery(["100.64.0.1", "100.64.0.2"], port_a, None, SafeAccessLogger)
    )

    runner = web.AppRunner(app)
    with caplog.at_level("INFO", logger="amplifier_web.cli"):
        await runner.setup()
        try:
            await asyncio.wait_for(host_b_failed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            # Host A is live and serving, while Host B's failed socket was closed immediately.
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port_a}/ping") as resp:
                    assert resp.status == 200 and await resp.text() == "pong-a"
            with socket.socket() as check_b:
                check_b.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
                check_b.bind(("127.0.0.1", port_b))
        finally:
            await asyncio.wait_for(runner.cleanup(), timeout=3.0)

    assert cleanup_events == ["service_closed"]
    abandoned = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovery_abandoned"]
    assert len(abandoned) == 1 and abandoned[0].host == "100.64.0.2"
    # Host A's recovered socket is closed and re-bindable after teardown.
    with socket.socket() as check_a:
        check_a.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
        check_a.bind(("127.0.0.1", port_a))


async def test_deferred_bind_recovery_outer_finally_cleans_up_after_unexpected_task_error(monkeypatch, caplog):
    """Even if recover() dies with an unexpected non-OSError after host A recovers, cleanup still runs."""
    from amplifier_web.mcp_oauth import SafeAccessLogger

    monkeypatch.setattr(cli, "_DEFERRED_BIND_DELAYS", (0.01, 0.01))
    with socket.socket() as probe_a:
        probe_a.bind(("127.0.0.1", 0))
        port_a = probe_a.getsockname()[1]

    original_bind = cli._bind_recovery_sockets
    crashed = asyncio.Event()
    calls = {"host_b": 0}

    async def bind_then_crash(host, port):
        if host == "100.64.0.1":
            return await original_bind("127.0.0.1", port_a)
        calls["host_b"] += 1
        if calls["host_b"] == 1:
            raise OSError(errno.EADDRNOTAVAIL, "try again")
        crashed.set()
        raise RuntimeError("unexpected non-OSError boom")

    monkeypatch.setattr(cli, "_bind_recovery_sockets", bind_then_crash)

    cleanup_events: list[str] = []

    async def on_service_close(_app):
        cleanup_events.append("service_closed")

    app = web.Application()
    app.on_cleanup.append(on_service_close)
    app.cleanup_ctx.append(
        cli._deferred_bind_recovery(["100.64.0.1", "100.64.0.2"], port_a, None, SafeAccessLogger)
    )

    runner = web.AppRunner(app)
    with caplog.at_level("WARNING", logger="amplifier_web.cli"):
        await runner.setup()
        try:
            await asyncio.wait_for(crashed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
        finally:
            await asyncio.wait_for(runner.cleanup(), timeout=3.0)

    assert cleanup_events == ["service_closed"]
    errors = [r for r in caplog.records if getattr(r, "event", None) == "listener.bind_recovery_error"]
    assert len(errors) == 1
    with socket.socket() as check_a:
        check_a.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
        check_a.bind(("127.0.0.1", port_a))


async def test_bind_recovery_sockets_uses_loop_getaddrinfo_off_event_loop(monkeypatch):
    """Recovery DNS resolution uses loop.getaddrinfo instead of blocking socket.getaddrinfo on the loop."""
    import threading

    loop = asyncio.get_running_loop()
    original_loop_getaddrinfo = loop.getaddrinfo
    original_socket_getaddrinfo = socket.getaddrinfo
    loop_thread = threading.current_thread()
    observed = {"loop_called": False, "worker_thread": False}

    async def spy_loop_getaddrinfo(host, port, **kwargs):
        observed["loop_called"] = True
        return await original_loop_getaddrinfo(host, port, **kwargs)

    def spy_socket_getaddrinfo(*args, **kwargs):
        assert threading.current_thread() is not loop_thread, "socket.getaddrinfo blocked event-loop thread"
        observed["worker_thread"] = True
        return original_socket_getaddrinfo(*args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", spy_loop_getaddrinfo)
    monkeypatch.setattr(socket, "getaddrinfo", spy_socket_getaddrinfo)

    sockets = await cli._bind_recovery_sockets("127.0.0.1", 0)
    try:
        assert sockets
        assert observed["loop_called"]
        assert observed["worker_thread"]
    finally:
        for sock in sockets:
            sock.close()