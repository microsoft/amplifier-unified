import json
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from cryptography import x509

from amplifier_web import consumer_network, deployment, tls


def snapshot(root):
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


def test_new_consumer_host_has_real_local_https_and_stable_identity(tmp_path):
    result = consumer_network.prepare_consumer_network(tmp_path, port=9441)
    config = deployment.load_server_config(tmp_path)
    assert result["origin"] == "https://localhost:9441"
    assert config["bind"] == ["0.0.0.0", "::"]
    assert config["public_origins"] == [result["origin"], result["lanOrigin"]]
    assert config["tls"]["method"] == "ca"
    assert re.fullmatch(r"amplifier-[0-9a-f]{32}\.local", result["stableName"])
    certificate = x509.load_pem_x509_certificate((tmp_path / "config/tls/leaf.crt").read_bytes())
    assert "localhost" in certificate.extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    assert result["stableName"] in certificate.extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    assert result["trustInstalled"] is False
    assert result["discoveryEnabled"] is False
    assert deployment.DEFAULT_SERVER["tls"]["method"] == "none"
    ledger = json.loads((tmp_path / "config/linked-instances/v1.json").read_text())
    assert result["installationId"] == ledger["instanceId"]
    assert ledger["links"] == ledger["commands"] == {}


def test_windows_saved_port_observation_leaves_fresh_host_for_network_owner(tmp_path):
    from amplifier_web.windows_installation import saved_port
    assert saved_port(tmp_path) is None
    assert not deployment.config_path(tmp_path).exists()
    result = consumer_network.prepare_consumer_network(tmp_path, port=9441)
    assert result["origin"] == "https://localhost:9441"
    assert saved_port(tmp_path) == 9441


def test_existing_link_identity_is_reused_without_new_grants(tmp_path):
    from amplifier_web.linked_instances import LinkStore
    with LinkStore(tmp_path).transaction() as state:
        identity = state["instanceId"]
    result = consumer_network.prepare_consumer_network(tmp_path)
    assert result["installationId"] == identity


def test_lost_link_identity_is_not_reconstructed(tmp_path):
    consumer_network.prepare_consumer_network(tmp_path)
    (tmp_path / "config/linked-instances/v1.json").unlink()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="identity ledger is missing"):
        consumer_network.prepare_consumer_network(tmp_path)
    assert snapshot(tmp_path) == before


def test_replaced_link_identity_is_not_adopted(tmp_path):
    from amplifier_web.linked_instances import LinkStore
    consumer_network.prepare_consumer_network(tmp_path)
    with LinkStore(tmp_path).transaction() as state:
        state["instanceId"] = "a" * 32
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="identities differ"):
        consumer_network.prepare_consumer_network(tmp_path)
    assert snapshot(tmp_path) == before


def test_repeat_preserves_certificates_identity_and_settings_after_machine_rename(tmp_path, monkeypatch):
    first = consumer_network.prepare_consumer_network(tmp_path)
    config = deployment.load_server_config(tmp_path)
    config["debug"] = {"custom": "preserve"}
    deployment.save_server_config(tmp_path, config)
    before = snapshot(tmp_path)
    monkeypatch.setattr("socket.gethostname", lambda: "renamed-after-dhcp-change")
    assert consumer_network.prepare_consumer_network(tmp_path) == first
    assert snapshot(tmp_path) == before


def test_existing_manually_configured_host_is_untouched(tmp_path):
    deployment.load_server_config(tmp_path)
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="already has server configuration"):
        consumer_network.prepare_consumer_network(tmp_path)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("bind, origin", [("127.0.0.1", "http://127.0.0.1:18462"),
                                         ("::1", "http://[::1]:18462")])
def test_existing_posix_loopback_http_keeps_all_files_and_needs_no_ca(tmp_path, monkeypatch, bind, origin):
    monkeypatch.setattr(consumer_network, "os", SimpleNamespace(name="posix"))
    deployment.load_server_config(tmp_path, overrides={"port": 18462, "bind": [bind]})
    before = snapshot(tmp_path)
    for name in ("setup_local_ca", "ca_fingerprint", "tls_ready", "certificate_checks"):
        monkeypatch.setattr(tls, name, lambda *a, **k: pytest.fail("HTTP must not prepare or inspect TLS"))
    assert consumer_network.existing_network(tmp_path) == {
        "mode": "retained-loopback-http", "origin": origin}
    assert snapshot(tmp_path) == before
    assert not (tmp_path / "config/tls").exists()


def test_existing_localhost_http_uses_only_canonical_numeric_probe_targets(tmp_path, monkeypatch):
    from amplifier_web import update_readiness
    monkeypatch.setattr(consumer_network, "os", SimpleNamespace(name="posix"))
    deployment.load_server_config(tmp_path, overrides={"port": 18462, "bind": ["localhost"]})
    calls = []
    original = update_readiness.probe_targets
    def targets(manager):
        calls.append(manager)
        return original(manager)
    monkeypatch.setattr(update_readiness, "probe_targets", targets)
    before = snapshot(tmp_path)
    result = consumer_network.existing_network(tmp_path)
    assert result["origin"] in {"http://127.0.0.1:18462", "http://[::1]:18462"}
    assert len(calls) == 1 and calls[0].service.server_config["bind"] == ["localhost"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("fault", ["published-local", "published-remote", "wildcard-v4", "wildcard-v6",
                                   "remote", "named-remote", "cert-without-tls", "incomplete-tls", "windows"])
def test_http_preservation_refuses_other_network_modes_without_writes(tmp_path, monkeypatch, fault):
    import yaml
    monkeypatch.setattr(consumer_network, "os", SimpleNamespace(name="nt" if fault == "windows" else "posix"))
    config = deployment.load_server_config(tmp_path)
    if fault.startswith("published-"):
        config["public_origins"] = ["http://127.0.0.1:8941" if fault == "published-local" else "http://remote.example:8941"]
    elif fault in {"wildcard-v4", "wildcard-v6", "remote", "named-remote"}:
        config["bind"] = [{"wildcard-v4": "0.0.0.0", "wildcard-v6": "::",
                           "remote": "192.0.2.1", "named-remote": "remote.example"}[fault]]
    elif fault == "cert-without-tls":
        config["tls"]["cert"] = "config/tls/leaf.crt"
    elif fault == "incomplete-tls":
        config["tls"]["method"] = "ca"
    # Retain malformed existing configurations too; do not repair them for setup.
    deployment.config_path(tmp_path).write_text(yaml.safe_dump(config))
    before = snapshot(tmp_path)
    with pytest.raises(ValueError):
        consumer_network.existing_network(tmp_path)
    assert snapshot(tmp_path) == before
    assert not (tmp_path / "config/tls").exists()


def test_http_preservation_requires_existing_config_and_an_admitted_address(tmp_path, monkeypatch):
    from amplifier_web import update_readiness
    monkeypatch.setattr(consumer_network, "os", SimpleNamespace(name="posix"))
    with pytest.raises(ValueError, match="existing host"):
        consumer_network.existing_network(tmp_path)
    assert snapshot(tmp_path) == {}
    deployment.load_server_config(tmp_path)
    before = snapshot(tmp_path)
    monkeypatch.setattr(update_readiness, "probe_targets", lambda manager: ([], None))
    with pytest.raises(ValueError, match="settings were kept"):
        consumer_network.existing_network(tmp_path)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("bind, origin", [("127.0.0.1", "https://127.0.0.1:18462"),
                                         ("::1", "https://[::1]:18462")])
def test_script_local_https_adoption_keeps_normal_browser_address_and_all_files(tmp_path, bind, origin):
    config = deployment.load_server_config(tmp_path, overrides={"port": 18462, "bind": [bind]})
    tls.setup_local_ca(tmp_path, config)
    before = snapshot(tmp_path)
    assert deployment.load_server_config(tmp_path)["public_origins"] == []
    result = consumer_network.existing_network(tmp_path)
    assert result["origin"] == origin
    assert result["caFingerprint"] == tls.ca_fingerprint(tmp_path)
    assert snapshot(tmp_path) == before


def test_existing_named_https_origin_keeps_its_selection(tmp_path):
    config = deployment.load_server_config(tmp_path, overrides={"port": 18462})
    config["public_origins"] = ["https://owned.example:18462"]
    tls.setup_local_ca(tmp_path, config)
    before = snapshot(tmp_path)
    assert consumer_network.existing_network(tmp_path)["origin"] == "https://owned.example:18462"
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("fault", ["other-ca", "wrong-local-name", "external-certificate", "missing-leaf", "wildcard-bind"])
def test_local_origin_inference_refuses_unknown_or_mismatched_https_without_changes(tmp_path, fault):
    home = tmp_path / "host"
    config = deployment.load_server_config(home, overrides={"port": 18462})
    config = tls.setup_local_ca(home, config)
    if fault == "other-ca":
        other = tmp_path / "other"
        tls.setup_local_ca(other, deployment.load_server_config(other))
        (home / "config/tls/ca.crt").write_bytes((other / "config/tls/ca.crt").read_bytes())
    elif fault == "wrong-local-name":
        config["bind"] = ["127.0.0.2"]
        deployment.save_server_config(home, config)
    elif fault == "external-certificate":
        for name in ("leaf.crt", "leaf.key"):
            (home / name).write_bytes((home / "config/tls" / name).read_bytes())
        config["tls"] = {"method": "ca", "cert": "leaf.crt", "key": "leaf.key"}
        deployment.save_server_config(home, config)
    elif fault == "missing-leaf":
        (home / "config/tls/leaf.crt").unlink()
    else:
        # Preserve a malformed prior config too; do not invent a public origin.
        path = deployment.config_path(home)
        path.write_text(path.read_text().replace("127.0.0.1", "0.0.0.0"))
    before = snapshot(home)
    with pytest.raises(ValueError):
        consumer_network.existing_network(home)
    assert snapshot(home) == before


def test_changed_consumer_network_is_not_reset(tmp_path):
    consumer_network.prepare_consumer_network(tmp_path)
    config = deployment.load_server_config(tmp_path)
    config["public_origins"].append("https://custom.example:8941")
    deployment.save_server_config(tmp_path, config)
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="network settings changed"):
        consumer_network.prepare_consumer_network(tmp_path)
    assert snapshot(tmp_path) == before


def test_missing_ca_is_not_silently_rotated(tmp_path):
    consumer_network.prepare_consumer_network(tmp_path)
    (tmp_path / "config/tls/ca.crt").unlink()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="needs recovery"):
        consumer_network.prepare_consumer_network(tmp_path)
    assert snapshot(tmp_path) == before


def test_corrupt_identity_is_preserved(tmp_path):
    consumer_network.prepare_consumer_network(tmp_path)
    path = tmp_path / "config/consumer-network.json"
    value = json.loads(path.read_text())
    value["stableName"] = "another-machine.local"
    path.write_text(json.dumps(value))
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="identity is invalid"):
        consumer_network.prepare_consumer_network(tmp_path)
    assert snapshot(tmp_path) == before


def test_interrupted_initial_preparation_keeps_saved_identity(tmp_path, monkeypatch):
    setup = consumer_network.tls.setup_local_ca
    monkeypatch.setattr(consumer_network.tls, "setup_local_ca", lambda *a, **k: (_ for _ in ()).throw(OSError("interrupted")))
    with pytest.raises(OSError, match="interrupted"):
        consumer_network.prepare_consumer_network(tmp_path)
    identity = (tmp_path / "config/consumer-network.json").read_bytes()
    monkeypatch.setattr(consumer_network.tls, "setup_local_ca", setup)
    result = consumer_network.prepare_consumer_network(tmp_path)
    assert result["installationId"] == json.loads(identity)["installationId"]
    assert (tmp_path / "config/consumer-network.json").read_bytes() == identity


def test_concurrent_preparation_creates_one_identity_and_ca(tmp_path):
    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(lambda _: consumer_network.prepare_consumer_network(tmp_path), range(3)))
    assert results[0] == results[1] == results[2]


@pytest.mark.parametrize("port", [True, 0, 65536, "8941"])
def test_invalid_port_writes_nothing(tmp_path, port):
    with pytest.raises(ValueError, match="port"):
        consumer_network.prepare_consumer_network(tmp_path, port=port)
    assert not list(tmp_path.iterdir())
