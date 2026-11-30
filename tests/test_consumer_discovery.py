import asyncio
import socket
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_discovery as discovery


FAMILIES = frozenset({socket.AF_INET, socket.AF_INET6})
IDENTITY = "a" * 32
OFFER = {"installationId": IDENTITY, "origin": f"https://amplifier-{IDENTITY}.local:8941"}


def adapter(index, *addresses):
    return SimpleNamespace(index=index, ips=[SimpleNamespace(ip=value) for value in addresses])


def test_addresses_observe_multiple_interfaces_and_actual_bound_families(monkeypatch):
    import ifaddr
    monkeypatch.setattr(ifaddr, "get_adapters", lambda: [
        adapter(1, "127.0.0.1", ("::1", 0, 0)),
        adapter(2, "192.168.1.8", ("fd12:3456::8", 0, 2), ("fe80::8", 0, 2)),
        adapter(3, "10.0.0.8", "169.254.5.8"),
        adapter(4, "100.101.102.103", ("fd7a:115c:a1e0::1", 0, 4)),
        adapter(5, "0.0.0.0", "224.0.0.1", "invalid"),
    ])
    found = discovery.current_addresses(FAMILIES)
    assert set(found.addresses) == {"192.168.1.8", "10.0.0.8", "169.254.5.8", "fd12:3456::8"}
    assert set(found.interfaces) == {"192.168.1.8", "10.0.0.8", "169.254.5.8", 2}
    assert discovery.current_addresses(frozenset({socket.AF_INET6})) == discovery.Addresses(("fd12:3456::8",), (2,))


@pytest.mark.asyncio
async def test_address_changes_withdraw_old_routes_and_keep_identity(monkeypatch):
    events = []
    current = discovery.Addresses(("192.168.1.8", "10.0.0.8"), ("192.168.1.8", "10.0.0.8"))

    class Published:
        @staticmethod
        async def open(offer, addresses):
            events.append(("open", offer, addresses))
            return Published()

        async def close(self):
            events.append(("close",))

    monkeypatch.setattr(discovery, "current_addresses", lambda families: current)
    monkeypatch.setattr(discovery, "_Publication", Published)
    owner = discovery.ConsumerLanAdvertisement(OFFER, FAMILIES)
    await owner.refresh()
    await owner.refresh()  # No churn while interfaces stay unchanged.
    assert len(events) == 1 and owner.status == "advertised"
    current = discovery.Addresses(("10.0.0.9",), ("10.0.0.9",))
    await owner.refresh()
    assert events[-2:] == [("close",), ("open", OFFER, current)]
    current = discovery.Addresses((), ())
    await owner.refresh()
    assert owner.status == "offline" and events[-1] == ("close",)
    current = discovery.Addresses(("fd12:3456::9",), (7,))
    await owner.refresh()
    assert events[-1] == ("open", OFFER, current)
    await owner.close()
    assert events[-1] == ("close",)


@pytest.mark.asyncio
async def test_failed_publication_retries_and_shutdown_settles_owner(monkeypatch):
    calls, closed = [], []
    completed = asyncio.Event()
    snapshot = discovery.Addresses(("10.0.0.8",), ("10.0.0.8",))
    monkeypatch.setattr(discovery, "current_addresses", lambda families: snapshot)
    monkeypatch.setattr(discovery, "POLL_SECONDS", .001)

    class Published:
        @staticmethod
        async def open(offer, addresses):
            calls.append(addresses)
            if len(calls) == 1:
                raise OSError("multicast temporarily unavailable")
            completed.set()
            return Published()

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(discovery, "_Publication", Published)
    owner = discovery.ConsumerLanAdvertisement(OFFER, FAMILIES)
    owner.start()
    owner.start()
    await asyncio.wait_for(completed.wait(), 1)
    assert len(calls) == 2 and owner.status == "advertised"
    await owner.close()
    assert owner.task is None and closed == [True]


@pytest.mark.asyncio
async def test_interface_observation_failure_withdraws_stale_advertisement(monkeypatch):
    withdrawn = asyncio.Event()
    owner = discovery.ConsumerLanAdvertisement(OFFER, FAMILIES)

    class Published:
        async def close(self):
            withdrawn.set()

    owner.publication = Published()
    def failed(_families):
        raise OSError("interface observation failed")
    monkeypatch.setattr(discovery, "current_addresses", failed)
    owner.start()
    await asyncio.wait_for(withdrawn.wait(), 1)
    assert owner.status == "unavailable" and owner.publication is None
    await owner.close()


@pytest.mark.asyncio
async def test_real_service_records_use_stable_name_and_bounded_ttl(monkeypatch):
    import zeroconf.asyncio
    monkeypatch.setattr(socket, "gethostname", lambda: "Test computer.local")
    calls = []
    class FakeTransport:
        def __init__(self, **kwargs):
            calls.append(("transport", kwargs))
        async def async_register_service(self, info, **kwargs):
            calls.append(("register", info, kwargs))
            return asyncio.sleep(0)
        async def async_unregister_service(self, info):
            calls.append(("withdraw", info))
            return asyncio.sleep(0)
        async def async_close(self):
            calls.append(("close",))
    monkeypatch.setattr(zeroconf.asyncio, "AsyncZeroconf", FakeTransport)
    addresses = discovery.Addresses(("10.0.0.8", "fd12:3456::8"), ("10.0.0.8", 2))
    result = await discovery._Publication.open(OFFER, addresses)
    _, info, options = calls[1]
    assert info.server == f"amplifier-{IDENTITY}.local."
    assert info.name == f"Amplifier-{IDENTITY}.{discovery.SERVICE}"
    assert set(info.parsed_addresses()) == set(addresses.addresses)
    assert info.host_ttl == info.other_ttl == 30
    assert info.decoded_properties == {"installationId": IDENTITY, "scheme": "https", "label": "Test computer"}
    assert options == {"allow_name_change": False}
    await result.close()
    assert calls[-2:] == [("withdraw", info), ("close",)]


def test_listener_admission_uses_existing_prepared_identity(tmp_path):
    from amplifier_web.consumer_network import prepare_consumer_network
    from amplifier_web.deployment import load_server_config
    config = {"bind": ["0.0.0.0", "::"], "port": 8941, "public_origins": [], "tls": {"method": "ca"}}
    sockets = [SimpleNamespace(family=socket.AF_INET)]
    assert discovery.ConsumerLanAdvertisement.for_listener(tmp_path, config, sockets) is None
    assert not list(tmp_path.iterdir())
    prepared = prepare_consumer_network(tmp_path)
    config = load_server_config(tmp_path)
    owner = discovery.ConsumerLanAdvertisement.for_listener(tmp_path, config, sockets)
    assert owner.offer["installationId"] == prepared["installationId"]
    assert owner.offer["origin"] == prepared["lanOrigin"]
    assert owner.families == frozenset({socket.AF_INET})
    config["bind"] = ["127.0.0.1"]
    assert discovery.ConsumerLanAdvertisement.for_listener(tmp_path, config, sockets) is None


def test_invalid_identity_is_preserved_for_recovery(tmp_path):
    from amplifier_web.consumer_network import prepare_consumer_network
    from amplifier_web.deployment import load_server_config
    prepare_consumer_network(tmp_path)
    record = tmp_path / "config/consumer-network.json"
    record.write_text("{}"); original = record.read_bytes()
    with pytest.raises(ValueError):
        discovery.ConsumerLanAdvertisement.for_listener(tmp_path, load_server_config(tmp_path), [])
    assert record.read_bytes() == original


def test_cli_advertises_only_after_listener_attach_and_closes_with_application(tmp_path, monkeypatch):
    from aiohttp import web
    from amplifier_web import cli, server
    events = []
    class Owner:
        def start(self):
            events.append("start")
        async def close(self, app):
            events.append("close")
    monkeypatch.setattr(discovery.ConsumerLanAdvertisement, "for_listener", lambda *args: Owner())
    monkeypatch.setattr("amplifier_web.settings_migration.migrate_settings", lambda *args: None)
    monkeypatch.setattr("amplifier_web.host.config.load_config", lambda *args: None)
    async def create_app(*args, **kwargs):
        events.append("constructed")
        return web.Application()
    monkeypatch.setattr(server, "create_app", create_app)
    def run_app(pending, **options):
        async def run():
            app = await pending
            assert events == ["constructed"]
            options["print"]("attached")
            assert events == ["constructed", "start"]
            for close in app.on_cleanup:
                await close(app)
        asyncio.run(run())
    monkeypatch.setattr(web, "run_app", run_app)
    cli._serve_listeners(SimpleNamespace(workspace=tmp_path, no_open=True), tmp_path,
                         {"bind": ["0.0.0.0", "::"], "port": 8941, "public_origins": []},
                         object(), [])
    assert events == ["constructed", "start", "close"]
