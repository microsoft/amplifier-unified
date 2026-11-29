"""Continuous LAN naming for a prepared consumer HTTPS installation.

Advertisements are reachability hints, never peer authorization or browser trust.
The existing linked-installation identity and HTTPS offer own those boundaries.
No daemon, interface, resolver or firewall configuration is changed here.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import logging
from pathlib import Path
import socket
from urllib.parse import urlsplit

log = logging.getLogger(__name__)
SERVICE = "_amplifier-web._tcp.local."
POLL_SECONDS = 5
_TAILSCALE = (ipaddress.ip_network("100.64.0.0/10"),
              ipaddress.ip_network("fd7a:115c:a1e0::/48"))


@dataclass(frozen=True)
class Addresses:
    addresses: tuple[str, ...]
    interfaces: tuple[str | int, ...]


def current_addresses(families: frozenset[int]) -> Addresses:
    """Observe current interface addresses without packets or network changes.

    IPv6 link-local addresses require a receiving interface scope, so they are
    not published as globally usable host addresses. Tailscale uses its own DNS
    route; multicast LAN naming does not make a remote tailnet discoverable.
    """
    import ifaddr

    addresses, interfaces = set(), set()
    for adapter in ifaddr.get_adapters():
        for row in adapter.ips:
            raw = row.ip[0] if isinstance(row.ip, tuple) else row.ip
            try:
                value = ipaddress.ip_address(raw)
            except ValueError:
                continue
            family = socket.AF_INET if value.version == 4 else socket.AF_INET6
            if (family not in families or value.is_unspecified or value.is_loopback
                    or value.is_multicast or value.version == 6 and value.is_link_local
                    or any(value.version == network.version and value in network for network in _TAILSCALE)):
                continue
            if value.version == 6:
                if not isinstance(adapter.index, int) or adapter.index <= 0:
                    continue
                interfaces.add(adapter.index)
            else:
                interfaces.add(str(value))
            addresses.add(str(value))
    return Addresses(tuple(sorted(addresses)),
                     tuple(sorted(interfaces, key=lambda item: (isinstance(item, int), str(item)))))


class _Publication:
    def __init__(self, zeroconf, info):
        self.zeroconf, self.info = zeroconf, info

    @classmethod
    async def open(cls, offer: dict, addresses: Addresses):
        from zeroconf import IPVersion, ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf

        versions = {ipaddress.ip_address(value).version for value in addresses.addresses}
        version = IPVersion.All if len(versions) == 2 else (IPVersion.V6Only if 6 in versions else IPVersion.V4Only)
        origin = urlsplit(offer["origin"])
        label = "".join(char for char in socket.gethostname().split(".")[0] if char.isprintable())
        label = label.encode("utf-8")[:160].decode("utf-8", errors="ignore") or "Amplifier"
        info = ServiceInfo(SERVICE, f"Amplifier-{offer['installationId']}.{SERVICE}",
                           server=origin.hostname + ".", port=origin.port,
                           parsed_addresses=list(addresses.addresses),
                           properties={"installationId": offer["installationId"], "scheme": "https", "label": label},
                           host_ttl=30, other_ttl=30)
        zeroconf = AsyncZeroconf(interfaces=list(addresses.interfaces), ip_version=version)
        result = cls(zeroconf, info)
        try:
            # A name change would no longer match the installation certificate.
            async with asyncio.timeout(10):
                announcement = await zeroconf.async_register_service(info, allow_name_change=False)
                await announcement
        except BaseException:
            await zeroconf.async_close()
            raise
        return result

    async def close(self):
        try:
            async with asyncio.timeout(3):
                withdrawal = await self.zeroconf.async_unregister_service(self.info)
                await withdrawal
        finally:
            await self.zeroconf.async_close()


class ConsumerLanAdvertisement:
    """Own only one host's advertisement; LAN failures leave HTTPS running."""

    def __init__(self, offer: dict, families: frozenset[int]):
        self.offer, self.families = offer, families
        self.snapshot = None
        self.publication = None
        self.task = None
        self.status = "waiting"

    @classmethod
    def for_listener(cls, home: Path, config: dict, sockets):
        from .consumer_network import _read
        from .consumer_connection import export_connection

        if _read(Path(home), "config/consumer-network.json") is None:
            return None  # Ordinary/custom installations retain their own policy.
        offer = export_connection(home)
        if (offer["origin"] not in config["public_origins"]
                or set(config["bind"]) != {"0.0.0.0", "::"}
                or config["tls"]["method"] != "ca"
                or urlsplit(offer["origin"]).port != config["port"]):
            return None  # Changed network configuration has its own owner.
        return cls(offer, frozenset(item.family for item in sockets))

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._run(), name="consumer-lan-advertisement")

    async def refresh(self):
        snapshot = await asyncio.to_thread(current_addresses, self.families)
        if snapshot == self.snapshot:
            return
        # Withdraw old addresses before publishing new ones. Zero addresses is a
        # valid offline state, and reappearance is retried by this same owner.
        self.snapshot = None
        await self._withdraw()
        if snapshot.addresses:
            self.publication = await _Publication.open(self.offer, snapshot)
            self.status = "advertised"
        else:
            self.status = "offline"
        self.snapshot = snapshot

    async def _withdraw(self):
        publication, self.publication = self.publication, None
        if publication is not None:
            await publication.close()

    async def _run(self):
        try:
            while True:
                try:
                    await self.refresh()
                except Exception as error:
                    # Do not print addresses, certificate material or daemon
                    # replies. Retry the observation without restarting the host.
                    self.status = "unavailable"
                    self.snapshot = None
                    try:
                        await self._withdraw()
                    except Exception:
                        pass
                    log.debug("Consumer LAN publication unavailable (%s)", type(error).__name__)
                await asyncio.sleep(POLL_SECONDS)
        finally:
            await self._withdraw()

    async def close(self, _app=None):
        try:
            if self.task is not None:
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
                finally:
                    self.task = None
            else:
                await self._withdraw()
        except Exception as error:
            log.debug("Consumer LAN withdrawal unavailable (%s)", type(error).__name__)
