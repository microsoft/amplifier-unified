"""Local Setup consent requires owned, constrained material and installed health."""
from copy import deepcopy
import ast
from datetime import UTC, datetime, timedelta
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from amplifier_web import consumer_installation as installation
from amplifier_web import consumer_network as network, consumer_setup as entry
from amplifier_web import consumer_setup_discovery as discovery, consumer_setup_operations as operations
from amplifier_web import deployment, tls
from test_consumer_installation import delivery, install  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX local Setup trust; Windows has its own owner")


def snapshot(root):
    return {str(path.relative_to(root)): (path.stat().st_mode, path.read_bytes())
            for path in root.rglob("*") if path.is_file()}


def fingerprint(path):
    cert = x509.load_pem_x509_certificate(path.read_bytes())
    return ":".join(f"{byte:02X}" for byte in cert.fingerprint(hashes.SHA256()))


def material_request(home):
    identity = json.loads((home / "config/consumer-network.json").read_bytes())
    return {"origin": f"https://localhost:{identity['port']}",
            "caFingerprint": fingerprint(home / "config/tls/ca.crt"),
            "leafFingerprint": fingerprint(home / "config/tls/leaf.crt")}


def check_material(home, request=None):
    request = request or material_request(home)
    return network.local_browser_material(home, request["origin"], request["caFingerprint"], request["leafFingerprint"])


@pytest.fixture(scope="module")
def network_template(tmp_path_factory):
    home = tmp_path_factory.mktemp("consumer-local-trust")
    network.prepare_consumer_network(home, port=18461)
    return home


@pytest.fixture
def home(tmp_path, network_template):
    return Path(shutil.copytree(network_template, tmp_path / "home"))


def test_legacy_local_ca_is_accepted_without_replacing_its_identity(tmp_path, monkeypatch):
    with monkeypatch.context() as initial:
        initial.setattr(tls, "LOCAL_CA_NAME", "Amplifier Unified Local CA")
        network.prepare_consumer_network(tmp_path, port=18461)
    ca = (tmp_path / "config/tls/ca.crt").read_bytes()
    ca_fingerprint = fingerprint(tmp_path / "config/tls/ca.crt")
    config = deployment.load_server_config(tmp_path, create=False)
    for force in (False, True):
        tls.setup_local_ca(tmp_path, config, force=force)
        assert (tmp_path / "config/tls/ca.crt").read_bytes() == ca
        assert fingerprint(tmp_path / "config/tls/ca.crt") == ca_fingerprint
        before = snapshot(tmp_path)
        result, _ = check_material(tmp_path)
        assert result["caFingerprint"] == ca_fingerprint and result["trust"] == "not_requested"
        assert snapshot(tmp_path) == before


@pytest.fixture
def selected(home, tmp_path, monkeypatch):
    root = tmp_path / "installed"
    root.mkdir(mode=0o700)
    record = {"root": str(root), "home": str(home), "launcher": str(root / "bin/amplifier-unified")}
    monkeypatch.setattr(installation, "installation_home", lambda path: home)
    monkeypatch.setattr(installation, "record", lambda path: deepcopy(record))
    request = {"schemaVersion": 1, "action": "local-browser-trust", "root": str(root),
               "home": str(home), **material_request(home)}
    observed = {"schemaVersion": 1, "ok": True, **record,
                "service": {"registered": True, "ready": True, "health": {"ok": True}},
                "network": {"origin": request["origin"], "caFingerprint": request["caFingerprint"]}}
    calls = []

    async def observe(launcher):
        calls.append(launcher)
        return deepcopy(observed)

    monkeypatch.setattr(entry, "_observe", observe)
    for name in ("_start", "observe_installed", "install"):
        monkeypatch.setattr(entry, name, lambda *a, **k: pytest.fail("Preview must not start or enter a foreign prefix"))
    return request, observed, record, calls


@pytest.mark.parametrize("stable", [False, True])
async def test_exact_local_preview_is_read_only_and_uses_installed_observation(home, selected, stable):
    request, _, record, calls = selected
    identity = json.loads((home / "config/consumer-network.json").read_bytes())
    if stable:
        request["origin"] = f"https://{identity['stableName']}:{identity['port']}"
    before = snapshot(home)
    result = await operations.request(request)
    assert result == {**request, "ok": True, "installationId": identity["installationId"],
                      "stableName": identity["stableName"], "port": identity["port"], "trust": "not_requested"}
    assert calls == [record["launcher"]]
    assert snapshot(home) == before
    assert "PRIVATE KEY" not in json.dumps(result)


async def test_real_installed_binding_and_launcher_are_verified_before_health(tmp_path, delivery, monkeypatch):
    root, installed = await install(tmp_path, delivery)
    home = Path(installed["home"])
    request = {"schemaVersion": 1, "action": "local-browser-trust", "root": str(root),
               "home": str(home), **material_request(home)}
    calls = []

    async def observe(launcher):
        calls.append(launcher)
        return {"schemaVersion": 1, "ok": True, "root": str(root), "home": str(home),
                "launcher": launcher, "service": {"registered": True, "ready": True, "health": {"ok": True}},
                "network": installed["network"]}

    monkeypatch.setattr(entry, "_observe", observe)
    before = snapshot(root)
    assert (await operations.request(request))["ok"] is True
    assert calls == [installed["launcher"]] and snapshot(root) == before
    (Path(installed["launcher"])).write_text("#!/bin/sh\nexit 0\n")
    assert (await operations.request(request))["ok"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("field,value", [
    ("schemaVersion", True), ("schemaVersion", 2), ("extra", "unexpected"),
    ("root", "relative"), ("root", None), ("home", "/another/home"),
    ("origin", "http://localhost:18461"), ("origin", "https://localhost:18462"),
    ("origin", "https://remote.example:18461"), ("origin", "https://localhost:18461/"),
    ("origin", "https://user@localhost:18461"), ("origin", None),
    ("caFingerprint", "ab" * 32), ("leafFingerprint", ":".join(["00"] * 32)),
])
async def test_malformed_or_foreign_request_has_structured_refusal_without_health(home, selected, field, value):
    request, _, _, calls = selected
    before = snapshot(home)
    result = await operations.request({**request, field: value})
    assert result["action"] == "local-browser-trust" and result["ok"] is False
    assert result["trust"] == "not_requested" and result["message"]
    assert calls == [] and snapshot(home) == before


@pytest.mark.parametrize("fault", ["stopped", "unregistered", "unauthenticated", "other-root", "other-home",
                                   "other-launcher", "other-origin", "other-ca", "unknown", "bad-network", "bad-health"])
async def test_unready_or_different_installed_observation_refuses_without_changes(home, selected, fault):
    request, observed, _, calls = selected
    if fault == "stopped":
        observed["service"]["ready"] = False
    elif fault == "unregistered":
        observed["service"]["registered"] = None
    elif fault == "unauthenticated":
        observed["service"]["health"]["ok"] = False
    elif fault in {"other-root", "other-home", "other-launcher"}:
        observed[fault.removeprefix("other-")] = "/another/installation"
    elif fault == "other-origin":
        observed["network"]["origin"] = "https://another.example:18461"
    elif fault == "other-ca":
        observed["network"]["caFingerprint"] = ":".join(["00"] * 32)
    elif fault == "bad-network":
        observed["network"] = None
    elif fault == "bad-health":
        observed["service"]["health"] = []
    else:
        observed["ok"] = False
    before = snapshot(home)
    assert (await operations.request(request))["ok"] is False
    assert len(calls) == 1 and snapshot(home) == before


@pytest.mark.parametrize("fault", ["record", "port", "ledger", "server", "ca", "leaf", "ca-key", "leaf-key"])
async def test_changes_during_authenticated_observation_never_grant_trust(home, selected, monkeypatch, fault):
    request, observed, record, _ = selected

    async def observe(launcher):
        if fault == "record":
            record["changed"] = True
        else:
            names = {"port": "consumer-network.json", "ledger": "linked-instances/v1.json", "server": "server.yaml",
                     "ca": "tls/ca.crt", "leaf": "tls/leaf.crt", "ca-key": "tls/ca.key", "leaf-key": "tls/leaf.key"}
            path = home / "config" / names[fault]
            # A byte-only change that leaves PEM valid must still invalidate the witness.
            path.write_bytes(path.read_bytes() + b"\n")
        return observed

    monkeypatch.setattr(entry, "_observe", observe)
    result = await operations.request(request)
    assert result["ok"] is False and result["trust"] == "not_requested"


@pytest.mark.parametrize("fault", ["missing", "redirect", "hardlink", "writable", "identity", "ledger", "port", "config"])
def test_unowned_missing_or_mismatched_material_is_not_repaired(home, tmp_path, fault):
    request = material_request(home)
    path = home / "config/tls/ca.crt"
    if fault == "missing":
        path.unlink()
    elif fault == "redirect":
        original = tmp_path / "ca.crt"
        path.rename(original)
        path.symlink_to(original)
    elif fault == "hardlink":
        os.link(path, tmp_path / "alias.crt")
    elif fault == "writable":
        path.chmod(0o666)
    elif fault in {"identity", "port"}:
        path = home / "config/consumer-network.json"
        value = json.loads(path.read_bytes())
        value["stableName" if fault == "identity" else "port"] = "foreign.local" if fault == "identity" else 18462
        path.write_text(json.dumps(value))
    elif fault == "ledger":
        path = home / "config/linked-instances/v1.json"
        value = json.loads(path.read_bytes())
        value["instanceId"] = "0" * 32
        path.write_text(json.dumps(value))
    else:
        value = deployment.load_server_config(home, create=False)
        # Extra origins are allowed; losing a required local one is not.
        value["public_origins"][0] = "https://foreign.example:18461"
        deployment.save_server_config(home, value)
    before = snapshot(home)
    with pytest.raises((ValueError, OSError)):
        check_material(home, request)
    assert snapshot(home) == before


def rewrite_certificate(home, which, *, extensions=None, before=None, after=None, subject=None, wrong_key=False):
    path = home / "config/tls" / f"{which}.crt"
    original = x509.load_pem_x509_certificate(path.read_bytes())
    signer = serialization.load_pem_private_key((home / "config/tls" / ("leaf.key" if wrong_key else "ca.key")).read_bytes(), None)
    builder = (x509.CertificateBuilder().subject_name(subject or original.subject).issuer_name(original.issuer)
               .public_key(original.public_key()).serial_number(original.serial_number)
               .not_valid_before(before or original.not_valid_before_utc)
               .not_valid_after(after or original.not_valid_after_utc))
    for extension in original.extensions:
        replacement = (extensions or {}).get(extension.oid, (extension.value, extension.critical))
        if replacement is not None:
            builder = builder.add_extension(*replacement)
    path.write_bytes(builder.sign(signer, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))


@pytest.mark.parametrize("fault", ["missing", "noncritical", "broad-dns", "broad-ip", "extra-dns", "other-stable",
                                   "excluded", "duplicate", "path-length", "not-ca", "usage", "subject",
                                   "legacy-subject-current-issuer", "extra-subject", "expired", "future", "signature"])
def test_root_constraints_and_identity_reject_other_trust_authority(home, fault):
    ca = x509.load_pem_x509_certificate((home / "config/tls/ca.crt").read_bytes())
    constraints = ca.extensions.get_extension_for_class(x509.NameConstraints)
    names = list(constraints.value.permitted_subtrees)
    oid = x509.ExtensionOID.NAME_CONSTRAINTS
    changes, arguments = {}, {}
    if fault == "missing":
        changes[oid] = None
    elif fault == "noncritical":
        changes[oid] = (constraints.value, False)
    elif fault == "excluded":
        changes[oid] = (x509.NameConstraints(names, [x509.DNSName("excluded.local")]), True)
    elif fault in {"broad-dns", "other-stable", "extra-dns", "broad-ip", "duplicate"}:
        if fault in {"broad-dns", "other-stable"}:
            names = [x509.DNSName(".local" if fault == "broad-dns" else "another.local")
                     if isinstance(name, x509.DNSName) and name.value != "localhost" else name for name in names]
        elif fault == "broad-ip":
            names = [x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")) if isinstance(name, x509.IPAddress)
                     and name.value.version == 4 else name for name in names]
        else:
            names.append(x509.DNSName("extra.example" if fault == "extra-dns" else "localhost"))
        changes[oid] = (x509.NameConstraints(names, None), True)
    elif fault in {"path-length", "not-ca"}:
        changes[x509.ExtensionOID.BASIC_CONSTRAINTS] = (x509.BasicConstraints(fault != "not-ca", 1 if fault == "path-length" else None), True)
    elif fault == "usage":
        changes[x509.ExtensionOID.KEY_USAGE] = (x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
    elif fault == "subject":
        arguments["subject"] = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Another local CA")])
    elif fault == "legacy-subject-current-issuer":
        arguments["subject"] = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Amplifier Unified Local CA")])
    elif fault == "extra-subject":
        arguments["subject"] = x509.Name([*ca.subject, x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Amplifier")])
    elif fault == "expired":
        arguments["after"] = datetime.now(UTC) - timedelta(seconds=1)
    elif fault == "future":
        arguments["before"] = datetime.now(UTC) + timedelta(days=1)
    else:
        arguments["wrong_key"] = True
    rewrite_certificate(home, "ca", extensions=changes, **arguments)
    before = snapshot(home)
    with pytest.raises(ValueError):
        check_material(home)
    assert snapshot(home) == before


@pytest.mark.parametrize("fault", ["wrong-names", "ca-leaf", "client-only", "expired", "future", "signature", "leaf-key", "ca-key", "malformed", "chain"])
def test_leaf_chain_dates_keys_and_names_must_be_ready(home, fault):
    changes, arguments = {}, {}
    if fault == "wrong-names":
        changes[x509.ExtensionOID.SUBJECT_ALTERNATIVE_NAME] = (x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
    elif fault == "ca-leaf":
        changes[x509.ExtensionOID.BASIC_CONSTRAINTS] = (x509.BasicConstraints(True, 0), True)
    elif fault == "client-only":
        changes[x509.ExtensionOID.EXTENDED_KEY_USAGE] = (x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), False)
    elif fault == "expired":
        arguments["after"] = datetime.now(UTC) - timedelta(seconds=1)
    elif fault == "future":
        arguments["before"] = datetime.now(UTC) + timedelta(days=1)
    elif fault == "signature":
        arguments["wrong_key"] = True
    if changes or arguments:
        rewrite_certificate(home, "leaf", extensions=changes, **arguments)
    request = material_request(home)
    if fault in {"leaf-key", "ca-key"}:
        source, target = ("ca.key", "leaf.key") if fault == "leaf-key" else ("leaf.key", "ca.key")
        (home / "config/tls" / target).write_bytes((home / "config/tls" / source).read_bytes())
    elif fault == "malformed":
        (home / "config/tls/leaf.crt").write_bytes(b"invalid certificate")
    elif fault == "chain":
        path = home / "config/tls/ca.crt"
        path.write_bytes(path.read_bytes() * 2)
    before = snapshot(home)
    with pytest.raises((ValueError, OSError)):
        check_material(home, request)
    assert snapshot(home) == before


def test_changed_owned_read_fails_without_repair(home, monkeypatch):
    original = discovery._read
    reads = 0

    def read(path):
        nonlocal reads
        raw = original(path)
        if path.name == "server.yaml":
            reads += 1
            if reads == 2:
                return raw + b"\n"
        return raw

    monkeypatch.setattr(discovery, "_read", read)
    before = snapshot(home)
    with pytest.raises(ValueError, match="changed"):
        check_material(home)
    assert snapshot(home) == before


def test_actual_cli_distinguishes_recognized_refusal_from_missing_action(tmp_path, capsys):
    request = {"schemaVersion": 1, "action": "local-browser-trust", "root": str(tmp_path / "missing"),
               "home": str(tmp_path / "missing/app"), "origin": "https://localhost:8941",
               "caFingerprint": ":".join(["00"] * 32), "leafFingerprint": ":".join(["00"] * 32)}
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    assert entry.main(["--request", str(path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["action"] == request["action"] and result["trust"] == "not_requested" and result["ok"] is False
    assert not (tmp_path / "missing").exists()
    path.write_text(json.dumps({**request, "action": "unknown-local-browser-trust"}))
    assert entry.main(["--request", str(path)]) == 1
    assert "action" not in json.loads(capsys.readouterr().out)


def test_actual_cli_positive_wire_is_bound_to_installed_owner(home, selected, tmp_path, capsys):
    request, _, _, _ = selected
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    assert entry.main(["--request", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True and result["action"] == request["action"]
    assert all(result[key] == request[key] for key in request)
    assert result["trust"] == "not_requested"


@pytest.fixture
def payload_boundary():
    # This fixture is an executable script; load just its side-effect-free
    # boundary function, without running its platform isolation or worker.
    path = Path(__file__).parent / "fixtures/consumer_first_chat.py"
    tree = ast.parse(path.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "local_browser_boundary")
    scope = {"os": os, "subprocess": subprocess, "sys": sys, "json": json}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), scope)
    return scope


@pytest.mark.parametrize("fault", [None, "unknown-action", "missing-module", "success-exit", "created-home", "payload-change", "timeout"])
def test_payload_boundary_requires_actual_action_refusal_and_unchanged_payload(tmp_path, monkeypatch, payload_boundary, fault):
    calls = []
    response = {"schemaVersion": 1, "action": "local-browser-trust", "ok": False,
                "trust": "not_requested", "message": "No installed connection here."}

    def run(command, **options):
        assert command[:6] == [sys.executable, "-B", "-I", "-m", "amplifier_web.consumer_setup", "--request"]
        path = Path(command[-1])
        assert path.stat().st_mode & 0o777 == 0o600
        request = json.loads(path.read_bytes())
        assert request["action"] == "local-browser-trust" and request["root"] == str(tmp_path / "local-trust-absent")
        assert options == {"capture_output": True, "timeout": 45}
        calls.append("invoke")
        if fault == "timeout":
            raise subprocess.TimeoutExpired(command, 45)
        if fault == "created-home":
            Path(request["home"]).mkdir(parents=True)
        if fault == "unknown-action":
            response.pop("action")
        return SimpleNamespace(returncode=0 if fault == "success-exit" else 1,
                               stdout=b"" if fault == "missing-module" else json.dumps(response).encode())

    def validate(payload, *, expected_sha256):
        assert payload == tmp_path / "payload" and expected_sha256 == "a" * 64
        calls.append("validate")
        if fault == "payload-change":
            raise ValueError("Payload changed")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("amplifier_web.consumer_bundles.validate_bundle", validate)
    if fault:
        with pytest.raises((RuntimeError, ValueError, subprocess.TimeoutExpired)):
            payload_boundary["local_browser_boundary"](tmp_path / "payload", "a" * 64, tmp_path)
    else:
        payload_boundary["local_browser_boundary"](tmp_path / "payload", "a" * 64, tmp_path)
        assert calls == ["invoke", "validate"]
    result = json.loads((tmp_path / "local-browser-trust-result.json").read_bytes())
    assert result["ok"] is (fault is None)
    if fault is None:
        assert result["payloadUnchanged"] and result["installationAbsent"]
    assert not (tmp_path / "local-trust-request.json").exists()


def test_payload_boundary_does_not_delete_a_request_it_did_not_create(tmp_path, payload_boundary):
    path = tmp_path / "local-trust-request.json"
    path.write_bytes(b"existing owner")
    with pytest.raises(FileExistsError):
        payload_boundary["local_browser_boundary"](tmp_path / "payload", "a" * 64, tmp_path)
    assert path.read_bytes() == b"existing owner"
