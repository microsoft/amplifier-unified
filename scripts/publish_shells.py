#!/usr/bin/env python3
"""Publish verified native shell entries to release-channels/shells.json.

Downloads the candidate immutable installer asset anonymously, computes its
actual size and SHA-256 digest (never trusting caller-supplied hashes), checks
strict monotonic version and sequence progression per channel/target, commits
only `shells.json` via per-file CAS, and confirms public readback.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from amplifier_web import consumer_composition as composition
from amplifier_web import release_channels as channels
import release_channels_branch as branch_writer

REPOSITORY = "microsoft/amplifier-unified"
BRANCH = "release-channels"
SHELLS_PATH = "shells.json"

TARGET_ALIASES = {
    "darwin-universal": ("darwin-aarch64", "darwin-x86_64"),
    "linux-all": ("linux-x86_64", "linux-aarch64"),
}


def encoded(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def gh_api(*args, payload=None):
    command = ["gh", *args]
    input_bytes = None
    if payload is not None:
        command.extend(["--input", "-"])
        input_bytes = json.dumps(payload).encode("utf-8")
    completed = subprocess.run(command, input=input_bytes, capture_output=True, check=True)
    text = completed.stdout.decode("utf-8").strip()
    return json.loads(text) if text else None


def resolve_targets(raw: str) -> list[str]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise ValueError("Select at least one target.")
    expanded = []
    for item in items:
        if item in TARGET_ALIASES:
            expanded.extend(TARGET_ALIASES[item])
        elif item in composition.bundles.TARGETS:
            expanded.append(item)
        else:
            raise ValueError(f"Unknown target: {item}")
    return list(dict.fromkeys(expanded))


def resolve_channels(raw: str) -> list[str]:
    selected = [channels.channel(part.strip()) for part in raw.split(",") if part.strip()]
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("Select distinct channels from recommended, preview, experimental.")
    return selected


def measure_remote_installer(url: str, *, open_url=channels._open) -> dict:
    """Download the immutable installer anonymously and return verified {url, sha256, size}."""
    composition.validate_shell_artifact({"url": url, "sha256": "0" * 64, "size": 1})
    digest = hashlib.sha256()
    size = 0
    with tempfile.TemporaryFile() as _:
        with open_url(url) as response:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > composition.MAX_BYTES:
                    raise ValueError("Installer download exceeds maximum size limit.")
                digest.update(chunk)
    return composition.validate_shell_artifact({"url": url, "sha256": digest.hexdigest(), "size": size})


def empty_catalog() -> dict:
    return {
        "schemaVersion": 1,
        "kind": "amplifier-native-shells",
        "channels": {name: {} for name in channels.CHANNELS},
    }


def _strip_target_field(entry: dict) -> dict:
    return {key: val for key, val in entry.items() if key != "target"}


def apply_shell_update(
    current: dict,
    *,
    targets: list[str],
    selected_channels: list[str],
    version: str,
    source: str,
    manifest_sha256: str,
    package_kind: str,
    installer: dict,
    preview: bool = False,
    appcast_urls: dict[str, str] | None = None,
    min_installer_version: str | None = None,
) -> dict:
    """Return updated shells.json dict after enforcing monotonic version and sequence."""
    updated = copy.deepcopy(composition.validate_shells_catalog(current))
    for name in channels.CHANNELS:
        updated["channels"][name] = {
            t: _strip_target_field(row) for t, row in updated["channels"][name].items()
        }
    for target in targets:
        platform_info = composition.SHELL_PLATFORMS[target.split("-", 1)[0]]
        product = platform_info[0]
        appcast = (appcast_urls or {}).get(target)
        for ch in selected_channels:
            existing = updated["channels"][ch].get(target)
            if existing is not None:
                if composition.native_version(version) < composition.native_version(existing["version"]):
                    raise ValueError(
                        f"Refusing downgrade on {ch}/{target}: {version} < {existing['version']}"
                    )
                same_identity = (
                    existing["version"] == version
                    and existing["source"] == source
                    and existing["manifestSha256"] == manifest_sha256
                    and existing["packageKind"] == package_kind
                    and existing["installer"] == installer
                    and existing.get("preview", False) == preview
                    and existing.get("appcastUrl") == appcast
                )
                if same_identity:
                    continue
                next_seq = existing["sequence"] + 1
            else:
                next_seq = 1
            entry = {
                "sequence": next_seq,
                "product": product,
                "version": version,
                "source": source,
                "manifestSha256": manifest_sha256,
                "packageKind": package_kind,
                "installer": dict(installer),
                "preview": preview,
            }
            if appcast is not None:
                entry["appcastUrl"] = appcast
            composition.validate_shell_entry(entry, target=target)
            updated["channels"][ch][target] = entry
        if min_installer_version is not None:
            if composition.native_version(min_installer_version) is None:
                raise ValueError(f"Invalid min_installer_version: {min_installer_version}")
            updated.setdefault("minInstallerVersion", {})[target] = min_installer_version
    composition.validate_shells_catalog(updated)
    return updated


def public_readback(
    desired: dict,
    *,
    read=channels.read_public,
    sleep=time.sleep,
    clock=time.monotonic,
    timeout: float = 180,
) -> dict:
    deadline = clock() + timeout
    expected = composition.validate_shells_catalog(desired)
    while True:
        try:
            raw = read(channels.SHELLS_URL)
        except Exception:
            raw = None
        if raw is not None and composition.validate_shells_catalog(channels.decode(raw)) == expected:
            return {"url": channels.SHELLS_URL, "sha256": branch_writer.sha256_hex(raw)}
        if clock() >= deadline:
            raise RuntimeError("shells.json commit succeeded but public propagation timed out.")
        sleep(min(3, max(0, deadline - clock())))


def publish(
    *,
    targets: list[str],
    selected_channels: list[str],
    installer_url: str,
    version: str,
    source: str,
    manifest_sha256: str,
    package_kind: str,
    preview: bool = False,
    appcast_urls: dict[str, str] | None = None,
    min_installer_version: str | None = None,
    dry_run: bool = False,
    skip_readback: bool = False,
    repository: str = REPOSITORY,
    branch: str = BRANCH,
    api=gh_api,
    open_url=channels._open,
) -> dict:
    installer = measure_remote_installer(installer_url, open_url=open_url)
    prefix = f"repos/{repository}"
    head = api("api", f"{prefix}/git/ref/heads/{branch}")["object"]["sha"]
    raw_current = branch_writer._read_file_at_ref(prefix, SHELLS_PATH, head, api=api)
    expected_sha = branch_writer.sha256_hex(raw_current) if raw_current is not None else None
    current = channels.decode(raw_current) if raw_current is not None else empty_catalog()
    desired = apply_shell_update(
        current,
        targets=targets,
        selected_channels=selected_channels,
        version=version,
        source=source,
        manifest_sha256=manifest_sha256,
        package_kind=package_kind,
        installer=installer,
        preview=preview,
        appcast_urls=appcast_urls,
        min_installer_version=min_installer_version,
    )
    desired_bytes = encoded(desired)
    if raw_current == desired_bytes:
        return {"status": "up_to_date", "commit": head, "installer": installer}
    if dry_run:
        return {
            "status": "dry_run",
            "baseCommit": head,
            "installer": installer,
            "targets": targets,
            "channels": selected_channels,
        }
    message = f"Publish native shell {version} ({', '.join(targets)}) to {', '.join(selected_channels)}"
    commit_sha = branch_writer.commit_files(
        repository,
        branch,
        {SHELLS_PATH: desired_bytes},
        expected_sha256={SHELLS_PATH: expected_sha},
        message=message,
        api=api,
        use_blobs=False,
    )
    readback = None if skip_readback else public_readback(desired)
    return {
        "status": "published",
        "commit": commit_sha,
        "installer": installer,
        "targets": targets,
        "channels": selected_channels,
        **({"readback": readback} if readback else {}),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", required=True, help="Comma-separated targets (or darwin-universal, linux-all)")
    parser.add_argument("--channels", required=True, help="Comma-separated channels (recommended,preview,experimental)")
    parser.add_argument("--installer-url", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--source", required=True, help="40-char Git commit SHA")
    parser.add_argument("--manifest-sha256", required=True, help="64-char manifest SHA-256")
    parser.add_argument("--package-kind", required=True)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--min-installer-version", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-readback", action="store_true")
    args = parser.parse_args(argv)

    result = publish(
        targets=resolve_targets(args.targets),
        selected_channels=resolve_channels(args.channels),
        installer_url=args.installer_url,
        version=args.version,
        source=args.source,
        manifest_sha256=args.manifest_sha256,
        package_kind=args.package_kind,
        preview=args.preview,
        min_installer_version=args.min_installer_version or None,
        dry_run=args.dry_run,
        skip_readback=args.skip_readback,
    )
    print(json.dumps(result, indent=2))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### Native shells publish (`{result['status']}`)\n\n```json\n{json.dumps(result, indent=2)}\n```\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
