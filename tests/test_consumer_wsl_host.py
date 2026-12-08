"""A WSL trial must reject an unbound installer before starting guest effects."""
from contextlib import nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("consumer_wsl_host", Path(__file__).parent / "fixtures/consumer_wsl_host.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


@pytest.mark.parametrize("autocrlf", ["true", "false"])
def test_public_script_uses_requested_commit_not_windows_checkout(tmp_path, autocrlf):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*arguments):
        return subprocess.run(["git", "-C", str(repository), *arguments],
                              capture_output=True, check=True).stdout.decode().strip()

    git("init")
    git("config", "core.autocrlf", autocrlf)
    script = repository / "scripts/install.sh"
    script.parent.mkdir()
    original = b'#!/bin/bash\ncase "$1" in\n  --help) echo original;;\nesac\n'
    script.write_bytes(original)
    git("add", "scripts/install.sh")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Exact legacy source")
    revision = git("rev-parse", "HEAD")
    script.write_bytes(original.replace(b"original", b"newer"))
    git("add", "scripts/install.sh")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Different current source")
    script.unlink()
    git("checkout", "--", "scripts/install.sh")
    if autocrlf == "true":
        assert b"\r\n" in script.read_bytes()
    output = tmp_path / "evidence"
    output.mkdir()

    selected, proof = fixture.committed_script(repository, revision, output)

    assert selected.read_bytes() == original
    assert proof["revision"] == revision
    assert proof["blob"] == git("rev-parse", revision + ":scripts/install.sh")
    assert proof["sha256"] == hashlib.sha256(original).hexdigest()
    assert proof["fetchedExactRevision"] is False
    assert (output / "legacy-script/source.json").is_file()
    assert b"newer" in script.read_bytes()  # Selection never changes the checkout.


def test_unavailable_script_revision_fetches_only_that_object_and_never_substitutes(tmp_path, monkeypatch):
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "-C", str(repository), "init"], check=True, capture_output=True)
    revision = "a" * 40
    calls = []
    real_run = subprocess.run

    def run(arguments, **kwargs):
        calls.append(arguments)
        if "fetch" in arguments:
            raise subprocess.CalledProcessError(128, arguments, stderr=b"Exact source unavailable")
        return real_run(arguments, **kwargs)

    monkeypatch.setattr(fixture.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        fixture.committed_script(repository, revision, tmp_path)
    assert calls[-1] == ["git", "-C", str(repository), "fetch", "--no-tags", "--depth=1",
                         "https://github.com/microsoft/amplifier-unified.git", revision]
    assert len(calls) == 2
    assert not (tmp_path / "legacy-script").exists()


def test_script_selection_requires_an_exact_revision_before_any_effect(tmp_path, monkeypatch):
    monkeypatch.setattr(fixture.subprocess, "run", lambda *args, **kwargs: pytest.fail("No Git operation"))
    with pytest.raises(ValueError, match="exact public script revision"):
        fixture.committed_script(tmp_path, "main", tmp_path)
    assert not (tmp_path / "legacy-script").exists()


@pytest.mark.parametrize("fault", ["platform", "path", "bytes"])
def test_wrong_selected_installer_never_runs_in_distro(tmp_path, fault):
    setup = tmp_path / "linux-setup"
    setup.mkdir()
    (setup / "host.run").write_bytes(b"selected installer")
    receipt = {"kind": "linux-user-installer", "target": "linux-x86_64", "installer": "host.run",
               "sha256": hashlib.sha256(b"selected installer").hexdigest()}
    if fault == "platform":
        receipt["target"] = "linux-aarch64"
    elif fault == "path":
        receipt["installer"] = "../host.run"
    else:
        (setup / "host.run").write_bytes(b"changed installer")
    (setup / "linux-installer.json").write_text(json.dumps(receipt))
    def forbidden(*args, **kwargs):
        pytest.fail("No guest operation is allowed before validating the selected installer")
    with pytest.raises(ValueError):
        fixture.qualify(artifact=tmp_path, output=tmp_path, distro="task", command=forbidden,
                        linux=forbidden, python=forbidden, decoded=forbidden)


@pytest.mark.parametrize("fault", ["uploaded-connection", "missing-baseline-revision"])
def test_api_proof_inputs_are_checked_before_guest_effects(tmp_path, fault):
    artifact = tmp_path / "artifact"
    setup = artifact / "linux-setup"
    setup.mkdir(parents=True)
    installer = setup / "host.run"
    installer.write_bytes(b"exact installer")
    (setup / "linux-installer.json").write_text(json.dumps({"kind": "linux-user-installer",
        "target": "linux-x86_64", "installer": installer.name,
        "sha256": hashlib.sha256(installer.read_bytes()).hexdigest()}))
    output = tmp_path / "uploaded-evidence"
    output.mkdir()
    connection = (output if fault == "uploaded-connection" else tmp_path) / "private-connection.json"
    connection.write_text("Never copy this test marker into command arguments or evidence")
    def forbidden(*args, **kwargs):
        pytest.fail("No guest effect before private connection and exact baseline validation")
    with pytest.raises(ValueError, match="outside uploaded|exact revision"):
        fixture.qualify(artifact=artifact, output=output, distro="task", command=forbidden,
            linux=forbidden, python=forbidden, decoded=forbidden,
            api_connection=connection, legacy_version="0.137.7")


@pytest.mark.parametrize("fault", ["baseline", "api", "legacy-version", "legacy-revision"])
def test_upgrade_closure_host_refuses_other_cases_before_artifact_or_guest(tmp_path, fault):
    options = {"baseline_artifact": tmp_path / "baseline", "upgrade_closure_only": True}
    if fault == "baseline": options["baseline_artifact"] = None
    elif fault == "api": options["api_connection"] = tmp_path / "private-connection.json"
    elif fault == "legacy-version": options["legacy_version"] = "0.137.7"
    else: options["legacy_revision"] = "a" * 40
    def forbidden(*args, **kwargs):
        pytest.fail("No guest effect with conflicting qualification cases")
    with pytest.raises(ValueError, match="Upgrade closure only requires"):
        fixture.qualify(artifact=tmp_path / "absent-artifact", output=tmp_path, distro="owned-distro",
                        command=forbidden, linux=forbidden, python=forbidden, decoded=forbidden, **options)
    assert not (tmp_path / "host-result.json").exists()


@pytest.mark.parametrize("outcome", ["narrow-success", "narrow-failure", "full-continues"])
def test_upgrade_closure_host_retains_resource_and_result_without_extra_journeys(tmp_path, monkeypatch, outcome):
    artifact, output, baseline = (tmp_path / name for name in ("artifact", "evidence", "baseline"))
    setup = artifact / "linux-setup"
    setup.mkdir(parents=True)
    output.mkdir()
    installer = setup / "selected.run"
    installer.write_bytes(b"exact selected installer; never executed")
    receipt = {"kind": "linux-user-installer", "target": "linux-x86_64", "installer": installer.name,
        "sha256": hashlib.sha256(installer.read_bytes()).hexdigest(), "revision": "a" * 40,
        "version": "0.142.6", "delivery": {"sha256": "b" * 64, "manifestSha256": "c" * 64}}
    (setup / "linux-installer.json").write_text(json.dumps(receipt))
    narrow = outcome != "full-continues"
    task_id = "d" * 32
    monkeypatch.setattr(fixture.uuid, "uuid4", lambda: SimpleNamespace(hex=task_id))
    calls = []
    def forbidden(*args, **kwargs):
        pytest.fail("No installer, model, browser, Windows HTTPS or restart effect")
    monkeypatch.setattr(fixture, "committed_script", forbidden)
    monkeypatch.setattr(fixture.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(fixture.socket, "socket", forbidden)
    monkeypatch.setattr(fixture.subprocess, "run", forbidden)
    def linux(arguments, label, **kwargs):
        calls.append(label)
        if label == "host-installer-source":
            assert not narrow
            raise RuntimeError("Stop the full-mode test before fresh installation")
        allowed = {"host-init-before": ["cat", "/proc/1/comm"], "host-init": ["cat", "/proc/1/comm"],
            "host-create-user": ["useradd", "--create-home", "--user-group", "--uid", "20071",
                                 "--shell", "/bin/bash", "amplifierfixture"],
            "host-user-linger": ["loginctl", "enable-linger", "amplifierfixture"],
            "host-user-manager": ["systemctl", "start", "user@20071.service"]}
        assert label in allowed and arguments == allowed[label]
        return SimpleNamespace(returncode=0, stdout="systemd" if label.startswith("host-init") else "")
    def python(code, label):
        assert label == "migration-resource"
        assert "/home/amplifierfixture/migration-resource.json" in code
        assert "os.chown(p,20071,20071); p.chmod(0o600)" in code
        calls.append(label)
    sealed = {"successfulServiceUpdate": {"ok": True}, "configurationClosureAfterUpgrade": {"ok": True}}
    original_error = RuntimeError("Synthetic sealed upgrade closure failed")
    def qualify_update(**kwargs):
        assert calls[-1] == "migration-resource"
        assert kwargs["artifact"] == artifact and kwargs["baseline_artifact"] == baseline
        assert kwargs["receipt"] == receipt and kwargs["upgrade_closure_only"] is narrow
        assert kwargs["resource"] == {"kind": "owned-consumer-installation-trial", "uid": 20071,
            "home": "/home/amplifierfixture", "taskId": task_id, "distro": "owned-distro"}
        assert kwargs["home"] == "/home/amplifierfixture" and kwargs["user"] == "amplifierfixture"
        assert kwargs["linux"] is linux and kwargs["output"] == output
        calls.append("sealed-update")
        if outcome == "narrow-failure": raise original_error
        return sealed
    monkeypatch.setitem(sys.modules, "consumer_wsl_update", SimpleNamespace(qualify=qualify_update))
    def qualify():
        return fixture.qualify(artifact=artifact, output=output, distro="owned-distro", command=forbidden,
            linux=linux, python=python, decoded=lambda value: value, baseline_artifact=baseline,
            upgrade_closure_only=narrow)
    if outcome == "narrow-success":
        result = qualify()
    else:
        with pytest.raises(RuntimeError) as raised:
            qualify()
        if outcome == "narrow-failure": assert raised.value is original_error
        else: assert str(raised.value) == "Stop the full-mode test before fresh installation"
        result = json.loads((output / "host-result.json").read_bytes())
    assert calls == ["host-init-before", "host-init", "host-create-user", "host-user-linger",
                     "host-user-manager", "migration-resource", "sealed-update",
                     *([] if narrow else ["host-installer-source"])]
    assert json.loads((output / "host-result.json").read_bytes()) == result
    assert result["source"] == receipt["revision"] and result["version"] == receipt["version"]
    assert result["ok"] is (outcome == "narrow-success")
    assert result["phases"] == []
    assert not any(key in result for key in ("firstSetup", "repeatSetup", "firstChat", "freshApi",
        "scriptMigration", "windowsHttps", "windowsHttpsAfterRestart", "distroRestart"))
    if outcome != "narrow-failure": assert result["sealedUpdate"] == sealed
    else: assert "sealedUpdate" not in result and result["error"] == "RuntimeError: " + str(original_error)
    if narrow:
        assert "Repair and unused-copy retirement were not run." in result["limits"]
        assert "No fresh/repeat installation, Work/model request or public-script migration was run." in result["limits"]
        assert "No Amplifier Windows HTTPS, OS trust, browser, startup or physical-device acceptance." in result["limits"]
    if outcome == "narrow-success": assert result["upgradeClosureOnly"] is True


@pytest.mark.parametrize('state_fault', [None, 'running', 'process', 'disabled'])
def test_offline_work_uses_installed_home_with_separate_synthetic_output(tmp_path, monkeypatch, state_fault):
    artifact, output = (tmp_path / name for name in ("artifact", "evidence"))
    setup = artifact / "linux-setup"
    setup.mkdir(parents=True)
    output.mkdir()
    installer = setup / "selected.run"
    installer.write_bytes(b"exact installer; never executed")
    receipt = {"kind": "linux-user-installer", "target": "linux-x86_64", "installer": installer.name,
        "sha256": hashlib.sha256(installer.read_bytes()).hexdigest(), "revision": "a" * 40,
        "version": "0.142.7", "delivery": {"sha256": "b" * 64, "manifestSha256": "c" * 64}}
    (setup / "linux-installer.json").write_text(json.dumps(receipt))
    installed_home = "/home/amplifierfixture/Amplifier Host/installed-app"
    first = {"ok": True, "status": "ready", "operation": "installed-once", "home": installed_home,
        "service": {"registered": True, "ready": True},
        "network": {"origin": "https://localhost:18941"}}
    monkeypatch.setattr(fixture.socket, "socket", lambda: nullcontext(SimpleNamespace(
        bind=lambda address: None, getsockname=lambda: ("127.0.0.1", 18941))))
    monkeypatch.setattr(fixture.ssl, "create_default_context", lambda **kwargs: object())
    monkeypatch.setattr(fixture.urllib.request, "urlopen", lambda *args, **kwargs: nullcontext(
        SimpleNamespace(status=200, url=first["network"]["origin"], read=lambda count: b"<html>entry</html>")))
    calls, worker_commands = [], []
    stop = RuntimeError("Stop the test at the offline worker boundary")

    def linux(arguments, label, **kwargs):
        calls.append(label)
        if label == "host-offline-first-chat":
            worker_commands.append(arguments)
            raise stop
        if label in {"host-init-before", "host-init"}: value = "systemd"
        elif label in {"host-first-setup-result", "host-repeat-setup-result"}: value = json.dumps(first)
        elif label == "host-first-chat-result": value = json.dumps({"ok": False})
        elif label == "host-public-certificate":
            assert arguments == ["cat", installed_home + "/config/tls/ca.crt"]
            value = "synthetic certificate"
        elif label == "host-original-network-namespace": value = "net:[100]"
        elif label == "host-installer-source" or label.startswith("host-source-"): value = arguments[-1]
        else:
            assert label in {"host-create-user", "host-user-linger", "host-user-manager"} or label.startswith("host-copy-")
            value = ""
        return SimpleNamespace(returncode=0, stdout=value)

    def command(arguments, label, **kwargs):
        assert label in {"host-first-setup", "host-repeat-setup", "host-authenticated-observation",
                         "host-offline-service-stop", "host-offline-service-state"}
        calls.append(label)
        if label == "host-offline-service-state":
            assert arguments[-5:] == ['systemctl', '--user', 'show', 'amplifier-unified.service',
                                      '--property=MainPID,ActiveState,UnitFileState']
            state = {'MainPID': '0', 'ActiveState': 'inactive', 'UnitFileState': 'enabled'}
            if state_fault == 'running': state['ActiveState'] = 'active'
            elif state_fault == 'process': state['MainPID'] = '123'
            elif state_fault == 'disabled': state['UnitFileState'] = 'disabled'
            return SimpleNamespace(returncode=0, stdout='\n'.join(f'{key}={value}' for key, value in state.items()))
        return SimpleNamespace(returncode=0, stdout=json.dumps(first))

    def python(code, label):
        assert label == "host-copy-installer"

    with pytest.raises(RuntimeError) as raised:
        fixture.qualify(artifact=artifact, output=output, distro="owned-distro", command=command,
            linux=linux, python=python, decoded=lambda value: value)
    assert calls.index("host-authenticated-observation") < calls.index("host-repeat-setup") < calls.index("host-offline-service-stop") < calls.index("host-offline-service-state")
    if state_fault:
        assert 'stopped with startup preserved' in str(raised.value)
        assert not worker_commands
        return
    assert raised.value is stop
    assert calls.index("host-offline-service-state") < calls.index("host-offline-first-chat")
    payload = "/home/amplifierfixture/Amplifier Host/bootstrap"
    assert worker_commands == [["unshare", "--net", "sh", "-c", 'ip link set lo up; exec "$@"', "consumer-wsl",
        "runuser", "--user", "amplifierfixture", "--", payload + "/python/bin/python3.13", "-B", "-I",
        "/home/amplifierfixture/consumer_first_chat.py", "--payload", payload,
        "--manifest-sha256", "c" * 64, "--qualified-home", installed_home,
        "--linux-host-network-namespace", "net:[100]", "--output", "/home/amplifierfixture/first-chat"]]
    assert json.loads((output / "host-result.json").read_bytes())["firstSetup"] == first


@pytest.mark.skipif(os.name == "nt", reason="Executes the Linux guest's owned-file reader")
def test_migration_diagnostics_retains_only_bounded_installer_output(tmp_path):
    home = tmp_path / "account"
    folder = home / "script-migration"
    folder.mkdir(mode=0o700, parents=True)
    (folder / "actual-script-install.stdout").write_text("x" * 70000 + "bootstrap failed")
    (folder / "actual-script-install.stderr").write_text("Before installing Amplifier, this computer needs: git.")
    for path in folder.iterdir():
        path.chmod(0o600)
    (home / "api-connection.json").write_text("PRIVATE CONNECTION MUST NOT BE COLLECTED")
    (folder / "api-before.stdout").write_text("MODEL OUTPUT MUST NOT BE COLLECTED")
    output = tmp_path / "evidence"
    output.mkdir()

    def linux(args, label, timeout):
        assert label == "host-script-migration-diagnostics"
        return subprocess.run(args, capture_output=True, check=True, timeout=timeout)

    result = fixture.migration_diagnostics(home=str(home), uid=os.getuid(), linux=linux,
        decoded=lambda raw: raw.decode(), output=output)
    assert set(result) == {"actual-script-install.stdout", "actual-script-install.stderr"}
    assert result["actual-script-install.stdout"]["truncated"] is True
    assert len(result["actual-script-install.stdout"]["text"]) == 65536
    assert result["actual-script-install.stdout"]["text"].endswith("bootstrap failed")
    assert "needs: git" in result["actual-script-install.stderr"]["text"]
    retained = (output / "host-script-migration-diagnostics.json").read_text()
    assert "PRIVATE CONNECTION" not in retained and "MODEL OUTPUT" not in retained


@pytest.mark.skipif(os.name == "nt", reason="Executes the Linux guest's owned-file reader")
def test_migration_diagnostics_refuses_alias_and_records_missing_output(tmp_path):
    home = tmp_path / "account"
    folder = home / "script-migration"
    folder.mkdir(mode=0o700, parents=True)
    private = home / "api-connection.json"
    private.write_text("DO NOT READ THIS")
    (folder / "actual-script-install.stdout").symlink_to(private)
    output = tmp_path / "evidence"
    output.mkdir()
    result = fixture.migration_diagnostics(home=str(home), uid=os.getuid(),
        linux=lambda args, label, timeout: subprocess.run(args, capture_output=True, check=True, timeout=timeout),
        decoded=lambda raw: raw.decode(), output=output)
    assert result["actual-script-install.stdout"] == {"refused": "not an owned ordinary file"}
    assert result["actual-script-install.stderr"] == {"missing": True}
    assert "DO NOT READ" not in json.dumps(result)
