"""Desktop composition retains the standalone host artifact and app structure."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import zipfile

import pytest
from test_windows_packaged_release import built  # canonical producer receipt fixture


spec = importlib.util.spec_from_file_location(
    "desktop_packaging", Path(__file__).resolve().parents[1] / "scripts/package_consumer_desktop.py"
)
assert spec and spec.loader
desktop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desktop)


@pytest.mark.parametrize('dirty', [False, True])
@pytest.mark.parametrize('current_verifier', [False, True])
def test_retained_windows_verifier_rejects_wrong_or_modified_source_before_execution(tmp_path, monkeypatch, dirty, current_verifier):
    expected = 'a' * 40
    def observation(argv, **kwargs):
        if argv[1] == 'rev-parse':
            return expected if dirty else 'b' * 40
        return b' M scripts/windows_bootstrap_native.cs\n'
    monkeypatch.setattr(desktop.subprocess, 'check_output', observation)
    monkeypatch.setattr(desktop.subprocess, 'run', lambda *a, **kw: pytest.fail('Changed producer must never execute'))
    with pytest.raises(ValueError, match='unchanged selected producer'):
        desktop.verify_windows_setup(tmp_path, tmp_path / 'host.zip',
                                     {'source': expected, 'version': '1.2.3'}, 'c' * 64, 'd' * 64, tmp_path,
                                     current_verifier=current_verifier)


def test_later_validation_names_current_policy_and_retained_compiler_inputs(tmp_path, monkeypatch):
    def observation(argv, **kwargs):
        return 'a' * 40 if argv[1] == 'rev-parse' else b''
    monkeypatch.setattr(desktop.subprocess, 'check_output', observation)
    calls = []
    monkeypatch.setattr(desktop.subprocess, 'run', lambda *a, **kw: calls.append((a, kw)))
    desktop.verify_windows_setup(tmp_path, tmp_path / 'host.zip',
        {'source': 'a' * 40, 'version': '1.2.3'}, 'c' * 64, 'd' * 64, tmp_path,
        current_verifier=True)
    (argv,), options = calls[0]
    assert options == {'check': True}
    assert "Path(current)/'scripts'" in argv[4]
    assert "script_dir=Path(source)/'scripts'" in argv[4]
    assert argv[5] == str(Path(desktop.__file__).resolve().parent.parent)
    assert argv[6] == str(tmp_path)
    with pytest.raises(ValueError, match='exact retained producer'):
        desktop.verify_windows_setup(tmp_path, tmp_path / 'host.zip',
            {'source': 'a' * 40, 'version': '1.2.3'}, 'c' * 64, 'd' * 64,
            current_verifier=True)


def test_retained_windows_verifier_failure_remains_a_failure(tmp_path, monkeypatch):
    def observation(argv, **kwargs):
        return 'a' * 40 if argv[1] == 'rev-parse' else b''
    monkeypatch.setattr(desktop.subprocess, 'check_output', observation)
    def refused(argv, **kwargs):
        assert argv[1:4] == ['-B', '-I', '-c']
        assert argv[-4:] == ['a' * 40, '1.2.3', 'c' * 64, 'd' * 64]
        assert 'native.verify_packaged' in argv[4] and kwargs == {'check': True}
        raise subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(desktop.subprocess, 'run', refused)
    with pytest.raises(subprocess.CalledProcessError):
        desktop.verify_windows_setup(tmp_path, tmp_path / 'host.zip',
                                     {'source': 'a' * 40, 'version': '1.2.3'}, 'c' * 64, 'd' * 64, tmp_path)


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
    (host / "app/host.txt").chmod(0o644)
    inventory = []
    for path in sorted(host.rglob("*")):
        if path.is_file():
            inventory.append({"path": path.relative_to(host).as_posix(), "sha256": digest(path.read_bytes()),
                              "size": path.stat().st_size, "mode": path.stat().st_mode & 0o777})
    (host / "bundle.json").write_text(json.dumps({
        "schema_version": 1, "product": "amplifier-unified", "version": "0.134.0",
        "source": "b" * 40, "target": target, "python": python, "files": inventory,
    }))
    archive = tmp_path / "downloads" / f"amplifier-unified-0.134.0-{target}.zip"
    archive.parent.mkdir()
    args = {"client": client, "client_manifest": metadata, "host_archive": archive,
            "output": tmp_path / "desktop", "target": target}
    write_archive(args, host)
    return args


def write_archive(args, host):
    # Noncanonical compression/timestamps are intentional: composition must
    # copy the original selected ZIP, never reconstruct equivalent contents.
    with zipfile.ZipFile(args["host_archive"], "w", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(host.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(host).as_posix())
        archive.comment = b"standalone release artifact"
    args["expected_archive_sha256"] = digest(args["host_archive"].read_bytes())
    args["expected_host_sha256"] = digest((host / "bundle.json").read_bytes())


@pytest.mark.parametrize("target", ["darwin-aarch64", "darwin-x86_64"])
def test_host_embedded_unchanged_and_receipt_requires_later_signing(tmp_path, target):
    args = make_inputs(tmp_path, target)
    receipt = desktop.compose(**args)
    embedded = args["output"] / receipt["host"]["path"]
    assert embedded.read_bytes() == args["host_archive"].read_bytes()
    assert receipt["host"]["format"] == "zip"
    assert receipt["host"]["archive_sha256"] == digest(embedded.read_bytes())
    with zipfile.ZipFile(embedded) as archive:
        assert archive.read("bundle.json") == ((tmp_path / "standalone-host") / "bundle.json").read_bytes()
        assert set(archive.namelist()) == {path.relative_to((tmp_path / "standalone-host")).as_posix()
                                          for path in (tmp_path / "standalone-host").rglob("*") if path.is_file()}
        for path in (tmp_path / "standalone-host").rglob("*"):
            if path.is_file():
                name = path.relative_to((tmp_path / "standalone-host")).as_posix()
                assert archive.read(name) == path.read_bytes()
                assert archive.getinfo(name).external_attr >> 16 & 0o777 == path.stat().st_mode & 0o777
    assert receipt["host"]["manifest_sha256"] == args["expected_host_sha256"]
    assert receipt["signing_required_after_composition"]
    assert receipt["stage"] == "unsigned"
    selection = json.loads((embedded.parent / "delivery.json").read_bytes())
    assert selection["archive_sha256"] == args["expected_archive_sha256"]
    assert selection["manifest_sha256"] == args["expected_host_sha256"]
    assert selection["asset_name"] == args["host_archive"].name
    assert (embedded.parent / "host.manifest.json").read_bytes() == (tmp_path / "standalone-host/bundle.json").read_bytes()
    assert json.loads((args["output"] / "desktop.json").read_text()) == receipt


def test_host_archive_is_reproducible_despite_input_timestamps(tmp_path):
    args = make_inputs(tmp_path)
    first = desktop.compose(**args)
    original = (args["output"] / first["host"]["path"]).read_bytes()
    for path in (tmp_path / "standalone-host").rglob("*"):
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
        ((tmp_path / "standalone-host") / "app/host.txt").write_bytes(b"modified host")
    else:
        ((tmp_path / "standalone-host") / "unlisted.txt").write_bytes(b"unlisted")
    if change in {"payload", "extra"}:
        write_archive(args, tmp_path / "standalone-host")
    with pytest.raises(ValueError):
        desktop.compose(**args)
    assert not args["output"].exists()


def test_rejects_wrong_host_platform_with_matching_client_metadata(tmp_path):
    args = make_inputs(tmp_path)
    manifest = json.loads(((tmp_path / "standalone-host") / "bundle.json").read_text())
    manifest["target"] = "linux-aarch64"
    ((tmp_path / "standalone-host") / "bundle.json").write_text(json.dumps(manifest))
    write_archive(args, tmp_path / "standalone-host")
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


def test_archive_digest_change_is_not_accepted_as_equivalent_contents(tmp_path):
    args = make_inputs(tmp_path)
    with zipfile.ZipFile(args["host_archive"], "a") as archive:
        archive.comment = b"changed delivery"
    with pytest.raises(ValueError, match="selected release"):
        desktop.compose(**args)
    assert not args["output"].exists()


def test_host_release_is_copied_without_archive_writer(tmp_path, monkeypatch):
    args = make_inputs(tmp_path)
    original = zipfile.ZipFile
    def read_only(file, mode="r", *a, **kw):
        assert mode == "r", "Desktop composition must not regenerate the standalone host archive"
        return original(file, mode, *a, **kw)
    monkeypatch.setattr(zipfile, "ZipFile", read_only)
    desktop.compose(**args)


def test_standalone_mac_installer_uses_the_identical_host_payload_and_distinct_product(tmp_path):
    args = make_inputs(tmp_path)
    metadata = json.loads(args["client_manifest"].read_text())
    metadata["product"] = "amplifier-host-setup-macos"
    args["client_manifest"].write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="manifest"):
        desktop.compose(**args)
    receipt = desktop.compose(**args, kind="host-setup")
    assert receipt["product"] == "amplifier-host-installer"
    assert receipt["client"]["product"] == "amplifier-host-setup-macos"
    assert (args["output"] / receipt["host"]["path"]).read_bytes() == args["host_archive"].read_bytes()
    assert receipt["signing_required_after_composition"] is True


@pytest.mark.parametrize("target", ["darwin-aarch64", "windows-x86_64"])
def test_full_client_cannot_be_presented_as_a_standalone_host_installer(tmp_path, target):
    args = make_inputs(tmp_path, target)
    with pytest.raises(ValueError):
        desktop.compose(**args, kind="host-setup")
    assert not args["output"].exists()


def windows_inputs(tmp_path, built):
    directory, archive, report, _, _ = built
    args = make_inputs(tmp_path / "desktop-inputs", "windows-x86_64")
    args.update(host_archive=archive, windows_setup=directory,
                output=tmp_path.parent / (tmp_path.name + "-desktop-output"),
                expected_archive_sha256=report["archiveSha256"], expected_host_sha256=report["manifestSha256"])
    return args


def test_full_windows_package_reuses_verified_native_setup_and_original_archive(tmp_path, built):
    args = windows_inputs(tmp_path, built)
    receipt = desktop.compose(**args)
    support = args["output"] / "Amplifier/support/host"
    directory, archive, report, _, _ = built
    assert (support / "host.zip").read_bytes() == archive.read_bytes()
    assert (support / "Setup.exe").read_bytes() == (directory / report["exe"]["name"]).read_bytes()
    setup = json.loads((support / "setup.json").read_bytes())
    assert setup == receipt["host_setup"]
    assert setup["asset_name"] == report["exe"]["name"]
    assert setup["source"] == receipt["host"]["source"]
    assert receipt["stage"] == "unsigned"


@pytest.mark.parametrize("change", ["setup", "plan", "archive", "source"])
def test_windows_composition_rejects_changed_or_unrelated_native_setup(tmp_path, built, change):
    args = windows_inputs(tmp_path, built)
    directory, archive, report, save, _ = built
    if change == "setup": (directory / report["exe"]["name"]).write_bytes(b"MZchanged")
    elif change == "plan": (directory / "windows-consumer-plan.json").write_text("{}")
    elif change == "archive": archive.write_bytes(archive.read_bytes() + b"changed")
    else: report["source"] = "c" * 40; save()
    with pytest.raises((ValueError, KeyError)):
        desktop.compose(**args)
    assert not args["output"].exists()


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
def test_windows_host_zip_alone_is_not_a_full_native_installation(tmp_path, target):
    args = make_inputs(tmp_path, target)
    with pytest.raises(ValueError, match="native host setup"):
        desktop.compose(**args)
    assert not args["output"].exists()
