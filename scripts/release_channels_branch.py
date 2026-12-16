#!/usr/bin/env python3
"""Shared fast-forward Git Data API writer for the release-channels branch.

Every writer to `release-channels` (channels.json, shells.json, Mac appcasts)
validates compare-and-swap only against the exact file(s) it mutates rather
than the entire branch HEAD, so disjoint updates never clobber or falsely
abort each other. Uncertain ref updates are always read back, never replayed.
"""
from __future__ import annotations

import base64
import hashlib
import subprocess
from urllib.error import HTTPError


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_file_at_ref(prefix: str, path: str, ref: str, *, api) -> bytes | None:
    try:
        value = api("api", f"{prefix}/contents/{path}?ref={ref}")
    except (subprocess.CalledProcessError, RuntimeError, HTTPError) as error:
        text = f"{error} {getattr(error, 'stderr', '')} {getattr(error, 'output', '')}"
        if "404" in text or "Not Found" in text or getattr(error, "code", None) == 404:
            return None
        raise
    if not isinstance(value, dict) or "content" not in value:
        return None
    return base64.b64decode(value["content"])


def _check_expected(
    prefix: str,
    current: str,
    updates: dict[str, bytes],
    expected_sha256: dict[str, str | None],
    *,
    api,
) -> bool:
    """Return True if every updated file already matches desired bytes (idempotent)."""
    all_match = True
    for path, desired in updates.items():
        observed = _read_file_at_ref(prefix, path, current, api=api)
        if observed != desired:
            all_match = False
        expected = expected_sha256.get(path)
        observed_digest = sha256_hex(observed) if observed is not None else None
        if observed != desired and observed_digest != expected:
            raise ValueError(
                f"{path} changed on release-channels after selection "
                f"(expected {expected or 'absent'}, found {observed_digest or 'absent'}). "
                "Inspect the competing delivery; no pointer changed."
            )
    return all_match


def _build_tree_entries(prefix: str, updates: dict[str, bytes], *, api, use_blobs: bool) -> list[dict]:
    entries = []
    for path, content in sorted(updates.items()):
        if use_blobs:
            blob = api(
                "api",
                "--method",
                "POST",
                f"{prefix}/git/blobs",
                payload={"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"},
            )
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        else:
            entries.append({"path": path, "mode": "100644", "type": "blob", "content": content.decode("utf-8")})
    return entries


def commit_files(
    repository: str,
    branch: str,
    updates: dict[str, bytes],
    *,
    expected_sha256: dict[str, str | None],
    message: str,
    api,
    use_blobs: bool = False,
) -> str:
    """Apply one fast-forward commit touching only `updates`, preserving all other branch files."""
    if not updates:
        raise ValueError("At least one file update is required.")
    prefix = f"repos/{repository}"
    current = api("api", f"{prefix}/git/ref/heads/{branch}")["object"]["sha"]
    if _check_expected(prefix, current, updates, expected_sha256, api=api):
        return current  # Exact completed retry; never rewrite or force-push.
    commit = api("api", f"{prefix}/git/commits/{current}")
    entries = _build_tree_entries(prefix, updates, api=api, use_blobs=use_blobs)
    tree = api(
        "api",
        "--method",
        "POST",
        f"{prefix}/git/trees",
        payload={"base_tree": commit["tree"]["sha"], "tree": entries},
    )
    written = api(
        "api",
        "--method",
        "POST",
        f"{prefix}/git/commits",
        payload={"message": message, "tree": tree["sha"], "parents": [current]},
    )["sha"]
    failure = None
    try:
        api(
            "api",
            "--method",
            "PATCH",
            f"{prefix}/git/refs/heads/{branch}",
            payload={"sha": written, "force": False},
        )
    except Exception as error:
        failure = error
    observed = api("api", f"{prefix}/git/ref/heads/{branch}")["object"]["sha"]
    if observed != written:
        raise RuntimeError(
            "The single channel update was not confirmed; inspect its saved commit before retrying."
        ) from failure
    return written
