from datetime import UTC, datetime, timedelta
import asyncio
from copy import deepcopy
from pathlib import Path
import socket
import ssl
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_tailscale as route

NAME = 'computer.tail123.ts.net'
NODE = {'nodeId': 'n123CNTRL', 'name': NAME}
FAMILIES = frozenset({socket.AF_INET, socket.AF_INET6})


def status():
    return {'BackendState': 'Running', 'TUN': True, 'Self': {
        'ID': NODE['nodeId'], 'DNSName': NAME + '.', 'TailscaleIPs': ['100.100.1.1']},
        'CurrentTailnet': {'MagicDNSEnabled': True, 'MagicDNSSuffix': 'tail123.ts.net'},
        'CertDomains': [NAME]}


def test_node_requires_current_kernel_route_and_explicit_https_domain():
    original = status()
    assert route.node(original, FAMILIES) == NODE
    for field, value in [('BackendState', 'NeedsLogin'), ('TUN', False), ('CertDomains', []), ('CertDomains', NAME)]:
        changed = deepcopy(original); changed[field] = value
        assert route.node(changed, FAMILIES) is None
    for field, value in [('DNSName', 'attacker.example.org'), ('DNSName', 'other.tail123.ts.net'),
                         ('ID', ''), ('TailscaleIPs', []), ('TailscaleIPs', 123)]:
        changed = deepcopy(original); changed['Self'][field] = value
        assert route.node(changed, FAMILIES) is None
    changed = deepcopy(original); changed['CurrentTailnet']['MagicDNSEnabled'] = False
    assert route.node(changed, FAMILIES) is None
    assert route.node(original, frozenset({socket.AF_INET6})) is None
    changed = deepcopy(original); changed['Self']['TailscaleIPs'] = ['fd7a:115c:a1e0::1']
    assert route.node(changed, frozenset({socket.AF_INET6})) == NODE


def owner():
    item = route.ConsumerTailscaleRoute('a' * 32, 8941, FAMILIES, Path('/unused'),
                                      ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
    app = {'server_config': {'public_origins': ['https://localhost:8941']},
           'permitted_hosts': frozenset({'localhost'}),
           'allowed_origins': frozenset({'https://localhost:8941'})}
    item.attach(app)
    return item, app


@pytest.mark.asyncio
async def test_current_origin_admission_renewal_and_disappearance_preserve_local_identity(monkeypatch):
    item, app = owner()
    selected, calls = NODE, []
    monkeypatch.setattr(route, 'executable', lambda: '/installed/tailscale')
    monkeypatch.setattr(route, 'observe', lambda *args: selected)
    def acquire(*args):
        calls.append(args)
        return ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), datetime.now(UTC) + timedelta(days=60)
    monkeypatch.setattr(route, 'acquire', acquire)
    await item.refresh()
    assert item.public() == {'installationId': 'a' * 32, 'status': 'ready',
                            'origin': 'https://' + NAME + ':8941', 'remoteReachabilityVerified': False}
    assert app['allowed_origins'] == {'https://localhost:8941', 'https://' + NAME + ':8941'}
    connection = SimpleNamespace(context=item.context)
    item._sni(connection, NAME, item.context)
    assert connection.context is item.served
    other = SimpleNamespace(context=item.context)
    item._sni(other, 'different.tail123.ts.net', item.context)
    assert other.context is item.context
    await item.refresh()
    assert len(calls) == 1
    item.expires = datetime.now(UTC) + timedelta(days=1)
    await item.refresh()
    assert len(calls) == 2
    selected = None
    await item.refresh()
    assert item.public()['origin'] is None
    assert app['permitted_hosts'] == {'localhost'}
    assert app['allowed_origins'] == {'https://localhost:8941'}
    assert app['server_config']['public_origins'] == ['https://localhost:8941']
    assert item.identity == 'a' * 32
    selected = {'nodeId': 'n456CNTRL', 'name': 'changed.tail123.ts.net'}
    await item.refresh()
    assert NAME not in app['permitted_hosts']
    assert selected['name'] in app['permitted_hosts']
    await item.close()
    assert item.context.sni_callback is None and item.public()['origin'] is None


@pytest.mark.asyncio
async def test_failed_certificate_does_not_admit_domain_or_break_local_https(monkeypatch):
    item, app = owner()
    monkeypatch.setattr(route, 'executable', lambda: '/installed/tailscale')
    monkeypatch.setattr(route, 'observe', lambda *args: NODE)
    def denied(*args):
        raise RuntimeError('operator permission unavailable')
    monkeypatch.setattr(route, 'acquire', denied)
    await item.refresh()
    assert item.public()['status'] == 'certificate_unavailable'
    assert item.public()['origin'] is None
    assert app['permitted_hosts'] == {'localhost'}
    connection = SimpleNamespace(context=item.context)
    item._sni(connection, NAME, item.context)
    assert connection.context is item.context
    await item.close()


@pytest.mark.asyncio
async def test_absent_tailscale_performs_no_command_or_certificate_operation(monkeypatch):
    item, app = owner()
    monkeypatch.setattr(route, 'executable', lambda: None)
    monkeypatch.setattr(route, 'observe', lambda *args: pytest.fail('No installed Tailscale'))
    monkeypatch.setattr(route, 'acquire', lambda *args: pytest.fail('No authorization to install Tailscale'))
    await item.refresh()
    assert item.public()['origin'] is None and app['permitted_hosts'] == {'localhost'}
    await item.close()


@pytest.mark.asyncio
async def test_shutdown_settles_bounded_certificate_operation(monkeypatch):
    import threading
    started, finish = threading.Event(), threading.Event()
    item, app = owner()
    monkeypatch.setattr(route, 'executable', lambda: '/installed/tailscale')
    monkeypatch.setattr(route, 'observe', lambda *args: NODE)
    def acquire(*args):
        started.set()
        assert finish.wait(3)
        return ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), datetime.now(UTC) + timedelta(days=60)
    monkeypatch.setattr(route, 'acquire', acquire)
    item.start()
    assert await asyncio.to_thread(started.wait, 3)
    closing = asyncio.create_task(item.close())
    await asyncio.sleep(0)
    assert not closing.done()
    finish.set()
    await asyncio.wait_for(closing, 3)
    assert item.task is None and item.public()['origin'] is None
    assert app['allowed_origins'] == {'https://localhost:8941'}


def certificate_pair(tmp_path, monkeypatch, name=NAME):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
    import certifi
    key, root_key = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Synthetic public root')])
    now = datetime.now(UTC)
    root = (x509.CertificateBuilder().subject_name(root_name).issuer_name(root_name).public_key(root_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(root_key.public_key()), critical=False)
        .sign(root_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(root_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=60))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), critical=True)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(root_key, hashes.SHA256()))
    pem = root.public_bytes(serialization.Encoding.PEM)
    root_path = tmp_path / 'root.pem'; root_path.write_bytes(pem)
    monkeypatch.setattr(certifi, 'where', lambda: str(root_path))
    pair = leaf.public_bytes(serialization.Encoding.PEM) + key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return pair, pem


def test_certificate_verifies_chain_name_and_key_without_retaining_secret(tmp_path, monkeypatch):
    pair, pem = certificate_pair(tmp_path, monkeypatch)
    destination = tmp_path / 'private'; destination.mkdir()
    context, expires = route.certificate_context(pair, NAME, destination)
    assert isinstance(context, ssl.SSLContext) and expires > datetime.now(UTC)
    assert not list(destination.iterdir())
    with pytest.raises(ValueError, match='match this node'):
        route.certificate_context(pair, 'other.tail123.ts.net', destination)
    with pytest.raises(ssl.SSLError):
        route.certificate_context(pair.split(b'-----BEGIN PRIVATE KEY-----')[0], NAME, destination)


def test_one_real_tls_listener_keeps_local_certificate_and_selects_exact_tailnet_name(tmp_path, monkeypatch):
    import threading
    public_dir, local_dir = tmp_path / 'public', tmp_path / 'local'
    public_dir.mkdir(); local_dir.mkdir()
    pair, public_root = certificate_pair(public_dir, monkeypatch)
    public_context, expires = route.certificate_context(pair, NAME, public_dir)
    local_pair, local_root = certificate_pair(local_dir, monkeypatch, 'localhost')
    local_context, _ = route.certificate_context(local_pair, 'localhost', local_dir)
    item, app = owner()
    item.context = local_context
    local_context.sni_callback = item._sni
    item.selected, item.served, item.expires = NODE, public_context, expires
    client = ssl.create_default_context(cadata=(public_root + local_root).decode())
    errors = []
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0)); listener.listen(2); listener.settimeout(5)
        def serve():
            try:
                for _ in range(2):
                    connection, _ = listener.accept()
                    with local_context.wrap_socket(connection, server_side=True) as stream:
                        stream.sendall(b'ok')
            except Exception as error:
                errors.append(error)
        worker = threading.Thread(target=serve); worker.start()
        for name in (NAME, 'localhost'):
            with socket.create_connection(listener.getsockname(), timeout=5) as connection:
                with client.wrap_socket(connection, server_hostname=name) as stream:
                    assert stream.recv(2) == b'ok'
                    assert stream.getpeercert()['subjectAltName'] == (('DNS', name),)
        worker.join(5)
        assert not worker.is_alive() and not errors


def test_guided_setup_shows_only_ready_exact_https_route():
    from amplifier_web.setup_page import render_consumer_setup_page
    text = render_consumer_setup_page('ABCD', tailscale={'status': 'ready', 'origin': 'https://' + NAME + ':8941'})
    assert 'Connect with Tailscale' in text and 'No certificate import is needed' in text
    assert 'The other computer’s connection has not been checked' in text
    assert 'Connect with Tailscale' not in render_consumer_setup_page('ABCD', tailscale={'status': 'unavailable'})
