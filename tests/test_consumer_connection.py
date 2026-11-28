import copy
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509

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


def test_macos_setup_limits_trust_and_checks_os_result(host, monkeypatch):
    _, offer = host
    calls = []
    monkeypatch.setattr(connection.sys, "platform", "darwin")
    monkeypatch.setattr(connection, "_probe", lambda value: calls.append("probe"))

    def run(argv, **kwargs):
        calls.append(argv)
        assert Path(argv[-1] if argv[1] == "add-trusted-cert" else argv[3]).is_file()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(connection.subprocess, "run", run)
    result = connection.install_browser_trust(offer, expected_digest=connection.digest(offer))
    assert calls[0] == "probe"
    assert calls[1][0:2] == ["/usr/bin/security", "add-trusted-cert"]
    assert calls[1][calls[1].index("-s") + 1] in offer["origin"]
    assert "System.keychain" not in " ".join(calls[1])
    assert calls[2][1] == "verify-cert"
    assert result["trust"] == "added" and result["browserVerified"] is False
    assert not Path(calls[1][-1]).exists()


def test_failed_reachability_changes_no_os_trust(host, monkeypatch):
    _, offer = host
    monkeypatch.setattr(connection.sys, "platform", "darwin")
    monkeypatch.setattr(connection, "_probe", lambda value: (_ for _ in ()).throw(OSError("offline")))
    monkeypatch.setattr(connection.subprocess, "run", lambda *a, **k: pytest.fail("No OS change before probe"))
    with pytest.raises(OSError, match="offline"):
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
