import hashlib
import json
import os
from pathlib import Path
import stat
import zipfile

import pytest

from amplifier_web import consumer_bundles as bundles


def fixture_bundle(tmp_path):
    folder = tmp_path / "bundle"
    interpreter = folder / "python/bin/python3.13"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"fixture executable, never invoked")
    interpreter.chmod(0o755)
    value = {"schema_version": 1, "product": "amplifier-unified", "version": "0.134.0",
             "source": "a" * 40, "target": "linux-aarch64", "python": "python/bin/python3.13",
             "files": [{"path": "python/bin/python3.13", "sha256": hashlib.sha256(interpreter.read_bytes()).hexdigest(),
                        "size": interpreter.stat().st_size, "mode": 0o755}]}
    (folder / "bundle.json").write_text(json.dumps(value))
    return folder, value, bundles.manifest_digest(folder)


def test_stage_preserves_exact_bundle_and_never_runs_an_installer(tmp_path, monkeypatch):
    source, value, digest = fixture_bundle(tmp_path)
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not execute"))
    result = bundles.stage_bundle(source, tmp_path / "stage", expected_sha256=digest, target=value["target"])
    assert result["status"] == "staged"
    assert bundles.validate_bundle(tmp_path / "stage", expected_sha256=digest) == value
    assert (source / "bundle.json").read_bytes() == (tmp_path / "stage/bundle.json").read_bytes()


@pytest.mark.parametrize("failure", ["hash", "target", "file", "extra", "missing", "mode"])
def test_refuses_changed_release_without_creating_destination(tmp_path, failure):
    source, value, digest = fixture_bundle(tmp_path)
    target = value["target"]
    if failure == "hash":
        digest = "0" * 64
    elif failure == "target":
        target = "windows-x86_64"
    elif failure == "file":
        (source / value["python"]).write_bytes(b"changed")
    elif failure == "extra":
        (source / "extra").write_bytes(b"not listed")
    elif failure == "missing":
        (source / value["python"]).unlink()
    elif failure == "mode":
        if os.name == "nt":
            pytest.skip("POSIX executable-mode validation")
        (source / value["python"]).chmod(0o644)
    with pytest.raises(ValueError):
        bundles.stage_bundle(source, tmp_path / "stage", expected_sha256=digest, target=target)
    assert not (tmp_path / "stage").exists()


@pytest.mark.parametrize("path", ["../outside", "/outside", "C:/outside", "python/../outside", "python\\outside", "CON", "a.", "a//b"])
def test_rejects_escaping_and_nonportable_names(tmp_path, path):
    source, value, _ = fixture_bundle(tmp_path)
    value["files"][0]["path"] = path
    (source / "bundle.json").write_text(json.dumps(value))
    with pytest.raises(ValueError):
        bundles.validate_bundle(source)


def test_existing_destination_unchanged(tmp_path):
    source, value, digest = fixture_bundle(tmp_path)
    destination = tmp_path / "existing"
    destination.mkdir()
    (destination / "keep").write_text("existing installation")
    with pytest.raises(FileExistsError):
        bundles.stage_bundle(source, destination, expected_sha256=digest, target=value["target"])
    assert (destination / "keep").read_text() == "existing installation"


def test_source_changed_during_copy_removes_only_new_stage(tmp_path, monkeypatch):
    source, value, digest = fixture_bundle(tmp_path)
    original = bundles.shutil.copyfileobj
    def changed(incoming, outgoing, **kwargs):
        original(incoming, outgoing, **kwargs)
        outgoing.write(b"race")
    monkeypatch.setattr(bundles.shutil, "copyfileobj", changed)
    with pytest.raises(ValueError):
        bundles.stage_bundle(source, tmp_path / "stage", expected_sha256=digest, target=value["target"])
    assert not (tmp_path / "stage").exists()
    assert bundles.validate_bundle(source) == value


def test_links_and_duplicate_inventory_rejected(tmp_path):
    source, value, _ = fixture_bundle(tmp_path)
    value["files"].append(value["files"][0].copy())
    (source / "bundle.json").write_text(json.dumps(value))
    with pytest.raises(ValueError, match="Duplicate"):
        bundles.validate_bundle(source)
    value["files"].pop()
    (source / "bundle.json").write_text(json.dumps(value))
    (source / "escape").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="links"):
        bundles.validate_bundle(source)


def test_missing_external_digest_cannot_stage(tmp_path):
    source, value, _ = fixture_bundle(tmp_path)
    with pytest.raises(ValueError, match="selected release digest"):
        bundles.stage_bundle(source, tmp_path / "stage", expected_sha256=None, target=value["target"])


@pytest.mark.parametrize("target", ["linux-aarch64", "darwin-aarch64", "windows-x86_64"])
def test_case_distinct_python_data_is_valid_only_for_linux(tmp_path, target):
    source, value, _ = fixture_bundle(tmp_path)
    value["target"] = target
    if target.startswith("windows-"):
        original = source / value["python"]
        value["python"] = "python/python.exe"
        original.rename(source / value["python"])
        value["files"][0]["path"] = value["python"]
    for name in ("python/share/terminfo/x/xterm", "python/share/terminfo/x/XTerm"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            pytest.skip("fixture requires a case-sensitive filesystem")
        path.write_bytes(name.encode())
        path.chmod(0o644)
        value["files"].append({"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                               "size": path.stat().st_size, "mode": 0o644})
    (source / "bundle.json").write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)
    if target.startswith("linux-"):
        bundles.stage_bundle(source, tmp_path / "stage", expected_sha256=digest, target=target)
        assert bundles.validate_bundle(tmp_path / "stage", expected_sha256=digest) == value
    else:
        with pytest.raises(ValueError, match="Duplicate"):
            bundles.stage_bundle(source, tmp_path / "stage", expected_sha256=digest, target=target)
        assert not (tmp_path / "stage").exists()


def archive_bundle(source, archive, extras=()):
    with zipfile.ZipFile(archive, "w") as package:
        for path in source.rglob("*"):
            if path.is_file():
                package.write(path, path.relative_to(source).as_posix())
        for name, body in extras:
            package.writestr(name, body)
    return hashlib.sha256(archive.read_bytes()).hexdigest()


def test_sealed_archive_stages_identical_payload_without_executing(tmp_path):
    source, value, digest = fixture_bundle(tmp_path)
    archive = tmp_path / "host.zip"
    archive_hash = archive_bundle(source, archive)
    result = bundles.stage_archive(archive, tmp_path / "stage", expected_archive_sha256=archive_hash,
                                  expected_sha256=digest, target=value["target"])
    assert result["archive_sha256"] == archive_hash
    assert bundles.validate_bundle(tmp_path / "stage", expected_sha256=digest) == value


@pytest.mark.parametrize("name", ["../escape", "/outside", "unlisted", "bundle.json"])
def test_archive_extra_or_escaping_entries_leave_no_stage(tmp_path, name):
    source, value, digest = fixture_bundle(tmp_path)
    archive = tmp_path / "host.zip"
    archive_hash = archive_bundle(source, archive, [(name, b"extra")])
    with pytest.raises(ValueError):
        bundles.stage_archive(archive, tmp_path / "stage", expected_archive_sha256=archive_hash,
                              expected_sha256=digest, target=value["target"])
    assert not (tmp_path / "stage").exists()


def test_archive_symlink_cannot_extract(tmp_path):
    source, value, digest = fixture_bundle(tmp_path)
    archive = tmp_path / "host.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.write(source / "bundle.json", "bundle.json")
        entry = zipfile.ZipInfo(value["python"])
        entry.external_attr = (stat.S_IFLNK | 0o755) << 16
        package.writestr(entry, b"/outside")
    with pytest.raises(ValueError, match="links"):
        bundles.stage_archive(archive, tmp_path / "stage",
                              expected_archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                              expected_sha256=digest, target=value["target"])
    assert not (tmp_path / "stage").exists()
