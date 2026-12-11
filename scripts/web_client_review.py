"""Offline, wheel-only assembly of an explicitly selected unpublished client.

No client code is executed. Only the clean, pinned Unified source supplies the
Python build backend. Input hashes are custody facts, not public acceptance or
compatibility proof. Outputs are new, private directories, never release staging.
"""
from __future__ import annotations

import base64
import csv
from email.parser import Parser
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

from public_client_guard import policy
from frontend_build_artifact import git, regular_tree, safe_path

KIND = "unified-unpublished-review"
MAX_BYTES = 256 * 1024 * 1024
MAX_WHEEL_FILES = 10_000
MAX_WHEEL_MEMBER_BYTES = 128 * 1024 * 1024
MAX_WHEEL_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_WHEEL_METADATA_BYTES = 4 * 1024 * 1024
MAX_PROVENANCE_BYTES = 16 * 1024 * 1024
ASSEMBLER = ("scripts/web_client_review.py", "scripts/web_client_build.py",
             "scripts/public_client_guard.py", "amplifier_web/review_mode.py",
             "scripts/frontend_build_artifact.py", "scripts/release.py")
DELTA = ["pyproject.toml:version", "amplifier_web/__init__.py:__version__",
         "amplifier_web/static/**", "amplifier_web/review-source.json",
         "amplifier_web/review/**"]


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def full_hash(value, length):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{" + str(length) + "}", value):
        raise ValueError("Expected a full immutable hash")
    return value


def unlinked(path):
    path = Path(os.path.abspath(path))
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError("Review input/output paths must not contain links")
    return path


def read_once(path, *, limit=MAX_BYTES):
    """Bound reads; reject special files and all symlink parents before opening."""
    path = unlinked(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
        raise ValueError("Expected a bounded regular, unlinked review input")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size) != (before.st_dev, before.st_ino, before.st_size):
            raise ValueError("Review input changed while opening")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if len(data) > limit or (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("Review input changed while reading")
    return data


def inventory(files):
    return {name: policy.digest(data) for name, data in sorted(files.items())}


def freeze(folder):
    folder = unlinked(folder)
    paths = regular_tree(folder)
    files = {name: read_once(path) for name, path in paths}
    if sum(map(len, files.values())) > MAX_BYTES:
        raise ValueError("Review input exceeds total size limit")
    # Readers never return mutable paths to the build step.
    if [name for name, _ in regular_tree(folder)] != list(files):
        raise ValueError("Review input inventory changed during capture")
    return files


def server_source(root, expected):
    """Export only exact committed Git blobs; never copy ignored local state."""
    root = unlinked(root)
    identity = {key: git(root, "rev-parse", ref).decode().strip()
                for key, ref in (("revision", "HEAD"), ("tree", "HEAD^{tree}"))}
    if identity != expected:
        raise ValueError("Unified source commit/tree differs from descriptor")
    if any(row[:1] != b"H" for row in git(root, "ls-files", "-v", "-z").split(b"\0") if row):
        raise ValueError("Source index flags hide inputs")
    git(root, "diff", "--exit-code", "HEAD", "--")
    if git(root, "ls-files", "--others", "--exclude-standard", "-z"):
        raise ValueError("Review assembly requires clean committed Unified source")
    files, modes = {}, {}
    for row in git(root, "ls-tree", "-r", "-z", "HEAD").split(b"\0"):
        if not row:
            continue
        meta, raw_name = row.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        name = raw_name.decode()
        safe_path(name)
        if mode not in {"100644", "100755"} or kind != "blob":
            raise ValueError("Review source must contain regular Git files only")
        content = read_once(root / name)
        if hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest() != oid:
            raise ValueError("Unified working bytes differ from pinned source: " + name)
        files[name], modes[name] = content, mode
    if git(root, "rev-parse", "HEAD").decode().strip() != identity["revision"]:
        raise ValueError("Unified source changed during capture")
    if policy.STAMP in files or "amplifier_web/release-source.json" in files:
        raise ValueError("Source already contains a package provenance stamp")
    return files, modes


def original_pairing(value):
    """Validate the producer's declaration without conflating its source facts."""
    if (not isinstance(value, dict)
            or set(value) != {"repository", "revision", "transport", "qualification"}
            or value["repository"] != "https://github.com/microsoft/amplifier-unified"
            or value["transport"] != "current-http-sse"
            or value["qualification"] != "unqualified"):
        raise ValueError("Invalid original pairedServer declaration")
    full_hash(value["revision"], 40)


def descriptor_shape(descriptor):
    required = {"schema", "kind", "client", "componentSha256", "files", "build",
                "toolchain", "sharedLock", "originalPairedServer", "server", "assembler",
                "allowedPackagingDelta"}
    if (not isinstance(descriptor, dict) or set(descriptor) != required
            or type(descriptor["schema"]) is not int or descriptor["schema"] != 1
            or descriptor["kind"] != KIND
            or descriptor["allowedPackagingDelta"] != DELTA):
        raise ValueError("Unsupported review descriptor")
    client = descriptor["client"]
    if (not isinstance(client, dict) or set(client) != {"repository", "revision", "tree", "inputsSha256"}
            or client["repository"] != "https://github.com/microsoft/amplifier-client-web"):
        raise ValueError("Expected canonical client source identity")
    for field, length in (("revision", 40), ("tree", 40), ("inputsSha256", 64)):
        full_hash(client[field], length)
    if not isinstance(descriptor["server"], dict) or set(descriptor["server"]) != {"revision", "tree"}:
        raise ValueError("Expected exact Unified source identity")
    for field in ("revision", "tree"):
        full_hash(descriptor["server"][field], 40)
    original_pairing(descriptor["originalPairedServer"])
    full_hash(descriptor["componentSha256"], 64)
    if (not isinstance(descriptor["sharedLock"], dict)
            or set(descriptor["sharedLock"]) != {"sha256", "bytes"}
            or type(descriptor["sharedLock"]["bytes"]) is not int
            or descriptor["sharedLock"]["bytes"] <= 0):
        raise ValueError("Invalid external shared input lock identity")
    full_hash(descriptor["sharedLock"]["sha256"], 64)
    if not isinstance(descriptor["files"], dict) or not descriptor["files"]:
        raise ValueError("Expected complete file inventory")
    for name, value in descriptor["files"].items():
        safe_path(name)
        if (not isinstance(value, dict) or set(value) != {"sha256", "bytes"}
                or type(value["bytes"]) is not int or value["bytes"] < 0):
            raise ValueError("Invalid inventory entry")
        full_hash(value["sha256"], 64)
    if (not isinstance(descriptor["build"], dict) or set(descriptor["build"]) != {"version", "id"}
            or not re.fullmatch("[a-f0-9]{16}", str(descriptor["build"]["id"]))
            or not isinstance(descriptor["build"]["version"], str)
            or not isinstance(descriptor["toolchain"], dict)
            or set(descriptor["toolchain"]) != {"node", "npm"}
            or any(not isinstance(v, str) or not v for v in descriptor["toolchain"].values())):
        raise ValueError("Invalid build/toolchain identity")


def validate(descriptor, files, source, lock_raw):
    descriptor_shape(descriptor)
    client = descriptor["client"]
    if descriptor["files"] != inventory(files):
        raise ValueError("Complete component inventory differs")
    if not {"component.json", "LICENSE", "index.mjs", "package.json"} <= files.keys():
        raise ValueError("Missing canonical component files")
    if sha(files["component.json"]) != full_hash(descriptor["componentSha256"], 64):
        raise ValueError("Original component receipt differs")
    expected_names = {"component.json", "LICENSE", "index.mjs", "package.json"}
    component = policy.loads(files["component.json"])
    if (not isinstance(component, dict)
            or set(component) != {"schema", "kind", "source", "sharedInputs", "pairedServer", "build", "assets"}
            or not isinstance(component["assets"], dict)):
        raise ValueError("Invalid component receipt")
    original_pairing(component["pairedServer"])
    if component["pairedServer"] != descriptor["originalPairedServer"]:
        raise ValueError("Original pairedServer differs from the reviewed descriptor")
    assets = {name[7:]: data for name, data in files.items() if name.startswith("static/")}
    for name in component["assets"]:
        safe_path(name)
    expected_names.update("static/" + name for name in component["assets"])
    if set(files) != expected_names or not {"index.html", "build.json"} <= assets.keys():
        raise ValueError("Unexpected component files or missing entry assets")
    if "client-component.json" in assets:
        raise ValueError("Component cannot replace its installed receipt")
    if (type(component["schema"]) is not int or component["schema"] != 1
            or component["kind"] != "unified-web-static-artifact"
            or component["source"] != {key: client[key] for key in ("repository", "revision")}
            or component["assets"] != inventory(assets)
            or component["build"] != descriptor["build"]
            or policy.loads(assets["build.json"]) != descriptor["build"]):
        raise ValueError("Component source, build or asset identity differs")
    # Preserve and inventory the producer's JS module as inert data; never
    # import it or pass its package metadata to npm/an executable resolver.
    package = policy.loads(files["package.json"])
    if package != {
            "name": "@amplifier/client-web", "version": descriptor["build"]["version"],
            "private": True, "type": "module", "license": "MIT",
            "exports": {".": "./index.mjs", "./manifest": "./component.json"},
            "files": ["static", "index.mjs", "component.json", "LICENSE"]} or package.get("private") is not True:
        raise ValueError("Invalid canonical client package metadata")
    if not files["LICENSE"] or not files["index.mjs"]:
        raise ValueError("Empty canonical component support file")
    if descriptor["sharedLock"] != policy.digest(lock_raw):
        raise ValueError("External shared input lock differs from reviewed descriptor")
    lock = policy.loads(lock_raw)
    if (not isinstance(lock, dict) or set(lock) != {"schema", "kind", "source", "inputs"}
            or type(lock["schema"]) is not int or lock["schema"] != 1
            or lock["kind"] != "unified-web-build-inputs"
            or not isinstance(lock["source"], dict)
            or set(lock["source"]) != {"repository", "revision"}
            or lock["source"]["repository"] != "https://github.com/microsoft/amplifier-unified"
            or not isinstance(lock["inputs"], dict) or not lock["inputs"]
            or component["sharedInputs"] != {"source": lock["source"], "lockSha256": sha(lock_raw)}):
        raise ValueError("Shared input lock differs")
    full_hash(lock["source"]["revision"], 40)
    for name, wanted in lock["inputs"].items():
        safe_path(name)
        if name not in source or policy.digest(source[name]) != wanted:
            raise ValueError("Shared input differs from actual Unified source: " + name)
    if descriptor["assembler"] != {name: policy.digest(source[name]) for name in ASSEMBLER}:
        raise ValueError("Assembler identity differs from pinned Unified source")
    # The command that executes must be the pinned assembler too.
    here = Path(__file__).resolve().parents[1]
    if descriptor["assembler"] != {name: policy.digest(read_once(here / name)) for name in ASSEMBLER}:
        raise ValueError("Running assembler differs from selected source")
    return component, assets


def write_tree(root, files, modes=None):
    for name, data in files.items():
        safe_path(name)
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if modes and modes.get(name) == "100755" else 0o644)


def package_source(files, raw):
    """All changes are in a new owned staging tree, with an explicit byte delta."""
    from release import package_version, replace_version
    old = package_version(files["pyproject.toml"].decode(), files["amplifier_web/__init__.py"].decode())
    version = old + ".dev0+review." + sha(raw)
    staged = dict(files)
    project = staged["pyproject.toml"].decode()
    block = re.search(r"(?ms)^\[project\]\n.*?(?=^\[|\Z)", project)
    if block is None:
        raise ValueError("Missing explicit project table")
    staged["pyproject.toml"] = (project[:block.start()] + replace_version(block[0], "version", old, version) + project[block.end():]).encode()
    staged["amplifier_web/__init__.py"] = replace_version(
        staged["amplifier_web/__init__.py"].decode(), "__version__", old, version).encode()
    return staged, version


def wheel_member_limit(name):
    if name == policy.STAMP:
        return MAX_PROVENANCE_BYTES
    if (name.startswith("amplifier_web/review/") or ".dist-info/" in name
            or name in {policy.SELECTION, policy.STATIC + "client-component.json",
                        policy.STATIC + "build.json"}):
        return MAX_WHEEL_METADATA_BYTES
    return MAX_WHEEL_MEMBER_BYTES


def verify_wheel(path, provenance, *, expected=None):
    """Verify exact staged payload, original receipt and every wheel RECORD row."""
    if (not isinstance(provenance, dict) or provenance.get("kind") != KIND
            or provenance.get("schema") != 1 or provenance.get("qualification") != "unqualified"
            or not re.fullmatch(r"\d+\.\d+\.\d+\.dev0\+review\.[a-f0-9]{64}",
                                str(provenance.get("version", "")))):
        raise ValueError("Invalid nonrelease review provenance")
    raw = read_once(path)
    facts = {"filename": path.name, **policy.digest(raw)}
    # On readback, authenticate the bounded compressed bytes before ZIP parsing
    # or decompression. The initial build has no prior wheel receipt.
    if expected is not None and any(expected.get(key) != value for key, value in facts.items()):
        raise ValueError("Final wheel differs from saved receipt")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_WHEEL_FILES:
            raise ValueError("Review wheel exceeds its member count limit")
        if sum(entry.file_size for entry in entries) > MAX_WHEEL_EXPANDED_BYTES:
            raise ValueError("Review wheel exceeds its expanded size limit")
        names = [entry.filename for entry in entries]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate wheel member")
        for entry in entries:
            safe_path(entry.filename)
            if entry.is_dir() or stat.S_IFMT(entry.external_attr >> 16) not in {0, stat.S_IFREG}:
                raise ValueError("Wheel members must be regular files")
            if entry.file_size > wheel_member_limit(entry.filename):
                raise ValueError("Review wheel member exceeds its size limit: " + entry.filename)

        def read(name):
            # Bounds apply to actual expansion as well as directory metadata.
            entry = archive.getinfo(name)
            with archive.open(entry) as stream:
                data = stream.read(wheel_member_limit(name) + 1)
            if len(data) != entry.file_size:
                raise ValueError("Review wheel member expanded size differs: " + name)
            return data

        if read(policy.STAMP) != encoded(provenance):
            raise ValueError("Review wheel provenance differs")
        original_descriptor = read("amplifier_web/review/descriptor.json")
        descriptor = policy.loads(original_descriptor)
        descriptor_shape(descriptor)
        if (sha(original_descriptor) != provenance["descriptorSha256"]
                or provenance["version"] != provenance["baseVersion"] + ".dev0+review." + sha(original_descriptor)):
            raise ValueError("Review identity differs from original descriptor")
        original_component = read("amplifier_web/review/component.json")
        original_pair = policy.loads(original_component)["pairedServer"]
        original_pairing(original_pair)
        if (sha(original_component) != descriptor["componentSha256"]
                or original_pair != descriptor["originalPairedServer"]
                or provenance["originalPairedServer"] != original_pair
                or provenance["server"] != descriptor["server"]):
            raise ValueError("Review pairing differs from the original descriptor or component")
        lock_raw = read("amplifier_web/review/build-inputs.lock.json")
        if (policy.digest(lock_raw) != descriptor["sharedLock"]
                or policy.loads(original_component)["sharedInputs"]["lockSha256"] != sha(lock_raw)):
            raise ValueError("Review shared lock differs from the original descriptor or component")
        metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
        records = [name for name in names if name.endswith(".dist-info/RECORD")]
        if len(metadata) != 1 or len(records) != 1:
            raise ValueError("Wheel metadata/RECORD is not unique")
        info = Parser().parsestr(read(metadata[0]).decode())
        if info["Name"] != "amplifier-unified" or info["Version"] != provenance["version"]:
            raise ValueError("Review wheel has the wrong distribution identity")
        record_raw = read(records[0])
        rows = list(csv.reader(io.StringIO(record_raw.decode())))
        if len(rows) != len(names) or {row[0] for row in rows} != set(names):
            raise ValueError("Wheel RECORD inventory differs")
        observed = {}
        for name, hash_value, size in rows:
            if name == records[0]:
                if hash_value or size:
                    raise ValueError("RECORD cannot hash itself")
                continue
            data = read(name)
            digest = hashlib.sha256(data)
            wanted = "sha256=" + base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode()
            if hash_value != wanted or size != str(len(data)):
                raise ValueError("Wheel RECORD hash/size differs")
            observed[name] = {"sha256": digest.hexdigest(), "bytes": len(data)}
        for name, expected in provenance["packagedFiles"].items():
            if observed.get(name) != expected:
                raise ValueError("Wheel does not contain the selected review bytes: " + name)
        static = {name[len(policy.STATIC):]: observed[name]
                  for name in names if name.startswith(policy.STATIC)}
        if static != provenance["static"]:
            raise ValueError("Wheel static inventory differs")
    return {**facts, "recordSha256": sha(record_raw)}


def assemble(root, descriptor_path, expected_sha256, component_path, destination, *,
             shared_lock_path, target="wheel"):
    if target != "wheel":
        raise ValueError("Unpublished review assembly supports only wheel")
    root, component_path, destination = map(unlinked, (root, component_path, destination))
    if destination.exists():
        raise ValueError("Review output already exists; preserve it")
    if destination.is_relative_to(root) or destination.is_relative_to(component_path):
        raise ValueError("Review output must be outside its inputs")
    raw = read_once(descriptor_path, limit=4 * 1024 * 1024)
    if sha(raw) != full_hash(expected_sha256, 64):
        raise ValueError("Review descriptor hash differs")
    descriptor = policy.loads(raw)
    descriptor_shape(descriptor)
    # Archives intentionally unsupported: no implicit extraction, wrappers or links.
    files = freeze(component_path)
    shared_lock_path = unlinked(shared_lock_path)
    if shared_lock_path.is_relative_to(component_path):
        raise ValueError("Shared input lock must be a separate original file outside the component")
    lock_raw = read_once(shared_lock_path, limit=4 * 1024 * 1024)
    source, modes = server_source(root, descriptor["server"])
    component, assets = validate(descriptor, files, source, lock_raw)
    staged, version = package_source(source, raw)
    staged = {name: data for name, data in staged.items() if not name.startswith(policy.STATIC)}
    staged.update({policy.STATIC + name: data for name, data in assets.items()})
    staged[policy.STATIC + "client-component.json"] = files["component.json"]
    staged.update({"amplifier_web/review/" + name: data for name, data in files.items() if not name.startswith("static/")})
    staged["amplifier_web/review/build-inputs.lock.json"] = lock_raw
    staged["amplifier_web/review/descriptor.json"] = raw
    delta = {name: {"before": policy.digest(source[name]) if name in source else None,
                    "after": policy.digest(staged[name]) if name in staged else None,
                    "mode": modes.get(name, "100644")}
             for name in sorted(source.keys() | staged.keys()) if source.get(name) != staged.get(name)}
    packaged = {name: policy.digest(data) for name, data in staged.items()
                if name.startswith("amplifier_web/") and
                (name.endswith(".py") or name.startswith((policy.STATIC, "amplifier_web/review/")))}
    packaged[policy.SELECTION] = policy.digest(source["components/web-client.source.json"])
    provenance = {"schema": 1, "kind": KIND, "version": version, "baseVersion": version.split(".dev0")[0],
                  "descriptorSha256": sha(raw), "server": descriptor["server"],
                  "qualification": "unqualified", "originalPairedServer": component["pairedServer"],
                  "packagingDelta": delta, "packagedFiles": packaged,
                  "static": inventory({name[len(policy.STATIC):]: data for name, data in staged.items()
                                       if name.startswith(policy.STATIC)})}
    staged[policy.STAMP] = encoded(provenance)
    # The output name is claimed once. Ordinary failures retain their partial
    # evidence, never overwrite an earlier attempt or alter input bytes.
    destination.mkdir(mode=0o700)
    (destination / "provenance.json").write_bytes(encoded(provenance))
    with tempfile.TemporaryDirectory(prefix="review-source-", dir=destination) as temporary:
        stage = Path(temporary)
        write_tree(stage, staged, modes)
        environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        environment.pop("PYTHONPATH", None)
        command = [sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(destination / "dist")]
        result = subprocess.run(command, cwd=stage, env=environment, capture_output=True, timeout=300)
        (destination / "build.stdout").write_bytes(result.stdout)
        (destination / "build.stderr").write_bytes(result.stderr)
        if result.returncode:
            raise ValueError("Review wheel build failed; logs retained at " + str(destination))
        wheels = list((destination / "dist").glob("*.whl"))
        if len(wheels) != 1:
            raise ValueError("Expected one review wheel")
        receipt = verify_wheel(wheels[0], provenance)
    (destination / "wheel.json").write_bytes(encoded(receipt))
    return {"kind": KIND, "version": version, "qualification": "unqualified", "wheel": receipt}


def verify(directory):
    directory = unlinked(directory)
    provenance = policy.loads(read_once(directory / "provenance.json", limit=MAX_PROVENANCE_BYTES))
    receipt = policy.loads(read_once(directory / "wheel.json", limit=64 * 1024))
    if (not isinstance(receipt, dict) or set(receipt) != {"filename", "sha256", "bytes", "recordSha256"}
            or not isinstance(receipt["filename"], str)
            or type(receipt["bytes"]) is not int or not 0 < receipt["bytes"] <= MAX_BYTES):
        raise ValueError("Invalid saved review wheel receipt")
    full_hash(receipt["sha256"], 64)
    full_hash(receipt["recordSha256"], 64)
    safe_path(receipt["filename"])
    if Path(receipt["filename"]).name != receipt["filename"]:
        raise ValueError("Invalid wheel filename")
    actual = verify_wheel(directory / "dist" / receipt["filename"], provenance, expected=receipt)
    if actual != receipt:
        raise ValueError("Final wheel differs from saved receipt")
    return {"kind": KIND, "qualification": "unqualified", "wheel": actual}