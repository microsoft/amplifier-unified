#!/usr/bin/env python3
"""Build and self-verify thin Windows (.exe) and Ubuntu (.deb) native shell installers.

Thin shells package the native desktop application and the shared online bootstrap
(`bootstrap.pyz`) WITHOUT bundling the ~700-800 MB host runtime archive. Fresh
installations pull the latest verified host release from `release-channels/channels.json`,
and fielded 0.144.16+ hosts update the native shell independently via
`release-channels/shells.json`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import consumer_release_handoff as handoff
import package_consumer_bootstrap as bootstrap_pkg
import package_consumer_desktop as desktop_pkg
import package_consumer_inno as inno_pkg
import package_consumer_ubuntu as ubuntu_pkg
from amplifier_web import consumer_composition as composition

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
SOURCE_RE = re.compile(r"^[a-f0-9]{40}$")

LINUX_CLIENT_REPO = "bkrabach/amplifier-client-linux"
LINUX_CLIENT_WORKFLOW = "check.yml"
LINUX_CLIENT_ARTIFACT = "ubuntu-source-preview"

WINDOWS_CLIENT_REPO = "bkrabach/amplifier-client-windows"
WINDOWS_CLIENT_WORKFLOW = "build.yml"
WINDOWS_CLIENT_ARTIFACTS = {
    "windows-x86_64": "unsigned-windows-preview-x64",
    "windows-aarch64": "unsigned-windows-preview-arm64",
}


def sha256_file(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def current_git_source(root: Path = ROOT) -> str:
    rev = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if not SOURCE_RE.fullmatch(rev):
        raise ValueError("Could not resolve 40-character Git HEAD commit.")
    return rev


def parse_client_selection(raw: str | dict) -> dict:
    """Validate an explicit native client GitHub Actions artifact selection."""
    value = json.loads(raw) if isinstance(raw, str) else raw
    required = {"runId", "attempt", "source", "artifactId", "transportSha256"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("Client selection requires exact keys: runId, attempt, source, artifactId, transportSha256.")
    run_id = str(value["runId"])
    attempt = value["attempt"]
    if isinstance(attempt, bool) or not re.fullmatch(r"[1-9][0-9]*", str(attempt)):
        raise ValueError("Client selection attempt must be a positive integer.")
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("Client selection runId must be a positive integer.")
    source = value["source"]
    artifact_id = value["artifactId"]
    transport_sha = value["transportSha256"]
    if (not isinstance(source, str) or not SOURCE_RE.fullmatch(source)
            or isinstance(artifact_id, bool) or not isinstance(artifact_id, int) or artifact_id < 1
            or not isinstance(transport_sha, str) or not SHA256_RE.fullmatch(transport_sha)):
        raise ValueError("Client selection source, artifactId, or transportSha256 is invalid.")
    return {
        "runId": run_id,
        "attempt": int(attempt),
        "source": source,
        "artifactId": artifact_id,
        "transportSha256": transport_sha,
    }


def acquire_linux_client(selection: dict, destination: Path, *, github=None) -> tuple[Path, str, dict, dict]:
    """Download and verify the selected Linux desktop .deb artifact."""
    chosen = parse_client_selection(selection)
    github = github or handoff.Github()
    origin = github.artifact(
        LINUX_CLIENT_REPO,
        chosen,
        workflows=[LINUX_CLIENT_WORKFLOW],
        name=LINUX_CLIENT_ARTIFACT,
        destination=destination,
    )
    if origin["artifactId"] != chosen["artifactId"] or origin["transportSha256"] != chosen["transportSha256"]:
        raise ValueError("Acquired Linux client artifact differs from explicit selection.")
    meta = json.loads((destination / "package.json").read_bytes())
    if meta.get("source") != chosen["source"]:
        raise ValueError("Linux client package.json source differs from selected commit.")
    deb_name = meta.get("file")
    if not isinstance(deb_name, str) or "/" in deb_name or "\\" in deb_name or not deb_name.endswith(".deb"):
        raise ValueError("Linux client package.json has an invalid .deb filename.")
    deb_path = destination / deb_name
    if deb_path.is_symlink() or not deb_path.is_file():
        raise ValueError("Linux client .deb is missing from artifact.")
    deb_sha = sha256_file(deb_path)
    if deb_sha != meta.get("sha256") or deb_path.stat().st_size != meta.get("bytes"):
        raise ValueError("Linux client .deb checksum or size differs from package.json.")
    return deb_path, deb_sha, meta, origin


def acquire_windows_client(
    selection: dict, target: str, destination: Path, *, github=None
) -> tuple[Path, Path, Path, Path, dict]:
    """Download and verify the selected Windows desktop artifact and WebView2 bootstrapper."""
    if target not in WINDOWS_CLIENT_ARTIFACTS:
        raise ValueError(f"Unsupported Windows target: {target}")
    chosen = parse_client_selection(selection)
    github = github or handoff.Github()
    origin = github.artifact(
        WINDOWS_CLIENT_REPO,
        chosen,
        workflows=[WINDOWS_CLIENT_WORKFLOW],
        name=WINDOWS_CLIENT_ARTIFACTS[target],
        destination=destination,
    )
    if origin["artifactId"] != chosen["artifactId"] or origin["transportSha256"] != chosen["transportSha256"]:
        raise ValueError("Acquired Windows client artifact differs from explicit selection.")
    manifest = destination / "client-manifest.json"
    metadata = desktop_pkg._client_metadata(manifest, target)
    if metadata["source"] != chosen["source"]:
        raise ValueError("Windows client manifest source differs from selected commit.")
    zips = sorted(destination.glob("*.zip"))
    if len(zips) != 1:
        raise ValueError("Expected exactly one Windows client zip inside artifact.")
    client_tree = destination / "native-client"
    handoff.extract_artifact(zips[0], client_tree)
    webview_exe = destination / "MicrosoftEdgeWebview2Setup.exe"
    webview_manifest = destination / "webview2-manifest.json"
    if not webview_exe.is_file() or not webview_manifest.is_file():
        raise ValueError("Windows client artifact is missing WebView2 bootstrapper or manifest.")
    return client_tree, manifest, webview_exe, webview_manifest, origin


def verify_ubuntu_thin_deb(deb_path: Path, *, target: str, desktop: dict, shell_version: str) -> None:
    """Self-verify the built thin .deb using the production host verifier."""
    from amplifier_web import consumer_online_setup as setup_mod

    deb_sha = sha256_file(deb_path)
    deb_size = deb_path.stat().st_size
    synthetic_url = (
        f"https://github.com/microsoft/amplifier/releases/download/v{shell_version}/{deb_path.name}"
    )
    shell_entry = composition.validate_shell_entry(
        {
            "sequence": 1,
            "product": "amplifier-client-linux",
            "version": desktop["version"],
            "source": desktop["source"],
            "manifestSha256": desktop["manifestSha256"],
            "packageKind": "ubuntu-thin-installer",
            "installer": {"url": synthetic_url, "sha256": deb_sha, "size": deb_size},
        },
        target=target,
    )
    dummy_recipe = {"target": target}
    setup_mod._native_package(deb_path, dummy_recipe, shell=shell_entry)


def verify_windows_native_stage(installer_exe: Path, *, target: str, desktop: dict) -> dict:
    """Execute the thin Inno Setup with /NATIVESTAGE and verify extracted desktop files."""
    from amplifier_web import windows_consumer_desktop as desktop_mod

    stage_parent = Path(installer_exe).resolve().parent.parent
    with tempfile.TemporaryDirectory(prefix="thin-shell-stage-", dir=stage_parent) as temp_root:
        stage_dir = Path(temp_root) / "stage"
        stage_dir.mkdir()
        command = [
            str(installer_exe),
            "/VERYSILENT",
            "/SUPPRESSMSGBOXES",
            "/SP-",
            "/NORESTART",
            f"/NATIVESTAGE={stage_dir}",
        ]
        subprocess.run(command, check=True, timeout=180)
        selected, _, _ = desktop_mod.source_info(stage_dir, desktop["manifestSha256"], target)
        expected = {
            "source": desktop["source"],
            "version": desktop["version"],
            "target": target,
            "manifestSha256": desktop["manifestSha256"],
            "entrypoint": desktop["entrypoint"],
        }
        if selected != expected:
            raise ValueError(f"Extracted Windows thin shell differs from receipt: {selected} != {expected}")
        return selected


def build_ubuntu_thin(
    *,
    shell_version: str,
    target: str,
    output_dir: Path,
    cache_dir: Path,
    unified_source: str | None = None,
    client_selection: dict | None = None,
    desktop_deb: Path | None = None,
    desktop_sha256: str | None = None,
    verify_package: bool = True,
    github=None,
) -> dict:
    """Build and verify a thin Ubuntu .deb (bare Python + bootstrap.pyz + amplifier-desktop)."""
    if not SEMVER_RE.fullmatch(shell_version):
        raise ValueError(f"shell_version must be X.Y.Z, got: {shell_version}")
    if target not in ubuntu_pkg.ARCHITECTURES:
        raise ValueError(f"Unsupported Linux target: {target}")
    if (client_selection is None) == (desktop_deb is None):
        raise ValueError("Provide either client_selection or local desktop_deb.")
    unified_source = unified_source or current_git_source()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    arch = ubuntu_pkg.ARCHITECTURES[target]
    deb_output = output_dir / f"amplifier_{shell_version}_{arch}.deb"

    with tempfile.TemporaryDirectory(prefix="thin-ubuntu-work-", dir=output_dir.parent) as temp_root:
        work = Path(temp_root)
        boot_path = work / "amplifier-unified-bootstrap.pyz"
        boot_meta = bootstrap_pkg.build(boot_path, version=shell_version, source=unified_source)
        origin = None
        if client_selection is not None:
            desktop_deb, desktop_sha256, _, origin = acquire_linux_client(
                client_selection, work / "linux-client", github=github
            )
        else:
            desktop_deb = Path(desktop_deb)
            desktop_sha256 = desktop_sha256 or sha256_file(desktop_deb)

        composed = ubuntu_pkg.compose(
            archive=boot_path,
            archive_sha256=boot_meta["sha256"],
            target=target,
            cache=Path(cache_dir),
            output=deb_output,
            desktop=desktop_deb,
            desktop_sha256=desktop_sha256,
        )
        desktop = composed["desktop"]
        if not desktop or "manifestSha256" not in desktop:
            raise ValueError("Composed Ubuntu thin shell is missing native desktop identity.")
        if verify_package:
            verify_ubuntu_thin_deb(deb_output, target=target, desktop=desktop, shell_version=shell_version)

    receipt = {
        "schemaVersion": 1,
        "kind": "thin-shell-build",
        "packageKind": "ubuntu-thin-installer",
        "product": "amplifier-client-linux",
        "target": target,
        "shellVersion": shell_version,
        "unifiedSource": unified_source,
        "bootstrapSha256": boot_meta["sha256"],
        "version": desktop["version"],
        "source": desktop["source"],
        "manifestSha256": desktop["manifestSha256"],
        "entrypoint": desktop["entrypoint"],
        "installer": {
            "filename": deb_output.name,
            "sha256": composed["sha256"],
            "size": deb_output.stat().st_size,
        },
        "verifiedNativePackage": verify_package,
        **({"origin": origin} if origin is not None else {}),
    }
    (output_dir / "shell-build-receipt.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return receipt


def build_windows_thin(
    *,
    shell_version: str,
    target: str,
    output_dir: Path,
    compiler: Path | None = None,
    unified_source: str | None = None,
    client_selection: dict | None = None,
    client_dir: Path | None = None,
    client_manifest: Path | None = None,
    prerequisite: Path | None = None,
    prerequisite_manifest: Path | None = None,
    verify_native_stage: bool = False,
    github=None,
) -> dict:
    """Build and optionally self-verify a thin Windows Inno Setup .exe (no bundled host.zip)."""
    if not SEMVER_RE.fullmatch(shell_version):
        raise ValueError(f"shell_version must be X.Y.Z, got: {shell_version}")
    if target not in WINDOWS_CLIENT_ARTIFACTS:
        raise ValueError(f"Unsupported Windows target: {target}")
    local_inputs = (client_dir, client_manifest, prerequisite, prerequisite_manifest)
    if (client_selection is not None) == any(item is not None for item in local_inputs):
        raise ValueError("Provide either client_selection or all four local client/prerequisite paths.")
    if client_selection is None and not all(item is not None for item in local_inputs):
        raise ValueError("All four local Windows client/prerequisite paths are required together.")
    unified_source = unified_source or current_git_source()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="thin-windows-work-", dir=output_dir.parent) as temp_root:
        work = Path(temp_root)
        boot_path = work / "amplifier-unified-bootstrap.pyz"
        boot_meta = bootstrap_pkg.build(boot_path, version=shell_version, source=unified_source)
        origin = None
        if client_selection is not None:
            client_dir, client_manifest, prerequisite, prerequisite_manifest, origin = acquire_windows_client(
                client_selection, target, work / "windows-client", github=github
            )
        inno_stage = work / "inno"
        composed = inno_pkg.compose(
            archive=boot_path,
            archive_sha256=boot_meta["sha256"],
            target=target,
            output=inno_stage,
            compiler=compiler,
            client=client_dir,
            client_manifest=client_manifest,
            prerequisite=prerequisite,
            prerequisite_manifest=prerequisite_manifest,
        )
        desktop = composed["desktop"]
        installer_info = None
        staged_verified = False
        if composed.get("compiled"):
            built_exe = Path(composed["file"])
            final_exe = output_dir / built_exe.name
            shutil.copyfile(built_exe, final_exe)
            exe_sha = sha256_file(final_exe)
            if exe_sha != composed["sha256"]:
                raise ValueError("Compiled thin Windows installer changed during copy.")
            if verify_native_stage:
                verify_windows_native_stage(final_exe, target=target, desktop=desktop)
                staged_verified = True
            installer_info = {
                "filename": final_exe.name,
                "sha256": exe_sha,
                "size": final_exe.stat().st_size,
            }
        else:
            shutil.copyfile(inno_stage / "selection.iss", output_dir / "selection.iss")

    receipt = {
        "schemaVersion": 1,
        "kind": "thin-shell-build",
        "packageKind": "windows-inno-thin-installer",
        "product": "amplifier-client-windows",
        "target": target,
        "shellVersion": shell_version,
        "unifiedSource": unified_source,
        "bootstrapSha256": boot_meta["sha256"],
        "version": desktop["version"],
        "source": desktop["source"],
        "manifestSha256": desktop["manifestSha256"],
        "entrypoint": desktop["entrypoint"],
        "compiled": bool(composed.get("compiled")),
        "verifiedNativeStage": staged_verified,
        **({"installer": installer_info} if installer_info is not None else {}),
        **({"origin": origin} if origin is not None else {}),
    }
    (output_dir / "shell-build-receipt.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    ubuntu = sub.add_parser("build-ubuntu", help="Build and verify a thin Ubuntu .deb")
    ubuntu.add_argument("--shell-version", required=True)
    ubuntu.add_argument("--target", choices=tuple(ubuntu_pkg.ARCHITECTURES), required=True)
    ubuntu.add_argument("--output-dir", type=Path, required=True)
    ubuntu.add_argument("--cache-dir", type=Path, required=True)
    ubuntu.add_argument("--unified-source")
    ubuntu.add_argument("--client-json", help="JSON {runId, attempt, source, artifactId, transportSha256}")
    ubuntu.add_argument("--desktop-deb", type=Path)
    ubuntu.add_argument("--desktop-sha256")
    ubuntu.add_argument("--skip-verify", action="store_true")

    windows = sub.add_parser("build-windows", help="Build and verify a thin Windows Inno .exe")
    windows.add_argument("--shell-version", required=True)
    windows.add_argument("--target", choices=tuple(WINDOWS_CLIENT_ARTIFACTS), required=True)
    windows.add_argument("--output-dir", type=Path, required=True)
    windows.add_argument("--compiler", type=Path)
    windows.add_argument("--unified-source")
    windows.add_argument("--client-json", help="JSON {runId, attempt, source, artifactId, transportSha256}")
    windows.add_argument("--client", type=Path)
    windows.add_argument("--client-manifest", type=Path)
    windows.add_argument("--prerequisite", type=Path)
    windows.add_argument("--prerequisite-manifest", type=Path)
    windows.add_argument("--verify-native-stage", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "build-ubuntu":
        result = build_ubuntu_thin(
            shell_version=args.shell_version,
            target=args.target,
            output_dir=args.output_dir,
            cache_dir=args.cache_dir,
            unified_source=args.unified_source,
            client_selection=parse_client_selection(args.client_json) if args.client_json else None,
            desktop_deb=args.desktop_deb,
            desktop_sha256=args.desktop_sha256,
            verify_package=not args.skip_verify,
        )
    else:
        result = build_windows_thin(
            shell_version=args.shell_version,
            target=args.target,
            output_dir=args.output_dir,
            compiler=args.compiler,
            unified_source=args.unified_source,
            client_selection=parse_client_selection(args.client_json) if args.client_json else None,
            client_dir=args.client,
            client_manifest=args.client_manifest,
            prerequisite=args.prerequisite,
            prerequisite_manifest=args.prerequisite_manifest,
            verify_native_stage=args.verify_native_stage,
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
