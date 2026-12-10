import importlib.util
import hashlib
import json
from pathlib import Path

import pytest

from amplifier_web import consumer_composition as composition
from test_consumer_composition import selected, asset

spec = importlib.util.spec_from_file_location("composition_producer", Path(__file__).parents[1] / "scripts/package_consumer_composition.py")
producer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(producer)


def test_release_recipe_reuses_original_bytes_and_composes(tmp_path):
    app, runtime, _, old, _, _ = selected(tmp_path)
    original_app, original_runtime = app.read_bytes(), runtime.read_bytes()
    _, runtime_descriptor = composition._read_runtime_manifest(runtime)
    output = tmp_path / "release"
    url = composition.RELEASE_URL + "v1.0.0/combined.json"
    result = producer.release(app, runtime, output, application_url=asset(app)["url"],
        runtime_url=asset(runtime)["url"], manifest_url=url,
        runtime_input_sha256=runtime_descriptor["composition"]["inputSha256"], sequence=7)
    recipe = json.loads(Path(result["recipe"]["path"]).read_bytes())
    assert result["runtimeRebuilt"] is False
    assert app.read_bytes() == original_app and runtime.read_bytes() == original_runtime
    assert recipe["schemaVersion"] == 2 and "native" not in recipe
    assert recipe["sequence"] == 7
    assert Path(result["recipe"]["path"]).name == "amplifier-release-1.0.0-linux-x86_64-7.json"
    composed = composition.compose(app, runtime, Path(result["manifest"]["path"]), tmp_path / "consumer", recipe=recipe)
    assert composed["source"] == old["revision"]
    with pytest.raises(FileExistsError):
        producer.release(app, runtime, output, application_url=asset(app)["url"],
            runtime_url=asset(runtime)["url"], manifest_url=url,
            runtime_input_sha256=runtime_descriptor["composition"]["inputSha256"], sequence=8)


def native_inputs(tmp_path, manifest):
    executable = tmp_path / "AmplifierSetup-1.0.0-windows-x86_64.exe"
    executable.write_bytes(b"MZ final installer fixture")
    host = json.loads(manifest.read_bytes())
    receipt = {"schemaVersion": 1, "kind": "windows-inno-complete-installer",
        "target": host["target"], "version": "1.0.0", "source": "b" * 40,
        "bootstrapSha256": "c" * 64, "compiled": True, "signed": False,
        "nativeInstallQualified": False, "includesApplication": True,
        # The old build-machine path is evidence, never a local read location.
        "file": "Z:\\producer\\AmplifierSetup-1.0.0-windows-x86_64.exe",
        "sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        "host": {key: host[key] for key in ("version", "source", "target")},
        "desktop": {"source": "d" * 40, "version": "0.4.0-preview.1", "target": host["target"],
                    "manifestSha256": "e" * 64, "entrypoint": "Amplifier.exe"}}
    receipt["host"].update(sha256="f" * 64, manifestSha256=hashlib.sha256(manifest.read_bytes()).hexdigest())
    receipt_path = tmp_path / "inno-producer.json"
    receipt_path.write_text(json.dumps(receipt))
    return executable, receipt_path, receipt


def release_windows(tmp_path, app, runtime, *, sequence=7, **native):
    _, descriptor = composition._read_runtime_manifest(runtime)
    return producer.release(app, runtime, tmp_path, application_url=asset(app)["url"],
        runtime_url=asset(runtime)["url"], manifest_url=composition.RELEASE_URL + "v1.0.0/composed.manifest.json",
        runtime_input_sha256=descriptor["composition"]["inputSha256"], sequence=sequence, **native)


def test_final_native_installer_binds_exact_complete_host_without_rebuilding(tmp_path):
    app, runtime, manifest, _, _, _ = selected(tmp_path, target="windows-x86_64")
    executable, receipt_path, original = native_inputs(tmp_path, manifest)
    before = {path: path.read_bytes() for path in (app, runtime, executable, receipt_path)}
    result = release_windows(tmp_path / "release", app, runtime,
        native_installer_path=executable, native_installer_receipt=receipt_path,
        native_installer_url=asset(executable)["url"])
    recipe = json.loads(Path(result["recipe"]["path"]).read_bytes())
    assert recipe["schemaVersion"] == 2
    assert recipe["native"] == {"product": "amplifier-client-windows", "version": "0.4.0-preview.1",
        "source": "d" * 40, "manifestSha256": "e" * 64,
        "packageKind": "windows-inno-complete-installer", "installer": asset(executable)}
    assert recipe["manifest"]["sha256"] == original["host"]["manifestSha256"]
    assert result["runtimeRebuilt"] is False
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert not any(name in recipe["native"] for name in ("signed", "nativeInstallQualified", "file"))
    composed = composition.compose(app, runtime, Path(result["manifest"]["path"]), tmp_path / "installed", recipe=recipe)
    assert composed["manifest_sha256"] == recipe["manifest"]["sha256"]


def test_new_native_sequence_has_a_new_recipe_and_keeps_host_artifacts(tmp_path):
    app, runtime, manifest, _, _, _ = selected(tmp_path, target="windows-x86_64")
    executable, receipt_path, receipt = native_inputs(tmp_path, manifest)
    inputs = {"native_installer_path": executable, "native_installer_receipt": receipt_path,
              "native_installer_url": asset(executable)["url"]}
    first = release_windows(tmp_path / "first", app, runtime, **inputs)
    first_path = Path(first["recipe"]["path"])
    first_bytes = first_path.read_bytes()
    recipe = json.loads(first_bytes)
    receipt["desktop"].update(version="0.4.1", source="e" * 40, manifestSha256="d" * 64)
    executable.write_bytes(b"MZ final next native installer fixture")
    receipt["sha256"] = hashlib.sha256(executable.read_bytes()).hexdigest()
    receipt_path.write_text(json.dumps(receipt))
    # A new final installer also has a new immutable asset location.
    inputs["native_installer_url"] = composition.RELEASE_URL + "v1.0.0/AmplifierSetup-native-0.4.1.exe"
    second = release_windows(tmp_path / "second", app, runtime, sequence=8, **inputs)
    second_path = Path(second["recipe"]["path"])
    updated = json.loads(second_path.read_bytes())
    assert first_path.name != second_path.name
    assert first_path.read_bytes() == first_bytes
    assert all(updated[key] == recipe[key] for key in ("application", "runtime", "manifest", "version", "revision", "target"))
    assert updated["native"]["source"] != recipe["native"]["source"]


@pytest.mark.parametrize("damage", ["host-source", "host-manifest", "host-target", "desktop-target",
    "desktop-entry", "not-complete", "not-compiled", "bytes", "url"])
def test_native_recipe_refuses_unbound_installer_without_a_recipe(tmp_path, damage):
    app, runtime, manifest, _, _, _ = selected(tmp_path, target="windows-x86_64")
    executable, receipt_path, receipt = native_inputs(tmp_path, manifest)
    url = asset(executable)["url"]
    if damage == "host-source":
        receipt["host"]["source"] = "b" * 40
    elif damage == "host-manifest":
        receipt["host"]["manifestSha256"] = "a" * 64
    elif damage == "host-target":
        receipt["host"]["target"] = "windows-aarch64"
    elif damage == "desktop-target":
        receipt["desktop"]["target"] = "windows-aarch64"
    elif damage == "desktop-entry":
        receipt["desktop"]["entrypoint"] = "elsewhere.exe"
    elif damage == "not-complete":
        receipt["kind"] = "windows-inno-online-bootstrap"
    elif damage == "not-compiled":
        receipt["compiled"] = False
    elif damage == "bytes":
        executable.write_bytes(b"MZ different final bytes")
    else:
        url = "https://example.com/installer.exe"
    receipt_path.write_text(json.dumps(receipt))
    output = tmp_path / "release"
    with pytest.raises(ValueError):
        release_windows(output, app, runtime, native_installer_path=executable,
            native_installer_receipt=receipt_path, native_installer_url=url)
    assert not list(output.glob("amplifier-release-*.json"))


@pytest.mark.parametrize("missing", ["native_installer_path", "native_installer_receipt", "native_installer_url"])
def test_native_binding_requires_all_three_explicit_inputs(tmp_path, missing):
    app, runtime, manifest, _, _, _ = selected(tmp_path, target="windows-x86_64")
    executable, receipt_path, _ = native_inputs(tmp_path, manifest)
    inputs = {"native_installer_path": executable, "native_installer_receipt": receipt_path,
              "native_installer_url": asset(executable)["url"]}
    del inputs[missing]
    output = tmp_path / "release"
    with pytest.raises(ValueError, match="together"):
        release_windows(output, app, runtime, **inputs)
    assert not output.exists()
