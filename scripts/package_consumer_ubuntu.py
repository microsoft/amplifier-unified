#!/usr/bin/env python3
"""Build an Ubuntu bootstrap package; personal setup runs only on first launch.

dpkg owns this bootstrap and its Python. Amplifier owns its separate per-user
application, services and data; package upgrade/removal never walks user homes.
"""
from __future__ import annotations

import argparse
from email.parser import Parser
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from package_consumer_bootstrap import TARGETS, bootstrap, branding, digest
from package_consumer_host import python_support

ARCHITECTURES = {"linux-x86_64": "amd64", "linux-aarch64": "arm64"}
LAUNCHER = """#!/bin/sh
set -eu
if [ "$(id -u)" = 0 ]; then
  echo 'Open Amplifier setup as your regular account, without sudo.' >&2
  exit 1
fi
exec /usr/lib/amplifier-setup/python/bin/python3.13 -I -B /usr/lib/amplifier-setup/bootstrap.pyz "$@"
"""


def _desktop(archive, expected, destination):
    """Compose the exact native owner's package; never execute its scripts here."""
    archive = Path(archive)
    if archive.stat().st_size > 16 * 1024 * 1024 or digest(archive) != expected:
        raise ValueError("The selected native desktop package checksum differs")
    entries = {}
    for flag, prefix in [("--fsys-tarfile", ""), ("--ctrl-tarfile", "DEBIAN/")]:
        raw = subprocess.check_output(["dpkg-deb", flag, str(archive)], timeout=60)
        if len(raw) > 32 * 1024 * 1024:
            raise ValueError("The native desktop package is too large")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as package:
            for item in package:
                name = item.name.removeprefix("./")
                if name in {"", "."} and item.isdir():
                    continue
                path = Path(name)
                if (path.is_absolute() or ".." in path.parts or str(path) != name.rstrip("/")
                        or item.uid != 0 or item.gid != 0 or not (item.isdir() or item.isfile())):
                    raise ValueError("The native desktop package has an invalid entry")
                if item.isdir():
                    continue
                key = prefix + name
                if key in entries or item.mode not in {0o644, 0o755}:
                    raise ValueError("The native desktop package has a repeated or invalid file")
                entries[key] = (package.extractfile(item).read(), item.mode)
    required = {"usr/bin/amplifier-desktop", "usr/share/applications/io.github.bkrabach.Amplifier.desktop",
                "etc/apparmor.d/amplifier-desktop", "DEBIAN/control", "DEBIAN/conffiles", "DEBIAN/postinst", "DEBIAN/prerm"}
    if not required.issubset(entries):
        raise ValueError("The native desktop package is incomplete")
    metadata = Parser().parsestr(entries["DEBIAN/control"][0].decode())
    if (metadata.get("Package") != "amplifier-desktop" or metadata.get("Architecture") != "all"
            or not metadata.get("Depends") or "\n" in metadata["Depends"]):
        raise ValueError("Choose the native Amplifier desktop package")
    allowed = ("usr/lib/amplifier-desktop/", "usr/share/doc/amplifier-desktop/",
               "usr/share/icons/hicolor/")
    for name, (raw, mode) in entries.items():
        if name == "DEBIAN/control":
            continue
        if name not in required and not name.startswith(allowed):
            raise ValueError("The native package would replace an unrelated owner")
        target = destination / name
        if target.exists() or target.is_symlink():
            raise ValueError("The native desktop package overlaps the setup owner")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(mode)
    if digest(archive) != expected:
        raise ValueError("The selected native desktop package changed")
    return {"sha256": expected, "version": metadata["Version"], "depends": metadata["Depends"]}


def compose(*, archive, archive_sha256, target, cache, output, desktop=None, desktop_sha256=None):
    if target not in ARCHITECTURES:
        raise ValueError("The Ubuntu package requires a Linux target")
    archive, output = Path(archive), Path(output)
    if (desktop is None) != (desktop_sha256 is None):
        raise ValueError("Select the native package and its exact checksum together")
    metadata = bootstrap(archive, archive_sha256)
    if output.exists() or output.is_symlink():
        raise ValueError("Use a new Ubuntu package output file")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ubuntu-bootstrap-", dir=output.parent) as temporary:
        package = Path(temporary) / "package"
        control = package / "DEBIAN"
        program = package / "usr/lib/amplifier-setup"
        control.mkdir(parents=True)
        program.mkdir(parents=True)
        python = python_support().prepare(TARGETS[target], Path(cache), program / "python")
        shutil.copyfile(archive, program / "bootstrap.pyz")
        entry = package / "usr/bin/amplifier-setup"
        entry.parent.mkdir(parents=True)
        entry.write_text(LAUNCHER)
        entry.chmod(0o755)
        desktop_entry = package / "usr/share/applications/amplifier-setup.desktop"
        desktop_entry.parent.mkdir(parents=True)
        desktop_entry.write_text("[Desktop Entry]\nType=Application\nName=Set up Amplifier\n"
                           "Comment=Install or repair Amplifier, keeping your chats\n"
                           "Exec=amplifier-setup\nTerminal=true\nIcon=amplifier\n"
                           "Categories=Development;\n")
        icon = package / "usr/share/icons/hicolor/256x256/apps/amplifier.png"
        icon.parent.mkdir(parents=True)
        shutil.copyfile(branding("amplifier-icon-256.png"), icon)
        documentation = package / "usr/share/doc/amplifier-setup"
        documentation.mkdir(parents=True)
        shutil.copyfile(ROOT / "LICENSE", documentation / "copyright")
        shutil.copyfile(branding("LICENSE"), documentation / "branding-LICENSE")
        native = _desktop(desktop, desktop_sha256, package) if desktop else None
        if native:
            desktop_entry.unlink()  # One visible app; its first run invokes the setup owner.
        installed_size = sum(path.stat().st_size for path in package.rglob("*") if path.is_file())
        (control / "control").write_text(
            "Package: amplifier-setup\nVersion: " + metadata["version"] + "\n"
            "Section: utils\nPriority: optional\nArchitecture: " + ARCHITECTURES[target] + "\n"
            "Maintainer: Amplifier contributors\n"
            "Homepage: https://github.com/microsoft/amplifier-unified\n"
            "Depends: ca-certificates" + (", " + native["depends"] if native else "") + "\n"
            + ("Replaces: amplifier-desktop\nConflicts: amplifier-desktop\n" if native else "")
            + "Installed-Size: " + str((installed_size + 1023) // 1024) + "\n"
            "Description: Install or repair Amplifier for your account\n"
            " Downloads a compatible release over public HTTPS. Keeps personal chats,\n"
            " settings and credentials outside package-owned files. Run amplifier-setup\n"
            " as your regular account after installing this package.\n")
        # Native maintainer scripts load/remove only the native owner's AppArmor
        # profile. No service, trust, account or home setup runs under dpkg/root.
        for path in package.rglob("*"):
            if path.is_symlink():
                raise ValueError("Bootstrap package entries must be ordinary files")
            if path.is_dir():
                path.chmod(0o755)
            else:
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        subprocess.run(["dpkg-deb", "--root-owner-group", "--build", str(package), str(output)],
                       check=True, capture_output=True, text=True, timeout=180)
    if digest(archive) != archive_sha256:
        raise ValueError("The selected setup bootstrap changed during packaging")
    return {"schemaVersion": 1, "kind": "ubuntu-online-bootstrap", "target": target,
            "version": metadata["version"], "source": metadata["source"],
            "file": str(output), "sha256": digest(output), "bootstrapSha256": archive_sha256,
            "python": python, "installsApplication": False, "changesUserData": False,
            "desktop": native, "installsNativeClient": native is not None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "cache", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--target", choices=ARCHITECTURES, required=True)
    parser.add_argument("--desktop", type=Path)
    parser.add_argument("--desktop-sha256")
    print(json.dumps(compose(**vars(parser.parse_args()))))


if __name__ == "__main__":
    main()
