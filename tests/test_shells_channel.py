"""Tests for Phase 1 native shells channel (shells.json), serialized publisher, and bridge."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from amplifier_web import app_updates, consumer_composition as composition, release_channels as channels
from amplifier_web import consumer_online_setup, windows_consumer_desktop as win_desktop
import publish_shells
import release_channels_branch as branch_writer
import sync_downloads


def _shell_entry(
    target="windows-x86_64",
    *,
    sequence=1,
    version="1.0.0",
    source="a" * 40,
    manifest_sha256="b" * 64,
    package_kind="windows-inno-thin-installer",
    url="https://github.com/microsoft/amplifier-unified/releases/download/v0.145.0/AmplifierSetup-1.0.0-windows-x86_64.exe",
    sha256="c" * 64,
    size=1024,
    preview=False,
    extra=None,
):
    product = composition.SHELL_PLATFORMS[target.split("-", 1)[0]][0]
    entry = {
        "sequence": sequence,
        "product": product,
        "version": version,
        "source": source,
        "manifestSha256": manifest_sha256,
        "packageKind": package_kind,
        "installer": {"url": url, "sha256": sha256, "size": size},
        "preview": preview,
    }
    if extra:
        entry.update(extra)
    return entry


def _shells_catalog(entries_by_channel=None, *, extra_top=None):
    data = {
        "schemaVersion": 1,
        "kind": "amplifier-native-shells",
        "minInstallerVersion": {"windows-x86_64": "1.0.0"},
        "channels": {
            "recommended": {},
            "preview": {},
            "experimental": {},
            **(entries_by_channel or {}),
        },
    }
    if extra_top:
        data.update(extra_top)
    return data


class FakeBranchGitHub:
    """In-memory GitHub Git Data API mock for release-channels branch tests."""

    def __init__(self, initial_files: dict[str, bytes] | None = None, head: str = "1" * 40):
        self.head = head
        self.commits: dict[str, dict[str, bytes]] = {head: dict(initial_files or {})}
        self.trees: dict[str, dict[str, bytes]] = {head: dict(initial_files or {})}
        self.calls: list[tuple[tuple, dict | None]] = []
        self._counter = 1

    def api(self, *args, payload=None):
        self.calls.append((args, payload))
        endpoint = args[-1]
        if endpoint.endswith("/git/ref/heads/release-channels"):
            return {"object": {"sha": self.head}}
        if "/contents/" in endpoint:
            path_part, ref = endpoint.split("/contents/", 1)[1].split("?ref=", 1)
            files = self.commits[ref]
            if path_part not in files:
                raise HTTPError(endpoint, 404, "Not Found", {}, None)
            return {"content": base64.b64encode(files[path_part]).decode("ascii")}
        if "/git/commits/" in endpoint:
            sha = endpoint.rsplit("/", 1)[-1]
            return {"tree": {"sha": sha}}
        if endpoint.endswith("/git/trees"):
            base_files = dict(self.trees[payload["base_tree"]])
            for item in payload["tree"]:
                base_files[item["path"]] = item["content"].encode("utf-8")
            self._counter += 1
            tree_sha = f"{self._counter:040x}"
            self.trees[tree_sha] = base_files
            return {"sha": tree_sha}
        if endpoint.endswith("/git/commits"):
            self._counter += 1
            commit_sha = f"{self._counter:040x}"
            self.commits[commit_sha] = dict(self.trees[payload["tree"]])
            self.trees[commit_sha] = dict(self.trees[payload["tree"]])
            return {"sha": commit_sha}
        if endpoint.endswith("/git/refs/heads/release-channels"):
            assert payload["force"] is False
            self.head = payload["sha"]
            return None
        raise AssertionError(f"Unexpected endpoint: {args}")


class ShellsChannelTests(unittest.TestCase):
    def test_validate_shells_catalog_tolerates_unknown_keys_and_future_targets(self):
        raw = _shells_catalog(
            {
                "recommended": {
                    "windows-x86_64": _shell_entry(extra={"futureFlag": True, "protocolVersion": 2}),
                    "darwin-aarch64": _shell_entry(
                        target="darwin-aarch64",
                        package_kind="macos-universal-thin-dmg",
                        url="https://github.com/microsoft/amplifier-client-macos/releases/download/v1.0.0/Amplifier-macOS-universal.dmg",
                        extra={"appcastUrl": "https://raw.githubusercontent.com/microsoft/amplifier-unified/release-channels/macos/recommended/appcast-full-darwin-aarch64.xml"},
                    ),
                    "freebsd-x86_64": {"anything": "ignored"},
                }
            },
            extra_top={"futureMetadata": {"note": "ignored"}},
        )
        parsed = composition.validate_shells_catalog(raw)
        self.assertEqual(parsed["channels"]["recommended"]["windows-x86_64"]["version"], "1.0.0")
        self.assertEqual(parsed["channels"]["recommended"]["darwin-aarch64"]["product"], "amplifier-client-macos")
        self.assertNotIn("freebsd-x86_64", parsed["channels"]["recommended"])

    def test_validate_shell_artifact_enforces_microsoft_allowlist_and_immutable_tag(self):
        for bad_url in (
            "https://github.com/bkrabach/amplifier-client-windows/releases/download/v1.0.0/setup.exe",
            "https://github.com/microsoft/amplifier-unified/releases/latest/download/setup.exe",
            "https://example.com/microsoft/amplifier-unified/releases/download/v1.0.0/setup.exe",
            "https://github.com/microsoft/amplifier-unified/releases/download/v1.0.0/setup.exe?token=1",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                composition.validate_shell_artifact({"url": bad_url, "sha256": "a" * 64, "size": 10})

    def test_resolve_shell_returns_none_on_404_and_absent_target(self):
        def raise_404(url):
            raise HTTPError(url, 404, "Not Found", {}, None)

        self.assertIsNone(channels.resolve_shell("recommended", platform_target="windows-x86_64", read=raise_404))

        empty_bytes = json.dumps(_shells_catalog()).encode("utf-8")
        self.assertIsNone(
            channels.resolve_shell("recommended", platform_target="windows-x86_64", read=lambda _u: empty_bytes)
        )

    def test_windows_shell_sequence_1_beats_legacy_host_sequence_117(self):
        saved = {
            "source": "1" * 40,
            "version": "0.144.12",
            "target": "windows-x86_64",
            "manifestSha256": "2" * 64,
            "entrypoint": "Amplifier.exe",
            "releaseSelection": {"sequence": 117, "recipeSha256": "3" * 64},
        }
        installed = {k: saved[k] for k in win_desktop.SELECTION_FIELDS}
        shell = composition.validate_shell_entry(_shell_entry(sequence=1, version="1.0.0"), target="windows-x86_64")
        recipe = {"sequence": 117, "target": "windows-x86_64"}
        comparison = app_updates._windows_native_comparison(recipe, shell, saved, installed, win_desktop, channels)
        self.assertEqual(comparison, "update")

        # After adopting shell sequence 2, sequence 1 is ahead (cannot downgrade).
        saved_with_shell = {
            **saved,
            "version": "1.1.0",
            "shellSelection": {"shellSequence": 2, "shellSha256": "4" * 64},
        }
        self.assertEqual(
            app_updates._windows_native_comparison(recipe, shell, saved_with_shell, {**installed, "version": "1.1.0"}, win_desktop, channels),
            "ahead",
        )

    def test_linux_shell_sequence_1_beats_legacy_host_sequence_72(self):
        installed = {
            "source": "1" * 40,
            "version": "0.142.24",
            "target": "linux-x86_64",
            "manifestSha256": "2" * 64,
            "entrypoint": "/usr/bin/amplifier-desktop",
        }
        record = {
            "target": "linux-x86_64",
            "nativeDesktop": {
                **installed,
                "releaseSelection": {"sequence": 72, "native": {"version": "0.142.24"}},
            },
        }
        shell = composition.validate_shell_entry(
            _shell_entry(
                target="linux-x86_64",
                sequence=1,
                version="1.0.0",
                package_kind="ubuntu-thin-installer",
                url="https://github.com/microsoft/amplifier-unified/releases/download/v0.145.0/amplifier_1.0.0_all.deb",
            ),
            target="linux-x86_64",
        )
        recipe = {"sequence": 117, "target": "linux-x86_64"}
        with mock.patch("amplifier_web.consumer_installation.record", return_value=record), \
             mock.patch.object(consumer_online_setup, "linux_native_installed", return_value=installed):
            observed = consumer_online_setup.native_application(recipe, home=Path("/tmp/home"), shell=shell)
        self.assertEqual(observed["status"], "update")
        self.assertTrue(observed["updateAvailable"])
        self.assertEqual(observed["latest"], "1.0.0")

    def test_branch_commit_allows_disjoint_file_changes_and_rejects_same_file_conflict(self):
        channels_bytes = b'{"channels":1}\n'
        gh = FakeBranchGitHub({"channels.json": channels_bytes})
        expected_channels_sha = branch_writer.sha256_hex(channels_bytes)

        # Unrelated file (`shells.json`) commits while a host delivery is in flight.
        branch_writer.commit_files(
            "microsoft/amplifier-unified",
            "release-channels",
            {"shells.json": b'{"shells":1}\n'},
            expected_sha256={"shells.json": None},
            message="Publish shells",
            api=gh.api,
        )

        # Updating channels.json still succeeds because channels.json itself did not change.
        new_channels = b'{"channels":2}\n'
        sha = branch_writer.commit_files(
            "microsoft/amplifier-unified",
            "release-channels",
            {"channels.json": new_channels},
            expected_sha256={"channels.json": expected_channels_sha},
            message="Update channels",
            api=gh.api,
        )
        self.assertEqual(gh.commits[sha]["channels.json"], new_channels)
        self.assertEqual(gh.commits[sha]["shells.json"], b'{"shells":1}\n')

        # Competing write with stale expected_sha256 for channels.json fails closed.
        with self.assertRaises(ValueError):
            branch_writer.commit_files(
                "microsoft/amplifier-unified",
                "release-channels",
                {"channels.json": b'{"channels":3}\n'},
                expected_sha256={"channels.json": expected_channels_sha},
                message="Stale update",
                api=gh.api,
            )

    def test_publish_shells_measures_bytes_increments_sequence_and_rejects_downgrade(self):
        payload_bytes = b"thin-installer-bytes"
        expected_hash = hashlib.sha256(payload_bytes).hexdigest()
        gh = FakeBranchGitHub({"channels.json": b"{}\n"})

        def fake_open(_url):
            return io.BytesIO(payload_bytes)

        url = "https://github.com/microsoft/amplifier-unified/releases/download/v0.145.0/amplifier_1.0.0_all.deb"
        dry = publish_shells.publish(
            targets=["linux-x86_64", "linux-aarch64"],
            selected_channels=["experimental"],
            installer_url=url,
            version="1.0.0",
            source="a" * 40,
            manifest_sha256="b" * 64,
            package_kind="ubuntu-thin-installer",
            dry_run=True,
            skip_readback=True,
            api=gh.api,
            open_url=fake_open,
        )
        self.assertEqual(dry["status"], "dry_run")
        self.assertNotIn("shells.json", gh.commits[gh.head])

        pub = publish_shells.publish(
            targets=["linux-x86_64", "linux-aarch64"],
            selected_channels=["experimental"],
            installer_url=url,
            version="1.0.0",
            source="a" * 40,
            manifest_sha256="b" * 64,
            package_kind="ubuntu-thin-installer",
            skip_readback=True,
            api=gh.api,
            open_url=fake_open,
        )
        self.assertEqual(pub["status"], "published")
        self.assertEqual(pub["installer"]["sha256"], expected_hash)
        saved = json.loads(gh.commits[gh.head]["shells.json"])
        self.assertEqual(saved["channels"]["experimental"]["linux-x86_64"]["sequence"], 1)
        self.assertEqual(saved["channels"]["experimental"]["linux-aarch64"]["sequence"], 1)

        # Downgrade must fail closed.
        with self.assertRaises(ValueError):
            publish_shells.publish(
                targets=["linux-x86_64"],
                selected_channels=["experimental"],
                installer_url=url,
                version="0.9.9",
                source="a" * 40,
                manifest_sha256="b" * 64,
                package_kind="ubuntu-thin-installer",
                skip_readback=True,
                api=gh.api,
                open_url=fake_open,
            )

        # Next version increments sequence to 2.
        pub2 = publish_shells.publish(
            targets=["linux-x86_64"],
            selected_channels=["experimental"],
            installer_url=url.replace("1.0.0", "1.0.1"),
            version="1.0.1",
            source="d" * 40,
            manifest_sha256="e" * 64,
            package_kind="ubuntu-thin-installer",
            skip_readback=True,
            api=gh.api,
            open_url=fake_open,
        )
        self.assertEqual(pub2["status"], "published")
        saved2 = json.loads(gh.commits[gh.head]["shells.json"])
        self.assertEqual(saved2["channels"]["experimental"]["linux-x86_64"]["sequence"], 2)

    def test_cross_channel_sequences_are_globally_monotonic_and_preserved_on_promotion(self):
        gh = FakeBranchGitHub()
        payload_v1 = b"thin-shell-v1"
        payload_v2 = b"thin-shell-v2"
        url_v1 = "https://github.com/microsoft/amplifier/releases/download/v1.0.0/amplifier_1.0.0_amd64.deb"
        url_v2 = "https://github.com/microsoft/amplifier/releases/download/v1.0.1/amplifier_1.0.1_amd64.deb"
        open_v1 = lambda _u: io.BytesIO(payload_v1)
        open_v2 = lambda _u: io.BytesIO(payload_v2)

        # Publish v1 (seq 1) then v2 (seq 2) to experimental.
        publish_shells.publish(
            targets=["linux-x86_64"],
            selected_channels=["experimental"],
            installer_url=url_v1,
            version="0.1.3",
            source="a" * 40,
            manifest_sha256="b" * 64,
            package_kind="ubuntu-thin-installer",
            skip_readback=True,
            api=gh.api,
            open_url=open_v1,
        )
        publish_shells.publish(
            targets=["linux-x86_64"],
            selected_channels=["experimental"],
            installer_url=url_v2,
            version="0.1.4",
            source="c" * 40,
            manifest_sha256="d" * 64,
            package_kind="ubuntu-thin-installer",
            skip_readback=True,
            api=gh.api,
            open_url=open_v2,
        )
        # Promote experimental (seq 2) -> preview + recommended: must preserve seq 2 (NOT reset to 1!).
        promoted = publish_shells.promote(
            targets=["linux-x86_64"],
            source_channel="experimental",
            dest_channels=["preview", "recommended"],
            skip_readback=True,
            api=gh.api,
        )
        self.assertEqual(promoted["status"], "published")
        saved = json.loads(gh.commits[gh.head]["shells.json"])
        for ch in ("experimental", "preview", "recommended"):
            self.assertEqual(saved["channels"][ch]["linux-x86_64"]["sequence"], 2)
            self.assertEqual(saved["channels"][ch]["linux-x86_64"]["version"], "0.1.4")

    def test_sync_downloads_from_shells_updates_recommended_urls(self):
        manifest = sync_downloads.load_manifest()
        shells = _shells_catalog(
            {
                "recommended": {
                    "linux-x86_64": _shell_entry(
                        target="linux-x86_64",
                        package_kind="ubuntu-thin-installer",
                        url="https://github.com/microsoft/amplifier-unified/releases/download/v0.145.0/amplifier_1.0.0_all.deb",
                        preview=False,
                    )
                }
            }
        )
        with tempfile.TemporaryDirectory() as folder:
            shells_path = Path(folder) / "shells.json"
            shells_path.write_text(json.dumps(shells), encoding="utf-8")
            with self.assertRaises(ValueError):
                sync_downloads.update_from_shells(manifest, str(shells_path))
            updated = sync_downloads.update_from_shells(manifest, str(shells_path), allow_partial=True)
        ubuntu_row = next(r for r in updated["downloads"] if r["id"] == "ubuntu-x64")
        self.assertTrue(ubuntu_row["url"].endswith("/v0.145.0/amplifier_1.0.0_all.deb"))

    def test_publish_shells_workflow_pins_actions_and_serializes_branch_writes(self):
        raw = (ROOT / ".github/workflows/publish-shells.yml").read_text(encoding="utf-8")
        self.assertIn("group: release-channels-write", raw)
        self.assertIn("cancel-in-progress: false", raw)
        self.assertIn("persist-credentials: false", raw)
        self.assertNotIn("secrets.", raw)
        self.assertNotIn("RELEASE_CHANNELS_TOKEN", raw)
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("- uses:") or stripped.startswith("uses:"):
                action_ref = stripped.split("uses:", 1)[1].strip().split()[0]
                _, ref = action_ref.split("@", 1)
                self.assertEqual(len(ref), 40, f"Unpinned action in publish-shells.yml: {action_ref}")


if __name__ == "__main__":
    unittest.main()
