"""Verify and stage complete host payloads without a package manager or network.

This is preparation, not host activation. The existing lifecycle owner must
qualify and activate a staged payload. A digest supplied by release delivery is
required for staging; a self-authored inventory is not publication evidence.
"""
from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import zipfile

TARGETS = frozenset(f"{system}-{arch}" for system in ("darwin", "linux", "windows")
                    for arch in ("aarch64", "x86_64"))
MANIFEST = "bundle.json"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_FILES = 200_000
_PYCACHE_RE = re.compile(r"(.+)\.cpython-\d+(?:\.opt-[12])?\.pyc")


def is_generated_bytecode(relative, listed):
    """Return True for a PEP 3147 __pycache__/*.pyc file belonging to a listed .py file."""
    path = PurePosixPath(relative)
    if path.parent.name != "__pycache__":
        return False
    match = _PYCACHE_RE.fullmatch(path.name)
    if match is None:
        return False
    source = (path.parent.parent / f"{match.group(1)}.py").as_posix()
    return source in listed


def _io_path(path):
    """Use Windows' long-path form only for I/O, never payload identities."""
    path = Path(path)
    if os.name != "nt":
        return path
    value = str(path.absolute())
    if value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate bundle manifest key")
        result[key] = value
    return result


def _path(value):
    if (not isinstance(value, str) or not value or "\\" in value or ":" in value
            or "\x00" in value or value.startswith("/")
            or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in value.split("/"))):
        raise ValueError("Invalid bundle member path")
    # Keep names usable by the Windows installer, including when built elsewhere.
    if any(part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3",
            "COM4", "COM5", "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
            "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"} for part in value.split("/")):
        raise ValueError("Reserved bundle member path")
    return PurePosixPath(value)


def _regular(path):
    info = _io_path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Bundle members must be regular, unlinked files")
    return info


def _digest(path, *, check_cancelled=None):
    _regular(path)
    with _io_path(path).open("rb") as stream:
        if check_cancelled is None:
            return hashlib.file_digest(stream, "sha256").hexdigest()
        digest = hashlib.sha256()
        while True:
            check_cancelled()
            chunk = stream.read(1024 * 1024)
            check_cancelled()
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)


def _copy_member(incoming, outgoing, size, *, check_cancelled=None):
    count = 0
    while True:
        if check_cancelled is not None:
            check_cancelled()
        chunk = incoming.read(1024 * 1024)
        if check_cancelled is not None:
            check_cancelled()
        if not chunk:
            return
        count += len(chunk)
        if count > size:
            raise ValueError("Archive member exceeds its declared size")
        outgoing.write(chunk)


def manifest_digest(folder):
    return _digest(Path(folder) / MANIFEST)


def repair_snapshot(folder, *, expected_sha256, target):
    """Observe known damaged release files without treating them as runnable.

    The installation owner must first check its private qualification. Its
    exact official manifest stays required. Known files may be missing or
    changed; links, hardlinks and unlisted files remain refused.
    """
    folder = Path(folder)
    if _io_path(folder).is_symlink() or not _io_path(folder).is_dir():
        raise ValueError("The previous payload is not an owned directory.")
    manifest = folder / MANIFEST
    if _regular(manifest).st_size > MAX_MANIFEST_BYTES:
        raise ValueError("The previous payload manifest exceeds its bound.")
    raw = _io_path(manifest).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("The previous payload manifest changed.")
    value = json.loads(raw, object_pairs_hook=_object)
    if (not isinstance(value, dict) or target not in TARGETS or value.get("target") != target
            or not isinstance(value.get("files"), list) or not 0 < len(value["files"]) <= MAX_FILES):
        raise ValueError("The previous payload inventory is invalid.")
    wanted = {str(_path(row["path"])): row for row in value["files"]}
    observed, total = [], 0
    for name, path, _ in _members(folder, wanted):
        info = _regular(path)
        total += info.st_size
        if total > 8 * 1024 ** 3:
            raise ValueError("The previous payload exceeds its repair bound.")
        observed.append((name, info.st_size, stat.S_IMODE(info.st_mode), _digest(path)))
    if manifest_digest(folder) != expected_sha256:
        raise ValueError("The previous payload manifest changed during inspection.")
    raw = json.dumps(sorted(observed), sort_keys=True, separators=(",", ":")).encode()
    return {"sha256": hashlib.sha256(raw).hexdigest(), "files": len(observed), "bytes": total}


def _bundle_error(message, reason):
    """Attach a closed, path-free diagnostic reason code to a bundle ValueError."""
    error = ValueError(message)
    error.diagnostic_facts = {"reason": reason}
    return error


def load_manifest(folder, *, expected_sha256=None, target=None, check_cancelled=None):
    """Verify the bundle directory, manifest digest and inventory schema without hashing payload files."""
    folder = Path(folder).absolute()
    if _io_path(folder).is_symlink() or not _io_path(folder).is_dir():
        raise _bundle_error("Bundle must be a real directory", "bundle-manifest-mismatch")
    manifest = folder / MANIFEST
    if _regular(manifest).st_size > MAX_MANIFEST_BYTES:
        raise _bundle_error("Bundle manifest is too large", "bundle-manifest-mismatch")
    raw = _io_path(manifest).read_bytes()
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or not re.fullmatch("[a-f0-9]{64}", expected_sha256):
            raise _bundle_error("Invalid selected bundle digest", "bundle-manifest-mismatch")
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise _bundle_error("Bundle differs from the selected release", "bundle-manifest-mismatch")
    value = json.loads(raw, object_pairs_hook=_object)
    wanted = _bundle_inventory(value, target=target, check_cancelled=check_cancelled)
    return value, wanted


def validate_bundle(folder, *, expected_sha256=None, target=None, check_cancelled=None):
    """Check the full inventory, platform, interpreter and supplied release hash."""
    folder = Path(folder).absolute()
    value, wanted = load_manifest(folder, expected_sha256=expected_sha256, target=target,
                                  check_cancelled=check_cancelled)
    seen = _verify_members(folder, wanted, check_cancelled=check_cancelled)
    if seen != wanted.keys():
        raise _bundle_error("Bundle is missing release files", "bundle-missing-file")
    return value


def _members(folder, wanted):
    folder = Path(folder)
    root = _io_path(folder)
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in dirs:
            if (Path(directory) / name).is_symlink():
                raise _bundle_error("Bundle cannot contain directory links", "bundle-unlisted-file")
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if relative == MANIFEST:
                continue
            entry = wanted.get(relative)
            if entry is None:
                if is_generated_bytecode(relative, wanted):
                    _regular(folder / relative)
                    continue
                raise _bundle_error(f"Bundle contains an unlisted file: {relative}", "bundle-unlisted-file")
            yield relative, folder / relative, entry


def _verify_member(path, entry, *, check_cancelled=None):
    info = _regular(path)
    if info.st_size != entry["size"] or _digest(path, check_cancelled=check_cancelled) != entry["sha256"]:
        raise _bundle_error("Bundle file differs from its release inventory", "bundle-file-modified")
    if os.name != "nt" and stat.S_IMODE(info.st_mode) != entry["mode"]:
        raise _bundle_error("Bundle file mode differs from its release inventory", "bundle-file-modified")


def _verify_members(folder, wanted, *, check_cancelled=None):
    seen, pending = set(), deque()

    def settle_first():
        relative, future = pending.popleft()
        future.result()
        seen.add(relative)

    # Keep only two reads outstanding, not one future per manifest entry. The
    # executor joins both readers on every exit, including a traversal failure.
    # This synchronous owner never leaves file work behind for cleanup to race.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="bundle-verify") as readers:
        members = iter(_members(folder, wanted))
        while True:
            try:
                if check_cancelled is not None:
                    check_cancelled()
                relative, path, entry = next(members)
            except StopIteration:
                break
            except BaseException:
                # A preceding member's failure still wins over a later walk,
                # link or inventory failure, just as in the serial reader.
                while pending:
                    settle_first()
                raise
            pending.append((relative, readers.submit(_verify_member, path, entry,
                                                     check_cancelled=check_cancelled)))
            if len(pending) == 2:
                settle_first()
        while pending:
            settle_first()
    return seen


def _bundle_inventory(value, *, target=None, check_cancelled=None):
    """Validate identity and member declarations without reading payload bytes."""
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1 or value.get("product") != "amplifier-unified"
            or value.get("target") not in TARGETS
            or not isinstance(value.get("version"), str) or not re.fullmatch(r"\d+\.\d+\.\d+", value["version"])
            or not isinstance(value.get("source"), str) or not re.fullmatch("[a-f0-9]{40}", value["source"])):
        raise ValueError("Invalid host bundle identity")
    if target is not None and (target not in TARGETS or value["target"] != target):
        raise ValueError("Host bundle targets a different platform")
    python = str(_path(value.get("python")))
    expected_python = "python/python.exe" if value["target"].startswith("windows-") else "python/bin/python3.13"
    if python != expected_python:
        raise ValueError("Unexpected private interpreter path")
    files = value.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise ValueError("Invalid bundle inventory")
    # Linux's private Python includes case-distinct terminfo entries. Keep their
    # exact names; Mac and Windows payloads must also work on case-insensitive
    # volumes, irrespective of the system that is validating the package.
    member_key = (lambda name: name) if value["target"].startswith("linux-") else str.casefold
    wanted, identities = {}, set()
    for entry in files:
        if check_cancelled is not None:
            check_cancelled()
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256", "size", "mode"}:
            raise ValueError("Invalid bundle inventory entry")
        name = str(_path(entry["path"]))
        identity = member_key(name)
        if identity == member_key(MANIFEST) or identity in identities:
            raise ValueError("Duplicate or reserved bundle member")
        identities.add(identity)
        if (type(entry["size"]) is not int or entry["size"] < 0
                or type(entry["mode"]) is not int or entry["mode"] not in {0o400, 0o444, 0o600, 0o644, 0o700, 0o755}
                or not isinstance(entry["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", entry["sha256"])):
            raise ValueError("Invalid bundle file facts")
        wanted[name] = entry
    if python not in wanted or (not value["target"].startswith("windows-") and not wanted[python]["mode"] & 0o100):
        raise ValueError("Bundle has no executable private interpreter")
    return wanted


def _create_stage_dir(path):
    """Create one private staging directory, enforcing TokenUser ownership on Windows."""
    target = _io_path(path)
    if sys.platform == "win32":
        from .windows_files import create_private_directory
        create_private_directory(target)
    else:
        target.mkdir(mode=0o700)


def _stage_directory(path, root):
    """Create each ancestor privately, only inside the newly owned stage."""
    if path == root:
        return
    try:
        _create_stage_dir(path)
    except FileNotFoundError:
        # mkdir(parents=True) does not apply its mode to intermediate parents.
        _stage_directory(path.parent, root)
        _create_stage_dir(path)
    except FileExistsError:
        if not _io_path(path).is_dir() or _io_path(path).is_symlink():
            raise


def _ensure_stage_directory(path, root, created):
    """Create each uncached ancestor parent-first, only inside the newly owned stage."""
    if path in created:
        return
    missing, current = [], path
    while current not in created:
        if current == root:
            created.add(root)
            break
        parent = current.parent
        if parent == current:
            raise ValueError("Staging directory escaped its owned root")
        missing.append(current)
        current = parent
    for directory in reversed(missing):
        _stage_directory(directory, root)
        created.add(directory)


def stage_bundle(source, destination, *, expected_sha256, target, on_created=None):
    """Copy a verified payload into a new owned stage; never touch a live host."""
    if expected_sha256 is None:
        raise ValueError("Staging requires the selected release digest")
    value = validate_bundle(source, expected_sha256=expected_sha256, target=target)
    source, destination = Path(source).absolute(), Path(destination).absolute()
    if destination == source or source in destination.parents:
        raise ValueError("Staging destination cannot be inside the source bundle")
    if _io_path(destination.parent).resolve() != _io_path(destination.parent):
        raise ValueError("Staging parent cannot contain links")
    _create_stage_dir(destination)  # No existing directory is ever reused or removed.
    created = {destination}
    handed_off = False
    try:
        if on_created is not None:
            on_created(destination)
            handed_off = True
        for entry in value["files"]:
            relative = _path(entry["path"])
            output = destination / relative
            _ensure_stage_directory(output.parent, destination, created)
            with _io_path(source / relative).open("rb") as incoming, _io_path(output).open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            _io_path(output).chmod(entry["mode"])
        with _io_path(destination / MANIFEST).open("xb") as output:
            output.write(_io_path(source / MANIFEST).read_bytes())
        # Detect source changes during copying before giving a caller the stage.
        validate_bundle(destination, expected_sha256=expected_sha256, target=target)
    except BaseException:
        if on_created is None:
            shutil.rmtree(_io_path(destination))
        elif not handed_off:
            # Only remove the empty directory we just created; never recursively
            # delete if the callback failed after a directory substitution.
            try:
                os.rmdir(_io_path(destination))
            except OSError:
                pass
        raise
    return {"schema_version": 1, "status": "staged", "version": value["version"],
            "source": value["source"], "target": target, "manifest_sha256": expected_sha256,
            "directory": str(destination), "python": str(destination / value["python"])}


@contextmanager
def _selected_archive(archive, *, expected_archive_sha256, expected_sha256, target,
                      check_cancelled=None):
    """One archive identity and inventory reader for verification and staging."""
    archive = Path(archive).absolute()
    for checksum in (expected_archive_sha256, expected_sha256):
        if not isinstance(checksum, str) or not re.fullmatch("[a-f0-9]{64}", checksum):
            raise ValueError("Archive staging requires both selected release digests")
    if _digest(archive, check_cancelled=check_cancelled) != expected_archive_sha256:
        raise ValueError("Host archive differs from the selected release")
    with zipfile.ZipFile(_io_path(archive)) as package:
        entries = package.infolist()
        if len(entries) > MAX_FILES + 1 or sum(i.file_size for i in entries) > 8 * 1024**3:
            raise ValueError("Host archive exceeds its unpacking limit")
        names = [str(_path(info.filename)) for info in entries]
        if len(set(names)) != len(names) or names.count(MANIFEST) != 1:
            raise ValueError("Host archive has duplicate members or no unique manifest")
        manifest = package.getinfo(MANIFEST)
        if manifest.file_size > MAX_MANIFEST_BYTES:
            raise ValueError("Bundle manifest is too large")
        raw = package.read(manifest)
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError("Archive manifest differs from the selected release")
        value = json.loads(raw, object_pairs_hook=_object)
        wanted = _bundle_inventory(value, target=target, check_cancelled=check_cancelled)
        if set(names) != {*wanted, MANIFEST}:
            raise ValueError("Archive members differ from the release inventory")
        key = (lambda name: name) if target.startswith("linux-") else str.casefold
        members = {key(name) for name in names}
        for name in names:
            if any(key(str(parent)) in members for parent in _path(name).parents):
                raise ValueError("Archive member cannot also be a parent directory")
        for info in entries:
            if check_cancelled is not None:
                check_cancelled()
            kind = stat.S_IFMT(info.external_attr >> 16)
            if info.is_dir() or kind not in (0, stat.S_IFREG):
                raise ValueError("Host archive cannot contain links or special files")
            if info.filename != MANIFEST:
                row = wanted[info.filename]
                if (type(row.get("size")) is not int or row["size"] < 0 or row["size"] != info.file_size
                        or type(row.get("mode")) is not int or row["mode"] not in {0o400, 0o444, 0o600, 0o644, 0o700, 0o755}):
                    raise ValueError("Archive member size or mode differs from its inventory")
        yield package, value, wanted


def validate_archive(archive, *, expected_archive_sha256, expected_sha256, target,
                     check_cancelled=None):
    """Verify every sealed member without creating a second unpacked payload.

    Container producers embed the unchanged ZIP. They need its full byte and
    inventory checks, not a temporary runnable installation or its path limits.
    """
    with _selected_archive(archive, expected_archive_sha256=expected_archive_sha256,
                           expected_sha256=expected_sha256, target=target,
                           check_cancelled=check_cancelled) as (package, value, wanted):
        for name, row in wanted.items():
            digest, size = hashlib.sha256(), 0
            with package.open(name) as incoming:
                while True:
                    if check_cancelled is not None:
                        check_cancelled()
                    chunk = incoming.read(1024 * 1024)
                    if check_cancelled is not None:
                        check_cancelled()
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > row["size"]:
                        raise ValueError("Archive member exceeds its declared size")
                    digest.update(chunk)
            if size != row["size"] or digest.hexdigest() != row["sha256"]:
                raise ValueError("Bundle file differs from its release inventory")
    return value


def _extract_archive(archive, destination, *, expected_archive_sha256, expected_sha256, target,
                     check_cancelled=None):
    """Extract selected members; the caller verifies the completed payload before use.

    Composition adds the application before that verification. Keeping extraction
    here lets both callers enforce the same archive/path limits without hashing
    every runtime member once before composition and again immediately afterward.
    """
    destination = Path(destination).absolute()
    with _selected_archive(archive, expected_archive_sha256=expected_archive_sha256,
                           expected_sha256=expected_sha256, target=target,
                           check_cancelled=check_cancelled) as (package, value, wanted):
        if _io_path(destination.parent).resolve() != _io_path(destination.parent):
            raise ValueError("Staging parent cannot contain links")
        _create_stage_dir(destination)
        created = {destination}
        try:
            for info in package.infolist():
                if check_cancelled is not None:
                    check_cancelled()
                path = destination / _path(info.filename)
                _ensure_stage_directory(path.parent, destination, created)
                with package.open(info) as incoming, _io_path(path).open("xb") as outgoing:
                    _copy_member(incoming, outgoing, info.file_size, check_cancelled=check_cancelled)
                _io_path(path).chmod(0o644 if info.filename == MANIFEST else wanted[info.filename]["mode"])
        except BaseException:
            shutil.rmtree(_io_path(destination))
            raise
    return value


def stage_archive(archive, destination, *, expected_archive_sha256, expected_sha256, target,
                  check_cancelled=None):
    """Expand and verify a complete sealed release payload before returning it."""
    destination = Path(destination).absolute()
    _extract_archive(archive, destination, expected_archive_sha256=expected_archive_sha256,
                     expected_sha256=expected_sha256, target=target, check_cancelled=check_cancelled)
    try:
        checked = validate_bundle(destination, expected_sha256=expected_sha256, target=target,
                                  check_cancelled=check_cancelled)
    except BaseException:
        shutil.rmtree(_io_path(destination))
        raise
    return {"schema_version": 1, "status": "staged", "version": checked["version"],
            "source": checked["source"], "target": target, "manifest_sha256": expected_sha256,
            "archive_sha256": expected_archive_sha256, "directory": str(destination),
            "python": str(destination / checked["python"])}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify or stage a complete Amplifier host package")
    parser.add_argument("operation", choices=("verify", "stage"))
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--target", choices=sorted(TARGETS), required=True)
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args(argv)
    if args.operation == "stage":
        if args.destination is None:
            parser.error("stage requires --destination")
        result = stage_bundle(args.bundle, args.destination, expected_sha256=args.sha256, target=args.target)
    else:
        result = validate_bundle(args.bundle, expected_sha256=args.sha256, target=args.target)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
