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
import subprocess
import sys
import tempfile


def _host_validator():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from amplifier_web.consumer_bundles import stage_archive
    return stage_archive


def verify_windows_setup(directory: Path, archive: Path, bundle: dict,
                         archive_sha256: str, manifest_sha256: str,
                         producer_source: Path | None = None, *,
                         current_verifier: bool = False) -> None:
    """Verify retained compiler inputs against their exact committed producer."""
    if producer_source is not None:
        source = Path(producer_source).resolve(strict=True)
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, text=True).strip()
        if (revision != bundle['source'] or subprocess.check_output(
                ['git', 'status', '--porcelain'], cwd=source)):
            raise ValueError('Native verification requires the unchanged selected producer source.')
        if current_verifier:
            # Explicit later observation: current validation policy, unchanged
            # retained compiler inputs. Do not pretend the historical verifier
            # accepted the newer observation or replace any original receipt.
            program = '''import sys
from pathlib import Path
current,source,directory,archive,revision,version,archive_hash,manifest_hash=sys.argv[1:]
sys.path.insert(0,str(Path(current)/'scripts'))
import windows_consumer_release as native
native.verify_packaged(Path(directory),Path(archive),revision,version,
    archive_sha256=archive_hash,manifest_sha256=manifest_hash,
    script_dir=Path(source)/'scripts')
'''
            subprocess.run([sys.executable, '-B', '-I', '-c', program,
                            str(Path(__file__).resolve().parent.parent), str(source),
                            str(Path(directory).resolve()), str(Path(archive).resolve()),
                            bundle['source'], bundle['version'], archive_sha256, manifest_sha256], check=True)
            return
        # Separate interpreters keep current composition imports separate from
        # the retained verifier's own canonical modules and compiler inputs.
        program = '''import json,sys
from pathlib import Path
source,directory,archive,revision,version,archive_hash,manifest_hash=sys.argv[1:]
sys.path.insert(0,str(Path(source)/'scripts'))
import windows_consumer_release as native
native.verify_packaged(Path(directory),Path(archive),revision,version,
    archive_sha256=archive_hash,manifest_sha256=manifest_hash)
'''
        subprocess.run([sys.executable, '-B', '-I', '-c', program, str(source),
                        str(Path(directory).resolve()), str(Path(archive).resolve()),
                        bundle['source'], bundle['version'], archive_sha256, manifest_sha256], check=True)
        return
    if current_verifier:
        raise ValueError('Explicit later validation requires the exact retained producer source.')
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import windows_consumer_release as native
    native.verify_packaged(directory, archive, bundle['source'], bundle['version'],
                          archive_sha256=archive_sha256, manifest_sha256=manifest_sha256)


def _embed_windows_setup(directory: Path, archive: Path, destination: Path, bundle: dict,
                         archive_sha256: str, manifest_sha256: str,
                         producer_source: Path | None = None) -> dict:
    """Reuse the canonical native setup producer and its complete receipt."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import windows_consumer_release as native
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("The selected native setup build must be a directory.")
    verify_windows_setup(directory, archive, bundle, archive_sha256, manifest_sha256, producer_source)
    report = json.loads((directory / native.REPORT).read_bytes())
    asset = report["exe"]
    staged = destination / "Setup.exe"
    shutil.copyfile(directory / asset["name"], staged)
    if staged.stat().st_size != asset["bytes"] or hashlib.sha256(staged.read_bytes()).hexdigest() != asset["sha256"]:
        raise ValueError("The native setup changed during composition.")
    selection = {"schema_version": 1, "asset_name": asset["name"], "version": bundle["version"],
                 "source": bundle["source"], "sha256": asset["sha256"], "bytes": asset["bytes"]}
    (destination / "setup.json").write_text(json.dumps(selection, indent=2) + "\n", encoding="utf-8")
    return selection


def _relative(value: object) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ValueError("Native client entrypoint must be a relative POSIX path.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("Native client entrypoint must stay inside the client bundle.")
    return path


def _client_metadata(path: Path, target: str, kind: str = "desktop") -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("A regular native client build manifest is required.")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    platform = target.split("-", 1)[0]
    expected_product = {
        "darwin": "amplifier-client-macos", "windows": "amplifier-client-windows"
    }.get(platform)
    if kind == "host-setup":
        if platform != "darwin":
            raise ValueError("Standalone setup presentation is currently supplied only for macOS.")
        expected_product = "amplifier-host-setup-macos"
    elif kind != "desktop":
        raise ValueError("Unknown native package kind.")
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


def compose(client: Path, client_manifest: Path, host_archive: Path, output: Path, *, target: str,
            expected_host_sha256: str, expected_archive_sha256: str, kind: str = "desktop",
            windows_setup: Path | None = None, windows_producer_source: Path | None = None) -> dict:
    """Create a fresh staging directory, retaining the host payload byte-for-byte.

    The client build provides schema_version/product/version/source/targets and
    entrypoint in its manifest. Target metadata is a build claim, not native
    execution or signing qualification. No internet or package installer is used.
    """
    client, client_manifest, host_archive, output = map(Path, (client, client_manifest, host_archive, output))
    metadata = _client_metadata(client_manifest, target, kind)
    stage_archive = _host_validator()
    for checksum in (expected_host_sha256, expected_archive_sha256):
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise ValueError("Both SHA256 digests from the selected host release are required.")
    if host_archive.is_symlink() or not host_archive.is_file():
        raise ValueError("The selected host archive must be a regular file.")
    mac = target.startswith("darwin-")
    _validate_client_tree(client, mac=mac)
    if not mac and (target != "windows-x86_64" or windows_setup is None):
        raise ValueError("A full Windows package needs the selected x64 native host setup build.")
    if mac and (windows_setup is not None or windows_producer_source is not None):
        raise ValueError("Windows host setup cannot be included in a Mac package.")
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
    for source in (client, host_archive.parent):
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
        staged_archive.parent.mkdir(parents=True)
        shutil.copyfile(host_archive, staged_archive)
        verified = stage / "verified-host"
        stage_archive(staged_archive, verified, expected_archive_sha256=expected_archive_sha256,
                      expected_sha256=expected_host_sha256, target=target)
        original_bytes = (verified / "bundle.json").read_bytes()
        bundle = json.loads(original_bytes)  # stage_archive already checked every payload byte.
        asset_name = f"amplifier-unified-{bundle['version']}-{target}.zip"
        if host_archive.name != asset_name:
            raise ValueError("Select the original canonical host release archive.")
        shutil.rmtree(verified)
        # This file is inside the subsequently signed native container. First
        # run needs no out-of-bundle receipt or dependency download to select it.
        delivery = {"schema_version": 1, "version": bundle["version"], "source": bundle["source"],
                    "target": target, "asset_name": asset_name,
                    "archive_sha256": expected_archive_sha256, "manifest_sha256": expected_host_sha256}
        (staged_archive.parent / "delivery.json").write_text(json.dumps(delivery, indent=2) + "\n")
        (staged_archive.parent / "host.manifest.json").write_bytes(original_bytes)
        setup = None
        if windows_setup is not None:
            setup = _embed_windows_setup(Path(windows_setup), host_archive, staged_archive.parent,
                                         bundle, expected_archive_sha256, expected_host_sha256, windows_producer_source)
        receipt = {
            "schema_version": 1,
            "product": "amplifier-host-installer" if kind == "host-setup" else "amplifier-desktop",
            "target": target,
            "client": {**metadata, "path": native_name},
            "host": {
                "version": bundle["version"], "source": bundle["source"],
                "path": (Path(native_name) / embedded / "host.zip").as_posix(),
                "format": "zip", "archive_sha256": expected_archive_sha256,
                "asset_name": asset_name,
                "manifest_sha256": hashlib.sha256(original_bytes).hexdigest(),
            },
            "stage": "unsigned",
            "signing_required_after_composition": True,
        }
        if setup is not None:
            receipt["host_setup"] = setup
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
    parser.add_argument("--host-archive", type=Path, required=True, help="Original canonical standalone host ZIP")
    parser.add_argument("--output", type=Path, required=True, help="New unsigned desktop staging directory")
    parser.add_argument("--target", required=True)
    parser.add_argument("--kind", choices=("desktop", "host-setup"), default="desktop",
                        help="Full native client or standalone Mac host setup presentation")
    parser.add_argument("--host-manifest-sha256", required=True,
                        help="Expected bundle.json SHA256 from the selected host release")
    parser.add_argument("--host-archive-sha256", required=True, help="Selected standalone archive SHA256")
    parser.add_argument("--windows-setup", type=Path, help="Exact canonical build-packaged output directory for Windows")
    parser.add_argument("--windows-producer-source", type=Path, help="Clean exact source checkout for a retained Windows setup")
    args = parser.parse_args()
    try:
        receipt = compose(args.client, args.client_manifest, args.host_archive, args.output, target=args.target,
                          kind=args.kind,
                          windows_setup=args.windows_setup,
                          windows_producer_source=args.windows_producer_source,
                          expected_host_sha256=args.host_manifest_sha256,
                          expected_archive_sha256=args.host_archive_sha256)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"Desktop packaging failed: {exc}\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
