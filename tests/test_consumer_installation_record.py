"""Read completed POSIX installation evidence without running setup or adoption."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
from types import SimpleNamespace
import zipfile

import pytest

from amplifier_web import application_generations as generations
from amplifier_web import consumer_installation as installation, consumer_updates
from amplifier_web.consumer_bundles import manifest_digest
from amplifier_web.deployment import write_private
from test_consumer_updates import payload, SOURCE, TARGET, VERSION


pytestmark = pytest.mark.skipif(os.name == "nt", reason="Existing POSIX installation records")


def private_json(path, value):
    write_private(path, json.dumps(value, sort_keys=True) + "\n")


def test_private_record_reader_and_writer_share_size_limit(tmp_path):
    path = tmp_path / "record.json"
    installation._write(path, {"kept": True})
    before = path.read_bytes()
    with pytest.raises(ValueError, match="size limit"):
        installation._write(path, {"large": "x" * installation.MAX_RECORD_BYTES})
    assert path.read_bytes() == before
    path.write_bytes(b" " * (installation.MAX_RECORD_BYTES + 1))
    with pytest.raises(ValueError, match="size limit"):
        installation._read(path)


@pytest.mark.parametrize("changed", ["mode", "owner", "link", "hardlink", "duplicate", "limit"])
def test_journal_budget_preserves_private_path_and_json_guards(tmp_path, monkeypatch, changed):
    from amplifier_web import consumer_setup_operations as operations
    path = tmp_path / operations.RECORD
    operations._save(tmp_path, {"repair": {"snapshot": "x" * (2 * 1024 * 1024)}})
    if changed == "mode":
        path.chmod(0o644)
    elif changed == "owner":
        monkeypatch.setattr(installation.os, "getuid", lambda: path.stat().st_uid + 1)
    elif changed == "link":
        original = path.with_suffix(".original")
        path.rename(original)
        path.symlink_to(original)
    elif changed == "hardlink":
        os.link(path, tmp_path / "alias.json")
    elif changed == "duplicate":
        path.write_text('{"id": 1, "id": 2}')
    else:
        path.write_bytes(b" " * (operations.MAX_RECORD_BYTES + 1))
    with pytest.raises(ValueError):
        operations.read(path)


@pytest.fixture
def installed(tmp_path):
    archive, delivery, rows = payload(tmp_path)
    source = tmp_path / "input"
    metadata = source / f"python/lib/python3.13/site-packages/amplifier_unified-{VERSION}.dist-info/METADATA"
    metadata.parent.mkdir()
    metadata.write_text(f"Name: amplifier-unified\nVersion: {VERSION}\n")
    metadata.chmod(0o644)
    manifest = json.loads((source / "bundle.json").read_text())
    manifest["files"].append({"path": metadata.relative_to(source).as_posix(), "mode": 0o644,
                              "size": metadata.stat().st_size,
                              "sha256": hashlib.sha256(metadata.read_bytes()).hexdigest()})
    (source / "bundle.json").write_text(json.dumps(manifest))
    with zipfile.ZipFile(archive, "w") as output:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                output.write(path, path.relative_to(source).as_posix())
    delivery.update(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                    manifestSha256=manifest_digest(source))

    # These are already-completed installer records. No installer is invoked.
    root = tmp_path / "Packaged Host"
    shutil.copytree(source, root / "bootstrap")
    locations = {name: tmp_path / "existing" / name for name in ("home", "shared", "ownership", "workspace")}
    for path in locations.values():
        path.mkdir(parents=True, mode=0o700)
    home = locations["home"]
    retained = {
        home / "sessions/chat/retained.json": b'{"interruptionRevision":7,"queue":{"status":"held","text":"Wait"}}\n',
        home / "config/tls/ca.crt": b"retained synthetic TLS identity\n",
        locations["shared"] / "history.json": b'{"messages":["Keep this earlier message"]}\n',
        locations["ownership"] / "owner.json": b'{"session":"chat","owner":"same-owner"}\n',
        locations["workspace"] / "keep.txt": b"same workspace\n",
    }
    for path, content in retained.items():
        write_private(path, content)
    selected_paths = {key: str(path) for key, path in locations.items()}
    identity = {
        "paths": selected_paths, "snapshot": {"sessions": [], "componentPointer": None},
        "bootstrap": {"prefix": str(tmp_path / "legacy-bootstrap"), "digest": "e" * 64},
        "servicePath": str(tmp_path / "existing-service.plist"), "serviceSha256": "f" * 64,
        "pointerSha256": None, "retainedWorker": None, "retainedWorkerResult": None,
    }
    original = root / "adoption-backup/identity.json"
    private_json(original, identity)
    launcher = root / "bin/amplifier-unified"
    command = [str(root / "bootstrap/python/bin/python3.13"), "-B", "-I", "-m",
               "amplifier_web.consumer_installation", "--installation", str(root)]
    launcher.parent.mkdir(mode=0o700)
    launcher.write_bytes(("#!/bin/sh\nexec " + shlex.join(command) + ' "$@"\n').encode())
    launcher.chmod(0o700)
    runtime = consumer_updates.load_runtime(root / "bootstrap", expected_sha256=delivery["manifestSha256"])
    graph = consumer_updates.component_graph(rows, runtime)
    record = {
        "schemaVersion": 1, "kind": "packaged-posix-host", "root": str(root), "home": str(home),
        "paths": selected_paths, "bootstrap": str(root / "bootstrap/python"), "launcher": str(launcher),
        "delivery": delivery, "version": VERSION, "revision": SOURCE, "target": TARGET, "phase": "complete",
        "adoption": {**{key: value for key, value in identity.items() if key != "paths"},
                     "identitySha256": hashlib.sha256(original.read_bytes()).hexdigest()},
        "launcherSha256": hashlib.sha256(launcher.read_bytes()).hexdigest(),
        "installation": generations.bootstrap_identity(root / "bootstrap/python"),
        "componentGraph": graph, "componentDigest": consumer_updates.components.digest(graph),
        "probe": {"ok": True, "stage": "complete", "version": VERSION},
    }
    private_json(root / installation.RECORD, record)
    private_json(home / installation.BINDING, {"schemaVersion": 1, "root": str(root)})
    return SimpleNamespace(root=root, home=home, locations=locations, record=record,
                           runtime=runtime, retained=retained)


def test_completed_record_keeps_original_external_roots_and_saved_bytes(installed, monkeypatch):
    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: pytest.fail("Readback started a process"))
    before = (installed.root / installation.RECORD).read_bytes()
    assert installation.record(installed.home) == installed.record
    assert installation.paths(installed.root, installed.record) == installed.locations
    assert installation.installation_home(installed.root) == installed.home
    assert installation.baseline_runtime(installed.home).sha256 == installed.runtime.sha256
    assert installation.baseline_qualification(installed.home)["consumerBundle"] == installed.record["delivery"]
    assert (installed.root / installation.RECORD).read_bytes() == before
    assert all(path.read_bytes() == content for path, content in installed.retained.items())
    assert not any((installed.root / name).exists() for name in ("app", "shared", "ownership", "workspace"))


@pytest.mark.parametrize("change", ["binding", "external-path", "adoption-identity", "launcher",
                                    "bootstrap", "qualification", "incomplete", "payload"])
def test_changed_completed_record_fails_without_replacing_retained_state(installed, change):
    record = installed.record
    if change == "binding":
        private_json(installed.home / installation.BINDING, {"schemaVersion": 2, "root": str(installed.root)})
    elif change == "external-path":
        record["paths"]["ownership"] = str(installed.root / "another-owner")
        private_json(installed.root / installation.RECORD, record)
    elif change == "adoption-identity":
        private_json(installed.root / "adoption-backup/identity.json", {"paths": record["paths"]})
    elif change == "launcher":
        Path(record["launcher"]).write_text("#!/bin/sh\nexit 0\n")
    elif change == "bootstrap":
        next((installed.root / "bootstrap").rglob("METADATA")).write_text("Name: amplifier-unified\nVersion: 0.0.1\n")
    elif change == "qualification":
        record["componentDigest"] = "0" * 64
        private_json(installed.root / installation.RECORD, record)
    elif change == "incomplete":
        record["phase"] = "prepared"
        private_json(installed.root / installation.RECORD, record)
    else:
        installed.runtime.python.write_text("changed interpreter")
    with pytest.raises(ValueError):
        installation.baseline_runtime(installed.home)
    assert all(path.read_bytes() == content for path, content in installed.retained.items())
    assert not (installed.home / "updates/application-active.json").exists()


def test_serving_baseline_requires_the_completed_record_and_its_private_interpreter(installed, monkeypatch):
    for key, value in installed.runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(consumer_updates.sys, "prefix", str(installed.root / "bootstrap/python"))
    assert consumer_updates.running_runtime(installed.home).sha256 == installed.runtime.sha256
    with pytest.raises(ValueError, match="checkout"):
        installation.installed_target(installed.home)
    monkeypatch.setattr(installation, "__file__", str(installed.root / "bootstrap/python/lib/amplifier_web/consumer_installation.py"))
    target = installation.installed_target(installed.home)
    assert target["python"] == installed.runtime.python
    assert target["bootstrap"] == installed.root / "bootstrap/python"
    assert target["launcher"] == Path(installed.record["launcher"])
    assert target["identity"] == installed.record["installation"]
    monkeypatch.setattr(consumer_updates.sys, "prefix", str(installed.root / "unrelated/python"))
    with pytest.raises(ValueError, match="serving interpreter"):
        consumer_updates.running_runtime(installed.home)
    with pytest.raises(ValueError, match="selected installation"):
        installation.installed_target(installed.home)
