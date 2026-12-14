"""Shared-source adoption happens only inside the unpublished generation."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from .staged_sources import owned_git_checkout, owned_path, retarget_registry


def store_environment(home):
    # Feature detection keeps older Foundation installations functional during
    # the app-first transition. The component release enables shared storage.
    try:
        from amplifier_foundation.sources.shared import SharedSourceStore  # noqa: F401
    except ImportError:
        return {}
    return {
        "AMPLIFIER_SOURCE_STORE": os.environ.get(
            "AMPLIFIER_SOURCE_STORE", str(Path(home).resolve() / "source-store")
        ),
        # Importing modules must not mutate commit-addressed source objects.
        # Qualification and live workers share this policy; keep verification
        # strict rather than accepting generated files in immutable checkouts.
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def worker_supports_shared(project):
    """Feature detection uses the candidate interpreter's installed Foundation."""
    environment = Path(project) / ".venv"
    return (
        any(
            environment.glob(
                "lib/python*/site-packages/amplifier_foundation/sources/shared.py"
            )
        )
        or (
            environment / "Lib/site-packages/amplifier_foundation/sources/shared.py"
        ).is_file()
    )


async def bindings(home, base, configured):
    from .updates import pinned, safe_label, source_key

    environment = store_environment(home)
    if not environment:
        return []
    from amplifier_foundation.sources.shared import SharedSourceStore

    store = SharedSourceStore(environment["AMPLIFIER_SOURCE_STORE"])
    semaphore = asyncio.Semaphore(8)

    async def inspect(path):
        async with semaphore:
            return await inspect_one(path)

    async def inspect_one(path):
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(base.resolve()):
                raise ValueError("External shared source binding")
            data = json.loads(path.read_text())
            url, ref, revision = data["git_url"], data["ref"], data["commit"]
            await asyncio.to_thread(store.verify, url, revision)
            evidence = sorted(configured.get(source_key(url, ref), ()))
            return {
                "id": "binding:" + path.stem,
                "label": safe_label(url),
                "kind": "bundle / module",
                "path": str(path.relative_to(base)),
                "url": url,
                "ref": ref,
                "current": revision,
                "sharedSource": True,
                "status": "pinned" if pinned(ref) else "not_checked",
                "eligible": not pinned(ref),
                "usage": "configured" if evidence else "unknown",
                "usageEvidence": evidence,
            }
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            subprocess.SubprocessError,
        ):
            return {
                "id": "binding:" + path.stem,
                "label": "Unverified shared source",
                "kind": "source",
                "status": "check_failed",
                "eligible": False,
                "usage": "unknown",
                "usageEvidence": [],
            }

    paths = sorted((base / "cache/.source-bindings").glob("*.json"))
    return await asyncio.gather(*(inspect(path) for path in paths))


async def stage_binding(manager, stage, row):
    from amplifier_foundation.sources.shared import SharedSourceStore

    from .updates import source_key

    store = SharedSourceStore(store_environment(manager.home)["AMPLIFIER_SOURCE_STORE"])
    path = stage / "foundation" / row["path"]
    if path.is_symlink() or not path.resolve().is_relative_to(
        (stage / "foundation").resolve()
    ):
        raise ValueError("Invalid shared source binding")
    record = json.loads(path.read_text())
    if (
        source_key(record["git_url"], record["ref"])
        != source_key(row["url"], row["ref"])
        or record["commit"] != row["current"]
    ):
        raise ValueError("Shared source changed after checking")
    await asyncio.to_thread(store.verify, row["url"], row["current"])
    target = await store.bind(
        stage / "foundation/cache", row["url"], row["ref"], row["latest"]
    )
    retarget_registry(stage / "foundation/registry.json", row["url"], row["ref"],
                      store.checkout(row["url"], row["current"]), target)
