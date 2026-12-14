"""Inspect packaged-runtime installation status without starting a conversation."""
from __future__ import annotations

import asyncio
from pathlib import Path


def _needs_connection(home):
    from .host.config import read_config
    # Ordinary new installations have no connection yet. Do not invent a
    # credential/provider selection merely to pass a probe.
    return not read_config(home, home=home, global_only=True).providers


def _packaged_status(home):
    """Read the installed payload proof; never resolve a second base runtime."""
    from .consumer_updates import running_qualification
    qualified = running_qualification(home)
    if qualified is None:
        return None
    return {
        "ok": True,
        "prepared": True,
        "generation": None,
        "packaged": True,
        "version": qualified["version"],
        "revision": qualified["revision"],
        "bundleSha256": qualified["consumerBundle"]["manifestSha256"],
        "packageCount": len(qualified["componentGraph"]),
        "profileCount": 0,
        "connectionRequired": _needs_connection(home),
        "workerReady": False,
        "modelRequestSent": False,
    }


def status(home):
    """Inspect installed runtime evidence; never resolve or prepare."""
    return _packaged_status(home) or {
        "ok": True,
        "prepared": True,
        "generation": None,
        "packaged": False,
        "packageCount": 1,
        "profileCount": 0,
        "connectionRequired": _needs_connection(home),
        "workerReady": False,
        "modelRequestSent": False,
    }


async def prepare(home):
    """Packaged installations ship their runtime complete; report current status."""
    return await asyncio.to_thread(status, Path(home))
