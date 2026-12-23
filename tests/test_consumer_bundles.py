import hashlib
import io
import json
import os
from pathlib import Path
import shutil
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
    assert result["directory"] == str((tmp_path / "stage").absolute())
    assert result["python"] == str((tmp_path / "stage" / value["python"]).absolute())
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


@pytest.mark.parametrize("kind", ["bundle", "archive"])
def test_staging_parent_link_is_refused_before_creating_a_stage(tmp_path, kind):
    source, value, digest = fixture_bundle(tmp_path)
    parent, link = tmp_path / "real-parent", tmp_path / "linked-parent"
    parent.mkdir()
    try:
        link.symlink_to(parent, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem does not permit fixture directory links")
    archive = tmp_path / "host.zip"
    archive_hash = archive_bundle(source, archive)
    with pytest.raises(ValueError, match="parent cannot contain links"):
        if kind == "bundle":
            bundles.stage_bundle(source, link / "stage", expected_sha256=digest, target=value["target"])
        else:
            bundles.stage_archive(archive, link / "stage", expected_archive_sha256=archive_hash,
                                  expected_sha256=digest, target=value["target"])
    assert list(parent.iterdir()) == []
    assert link.is_symlink()
    assert bundles.validate_bundle(source, expected_sha256=digest) == value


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
    assert result["directory"] == str((tmp_path / "stage").absolute())
    assert result["python"] == str((tmp_path / "stage" / value["python"]).absolute())
    assert bundles.validate_bundle(tmp_path / "stage", expected_sha256=digest) == value


@pytest.mark.skipif(os.name != "nt", reason="Real Windows long-path I/O requires native Windows")
def test_long_paths_off_archive_copy_verification_and_failed_stage_cleanup(tmp_path, monkeypatch):
    # Establish the native limit in this process, without changing its machine's
    # policy. The ordinary Windows path-length runner can require this control.
    root = tmp_path / "owned-bundle-long-paths"
    parent = root
    while len(str(parent)) < 280:
        parent /= "nested-bundle-inputs"

    def native(path):
        # Independent fixture setup/teardown, never passed to the product API.
        return Path("\\\\?\\" + str(path))

    native(parent).mkdir(parents=True)
    try:
        control = parent / "control.bin"
        native(control).write_bytes(b"owned path-limit control")
        try:
            control.read_bytes()
        except OSError as error:
            assert error.winerror in (3, 206) or error.errno == 2, error
        else:
            reason = "This Windows process accepts ordinary paths over 260 characters"
            if os.environ.get("AMPLIFIER_REQUIRE_LONG_PATHS_OFF") == "1":
                pytest.fail(reason)
            pytest.skip(reason)

        member = "runtime/sources/" + "nested-package/" * 10 + "value.bin"
        bodies = {"python/python.exe": b"fixture interpreter, never invoked", member: b"exact long member"}
        value = {"schema_version": 1, "product": "amplifier-unified", "version": "0.134.0",
                 "source": "a" * 40, "target": "windows-x86_64", "python": "python/python.exe",
                 "files": [{"path": name, "sha256": hashlib.sha256(body).hexdigest(),
                            "size": len(body), "mode": 0o644} for name, body in bodies.items()]}
        raw = json.dumps(value).encode()
        digest = hashlib.sha256(raw).hexdigest()

        def archive(name, *, damaged=False):
            path = parent / name
            with zipfile.ZipFile(native(path), "w") as package:
                package.writestr(bundles.MANIFEST, raw)
                for name, body in bodies.items():
                    package.writestr(name, b"!" + body[1:] if damaged and name == member else body)
            return path, hashlib.sha256(native(path).read_bytes()).hexdigest()

        sealed, sealed_hash = archive("source.zip")
        source, copied = parent / "extracted", parent / "copied"
        result = bundles.stage_archive(sealed, source, expected_archive_sha256=sealed_hash,
                                      expected_sha256=digest, target=value["target"])
        assert result["directory"] == str(source)
        assert result["python"] == str(source / value["python"])
        assert bundles.validate_archive(sealed, expected_archive_sha256=sealed_hash,
                                        expected_sha256=digest, target=value["target"]) == value
        assert bundles.validate_bundle(source, expected_sha256=digest) == value
        assert bundles.manifest_digest(source) == digest
        before = bundles.repair_snapshot(source, expected_sha256=digest, target=value["target"])
        result = bundles.stage_bundle(source, copied, expected_sha256=digest, target=value["target"])
        assert result["directory"] == str(copied)
        assert result["python"] == str(copied / value["python"])
        assert native(copied / member).read_bytes() == bodies[member]
        assert bundles.validate_bundle(copied, expected_sha256=digest) == value
        with pytest.raises(FileExistsError):
            bundles.stage_bundle(source, copied, expected_sha256=digest, target=value["target"])

        damaged, damaged_hash = archive("damaged.zip", damaged=True)
        failed_verify = parent / "failed-verification"
        with pytest.raises(ValueError, match="differs from its release inventory"):
            bundles.stage_archive(damaged, failed_verify, expected_archive_sha256=damaged_hash,
                                  expected_sha256=digest, target=value["target"])
        assert not native(failed_verify).exists()

        failed_extract = parent / "cancelled-extraction"

        def cancel_after_long_file_created():
            if native(failed_extract / member).is_file():
                raise InterruptedError("cancel after creating the long member")

        with pytest.raises(InterruptedError, match="long member"):
            bundles.stage_archive(sealed, failed_extract, expected_archive_sha256=sealed_hash,
                                  expected_sha256=digest, target=value["target"],
                                  check_cancelled=cancel_after_long_file_created)
        assert not native(failed_extract).exists()

        failed_copy = parent / "failed-copy"
        copy = shutil.copyfileobj

        def corrupt_copy(incoming, outgoing, **kwargs):
            copy(incoming, outgoing, **kwargs)
            if str(outgoing.name).endswith("value.bin"):
                outgoing.write(b"changed during copy")

        with monkeypatch.context() as patch:
            patch.setattr(bundles.shutil, "copyfileobj", corrupt_copy)
            with pytest.raises(ValueError, match="differs from its release inventory"):
                bundles.stage_bundle(source, failed_copy, expected_sha256=digest, target=value["target"])
        assert not native(failed_copy).exists()
        assert bundles.repair_snapshot(source, expected_sha256=digest, target=value["target"]) == before
        assert bundles.repair_snapshot(copied, expected_sha256=digest, target=value["target"]) == before
        assert hashlib.sha256(native(sealed).read_bytes()).hexdigest() == sealed_hash
        assert native(control).read_bytes() == b"owned path-limit control"
    finally:
        shutil.rmtree(native(root))
        assert not root.exists()


@pytest.mark.parametrize("changed", [False, True])
def test_archive_verification_streams_long_members_without_extracting(tmp_path, monkeypatch, changed):
    # The actual complete Windows source member exceeded MAX_PATH only after
    # adding the producer's temporary verification directory. No such directory
    # is needed to verify an unchanged ZIP that the container embeds verbatim.
    name = ("runtime/sources/38b8b20e92cb538971d57740/.amplifier/evaluations/tasks/"
            "01-evaluate-amplifier-bundle/workspace/amplifier-bundle-crusty-reminder/"
            "modules/hooks-crusty-reminder/amplifier_module_hooks_crusty_reminder/__init__.py")
    source, value, _ = fixture_bundle(tmp_path)
    body = b"a" * (2 * 1024 * 1024) + b"last chunk"
    value["files"].append({"path": name, "size": len(body), "mode": 0o644,
                           "sha256": hashlib.sha256(body).hexdigest()})
    raw = json.dumps(value).encode()
    archive = tmp_path / "host.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(bundles.MANIFEST, raw)
        package.write(source / value["python"], value["python"])
        package.writestr(name, body[:-1] + b"!" if changed else body)
    before = set(tmp_path.rglob("*"))
    monkeypatch.setattr(bundles, "_stage_directory", lambda *a: pytest.fail("verification must not extract"))
    args = dict(expected_archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                expected_sha256=hashlib.sha256(raw).hexdigest(), target=value["target"])
    if changed:
        with pytest.raises(ValueError, match="differs from its release inventory"):
            bundles.validate_archive(archive, **args)
    else:
        assert bundles.validate_archive(archive, **args) == value
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("failure", ["hash", "manifest", "target", "extra", "link", "parent"])
def test_archive_verification_keeps_identity_inventory_and_kind_checks(tmp_path, failure):
    source, value, digest = fixture_bundle(tmp_path)
    archive = tmp_path / "host.zip"
    if failure == "parent":
        value["files"].append({"path": "python", "size": 1, "mode": 0o644,
                               "sha256": hashlib.sha256(b"x").hexdigest()})
        (source / bundles.MANIFEST).write_text(json.dumps(value))
        digest = bundles.manifest_digest(source)
    extras = [("extra", b"x")] if failure == "extra" else [("python", b"x")] if failure == "parent" else []
    archive_hash = archive_bundle(source, archive, extras)
    if failure == "link":
        with zipfile.ZipFile(archive, "w") as package:
            package.write(source / bundles.MANIFEST, bundles.MANIFEST)
            info = zipfile.ZipInfo(value["python"])
            info.external_attr = (stat.S_IFLNK | 0o755) << 16
            package.writestr(info, (source / value["python"]).read_bytes())
        archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        bundles.validate_archive(archive,
            expected_archive_sha256="0" * 64 if failure == "hash" else archive_hash,
            expected_sha256="0" * 64 if failure == "manifest" else digest,
            target="windows-x86_64" if failure == "target" else value["target"])


def test_archive_stream_cancellation_closes_current_member(tmp_path, monkeypatch):
    source, value, digest = fixture_bundle(tmp_path)
    archive = tmp_path / "host.zip"
    archive_hash = archive_bundle(source, archive)
    opened = []
    original = zipfile.ZipFile.open

    def open_member(package, name, *args, **kwargs):
        stream = original(package, name, *args, **kwargs)
        if name == value["python"]:
            opened.append(stream)
        return stream

    def cancel():
        if opened:
            raise InterruptedError("cancelled during member verification")

    monkeypatch.setattr(zipfile.ZipFile, "open", open_member)
    with pytest.raises(InterruptedError, match="member verification"):
        bundles.validate_archive(archive, expected_archive_sha256=archive_hash,
            expected_sha256=digest, target=value["target"], check_cancelled=cancel)
    assert len(opened) == 1 and opened[0].closed
    assert bundles._digest(archive) == archive_hash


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

    def digest(path, *, check_cancelled=None):
        nonlocal active, maximum, starts
        with lock:
            starts += 1
            ordinal = starts
            active += 1
            maximum = max(maximum, active)
        try:
            if ordinal <= 2:
                first_pair.wait(timeout=5)
            result = original(path, check_cancelled=check_cancelled)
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
    monkeypatch.setattr(bundles.os, "walk", lambda folder, **k: [(str(folder), [], list(wanted))])
    second_started, first_failed = threading.Event(), threading.Event()
    release_second, finished = threading.Event(), threading.Event()
    starts, errors = [], []

    def verify(path, entry, *, check_cancelled=None):
        assert check_cancelled is None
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
    monkeypatch.setattr(bundles.os, "walk", lambda folder, **k: [(str(folder), [], ["first", "unlisted"])])
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def verify(path, entry, *, check_cancelled=None):
        assert check_cancelled is None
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
    expected = "first member failed" if reader_fails else "Bundle contains an unlisted file: unlisted"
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


@pytest.mark.parametrize("cancel_after_reads", [None, 0, 1, 2])
def test_checked_hash_stops_at_a_chunk_boundary_and_closes_its_input(
        tmp_path, monkeypatch, cancel_after_reads):
    path = tmp_path / "large-member"
    body = b"a" * (2 * 1024 * 1024) + b"last bytes"
    path.write_bytes(body)
    opened, reads = [], []
    cancelled = threading.Event()
    if cancel_after_reads == 0:
        cancelled.set()
    original_open = Path.open

    class Reader:
        def __init__(self, stream):
            self.stream = stream
            opened.append(stream)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def read(self, size):
            reads.append(size)
            value = self.stream.read(size)
            if len(reads) == cancel_after_reads:
                cancelled.set()
            return value

    def checked_open(current, *args, **kwargs):
        stream = original_open(current, *args, **kwargs)
        return Reader(stream) if current == bundles._io_path(path) else stream

    def check_cancelled():
        if cancelled.is_set():
            raise InterruptedError("hash cancelled")

    monkeypatch.setattr(Path, "open", checked_open)
    if cancel_after_reads is None:
        assert bundles._digest(path, check_cancelled=check_cancelled) == hashlib.sha256(body).hexdigest()
        assert len(reads) == 4  # Three bounded pieces and EOF.
    else:
        with pytest.raises(InterruptedError, match="hash cancelled"):
            bundles._digest(path, check_cancelled=check_cancelled)
        assert len(reads) == cancel_after_reads
    assert all(size == 1024 * 1024 for size in reads)
    assert len(opened) == 1 and opened[0].closed
    with original_open(path, "rb") as stream:
        assert stream.read() == body


@pytest.mark.parametrize("cancel_after_reads", [None, 0, 1, 2])
def test_checked_copy_does_not_write_the_chunk_that_observed_cancellation(cancel_after_reads):
    body = b"b" * (2 * 1024 * 1024) + b"last bytes"
    reads = []
    cancelled = threading.Event()
    if cancel_after_reads == 0:
        cancelled.set()

    class Incoming(io.BytesIO):
        def read(self, size):
            reads.append(size)
            value = super().read(size)
            if len(reads) == cancel_after_reads:
                cancelled.set()
            return value

    def check_cancelled():
        if cancelled.is_set():
            raise InterruptedError("copy cancelled")

    incoming, outgoing = Incoming(body), io.BytesIO()
    if cancel_after_reads is None:
        bundles._copy_member(incoming, outgoing, len(body), check_cancelled=check_cancelled)
        assert outgoing.getvalue() == body
        assert len(reads) == 4
    else:
        with pytest.raises(InterruptedError, match="copy cancelled"):
            bundles._copy_member(incoming, outgoing, len(body), check_cancelled=check_cancelled)
        assert len(reads) == cancel_after_reads
        assert outgoing.getvalue() == body[:max(0, cancel_after_reads - 1) * 1024 * 1024]
    assert all(size == 1024 * 1024 for size in reads)


def test_checked_copy_retains_declared_size_refusal_before_writing_excess():
    body = b"c" * (1024 * 1024) + b"excess"
    outgoing = io.BytesIO()
    with pytest.raises(ValueError, match="exceeds its declared size"):
        bundles._copy_member(io.BytesIO(body), outgoing, 1024 * 1024, check_cancelled=lambda: None)
    assert outgoing.getvalue() == body[:1024 * 1024]


@pytest.mark.parametrize("outcome", ["cancel", "first-reader-error", "cleanup-error"])
def test_archive_cancellation_joins_real_readers_before_waiting_for_owned_cleanup(
        tmp_path, monkeypatch, outcome):
    source, value, _ = fixture_bundle(tmp_path)
    for name in ("second", "third"):
        path = source / name
        path.write_bytes(name.encode())
        path.chmod(0o644)
        value["files"].append({"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                               "size": path.stat().st_size, "mode": 0o644})
    (source / bundles.MANIFEST).write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)
    source_before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    archive = tmp_path / "host.zip"
    archive_hash = archive_bundle(source, archive)
    destination = tmp_path / "stage"
    kept = tmp_path / "kept"
    kept.write_bytes(b"unrelated installation")
    first, second = destination / value["python"], destination / "second"
    started = {first: threading.Event(), second: threading.Event()}
    opened_paths = {bundles._io_path(path): path for path in started}
    releases = {first: threading.Event(), second: threading.Event()}
    first_read_finished, cleanup_started = threading.Event(), threading.Event()
    release_cleanup, finished, cancelled = threading.Event(), threading.Event(), threading.Event()
    opened, errors, cleaned = [], [], []
    original_open, original_members, original_remove = Path.open, bundles._members, bundles.shutil.rmtree

    class Reader:
        def __init__(self, path, stream):
            self.path, self.stream = path, stream
            opened.append((path, stream))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def read(self, size):
            started[self.path].set()
            assert releases[self.path].wait(10), "test did not release its owned reader"
            try:
                if self.path == first and outcome == "first-reader-error":
                    raise OSError("first member read failed")
                return self.stream.read(size)
            finally:
                if self.path == first:
                    first_read_finished.set()

    def checked_open(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        return Reader(opened_paths[path], stream) if path in opened_paths and args == ("rb",) else stream

    def ordered_members(folder, wanted):
        if folder == destination:
            for name in (value["python"], "second", "third"):
                yield name, folder / name, wanted[name]
        else:
            yield from original_members(folder, wanted)

    def check_cancelled():
        if cancelled.is_set():
            raise InterruptedError("preparation cancelled")

    def remove(path):
        assert path == bundles._io_path(destination)
        assert len(opened) == 2 and all(stream.closed for _, stream in opened)
        cleaned.append(destination)
        cleanup_started.set()
        assert release_cleanup.wait(10), "test did not release its owned cleanup"
        if outcome == "cleanup-error":
            raise PermissionError("owned stage cleanup refused")
        original_remove(path)

    def stage():
        try:
            bundles.stage_archive(archive, destination, expected_archive_sha256=archive_hash,
                                  expected_sha256=digest, target=value["target"],
                                  check_cancelled=check_cancelled)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    monkeypatch.setattr(Path, "open", checked_open)
    monkeypatch.setattr(bundles, "_members", ordered_members)
    monkeypatch.setattr(bundles.shutil, "rmtree", remove)
    caller = threading.Thread(target=stage)
    caller.start()
    try:
        assert all(event.wait(10) for event in started.values())
        cancelled.set()
        releases[first].set()
        assert first_read_finished.wait(10)
        assert not cleanup_started.wait(0.05) and not finished.is_set()
        assert destination.exists()
        releases[second].set()
        assert cleanup_started.wait(10)
        assert not finished.wait(0.05)
    finally:
        for event in releases.values():
            event.set()
        release_cleanup.set()
        caller.join(timeout=10)
    assert not caller.is_alive()
    assert cleaned == [destination] and len(errors) == 1
    if outcome == "cleanup-error":
        assert isinstance(errors[0], PermissionError)
        assert str(errors[0]) == "owned stage cleanup refused"
        assert isinstance(errors[0].__context__, InterruptedError)
        assert destination.exists()  # No successful cleanup or retry is invented.
    elif outcome == "first-reader-error":
        assert isinstance(errors[0], OSError) and str(errors[0]) == "first member read failed"
        assert not destination.exists()
    else:
        assert isinstance(errors[0], InterruptedError) and str(errors[0]) == "preparation cancelled"
        assert not destination.exists()
    assert {path for path, _ in opened} == {first, second}
    assert all(stream.closed for _, stream in opened)
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive_hash
    assert {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()} == source_before
    assert kept.read_bytes() == b"unrelated installation"


def test_validate_bundle_ignores_generated_pycache_for_listed_python_sources(tmp_path):
    import py_compile

    source, value, _ = fixture_bundle(tmp_path)
    module = source / "python/lib/python3.13/encodings/utf_8.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    body = b"VALUE = 'utf-8'\n"
    module.write_bytes(body)
    module.chmod(0o644)
    value["files"].append({
        "path": module.relative_to(source).as_posix(),
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
        "mode": 0o644,
    })
    (source / bundles.MANIFEST).write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)

    cache = module.parent / "__pycache__/utf_8.cpython-313.pyc"
    cache.parent.mkdir(exist_ok=True)
    py_compile.compile(str(module), cfile=str(cache), doraise=True)
    opt_cache = module.parent / "__pycache__/utf_8.cpython-313.opt-1.pyc"
    opt_cache.write_bytes(cache.read_bytes())

    assert bundles.validate_bundle(source, expected_sha256=digest) == value
    assert bundles.repair_snapshot(source, expected_sha256=digest, target=value["target"])["files"] == len(value["files"])


@pytest.mark.parametrize("relative", [
    "unexpected.pyc",
    "python/lib/python3.13/encodings/__pycache__/old.pyc",
    "python/lib/python3.13/encodings/__pycache__/orphan.cpython-313.pyc",
    "python/lib/python3.13/encodings/extra.txt",
])
def test_validate_bundle_rejects_non_matching_unlisted_files_and_names_path(tmp_path, relative):
    source, value, _ = fixture_bundle(tmp_path)
    module = source / "python/lib/python3.13/encodings/utf_8.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    body = b"VALUE = 'utf-8'\n"
    module.write_bytes(body)
    module.chmod(0o644)
    value["files"].append({
        "path": module.relative_to(source).as_posix(),
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
        "mode": 0o644,
    })
    (source / bundles.MANIFEST).write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)

    extra = source / relative
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_bytes(b"unlisted")
    with pytest.raises(ValueError, match=f"Bundle contains an unlisted file: {relative}"):
        bundles.validate_bundle(source, expected_sha256=digest)


@pytest.mark.parametrize("link", ["symbolic", "hard"])
def test_validate_bundle_rejects_linked_pycache_file(tmp_path, link):
    source, value, _ = fixture_bundle(tmp_path)
    module = source / "python/lib/python3.13/encodings/utf_8.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    body = b"VALUE = 'utf-8'\n"
    module.write_bytes(body)
    module.chmod(0o644)
    value["files"].append({
        "path": module.relative_to(source).as_posix(),
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
        "mode": 0o644,
    })
    (source / bundles.MANIFEST).write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)

    outside = tmp_path / "outside.pyc"
    outside.write_bytes(b"outside")
    cache = module.parent / "__pycache__/utf_8.cpython-313.pyc"
    cache.parent.mkdir(exist_ok=True)
    try:
        if link == "symbolic":
            cache.symlink_to(outside)
        else:
            os.link(outside, cache)
    except OSError:
        pytest.skip("filesystem does not permit fixture link creation")
    with pytest.raises(ValueError, match="regular, unlinked"):
        bundles.validate_bundle(source, expected_sha256=digest)


def test_stage_bundle_uses_private_directory_creation_on_windows(tmp_path, monkeypatch):
    from amplifier_web import windows_files

    source, value, digest = fixture_bundle(tmp_path)
    destination = tmp_path / "new"
    created = []

    def fake_create_private(path):
        created.append(Path(path))
        Path(path).mkdir(mode=0o700)

    monkeypatch.setattr(bundles.sys, "platform", "win32")
    monkeypatch.setattr(windows_files, "create_private_directory", fake_create_private)
    staged = bundles.stage_bundle(source, destination, expected_sha256=digest, target=value["target"])
    assert staged["status"] == "staged"
    assert bundles._io_path(destination) in created
    assert len(created) >= 2  # Top-level destination and nested staged subdirectories.

    archive = tmp_path / "bundle.zip"
    archive_hash = archive_bundle(source, archive)
    created.clear()
    archive_dest = tmp_path / "new-from-archive"
    staged_archive = bundles.stage_archive(
        archive, archive_dest, expected_archive_sha256=archive_hash,
        expected_sha256=digest, target=value["target"],
    )
    assert staged_archive["status"] == "staged"
    assert bundles._io_path(archive_dest) in created
    assert len(created) >= 2


def test_create_private_directory_applies_private_security_and_refuses_existing(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from amplifier_web import windows_files

    calls = []
    errors = iter([0, 183])

    class FakeAPI:
        @contextmanager
        def private_security(self, *, directory=False):
            calls.append(("private_security", directory))
            yield windows_files.SECURITY_ATTRIBUTES()

        def CreateDirectoryW(self, target, security_ptr):
            calls.append(("CreateDirectoryW", target, security_ptr is not None))
            err = next(errors)
            if err:
                monkeypatch.setattr(windows_files.C, "get_last_error", lambda: err, raising=False)
                return 0
            os.mkdir(target, 0o700)
            return 1

    monkeypatch.setattr(windows_files.sys, "platform", "win32")
    monkeypatch.setattr(windows_files, "_API", FakeAPI)
    target = tmp_path / "owned-new"
    windows_files.create_private_directory(target)
    assert target.is_dir()
    assert calls[0] == ("private_security", True)
    assert calls[1][0] == "CreateDirectoryW" and calls[1][2] is True
    with pytest.raises(FileExistsError):
        windows_files.create_private_directory(target)


def test_extract_archive_and_stage_bundle_create_each_unique_directory_once(tmp_path, monkeypatch):
    source, value, _ = fixture_bundle(tmp_path)
    extra_files = {
        "python/lib/pkg/sub/a.txt": b"a",
        "python/lib/pkg/sub/b.txt": b"b",
        "python/lib/pkg/sub/c.txt": b"c",
        "python/lib/pkg/other/d.txt": b"d",
        "python/lib/pkg/other/e.txt": b"e",
        "python/lib/pkg/root.txt": b"r",
    }
    for rel, body in extra_files.items():
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        path.chmod(0o644)
        value["files"].append({
            "path": rel,
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
            "mode": 0o644,
        })
    (source / "bundle.json").write_text(json.dumps(value))
    digest = bundles.manifest_digest(source)
    archive = tmp_path / "host.zip"
    archive_sha = archive_bundle(source, archive)

    original = bundles._create_stage_dir
    created = []

    def record(path):
        created.append(Path(path))
        return original(path)

    monkeypatch.setattr(bundles, "_create_stage_dir", record)

    archive_dest = tmp_path / "staged-archive"
    bundles.stage_archive(archive, archive_dest, expected_archive_sha256=archive_sha,
                          expected_sha256=digest, target="linux-aarch64")
    # Every unique directory (root + nested ancestors) is created exactly once,
    # never repeated for sibling files or double-attempted via FileNotFoundError.
    assert len(created) == len(set(created))
    assert archive_dest in created
    assert (archive_dest / "python/lib/pkg/sub") in created
    assert (archive_dest / "python/lib/pkg/other") in created

    created.clear()
    bundle_dest = tmp_path / "staged-bundle"
    bundles.stage_bundle(source, bundle_dest, expected_sha256=digest, target="linux-aarch64")
    assert len(created) == len(set(created))
    assert bundle_dest in created
    assert (bundle_dest / "python/lib/pkg/sub") in created

    # Ancestor walk guard rejects paths outside the owned stage root.
    with pytest.raises(ValueError, match="escaped its owned root"):
        bundles._ensure_stage_directory(tmp_path / "outside", bundle_dest, {bundle_dest})
