#!/usr/bin/env python3
"""Package the one online setup reader, without an application or resolver."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import stat
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_MODULES = ("release_channels", "consumer_composition", "consumer_bundles", "consumer_online")
MODULES = (*ORIGINAL_MODULES, "update_diagnostics", "windows_files")
TARGETS = {
    "darwin-aarch64": "aarch64-apple-darwin", "darwin-x86_64": "x86_64-apple-darwin",
    "linux-aarch64": "aarch64-unknown-linux-gnu", "linux-x86_64": "x86_64-unknown-linux-gnu",
    "windows-aarch64": "aarch64-pc-windows-msvc", "windows-x86_64": "x86_64-pc-windows-msvc",
}


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def branding(name):
    """Use the unchanged official artwork selected by its upstream receipt."""
    folder = ROOT / "packaging/consumer/branding"
    selected = json.loads((folder / "origin.json").read_bytes())["files"][name]
    path = folder / name
    if path.is_symlink() or digest(path) != selected["sha256"]:
        raise ValueError("The selected official Amplifier artwork changed")
    return path


def public_url(value):
    address = urlsplit(value)
    if (address.scheme != "https" or address.hostname != "github.com"
            or address.username or address.password or address.port or address.query or address.fragment
            or not re.fullmatch(r"/microsoft/amplifier-unified/releases/download/v\d+\.\d+\.\d+/[A-Za-z0-9][A-Za-z0-9._-]*", address.path)
            or any(character.isspace() or ord(character) < 32 for character in value)):
        raise ValueError("Use an immutable public Amplifier release asset URL")
    return value


def bootstrap(path, expected_sha256):
    path = Path(path)
    if (path.is_symlink() or not path.is_file()
            or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
            or digest(path) != expected_sha256):
        raise ValueError("The shared setup bootstrap differs from its selected checksum")
    with zipfile.ZipFile(path) as package:
        expected = {"__main__.py", "amplifier_web/__init__.py", "LICENSE", "bootstrap.json"}
        expected.update(f"amplifier_web/{name}.py" for name in ORIGINAL_MODULES)
        # Native composition may reuse an immutable original or diagnostics-only
        # bootstrap. New builds include diagnostics and Windows private directory
        # support; no other partial inventory is valid.
        with_diagnostics = expected | {"amplifier_web/update_diagnostics.py"}
        current = expected | {f"amplifier_web/{name}.py" for name in MODULES}
        names = package.namelist()
        if (len(names) != len(set(names)) or set(names) not in (
                expected, with_diagnostics, current)):
            raise ValueError("The shared setup bootstrap has an unexpected source inventory")
        metadata = json.loads(package.read("bootstrap.json"))
    if metadata.get("schemaVersion") != 1 or metadata.get("pythonMinimum") != "3.13":
        raise ValueError("The setup bootstrap requires a different interpreter contract")
    return metadata


def python_asset(target, *, root=ROOT):
    if target not in TARGETS:
        raise ValueError("Choose a supported bootstrap target")
    lock = json.loads((root / "packaging/consumer/python/lock.json").read_bytes())
    return next(row for row in lock["assets"] if row["target"] == TARGETS[target])


def build(output, *, version, source, root=ROOT):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError("Select the bootstrap version and exact source revision")
    output = Path(output)
    # Git checkouts may use CRLF on Windows. Package the same UTF-8 text with
    # LF endings on every producer so another platform can verify its bytes.
    contents = {f"amplifier_web/{name}.py": (root / f"amplifier_web/{name}.py").read_text(encoding="utf-8").encode("utf-8")
                for name in MODULES}
    contents.update({
        "amplifier_web/__init__.py": b"",
        "__main__.py": ("import sys\nif sys.version_info < (3, 13):\n"
                        "    raise SystemExit('Amplifier setup requires its Python 3.13 bootstrap.')\n"
                        "from amplifier_web.consumer_online import main\nraise SystemExit(main())\n").encode(),
        "LICENSE": (root / "LICENSE").read_text(encoding="utf-8").encode("utf-8"),
        "bootstrap.json": (json.dumps({"schemaVersion": 1, "version": version, "source": source,
                                       "pythonMinimum": "3.13"}, sort_keys=True) + "\n").encode(),
    })
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as package:
        for name, data in sorted(contents.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            package.writestr(info, data)
    return {"file": str(output), "sha256": digest(output), "version": version, "source": source}


def shell(output, *, archive, archive_sha256, url, root=ROOT):
    bootstrap(archive, archive_sha256)
    template = (root / "packaging/consumer/install.sh.in").read_text()
    choices = []
    for target in TARGETS:
        if target.startswith("windows-"):
            continue
        asset = python_asset(target, root=root)
        choices.append("  " + target + ") python_url=" + shlex.quote(asset["url"])
                       + "; python_sha256=" + shlex.quote(asset["sha256"])
                       + "; python_executable=" + shlex.quote("python/" + asset["executable"]) + " ;;")
    rendered = template.replace("@BOOTSTRAP_URL@", shlex.quote(public_url(url)))
    rendered = rendered.replace("@BOOTSTRAP_SHA256@", shlex.quote(archive_sha256))
    rendered = rendered.replace("  # @PYTHON_TARGETS@", "\n".join(choices))
    if re.search(r"@[A-Z_]+@", rendered):
        raise ValueError("The shell bootstrap template has an unresolved input")
    with Path(output).open("x") as stream:
        stream.write(rendered)
    Path(output).chmod(0o755)
    return {"file": str(output), "sha256": digest(output), "bootstrapSha256": archive_sha256}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    create = modes.add_parser("build")
    create.add_argument("--version", required=True)
    create.add_argument("--source", required=True)
    create.add_argument("--output", type=Path, required=True)
    entry = modes.add_parser("shell")
    entry.add_argument("--archive", type=Path, required=True)
    entry.add_argument("--archive-sha256", required=True)
    entry.add_argument("--url", required=True)
    entry.add_argument("--output", type=Path, required=True)
    args = vars(parser.parse_args())
    command = args.pop("command")
    print(json.dumps((build if command == "build" else shell)(**args)))


if __name__ == "__main__":
    main()
