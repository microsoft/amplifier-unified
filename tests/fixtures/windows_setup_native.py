"""CI-only native checks of setup extraction, folders, removal and stop messages.

Compiles the actual setup sources with tests/windows/native_setup.Tests.cs on a
Windows runner and runs that entry. It shows no setup window and installs
nothing. An optional hash-bound original archive is only unpacked into a short
owned temporary root and removed; none of its programs runs. The real setup
file on a clean ordinary account is separate clean-room acceptance.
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


def run(base, receipt, *, archive=None, archive_sha256=None):
    report = {"schema": 1, "ok": False, "stage": "build", "setupFileQualified": False,
              "cleanAccountQualified": False}
    original = None
    started = time.monotonic()
    try:
        assert sys.platform == "win32"
        assert (archive is None) == (archive_sha256 is None), "Original archive requires its recorded SHA-256."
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
        command = [str(program)]
        if original is not None:
            command.extend(["--archive", str(original)])
        # The bounded metadata cases include 200002 ZIP entries. An optional
        # original host also writes its full payload once, without executing it.
        tested = subprocess.run(command, capture_output=True, text=True, timeout=900 if original else 300)
        actual = json.loads(tested.stdout.strip().splitlines()[-1])
        report["native"] = actual
        assert tested.returncode == 0 and actual["ok"] is True, tested.stderr[-2000:]
        assert actual["assertions"] >= 4250
        assert actual["cleanup"] is True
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--archive", type=Path,
                        help="Optional unchanged original host archive; extraction only, no execution")
    parser.add_argument("--archive-sha256", help="Recorded SHA-256 required with --archive")
    args = parser.parse_args()
    if (args.archive is None) != (args.archive_sha256 is None):
        parser.error("--archive and --archive-sha256 must be supplied together")
    return run(args.root, args.receipt, archive=args.archive, archive_sha256=args.archive_sha256)


if __name__ == "__main__":
    raise SystemExit(main())
