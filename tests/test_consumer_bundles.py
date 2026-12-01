import hashlib
import json
import os
from pathlib import Path
import stat
import threading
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
@pytest.mark.parametrize("mask", [0o002, 0o000])
@pytest.mark.parametrize("source_kind", ["bundle", "archive"])
def test_staged_parents_stay_private_with_permissive_umask(tmp_path, mask, source_kind):
    source, value, _ = fixture_bundle(tmp_path)
    module = source / "python/lib/python3.13/site-packages/example.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(b"# retained package bytes\n")
    module.chmod(0o644)
    value["files"].append({"path": module.relative_to(source).as_posix(),
                           "sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
                           "size": module.stat().st_size, "mode": 0o644})
    (source / "bundle.json").write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)
    source_modes = {path: stat.S_IMODE(path.stat().st_mode)
                    for path in (source, *source.rglob("*"))}
    archive = tmp_path / "host.zip"
    archive_hash = archive_bundle(source, archive)
    destination = tmp_path / "stage"
    previous = os.umask(mask)
    try:
        if source_kind == "bundle":
            bundles.stage_bundle(source, destination, expected_sha256=digest, target=value["target"])
        else:
            bundles.stage_archive(archive, destination, expected_archive_sha256=archive_hash,
                                  expected_sha256=digest, target=value["target"])
    finally:
        os.umask(previous)
    # Both the stable bootstrap's python/ and deeper intermediate folders must
    # remain eligible for the existing repair owner's private-directory check.
    for path in (destination, *destination.rglob("*")):
        if path.is_dir():
            assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
    assert bundles.validate_bundle(destination, expected_sha256=digest) == value
    assert {path: stat.S_IMODE(path.stat().st_mode) for path in source_modes} == source_modes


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


@pytest.mark.parametrize("count", [8, 1024])
def test_complete_validation_keeps_two_readers_and_hashes_every_member(tmp_path, monkeypatch, count):
    source, value, _ = fixture_bundle(tmp_path)
    for number in range(count):
        path = source / f"member-{number:04d}"
        body = bytes([number % 256]) * (number % 4096)
        path.write_bytes(body)
        path.chmod(0o644)
        value["files"].append({"path": path.name, "sha256": hashlib.sha256(body).hexdigest(),
                               "size": len(body), "mode": 0o644})
    (source / bundles.MANIFEST).write_text(json.dumps(value))
    checksum = bundles.manifest_digest(source)
    original = bundles._digest
    lock, first_pair = threading.Lock(), threading.Barrier(2)
    active, maximum, starts = 0, 0, 0
    hashed = []

    def digest(path):
        nonlocal active, maximum, starts
        with lock:
            starts += 1
            ordinal = starts
            active += 1
            maximum = max(maximum, active)
        try:
            if ordinal <= 2:
                first_pair.wait(timeout=5)
            result = original(path)
            with lock:
                hashed.append(path.relative_to(source).as_posix())
            return result
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(bundles, "_digest", digest)
    assert bundles.validate_bundle(source, expected_sha256=checksum) == value
    assert maximum == 2
    assert active == 0
    assert sorted(hashed) == sorted(row["path"] for row in value["files"])


def test_member_failure_waits_for_second_reader_and_preserves_first_error(tmp_path, monkeypatch):
    source, value, _ = fixture_bundle(tmp_path)
    # Fixed traversal makes the refusal order observable, independent of the
    # filesystem's enumeration order. The third member must never be started.
    wanted = {name: {} for name in ("first", "second", "third")}
    monkeypatch.setattr(bundles.os, "walk", lambda *a, **k: [(str(source), [], list(wanted))])
    second_started, first_failed = threading.Event(), threading.Event()
    release_second, finished = threading.Event(), threading.Event()
    starts, errors = [], []

    def verify(path, entry):
        starts.append(path.name)
        if path.name == "first":
            assert second_started.wait(5)
            first_failed.set()
            raise ValueError("first member failed")
        if path.name == "second":
            second_started.set()
            assert release_second.wait(5)
            raise ValueError("second member failed")
        pytest.fail("verification started after the first refusal")

    def check():
        try:
            bundles._verify_members(source, wanted)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    monkeypatch.setattr(bundles, "_verify_member", verify)
    caller = threading.Thread(target=check)
    caller.start()
    try:
        assert first_failed.wait(5)
        assert not finished.wait(0.05)
        assert set(starts) == {"first", "second"}
    finally:
        release_second.set()
        caller.join(timeout=5)
    assert not caller.is_alive()
    assert len(errors) == 1 and str(errors[0]) == "first member failed"


@pytest.mark.parametrize("reader_fails", [False, True])
def test_traversal_failure_settles_earlier_read_and_keeps_serial_error_order(tmp_path, monkeypatch, reader_fails):
    source, _, _ = fixture_bundle(tmp_path)
    monkeypatch.setattr(bundles.os, "walk", lambda *a, **k: [(str(source), [], ["first", "unlisted"])])
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def verify(path, entry):
        started.set()
        assert release.wait(5)
        if reader_fails:
            raise ValueError("first member failed")

    def check():
        try:
            bundles._verify_members(source, {"first": {}})
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    monkeypatch.setattr(bundles, "_verify_member", verify)
    caller = threading.Thread(target=check)
    caller.start()
    try:
        assert started.wait(5)
        assert not finished.wait(0.05)
    finally:
        release.set()
        caller.join(timeout=5)
    assert not caller.is_alive()
    expected = "first member failed" if reader_fails else "Bundle contains an unlisted file"
    assert len(errors) == 1 and str(errors[0]) == expected


@pytest.mark.parametrize("link", ["symbolic", "hard"])
def test_parallel_validation_still_refuses_linked_member_with_identical_bytes(tmp_path, link):
    source, value, digest = fixture_bundle(tmp_path)
    path = source / value["python"]
    other = tmp_path / "outside"
    other.write_bytes(path.read_bytes())
    path.unlink()
    try:
        if link == "symbolic":
            path.symlink_to(other)
        else:
            os.link(other, path)
    except OSError:
        pytest.skip("filesystem does not permit fixture link creation")
    with pytest.raises(ValueError, match="regular, unlinked"):
        bundles.validate_bundle(source, expected_sha256=digest)
