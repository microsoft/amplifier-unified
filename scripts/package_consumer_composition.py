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


def release(application, runtime, output, *, application_url, runtime_url, manifest_url,
            runtime_input_sha256, sequence):
    """Bind reused runtime bytes to a new app without rebuilding that runtime."""
    from urllib.parse import urlsplit
    output = Path(output)
    composition.validate_artifact({"url": manifest_url, "sha256": "0" * 64, "size": 1})
    if type(sequence) is not int or sequence <= 0:
        raise ValueError("Select a positive release sequence")
    app = composition.validate_artifact({"url": application_url,
        **{k: v for k, v in file_receipt(application).items() if k != "path"}})
    platform = composition.validate_artifact({"url": runtime_url,
        **{k: v for k, v in file_receipt(runtime).items() if k != "path"}})
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest_path = output / Path(urlsplit(manifest_url).path).name
    value = composition.write_manifest(application, runtime, manifest_path,
                                       expected_runtime_inputs=runtime_input_sha256)
    recipe = composition.validate_recipe({"schemaVersion": 1, "kind": "amplifier-release",
        "version": value["version"], "revision": value["source"], "target": value["target"],
        "sequence": sequence, "application": app, "runtime": platform,
        "manifest": {"url": manifest_url,
            **{k: v for k, v in file_receipt(manifest_path).items() if k != "path"}}})
    path = output / f"amplifier-release-{value['version']}-{value['target']}.json"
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
