"""Explicit recovery of three observed startup caches in a sealed Mac payload.

Run this module from a separately verified new package, never the broken payload.
It does not install, activate, reseal, start or stop an application.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import uuid
from pathlib import Path

from . import consumer_bundles as bundles
from . import consumer_installation as installation

CACHES = tuple(f"python/lib/python3.13/encodings/__pycache__/{name}.cpython-313.pyc"
               for name in ("__init__", "aliases", "utf_8"))
MAX_CACHE_BYTES = 1024 * 1024


def _selected(root):
    """Use completed setup and the existing active pointer, not supplied paths."""
    from . import application_generations as generations
    from .consumer_updates import validate_delivery

    home = installation.installation_home(root)
    record = installation.record(home)
    if Path(record["root"]) != root or not record["target"].startswith("darwin-"):
        raise ValueError("Recovery requires this account's completed Mac installation.")
    baseline = installation._root(record.get("payload", root / "bootstrap"))
    if baseline != root / "bootstrap":
        raise ValueError("The baseline payload is not in its expected installation folder.")
    selected = [{"path": baseline, "version": record["version"], "revision": record["revision"],
                 "delivery": record["delivery"]}]
    pointer = home / "updates/application-active.json"
    if os.path.lexists(pointer):
        # Enforce private, ordinary records before the common pointer reader.
        active_record = installation._read(pointer)
        folder = generations.directory(home, active_record["revision"], active_record["generation"])
        validated = installation._read(folder / "validated.json")
        active = generations.active(home)
        if active is None or active.get("bootstrap") != record["installation"]:
            raise ValueError("The active payload belongs to a different installation.")
        if validated.get("consumerBundle") is not None:
            delivery = validate_delivery(validated["consumerBundle"], version=validated["version"],
                                         target=record["target"])
            selected.append({"path": installation._root(folder / "payload"),
                             "version": validated["version"], "revision": validated["revision"],
                             "delivery": delivery})
    return home, selected


def _cache(path):
    installation._root(path)  # No directory aliases, including symlink parents.
    info = bundles._regular(path)
    if info.st_uid != os.getuid() or info.st_size > MAX_CACHE_BYTES:
        raise ValueError("A generated cache is not an ordinary file owned by this account.")
    raw = path.read_bytes()
    # CPython 3.13's pyc header. Never import, unmarshal or execute cache data.
    if len(raw) < 16 or raw[:4] != b"\xf3\r\r\n" or int.from_bytes(raw[4:8], "little") not in (0, 1, 3):
        raise ValueError("A candidate is not the observed CPython 3.13 generated cache format.")
    return raw, {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
                 "mode": stat.S_IMODE(info.st_mode)}, (info.st_dev, info.st_ino)


def _inspect(selected):
    additions = []
    for index, item in enumerate(selected):
        folder = item["path"]
        if (Path(__file__).resolve().is_relative_to(folder)
                or Path(sys.executable).resolve().is_relative_to(folder)):
            raise ValueError("Run recovery from the separately verified new package, not this payload.")
        manifest_path = folder / bundles.MANIFEST
        if bundles._regular(manifest_path).st_size > bundles.MAX_MANIFEST_BYTES:
            raise ValueError("Bundle manifest is too large")
        raw_manifest = manifest_path.read_bytes()
        if hashlib.sha256(raw_manifest).hexdigest() != item["delivery"]["manifestSha256"]:
            raise ValueError("Bundle differs from the selected release")
        declared = json.loads(raw_manifest, object_pairs_hook=bundles._object)
        listed = {row["path"] for row in declared["files"]}
        facts = []
        for name in CACHES:
            path = folder / name
            if name in listed or not os.path.lexists(path):
                continue
            raw, fact, identity = _cache(path)
            facts.append({"path": name, **fact})
            additions.append((index, name, raw, fact, identity))
        manifest = bundles._validate_bundle(folder, expected_sha256=item["delivery"]["manifestSha256"],
                                             target=item["delivery"]["target"], extra_files=facts)
        if manifest["version"] != item["version"] or manifest["source"] != item["revision"]:
            raise ValueError("The payload differs from its completed installation or active qualification.")
    return additions


def _write(path, value):
    with path.open("x", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        json.dump(value, stream, indent=2)
        stream.write("\n")


def recover(root):
    """Verify all selected bytes, back up only known additions, then remove them."""
    from .application_generations import _pointer_lock

    root = installation._root(root)
    home, _ = _selected(root)
    # The existing pointer lock prevents adoption during the repair. No service
    # operation, pointer rewrite or application import from a payload occurs.
    with _pointer_lock(home):
        home, selected = _selected(root)
        additions = _inspect(selected)  # Every original byte/mode checked first.
        result = {"schemaVersion": 1, "ok": True, "status": "unchanged", "root": str(root),
                  "home": str(home), "backup": None,
                  "payloads": [{"path": str(item["path"]), "version": item["version"],
                                "revision": item["revision"],
                                "manifestSha256": item["delivery"]["manifestSha256"], "removed": []}
                               for item in selected]}
        if not additions:
            return result
        parent = root / "recovery-backups"
        installation._root(parent)
        parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("The recovery backup folder must be private to this account.")
        backup = parent / uuid.uuid4().hex
        backup.mkdir(mode=0o700)
        result["backup"] = str(backup)
        saved = []
        for index, name, raw, fact, _ in additions:
            path = backup / str(index) / name
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with path.open("xb") as stream:
                os.chmod(path, 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if hashlib.sha256(path.read_bytes()).hexdigest() != fact["sha256"]:
                raise ValueError("A cache backup could not be verified; the payload was kept.")
            saved.append({"payload": index, "path": name, **fact})
        _write(backup / "before.json", {**result, "files": saved})
        try:
            if _selected(root) != (home, selected):
                raise ValueError("The selected installation changed during recovery.")
            # Recheck all originals and the exact additions after the backup.
            if _inspect(selected) != additions:
                raise ValueError("The payload changed during recovery; its backup was kept.")
            for index, name, raw, fact, identity in additions:
                path = selected[index]["path"] / name
                if _cache(path) != (raw, fact, identity):
                    raise ValueError("A generated cache changed before removal; its backup was kept.")
                path.unlink()
                result["payloads"][index]["removed"].append(name)
            for item in selected:
                bundles.validate_bundle(item["path"], expected_sha256=item["delivery"]["manifestSha256"],
                                        target=item["delivery"]["target"])
            if _selected(root) != (home, selected):
                raise ValueError("The installation selection changed during recovery.")
        except Exception as error:
            _write(backup / "result.json", {**result, "ok": False, "status": "refused", "message": str(error)})
            raise ValueError(f"Recovery stopped: {error} Backup and removal record: {backup}") from error
        result["status"] = "repaired"
        _write(backup / "result.json", result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Recover only three known generated startup caches in an existing sealed Mac installation")
    parser.add_argument("--installation", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = recover(args.installation)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(json.dumps({"schemaVersion": 1, "ok": False, "status": "refused", "message": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
