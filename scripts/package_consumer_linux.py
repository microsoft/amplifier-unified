#!/usr/bin/env python3
"""Compose a user-owned Linux/WSL installer from an unchanged canonical host ZIP."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import stat
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from amplifier_web.consumer_bundles import stage_archive
from package_consumer_host import TARGETS, SOURCE_REVISION, digest, python_support


def header(target, payload_digest):
    machine = target.removeprefix("linux-")
    value = '''#!/bin/sh
set -eu
umask 077
case "${1:-}" in --help|-h) echo 'Amplifier Linux installer: [--headless] [--foreground | --no-start] [--no-open] [--adopt-existing | --continue-setup] [--windows-sign-in] [--destination FOLDER] [--port PORT] [--result FILE]'; exit 0 ;; esac
if [ "$(id -u)" = 0 ]; then echo 'Run this installer as your regular account, without sudo.' >&2; exit 1; fi
if [ "$(uname -s)" != Linux ]; then echo 'Use the installer for this operating system.' >&2; exit 1; fi
case "$(uname -m)" in aarch64|arm64) arch=aarch64 ;; x86_64|amd64) arch=x86_64 ;; *) arch=unsupported ;; esac
if [ "$arch" != '@ARCH@' ]; then echo 'Use the installer for this processor.' >&2; exit 1; fi
for tool in tar tail sha256sum mktemp chmod rm; do
  command -v "$tool" >/dev/null 2>&1 || { echo "This Linux installation needs the standard $tool utility." >&2; exit 1; }
done
work="$(mktemp -d /tmp/amplifier-setup.XXXXXXXX)"
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
tail -n +@LINE@ "$0" > "$work/payload.tar.gz"
printf '%s  %s\n' '@SHA@' "$work/payload.tar.gz" | sha256sum -c - >/dev/null
tar --no-same-owner -xzf "$work/payload.tar.gz" -C "$work"
"$work/python/bin/python3.13" -B -I "$work/setup.py" "$@"
exit $?
__AMPLIFIER_PAYLOAD__
'''
    value = value.replace("@ARCH@", machine).replace("@SHA@", payload_digest)
    return value.replace("@LINE@", str(value.count("\n") + 1)).encode()


def compose(*, archive, output, archive_sha256, manifest_sha256, target, cache):
    if target not in {"linux-aarch64", "linux-x86_64"}:
        raise ValueError("Linux setup requires a Linux host payload")
    archive, output, cache = (Path(path).resolve() for path in (archive, output, cache))
    if output.exists():
        raise ValueError("Use a new installer output directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".linux-setup-", dir=output.parent) as temporary:
        work = Path(temporary)
        staged = stage_archive(archive, work / "host", expected_archive_sha256=archive_sha256,
                               expected_sha256=manifest_sha256, target=target)
        manifest = json.loads((work / "host/bundle.json").read_bytes())
        package = work / "package"; package.mkdir()
        support = python_support()
        python_input = support.prepare(TARGETS[target], cache, package / "python")
        if python_input != manifest["build_inputs"]["python"]:
            raise ValueError("Bootstrap Python differs from the selected host runtime")
        delivery = {"target": target,
                    "url": f"https://github.com/microsoft/amplifier-unified/releases/download/v{staged['version']}/amplifier-unified-{staged['version']}-{target}.zip",
                    "sha256": archive_sha256, "manifestSha256": manifest_sha256}
        from amplifier_web.consumer_updates import validate_delivery
        delivery = validate_delivery(delivery, version=staged["version"], target=target)
        selected = {"schemaVersion": 1, "version": staged["version"], "revision": staged["source"],
                    "target": target, "delivery": delivery}
        (package / "delivery.json").write_text(json.dumps(selected, sort_keys=True) + "\n")
        shutil.copyfile(archive, package / "host.zip")
        for name in ("consumer_bundles.py", "consumer_browser_setup.py"):
            shutil.copyfile(work / "host/python/lib/python3.13/site-packages/amplifier_web" / name,
                            package / name)
        icon = Path("static/branding/icons/amplifier-icon-128.png")
        (package / icon).parent.mkdir(parents=True)
        shutil.copyfile(work / "host/python/lib/python3.13/site-packages/amplifier_web" / icon,
                        package / icon)
        shutil.copyfile(ROOT / "packaging/consumer/linux/setup.py", package / "setup.py")
        # The bare private interpreter contains no app/worker dependency graph.
        # Only the canonical host ZIP carries that graph; setup verifies it with
        # the copied canonical verifier before entering its normal setup API.
        shutil.rmtree(work / "host")
        payload = work / "payload.tar.gz"
        with tarfile.open(payload, "w:gz", compresslevel=6) as tar:
            for path in sorted(package.rglob("*")):
                if path.is_symlink():
                    raise ValueError("Linux setup payload must contain ordinary files")
                if path.is_dir():
                    continue
                if not stat.S_ISREG(path.stat().st_mode):
                    raise ValueError("Linux setup payload must contain ordinary files")
                info = tar.gettarinfo(str(path), arcname=path.relative_to(package).as_posix())
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ""
                info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                with path.open("rb") as stream:
                    tar.addfile(info, stream)
        output.mkdir()
        installer = output / f"amplifier-unified-{staged['version']}-{target}.run"
        with installer.open("xb") as stream:
            stream.write(header(target, digest(payload)))
            with payload.open("rb") as content:
                shutil.copyfileobj(content, stream)
        installer.chmod(0o755)
        receipt = {**selected, "kind": "linux-user-installer", "installer": installer.name,
                   "sha256": digest(installer), "bootstrap": python_input,
                   "pythonSupportRevision": SOURCE_REVISION, "hostArchiveUnchanged": digest(package / "host.zip") == archive_sha256,
                   "published": False, "nativeInstallQualified": False,
                   "requirements": ["Linux glibc supported by selected private Python", "POSIX shell", "GNU tar", "coreutils"],
                   "limits": ["Background startup requires this account's systemd user manager",
                              "Browser/OS trust, WSL and reboot acceptance are separate checks"]}
        (output / "linux-installer.json").write_text(json.dumps(receipt, indent=2) + "\n")
        (output / "SHA256SUMS").write_text(receipt["sha256"] + "  " + installer.name + "\n")
        return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "output", "cache"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("archive-sha256", "manifest-sha256", "target"):
        parser.add_argument("--" + name, required=True)
    print(json.dumps(compose(**vars(parser.parse_args()))))
