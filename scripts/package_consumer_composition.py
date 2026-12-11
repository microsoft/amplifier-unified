#!/usr/bin/env python3
"""Package one common application and reusable target runtimes; never publish.

The runtime command splits an already signed, fully verified native payload.
The manifest command selects an exact combination. Composition then creates the
ordinary complete payload for existing graph, signing and installer checks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from amplifier_web import consumer_composition as composition


def file_receipt(path):
    path = Path(path)
    with path.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"path": str(path), "sha256": checksum, "size": path.stat().st_size}


def native_installer(path, receipt_path, url, manifest, manifest_sha256):
    """Bind final complete installer bytes, not an executable path from its receipt.

    The original producer binds its native inventory and complete host. Native
    installation, signature and public-download qualification still belong to
    the publisher; compiling an installer does not establish any of them.
    """
    path, receipt_path = Path(path), Path(receipt_path)
    if composition.bundles._regular(receipt_path).st_size > 128 * 1024:
        raise ValueError("The native installer producer receipt is too large")
    receipt = json.loads(receipt_path.read_bytes(), object_pairs_hook=composition.bundles._object)
    platform = composition.native_platform(manifest["target"])
    if (not isinstance(receipt, dict) or type(receipt.get("schemaVersion")) is not int
            or receipt["schemaVersion"] != 1 or platform is None or receipt.get("kind") != platform[1]
            or receipt.get("target") != manifest["target"]
            or receipt.get("includesApplication") is not True
            or (receipt.get("compiled") is not True if manifest["target"].startswith("windows-")
                else receipt.get("installsNativeClient") is not True)
            or not composition._sha(receipt.get("sha256"))
            or not composition._sha(receipt.get("bootstrapSha256"))):
        raise ValueError("Use the final complete installer producer receipt")
    composition._identity(receipt.get("version"), receipt.get("source"))
    host, desktop = receipt.get("host"), receipt.get("desktop")
    if (not isinstance(host, dict)
            or set(host) != {"version", "source", "target", "sha256", "manifestSha256"}
            or any(host[key] != manifest[key] for key in ("version", "source", "target"))
            or host["manifestSha256"] != manifest_sha256 or not composition._sha(host["sha256"])):
        raise ValueError("The native installer contains a different selected host")
    if (not isinstance(desktop, dict)
            or set(desktop) != {"source", "version", "target", "manifestSha256", "entrypoint"}
                | ({"sha256", "depends"} if manifest["target"].startswith("linux-") else set())
            or desktop["target"] != manifest["target"] or desktop["entrypoint"] != platform[2]):
        raise ValueError("The native installer has no matching desktop selection")
    composition.bundles._regular(path)
    artifact = composition.validate_artifact({"url": url,
        **{key: value for key, value in file_receipt(path).items() if key != "path"}})
    if artifact["sha256"] != receipt["sha256"]:
        raise ValueError("The final native installer bytes changed")
    return {"product": platform[0], "version": desktop["version"],
            "source": desktop["source"], "manifestSha256": desktop["manifestSha256"],
            "packageKind": receipt["kind"], "installer": artifact}


def release(application, runtime, output, *, application_url, runtime_url, manifest_url,
            runtime_input_sha256, sequence, native_installer_path=None,
            native_installer_receipt=None, native_installer_url=None):
    """Bind reused runtime bytes to a new app without rebuilding that runtime."""
    from urllib.parse import urlsplit
    output = Path(output)
    composition.validate_artifact({"url": manifest_url, "sha256": "0" * 64, "size": 1})
    if type(sequence) is not int or sequence <= 0:
        raise ValueError("Select a positive release sequence")
    native_inputs = (native_installer_path, native_installer_receipt, native_installer_url)
    if any(value is not None for value in native_inputs) and any(value is None for value in native_inputs):
        raise ValueError("Select the final native installer, original producer receipt and immutable URL together")
    app = composition.validate_artifact({"url": application_url,
        **{k: v for k, v in file_receipt(application).items() if k != "path"}})
    platform = composition.validate_artifact({"url": runtime_url,
        **{k: v for k, v in file_receipt(runtime).items() if k != "path"}})
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest_path = output / Path(urlsplit(manifest_url).path).name
    value = composition.write_manifest(application, runtime, manifest_path,
                                       expected_runtime_inputs=runtime_input_sha256)
    manifest_artifact = {"url": manifest_url,
        **{k: v for k, v in file_receipt(manifest_path).items() if k != "path"}}
    native = ({"native": native_installer(*native_inputs, value, manifest_artifact["sha256"])}
              if native_installer_path is not None else {})
    recipe = composition.validate_recipe({"schemaVersion": 2, "kind": "amplifier-release",
        "version": value["version"], "revision": value["source"], "target": value["target"],
        "sequence": sequence, "application": app, "runtime": platform,
        "manifest": manifest_artifact, **native})
    path = output / composition.recipe_name(recipe)
    with path.open("x") as stream:
        stream.write(json.dumps(recipe, sort_keys=True, indent=2) + "\n")
    return {"status": "prepared", "recipe": file_receipt(path), "manifest": file_receipt(manifest_path),
            "version": value["version"], "revision": value["source"], "target": value["target"],
            "sequence": sequence, "runtimeRebuilt": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    app = commands.add_parser("application", help="Create the single common app archive from the original universal wheel")
    app.add_argument("--wheel", required=True, type=Path)
    app.add_argument("--version", required=True)
    app.add_argument("--revision", required=True)
    runtime = commands.add_parser("runtime", help="Split unchanged platform runtime bytes from a verified native host")
    runtime.add_argument("--host", required=True, type=Path)
    runtime.add_argument("--application", required=True, type=Path)
    runtime.add_argument("--manifest-sha256", required=True)
    runtime.add_argument("--target", required=True, choices=sorted(composition.bundles.TARGETS))
    manifest = commands.add_parser("manifest", help="Select the exact complete application/runtime inventory")
    manifest.add_argument("--application", required=True, type=Path)
    manifest.add_argument("--runtime", required=True, type=Path)
    manifest.add_argument("--runtime-input-sha256", required=True,
                          help="The independently selected runtime closure; unchanged inputs can reuse its archive")
    compose = commands.add_parser("compose", help="Stage the selected complete payload for ordinary qualification")
    for name in ("application", "runtime", "manifest", "recipe"):
        compose.add_argument("--" + name, required=True, type=Path)
    selected = commands.add_parser("release", help="Prepare a release recipe using an existing runtime")
    for name in ("application", "runtime"):
        selected.add_argument("--" + name, required=True, type=Path)
    for name in ("application-url", "runtime-url", "manifest-url", "runtime-input-sha256"):
        selected.add_argument("--" + name, required=True)
    selected.add_argument("--sequence", type=int, required=True)
    selected.add_argument("--native-installer", dest="native_installer_path", type=Path,
                          help="Final complete native installer from its platform producer")
    selected.add_argument("--native-installer-receipt", type=Path,
                          help="Original complete installer producer receipt; this is not installed qualification")
    selected.add_argument("--native-installer-url",
                          help="Immutable official release URL for these exact final installer bytes")
    for command in (app, runtime, manifest, compose, selected):
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.operation == "application":
        value = composition.package_application(args.wheel, args.output, version=args.version, revision=args.revision)
        result = {**file_receipt(args.output), "version": value["version"], "revision": value["revision"]}
    elif args.operation == "runtime":
        value = composition.package_runtime(args.host, args.application, args.output,
                                            expected_manifest_sha256=args.manifest_sha256, target=args.target)
        result = {**file_receipt(args.output), "target": args.target,
                  "inputSha256": value["composition"]["inputSha256"]}
    elif args.operation == "manifest":
        value = composition.write_manifest(args.application, args.runtime, args.output,
                                           expected_runtime_inputs=args.runtime_input_sha256)
        result = {**file_receipt(args.output), "target": value["target"],
                  "version": value["version"], "revision": value["source"]}
    elif args.operation == "release":
        values = vars(args).copy()
        values.pop("operation")
        result = release(**values)
    else:
        recipe = json.loads(args.recipe.read_bytes(), object_pairs_hook=composition.bundles._object)
        result = composition.compose(args.application, args.runtime, args.manifest, args.output, recipe=recipe)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
