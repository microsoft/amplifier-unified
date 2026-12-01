"""Native checks of setup extraction, folders, removal and stop messages.

Compiles the actual setup sources with tests/windows/native_setup.Tests.cs on a
Windows runner and runs that entry. It shows no setup window and installs
nothing. An optional hash-bound original archive is only unpacked into a short
owned temporary root and removed; none of its programs runs. The real setup
file on a clean ordinary account is separate clean-room acceptance.
The focused directory-custody mode uses only marked disposable scratch folders;
it performs no account, task, registry, precheck, archive or window operation.
The focused maintenance-entry mode uses scratch receipts and command stand-ins
with the existing second-run progress window; it changes no real app entries.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
RECEIPT_MARKER = b'{"schema":1,"purpose":"native-setup-receipt-handoff"}'
ORIGINAL_RECEIPT = b'{"state":"original"}\n'
ADOPTED_RECEIPT = b'{"state":"adopted"}\n'
DIRECTORY_MARKER = b'{"schema":1,"purpose":"native-setup-directory-custody"}'
DIRECTORY_ORIGINAL = b'synthetic previous host\n'
DIRECTORY_NEW = b'synthetic new host\n'


def directory_child(root, action):
    """Exercise the actual rename while the native parent holds setup's pins."""
    if sys.platform != "win32":
        raise RuntimeError("The directory child requires native Windows.")
    root = Path(root)
    local = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    if (not root.is_absolute() or root.parent.parent != local
            or not re.fullmatch(r"amplifier-setup-test-[0-9a-f]{8}", root.parent.name)
            or not re.fullmatch(r"MaintenanceDirectory[A-Za-z]*", root.name)
            or action not in {"roundtrip", "fail"}):
        raise ValueError("Directory child accepts only its owned synthetic fixture.")
    spec = importlib.util.spec_from_file_location("setup_fixture_windows_files", ROOT / "amplifier_web/windows_files.py")
    files = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(files)
    host, previous = root / "host", root / "launcher-synthetic"
    with files.directory(root, owned_root=root, create=False) as owned:
        if owned.read_private("directory-fixture.json", limit=256) != DIRECTORY_MARKER:
            raise ValueError("Directory fixture marker differs.")
        if owned.read_private("consumer-install.json", limit=256) != ORIGINAL_RECEIPT:
            raise ValueError("Directory child refuses nonsynthetic receipt bytes.")
        with files.directory(host, owned_root=root, create=False) as original:
            if original.read_private("old.txt", limit=256) != DIRECTORY_ORIGINAL:
                raise ValueError("Directory child refuses nonsynthetic host bytes.")
        if set(path.name for path in host.iterdir()) != {"old.txt"} or os.path.lexists(previous):
            raise ValueError("Directory fixture has unexpected host entries.")
        renamed = {"ok": True}
        try:
            # This is the operation used by windows_launcher_refresh._move.
            # No retry or alternate primitive can hide the original refusal.
            os.rename(host, previous)
        except OSError as error:
            renamed = {"ok": False, "errorType": type(error).__name__,
                       "winError": getattr(error, "winerror", None)}
        replacements = []
        installed = False
        if renamed["ok"]:
            try:
                host.mkdir()
                with (host / "new.txt").open("xb") as stream:
                    stream.write(DIRECTORY_NEW)
                installed = (host / "new.txt").read_bytes() == DIRECTORY_NEW
                for content in (ADOPTED_RECEIPT, ORIGINAL_RECEIPT):
                    owned.publish_private("consumer-install.json", content, replace=True)
                    replacements.append({"ok": True})
            finally:
                # Only these exact synthetic names are part of this operation.
                if host.is_dir():
                    if (set(path.name for path in host.iterdir()) != {"new.txt"}
                            or (host / "new.txt").read_bytes() != DIRECTORY_NEW):
                        raise ValueError("Synthetic new host changed before rollback.")
                    (host / "new.txt").unlink()
                    host.rmdir()
                os.rename(previous, host)
        restored = ((host / "old.txt").read_bytes() == DIRECTORY_ORIGINAL
                    and not os.path.lexists(previous)
                    and owned.read_private("consumer-install.json", limit=256) == ORIGINAL_RECEIPT)
    print(json.dumps({"rename": renamed, "receiptReplacements": replacements,
                      "newHostInstalled": installed, "restored": restored}), flush=True)
    if action == "fail":
        if not renamed["ok"] or not restored:
            raise RuntimeError("The synthetic failure requires completed replacement and rollback.")
        print("synthetic maintenance child failure after rollback", file=sys.stderr, flush=True)
        return 23
    return 0


def receipt_child(root, action):
    """Use the real private writer, only inside an explicitly marked native fixture.

    This child neither imports the adoption lifecycle nor reads a real install.
    The native parent holds the same handles that Setup holds across its child.
    A finite result keeps expected sharing failures separate from test failures.
    """
    if sys.platform != "win32":
        raise RuntimeError("The receipt child requires native Windows.")
    root = Path(root)
    local = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    if (not root.is_absolute() or root.parent.parent != local
            or not re.fullmatch(r"amplifier-setup-test-[0-9a-f]{8}", root.parent.name)
            or not re.fullmatch(r"Receipt[A-Za-z]+", root.name)
            or action not in {"observe", "roundtrip", "adopt", "fail", "remove-fail"}):
        raise ValueError("Receipt child accepts only its owned synthetic fixture.")
    # -I isolates imports; select just the canonical private-file module from
    # this exact fixture source, without importing application startup code.
    spec = importlib.util.spec_from_file_location("setup_fixture_windows_files", ROOT / "amplifier_web/windows_files.py")
    files = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(files)
    with files.directory(root, owned_root=root, create=False) as owned:
        if owned.read_private("receipt-fixture.json", limit=256) != RECEIPT_MARKER:
            raise ValueError("Receipt fixture marker differs.")
        before = owned.read_private("consumer-install.json", limit=256)
        if before not in {ORIGINAL_RECEIPT, ADOPTED_RECEIPT}:
            raise ValueError("Receipt child refuses nonsynthetic receipt bytes.")
        attempts = []
        if action == "remove-fail":
            owned.remove_private("consumer-install.json", hashlib.sha256(before).hexdigest())
        elif action != "observe":
            values = [ADOPTED_RECEIPT]
            if action in {"roundtrip", "fail"}:
                values.append(ORIGINAL_RECEIPT)
            for content in values:
                try:
                    owned.publish_private("consumer-install.json", content, replace=True)
                    attempts.append({"ok": True})
                except OSError as error:
                    attempts.append({"ok": False, "errorType": type(error).__name__,
                                     "winError": getattr(error, "winerror", None)})
            if action != "roundtrip" and not all(row["ok"] for row in attempts):
                raise RuntimeError("Synthetic canonical receipt replacement failed.")
        after = None if action == "remove-fail" else owned.read_private("consumer-install.json", limit=256).decode("ascii")
    print(json.dumps({"attempts": attempts, "receipt": after, "committed": action == "adopt"}), flush=True)
    if action in {"fail", "remove-fail"}:
        print("synthetic canonical adoption failure", file=sys.stderr, flush=True)
        return 23
    return 0


def build(base):
    """Compile the actual setup sources with the native checks. Returns the program."""
    base = Path(base).resolve()
    spec = importlib.util.spec_from_file_location("native_bootstrap_builder", ROOT / "scripts/windows_bootstrap_native.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    inputs = builder.prepare(ROOT / "scripts", base / "build")
    program = base / "build/native-setup-tests.exe"
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    compiled = subprocess.run(
        [str(compiler), *inputs["compilerOptions"], "/main:UnifiedBootstrap.NativeSetupTests",
         "/out:" + str(program), *["/reference:" + name for name in inputs["references"]],
         *[str(base / "build" / name) for name in inputs["sources"]],
         str(ROOT / "tests/windows/native_setup.Tests.cs")],
        capture_output=True, text=True, timeout=180)
    assert compiled.returncode == 0, compiled.stdout[-4000:]
    return program


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(base, receipt, *, archive=None, archive_sha256=None, receipt_handoff=False,
        maintenance_directory_custody=False, maintenance_entries=False):
    report = {"schema": 1, "ok": False, "stage": "build", "setupFileQualified": False,
              "cleanAccountQualified": False}
    original = None
    started = time.monotonic()
    try:
        assert sys.platform == "win32"
        assert (archive is None) == (archive_sha256 is None), "Original archive requires its recorded SHA-256."
        assert not (receipt_handoff and archive is not None), "The focused receipt check does not unpack an archive."
        assert not (maintenance_directory_custody and (receipt_handoff or archive is not None)), \
            "The focused directory check runs only its synthetic directory cases."
        assert not (maintenance_entries and (receipt_handoff or maintenance_directory_custody or archive is not None)), \
            "The focused entry check runs only its synthetic entry cases."
        if archive is not None:
            report["stage"] = "verify original archive"
            path = Path(archive)
            assert not path.is_symlink() and path.is_file(), "Expected the original regular archive."
            assert re.fullmatch(r"[a-f0-9]{64}", archive_sha256), "Expected the recorded archive digest."
            assert 0 < path.stat().st_size <= 8 * 1024**3, "Original archive exceeds its size budget."
            assert _digest(path) == archive_sha256, "Original archive bytes differ."
            original = path.resolve()
            report["originalArchive"] = {"sha256": archive_sha256, "bytes": original.stat().st_size,
                                         "executed": False, "unchanged": False}
        report["stage"] = "build"
        program = build(base)
        report["stage"] = "native checks"
        command = [str(program), "--receipt-python", sys.executable,
                   "--receipt-fixture", str(Path(__file__).resolve())]
        if receipt_handoff:
            command.append("--receipt-handoff")
        if maintenance_directory_custody:
            command.append("--maintenance-directory-custody")
        if maintenance_entries:
            command.append("--maintenance-entries")
        if original is not None:
            command.extend(["--archive", str(original)])
        # The bounded metadata cases include 200002 ZIP entries. An optional
        # original host also writes its full payload once, without executing it.
        tested = subprocess.run(command, capture_output=True, text=True, timeout=900 if original else 300)
        actual = json.loads(tested.stdout.strip().splitlines()[-1])
        report["native"] = actual
        assert tested.returncode == 0 and actual["ok"] is True, tested.stderr[-2000:]
        assert actual["assertions"] >= (21 if maintenance_entries else 25 if maintenance_directory_custody else 40 if receipt_handoff else 4250)
        assert actual["cleanup"] is True
        if maintenance_entries:
            assert actual["maintenanceEntries"] == {
                "installedEntriesKept": True, "missingEntriesAdded": True,
                "unlistedReceipts": 6, "launcherFailureRetained": True,
                "entryFailureRetained": True, "receiptAndLinkUnchanged": True,
            }
            assert not {"archive", "precheckStop", "signInTask", "receiptHandoff",
                        "maintenanceDirectoryCustody", "failureDiagnostics"} & actual.keys()
            report.update(ok=True, stage="complete", scope="scratch maintenance entry observation and second-run commands only")
            return 0
        if not receipt_handoff:
            directory = actual["maintenanceDirectoryCustody"]
            assert all(directory[name] is True for name in (
                "originalSharingFailure", "replacementAndRollback", "otherPinsPreserved",
                "childFailureRetained", "strictAfterReopen", "releasedAfterDispose"))
            assert len(directory["nativeErrors"]) == 3 and all(code in (5, 32) for code in directory["nativeErrors"])
        if maintenance_directory_custody:
            assert not {"archive", "precheckStop", "signInTask", "receiptHandoff", "failureDiagnostics"} & actual.keys()
            report.update(ok=True, stage="complete", scope="marked scratch directory custody only")
            return 0
        assert actual["receiptHandoff"] == {
            "canonicalChild": True, "originalSharingFailure": True,
            "replacementAndRollback": True, "otherPinsPreserved": True,
            "unsafeReplacementRefused": True, "childFailureRetained": True,
            "doubleFailureRetained": True, "recoveryLog": True,
        }
        if receipt_handoff:
            assert "archive" not in actual and "precheckStop" not in actual
            report.update(ok=True, stage="complete", scope="receipt handoff and recovery log only")
            return 0
        assert actual["failureDiagnostics"] is True
        assert actual["archive"]["filesExtracted"] == 4200
        assert actual["archive"]["implicitDirectories"] == 9
        assert actual["archive"]["sharingPreserved"] is True
        assert actual["archive"]["unfinishedRemoved"] is True
        assert actual["archive"]["ordinaryPinBudgetPreserved"] is True
        assert actual["archive"]["prewriteRefusals"] == [
            "default-entry", "expanded-bytes", "files", "implicit-directories", "reservation"]
        if original is not None:
            assert actual["archive"]["original"]["files"] > 4096
            assert actual["archive"]["original"]["executed"] is False
            assert actual["archive"]["original"]["cleanup"] is True
        assert actual["elevation"] in {"none", "run-as-administrator", "always-administrator", "administrator"}
        # A stop of the checks before any question is setup's platform check here:
        # the elevation of the runner's account, or its Windows version.
        assert actual["precheckStop"] in {"none", "elevation", "windows-or-processor"}
        # The runner has no Amplifier task. "unavailable" here would mean that
        # setup stops on every ordinary PC, so only a proven "absent" passes.
        assert actual["signInTask"] == "absent"
        assert actual["ordinaryFolder"] in {"foreign", "unfinished"}
        report.update(ok=True, stage="complete")
        return 0
    finally:
        if original is not None:
            try:
                report["originalArchive"]["unchanged"] = _digest(original) == archive_sha256
            except OSError:
                report["originalArchive"]["unchanged"] = False
            if not report["originalArchive"]["unchanged"]:
                report["ok"] = False
        report["elapsedSeconds"] = round(time.monotonic() - started, 3)
        Path(receipt).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report), flush=True)
        if not report.get("ok"):
            # Do not let a passing native result hide an archive change detected
            # during final readback or a failure to finish owned cleanup.
            if sys.exc_info()[0] is None:
                raise RuntimeError("Native setup checks did not finish with a verified result.")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--receipt-child":
        return receipt_child(sys.argv[2], sys.argv[3])
    if len(sys.argv) == 4 and sys.argv[1] == "--directory-child":
        return directory_child(sys.argv[2], sys.argv[3])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--archive", type=Path,
                        help="Optional unchanged original host archive; extraction only, no execution")
    parser.add_argument("--archive-sha256", help="Recorded SHA-256 required with --archive")
    parser.add_argument("--receipt-handoff", action="store_true",
                        help="Only receipt replacement and recovery logging; no archive or window checks")
    parser.add_argument("--maintenance-directory-custody", action="store_true",
                        help="Only marked scratch directory replacement; no account, task, registry, precheck, archive or window checks")
    parser.add_argument("--maintenance-entries", action="store_true",
                        help="Only scratch entry observation and second-run commands; no real installation, account, task or registry checks")
    args = parser.parse_args()
    if (args.archive is None) != (args.archive_sha256 is None):
        parser.error("--archive and --archive-sha256 must be supplied together")
    if args.receipt_handoff and args.archive is not None:
        parser.error("--receipt-handoff cannot be combined with --archive")
    if args.maintenance_directory_custody and (args.receipt_handoff or args.archive is not None):
        parser.error("--maintenance-directory-custody cannot be combined with --receipt-handoff or --archive")
    if args.maintenance_entries and (args.receipt_handoff or args.maintenance_directory_custody or args.archive is not None):
        parser.error("--maintenance-entries cannot be combined with other focused modes or --archive")
    return run(args.root, args.receipt, archive=args.archive, archive_sha256=args.archive_sha256,
               receipt_handoff=args.receipt_handoff,
               maintenance_directory_custody=args.maintenance_directory_custody,
               maintenance_entries=args.maintenance_entries)


if __name__ == "__main__":
    raise SystemExit(main())
