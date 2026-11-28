"""Desktop composition retains the standalone host artifact and app structure."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import zipfile

import pytest


spec = importlib.util.spec_from_file_location(
    "desktop_packaging", Path(__file__).resolve().parents[1] / "scripts/package_consumer_desktop.py"
)
assert spec and spec.loader
desktop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desktop)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_inputs(tmp_path: Path, target: str = "darwin-aarch64") -> dict:
    mac = target.startswith("darwin-")
    client = tmp_path / ("Amplifier.app" if mac else "windows-client")
    entrypoint = "Contents/MacOS/Amplifier" if mac else "Amplifier.exe"
    executable = client / entrypoint
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"native fixture")
    executable.chmod(0o755)
    if mac:
        (client / "Contents/Info.plist").write_bytes(b"plist fixture")
    metadata = tmp_path / "client-build.json"
    metadata.write_text(json.dumps({
        "schema_version": 1,
        "product": "amplifier-client-macos" if mac else "amplifier-client-windows",
        "source": "a" * 40, "version": "0.1.11", "targets": [target],
        "entrypoint": entrypoint,
    }))
    host = tmp_path / "standalone-host"
    python = "python/python.exe" if target.startswith("windows-") else "python/bin/python3.13"
    (host / python).parent.mkdir(parents=True)
    (host / python).write_bytes(b"python fixture")
    (host / python).chmod(0o755)
    (host / "app").mkdir()
    (host / "app/host.txt").write_bytes(b"host and web assets fixture")
    inventory = []
    for path in sorted(host.rglob("*")):
        if path.is_file():
            inventory.append({"path": path.relative_to(host).as_posix(), "sha256": digest(path.read_bytes()),
                              "size": path.stat().st_size, "mode": path.stat().st_mode & 0o777})
    (host / "bundle.json").write_text(json.dumps({
        "schema_version": 1, "product": "amplifier-unified", "version": "0.134.0",
        "source": "b" * 40, "target": target, "python": python, "files": inventory,
    }))
    return {"client": client, "client_manifest": metadata, "host": host,
            "output": tmp_path / "desktop", "target": target,
            "expected_host_sha256": digest((host / "bundle.json").read_bytes())}


@pytest.mark.parametrize("target", ["darwin-aarch64", "darwin-x86_64", "windows-x86_64", "windows-aarch64"])
def test_host_embedded_unchanged_and_receipt_requires_later_signing(tmp_path, target):
    args = make_inputs(tmp_path, target)
    receipt = desktop.compose(**args)
    embedded = args["output"] / receipt["host"]["path"]
    assert receipt["host"]["format"] == "zip"
    assert receipt["host"]["archive_sha256"] == digest(embedded.read_bytes())
    with zipfile.ZipFile(embedded) as archive:
        assert archive.read("bundle.json") == (args["host"] / "bundle.json").read_bytes()
        assert set(archive.namelist()) == {path.relative_to(args["host"]).as_posix()
                                          for path in args["host"].rglob("*") if path.is_file()}
        for path in args["host"].rglob("*"):
            if path.is_file():
                name = path.relative_to(args["host"]).as_posix()
                assert archive.read(name) == path.read_bytes()
                assert archive.getinfo(name).external_attr >> 16 & 0o777 == path.stat().st_mode & 0o777
    assert receipt["host"]["manifest_sha256"] == args["expected_host_sha256"]
    assert receipt["signing_required_after_composition"]
    assert receipt["stage"] == "unsigned"
    assert json.loads((args["output"] / "desktop.json").read_text()) == receipt


def test_host_archive_is_reproducible_despite_input_timestamps(tmp_path):
    args = make_inputs(tmp_path)
    first = desktop.compose(**args)
    original = (args["output"] / first["host"]["path"]).read_bytes()
    for path in args["host"].rglob("*"):
        if path.is_file():
            os.utime(path, (900000000, 900000000))
    args["output"] = tmp_path / "second-desktop"
    second = desktop.compose(**args)
    assert (args["output"] / second["host"]["path"]).read_bytes() == original


def test_mac_framework_links_are_retained(tmp_path):
    args = make_inputs(tmp_path)
    framework = args["client"] / "Contents/Frameworks/Example.framework"
    binary = framework / "Versions/A/Example"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"framework")
    (framework / "Versions/Current").symlink_to("A", target_is_directory=True)
    (framework / "Example").symlink_to("Versions/Current/Example")
    receipt = desktop.compose(**args)
    copied = args["output"] / receipt["client"]["path"] / "Contents/Frameworks/Example.framework"
    assert (copied / "Example").is_symlink()
    assert os.readlink(copied / "Example") == "Versions/Current/Example"
    assert (copied / "Example").read_bytes() == b"framework"


@pytest.mark.parametrize("entrypoint", ["../outside", "/outside", "Contents/../outside", "C:/outside", "Contents\\outside"])
def test_rejects_client_entrypoint_path_escape(tmp_path, entrypoint):
    args = make_inputs(tmp_path)
    metadata = json.loads(args["client_manifest"].read_text())
    metadata["entrypoint"] = entrypoint
    args["client_manifest"].write_text(json.dumps(metadata))
    with pytest.raises(ValueError):
        desktop.compose(**args)
    assert not args["output"].exists()


@pytest.mark.parametrize("kind", ["escape", "absolute", "broken", "cycle"])
def test_rejects_unsafe_mac_links(tmp_path, kind):
    args = make_inputs(tmp_path)
    outside = tmp_path / "outside"
    outside.write_text("outside")
    link = args["client"] / "bad-link"
    link.symlink_to({"escape": "../outside", "absolute": str(outside), "broken": "missing", "cycle": "bad-link"}[kind])
    with pytest.raises(ValueError):
        desktop.compose(**args)
    assert not args["output"].exists()


def test_rejects_windows_symlinks(tmp_path):
    args = make_inputs(tmp_path, "windows-x86_64")
    (args["client"] / "alias.exe").symlink_to("Amplifier.exe")
    with pytest.raises(ValueError, match="symbolic"):
        desktop.compose(**args)


@pytest.mark.parametrize("change", ["target", "product", "digest", "payload", "extra"])
def test_rejects_mismatched_or_changed_input(tmp_path, change):
    args = make_inputs(tmp_path)
    if change in {"target", "product"}:
        metadata = json.loads(args["client_manifest"].read_text())
        metadata["targets" if change == "target" else "product"] = (
            ["windows-x86_64"] if change == "target" else "amplifier-client-windows"
        )
        args["client_manifest"].write_text(json.dumps(metadata))
    elif change == "digest":
        args["expected_host_sha256"] = "c" * 64
    elif change == "payload":
        (args["host"] / "app/host.txt").write_bytes(b"modified host")
    else:
        (args["host"] / "unlisted.txt").write_bytes(b"unlisted")
    with pytest.raises(ValueError):
        desktop.compose(**args)
    assert not args["output"].exists()


def test_rejects_wrong_host_platform_with_matching_client_metadata(tmp_path):
    args = make_inputs(tmp_path)
    manifest = json.loads((args["host"] / "bundle.json").read_text())
    manifest["target"] = "linux-aarch64"
    (args["host"] / "bundle.json").write_text(json.dumps(manifest))
    args["expected_host_sha256"] = digest((args["host"] / "bundle.json").read_bytes())
    with pytest.raises(ValueError):
        desktop.compose(**args)


def test_preserves_existing_output_and_rejects_recursive_copy(tmp_path):
    args = make_inputs(tmp_path)
    args["output"].mkdir()
    kept = args["output"] / "keep"
    kept.write_text("saved")
    with pytest.raises(ValueError, match="new directory"):
        desktop.compose(**args)
    assert kept.read_text() == "saved"
    args["output"] = args["client"] / "nested-output"
    with pytest.raises(ValueError, match="inside an input"):
        desktop.compose(**args)


def test_rejects_preexisting_host_payload(tmp_path):
    args = make_inputs(tmp_path)
    (args["client"] / "Contents/Resources/Host").mkdir(parents=True)
    with pytest.raises(ValueError, match="already contains"):
        desktop.compose(**args)
