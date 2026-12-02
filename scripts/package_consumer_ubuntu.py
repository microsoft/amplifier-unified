#!/usr/bin/env python3
"""Build an Ubuntu bootstrap package; personal setup runs only on first launch.

dpkg owns this bootstrap and its Python. Amplifier owns its separate per-user
application, services and data; package upgrade/removal never walks user homes.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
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


def compose(*, archive, archive_sha256, target, cache, output):
    if target not in ARCHITECTURES:
        raise ValueError("The Ubuntu package requires a Linux target")
    archive, output = Path(archive), Path(output)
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
        desktop = package / "usr/share/applications/amplifier-setup.desktop"
        desktop.parent.mkdir(parents=True)
        desktop.write_text("[Desktop Entry]\nType=Application\nName=Set up Amplifier\n"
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
        installed_size = sum(path.stat().st_size for path in package.rglob("*") if path.is_file())
        (control / "control").write_text(
            "Package: amplifier-setup\nVersion: " + metadata["version"] + "\n"
            "Section: utils\nPriority: optional\nArchitecture: " + ARCHITECTURES[target] + "\n"
            "Maintainer: Amplifier contributors\n"
            "Homepage: https://github.com/microsoft/amplifier-unified\n"
            "Depends: ca-certificates\nInstalled-Size: " + str((installed_size + 1023) // 1024) + "\n"
            "Description: Install or repair Amplifier for your account\n"
            " Downloads a compatible release over public HTTPS. Keeps personal chats,\n"
            " settings and credentials outside package-owned files. Run amplifier-setup\n"
            " as your regular account after installing this package.\n")
        # No maintainer scripts, system service, credentials, certificate trust
        # or user-home operations run as part of apt/dpkg installation.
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
            "python": python, "installsApplication": False, "changesUserData": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "cache", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--target", choices=ARCHITECTURES, required=True)
    print(json.dumps(compose(**vars(parser.parse_args()))))


if __name__ == "__main__":
    main()
