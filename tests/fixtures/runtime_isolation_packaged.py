"""Finite native content/runtime checks in an already qualified disposable payload.

Run with that payload's real Python -B -I and environment. The DTU owner supplies
and cleans the home/payload. No pytest, resolver installs, live inference or fake
installation receipts. The output distinguishes these checks from a real chat.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys


def require(value, message):
    if not value:
        raise AssertionError(message)


def refuse(function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except (ValueError, RuntimeError):
        return
    raise AssertionError("Expected refusal did not occur")


async def check(home, payload, checksum):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.modules import ModuleActivator, dependency_installation_policy
    from amplifier_foundation.sources.policy import (
        SOURCE_RESOLUTION_POLICY_VERSION, SourceResolutionDenied, source_resolution_policy,
    )
    from amplifier_web.consumer_runtime import qualify_content, content_bindings, load_runtime
    from amplifier_web.consumer_updates import running_runtime
    from amplifier_web.execution_suspension import packaged_binding, verify_packaged_runtime
    from amplifier_web.host.config import HostConfig
    from amplifier_web.runtime import RuntimeManager

    require(SOURCE_RESOLUTION_POLICY_VERSION == 2, "Real Foundation policy v2 is required")
    require(Path(sys.prefix).resolve() == payload / "python", "Not the packaged interpreter")
    runtime = running_runtime(home)
    require(runtime.folder == payload and runtime.sha256 == checksum, "Wrong serving payload")
    # Read the actual installed provider, not a fixture module or claimed version.
    provider = importlib.import_module("amplifier_module_provider_openai")
    provider_path = Path(provider.__file__).resolve()
    require(provider_path.is_relative_to(payload / "python"), "Provider imported outside packaged base")
    distribution = importlib.metadata.distribution("amplifier-module-provider-openai")
    package = next(package for source in runtime.sources for package in source["packages"]
                   if package["name"] == "amplifier-module-provider-openai")
    require(distribution.version == package["version"], "Provider package differs from captured base")
    before = {name: hashlib.sha256((payload / name).read_bytes()).hexdigest()
              for name in ("bundle.json", "runtime/sources.json")}

    # Six external includes: four base-covered and two custom local content roots.
    # Five YAML documents in the primary private-style tree, no private input.
    work = next(source for source in runtime.sources if "amplifier-bundle-work@" in source["uri"])
    work_uri = work["uri"] + "#subdirectory=bundle.md"
    fixture = home / "runtime-isolation-inputs"
    fixture.mkdir()
    root = fixture / "extension"
    root.mkdir()
    (root / "context").mkdir()
    (root / "context/guide.md").write_text("Synthetic isolated support context.\n")
    external = []
    for index in range(2):
        other = fixture / f"external-{index}"
        other.mkdir()
        (other / "bundle.yaml").write_text(f"bundle: {{name: external-{index}, version: 1.0.0}}\n")
        external.append(str(other))
    (root / "bundle.yaml").write_text(
        "bundle: {name: fixture-extension, version: 1.0.0}\nincludes:\n" +
        "".join(f"  - bundle: fixture-extension:part-{index}.yaml\n" for index in range(4)))
    for index in range(4):
        body = f"bundle: {{name: part-{index}, version: 1.0.0}}\nincludes:\n  - bundle: {work_uri}\n"
        if index < 2:
            body += f"  - bundle: {external[index]}\n"
            body += ("tools:\n  - module: tool-filesystem\n    config:\n"
                     f"      fixture_option_{index}: true\n")
        if index == 3:
            body += "context:\n  include:\n    - fixture-extension:context/guide.md\n"
        (root / f"part-{index}.yaml").write_text(body)
    config = HostConfig(home, fixture, {"bundle": {"app": [str(root)]}}, home / "foundation")
    path_before = sys.path[:]
    selected = await qualify_content(runtime, config, "work", "content-native")
    require(len(selected.content) == 3, "Transitive custom roots not captured")
    require(selected.python == runtime.python and selected.sha256 == runtime.sha256,
            "Content changed executable selection")
    require(path_before == sys.path, "Content capture changed imports")
    manager = RuntimeManager()
    manager.home = home
    require(manager._command(None, home=home, packaged=selected)[0] == str(runtime.python),
            "Worker command did not select current base")
    with dependency_installation_policy(False), source_resolution_policy(selected.admit):
        registry = BundleRegistry(home=fixture / "registry", strict=True,
                                  persist=False, read_persisted=False)
        loaded = await registry.load(str(root))
        filesystem = next(row for row in loaded.to_mount_plan()["tools"] if row["module"] == "tool-filesystem")
        require(filesystem["config"]["fixture_option_0"] and filesystem["config"]["fixture_option_1"],
                "Configuration-only overrides were lost")
        require(selected.covers(filesystem["source"], base_path=fixture),
                "Merged standard module is not base-covered")
        prepared = await loaded.prepare(install_deps=False, strict=True, cache_dir=fixture / "absent-cache")
        module_path = prepared.resolver.resolve("tool-filesystem", filesystem["source"]).resolve()
        require(module_path.is_relative_to(payload), "Module activated outside base")

        async def lazy_child():
            try:
                await ModuleActivator(cache_dir=fixture / "absent-cache", install_deps=False,
                                      strict=True).activate("tool-filesystem", str(root))
            except SourceResolutionDenied:
                return
            raise AssertionError("Custom content activated as an executable")
        await asyncio.create_task(lazy_child())
    # Preparation can add only verified base source paths, never content roots.
    require(not any(Path(row["root"]) == Path(path) for row in selected.content for path in sys.path if path),
            "Content snapshot became an import overlay")
    binding = packaged_binding(home, selected)
    resumed = verify_packaged_runtime(home, binding, identity="content-native")
    require(resumed.content == selected.content, "Continuation did not retain its exact content")
    refuse(verify_packaged_runtime, home, binding, identity="different-chat")
    refuse(content_bindings, list(selected.content), home=home, identity="different-chat")
    captured = Path(next(row for row in selected.content if row["origin"] == str(root))["root"])
    # Original edits are separate from an exact paused binding.
    (root / "context/guide.md").write_text("New authored local text.\n")
    require(selected.admit(str(root / "context/guide.md"), base_path=fixture).active_path.read_text()
            == "Synthetic isolated support context.\n", "Original edit altered retained content")
    verify_packaged_runtime(home, binding, identity="content-native")
    # A changed selected copy is never blessed by an older verification cache.
    (captured / "context/guide.md").write_text("Changed selected content.\n")
    refuse(verify_packaged_runtime, home, binding, identity="content-native")
    try:
        selected.admit(str(root / "context/guide.md"), base_path=fixture)
    except SourceResolutionDenied:
        pass
    else:
        raise AssertionError("Content tampering reused a prior admission")
    # Full base verification, including every packaged file, after all operations.
    checked = load_runtime(payload, expected_sha256=checksum)
    require(checked.sha256 == runtime.sha256, "Base payload changed")
    require(all(hashlib.sha256((payload / name).read_bytes()).hexdigest() == digest
                for name, digest in before.items()), "Base receipts changed")
    return {"passed": True, "foundationPolicy": SOURCE_RESOLUTION_POLICY_VERSION,
            "baseManifestSha256": checksum, "provider": {"distribution": package["name"],
                "version": distribution.version, "insidePayload": True,
                "moduleSha256": hashlib.sha256(provider_path.read_bytes()).hexdigest()},
            "transitiveContentRoots": len(selected.content), "currentBaseSelected": True,
            "configOnlyOverrides": True, "lazyChildExecutableRefused": True,
            "exactContinuation": True, "foreignOwnerRefused": True,
            "contentTamperRefused": True, "basePayloadUnchanged": True,
            "liveInference": False, "nativeMacAcceptance": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    home, payload = args.home.resolve(strict=True), args.payload.resolve(strict=True)
    os.environ["AMPLIFIER_WEB_HOME"] = str(home)
    result = {"passed": False}
    try:
        result = asyncio.run(check(home, payload, args.manifest_sha256))
    except BaseException as error:
        result["errorType"] = type(error).__name__
        raise
    finally:
        args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    main()
