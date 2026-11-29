"""Optional Tailscale HTTPS on the existing consumer listener.

Tailscale owns login, DNS and certificate issuance. Unified observes only this
node, renews its allowed certificate, and admits that exact origin while ready.
The installation identity, local CA, LAN naming and peer grants do not change.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import uuid

POLL_SECONDS = 60
RENEW_BEFORE = timedelta(days=14)


def executable():
    candidates = []
    if sys.platform == 'darwin':
        candidates.append('/Applications/Tailscale.app/Contents/MacOS/Tailscale')
    elif os.name == 'nt':
        candidates.append(str(Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Tailscale/tailscale.exe'))
    path = shutil.which('tailscale')
    if path:
        candidates.append(path)
    return next((str(Path(value).resolve()) for value in candidates if Path(value).is_file()), None)


def node(status, families):
    """Admit only a running kernel-network node's HTTPS-enabled MagicDNS name."""
    if not isinstance(status, dict) or status.get('BackendState') != 'Running' or status.get('TUN') is not True:
        return None
    own, tailnet = status.get('Self') or {}, status.get('CurrentTailnet') or {}
    if not isinstance(own, dict) or not isinstance(tailnet, dict) or tailnet.get('MagicDNSEnabled') is not True:
        return None
    domain = str(own.get('DNSName', '')).removesuffix('.').lower()
    suffix = str(tailnet.get('MagicDNSSuffix', '')).removesuffix('.').lower()
    identity = own.get('ID')
    domains = status.get('CertDomains')
    addresses = own.get('TailscaleIPs') or status.get('TailscaleIPs') or []
    if (len(domain) > 253 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.ts\.net', domain)
            or any(len(label) > 63 for label in domain.split('.'))
            or domain.split('.', 1)[1] != suffix or not isinstance(domains, list) or domain not in domains
            or not isinstance(addresses, list)
            or not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9]+', identity)):
        return None
    import ipaddress
    found = set()
    for value in addresses:
        if not isinstance(value, str):
            continue
        try:
            ip = ipaddress.ip_address(value)
            found.add(socket.AF_INET if ip.version == 4 else socket.AF_INET6)
        except ValueError:
            continue
    if not found.intersection(families):
        return None
    return {'nodeId': identity, 'name': domain}


def observe(command, families):
    result = subprocess.run([command, 'status', '--json', '--peers=false'],
                            capture_output=True, check=False, timeout=10)
    if result.returncode or len(result.stdout) > 1024 * 1024:
        return None
    return node(json.loads(result.stdout), families)


def certificate_context(pair, name, directory):
    """Check the public chain and key before publishing an SNI context."""
    from cryptography import x509
    from cryptography.x509.verification import PolicyBuilder, Store, VerificationError
    import certifi
    if len(pair) > 128 * 1024:
        raise ValueError('Tailscale certificate output is too large')
    certificates = re.findall(b'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', pair, re.S)
    try:
        chain = [x509.load_pem_x509_certificate(value) for value in certificates]
        if not chain or chain[0].extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName) != [name]:
            raise ValueError('Tailscale certificate does not match this node')
        roots = x509.load_pem_x509_certificates(Path(certifi.where()).read_bytes())
        PolicyBuilder().store(Store(roots)).build_server_verifier(x509.DNSName(name)).verify(chain[0], chain[1:])
    except (x509.ExtensionNotFound, x509.DuplicateExtension, VerificationError) as error:
        raise ValueError('Tailscale certificate is not publicly trusted for this node') from error
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    # The daemon retains its certificate cache. This temporary private copy is
    # needed only while OpenSSL loads the context; it never enters app payloads.
    if os.name == 'nt':
        from . import windows_files
        root = Path(directory) / ('tailscale-' + uuid.uuid4().hex)
        try:
            with windows_files.directory(root, owned_root=directory, create=True) as pinned:
                pinned.publish_private('pair.pem', pair)
                try:
                    context.load_cert_chain(root / 'pair.pem')
                finally:
                    pinned.remove_private('pair.pem', hashlib.sha256(pair).hexdigest())
        finally:
            try:
                root.rmdir()
            except FileNotFoundError:
                pass
    else:
        from .deployment import write_private
        with tempfile.TemporaryDirectory(prefix='.tailscale-', dir=directory) as temporary:
            path = Path(temporary) / 'pair.pem'
            write_private(path, pair, owned_root=temporary)
            context.load_cert_chain(path)
    return context, chain[0].not_valid_after_utc


def acquire(command, selected, directory):
    # CertDomains admission above means the tailnet already enabled HTTPS. Do
    # not invoke login, Serve/Funnel, enable HTTPS, or change another service.
    result = subprocess.run([command, 'cert', '--cert-file=-', '--key-file=-',
                             '--min-validity=336h', selected['name']],
                            capture_output=True, check=False, timeout=60)
    if result.returncode:
        raise RuntimeError('Tailscale certificate is unavailable')
    return certificate_context(result.stdout, selected['name'], directory)


class ConsumerTailscaleRoute:
    def __init__(self, identity, port, families, directory, context):
        self.identity, self.port, self.families = identity, port, families
        self.directory, self.context = directory, context
        self.selected = self.served = self.expires = None
        self.app = self.task = None
        self.status = 'unavailable'
        self.base_origins = self.base_hosts = self.base_allowed = None

    @classmethod
    def for_listener(cls, home, config, sockets, context):
        from .consumer_discovery import ConsumerLanAdvertisement
        if not isinstance(context, ssl.SSLContext):
            return None
        eligible = ConsumerLanAdvertisement.for_listener(home, config, sockets)
        if eligible is None or context.sni_callback is not None:
            return None
        return cls(eligible.offer['installationId'], config['port'], eligible.families,
                   Path(home) / 'config/tls', context)

    def attach(self, app):
        self.app = app
        self.base_origins = tuple(app['server_config']['public_origins'])
        self.base_hosts, self.base_allowed = app['permitted_hosts'], app['allowed_origins']
        self.context.sni_callback = self._sni
        app['consumer_tailscale'] = self

    def _sni(self, connection, name, initial):
        if (self.selected is not None and isinstance(name, str) and name.lower() == self.selected['name'] and self.served is not None
                and self.expires > datetime.now(UTC)):
            connection.context = self.served

    def public(self):
        ready = self.selected is not None and self.served is not None and self.expires > datetime.now(UTC)
        return {'installationId': self.identity, 'status': 'ready' if ready else self.status,
                'origin': f"https://{self.selected['name']}:{self.port}" if ready else None,
                'remoteReachabilityVerified': False}

    def _apply_origins(self):
        if self.app is None:
            return
        value = self.public()
        origins = [*self.base_origins]
        hosts, allowed = self.base_hosts, self.base_allowed
        if value['origin']:
            origins.append(value['origin'])
            hosts = hosts | {self.selected['name']}
            allowed = allowed | {value['origin']}
        self.app['server_config']['public_origins'] = origins
        self.app['permitted_hosts'], self.app['allowed_origins'] = frozenset(hosts), frozenset(allowed)

    async def refresh(self):
        command = executable()
        selected = await self._operation(observe, command, self.families) if command else None
        if selected != self.selected:
            self.selected, self.served, self.expires = selected, None, None
            self._apply_origins()
        if selected is None:
            self.status = 'unavailable'
            return
        if self.served is None or self.expires - datetime.now(UTC) <= RENEW_BEFORE:
            try:
                context, expires = await self._operation(acquire, command, selected, self.directory)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self.status = 'certificate_unavailable'
            else:
                self.served, self.expires = context, expires
                self.status = 'ready'
        self._apply_origins()

    async def _operation(self, function, *args):
        pending = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # subprocess.run owns its bounded child and temporary key material.
            # Settle that ownership before shutdown; never strand a renewal.
            try:
                await pending
            except Exception:
                pass
            raise

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._run())

    async def _run(self):
        while True:
            try:
                await self.refresh()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self.selected = self.served = self.expires = None
                self.status = 'unavailable'
                self._apply_origins()
            await asyncio.sleep(POLL_SECONDS)

    async def close(self, _app=None):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.selected = self.served = self.expires = None
        self.status = 'unavailable'
        self._apply_origins()
        self.context.sni_callback = None
