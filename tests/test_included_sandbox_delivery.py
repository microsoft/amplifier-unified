"""Included engine capture and immutable runtime reuse, without running an engine."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import zipfile

import pytest

from amplifier_web import consumer_bundles as bundles
from amplifier_web import consumer_composition as composition
from test_consumer_composition import application, asset, complete_host, selected

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import build_sandbox_engines as engines
import package_consumer_host as producer


POSIX_TARGETS = ("linux-aarch64", "linux-x86_64", "darwin-aarch64", "darwin-x86_64")
WINDOWS_TARGETS = ("windows-aarch64", "windows-x86_64")
posix_modes = pytest.mark.skipif(os.name == "nt", reason="POSIX engine capture requires executable file modes")


def included_application(tmp_path, *, version="1.0.0", revision="a" * 40, selection=None):
    """Reuse the common wheel fixture, adding only its shipped source selection."""
    selection = engines.SELECTION.read_bytes() if selection is None else selection
    _, original = application(tmp_path, version=version, revision=revision)
    wheel = tmp_path / original["wheel"]["filename"]
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr(composition.SANDBOX_SELECTION, selection)
    archive = tmp_path / f"included-application-{version}.zip"
    descriptor = composition.package_application(wheel, archive, version=version, revision=revision)
    return wheel, archive, descriptor


def engine_input(tmp_path, target):
    """Synthetic files use the real producer's inventory and selected source shape."""
    selection = json.loads(engines.SELECTION.read_bytes())
    prefix = tmp_path / "engine-prefix"
    architecture = target.split("-")[1]
    files = {
        "bin/qemu-system-" + architecture: (b"synthetic system engine", 0o755),
        "bin/qemu-img": (b"synthetic image engine", 0o755),
        "bin/xorriso": (b"synthetic ISO engine", 0o755),
        "lib/private-library": (b"synthetic private dependency", 0o644),
        "share/licenses/qemu/COPYING": (b"synthetic license fixture", 0o644),
    }
    files.update({"share/qemu/" + name: (b"synthetic firmware", 0o644)
                  for name in selection["firmware"][architecture]})
    for name, (body, mode) in files.items():
        path = prefix / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        path.chmod(mode)
    proof = {
        "schemaVersion": 1, "status": "built", "target": target,
        "selectionSha256": engines.digest(engines.SELECTION),
        "producerSha256": engines.digest(engines.__file__),
        "sources": [
            {key: row[key] for key in ("name", "version", "url")}
            | {"archiveSha256": row["sha256"], "sourceTreeSha256": "a" * 64}
            for row in selection["sources"] if target.split("-")[0] in row["platforms"]
        ],
        "inventory": engines.inventory(prefix),
    }
    receipt = tmp_path / "engine-build.json"
    receipt.write_bytes(engines.json_bytes(proof))
    return prefix, receipt, proof


def record_capture(host, manifest, binding):
    manifest["build_inputs"]["sandbox_engines"] = binding
    paths = [host / composition.SANDBOX_RECEIPT]
    paths.extend(path for path in (host / composition.SANDBOX_PREFIX).rglob("*") if path.is_file())
    for path in paths:
        if path.exists():
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            manifest["files"].append(composition._facts(path.relative_to(host).as_posix(), path.read_bytes(), mode))
    manifest["files"].sort(key=lambda row: row["path"])
    (host / bundles.MANIFEST).write_bytes(composition._json(manifest))


def included_host(tmp_path, target):
    wheel, app, descriptor = included_application(tmp_path)
    host, manifest = complete_host(tmp_path, app, descriptor, target)
    prefix, receipt = None, None
    if target in POSIX_TARGETS:
        prefix, receipt, _ = engine_input(tmp_path, target)
    binding = producer.capture_sandbox_engines(wheel, prefix, receipt, host, target)
    record_capture(host, manifest, binding)
    return app, descriptor, host, manifest, prefix, receipt


def split_runtime(tmp_path, app, host, target):
    runtime = tmp_path / "runtime.zip"
    descriptor = composition.package_runtime(host, app, runtime,
        expected_manifest_sha256=bundles.manifest_digest(host), target=target)
    return runtime, descriptor


@posix_modes
@pytest.mark.parametrize("target", POSIX_TARGETS)
def test_capture_and_composed_readback_keep_original_engines_and_build_receipt(tmp_path, target):
    app, descriptor, host, manifest, prefix, receipt = included_host(tmp_path, target)
    original_receipt = receipt.read_bytes()
    original_files = engines.inventory(prefix)
    selected_hash = descriptor["contract"]["sandboxEnginesSelectionSha256"]
    binding = composition.sandbox_engines(manifest, selected_hash)
    assert binding["selectionSha256"] == engines.digest(engines.SELECTION)
    assert (host / composition.SANDBOX_RECEIPT).read_bytes() == original_receipt
    assert engines.inventory(host / composition.SANDBOX_PREFIX) == original_files

    runtime, split = split_runtime(tmp_path, app, host, target)
    final_manifest = tmp_path / "composed.manifest.json"
    composition.write_manifest(app, runtime, final_manifest,
                               expected_runtime_inputs=split["composition"]["inputSha256"])
    recipe = {"schemaVersion": 1, "kind": "amplifier-release", "version": "1.0.0", "revision": "a" * 40,
              "target": target, "sequence": 1, "application": asset(app), "runtime": asset(runtime),
              "manifest": asset(final_manifest)}
    result = composition.compose(app, runtime, final_manifest, tmp_path / "composed", recipe=recipe)
    installed = Path(result["directory"])
    checked = bundles.validate_bundle(installed, expected_sha256=recipe["manifest"]["sha256"], target=target)
    assert composition.sandbox_engines(checked, selected_hash) == binding
    assert engines.inventory(installed / composition.SANDBOX_PREFIX) == original_files
    assert (installed / composition.SANDBOX_RECEIPT).read_bytes() == original_receipt
    assert engines.inventory(prefix) == original_files and receipt.read_bytes() == original_receipt


@posix_modes
@pytest.mark.parametrize("change", ("target", "selection", "source-name", "source-version", "source-digest",
                                   "missing-source", "status", "producer"))
def test_capture_refuses_proof_that_does_not_bind_selected_original(tmp_path, change):
    wheel, _, _ = included_application(tmp_path)
    prefix, receipt, proof = engine_input(tmp_path, "linux-aarch64")
    if change == "target":
        proof["target"] = "darwin-aarch64"
    elif change == "selection":
        proof["selectionSha256"] = "c" * 64
    elif change.startswith("source-"):
        field = {"source-name": "name", "source-version": "version", "source-digest": "archiveSha256"}[change]
        proof["sources"][0][field] = "c" * 64
    elif change == "missing-source":
        proof["sources"].pop()
    elif change == "status":
        proof["status"] = "failed"
    else:
        proof["producerSha256"] = "not-a-digest"
    receipt.write_bytes(engines.json_bytes(proof))
    payload = tmp_path / "payload"
    with pytest.raises(ValueError, match="build differs"):
        producer.capture_sandbox_engines(wheel, prefix, receipt, payload, "linux-aarch64")
    assert not payload.exists()


@posix_modes
@pytest.mark.parametrize("change", ("content", "missing", "extra", "executable", "symlink"))
def test_capture_refuses_changed_or_unrecorded_engine_files(tmp_path, change):
    wheel, _, _ = included_application(tmp_path)
    prefix, receipt, _ = engine_input(tmp_path, "linux-aarch64")
    image = prefix / "bin/qemu-img"
    if change == "content":
        image.write_bytes(b"different binary")
    elif change == "missing":
        image.unlink()
    elif change == "extra":
        (prefix / "unrecorded").write_bytes(b"not built by the recorded producer")
    elif change == "executable":
        image.chmod(0o644)
    else:
        image.unlink()
        image.symlink_to("xorriso")
    payload = tmp_path / "payload"
    with pytest.raises(ValueError, match="build differs|links are not portable"):
        producer.capture_sandbox_engines(wheel, prefix, receipt, payload, "linux-aarch64")
    assert not payload.exists()


@pytest.mark.parametrize("target", sorted(bundles.TARGETS))
def test_new_engine_contract_refuses_legacy_runtime_without_changing_it(tmp_path, target):
    _, runtime, _, _, _, _ = selected(tmp_path, target=target)
    original_bytes = runtime.read_bytes()
    _, legacy = composition._read_runtime_manifest(runtime)
    _, _, current = included_application(tmp_path, version="1.0.1", revision="b" * 40)
    with pytest.raises(ValueError, match="different runtime"):
        composition.composed_manifest(current, legacy)
    assert runtime.read_bytes() == original_bytes
    assert "sandboxEnginesSelectionSha256" not in legacy["composition"]["applicationContract"]


@pytest.mark.parametrize("target", [pytest.param(target, marks=posix_modes) if target in POSIX_TARGETS else target
                                    for target in sorted(bundles.TARGETS)])
def test_same_selection_reuses_runtime_for_new_app_but_changed_selection_refuses(tmp_path, target):
    app, _, host, _, _, _ = included_host(tmp_path, target)
    runtime, split = split_runtime(tmp_path, app, host, target)
    original_bytes = runtime.read_bytes()
    _, _, next_app = included_application(tmp_path, version="1.0.1", revision="b" * 40)
    value = composition.composed_manifest(next_app, split)
    assert value["version"] == "1.0.1" and value["source"] == "b" * 40
    assert value["build_inputs"]["sandbox_engines"] == split["build_inputs"]["sandbox_engines"]
    assert value["composition"]["runtimeInputSha256"] == split["composition"]["inputSha256"]
    changed = json.loads(engines.SELECTION.read_bytes())
    changed["sources"][0]["sha256"] = "c" * 64
    _, _, changed_app = included_application(tmp_path, version="1.0.2", revision="c" * 40,
                                             selection=engines.json_bytes(changed))
    with pytest.raises(ValueError, match="different runtime"):
        composition.composed_manifest(changed_app, split)
    assert runtime.read_bytes() == original_bytes


@pytest.mark.parametrize("target", WINDOWS_TARGETS)
def test_windows_records_native_capability_and_refuses_any_posix_engine_capture(tmp_path, target):
    app, descriptor, host, manifest, _, _ = included_host(tmp_path, target)
    expected = {"selectionSha256": descriptor["contract"]["sandboxEnginesSelectionSha256"], "path": None}
    assert composition.sandbox_engines(manifest, expected["selectionSha256"]) == expected
    assert not (host / composition.SANDBOX_PREFIX).exists()
    assert not (host / composition.SANDBOX_RECEIPT).exists()
    runtime, split = split_runtime(tmp_path, app, host, target)
    assert split["build_inputs"]["sandbox_engines"] == expected
    with zipfile.ZipFile(runtime) as package:
        assert not any(name.startswith(composition.SANDBOX_PREFIX + "/")
                       or name == composition.SANDBOX_RECEIPT for name in package.namelist())
    wheel = tmp_path / descriptor["wheel"]["filename"]
    for prefix, receipt in ((tmp_path / "unused", None), (None, tmp_path / "unused.json")):
        with pytest.raises(ValueError, match="native Sandbox capability"):
            producer.capture_sandbox_engines(wheel, prefix, receipt, tmp_path / "refused", target)
    assert not (tmp_path / "refused").exists()
    for name in (composition.SANDBOX_PREFIX + "/bin/qemu-img", composition.SANDBOX_RECEIPT):
        extra = copy.deepcopy(manifest)
        extra["files"].append(composition._facts(name, b"unexpected POSIX engine"))
        with pytest.raises(ValueError, match="native Sandbox capability"):
            composition.sandbox_engines(extra, expected["selectionSha256"])


@posix_modes
@pytest.mark.parametrize("missing", ("system", "qemu-img", "xorriso", "firmware", "receipt"))
def test_runtime_cannot_advertise_engine_selection_with_incomplete_payload(tmp_path, missing):
    app, _, host, manifest, _, _ = included_host(tmp_path, "linux-aarch64")
    if missing == "receipt":
        removed = {composition.SANDBOX_RECEIPT}
    elif missing == "firmware":
        removed = {row["path"] for row in manifest["files"]
                   if row["path"].startswith(composition.SANDBOX_PREFIX + "/share/qemu/")}
    else:
        name = "qemu-system-aarch64" if missing == "system" else missing
        removed = {composition.SANDBOX_PREFIX + "/bin/" + name}
    manifest["files"] = [row for row in manifest["files"] if row["path"] not in removed]
    for name in removed:
        (host / name).unlink()
    (host / bundles.MANIFEST).write_bytes(composition._json(manifest))
    with pytest.raises(ValueError, match="Sandbox"):
        split_runtime(tmp_path, app, host, "linux-aarch64")
    assert not (tmp_path / "runtime.zip").exists()


@posix_modes
def test_later_signing_changes_final_engine_bytes_without_rewriting_original_build_receipt(tmp_path):
    app, _, host, manifest, prefix, receipt = included_host(tmp_path, "darwin-aarch64")
    original_receipt = receipt.read_bytes()
    original_engine = (prefix / "bin/qemu-img").read_bytes()
    name = composition.SANDBOX_PREFIX + "/bin/qemu-img"
    signed = original_engine + b" synthetic later signing envelope"
    (host / name).write_bytes(signed)
    manifest["files"] = [composition._facts(name, signed, 0o755) if row["path"] == name else row
                         for row in manifest["files"]]
    manifest["build_inputs"]["signing"]["files"].append({"path": name, "sha256": hashlib.sha256(signed).hexdigest()})
    (host / bundles.MANIFEST).write_bytes(composition._json(manifest))
    runtime, _ = split_runtime(tmp_path, app, host, "darwin-aarch64")
    composition.verify_runtime(host, app, runtime,
        expected_manifest_sha256=bundles.manifest_digest(host), target="darwin-aarch64")
    with zipfile.ZipFile(runtime) as package:
        assert package.read(name) == signed
        assert package.read(composition.SANDBOX_RECEIPT) == original_receipt
    assert (prefix / "bin/qemu-img").read_bytes() == original_engine
    assert receipt.read_bytes() == original_receipt


def test_original_app_without_engine_selection_stays_readable_and_cannot_capture_unselected_files(tmp_path):
    app, descriptor = application(tmp_path)
    with composition._application_archive(app)[0]:
        pass
    wheel = tmp_path / descriptor["wheel"]["filename"]
    payload = tmp_path / "payload"
    assert producer.capture_sandbox_engines(wheel, None, None, payload, "linux-aarch64") is None
    with pytest.raises(ValueError, match="does not select Sandbox engines"):
        producer.capture_sandbox_engines(wheel, tmp_path / "unused", None, payload, "linux-aarch64")
    assert not payload.exists()
