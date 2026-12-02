#!/usr/bin/env python3
"""Compose Inno Setup around the shared online bootstrap, never the old shell."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from package_consumer_bootstrap import TARGETS, bootstrap, branding, digest, python_asset


def define(name, value):
    value = str(value)
    if any(character in value for character in '\r\n"'):
        raise ValueError("Invalid Inno Setup source input")
    return '#define ' + name + ' "' + value + '"\n'


def compose(*, archive, archive_sha256, target, output, compiler=None, sign_tool=None):
    if target not in {"windows-x86_64", "windows-aarch64"}:
        raise ValueError("Inno Setup requires a Windows target")
    archive, output = Path(archive), Path(output)
    metadata = bootstrap(archive, archive_sha256)
    asset = python_asset(target)
    output.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(archive, output / "bootstrap.pyz")
    shutil.copyfile(ROOT / "packaging/consumer/windows/setup.iss", output / "setup.iss")
    shutil.copyfile(branding("amplifier-windows.ico"), output / "amplifier-windows.ico")
    notices = output / "notices"
    notices.mkdir()
    shutil.copyfile(branding("LICENSE"), notices / "Amplifier-branding-LICENSE.txt")
    for name, expected in asset["notices"].items():
        source = ROOT / "packaging/consumer/python/notices" / TARGETS[target] / name
        if source.is_symlink() or digest(source) != expected:
            raise ValueError("The private interpreter's license notice changed")
        shutil.copyfile(source, notices / name)
    definitions = {"BootstrapVersion": metadata["version"], "Target": target,
                   "AllowedArchitecture": "arm64" if target == "windows-aarch64" else "x64compatible",
                   "PythonURL": asset["url"], "PythonSHA256": asset["sha256"], "PythonSize": asset["size"]}
    if sign_tool:
        definitions["BootstrapSignTool"] = sign_tool
    (output / "selection.iss").write_text("".join(define(name, value) for name, value in definitions.items()))
    result = {"schemaVersion": 1, "kind": "windows-inno-online-bootstrap", "target": target,
              "version": metadata["version"], "source": metadata["source"],
              "bootstrapSha256": archive_sha256, "pythonArchiveSha256": asset["sha256"],
              "compiled": False, "signed": False, "nativeInstallQualified": False}
    if compiler:
        subprocess.run([str(compiler), str(output / "setup.iss")], check=True, timeout=180)
        executable = output / "output" / f"AmplifierSetup-{metadata['version']}-{target}.exe"
        if not executable.is_file():
            raise ValueError("Inno Setup did not produce its selected executable")
        result.update(compiled=True, file=str(executable), sha256=digest(executable))
        # A configured SignTool is not a verified Authenticode receipt.
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--target", choices=("windows-x86_64", "windows-aarch64"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--sign-tool", help="Inno SignTool name configured on the build machine")
    print(json.dumps(compose(**vars(parser.parse_args()))))


if __name__ == "__main__":
    main()
