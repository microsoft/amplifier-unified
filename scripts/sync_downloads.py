#!/usr/bin/env python3
"""Validate docs/downloads.json and keep Markdown download links in sync."""

import argparse
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "docs/downloads.json"
INSTALL_PATH = ROOT / "docs/INSTALL.md"
DEPLOYMENT_PATH = ROOT / "docs/DEPLOYMENT.md"

EXPECTED_TARGETS = {
    "windows-x64": ("windows", "Windows 11, Intel or AMD", ".exe"),
    "windows-arm64": ("windows", "Windows 11, ARM64", ".exe"),
    "mac-arm64": ("mac", "Mac, Apple silicon", ".dmg"),
    "mac-x64": ("mac", "Mac, Intel", ".dmg"),
    "ubuntu-x64": ("ubuntu", "Ubuntu, Intel or AMD", ".deb"),
    "ubuntu-arm64": ("ubuntu", "Ubuntu, ARM64", ".deb"),
}
ALLOWED_REPOS = (
    r"microsoft/amplifier(?:-unified|-client-macos|-client-windows|-client-linux)?"
)
RELEASE_PATH_RE = re.compile(
    rf"^/{ALLOWED_REPOS}/releases/download/v\d+\.\d+\.\d+/[A-Za-z0-9_.-]+$"
)
TABLE_START = "<!-- downloads-table:start -->"
TABLE_END = "<!-- downloads-table:end -->"
SCRIPT_LINK_RE = re.compile(
    r"(\[(?:Download )?install\.sh\]\()https://[^)]+(\))"
)


def validate_release_url(url: str, suffix: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.query
        or parsed.fragment
        or not RELEASE_PATH_RE.fullmatch(parsed.path)
        or not parsed.path.endswith(suffix)
    ):
        raise ValueError(f"Expected immutable Amplifier release URL ending in {suffix}: {url}")
    return url


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported downloads.json schema_version")
    rows = data.get("downloads")
    if not isinstance(rows, list):
        raise ValueError("downloads must be a list")
    seen = set()
    for row in rows:
        target_id = row.get("id")
        if target_id not in EXPECTED_TARGETS or target_id in seen:
            raise ValueError(f"Unexpected or duplicate download id: {target_id}")
        seen.add(target_id)
        platform, computer, ext = EXPECTED_TARGETS[target_id]
        if row.get("platform") != platform or row.get("computer") != computer:
            raise ValueError(f"Metadata mismatch for {target_id}")
        if row.get("url") is not None:
            validate_release_url(row["url"], ext)
        if not isinstance(row.get("preview"), bool):
            raise ValueError(f"preview must be a boolean for {target_id}")
    if seen != set(EXPECTED_TARGETS):
        raise ValueError("downloads.json is missing required targets")
    script_url = (data.get("script") or {}).get("url")
    if not isinstance(script_url, str):
        raise ValueError("script.url must be set")
    validate_release_url(script_url, ".sh")
    return data


def render_table(data: dict) -> str:
    lines = ["| Computer | Download |", "| --- | --- |"]
    for row in data["downloads"]:
        if row["url"]:
            suffix = " — preview." if row["preview"] else ""
            cell = f"[{row['link_text']}]({row['url']}){suffix}"
        else:
            cell = "Not available yet."
        lines.append(f"| {row['computer']} | {cell} |")
    lines.append(
        "| Ubuntu in WSL 2 | Use the [shell/headless installer](#wsl) inside your WSL distribution. |"
    )
    return "\n".join(lines)


def sync_install_md(text: str, data: dict) -> str:
    pattern = re.compile(
        rf"({re.escape(TABLE_START)}\n).*?(\n{re.escape(TABLE_END)})",
        re.DOTALL,
    )
    if not pattern.search(text):
        raise ValueError(f"Missing {TABLE_START} / {TABLE_END} markers in docs/INSTALL.md")
    updated = pattern.sub(rf"\g<1>{render_table(data)}\g<2>", text, count=1)
    script_url = data["script"]["url"]
    updated, count = SCRIPT_LINK_RE.subn(rf"\g<1>{script_url}\g<2>", updated)
    if count != 1:
        raise ValueError(f"Expected 1 install.sh link in docs/INSTALL.md, found {count}")
    return updated


def sync_deployment_md(text: str, data: dict) -> str:
    script_url = data["script"]["url"]
    updated, count = SCRIPT_LINK_RE.subn(rf"\g<1>{script_url}\g<2>", text)
    if count != 1:
        raise ValueError(f"Expected 1 install.sh link in docs/DEPLOYMENT.md, found {count}")
    return updated


def check_urls(data: dict) -> None:
    urls = [row["url"] for row in data["downloads"] if row["url"]] + [data["script"]["url"]]
    for url in urls:
        req = Request(url, method="HEAD", headers={"User-Agent": "amplifier-downloads-check"})
        with urlopen(req, timeout=30) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status} for {url}")
        print(f"OK  {url}")


SHELL_TO_DOWNLOAD_ID = {
    "windows-x86_64": "windows-x64",
    "windows-aarch64": "windows-arm64",
    "darwin-aarch64": "mac-arm64",
    "darwin-x86_64": "mac-x64",
    "linux-x86_64": "ubuntu-x64",
    "linux-aarch64": "ubuntu-arm64",
}


def update_from_shells(manifest: dict, shells_source: str, *, allow_partial: bool = False) -> dict:
    """Update docs/downloads.json entries from a shells.json file or HTTPS URL."""
    if shells_source.startswith("https://"):
        req = Request(shells_source, headers={"User-Agent": "amplifier-downloads-sync"})
        with urlopen(req, timeout=30) as resp:
            raw = resp.read(128 * 1024 + 1)
    else:
        raw = Path(shells_source).read_bytes()
    shells = json.loads(raw.decode("utf-8"))
    recommended = (shells.get("channels") or {}).get("recommended") or {}
    by_id = {row["id"]: row for row in manifest["downloads"]}
    missing = []
    for target_key, download_id in SHELL_TO_DOWNLOAD_ID.items():
        entry = recommended.get(target_key)
        if not isinstance(entry, dict) or not isinstance(entry.get("installer"), dict):
            missing.append(target_key)
            continue
        row = by_id[download_id]
        _, _, ext = EXPECTED_TARGETS[download_id]
        row["url"] = validate_release_url(entry["installer"]["url"], ext)
        if isinstance(entry.get("preview"), bool):
            row["preview"] = entry["preview"]
    if missing and not allow_partial:
        raise ValueError(
            "shells.json recommended channel is missing required targets: " + ", ".join(missing)
        )
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if Markdown docs differ from docs/downloads.json")
    parser.add_argument("--check-urls", action="store_true", help="Verify every URL returns HTTP 200")
    parser.add_argument(
        "--from-shells",
        default=None,
        help="Optional shells.json path or HTTPS URL to refresh docs/downloads.json from recommended channel",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow --from-shells when recommended channel only populates a subset of targets",
    )
    args = parser.parse_args(argv)

    data = load_manifest()
    if args.from_shells:
        data = update_from_shells(data, args.from_shells, allow_partial=args.allow_partial)
        if not args.check:
            MANIFEST_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            print(f"Updated {MANIFEST_PATH.relative_to(ROOT)}")
    if args.check_urls:
        check_urls(data)

    targets = [
        (INSTALL_PATH, sync_install_md),
        (DEPLOYMENT_PATH, sync_deployment_md),
    ]
    drifted = []
    for path, updater in targets:
        original = path.read_text(encoding="utf-8")
        expected = updater(original, data)
        if original != expected:
            if args.check:
                drifted.append(str(path.relative_to(ROOT)))
            else:
                path.write_text(expected, encoding="utf-8")
                print(f"Updated {path.relative_to(ROOT)}")

    if drifted:
        print(
            "Download docs are out of sync with docs/downloads.json: "
            + ", ".join(drifted)
            + ". Run `python scripts/sync_downloads.py`.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
