"""The same sealed artifact feeds standalone updates and desktop composition."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import zipfile
import zlib

import pytest

from test_consumer_desktop_packaging import make_inputs, desktop

spec = importlib.util.spec_from_file_location(
    "consumer_archive", Path(__file__).resolve().parents[1] / "scripts/package_consumer_archive.py")
archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive)


def seal(tmp_path, args, output="release"):
    return archive.seal(tmp_path / "standalone-host", tmp_path / output,
                        expected_sha256=args["expected_host_sha256"], target=args["target"])


@pytest.mark.parametrize("target", ["linux-aarch64", "darwin-aarch64", "windows-x86_64"])
def test_sealed_release_manifest_and_checksums_match_normal_updater_names(tmp_path, target):
    args = make_inputs(tmp_path, target)
    result = seal(tmp_path, args)
    assert result['source'] == result['revision'] == 'b' * 40
    name = f"amplifier-unified-0.134.0-{target}"
    assert Path(result["archive"]).name == name + ".zip"
    assert Path(result["manifest"]).name == name + ".manifest.json"
    assert Path(result["manifest"]).read_bytes() == (tmp_path / "standalone-host/bundle.json").read_bytes()
    for line in (tmp_path / "release/SHA256SUMS").read_text().splitlines():
        digest, filename = line.split("  ")
        assert hashlib.sha256((tmp_path / "release" / filename).read_bytes()).hexdigest() == digest
    assert sorted(p.name for p in (tmp_path / "release").iterdir()) == ["SHA256SUMS", name + ".manifest.json", name + ".zip"]
    with zipfile.ZipFile(result["archive"]) as package:
        assert package.testzip() is None


def test_one_canonical_archive_is_reused_by_desktop_byte_for_byte(tmp_path):
    args = make_inputs(tmp_path)
    result = seal(tmp_path, args)
    args.update(host_archive=Path(result["archive"]), expected_archive_sha256=result["sha256"])
    composed = desktop.compose(**args)
    assert (args["output"] / composed["host"]["path"]).read_bytes() == Path(result["archive"]).read_bytes()


def test_archive_does_not_change_with_input_timestamps(tmp_path):
    args = make_inputs(tmp_path)
    first = seal(tmp_path, args)
    for path in (tmp_path / "standalone-host").rglob("*"):
        if path.is_file():
            os.utime(path, (900000000, 900000000))
    second = seal(tmp_path, args, "second")
    assert first["sha256"] == second["sha256"]


def test_streamed_members_use_fast_compression_without_changing_payload(tmp_path):
    args = make_inputs(tmp_path)
    host = tmp_path / 'standalone-host'
    raw = b'public synthetic application source\n' * 8192
    (host / 'app/host.txt').write_bytes(raw)
    manifest = json.loads((host / 'bundle.json').read_bytes())
    for row in manifest['files']:
        if row['path'] == 'app/host.txt':
            row.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    (host / 'bundle.json').write_text(json.dumps(manifest))
    args['expected_host_sha256'] = hashlib.sha256((host / 'bundle.json').read_bytes()).hexdigest()
    result = seal(tmp_path, args)

    def compressed_size(level):
        compressor = zlib.compressobj(level, zlib.DEFLATED, -15)
        return len(compressor.compress(raw) + compressor.flush())

    with zipfile.ZipFile(result['archive']) as package:
        assert package.read('app/host.txt') == raw
        assert package.getinfo('app/host.txt').compress_size == compressed_size(1)
        assert compressed_size(1) != compressed_size(6)
        assert json.loads(package.read('bundle.json')) == manifest


def test_changed_source_bytes_during_archive_are_refused_and_stage_removed(tmp_path, monkeypatch):
    args = make_inputs(tmp_path)
    original = zipfile.ZipFile.open
    def changed(package, name, mode="r", *a, **kw):
        if mode == "w" and name.filename == "app/host.txt":
            (tmp_path / "standalone-host/app/host.txt").write_bytes(b"changed during archive")
        return original(package, name, mode, *a, **kw)
    monkeypatch.setattr(zipfile.ZipFile, "open", changed)
    with pytest.raises(ValueError):
        seal(tmp_path, args)
    assert not (tmp_path / "release").exists()
    assert not list(tmp_path.glob(".consumer-archive-*"))


def test_existing_release_output_is_preserved(tmp_path):
    args = make_inputs(tmp_path)
    result = seal(tmp_path, args)
    before = Path(result["archive"]).read_bytes()
    with pytest.raises(ValueError, match="new directory"):
        seal(tmp_path, args)
    assert Path(result["archive"]).read_bytes() == before


def test_seal_composed_matches_compose_plus_seal_byte_for_byte(tmp_path):
    from amplifier_web import consumer_composition as composition
    from scripts import package_consumer_composition as producer
    from test_consumer_composition import application, asset, complete_host

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    app_zip, app_desc = application(app_dir, version="1.2.0", revision="b" * 40)
    target = "windows-x86_64"
    host, _ = complete_host(app_dir, app_zip, app_desc, target)
    runtime_zip = tmp_path / f"runtime-{target}.zip"
    composition.package_runtime(
        host, app_zip, runtime_zip,
        expected_manifest_sha256=hashlib.sha256((host / "bundle.json").read_bytes()).hexdigest(),
        target=target,
    )
    _, rt_desc = composition._read_runtime_manifest(runtime_zip)
    rec_dir = tmp_path / "recipe"
    composed = producer.release(
        app_zip, runtime_zip, rec_dir,
        application_url=asset(app_zip)["url"],
        runtime_url=asset(runtime_zip)["url"],
        manifest_url=composition.RELEASE_URL + f"v1.2.0/amplifier-unified-1.2.0-{target}.manifest.json",
        runtime_input_sha256=rt_desc["composition"]["inputSha256"],
        sequence=7,
    )
    recipe = json.loads(Path(composed["recipe"]["path"]).read_bytes())
    manifest_path = Path(composed["manifest"]["path"])

    # Classic compose() -> seal()
    staged_host = tmp_path / "composed-host"
    composition.compose(app_zip, runtime_zip, manifest_path, staged_host, recipe=recipe)
    classic = archive.seal(staged_host, tmp_path / "classic", expected_sha256=recipe["manifest"]["sha256"], target=target)

    # Fast direct seal_composed()
    direct = archive.seal_composed(app_zip, runtime_zip, manifest_path, tmp_path / "direct", recipe=recipe)

    assert direct["sha256"] == classic["sha256"]
    assert direct["manifestSha256"] == classic["manifestSha256"]
    assert Path(direct["archive"]).read_bytes() == Path(classic["archive"]).read_bytes()
    assert Path(direct["manifest"]).read_bytes() == Path(classic["manifest"]).read_bytes()
    assert (tmp_path / "direct/SHA256SUMS").read_text() == (tmp_path / "classic/SHA256SUMS").read_text()
    assert not list(tmp_path.glob(".consumer-archive-*"))

    # Tampered manifest must be refused cleanly.
    bad_manifest = tmp_path / "bad.manifest.json"
    bad_manifest.write_bytes(manifest_path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        archive.seal_composed(app_zip, runtime_zip, bad_manifest, tmp_path / "tampered", recipe=recipe)
    assert not (tmp_path / "tampered").exists()
