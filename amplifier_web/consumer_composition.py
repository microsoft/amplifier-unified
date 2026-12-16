"""Compose selected application and runtime bytes into one complete payload.

This module is also used by the small installer before importing the installed
application. Keep it standard-library-only. Selection, download, qualification,
signing and activation belong to their existing owners; composition does none
of them. A runtime archive is never a runnable application by itself.
"""
from __future__ import annotations

import base64
import csv
from email.parser import BytesParser
import hashlib
import io
import json
from pathlib import Path
import posixpath
import re
import shutil
import stat
import tempfile
from urllib.parse import urlsplit
import zipfile

from . import consumer_bundles as bundles

APPLICATION = "application.json"
REACH_SELECTION = "amplifier_web/component_delivery/reach.json"
REACH_ARCHIVE = "runtime/reach/package"
SANDBOX_SELECTION = "amplifier_web/component_delivery/sandbox-engines.json"
SANDBOX_PREFIX = "runtime/sandbox"
SANDBOX_RECEIPT = "runtime/sandbox-build.json"
REACH_PLATFORMS = {
    "darwin-aarch64": "macos-arm64", "darwin-x86_64": "macos-x86_64",
    "windows-aarch64": "windows-arm64", "windows-x86_64": "windows-x86_64",
    "linux-aarch64": "linux-aarch64", "linux-x86_64": "linux-x86_64",
}
MAX_BYTES = 8 * 1024 ** 3
RELEASE_URL = "https://github.com/microsoft/amplifier-unified/releases/download/"
RECIPE_FIELDS = {"schemaVersion", "kind", "version", "revision", "target", "sequence",
                 "application", "runtime", "manifest"}
NATIVE_PLATFORMS = {
    "windows": ("amplifier-client-windows", "windows-inno-complete-installer", "Amplifier.exe"),
    "linux": ("amplifier-client-linux", "ubuntu-complete-installer", "/usr/bin/amplifier-desktop"),
}
SHELL_RELEASE_REPOS = frozenset({
    "microsoft/amplifier",
    "microsoft/amplifier-unified",
    "microsoft/amplifier-client-macos",
})
SHELL_PLATFORMS = {
    "windows": (
        "amplifier-client-windows",
        frozenset({"windows-inno-complete-installer", "windows-inno-thin-installer"}),
        "Amplifier.exe",
    ),
    "linux": (
        "amplifier-client-linux",
        frozenset({"ubuntu-complete-installer", "ubuntu-thin-installer"}),
        "/usr/bin/amplifier-desktop",
    ),
    "darwin": (
        "amplifier-client-macos",
        frozenset({"macos-full-dmg", "macos-universal-thin-dmg"}),
        "Amplifier.app",
    ),
}
LINUX_NATIVE_IDENTITY = "/usr/lib/amplifier-desktop/identity.json"


def native_platform(target):
    """The package owner's fixed identity, not an executable supplied by a page."""
    return NATIVE_PLATFORMS.get(str(target).split("-", 1)[0])


def linux_native_identity(raw):
    """Validate the native producer's inventory, shared by packaging and setup."""
    if not isinstance(raw, bytes) or len(raw) > bundles.MAX_MANIFEST_BYTES:
        raise ValueError("The native application inventory is too large")
    value = json.loads(raw, object_pairs_hook=bundles._object)
    if (not isinstance(value, dict)
            or set(value) != {"schemaVersion", "product", "source", "version", "entrypoint", "files"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["product"] != NATIVE_PLATFORMS["linux"][0]
            or value["entrypoint"] != NATIVE_PLATFORMS["linux"][2]
            or native_version(value["version"]) is None
            or not isinstance(value["source"], str) or not re.fullmatch("[a-f0-9]{40}", value["source"])
            or not isinstance(value["files"], list) or not 0 < len(value["files"]) <= bundles.MAX_FILES):
        raise ValueError("The native application identity is invalid")
    fixed = {"/usr/bin/amplifier-desktop", "/etc/apparmor.d/amplifier-desktop",
             "/usr/share/applications/io.github.bkrabach.Amplifier.desktop",
             "/usr/share/polkit-1/actions/com.microsoft.amplifier.certificate-setup.policy"}
    prefixes = ("/usr/lib/amplifier-desktop/", "/usr/share/doc/amplifier-desktop/", "/usr/share/icons/hicolor/")
    names = set()
    for row in value["files"]:
        if (not isinstance(row, dict) or set(row) != {"path", "sha256", "size", "mode"}
                or not isinstance(row["path"], str) or row["path"] in names
                or row["path"] == LINUX_NATIVE_IDENTITY or not row["path"].startswith("/")
                or posixpath.normpath(row["path"]) != row["path"]
                or any(ord(c) < 32 for c in row["path"])
                or not (row["path"] in fixed or row["path"].startswith(prefixes))
                or not _sha(row["sha256"]) or type(row["size"]) is not int or not 0 <= row["size"] <= MAX_BYTES
                or type(row["mode"]) is not int or row["mode"] not in {0o644, 0o755}):
            raise ValueError("The native application inventory is invalid")
        names.add(row["path"])
    if value["entrypoint"] not in names:
        raise ValueError("The native application entry is missing")
    return value


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _identity(version, revision):
    if (not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision)):
        raise ValueError("Invalid composed application identity")


def native_version(value):
    """Native SemVer order: previews precede final; build labels do not rank."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?'
                         r'(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?', value)
    if match is None:
        return None
    preview = match[4]
    parts = tuple((0, int(part)) if part.isdecimal() else (1, part)
                  for part in preview.split('.')) if preview is not None else ()
    return (*map(int, match.group(1, 2, 3)), preview is None, parts)


def validate_artifact(value):
    """Only immutable assets from the product's public release owner."""
    if (not isinstance(value, dict) or set(value) != {"url", "sha256", "size"}
            or not _sha(value.get("sha256")) or type(value.get("size")) is not int
            or not 0 < value["size"] <= MAX_BYTES or not isinstance(value.get("url"), str)):
        raise ValueError("Invalid composition artifact")
    url = value["url"]
    if not url.startswith(RELEASE_URL):
        raise ValueError("Composition requires an official immutable release asset")
    parts = url[len(RELEASE_URL):].split("/")
    if (len(parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", part)
                              or part.endswith(".") for part in parts)):
        raise ValueError("Composition requires an immutable release tag and filename")
    return dict(value)


def validate_recipe(value, *, target=None):
    """Validate a published exact combination; this grants no channel selection."""
    if (not isinstance(value, dict)
            or type(value.get("schemaVersion")) is not int or value["schemaVersion"] not in {1, 2}
            or not RECIPE_FIELDS <= set(value) <= RECIPE_FIELDS | ({"native"} if value["schemaVersion"] == 2 else set())
            or value.get("kind") != "amplifier-release"
            or not isinstance(value.get("target"), str) or value["target"] not in bundles.TARGETS
            or type(value.get("sequence")) is not int or value["sequence"] <= 0):
        raise ValueError("Invalid application/runtime release recipe")
    _identity(value.get("version"), value.get("revision"))
    if target is not None and target != value["target"]:
        raise ValueError("Release recipe targets a different platform")
    result = dict(value)
    for key in ("application", "runtime", "manifest"):
        result[key] = validate_artifact(value[key])
    if result["manifest"]["size"] > bundles.MAX_MANIFEST_BYTES:
        raise ValueError("Composed manifest exceeds its size limit")
    if len({result[key]["url"] for key in ("application", "runtime", "manifest")}) != 3:
        raise ValueError("Composition inputs must be distinct release assets")
    if "native" in result:
        native = result["native"]
        platform = native_platform(result["target"])
        if (platform is None
                or not isinstance(native, dict)
                or set(native) != {"product", "version", "source", "manifestSha256", "packageKind", "installer"}
                or native["product"] != platform[0]
                or native["packageKind"] != platform[1]
                or native_version(native["version"]) is None
                or not isinstance(native["source"], str) or not re.fullmatch(r"[a-f0-9]{40}", native["source"])
                or not _sha(native["manifestSha256"])):
            raise ValueError("Invalid native Windows release selection" if result["target"].startswith("windows-")
                             else "Invalid native release selection")
        installer = validate_artifact(native["installer"])
        if installer["url"] in {result[key]["url"] for key in ("application", "runtime", "manifest")}:
            raise ValueError("The native installer must be a distinct release asset")
        result["native"] = {**native, "installer": installer}
    return result


def recipe_name(recipe):
    """Keep immutable v1 names; a v2 delivery also names its sequence."""
    recipe = validate_recipe(recipe)
    sequence = f'-{recipe["sequence"]}' if recipe["schemaVersion"] == 2 else ""
    return f'amplifier-release-{recipe["version"]}-{recipe["target"]}{sequence}.json'


def verify_artifact(path, artifact, *, check_cancelled=None):
    artifact = validate_artifact(artifact)
    path = Path(path)
    if (bundles._regular(path).st_size != artifact["size"]
            or bundles._digest(path, check_cancelled=check_cancelled) != artifact["sha256"]):
        raise ValueError("Composition artifact differs from the selected release")
    return path


def validate_shell_artifact(value):
    """Validate an immutable shell installer asset from an allowlisted Microsoft repo."""
    if (not isinstance(value, dict) or not {"url", "sha256", "size"} <= set(value)
            or not _sha(value.get("sha256")) or type(value.get("size")) is not int
            or not 0 < value["size"] <= MAX_BYTES or not isinstance(value.get("url"), str)):
        raise ValueError("Invalid shell installer artifact")
    url = value["url"]
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "github.com" or parsed.port not in {None, 443}
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("Shell installer requires an official immutable GitHub release asset")
    segments = parsed.path.lstrip("/").split("/")
    if (len(segments) != 6 or f"{segments[0]}/{segments[1]}" not in SHELL_RELEASE_REPOS
            or segments[2] != "releases" or segments[3] != "download"
            or not re.fullmatch(r"v\d+\.\d+\.\d+", segments[4])
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", segments[5])
            or segments[5].endswith(".")):
        raise ValueError("Shell installer requires an allowlisted immutable release tag and filename")
    return {"url": url, "sha256": value["sha256"], "size": value["size"]}


def verify_shell_artifact(path, artifact, *, check_cancelled=None):
    artifact = validate_shell_artifact(artifact)
    path = Path(path)
    if (bundles._regular(path).st_size != artifact["size"]
            or bundles._digest(path, check_cancelled=check_cancelled) != artifact["sha256"]):
        raise ValueError("Shell installer differs from the selected release")
    return path


def validate_shell_entry(value, *, target):
    """Validate one target entry from shells.json; ignore unknown future keys."""
    if target not in bundles.TARGETS:
        raise ValueError("Unknown shell target")
    platform_info = SHELL_PLATFORMS.get(target.split("-", 1)[0])
    required = {"sequence", "product", "version", "source", "manifestSha256", "packageKind", "installer"}
    if (platform_info is None or not isinstance(value, dict) or not required <= set(value)
            or type(value.get("sequence")) is not int or value["sequence"] <= 0
            or value.get("product") != platform_info[0]
            or value.get("packageKind") not in platform_info[1]
            or native_version(value.get("version")) is None
            or not isinstance(value.get("source"), str) or not re.fullmatch(r"[a-f0-9]{40}", value["source"])
            or not _sha(value.get("manifestSha256"))):
        raise ValueError("Invalid native shell release selection")
    result = {
        "sequence": value["sequence"],
        "product": value["product"],
        "version": value["version"],
        "source": value["source"],
        "manifestSha256": value["manifestSha256"],
        "packageKind": value["packageKind"],
        "installer": validate_shell_artifact(value["installer"]),
        "target": target,
    }
    if "preview" in value:
        if type(value["preview"]) is not bool:
            raise ValueError("Invalid native shell preview flag")
        result["preview"] = value["preview"]
    if value.get("appcastUrl") is not None:
        appcast = value["appcastUrl"]
        if not isinstance(appcast, str) or not appcast.startswith("https://"):
            raise ValueError("Invalid native shell appcast URL")
        result["appcastUrl"] = appcast
    return result


def _parse_min_installers(raw_min):
    if raw_min is None:
        return {}
    if not isinstance(raw_min, dict):
        raise ValueError("Invalid minInstallerVersion map")
    result = {}
    for target_key, ver in raw_min.items():
        if target_key in bundles.TARGETS and ver is not None:
            if native_version(ver) is None:
                raise ValueError(f"Invalid minInstallerVersion for {target_key}")
            result[target_key] = ver
    return result


def validate_shells_catalog(value):
    """Validate release-channels/shells.json (v1); tolerate unknown extra keys."""
    channels_tuple = ("recommended", "preview", "experimental")
    if (not isinstance(value, dict) or not {"schemaVersion", "kind", "channels"} <= set(value)
            or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or value.get("kind") != "amplifier-native-shells"
            or not isinstance(value.get("channels"), dict)
            or not set(channels_tuple) <= set(value["channels"])):
        raise ValueError("The native shells catalog is invalid.")
    parsed_channels = {}
    for name in channels_tuple:
        entries = value["channels"][name]
        if not isinstance(entries, dict):
            raise ValueError("The native shells channel map is invalid.")
        parsed_channels[name] = {
            target_key: validate_shell_entry(entry, target=target_key)
            for target_key, entry in entries.items()
            if target_key in bundles.TARGETS and entry is not None
        }
    result = {"schemaVersion": 1, "kind": "amplifier-native-shells", "channels": parsed_channels}
    min_installer = _parse_min_installers(value.get("minInstallerVersion"))
    if min_installer:
        result["minInstallerVersion"] = min_installer
    return result


def _inventory(rows, *, target=None, reserved=()):
    if not isinstance(rows, list) or not 0 < len(rows) <= bundles.MAX_FILES:
        raise ValueError("Invalid component inventory")
    result, identities, total = {}, set(), 0
    key = (lambda value: value) if target and target.startswith("linux-") else str.casefold
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "sha256", "size", "mode"}:
            raise ValueError("Invalid component inventory entry")
        name = str(bundles._path(row["path"]))
        if (key(name) in identities or name in reserved or not _sha(row["sha256"])
                or type(row["size"]) is not int or row["size"] < 0
                or type(row["mode"]) is not int or row["mode"] not in {0o400, 0o444, 0o600, 0o644, 0o700, 0o755}):
            raise ValueError("Duplicate, reserved or invalid component member")
        result[name] = row
        identities.add(key(name))
        total += row["size"]
    if total > MAX_BYTES:
        raise ValueError("Component exceeds its unpacked size limit")
    # Refuse a file that is also another member's parent before writing anything.
    for name in result:
        parts = name.split("/")
        if any(key("/".join(parts[:end])) in identities for end in range(1, len(parts))):
            raise ValueError("Component files collide with directories")
    return result


def site_packages(target):
    if target not in bundles.TARGETS:
        raise ValueError("Unknown composition target")
    return "python/Lib/site-packages" if target.startswith("windows-") else "python/lib/python3.13/site-packages"


def _contract(metadata, worker, reach=None, sandbox=None):
    value = {"requiresPython": metadata.get("Requires-Python", ""),
            "requiresDist": sorted(metadata.get_all("Requires-Dist", [])),
            "providesExtra": sorted(metadata.get_all("Provides-Extra", [])),
            "workerSha256": hashlib.sha256(worker).hexdigest()}
    if reach is not None:
        value["reachSelectionSha256"] = hashlib.sha256(reach).hexdigest()
    if sandbox is not None:
        value["sandboxEnginesSelectionSha256"] = hashlib.sha256(sandbox).hexdigest()
    return value


def _validate_contract(value):
    original = {"requiresPython", "requiresDist", "providesExtra", "workerSha256"}
    # Immutable original app/runtime pairs retain their original meaning. A
    # Reach-complete app adds an explicit requirement; old bootstrap readers
    # refuse it, rather than silently treating a Python-only runtime as complete.
    additions = {"reachSelectionSha256", "sandboxEnginesSelectionSha256"}
    if (not isinstance(value, dict) or not original <= set(value) <= original | additions
            or not isinstance(value["requiresPython"], str) or not _sha(value["workerSha256"])
            or any(not _sha(value[key]) for key in additions & value.keys())
            or any(not isinstance(value[name], list) or any(not isinstance(item, str) for item in value[name])
                   or value[name] != sorted(value[name]) for name in ("requiresDist", "providesExtra"))):
        raise ValueError("Invalid application dependency contract")
    return value


def sandbox_engines(manifest, selection_sha256, *, files=None):
    """An engine requirement belongs to the ordinary immutable runtime closure."""
    record = manifest.get('build_inputs', {}).get('sandbox_engines')
    windows = manifest.get('target', '').startswith('windows-')
    fields = {'path', 'selectionSha256'} | (set() if windows else {'receipt'})
    if (not isinstance(record, dict) or set(record) != fields
            or not _sha(selection_sha256) or record['selectionSha256'] != selection_sha256
            or record['path'] != (None if windows else SANDBOX_PREFIX)):
        raise ValueError("Runtime does not contain the application's selected Sandbox engines")
    if files is None:
        files = _inventory(manifest.get('files'), target=manifest.get('target'), reserved=(bundles.MANIFEST,))
    if windows:
        if any(name.startswith(SANDBOX_PREFIX + '/') or name == SANDBOX_RECEIPT for name in files):
            raise ValueError('Windows uses its native Sandbox capability, not POSIX engines')
        return record
    receipt = record['receipt']
    if (not isinstance(receipt, dict) or set(receipt) != {'path', 'sha256', 'size'}
            or receipt['path'] != SANDBOX_RECEIPT or not _sha(receipt['sha256'])
            or type(receipt['size']) is not int or not 0 < receipt['size'] <= bundles.MAX_MANIFEST_BYTES
            or files.get(SANDBOX_RECEIPT) != {**receipt, 'mode': 0o644}):
        raise ValueError('Sandbox build receipt differs from the runtime inventory')
    system = 'qemu-system-aarch64' if manifest['target'].endswith('-aarch64') else 'qemu-system-x86_64'
    for name in (system, 'qemu-img', 'xorriso'):
        if files.get(SANDBOX_PREFIX + '/bin/' + name, {}).get('mode') != 0o755:
            raise ValueError('Sandbox runtime omits a required engine executable')
    if not any(name.startswith(SANDBOX_PREFIX + '/share/qemu/') for name in files):
        raise ValueError('Sandbox runtime omits its engine data')
    return record


def reach_archive(manifest, selection_sha256):
    """Bind the frozen caller to the same runtime inventory and app selection."""
    record = manifest.get("build_inputs", {}).get("reach")
    if (not isinstance(record, dict)
            or set(record) != {"selectionSha256", "version", "sourceRevision", "platform", "archive"}
            or not _sha(selection_sha256) or record["selectionSha256"] != selection_sha256
            or record["platform"] != REACH_PLATFORMS.get(manifest.get("target"))):
        raise ValueError("Runtime does not contain the application's selected Amplifier Reach package")
    _identity(record["version"], record["sourceRevision"])
    archive = record["archive"]
    if (not isinstance(archive, dict) or set(archive) != {"path", "sha256", "size"}
            or archive["path"] != REACH_ARCHIVE or not _sha(archive["sha256"])
            or type(archive["size"]) is not int or not 0 < archive["size"] <= MAX_BYTES):
        raise ValueError("Invalid packaged Amplifier Reach archive")
    rows = [row for row in manifest.get("files", []) if row.get("path") == REACH_ARCHIVE]
    if rows != [{**archive, "mode": 0o644}]:
        raise ValueError("Amplifier Reach archive differs from the runtime inventory")
    return record


def application_descriptor(value):
    if (not isinstance(value, dict) or set(value) != {"schemaVersion", "kind", "version", "revision", "wheel", "contract", "files"}
            or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or value.get("kind") != "amplifier-application"):
        raise ValueError("Invalid common application descriptor")
    _identity(value["version"], value["revision"])
    wheel = value["wheel"]
    if (not isinstance(wheel, dict) or set(wheel) != {"filename", "sha256", "size", "origin"}
            or wheel["filename"] != f"amplifier_unified-{value['version']}-py3-none-any.whl"
            or not _sha(wheel["sha256"]) or type(wheel["size"]) is not int or not 0 < wheel["size"] <= MAX_BYTES
            or not isinstance(wheel["origin"], str) or urlsplit(wheel["origin"]).scheme != "file"
            or urlsplit(wheel["origin"]).query or urlsplit(wheel["origin"]).fragment):
        raise ValueError("Common application must identify its original universal wheel")
    _validate_contract(value["contract"])
    files = _inventory(value["files"], reserved=(APPLICATION,))
    if "reachSelectionSha256" in value["contract"]:
        reach = files.get(REACH_SELECTION)
        if (reach is None or reach["size"] > 128 * 1024
                or reach["sha256"] != value["contract"]["reachSelectionSha256"]):
            raise ValueError("Application dependency contract differs from its Reach selection")
    if 'sandboxEnginesSelectionSha256' in value['contract']:
        selected = files.get(SANDBOX_SELECTION)
        if (selected is None or selected['size'] > 128 * 1024
                or selected['sha256'] != value['contract']['sandboxEnginesSelectionSha256']):
            raise ValueError('Application dependency contract differs from its Sandbox selection')
    return value


def _application_archive(path):
    """Read the small descriptor and validate every archived member before use."""
    package = zipfile.ZipFile(path)
    try:
        entries = package.infolist()
        if (len(entries) > bundles.MAX_FILES + 1 or sum(row.file_size for row in entries) > MAX_BYTES
                or sum(row.filename == APPLICATION for row in entries) != 1
                or package.getinfo(APPLICATION).file_size > bundles.MAX_MANIFEST_BYTES):
            raise ValueError("Invalid common application archive")
        value = application_descriptor(json.loads(package.read(APPLICATION), object_pairs_hook=bundles._object))
        wanted = _inventory(value["files"], reserved=(APPLICATION,))
        seen = set()
        for info in entries:
            name = str(bundles._path(info.filename))
            if name in seen or info.is_dir() or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG}:
                raise ValueError("Application archive contains duplicate or special members")
            seen.add(name)
            if name != APPLICATION and (name not in wanted or wanted[name]["size"] != info.file_size):
                raise ValueError("Application archive differs from its inventory")
        if seen != {*wanted, APPLICATION}:
            raise ValueError("Application archive is missing selected members")
        metadata_root = f"amplifier_unified-{value['version']}.dist-info"
        metadata_name = metadata_root + "/METADATA"
        worker_name = "amplifier_web/runtime_deps/pyproject.toml"
        stamp_name = "amplifier_web/release-source.json"
        direct_name = metadata_root + "/direct_url.json"
        for name in (metadata_name, worker_name, stamp_name, direct_name):
            if name not in wanted or wanted[name]["size"] > 4 * 1024 * 1024:
                raise ValueError("Application archive lacks bounded identity declarations")
        reach = None
        if "reachSelectionSha256" in value["contract"]:
            if REACH_SELECTION not in wanted or wanted[REACH_SELECTION]["size"] > 128 * 1024:
                raise ValueError("Application archive lacks its bounded Reach selection")
            reach = package.read(REACH_SELECTION)
        sandbox = None
        if 'sandboxEnginesSelectionSha256' in value['contract']:
            sandbox = package.read(SANDBOX_SELECTION)
        metadata = BytesParser().parsebytes(package.read(metadata_name))
        if (metadata.get("Name", "").replace("_", "-").lower() != "amplifier-unified"
                or metadata.get("Version") != value["version"]
                or _contract(metadata, package.read(worker_name), reach, sandbox) != value["contract"]
                or json.loads(package.read(stamp_name), object_pairs_hook=bundles._object) != {
                    "schema": 1, "repository": "microsoft/amplifier-unified",
                    "version": value["version"], "revision": value["revision"]}
                or json.loads(package.read(direct_name), object_pairs_hook=bundles._object) != {
                    "url": value["wheel"]["origin"], "archive_info": {"hashes": {"sha256": value["wheel"]["sha256"]}}}):
            raise ValueError("Application descriptor differs from its installed declarations")
        return package, value
    except BaseException:
        package.close()
        raise


def _runtime_inputs(value):
    return {key: value.get(key) for key in ("target", "python", "features", "runtime_roots", "build_inputs", "runtime")}


def runtime_input_digest(value, contract, *, application_version=None):
    # Source snapshots, dependency hashes, Python selection and native signing
    # facts all participate. An application version/source alone does not.
    inputs = {"runtime": _runtime_inputs(value), "applicationContract": contract, "applicationVersion": application_version,
              "sourceFiles": [row for row in value["files"] if row["path"].startswith("runtime/")]}
    return hashlib.sha256(_json(inputs)).hexdigest()


def runtime_descriptor(value):
    descriptor = value.get("composition") if isinstance(value, dict) else None
    if (not isinstance(descriptor, dict) or set(descriptor) != {"schemaVersion", "kind", "applicationContract", "applicationVersion", "inputSha256"}
            or type(descriptor.get("schemaVersion")) is not int or descriptor["schemaVersion"] != 1
            or descriptor.get("kind") != "amplifier-runtime"):
        raise ValueError("Selected archive is not a reusable runtime")
    contract = _validate_contract(descriptor["applicationContract"])
    files = _inventory(value.get("files"), target=value.get("target"), reserved=(bundles.MANIFEST,))
    if "reachSelectionSha256" in contract:
        reach_archive(value, contract["reachSelectionSha256"])
    if 'sandboxEnginesSelectionSha256' in contract:
        sandbox_engines(value, contract['sandboxEnginesSelectionSha256'], files=files)
    if descriptor["applicationVersion"] is not None and descriptor["applicationVersion"] != value.get("version"):
        raise ValueError("Runtime reverse application dependency changed")
    if (not _sha(descriptor["inputSha256"])
            or runtime_input_digest(value, contract, application_version=descriptor["applicationVersion"]) != descriptor["inputSha256"]):
        raise ValueError("Reusable runtime input closure changed")
    wheels = value.get("build_inputs", {}).get("wheels")
    if (not isinstance(wheels, list) or not wheels
            or any(row.get("name") == "amplifier-unified" for row in wheels)):
        raise ValueError("Reusable runtime must exclude the application distribution")
    return value


def composed_manifest(application, runtime):
    """Deterministic complete inventory, shared by producer and consumer."""
    application_descriptor(application)
    runtime_descriptor(runtime)
    if application["contract"] != runtime["composition"]["applicationContract"]:
        raise ValueError("Application dependencies require a different runtime")
    if runtime["composition"]["applicationVersion"] not in {None, application["version"]}:
        raise ValueError("A runtime dependency requires the original application version")
    result = json.loads(_json(runtime))
    result["composition"] = {"schemaVersion": 1, "kind": "amplifier-composed-payload",
                             "runtimeInputSha256": runtime["composition"]["inputSha256"]}
    result.update(version=application["version"], source=application["revision"])
    result["build_inputs"]["wheels"].append({"name": "amplifier-unified", "version": application["version"],
                                            "sha256": application["wheel"]["sha256"]})
    result["build_inputs"]["wheels"].sort(key=lambda row: row["name"])
    prefix = site_packages(runtime["target"])
    result["files"].extend({**row, "path": prefix + "/" + row["path"]} for row in application["files"])
    result["files"].sort(key=lambda row: row["path"])
    _inventory(result["files"], target=runtime["target"], reserved=(bundles.MANIFEST,))
    return result


def _read_runtime_manifest(archive):
    with zipfile.ZipFile(archive) as package:
        entries = package.infolist()
        if (len(entries) > bundles.MAX_FILES + 1
                or sum(info.filename == bundles.MANIFEST for info in entries) != 1
                or package.getinfo(bundles.MANIFEST).file_size > bundles.MAX_MANIFEST_BYTES):
            raise ValueError("Invalid reusable runtime archive")
        raw = package.read(bundles.MANIFEST)
    return raw, runtime_descriptor(json.loads(raw, object_pairs_hook=bundles._object))


def _compose(application_archive, runtime_archive, manifest_path, destination, *, recipe, check_cancelled=None):
    """Extract both inputs and verify their complete combined inventory once."""
    recipe = validate_recipe(recipe)
    application_archive = verify_artifact(application_archive, recipe["application"], check_cancelled=check_cancelled)
    runtime_archive = Path(runtime_archive)
    # Extraction checks the runtime digest at consumption. Do not read the
    # complete archive here only to hash it again in that same owner below.
    if bundles._regular(runtime_archive).st_size != recipe["runtime"]["size"]:
        raise ValueError("Composition artifact differs from the selected release")
    manifest_path = verify_artifact(manifest_path, recipe["manifest"], check_cancelled=check_cancelled)
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Composition requires a new destination")
    if destination.parent.resolve() != destination.parent:
        raise ValueError("Composition parent cannot contain links")
    package, application = _application_archive(application_archive)
    with package:
        raw_runtime, runtime = _read_runtime_manifest(runtime_archive)
        if (application["version"] != recipe["version"] or application["revision"] != recipe["revision"]
                or runtime["target"] != recipe["target"]):
            raise ValueError("Composition inputs do not match the release recipe")
        expected = _json(composed_manifest(application, runtime))
        if manifest_path.read_bytes() != expected:
            raise ValueError("Composed inventory differs from the published exact combination")
        bundles._extract_archive(runtime_archive, destination, expected_archive_sha256=recipe["runtime"]["sha256"],
                              expected_sha256=hashlib.sha256(raw_runtime).hexdigest(), target=recipe["target"],
                              check_cancelled=check_cancelled)
        try:
            prefix = destination / site_packages(recipe["target"])
            for row in application["files"]:
                if check_cancelled is not None:
                    check_cancelled()
                path = prefix / bundles._path(row["path"])
                bundles._io_path(path.parent).mkdir(parents=True, exist_ok=True, mode=0o700)
                with package.open(row["path"]) as incoming, bundles._io_path(path).open("xb") as outgoing:
                    bundles._copy_member(incoming, outgoing, row["size"], check_cancelled=check_cancelled)
                bundles._io_path(path).chmod(row["mode"])
            bundles._io_path(destination / bundles.MANIFEST).write_bytes(expected)
            checked = bundles.validate_bundle(destination, expected_sha256=recipe["manifest"]["sha256"],
                                               target=recipe["target"], check_cancelled=check_cancelled)
        except BaseException:
            shutil.rmtree(bundles._io_path(destination))
            raise
    return checked


def compose(application_archive, runtime_archive, manifest_path, destination, *, recipe, check_cancelled=None):
    """Create one new complete payload; failure removes only that owned stage."""
    checked = _compose(application_archive, runtime_archive, manifest_path, destination,
                       recipe=recipe, check_cancelled=check_cancelled)
    destination = Path(destination).absolute()
    return {"schema_version": 1, "status": "staged", "version": recipe["version"], "source": recipe["revision"],
            "target": recipe["target"], "sequence": recipe["sequence"], "manifest_sha256": recipe["manifest"]["sha256"],
            "directory": str(destination), "python": str(destination / checked["python"])}


def compose_runtime(application_archive, runtime_archive, manifest_path, destination, *, recipe, check_cancelled=None):
    """Return the runtime from this verification, before any subprocess can run."""
    from .consumer_runtime import _from_verified_manifest
    checked = _compose(application_archive, runtime_archive, manifest_path, destination,
                       recipe=recipe, check_cancelled=check_cancelled)
    return _from_verified_manifest(Path(destination).absolute(), checked, recipe["manifest"]["sha256"],
                                   check_cancelled=check_cancelled)


def _write_zip(output, files, manifest_name, descriptor):
    modes = {row["path"]: row["mode"] for row in descriptor["files"]}
    modes[manifest_name] = 0o644
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as package:
        for name, source in sorted({**files, manifest_name: _json(descriptor)}.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | modes[name]) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            if isinstance(source, bytes):
                package.writestr(info, source)
            else:
                with Path(source).open("rb") as incoming, package.open(info, "w", force_zip64=True) as outgoing:
                    shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)


def _facts(name, content, mode=0o644):
    return {"path": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest(), "mode": mode}


def package_application(wheel, output, *, version, revision):
    """Build the common pure app once, retaining its actual captured origin.

    Consumers use the existing interpreter/module launchers. Wheel-generated
    console shims are deliberately not another platform-specific app artifact.
    """
    _identity(version, revision)
    wheel, output = Path(wheel).absolute(), Path(output)
    if wheel.name != f"amplifier_unified-{version}-py3-none-any.whl":
        raise ValueError("The common application requires its original universal wheel")
    wheel_size, wheel_hash = bundles._regular(wheel).st_size, bundles._digest(wheel)
    if wheel_size > MAX_BYTES:
        raise ValueError("Application wheel exceeds its size limit")
    metadata_root = f"amplifier_unified-{version}.dist-info"
    files, modes = {}, {}
    with zipfile.ZipFile(wheel) as package:
        entries = package.infolist()
        if len(entries) > bundles.MAX_FILES or sum(row.file_size for row in entries) > MAX_BYTES:
            raise ValueError("Application wheel exceeds its unpacking limit")
        for info in entries:
            name = str(bundles._path(info.filename))
            if (name in files or info.is_dir() or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG}
                    or any(part.endswith(".data") for part in name.split("/"))
                    or (".dist-info/" in name and not name.startswith(metadata_root + "/"))):
                raise ValueError("Application wheel has nonportable or duplicate members")
            content = package.read(info)
            if content[:4] in {b"\x7fELF", bytes.fromhex("feedface"), bytes.fromhex("feedfacf"),
                                bytes.fromhex("cefaedfe"), bytes.fromhex("cffaedfe"),
                                bytes.fromhex("cafebabe"), bytes.fromhex("bebafeca"),
                                bytes.fromhex("cafebabf"), bytes.fromhex("bfbafeca")} or content[:2] == b"MZ":
                raise ValueError("Native code belongs in the separately signed runtime")
            files[name] = content
            modes[name] = 0o755 if (info.external_attr >> 16) & 0o111 else 0o644
    try:
        metadata = BytesParser().parsebytes(files[metadata_root + "/METADATA"])
        wheel_metadata = BytesParser().parsebytes(files[metadata_root + "/WHEEL"])
        stamp = json.loads(files["amplifier_web/release-source.json"], object_pairs_hook=bundles._object)
        worker = files["amplifier_web/runtime_deps/pyproject.toml"]
    except (KeyError, UnicodeError) as error:
        raise ValueError("Application wheel is missing its selected identity or declarations") from error
    if (metadata.get("Name", "").replace("_", "-").lower() != "amplifier-unified"
            or metadata.get("Version") != version or wheel_metadata.get("Root-Is-Purelib") != "true"
            or wheel_metadata.get_all("Tag") != ["py3-none-any"]
            or stamp != {"schema": 1, "repository": "microsoft/amplifier-unified", "version": version, "revision": revision}):
        raise ValueError("Application wheel identity or portable layout changed")
    direct = {"url": wheel.as_uri(), "archive_info": {"hashes": {"sha256": wheel_hash}}}
    files[metadata_root + "/direct_url.json"] = _json(direct)
    files[metadata_root + "/INSTALLER"] = b"amplifier-consumer-composition\n"
    files[metadata_root + "/REQUESTED"] = b""
    record_name = metadata_root + "/RECORD"
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for name, content in sorted(files.items()):
        if name != record_name:
            writer.writerow([name, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("="), len(content)])
    writer.writerow([record_name, "", ""])
    files[record_name] = record.getvalue().encode()
    descriptor = {"schemaVersion": 1, "kind": "amplifier-application", "version": version, "revision": revision,
                  "wheel": {"filename": wheel.name, "sha256": wheel_hash, "size": wheel_size, "origin": wheel.as_uri()},
                  "contract": _contract(metadata, worker, files.get(REACH_SELECTION), files.get(SANDBOX_SELECTION)),
                  "files": [_facts(name, value, modes.get(name, 0o644)) for name, value in sorted(files.items())]}
    application_descriptor(descriptor)
    if bundles._digest(wheel) != wheel_hash:
        raise ValueError("Application wheel changed during packaging")
    _write_zip(output, files, APPLICATION, descriptor)
    return descriptor


def verify_application(wheel, archive, *, version, revision):
    """Verify the one retained application against its original qualified wheel.

    Publication and native producers reuse these bytes instead of regenerating
    installed metadata with a different build machine's local wheel address.
    """
    wheel = Path(wheel)
    bundles._regular(archive)
    package, value = _application_archive(archive)
    with package, zipfile.ZipFile(wheel) as original:
        if (value['version'] != version or value['revision'] != revision
                or value['wheel']['filename'] != wheel.name
                or value['wheel']['size'] != bundles._regular(wheel).st_size
                or value['wheel']['sha256'] != bundles._digest(wheel)):
            raise ValueError('Common application differs from its original qualified wheel')
        metadata = f'amplifier_unified-{version}.dist-info/'
        generated = {metadata + name for name in ('RECORD', 'INSTALLER', 'REQUESTED', 'direct_url.json')}
        wanted = {row['path']: row for row in value['files']}
        original_names = original.namelist()
        if (len(original_names) != len(set(original_names))
                or set(wanted) != (set(original_names) - generated) | generated):
            raise ValueError('Common application members differ from the original wheel')
        for name, row in wanted.items():
            body = package.read(name)
            if len(body) != row['size'] or hashlib.sha256(body).hexdigest() != row['sha256']:
                raise ValueError('Common application member bytes changed')
            if name not in generated and body != original.read(name):
                raise ValueError('Common application source differs from the original wheel')
        if (package.read(metadata + 'INSTALLER') != b'amplifier-consumer-composition\n'
                or package.read(metadata + 'REQUESTED') != b''):
            raise ValueError('Common application installation metadata changed')
        # RECORD belongs to this exact installed layout, not the wheel's RECORD.
        record = io.StringIO(newline='')
        writer = csv.writer(record, lineterminator='\n')
        for name, row in sorted(wanted.items()):
            if name != metadata + 'RECORD':
                writer.writerow([name, 'sha256=' + base64.urlsafe_b64encode(bytes.fromhex(row['sha256'])).decode().rstrip('='), row['size']])
        writer.writerow([metadata + 'RECORD', '', ''])
        if package.read(metadata + 'RECORD') != record.getvalue().encode():
            raise ValueError('Common application RECORD differs from its installed files')
    return value


def _record_paths(content, prefix):
    result = set()
    for row in csv.reader(content.decode().splitlines()):
        if len(row) != 3 or not row[0] or "\\" in row[0] or row[0].startswith("/"):
            raise ValueError("Invalid installed distribution RECORD")
        name = str(bundles._path(posixpath.normpath(prefix + "/" + row[0])))
        if name in result:
            raise ValueError("Duplicate installed distribution member")
        result.add(name)
    return result


def write_manifest(application_archive, runtime_archive, output, *, expected_runtime_inputs=None):
    """Producer selects a complete inventory without rebuilding the runtime.

    When reusing a runtime, pass its independently selected input-closure digest;
    the ordinary complete graph/import qualification still follows composition.
    """
    package, application = _application_archive(application_archive)
    with package:
        _, runtime = _read_runtime_manifest(runtime_archive)
        if expected_runtime_inputs is not None and (
                not _sha(expected_runtime_inputs) or expected_runtime_inputs != runtime["composition"]["inputSha256"]):
            raise ValueError("Selected runtime input closure does not match")
        value = composed_manifest(application, runtime)
    with Path(output).open("xb") as stream:
        stream.write(_json(value))
    return value


def _runtime_from_manifest(original, read_member, application_archive, *, target):
    """Derive the exact reusable inventory from an already verified complete host."""
    package, application = _application_archive(application_archive)
    with package:
        if (original["version"] != application["version"] or original["source"] != application["revision"]):
            raise ValueError("Runtime extraction requires the native host's original application")
        prefix = site_packages(target)
        metadata_root = f"amplifier_unified-{application['version']}.dist-info"
        record_name = prefix + "/" + metadata_root + "/RECORD"
        files = {row["path"]: row for row in original["files"]}
        if record_name not in files:
            raise ValueError("Native host has no application installation RECORD")
        removed = _record_paths(read_member(record_name), prefix)
        if not removed or not removed <= files.keys():
            raise ValueError("Application RECORD does not match the native host inventory")
        if any(name.startswith(prefix + "/" + metadata_root + "/") and name not in removed for name in files):
            raise ValueError("Application RECORD leaves installed metadata in the runtime")
        generated = {metadata_root + "/" + name for name in ("RECORD", "direct_url.json", "INSTALLER", "REQUESTED")}
        for row in application["files"]:
            name = prefix + "/" + row["path"]
            if row["path"] not in generated and (name not in removed or files.get(name, {}).get("sha256") != row["sha256"]):
                raise ValueError("Native host application differs from the common original wheel")
        reverse_application_dependency = False
        for name in files:
            if name.endswith(".dist-info/RECORD") and name != record_name and name.startswith(prefix + "/"):
                if removed & _record_paths(read_member(name), prefix):
                    raise ValueError("Application and runtime distributions share an installed file")
            if name.endswith(".dist-info/METADATA") and name not in removed and name.startswith(prefix + "/"):
                metadata = BytesParser().parsebytes(read_member(name))
                # Bootstrap does not resolve dependencies. A reverse dependency
                # retains its already-qualified exact application version.
                # Match the entire normalized distribution name: the separate
                # amplifier-unified-llm-client dependency does not name this app.
                for item in metadata.get_all("Requires-Dist", []):
                    dependency = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", item)
                    if dependency and re.sub(r"[-_.]+", "-", dependency[1]).lower() == "amplifier-unified":
                        reverse_application_dependency = True
        wheels = original.get("build_inputs", {}).get("wheels", [])
        app_rows = [row for row in wheels if row.get("name") == "amplifier-unified"]
        if app_rows != [{"name": "amplifier-unified", "version": application["version"], "sha256": application["wheel"]["sha256"]}]:
            raise ValueError("Native graph does not bind the common application wheel")
        result = json.loads(_json(original))
        result["files"] = [row for row in original["files"] if row["path"] not in removed]
        result["build_inputs"]["wheels"] = [row for row in wheels if row["name"] != "amplifier-unified"]
        app_version = application["version"] if reverse_application_dependency else None
        result["composition"] = {"schemaVersion": 1, "kind": "amplifier-runtime", "applicationContract": application["contract"],
                                 "applicationVersion": app_version,
                                 "inputSha256": runtime_input_digest(result, application["contract"], application_version=app_version)}
        runtime_descriptor(result)
    return result


def _runtime_from_host(host, application_archive, *, expected_manifest_sha256, target):
    """Derive the exact reusable inventory from an unpacked complete host."""
    host = Path(host)
    original = bundles.validate_bundle(host, expected_sha256=expected_manifest_sha256, target=target)
    return _runtime_from_manifest(original, lambda name: (host / name).read_bytes(),
                                  application_archive, target=target)


def _verify_runtime_split(expected, runtime_archive):
    runtime_archive = Path(runtime_archive)
    bundles._regular(runtime_archive)
    raw, value = _read_runtime_manifest(runtime_archive)
    if raw != _json(expected):
        raise ValueError("Reusable runtime differs from the final complete host")
    wanted = {row["path"]: row for row in expected["files"]}
    wanted[bundles.MANIFEST] = _facts(bundles.MANIFEST, raw)
    with zipfile.ZipFile(runtime_archive) as package:
        entries = package.infolist()
        names = [str(bundles._path(info.filename)) for info in entries]
        if len(names) != len(set(names)) or set(names) != wanted.keys():
            raise ValueError("Reusable runtime members differ from the final host inventory")
        for info in entries:
            row = wanted[info.filename]
            if (info.is_dir() or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG}
                    or stat.S_IMODE(info.external_attr >> 16) != row["mode"]
                    or info.file_size != row["size"]):
                raise ValueError("Reusable runtime member size, type or mode changed")
            with package.open(info) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]:
                    raise ValueError("Reusable runtime member bytes differ from the final host")
    return value


def verify_runtime(host, application_archive, runtime_archive, *, expected_manifest_sha256, target):
    """Verify an existing split against final signed bytes, without rebuilding it.

    Signing/notary owners call this after their last operation. The same
    extraction rules as package_runtime bind every retained file and signing
    fact to the full host; streaming the ZIP avoids another large stage.
    """
    expected = _runtime_from_host(host, application_archive,
                                  expected_manifest_sha256=expected_manifest_sha256, target=target)
    return _verify_runtime_split(expected, runtime_archive)


def verify_runtime_archive(host_archive, application_archive, runtime_archive, *,
                           expected_archive_sha256, expected_manifest_sha256, target):
    """Verify an existing split directly against its sealed complete-host ZIP.

    Streaming both ZIPs keeps the exact member-hash, mode and inventory checks
    of stage_archive + verify_runtime without unpacking thousands of files or
    failing on case-insensitive filesystems (e.g. Linux terminfo on macOS).
    """
    original = bundles.validate_archive(
        host_archive, expected_archive_sha256=expected_archive_sha256,
        expected_sha256=expected_manifest_sha256, target=target)
    with zipfile.ZipFile(host_archive) as host_zip:
        expected = _runtime_from_manifest(original, host_zip.read, application_archive, target=target)
    return _verify_runtime_split(expected, runtime_archive)


def package_runtime(host, application_archive, output, *, expected_manifest_sha256, target):
    """Split an already qualified native host; never modify its signed bytes."""
    host, output = Path(host), Path(output)
    result = _runtime_from_host(host, application_archive,
                                expected_manifest_sha256=expected_manifest_sha256, target=target)
    _write_zip(output, {row["path"]: host / row["path"] for row in result["files"]}, bundles.MANIFEST, result)
    # Reuse the normal safe archive reader and its full byte/mode checks without
    # unpacking the copied archive a second time onto temp disk.
    bundles.validate_archive(output, expected_archive_sha256=bundles._digest(output),
                             expected_sha256=hashlib.sha256(_json(result)).hexdigest(), target=target)
    return result
