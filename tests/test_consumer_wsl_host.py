"""A WSL trial must reject an unbound installer before starting guest effects."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess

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
