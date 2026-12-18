"""Unit tests for Phase 2A thin Windows & Ubuntu native shell packaging."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import build_thin_shells as thin
from amplifier_web import consumer_composition as composition


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ThinShellBuildTests(unittest.TestCase):
    def test_parse_client_selection_validates_all_fields(self) -> None:
        valid = {
            "runId": "49013109437",
            "attempt": 1,
            "source": "a" * 40,
            "artifactId": 16633139828,
            "transportSha256": "b" * 64,
        }
        parsed = thin.parse_client_selection(json.dumps(valid))
        self.assertEqual(parsed["runId"], "49013109437")
        self.assertEqual(parsed["attempt"], 1)
        self.assertEqual(parsed["artifactId"], 16633139828)

        for bad in (
            {**valid, "source": "short"},
            {**valid, "transportSha256": "not-sha"},
            {**valid, "artifactId": 0},
            {**valid, "attempt": True},
            {**valid, "extra": 1},
        ):
            with self.assertRaises(ValueError):
                thin.parse_client_selection(bad)

    def test_build_windows_thin_omits_host_archive_and_emits_valid_shell_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client_dir = root / "client"
            client_dir.mkdir()
            (client_dir / "Amplifier.exe").write_bytes(b"MZ-fake-windows-shell")
            (client_dir / "settings.json").write_text('{"ok": true}\n', encoding="utf-8")

            client_source = "8b71e33388d93a07b295d42d849b0a2d795fd89c"
            client_manifest = root / "client-manifest.json"
            client_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "product": "amplifier-client-windows",
                        "version": "0.1.0-preview.5",
                        "source": client_source,
                        "targets": ["windows-x86_64"],
                        "entrypoint": "Amplifier.exe",
                    }
                ),
                encoding="utf-8",
            )

            webview_bytes = b"MZ-fake-webview2-bootstrapper"
            webview_exe = root / "MicrosoftEdgeWebview2Setup.exe"
            webview_exe.write_bytes(webview_bytes)
            webview_manifest = root / "webview2-manifest.json"
            webview_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "product": "microsoft-edge-webview2-bootstrapper",
                        "signature": "Valid",
                        "publisher": "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US",
                        "url": "https://go.microsoft.com/fwlink/p/?LinkId=2124703",
                        "bytes": len(webview_bytes),
                        "sha256": _sha256(webview_bytes),
                    }
                ),
                encoding="utf-8",
            )

            out_dir = root / "out"
            receipt = thin.build_windows_thin(
                shell_version="1.0.0",
                target="windows-x86_64",
                output_dir=out_dir,
                compiler=None,
                unified_source="1" * 40,
                client_dir=client_dir,
                client_manifest=client_manifest,
                prerequisite=webview_exe,
                prerequisite_manifest=webview_manifest,
            )

            self.assertEqual(receipt["packageKind"], "windows-inno-thin-installer")
            self.assertEqual(receipt["product"], "amplifier-client-windows")
            self.assertEqual(receipt["shellVersion"], "1.0.0")
            self.assertEqual(receipt["version"], "0.1.0-preview.5")
            self.assertEqual(receipt["source"], client_source)
            self.assertEqual(receipt["entrypoint"], "Amplifier.exe")
            self.assertFalse(receipt["compiled"])

            selection_iss = (out_dir / "selection.iss").read_text(encoding="utf-8")
            self.assertIn('#define BootstrapVersion "1.0.0"', selection_iss)
            self.assertIn("#define PythonURL ", selection_iss)
            self.assertIn("#define DesktopManifestSHA256 ", selection_iss)
            self.assertIn("#define WebViewSHA256 ", selection_iss)
            self.assertNotIn("HostArchiveSHA256", selection_iss)

            # Receipt metadata must be directly consumable by validate_shell_entry
            entry = composition.validate_shell_entry(
                {
                    "sequence": 1,
                    "product": receipt["product"],
                    "version": receipt["version"],
                    "source": receipt["source"],
                    "manifestSha256": receipt["manifestSha256"],
                    "packageKind": receipt["packageKind"],
                    "installer": {
                        "url": "https://github.com/microsoft/amplifier/releases/download/v1.0.0/AmplifierSetup-1.0.0-windows-x86_64.exe",
                        "sha256": "c" * 64,
                        "size": 123456,
                    },
                },
                target="windows-x86_64",
            )
            self.assertEqual(entry["manifestSha256"], receipt["manifestSha256"])

    def test_build_ubuntu_thin_composes_without_host_archive_and_writes_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_deb = root / "amplifier-desktop_0.1.3_all.deb"
            fake_deb.write_bytes(b"fake-deb")
            out_dir = root / "out"
            cache_dir = root / "cache"
            cache_dir.mkdir()

            manifest_sha = "f" * 64
            desktop_source = "3f7427898357d018bf69e39b4ccb09f4874d01a5"
            out_bytes = b"fake-thin-ubuntu-deb"

            def fake_compose(**kwargs):
                self.assertNotIn("host_archive", kwargs)
                kwargs["output"].parent.mkdir(parents=True, exist_ok=True)
                kwargs["output"].write_bytes(out_bytes)
                return {
                    "schemaVersion": 1,
                    "kind": "ubuntu-online-bootstrap",
                    "target": kwargs["target"],
                    "version": "1.0.0",
                    "source": "2" * 40,
                    "file": str(kwargs["output"]),
                    "sha256": _sha256(out_bytes),
                    "bootstrapSha256": kwargs["archive_sha256"],
                    "desktop": {
                        "sha256": kwargs["desktop_sha256"],
                        "version": "0.1.3",
                        "depends": "python3",
                        "source": desktop_source,
                        "entrypoint": "/usr/bin/amplifier-desktop",
                        "manifestSha256": manifest_sha,
                        "target": kwargs["target"],
                    },
                }

            with mock.patch.object(thin.ubuntu_pkg, "compose", side_effect=fake_compose), mock.patch.object(
                thin, "verify_ubuntu_thin_deb"
            ) as verify_mock:
                receipt = thin.build_ubuntu_thin(
                    shell_version="1.0.0",
                    target="linux-x86_64",
                    output_dir=out_dir,
                    cache_dir=cache_dir,
                    unified_source="2" * 40,
                    desktop_deb=fake_deb,
                )

            verify_mock.assert_called_once()
            self.assertEqual(receipt["packageKind"], "ubuntu-thin-installer")
            self.assertEqual(receipt["product"], "amplifier-client-linux")
            self.assertEqual(receipt["shellVersion"], "1.0.0")
            self.assertEqual(receipt["version"], "0.1.3")
            self.assertEqual(receipt["source"], desktop_source)
            self.assertEqual(receipt["manifestSha256"], manifest_sha)
            self.assertEqual(receipt["installer"]["filename"], "amplifier_1.0.0_amd64.deb")
            self.assertEqual(receipt["installer"]["size"], len(out_bytes))
            self.assertTrue((out_dir / "shell-build-receipt.json").is_file())

    def test_build_thin_shells_workflow_pins_actions_and_disables_credential_persistence(self) -> None:
        workflow = (ROOT / ".github/workflows/build-thin-shells.yml").read_text(encoding="utf-8")
        uses_lines = re.findall(r"uses:\s*([^\s#]+)", workflow)
        self.assertGreaterEqual(len(uses_lines), 6)
        for ref in uses_lines:
            self.assertRegex(ref, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("workflow_dispatch:", workflow)

    def test_verify_thin_shells_workflow_uses_standard_user_upgrade_harness_and_pinned_actions(self) -> None:
        workflow = (ROOT / ".github/workflows/verify-thin-shells.yml").read_text(encoding="utf-8")
        uses_lines = re.findall(r"uses:\s*([^\s#]+)", workflow)
        self.assertGreaterEqual(len(uses_lines), 2)
        for ref in uses_lines:
            self.assertRegex(ref, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("AMPLIFIER_CREATE_A_STANDARD_USER_ON_THIS_RUNNER: '1'", workflow)
        self.assertIn("scripts/verify_windows_thin_upgrade.py", workflow)
        script = ROOT / "scripts/verify_windows_thin_upgrade.py"
        self.assertTrue(script.is_file())
        source = script.read_text(encoding="utf-8")
        compile(source, str(script), "exec")
        # Ensure the harness upgrades over a live running prior host (no pre-upgrade stop).
        self.assertIn('before_task.get("state") == "running"', source)
        self.assertNotIn("priorStop", source)


if __name__ == "__main__":
    unittest.main()
