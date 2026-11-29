"""Scan exact Windows consumer artifacts without changing Defender policy.

This is build/publication evidence, not signing, reputation or Windows 11 UI
acceptance. A later scan never clears a different artifact's earlier detection.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

REPORT = "windows-defender-scan.json"
MAX_DETAIL = 16384
OBSERVE = r"""
$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$status=Get-MpComputerStatus
$scanner=@{};$scannerError=$null;$signatureUpdated=$null
try {
  $platform=Join-Path $env:ProgramData 'Microsoft\Windows Defender\Platform'
  $exe=Get-ChildItem -LiteralPath $platform -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+(?:-\d+)?$' } |
    Sort-Object { [version](($_.Name -split '-')[0]) } -Descending |
    ForEach-Object { Join-Path $_.FullName 'MpCmdRun.exe' } |
    Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  if(-not $exe){$exe=Join-Path $env:ProgramFiles 'Windows Defender\MpCmdRun.exe'}
  $file=Get-Item -LiteralPath $exe
  $signature=Get-AuthenticodeSignature -LiteralPath $exe
  $scanner=@{path=$file.FullName;sha256=(Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLower();
    fileVersion=$file.VersionInfo.FileVersion;signatureStatus=[string]$signature.Status;
    signer=$signature.SignerCertificate.Subject}
} catch {$scannerError=$_.Exception.Message}
if($status.AntivirusSignatureLastUpdated){$signatureUpdated=$status.AntivirusSignatureLastUpdated.ToUniversalTime().ToString('o')}
@{scanner=$scanner;scannerError=$scannerError;
  serviceEnabled=$status.AMServiceEnabled;antivirusEnabled=$status.AntivirusEnabled;
  realTimeProtectionEnabled=$status.RealTimeProtectionEnabled;mode=$status.AMRunningMode;
  engine=$status.AMEngineVersion;platform=$status.AMProductVersion;
  signature=$status.AntivirusSignatureVersion;
  signatureUpdated=$signatureUpdated} |
  ConvertTo-Json -Depth 5 -Compress
"""


def identity(path: Path) -> dict:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError("Scan input must be an existing regular file.")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"name": path.name, "bytes": info.st_size, "sha256": digest}


def selected_assets(directory: Path, archive: Path) -> tuple[dict, list[tuple[Path, dict]]]:
    report_path = directory / "windows-consumer-release.json"
    report = json.loads(report_path.read_bytes())
    from windows_consumer_release import validate_compiler
    compiler = validate_compiler(report["compiler"])
    version, source = report["version"], report["source"]
    if (report.get("kind") != "windows-consumer-packaged"
            or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or not re.fullmatch("[a-f0-9]{40}", source)
            or report["exe"]["name"] != f"AmplifierUnifiedSetup-{version}-windows-x64.exe"
            or archive.name != f"amplifier-unified-{version}-windows-x86_64.zip"):
        raise ValueError("Select the original complete Windows build and archive.")
    assets = []
    for path, digest in ((directory / report["exe"]["name"], report["exe"]["sha256"]),
                         (directory / "amplifier-unified.exe", report["commandSha256"]),
                         (archive, report["archiveSha256"])):
        item = identity(path)
        if item["sha256"] != digest:
            raise ValueError("Scan input differs from the selected build receipt.")
        assets.append((path.resolve(), item))
    return {"version": version, "source": source, "compiler": compiler,
            "buildReceiptSha256": identity(report_path)["sha256"]}, assets


class Defender:
    def observe(self) -> dict:
        if sys.platform != "win32":
            raise RuntimeError("Microsoft Defender requires a Windows validation runner.")
        executable = Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        # A pwsh-launched build can export PowerShell 7's module search path.
        # Let this inbox Windows PowerShell child discover its own inbox modules;
        # do not alter machine/user configuration or script execution policy.
        environment = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
        result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-Command", OBSERVE],
                                capture_output=True, text=True, encoding="utf-8",
                                timeout=30, creationflags=subprocess.CREATE_NO_WINDOW, env=environment)
        if result.returncode:
            raise ObservationFailure(result.returncode, (result.stdout + result.stderr)[-MAX_DETAIL:])
        return json.loads(result.stdout)

    def scan(self, scanner: str, path: Path):
        # Microsoft's custom no-remediation mode ignores exclusions and scans
        # archive contents. It does not alter real-time protection or policy.
        # Default scan exit 0 can include successful remediation; retaining this
        # option and verifying unchanged bytes are both required for a clean pass.
        return subprocess.run([scanner, "-Scan", "-ScanType", "3", "-File", str(path),
                               "-DisableRemediation"], capture_output=True, text=True,
                              errors="replace", timeout=600,
                              creationflags=subprocess.CREATE_NO_WINDOW)


class ObservationFailure(RuntimeError):
    def __init__(self, exit_code, detail):
        super().__init__(f"Defender observation failed (exit {exit_code}).")
        self.exit_code, self.detail = exit_code, detail


def ready(observation: dict) -> bool:
    scanner = observation.get("scanner", {})
    return (observation.get("serviceEnabled") is True
            and observation.get("antivirusEnabled") is True
            # On-demand custom scanning is distinct from real-time scanning.
            # Preserve the runner's existing real-time policy, including False.
            and type(observation.get("realTimeProtectionEnabled")) is bool
            and observation.get("mode") == "Normal"
            and scanner.get("signatureStatus") == "Valid"
            and "O=Microsoft Corporation" in scanner.get("signer", "")
            and bool(re.fullmatch("[a-f0-9]{64}", scanner.get("sha256", "")))
            and all(isinstance(observation.get(key), str) and observation[key]
                    for key in ("engine", "platform", "signature", "signatureUpdated")))


def scan(directory: Path, archive: Path, output: Path, *, defender=None) -> dict:
    if output.exists():
        raise ValueError("Retain the previous scan result; choose a new output file.")
    defender = defender or Defender()
    record = {"schema": 1, "kind": "windows-consumer-defender-scan", "status": "inconclusive",
              "startedAt": datetime.now(timezone.utc).isoformat(), "assets": [],
              "policyChanged": False, "remediationRequested": False}
    try:
        selected, assets = selected_assets(directory, archive)
        record.update(selected)
        before = defender.observe()
        record["before"] = before
        if not ready(before):
            record["status"] = "unavailable"
            record["error"] = "Microsoft Defender custom scanning with a verified scanner is unavailable."
            return record
        record["status"] = "clean"
        for path, expected in assets:
            item = {**expected, "status": "inconclusive"}
            record["assets"].append(item)
            if identity(path) != expected:
                raise ValueError("Selected scan bytes changed before the scan.")
            try:
                result = defender.scan(before["scanner"]["path"], path)
            except subprocess.TimeoutExpired as error:
                # The service may still be scanning. Do not cancel another scan,
                # retry this one, or turn an unknown outcome into a clean result.
                item.update(status="unknown", error=str(error)[:MAX_DETAIL])
                record["status"] = "inconclusive"
                break
            item.update(exitCode=result.returncode, detail=(result.stdout + result.stderr)[-MAX_DETAIL:])
            if result.returncode != 0:
                item["status"] = "detected-or-error"
                record["status"] = "not-clean"
                break
            if identity(path) != expected:
                raise ValueError("Selected scan bytes changed or were remediated.")
            item["status"] = "clean"
        after = defender.observe()
        record["after"] = after
        if not ready(after) or after != before:
            record["status"] = "inconclusive"
            record["error"] = "Scanner, signatures or active protection changed during validation."
        if record["status"] == "clean":
            for path, expected in assets:
                if identity(path) != expected:
                    raise ValueError("Selected artifacts changed after scanning.")
    except Exception as error:
        record["status"] = "inconclusive"
        record["error"] = f"{type(error).__name__}: {error}"[:MAX_DETAIL]
        if isinstance(error, ObservationFailure):
            record["observationFailure"] = {"exitCode": error.exit_code, "detail": error.detail}
    finally:
        record["finishedAt"] = datetime.now(timezone.utc).isoformat()
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2)
            stream.write("\n")
    return record


def verify(directory: Path, archive: Path, receipt: Path) -> dict:
    """Publication rechecks the exact bytes, never executes or reruns the scan."""
    selected, assets = selected_assets(directory, archive)
    if receipt.is_symlink() or receipt.stat().st_size > 128 * 1024:
        raise ValueError("Unsafe or oversized Microsoft Defender receipt.")
    value = json.loads(receipt.read_bytes())
    started = datetime.fromisoformat(value["startedAt"])
    finished = datetime.fromisoformat(value["finishedAt"])
    if (type(value.get("schema")) is not int or value["schema"] != 1
            or value.get("kind") != "windows-consumer-defender-scan"
            or value.get("status") != "clean" or value.get("policyChanged") is not False
            or value.get("remediationRequested") is not False
            or any(value.get(k) != v for k, v in selected.items())
            or not ready(value.get("before", {})) or value.get("after") != value.get("before")
            or not started.tzinfo or not finished.tzinfo or finished < started
            or len(value.get("assets", [])) != len(assets)):
        raise ValueError("A clean exact-artifact Microsoft Defender result is required.")
    for actual, (_, expected) in zip(value["assets"], assets, strict=True):
        if (actual.get("status") != "clean" or type(actual.get("exitCode")) is not int or actual["exitCode"] != 0
                or any(actual.get(k) != v for k, v in expected.items())):
            raise ValueError("Microsoft Defender receipt differs from the selected artifacts.")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("scan", "verify"))
    parser.add_argument("--producer", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    result = (scan if args.command == "scan" else verify)(args.producer, args.archive, args.receipt)
    print(json.dumps({key: result.get(key) for key in ("status", "source", "version", "error")}))
    return 0 if result["status"] == "clean" else 1


if __name__ == "__main__":
    raise SystemExit(main())
