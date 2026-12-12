#!/usr/bin/env python3
"""Seal one complete host payload for standalone and full-client distribution.

This build operation makes the canonical ZIP and exact manifest sidecar consumed
by the normal updater. The release publisher owns publication and signs the
native setup/desktop containers; these checksums are not a signing receipt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import zipfile


class _SealedArchive(dict):
    """JSON receipt plus the extraction check completed in this invocation.

    Serializing the receipt deliberately loses this in-memory result. An
    independent publisher must validate the archive's members again.
    """
    _fields = ('sha256', 'manifestSha256', 'target', 'version', 'source', 'revision')

    def __init__(self, receipt):
        super().__init__(receipt)
        self._validated = tuple(receipt[key] for key in self._fields)

    def matches(self, receipt):
        return self._validated == tuple(receipt.get(key) for key in self._fields)


def seal(host: Path, output: Path, *, expected_sha256: str, target: str) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from amplifier_web.consumer_bundles import stage_archive, validate_bundle

    host, output = Path(host), Path(output)
    bundle = validate_bundle(host, expected_sha256=expected_sha256, target=target)
    if output.exists() or output.is_symlink():
        raise ValueError("Archive output must be a new directory.")
    if output.resolve().is_relative_to(host.resolve()):
        raise ValueError("Archive output cannot be inside its input bundle.")
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".consumer-archive-", dir=output.parent)).resolve()
    try:
        name = f"amplifier-unified-{bundle['version']}-{target}"
        archive, manifest = stage / f"{name}.zip", stage / f"{name}.manifest.json"
        manifest.write_bytes((host / "bundle.json").read_bytes())
        inventory = {row["path"]: row for row in bundle["files"]}
        inventory["bundle.json"] = {"mode": 0o644}
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as package:
            for relative, row in sorted(inventory.items()):
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | row["mode"]) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                # Streaming an existing ZipInfo does not inherit the enclosing
                # ZipFile's level. Favor release latency over smallest ZIP size.
                info.compress_level = 1
                with (host / relative).open("rb") as source, package.open(info, "w", force_zip64=True) as dest:
                    shutil.copyfileobj(source, dest)
        with archive.open("rb") as stream:
            archive_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if hashlib.sha256(manifest.read_bytes()).hexdigest() != expected_sha256:
            raise ValueError("Host manifest changed while preparing its archive.")
        # Exercise the consumer's extraction and complete inventory validation,
        # including bytes read after the source-tree validation above.
        verified = stage / "verified"
        stage_archive(archive, verified, expected_archive_sha256=archive_digest,
                      expected_sha256=expected_sha256, target=target)
        shutil.rmtree(verified)
        (stage / "SHA256SUMS").write_text(
            f"{archive_digest}  {archive.name}\n{expected_sha256}  {manifest.name}\n", encoding="ascii")
        if output.exists() or output.is_symlink():
            raise ValueError("Archive output appeared during preparation.")
        stage.rename(output)
        return _SealedArchive({"archive": str(output / archive.name), "manifest": str(output / manifest.name),
                "sha256": archive_digest, "manifestSha256": expected_sha256,
                "version": bundle["version"], "source": bundle["source"],
                "revision": bundle["source"], "target": target})
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args()
    print(json.dumps(seal(args.host, args.output, expected_sha256=args.manifest_sha256, target=args.target)))


if __name__ == "__main__":
    main()
