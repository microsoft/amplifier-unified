"""Opt-in definition refresh for retained-artifact qualification on hosted Windows.

This fixture performs Microsoft's ordinary -SignatureUpdate before the existing
no-remediation scan. It never changes preferences, exclusions or stored threats.
It does not rebuild, install or launch the consumer artifacts.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import scan_windows_consumer as scanner

POLICY = ("serviceEnabled", "antivirusEnabled", "realTimeProtectionEnabled", "mode")


def version(value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", value):
        raise ValueError("A four-part Defender signature version is required.")
    return tuple(map(int, value.split(".")))


def selection_digest(directory: Path, archive: Path, *, desktop: bool = False) -> str:
    select = scanner.selected_desktop_assets if desktop else scanner.selected_assets
    selected, assets = select(directory, archive)
    data = {"selection": selected, "assets": [item for _, item in assets]}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require_selection(directory: Path, archive: Path, expected: str, *, desktop: bool = False) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", expected) or selection_digest(directory, archive, desktop=desktop) != expected:
        raise ValueError("Retained artifact identity differs from the dispatch-pinned selection.")


def prepare(directory: Path, archive: Path, output: Path, minimum: str, expected: str,
            *, defender=None, run=subprocess.run, desktop: bool = False) -> dict:
    if output.exists():
        raise ValueError("Preserve the previous definition-refresh receipt.")
    record = {"schema": 1, "kind": "hosted-defender-definition-refresh", "status": "inconclusive",
              "startedAt": datetime.now(timezone.utc).isoformat(), "minimumSignature": minimum,
              "selectionSha256": expected, "policyChanged": False, "remediationRequested": False,
              "selectionKind": "desktop" if desktop else "host"}
    try:
        floor = version(minimum)
        require_selection(directory, archive, expected, desktop=desktop)
        defender = defender or scanner.Defender()
        before = defender.observe()
        record["before"] = before
        if not scanner.ready(before):
            record.update(status="unavailable", error="Verified Microsoft Defender is unavailable.")
            return record
        command = [before["scanner"]["path"], "-SignatureUpdate"]
        record["command"] = command
        result = run(command, capture_output=True, text=True, errors="replace", timeout=300,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        record["update"] = {"exitCode": result.returncode,
                            "detail": (result.stdout + result.stderr)[-scanner.MAX_DETAIL:]}
        after = defender.observe()
        record["after"] = after
        if any(before.get(key) != after.get(key) for key in POLICY):
            record.update(policyChanged=True, error="Protection state changed during definition refresh.")
        elif result.returncode:
            record["error"] = "Normal definition refresh did not complete successfully; no retry requested."
        elif not scanner.ready(after) or version(after["signature"]) < floor:
            record.update(status="unavailable", error="Requested minimum Defender definitions are unavailable.")
        else:
            require_selection(directory, archive, expected, desktop=desktop)
            record["status"] = "ready"
    except subprocess.TimeoutExpired as error:
        record.update(error="Definition refresh outcome is unknown; do not replay it.",
                      timeoutSeconds=error.timeout)
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"[:scanner.MAX_DETAIL]
    finally:
        record["finishedAt"] = datetime.now(timezone.utc).isoformat()
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2)
            stream.write("\n")
    return record


def verify_scan(directory: Path, archive: Path, receipt: Path, minimum: str, expected: str, *, desktop: bool = False) -> dict:
    require_selection(directory, archive, expected, desktop=desktop)
    verify = scanner.verify_desktop if desktop else scanner.verify
    result = verify(directory, archive, receipt)
    if version(result["before"]["signature"]) < version(minimum):
        raise ValueError("Actual scan used definitions below the requested minimum.")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "verify-scan"))
    parser.add_argument("--producer", type=Path, required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--archive", type=Path)
    selection.add_argument("--composition", type=Path)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--minimum-signature", required=True)
    parser.add_argument("--selection-sha256", required=True)
    args = parser.parse_args()
    selected = args.composition if args.composition is not None else args.archive
    desktop = args.composition is not None
    if args.command == "prepare":
        if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
            raise RuntimeError("Definition refresh is limited to this disposable GitHub-hosted Windows qualification.")
        result = prepare(args.producer, selected, args.receipt, args.minimum_signature, args.selection_sha256, desktop=desktop)
    else:
        result = verify_scan(args.producer, selected, args.receipt, args.minimum_signature, args.selection_sha256, desktop=desktop)
    print(json.dumps({key: result.get(key) for key in ("status", "minimumSignature", "selectionSha256", "error")}))
    return 0 if result["status"] in ("ready", "clean") else 1


if __name__ == "__main__":
    raise SystemExit(main())
