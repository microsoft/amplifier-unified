import copy
import ipaddress
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from amplifier_web import consumer_connection as connection, consumer_network, deployment, tls


@pytest.fixture(scope="module")
def host(tmp_path_factory):
    home = tmp_path_factory.mktemp("connection-host")
    consumer_network.prepare_consumer_network(home)
    return home, connection.export_connection(home)


def test_offer_exports_only_public_bound_material(host):
    home, offer = host
    assert b"PRIVATE KEY" not in connection.encode(offer)
    root, leaf = connection.validate_connection(offer, expected_digest=connection.digest(offer))
    assert root != leaf
    constraints = root.extensions.get_extension_for_class(x509.NameConstraints)
    assert constraints.critical
    assert set(n.value for n in constraints.value.permitted_subtrees if isinstance(n, x509.DNSName)) == {
        "localhost", f"amplifier-{offer['installationId']}.local"}


def test_read_does_not_initialize_missing_host(tmp_path):
    with pytest.raises(ValueError):
        connection.export_connection(tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('capacity', [1024 * 1024, 2 * 1024 * 1024])
def test_connection_export_uses_the_identity_owners_platform_read_budget(host, monkeypatch, capacity):
    from amplifier_web import linked_instances
    home, offer = host
    read = consumer_network._read
    reads = []
    monkeypatch.setattr(linked_instances, 'state_limit', lambda: capacity)
    def bounded(root, relative, *, limit=8192):
        if relative == 'config/linked-instances/v1.json':
            # Windows rejects an oversized requested read bound even for a
            # small file. Use the same capacity as the ledger's own reader.
            assert limit == capacity
            reads.append(relative)
        return read(root, relative, limit=limit)
    monkeypatch.setattr(consumer_network, '_read', bounded)
    assert connection.export_connection(home) == offer
    assert reads == ['config/linked-instances/v1.json']


def test_native_inspection_requires_no_trust_and_confirmation_is_bound(host, tmp_path, monkeypatch, capsys):
    _, offer = host
    path = tmp_path / "connection.amplifier-connection"
    path.write_bytes(connection.encode(offer))
    monkeypatch.setattr(connection, "install_browser_trust", lambda *a, **k: pytest.fail("Inspection is not confirmation"))
    assert connection.main(["--offer-file", str(path)]) == 0
    import json
    result = json.loads(capsys.readouterr().out)
    assert result["trust"] == "not_requested"
    assert result["digest"] == connection.digest(offer)
    assert len(result["comparisonCode"].split("-")) == 6
    assert result["comparisonCode"] == connection.comparison_code(offer)
    changed = {**offer, "origin": offer["origin"].replace(":8941", ":8942")}
    assert connection.comparison_code(changed) != result["comparisonCode"]


def test_native_confirmation_of_a_changed_file_does_not_probe_or_import(host, tmp_path, monkeypatch, capsys):
    _, offer = host
    path = tmp_path / "connection.amplifier-connection"
    changed = {**offer, "origin": offer["origin"].replace(":8941", ":8942")}
    path.write_bytes(connection.encode(changed))
    monkeypatch.setattr(connection, "_probe", lambda *a: pytest.fail("Changed file must not reach network"))
    assert connection.main(["--offer-file", str(path), "--confirmed-digest", connection.digest(offer)]) == 1
    assert 'does not match the host' in capsys.readouterr().out


@pytest.fixture
async def download_host(aiohttp_client, tmp_path):
    from amplifier_web.server import create_app
    from test_service import Runtime
    consumer_network.prepare_consumer_network(tmp_path)
    app = await create_app(tmp_path, workspace=tmp_path, runtime=Runtime(), voice=False,
                           preload_providers=False, background_updates=False, background_work=False)
    client = await aiohttp_client(app)
    return tmp_path, app, client


async def test_public_guided_download_has_no_credentials_and_api_stays_authenticated(download_host):
    from html.parser import HTMLParser
    home, app, client = download_host
    offer = connection.export_connection(home)
    assert (await client.get("/api/consumer-connection")).status == 401
    assert (await client.get("/api/state")).status == 401
    page = await client.get("/setup")
    assert page.status == 200
    content = await page.text()
    assert connection.comparison_code(offer) in content
    assert "openssl" not in content and "Terminal" not in content
    class Download(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []
        def handle_starttag(self, tag, attrs):
            if tag == 'a':
                self.links.append(dict(attrs).get('href'))
    page_links = Download()
    page_links.feed(content)
    download = next(link for link in page_links.links if link != '/')
    # The same existing page link supports a native receiver with no cookie,
    # credential, or sign-in redirect. Reading the offer creates no principal.
    assert download == '/setup/connection'
    downloaded = await client.get(download, allow_redirects=False)
    assert downloaded.status == 200
    assert await downloaded.json() == offer
    assert set(offer) == {'schemaVersion', 'installationId', 'origin',
                          'rootCertificate', 'serverCertificate'}
    body = await downloaded.read()
    assert len(body) <= connection.LIMIT
    assert downloaded.content_length == len(body)
    assert b'PRIVATE KEY' not in body
    assert app['control_token'].encode() not in body
    assert app['session_secret'].encode() not in body
    assert not downloaded.cookies
    assert 'X-Amplifier-History-Scope' not in downloaded.headers
    assert downloaded.headers['Cache-Control'] == 'no-store'
    assert downloaded.headers['X-Content-Type-Options'] == 'nosniff'
    assert 'Access-Control-Allow-Origin' not in downloaded.headers
    assert 'Amplifier.amplifier-connection' in downloaded.headers['Content-Disposition']
    assert (await client.get('/api/consumer-connection')).status == 401
    response = await client.get("/api/consumer-connection", headers={"Authorization": "Bearer " + app["control_token"]})
    assert response.status == 200
    assert await response.json() == offer
    assert response.headers["Cache-Control"] == "no-store"
    assert "Amplifier.amplifier-connection" in response.headers["Content-Disposition"]
    assert b"PRIVATE KEY" not in await response.read()


async def test_public_offer_keeps_request_boundaries_and_is_get_only(download_host, monkeypatch):
    _, _, client = download_host
    monkeypatch.setattr(connection, 'export_connection', lambda *a: pytest.fail('Rejected request must not export'))
    for headers in ({'Sec-Fetch-Site': 'cross-site'}, {'Origin': 'https://other.example'},
                    {'Host': 'other.example'}):
        refused = await client.get('/setup/connection', headers=headers, allow_redirects=False)
        assert refused.status == 403
    for method in ('HEAD', 'POST', 'PUT', 'DELETE', 'OPTIONS'):
        refused = await client.request(method, '/setup/connection', allow_redirects=False)
        assert refused.status == 307 and refused.headers['Location'].startswith('/login')
    assert (await client.post('/api/actions', json={'action': 'session.create'})).status == 401


async def test_public_offer_does_not_create_a_missing_installation(aiohttp_client, tmp_path):
    from amplifier_web.server import create_app
    from test_service import Runtime
    app = await create_app(tmp_path, workspace=tmp_path, runtime=Runtime(), voice=False,
                           preload_providers=False, background_updates=False, background_work=False)
    client = await aiohttp_client(app)
    response = await client.get('/setup/connection', allow_redirects=False)
    assert response.status == 404
    assert await response.text() == 'Guided connection setup is unavailable for this installation.'
    assert response.headers['Cache-Control'] == 'no-store'
    assert not (tmp_path / 'config/consumer-network.json').exists()


@pytest.mark.parametrize('invalid', ['mismatched_identity', 'oversized_certificate', 'private_key'])
async def test_public_offer_refuses_invalid_or_unbounded_material_without_disclosure(download_host, invalid):
    import json
    home, _, client = download_host
    if invalid == 'mismatched_identity':
        path = home / 'config/consumer-network.json'
        value = json.loads(path.read_text())
        value.update(installationId='f' * 32, stableName='amplifier-' + 'f' * 32 + '.local')
        path.write_text(json.dumps(value))
    else:
        path = home / 'config/tls/ca.crt'
        content = (b'must-not-disclose-' * 1024 if invalid == 'oversized_certificate'
                   else (home / 'config/tls/ca.key').read_bytes())
        path.write_bytes(content)
    original = path.read_bytes()
    response = await client.get('/setup/connection', allow_redirects=False)
    if invalid == 'mismatched_identity':
        # The canonical ledger deliberately normalizes a refused transaction
        # to its existing finite error, without exporting either identity.
        assert response.status == 503
        assert await response.json() == {'error': 'The private link store is unavailable.',
                                        'accepted': False, 'code': 'link_store_unavailable'}
    else:
        assert response.status == 404
        assert await response.text() == 'Guided connection setup is unavailable for this installation.'
    assert response.headers['Cache-Control'] == 'no-store'
    assert path.read_bytes() == original


@pytest.mark.parametrize("change", [
    {"origin": "http://localhost:8941"}, {"origin": "https://elsewhere.local:8941"},
    {"origin": "https://localhost:8941/#secret"}, {"installationId": "b" * 32},
    {"schemaVersion": True}, {"password": "must-not-export"},
])
def test_confirmed_offer_does_not_authorize_changed_input(host, change):
    _, offer = host
    changed = {**offer, **change}
    with pytest.raises(ValueError):
        connection.validate_connection(changed, expected_digest=connection.digest(offer))


def test_foreign_root_is_not_authorized_by_matching_hostname(host, tmp_path):
    _, offer = host
    consumer_network.prepare_consumer_network(tmp_path)
    other = connection.export_connection(tmp_path)
    changed = {**offer, "rootCertificate": other["rootCertificate"],
               "serverCertificate": other["serverCertificate"]}
    with pytest.raises(ValueError, match="certificate"):
        connection.validate_connection(changed, expected_digest=connection.digest(changed))


def test_unconstrained_legacy_root_cannot_be_offered_for_guided_trust(tmp_path, host):
    _, offer = host
    config = deployment.load_server_config(tmp_path)
    config["public_origins"] = [offer["origin"]]
    tls.setup_local_ca(tmp_path, config)
    changed = {**offer, "rootCertificate": (tmp_path / "config/tls/ca.crt").read_text(),
               "serverCertificate": (tmp_path / "config/tls/leaf.crt").read_text()}
    with pytest.raises(ValueError, match="certificate"):
        connection.validate_connection(changed, expected_digest=connection.digest(changed))


def test_normal_leaf_renewal_preserves_consumer_root_and_name_constraints(tmp_path):
    consumer_network.prepare_consumer_network(tmp_path)
    original = connection.export_connection(tmp_path)
    tls.setup_local_ca(tmp_path, deployment.load_server_config(tmp_path), force=True)
    renewed = connection.export_connection(tmp_path)
    assert renewed["rootCertificate"] == original["rootCertificate"]
    assert renewed["serverCertificate"] != original["serverCertificate"]
    assert renewed["origin"] == original["origin"]


@pytest.mark.parametrize("change", [
    "unconstrained", "noncritical_names", "foreign_dns", "ip_subnet",
    "foreign_ip", "intermediate_ca", "noncritical_ca",
])
def test_macos_rejects_broader_root_authority_before_probe_or_trust(host, monkeypatch, change):
    home, offer = host
    root = x509.load_pem_x509_certificate(offer["rootCertificate"].encode())
    key = serialization.load_pem_private_key((home / "config/tls/ca.key").read_bytes(), password=None)
    builder = (x509.CertificateBuilder().subject_name(root.subject).issuer_name(root.issuer)
               .public_key(root.public_key()).serial_number(root.serial_number)
               .not_valid_before(root.not_valid_before_utc).not_valid_after(root.not_valid_after_utc))
    for extension in root.extensions:
        value, critical = extension.value, extension.critical
        if isinstance(value, x509.NameConstraints):
            if change == "unconstrained":
                continue
            if change == "noncritical_names":
                critical = False
            extra = {
                "foreign_dns": x509.DNSName("unrelated.example"),
                "ip_subnet": x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")),
                "foreign_ip": x509.IPAddress(ipaddress.ip_network("192.0.2.1/32")),
            }.get(change)
            if extra is not None:
                value = x509.NameConstraints([*value.permitted_subtrees, extra], value.excluded_subtrees)
        elif isinstance(value, x509.BasicConstraints):
            if change == "intermediate_ca":
                value = x509.BasicConstraints(ca=True, path_length=1)
            elif change == "noncritical_ca":
                critical = False
        builder = builder.add_extension(value, critical)
    changed_root = builder.sign(key, hashes.SHA256())
    # Both signatures and the independently confirmed offer digest are valid;
    # the rejection must come from the broader certificate authority itself.
    changed_root.verify_directly_issued_by(changed_root)
    x509.load_pem_x509_certificate(offer["serverCertificate"].encode()).verify_directly_issued_by(changed_root)
    changed = {**offer, "rootCertificate": changed_root.public_bytes(serialization.Encoding.PEM).decode()}
    monkeypatch.setattr(connection.sys, "platform", "darwin")
    monkeypatch.setattr(connection, "_probe", lambda *a: pytest.fail("Do not contact an unapproved authority"))
    monkeypatch.setattr(connection.subprocess, "run", lambda *a, **k: pytest.fail("Do not change OS trust"))
    with pytest.raises(ValueError, match="certificate"):
        connection.install_browser_trust(changed, expected_digest=connection.digest(changed))


@pytest.mark.parametrize("verify_status, expected_trust", [(0, "added"), (1, "not_verified")])
def test_macos_setup_limits_trust_and_checks_os_result(host, monkeypatch, verify_status, expected_trust):
    _, offer = host
    calls = []
    monkeypatch.setattr(connection.sys, "platform", "darwin")
    monkeypatch.setattr(connection, "_probe", lambda value: calls.append("probe"))

    def run(argv, **kwargs):
        calls.append(argv)
        assert Path(argv[-1] if argv[1] == "add-trusted-cert" else argv[3]).is_file()
        return SimpleNamespace(returncode=0 if argv[1] == "add-trusted-cert" else verify_status)

    monkeypatch.setattr(connection.subprocess, "run", run)
    result = connection.install_browser_trust(offer, expected_digest=connection.digest(offer))
    assert calls[0] == "probe"
    assert calls[1][0:2] == ["/usr/bin/security", "add-trusted-cert"]
    assert calls[1][2:-1] == ["-r", "trustRoot", "-p", "ssl", "-k",
                             str(Path.home() / "Library/Keychains/login.keychain-db")]
    # No hostname PolicyString on the trust anchor: Chromium skips that shape.
    # The OS result must still validate the actual leaf for this exact hostname.
    assert calls[2][1:3] == ["verify-cert", "-c"]
    assert calls[2][4:] == ["-p", "ssl", "-s", connection.urlsplit(offer["origin"]).hostname]
    assert result["trust"] == expected_trust and result["browserVerified"] is False
    assert not Path(calls[1][-1]).exists()


def test_failed_reachability_changes_no_os_trust(host, monkeypatch):
    _, offer = host
    monkeypatch.setattr(connection.sys, "platform", "darwin")
    monkeypatch.setattr(connection, "_probe", lambda value: (_ for _ in ()).throw(OSError("offline")))
    monkeypatch.setattr(connection.subprocess, "run", lambda *a, **k: pytest.fail("No OS change before probe"))
    with pytest.raises(OSError, match="offline"):
        connection.install_browser_trust(offer, expected_digest=connection.digest(offer))


@pytest.mark.parametrize('failure,message', [
    (connection.socket.gaierror(8, 'nodename nor servname provided'), 'could not reach'),
    (ConnectionRefusedError('refused'), 'could not reach'),
    (connection.ssl.SSLError('certificate verify failed'), 'does not match the host'),
])
def test_native_network_failure_gives_recovery_without_changing_trust(host, monkeypatch, failure, message):
    _, offer = host
    monkeypatch.setattr(connection.sys, 'platform', 'darwin')
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(connection.socket, 'create_connection', fail)
    monkeypatch.setattr(connection.subprocess, 'run', lambda *a, **k: pytest.fail('Unreachable host must not change trust'))
    with pytest.raises(RuntimeError, match=message):
        connection.install_browser_trust(offer, expected_digest=connection.digest(offer))


@pytest.mark.parametrize("outcome", ["added", "present", "declined", "blocked"])
def test_windows_setup_preserves_operating_system_decision(host, monkeypatch, outcome):
    from amplifier_web import windows_trust
    _, offer = host
    monkeypatch.setattr(connection.sys, "platform", "win32")
    monkeypatch.setattr(connection, "_probe", lambda value: None)
    monkeypatch.setattr(windows_trust, "user_roots_disabled", lambda: False)
    monkeypatch.setattr(windows_trust, "add_root", lambda der: outcome)
    result = connection.install_browser_trust(offer, expected_digest=connection.digest(offer))
    assert result["trust"] == outcome
    assert result["browserVerified"] is False


def test_verified_connection_survives_a_route_change(host, monkeypatch):
    import socket
    import threading
    home, offer = host
    context = tls.ssl_context(home, deployment.load_server_config(home))
    connect = socket.create_connection
    errors = []
    for address in ("127.0.0.1", "127.0.0.2"):
        with socket.socket() as listener:
            listener.bind((address, 0))
            listener.listen(1)
            listener.settimeout(10)
            route = listener.getsockname()

            def serve():
                try:
                    with listener.accept()[0] as raw:
                        with context.wrap_socket(raw, server_side=True):
                            pass
                except BaseException as exc:
                    errors.append(exc)

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            monkeypatch.setattr(connection.socket, "create_connection", lambda endpoint, **kw: connect(route, **kw))
            connection._probe(copy.deepcopy(offer))
            thread.join(10)
            assert not thread.is_alive()
    assert not errors
