"""POSIX setup evidence; physical startup/browser acceptance is separate."""
import hashlib
import json
import os
from pathlib import Path
import zipfile

import pytest

from amplifier_web import consumer_installation as setup
from amplifier_web.consumer_bundles import manifest_digest
from test_consumer_updates import payload, fake_runner, SOURCE, VERSION, TARGET

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX standalone setup owner")


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    archive, selected, rows = payload(tmp_path)
    folder = tmp_path / "input"
    metadata = folder / f"python/lib/python3.13/site-packages/amplifier_unified-{VERSION}.dist-info/METADATA"
    metadata.parent.mkdir()
    metadata.write_text(f"Name: amplifier-unified\nVersion: {VERSION}\n")
    metadata.chmod(0o644)
    manifest = json.loads((folder / "bundle.json").read_bytes())
    manifest["files"].append({"path": metadata.relative_to(folder).as_posix(), "mode": 0o644,
                              "size": metadata.stat().st_size,
                              "sha256": hashlib.sha256(metadata.read_bytes()).hexdigest()})
    (folder / "bundle.json").write_text(json.dumps(manifest))
    with zipfile.ZipFile(archive, "w") as output:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                output.write(path, path.relative_to(folder).as_posix())
    selected.update(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                    manifestSha256=manifest_digest(folder))
    monkeypatch.setattr(setup, "_target", lambda: TARGET)
    return archive, selected, rows


async def install(tmp_path, delivery, *, run=None):
    archive, selected, rows = delivery
    if run is None:
        run, _ = fake_runner(rows)
    root = tmp_path / "Amplifier Host"
    result = await setup.prepare(archive, root, delivery=selected, revision=SOURCE,
                                 version=VERSION, target=TARGET, run=run)
    return root, result


async def test_setup_installs_exact_payload_and_keeps_identity_on_repeat(tmp_path, delivery):
    run, calls = fake_runner(delivery[2])
    root, installed = await install(tmp_path, delivery, run=run)
    assert installed["status"] == "installed" and len(calls) == 2
    assert installed["startupRegistered"] is False and installed["browserVerified"] is False
    assert installed["network"]["origin"].startswith("https://")
    assert not (root / "app/updates/application-active.json").exists()
    runtime = setup.baseline_runtime(root / "app")
    assert runtime.sha256 == delivery[1]["manifestSha256"]
    original = (root / "app/config/tls/ca.crt").read_bytes()
    _, repeated = await install(tmp_path, delivery, run=run)
    assert len(calls) == 2  # Repeat setup does not rerun package qualification.
    assert repeated == {**installed, "status": "current"}
    assert (root / "app/config/tls/ca.crt").read_bytes() == original
    assert setup.baseline_qualification(root / "app")["consumerBundle"] == delivery[1]
    assert '"$@"' in (root / "bin/amplifier").read_text()
    assert "-B -I -m amplifier_web.consumer_installation" in (root / "bin/amplifier").read_text()
    assert not (root / "bin/amplifier-unified").exists()


async def test_existing_legacy_launcher_stays_exact_on_repeat_setup(tmp_path, delivery):
    runner, calls = fake_runner(delivery[2])
    root, _ = await install(tmp_path, delivery, run=runner)
    value = setup.record(root / "app")
    legacy = root / "bin/amplifier-unified"
    Path(value["launcher"]).rename(legacy)
    value["launcher"] = str(legacy)
    setup._write(root / setup.RECORD, value)
    before = (root / setup.RECORD).read_bytes(), legacy.read_bytes()
    _, result = await install(tmp_path, delivery, run=runner)
    assert result["status"] == "current" and result["launcher"] == str(legacy)
    assert setup.record(root / "app") == value
    assert ((root / setup.RECORD).read_bytes(), legacy.read_bytes()) == before
    assert len(calls) == 2 and not (root / "bin/amplifier").exists()


@pytest.mark.parametrize("legacy", [False, True])
async def test_incomplete_setup_resumes_same_verified_payload(tmp_path, delivery, legacy):
    failed, _ = fake_runner(delivery[2], bad_probe=True)
    with pytest.raises(ValueError, match="probe"):
        await install(tmp_path, delivery, run=failed)
    root = tmp_path / "Amplifier Host"
    assert json.loads((root / setup.RECORD).read_bytes())["phase"] == "preparing"
    assert not (root / "bin/amplifier").exists()
    if legacy:
        saved = setup._read(root / setup.RECORD)
        setup._write(root / setup.RECORD, {**saved, "launcher": str(root / "bin/amplifier-unified")})
    # Once the original failed operation is known terminal, setup resumes the
    # captured payload. It needs neither another download nor a package index.
    delivery[0].unlink()
    _, result = await install(tmp_path, delivery)
    assert result["status"] == "installed"
    chosen = "amplifier-unified" if legacy else "amplifier"
    assert result["launcher"] == str(root / "bin" / chosen)
    assert sorted(path.name for path in (root / "bin").iterdir()) == [chosen]


@pytest.mark.parametrize("changed", ["binding", "launcher", "launcher-location", "launcher-type", "bootstrap", "payload", "qualification"])
async def test_changed_installation_cannot_claim_original_launcher(tmp_path, delivery, changed):
    root, _ = await install(tmp_path, delivery)
    if changed == "binding":
        setup._write(root / "app" / setup.BINDING, {"schemaVersion": 1, "root": str(tmp_path)})
    elif changed == "launcher":
        (root / "bin/amplifier").write_text("#!/bin/sh\nexit 0\n")
    elif changed in {"launcher-location", "launcher-type"}:
        value = setup._read(root / setup.RECORD)
        launcher = str(root / "amplifier") if changed == "launcher-location" else [value["launcher"]]
        setup._write(root / setup.RECORD, {**value, "launcher": launcher})
    elif changed == "bootstrap":
        next((root / "bootstrap").rglob("METADATA")).write_text("Name: amplifier-unified\nVersion: 0.0.1\n")
    elif changed == "payload":
        (root / "bootstrap/python/bin/python3.13").write_text("changed executable")
    else:
        value = json.loads((root / setup.RECORD).read_bytes())
        value["componentDigest"] = "0" * 64
        setup._write(root / setup.RECORD, value)
    with pytest.raises((ValueError, FileNotFoundError)):
        setup.baseline_runtime(root / "app")


async def test_another_release_uses_updater_without_overwriting_initial_setup(tmp_path, delivery):
    root, _ = await install(tmp_path, delivery)
    original = (root / setup.RECORD).read_bytes()
    changed = (delivery[0], {**delivery[1], "sha256": "0" * 64}, delivery[2])
    with pytest.raises(ValueError, match="updater"):
        await install(tmp_path, changed)
    assert (root / setup.RECORD).read_bytes() == original


async def test_source_process_cannot_claim_a_prepared_installation(tmp_path, delivery, monkeypatch):
    root, _ = await install(tmp_path, delivery)
    with pytest.raises(ValueError, match="process"):
        setup.installed_target(root / "app")
    monkeypatch.setattr(setup.sys, "prefix", str(root / "bootstrap/python"))
    with pytest.raises(ValueError, match="checkout"):
        setup.installed_target(root / "app")


async def test_launch_omits_amplifier_home_when_default_and_exports_when_custom(tmp_path, delivery, monkeypatch):
    from amplifier_web import cli

    fake_home = (tmp_path / "fake-home").resolve()
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    root, value = await install(tmp_path, delivery)
    monkeypatch.setattr(setup.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(setup, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    seen = []
    monkeypatch.setattr(cli, "main", lambda: seen.append(dict(setup.os.environ)))

    # Non-default fresh installation shared path (<root>/shared) must export AMPLIFIER_HOME.
    env = dict(os.environ)
    env.pop("AMPLIFIER_HOME", None)
    monkeypatch.setattr(setup.os, "environ", env)
    setup.launch(root, ["--version"])
    assert seen[-1]["AMPLIFIER_HOME"] == str(root / "shared")

    # Adopted default shared path (<temp HOME>/.amplifier) must NOT export AMPLIFIER_HOME (and clears stale values).
    default_shared = (fake_home / ".amplifier").resolve()
    monkeypatch.setattr(setup, "paths", lambda r, v=None: {
        "home": root / "app",
        "shared": default_shared,
        "ownership": root / "ownership",
        "workspace": root / "workspace",
    })
    env_default = {**os.environ, "AMPLIFIER_HOME": str(tmp_path / "stale-home")}
    monkeypatch.setattr(setup.os, "environ", env_default)
    setup.launch(root, ["--version"])
    assert "AMPLIFIER_HOME" not in seen[-1]
    assert seen[-1]["AMPLIFIER_WEB_HOME"] == str(root / "app")
