"""Keep installation and recovery guidance tied to the shipped entry points."""

from pathlib import Path
import re
import shlex
import unittest
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]


class InstallationGuidanceTests(unittest.TestCase):
    def assert_local_link(self, document, target, anchor=None):
        source = ROOT / document
        links = [urlsplit(value) for value in re.findall(r"\[[^\]]+\]\(([^)]+)\)", source.read_text(encoding="utf-8"))]
        matches = [link for link in links if not link.scheme and link.path == target
                   and (anchor is None or link.fragment == anchor)]
        self.assertTrue(matches, f"{document} must link to {target}" + (f"#{anchor}" if anchor else ""))
        destination = source.parent / target
        self.assertTrue(destination.is_file(), str(destination))
        headings = re.findall(r"^#{1,6} +(.+)$", destination.read_text(encoding="utf-8"), re.M)
        anchors = {re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-") for heading in headings}
        for link in matches:
            if link.fragment:
                self.assertIn(link.fragment, anchors, f"Broken help anchor in {document}: {link.geturl()}")

    def test_manual_installs_select_the_installers_python(self):
        installer = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        selected = re.search(r'python install (\d+\.\d+)', installer)
        self.assertIsNotNone(selected)
        python = selected.group(1)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        guide_path = "docs/DEPLOYMENT.md"
        self.assertIn(f"{guide_path}#manual-installation", readme)
        guide = (ROOT / guide_path).read_text(encoding="utf-8")
        commands = [
            shlex.split(line)
            for line in (readme + "\n" + guide).splitlines()
            if line.startswith("uv tool install ")
        ]
        # The three manual platform examples remain; repair now uses reset.
        self.assertGreaterEqual(len(commands), 3)
        for command in commands:
            with self.subTest(command=command):
                self.assertIn("--python", command)
                self.assertEqual(command[command.index("--python") + 1], python)

    def test_platform_downloads_are_versioned_and_pending_rows_have_no_link(self):
        guide = (ROOT / "docs/INSTALL.md").read_text(encoding="utf-8")
        # Platform availability and native package selection are the promise;
        # a separate version column and particular link labels are not.
        rows = [tuple(cell.strip() for cell in line.strip("| ").split("|"))
                for line in guide.splitlines() if line.startswith("|")]
        self.assertTrue(rows)
        self.assertTrue(all(len(row) == 2 for row in rows))
        rows = rows[2:]  # The table's heading and separator.
        downloads = dict(rows)
        expected = {
            "Windows 11, Intel or AMD": ("AmplifierSetup-{version}-windows-x86_64.exe",),
            "Windows 11, ARM64": ("AmplifierSetup-{version}-windows-aarch64.exe",),
            "Mac, Apple silicon": ("Amplifier-macOS-full-darwin-aarch64.dmg", "Amplifier-macOS-thin.dmg"),
            "Mac, Intel": ("Amplifier-macOS-full-darwin-x86_64.dmg", "Amplifier-macOS-thin.dmg"),
            "Ubuntu, Intel or AMD": ("amplifier_{version}_amd64.deb",),
            "Ubuntu, ARM64": ("amplifier_{version}_arm64.deb",),
        }
        self.assertEqual(len(rows), len(downloads))  # No duplicate or silently replaced platform.
        self.assertEqual(set(downloads), set(expected) | {"Ubuntu in WSL 2"})
        for platform, filenames in expected.items():
            with self.subTest(platform=platform):
                download = downloads[platform]
                links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", download)
                if filenames is None:
                    self.assertFalse(links)
                    self.assertNotRegex(download, r"https?://")
                    self.assertRegex(download.lower(), r"not available|pending")
                    continue
                self.assertEqual(len(links), 1)
                match = re.fullmatch(
                    r"https://github\.com/microsoft/amplifier(?:-unified|-client-macos|-client-windows|-client-linux)?/releases/download/v(\d+\.\d+\.\d+)/([^/?#]+)",
                    links[0])
                self.assertIsNotNone(match, links[0])
                version, basename = match.groups()
                allowed = {pattern.format(version=version) for pattern in filenames}
                self.assertIn(basename, allowed)
        # WSL uses the current headless entry inside its distro, never a desktop installer.
        wsl = downloads["Ubuntu in WSL 2"]
        self.assertIn("shell/headless", wsl)
        self.assertEqual(re.findall(r"\[[^\]]+\]\(([^)]+)\)", wsl), ["#wsl"])
        self.assertNotRegex(wsl, r"https?://|\.exe|\.deb")

    def test_downloads_manifest_is_in_sync_and_no_retired_site_links_remain(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("sync_downloads", ROOT / "scripts/sync_downloads.py")
        sync_downloads = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync_downloads)
        self.assertEqual(sync_downloads.main(["--check"]), 0)
        for rel in ("README.md", "docs/INSTALL.md", "docs/RESET.md", "docs/RELEASING.md", "docs/ecosystem-map.json"):
            content = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("unified.amplifier.ms", content, f"Retired site reference in {rel}")

    def test_windows_details_are_linked_and_state_the_preview_limits(self):
        def source(path):
            return (ROOT / path).read_text(encoding="utf-8")

        readme = source("README.md")
        guide = source("docs/INSTALL.md")
        section = source("docs/INSTALL-WINDOWS.md")
        self.assert_local_link("README.md", "docs/INSTALL.md", "windows")
        self.assert_local_link("docs/INSTALL.md", "INSTALL-WINDOWS.md")
        self.assert_local_link("docs/INSTALL-WINDOWS.md", "INSTALL.md", "downloads")
        self.assertNotIn("/releases/latest/download/", readme + guide + section)
        # The names people need to launch and remove the app match the product.
        shell = source("amplifier_web/windows_consumer_shell.py")
        apps_entry = re.search(r'"DisplayName": "([^"]+)"', shell).group(1)
        start_entry = re.search(r'LINKS = \{"([^"]+)\.lnk": ""', shell).group(1)
        for shown in (apps_entry, start_entry):
            self.assertIn(f"**{shown}**", section)
        plain = " ".join(section.replace("**", "").split())
        self.assertRegex(plain, re.escape(start_entry) + r".*?Start menu")
        self.assertRegex(plain, r"Settings\s*[→>]\s*Apps\s*[→>]\s*Installed apps")
        self.assertRegex(plain.lower(), r"preview.*unsigned")
        self.assertRegex(plain, r"do not need Run as administrator")
        self.assertIn("usual Windows account", plain)
        self.assertRegex(plain.lower(), r"approve.*certificate")
        # Folder: one statement for each AI connection that the app offers, and no more than is known.
        reference = source("docs/design/native-windows-installation.md").split("\n## Windows preview reference\n", 1)[1]
        folder = " ".join(reference.split("\n- **Folder:**", 1)[1].split("\n- **Uninstall:**", 1)[0].split())
        self.assertTrue(folder.startswith(
            "Amplifier installs into `%LOCALAPPDATA%\\Amplifier` and keeps your chats, settings and accounts there. "
            "What a chat writes outside that folder depends on the AI connection:"), folder)
        import json
        offered = [row["name"] for row in json.loads(source("amplifier_web/ai_services.json"))]
        self.assertEqual(sorted(re.findall(r"\*\*([^*]+?):?\*\*", folder)), sorted(offered))
        statements = (
                # What the tests on a PC looked at, and what they found. Their probe reads names directly in
                # a fixed list of places of the Windows account. It does not look inside other folders, and it
                # does not see every file that a chat can write. So this statement must not say that a chat
                # wrote no file outside the folder.
                "- **OpenAI API:** after a chat in our tests on a PC, we looked for a file or folder with "
                "\"amplifier\" in its name. We looked directly in the usual places of the Windows account, "
                "such as the profile folder, AppData, Documents and the Desktop. Outside the folder, we found "
                "only one that Amplifier made: the Start-menu entry from setup. We did not look inside other "
                "folders there or on the rest of the disk.",
                # Both halves were seen on a PC: the file outside the folder with an earlier version, and
                # the file inside the folder with 0.106.3. The probes of that test read names in the usual
                # per-user places, not every file on the PC. So the statement says where the file was written
                # and that the earlier folder did not appear. It must not say that nothing is outside the folder.
                # An installation that ran an earlier version can hold the file outside, and nothing deletes it.
                "- **Anthropic API:** up to version 0.106.2, a chat writes one small file outside the folder: "
                "`%USERPROFILE%\\.amplifier\\rate-limit-state.json`. We saw this in a test on a PC. "
                "From version 0.106.3 on, Amplifier writes that file inside the folder instead. "
                "We tested a new installation of version 0.106.3 on a PC with one chat and one "
                "\"Send test message\" check of the connection. Both wrote the file inside the folder. "
                "The folder `%USERPROFILE%\\.amplifier` did not appear. "
                "A file that an earlier version wrote stays where it is. "
                "Later versions do not use it, and uninstall does not remove it. You can delete it.",
                "- **GitHub Copilot Subscription:** its component makes two folders, "
                "`%USERPROFILE%\\.amplifier-provider-github-copilot` and "
                "`%LOCALAPPDATA%\\amplifier-provider-github-copilot`. We read this in its source code. "
                "We have not tested it on a PC.",
                "- **ChatGPT Subscription**, **Google Gemini API**, **OpenAI Compatible API** and **vLLM:** "
                "we have not tested this.")
        # The item is these sentences and nothing else: it must not say that nothing is outside the folder.
        self.assertEqual(folder.split(" depends on the AI connection: ", 1)[1], " ".join(statements))
        # A tripwire for the broad claim, also when it is added to the pinned text above. It refuses these
        # words in every sentence, also in a true one that limits or denies the claim. Read the wording and
        # its evidence before you change this line.
        self.assertNotIn("no file outside", folder)
        # "Amplifier writes that file inside the folder" is the host's rule, with that file name. The statement
        # names three versions: the last release without the rule, the first release with it, and the release
        # that was tested on a PC. This check refuses a version that does not exist yet, a first release with
        # the rule that is not later than the last one without it, and a tested release that does not have the
        # rule. It cannot see a release or a PC: whoever changes a number here reads the release and the
        # clean-room record first.
        from amplifier_web.provider_state_files import STATE_FILES
        self.assertEqual(STATE_FILES["provider-anthropic"]["rate_limit_state_path"], "rate-limit-state.json")
        self.assertIn('"AMPLIFIER_HOME": "shared"', source("amplifier_web/windows_consumer.py"))

        def number(version):
            return tuple(map(int, version.split(".")))

        anthropic = folder.split("- **Anthropic API:**", 1)[1].split(" - **", 1)[0]
        without, = re.findall(r"up to version (\d+\.\d+\.\d+),", anthropic)
        first, = re.findall(r"From version (\d+\.\d+\.\d+) on,", anthropic)
        tested, = re.findall(r"We tested a new installation of version (\d+\.\d+\.\d+) on a PC ", anthropic)
        self.assertEqual(sorted(re.findall(r"\d+\.\d+\.\d+", anthropic)), sorted([without, first, tested]))
        current = re.search(r'^version = "(\d+\.\d+\.\d+)"$', source("pyproject.toml"), re.M).group(1)
        self.assertLess(number(without), number(first))
        self.assertLessEqual(number(first), number(tested))
        self.assertLessEqual(number(tested), number(current))
        # The item "Uninstall" has its own case, which compares every sentence with what the product shows:
        # tests/test_windows_uninstall.py, test_guide_uninstall_item_is_sentence_for_sentence_what_the_product_shows.
        self.assertNotIn("Native Windows is not yet supported", readme)
        # The design stays a record of what is tested, not a support claim.
        self.assert_local_link("docs/INSTALL-WINDOWS.md", "design/native-windows-installation.md")
        design = source("docs/design/native-windows-installation.md")
        self.assertIn("**not a native Windows support claim**", design)
        self.assertIn("Qualified native Windows support is not claimed.", " ".join(design.split()))

    def test_windows_download_help_and_preserving_repair_remain_reachable(self):
        section = (ROOT / "docs/INSTALL-WINDOWS.md").read_text(encoding="utf-8")
        # These are the OS/browser control labels, independent of step numbers.
        self.assertIn("Edge", section)
        self.assertRegex(section, r"Keep.*Keep anyway")
        self.assertRegex(section, r"More info.*Run anyway")
        self.assertRegex(section, r"organization.*blocks installation.*IT")
        self.assert_local_link("docs/INSTALL-WINDOWS.md", "RESET.md")
        self.assert_local_link("docs/INSTALL.md", "RESET.md")
        self.assert_local_link("docs/RESET.md", "INSTALL.md", "downloads")
        self.assert_local_link("docs/RESET.md", "DEPLOYMENT.md", "script-installation")
        self.assert_local_link("docs/RESET.md", "DEPLOYMENT.md", "advanced-repair")
        reset = " ".join((ROOT / "docs/RESET.md").read_text(encoding="utf-8").split())
        self.assertRegex(reset, r"chats, settings and saved AI accounts.*stay in place")
        self.assertIn("Do not uninstall", reset)
        self.assertIn("Let running work finish", reset)
        self.assertIn("usual computer account", reset)
        self.assertRegex(reset, r"WSL.*same Ubuntu distribution")
        self.assertIn("amplifier-setup", reset)
        self.assertIn("amplifier-setup --repair", reset)
        self.assertIn("--no-open", reset)
        self.assertNotIn("Set up Amplifier", reset)
        install = " ".join((ROOT / "docs/INSTALL.md").read_text(encoding="utf-8").split())
        self.assertIn("amplifier-setup --repair", install)
        self.assertIn("without `sudo`", install)
        self.assertIn("amplifier reset", reset)
        self.assertLess(reset.index("INSTALL.md#downloads"), reset.index("amplifier reset"))
        self.assertIn("Settings → Updates", section)


if __name__ == "__main__":
    unittest.main()
