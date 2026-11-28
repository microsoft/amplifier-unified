#!/usr/bin/env python3
"""Compose a native client and an unchanged, validated Unified host bundle.

This is a build-time staging operation. It neither installs nor starts either
product. The canonical host's native files must be signed before its inventory
is generated. Embed that host as a sealed archive, then sign/notarize the outer
native application: signing must never rewrite inventoried host executable bytes.
The host remains independently installable and owns its own update lifecycle.
This builder neither establishes signature qualification nor implements first-run
installation; development inputs remain development packages.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import zipfile


def _host_validator():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from amplifier_web.consumer_bundles import validate_bundle
    return validate_bundle


def _relative(value: object) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ValueError("Native client entrypoint must be a relative POSIX path.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("Native client entrypoint must stay inside the client bundle.")
    return path


def _client_metadata(path: Path, target: str) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("A regular native client build manifest is required.")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    platform = target.split("-", 1)[0]
    expected_product = {
        "darwin": "amplifier-client-macos", "windows": "amplifier-client-windows"
    }.get(platform)
    if expected_product is None:
        raise ValueError("Desktop packages are supported for macOS and Windows only.")
    if not isinstance(metadata, dict) or metadata.get("schema_version") != 1 or metadata.get("product") != expected_product:
        raise ValueError("Native client manifest does not match the desktop platform.")
    targets = metadata.get("targets")
    if not isinstance(targets, list) or target not in targets or any(
        not isinstance(item, str) or item not in {f"{platform}-aarch64", f"{platform}-x86_64"} for item in targets
    ):
        raise ValueError("Native client manifest does not include the requested target.")
    if not isinstance(metadata.get("version"), str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", metadata["version"]
    ):
        raise ValueError("Native client manifest needs a version.")
    if not isinstance(metadata.get("source"), str) or not re.fullmatch(
        r"[0-9a-f]{40}", metadata["source"]
    ):
        raise ValueError("Native client manifest needs its exact source revision.")
    _relative(metadata.get("entrypoint"))
    return metadata


def _validate_client_tree(root: Path, *, mac: bool) -> None:
    """Retain ordinary macOS framework links, never copy external referents."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Native client must be a directory, not a symbolic link.")
    resolved_root = root.resolve()
    for folder, directories, files in os.walk(root, followlinks=False):
        for name in directories + files:
            entry = Path(folder) / name
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                if not mac:
                    raise ValueError("Windows client staging cannot contain symbolic links.")
                target = os.readlink(entry)
                if os.path.isabs(target):
                    raise ValueError("Native client contains an absolute symbolic link.")
                try:
                    destination = entry.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise ValueError("Native client contains a broken or cyclic symbolic link.") from exc
                if not destination.is_relative_to(resolved_root):
                    raise ValueError("Native client symbolic link leaves its bundle.")
            elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError("Native client contains an unsupported special file.")


def _seal_host(host: Path, bundle: dict, archive: Path) -> str:
    """Create a reproducible archive which outer native signing cannot rewrite."""
    inventory = {row["path"]: row for row in bundle["files"]}
    manifest = (host / "bundle.json").read_bytes()
    inventory["bundle.json"] = {
        "size": len(manifest), "sha256": hashlib.sha256(manifest).hexdigest(), "mode": 0o644,
    }
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as output:
        for name, row in sorted(inventory.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | row["mode"]) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with (host / name).open("rb") as source, output.open(info, "w", force_zip64=True) as destination:
                shutil.copyfileobj(source, destination)
    # Check the bytes actually archived, not merely a preceding source snapshot.
    with zipfile.ZipFile(archive) as result:
        for name, row in inventory.items():
            if result.getinfo(name).file_size != row["size"]:
                raise ValueError("Host bundle changed while composing the desktop package.")
            with result.open(name) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != row["sha256"]:
                raise ValueError("Host bundle changed while composing the desktop package.")
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def compose(client: Path, client_manifest: Path, host: Path, output: Path, *, target: str,
            expected_host_sha256: str) -> dict:
    """Create a fresh staging directory, retaining the host payload byte-for-byte.

    The client build provides schema_version/product/version/source/targets and
    entrypoint in its manifest. Target metadata is a build claim, not native
    execution or signing qualification. No internet or package installer is used.
    """
    client, client_manifest, host, output = map(Path, (client, client_manifest, host, output))
    metadata = _client_metadata(client_manifest, target)
    validate_bundle = _host_validator()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_host_sha256):
        raise ValueError("A SHA256 digest from the selected host release is required.")
    bundle = validate_bundle(host, expected_sha256=expected_host_sha256, target=target)
    if bundle["target"] != target:
        raise ValueError("Host bundle and native client must target the same platform and architecture.")
    mac = target.startswith("darwin-")
    _validate_client_tree(client, mac=mac)
    entrypoint = client.joinpath(*_relative(metadata["entrypoint"]).parts)
    if not entrypoint.is_file():
        raise ValueError("Native client entrypoint is missing.")
    if mac and (client.suffix != ".app" or not (client / "Contents/Info.plist").is_file()):
        raise ValueError("macOS client staging must be an application bundle.")
    if mac and not metadata["entrypoint"].startswith("Contents/MacOS/"):
        raise ValueError("macOS client entrypoint must be inside Contents/MacOS.")
    embedded = Path("Contents/Resources/Host") if mac else Path("support/host")
    if (client / embedded).exists() or (client / embedded).is_symlink():
        raise ValueError("Native client already contains a host payload.")
    resolved_output = output.resolve()
    if output.exists() or output.is_symlink():
        raise ValueError("Desktop output must be a new directory.")
    for source in (client, host):
        if resolved_output.is_relative_to(source.resolve()):
            raise ValueError("Desktop output cannot be inside an input bundle.")
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".desktop-stage-", dir=output.parent))
    try:
        native_name = client.name if mac else "Amplifier"
        staged_client = stage / native_name
        shutil.copytree(client, staged_client, symlinks=True)
        _validate_client_tree(staged_client, mac=mac)
        staged_archive = staged_client / embedded / "host.zip"
        archive_digest = _seal_host(host, bundle, staged_archive)
        copied_bundle = validate_bundle(host, expected_sha256=expected_host_sha256, target=target)
        original_bytes = (host / "bundle.json").read_bytes()
        if copied_bundle != bundle:
            raise ValueError("Host bundle changed while composing the desktop package.")
        receipt = {
            "schema_version": 1,
            "product": "amplifier-desktop",
            "target": target,
            "client": {**metadata, "path": native_name},
            "host": {
                "version": bundle["version"], "source": bundle["source"],
                "path": (Path(native_name) / embedded / "host.zip").as_posix(),
                "format": "zip", "archive_sha256": archive_digest,
                "manifest_sha256": hashlib.sha256(original_bytes).hexdigest(),
            },
            "stage": "unsigned",
            "signing_required_after_composition": True,
        }
        (stage / "desktop.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        if output.exists() or output.is_symlink():
            raise ValueError("Desktop output appeared during composition.")
        stage.rename(output)
        return receipt
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True, help="Staged .app or Windows client directory")
    parser.add_argument("--client-manifest", type=Path, required=True, help="Native build identity and target metadata")
    parser.add_argument("--host", type=Path, required=True, help="Canonical complete Unified host bundle")
    parser.add_argument("--output", type=Path, required=True, help="New unsigned desktop staging directory")
    parser.add_argument("--target", required=True)
    parser.add_argument("--host-manifest-sha256", required=True,
                        help="Expected bundle.json SHA256 from the selected host release")
    args = parser.parse_args()
    try:
        receipt = compose(args.client, args.client_manifest, args.host, args.output, target=args.target,
                          expected_host_sha256=args.host_manifest_sha256)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"Desktop packaging failed: {exc}\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
