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


PROVIDER_SOURCE = "git+https://github.com/microsoft/amplifier-module-provider-openai@main"


def require(value, message):
    if not value:
        raise AssertionError(message)


def refuse(function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except (ValueError, RuntimeError):
        return
    raise AssertionError("Expected refusal did not occur")


def failure_chain(error):
    """Retain cause locations without exception text, local paths or bundle data."""
    result, seen = [], set()
    while error is not None and id(error) not in seen and len(result) < 8:
        seen.add(id(error))
        frames, traceback = [], error.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            # Only selected product/fixture source locations; no frame locals.
            filename = Path(code.co_filename)
            if "amplifier_web" in filename.parts or filename.name == Path(__file__).name:
                frames.append({"file": filename.name, "function": code.co_name,
                               "line": traceback.tb_lineno})
            traceback = traceback.tb_next
        result.append({"errorType": type(error).__name__,
                       "errno": error.errno if isinstance(error, OSError) else None,
                       "frames": frames[-12:]})
        error = error.__cause__ or error.__context__
    return result


def provenance_summary(observed, runtime):
    """Keep bounded mount identity/current-file evidence even on an assertion."""
    def relative(origin):
        if not isinstance(origin, str):
            return None
        path = Path(origin).resolve()
        return path.relative_to(runtime.folder).as_posix() if path.is_relative_to(runtime.folder) else "<outside-payload>"
    mounts = [row for row in observed.get("mounts", []) if row.get("section") == "providers"][:16]
    names = {row["module"] for row in mounts} | {"amplifier_module_provider_openai"}
    return {"status": observed.get("status"), "identityStable": observed.get("identityStable"),
            "python": relative(observed.get("python")), "mounts": mounts,
            "modules": [{key: row.get(key) for key in (
                "module", "loaded", "fileStatus", "currentFileSha256", "bytes", "importedBytesVerified")} |
                {"origin": relative(row.get("origin"))}
                for row in observed.get("modules", []) if row.get("module") in names][:17]}


def verify_provider_provenance(observed, runtime):
    """Join the mounted implementation to this selection's exact source and wheel."""
    require(observed.get("status") == "observed" and observed.get("identityStable")
            and observed.get("mounted"), "Worker provider identities were not observed")
    mounts = [row for row in observed["mounts"] if row["section"] == "providers"]
    require(mounts and len({row["name"] for row in mounts}) == 1, "Expected one mounted provider account")
    leaves = [row for row in mounts if row["wrapperDepth"] == max(row["wrapperDepth"] for row in mounts)]
    require(len(leaves) == 1 and leaves[0]["class"] == "OpenAIProvider", "Real OpenAI provider was not mounted")
    modules = [row for row in observed["modules"] if row["module"] == leaves[0]["module"]]
    require(len(modules) == 1 and modules[0]["loaded"] and modules[0]["fileStatus"] == "observed",
            "Mounted provider file was not observed")
    provider = modules[0]
    sources = [row for row in runtime.sources if row["uri"] == PROVIDER_SOURCE]
    require(len(sources) == 1, "Configured provider source was not selected exactly")
    source = sources[0]
    packages = [row for row in source["packages"] if row["name"] == "amplifier-module-provider-openai"]
    require(len(packages) == 1, "Selected provider package binding is missing")
    package = packages[0]
    wheels = [row for row in runtime.manifest["build_inputs"]["wheels"] if row["name"] == package["name"]]
    require(len(wheels) == 1 and wheels[0]["version"] == package["version"]
            and wheels[0]["sha256"] == package["wheel_sha256"], "Provider source/wheel binding changed")
    # An explicit Git declaration loads its admitted source package, not the
    # wheel's site-packages copy. Both are in the immutable payload, but only
    # this exact source record is the fixture's selected provider.
    relative = (Path(source["root"]) / package["path"] / "amplifier_module_provider_openai/__init__.py").as_posix()
    expected = runtime.folder / relative
    require(isinstance(provider["origin"], str) and Path(provider["origin"]) == expected
            and expected.resolve() == expected, "Mounted provider origin differs from its selected source")
    files = [row for row in runtime.manifest["files"] if row["path"] == relative]
    require(len(files) == 1 and provider.get("currentFileSha256") == files[0]["sha256"]
            and provider.get("bytes") == files[0]["size"], "Mounted provider bytes differ from payload manifest")
    return {"providerOrigin": relative, "providerFileSha256": provider["currentFileSha256"],
            "providerSourceRevision": source["revision"], "providerWheelSha256": package["wheel_sha256"],
            "importedBytesVerified": provider.get("importedBytesVerified", False)}


async def native_start(home, workspace, extension, runtime, report):
    """Ordinary host admission, real worker, no command or provenance substitutes."""
    import yaml
    from amplifier_web.deployment import write_private
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    shared = workspace / "shared"
    shared.mkdir()
    os.environ["AMPLIFIER_HOME"] = str(shared)
    os.environ["AMPLIFIER_SOURCE_STORE"] = str(home / "source-store")
    settings = {"bundle": {"active": "work", "app": [str(extension)]},
                "config": {"providers": [{
                    "module": "provider-openai",
                    "source": PROVIDER_SOURCE,
                    "config": {"api_key": "synthetic-unused-fixture-key", "default_model": "gpt-4.1-mini",
                               "base_url": "http://127.0.0.1:1/v1", "max_retries": 0}}]}}
    write_private(shared / "settings.yaml", yaml.safe_dump(settings), owned_root=home)
    # Deliberately incomplete historical generation: it must not be selected,
    # repaired or promoted merely because custom content is enabled.
    old = "c" * 32
    receipt = home / "updates/releases" / old
    receipt.mkdir(parents=True)
    write_private(receipt / "runtime.lock", "retained fixture lock\n", owned_root=home)
    write_private(home / "updates/active.json", json.dumps({"current": old}), owned_root=home)
    retained = {path: path.read_bytes() for path in (
        home / "updates/active.json", receipt / "runtime.lock")}
    manager = RuntimeManager(startup_timeout=120, preparation_timeout=120)
    app = AppService(home, manager, workspace=workspace)
    app.management = Management(app)
    manager.app_bridge = app.app_bridge
    observed = None
    processes = []
    events = []
    try:
        await app.dispatch("session.create", {"workspace": str(workspace), "bundle": "work"})
        session = app._session()
        async def emit(kind, data):
            events.append({"type": kind, **data})
            await app.on_runtime_event(kind, data)
        await manager.start(session, emit)
        row = manager.workers[session["id"]]
        processes.append(row["process"])
        require(row["generation"] is None and row["source_generation"] is None,
                "Fresh worker selected old generation")
        require(row["channel_runtime"] == runtime.sha256, "Fresh worker did not select packaged base")
        require(row["execution_runtime"]["content"], "Fresh worker lost custom content binding")
        observed = await manager.provenance(session["id"], ["amplifier_module_provider_openai"])
        report["workerProvenance"] = provenance_summary(observed, runtime)
        require(observed["status"] == "observed" and observed["identityStable"], "Worker provenance unavailable")
        require(Path(observed["python"]).resolve() == runtime.python.resolve(), "Wrong actual worker Python")
        provider = verify_provider_provenance(observed, runtime)
        require(all(path.read_bytes() == content for path, content in retained.items()),
                "Retained generation was changed")
        return {"started": True, "oldGenerationUnchanged": True,
                "pythonInsidePayload": True, "providerLoadedInsidePayload": True,
                **provider,
                "noInputSent": True}
    finally:
        processes += [row["process"] for row in manager.workers.values() if row["process"] not in processes]
        await asyncio.wait_for(app.close(), 45)
        require(all(process.returncode is not None for process in processes), "Native worker cleanup unconfirmed")
        (workspace / "worker-start-events.json").write_text(json.dumps(events, default=str, indent=2) + "\n")


async def check(home, payload, checksum, report):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.modules import ModuleActivator, dependency_installation_policy
    from amplifier_foundation.modules import DependencyInstallationDenied
    from amplifier_foundation.modules.install_policy import assert_installation_allowed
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
        try:
            assert_installation_allowed(sys.executable)
        except DependencyInstallationDenied:
            pass
        else:
            raise AssertionError("Installation denial policy was not active")
        registry = BundleRegistry(home=fixture / "registry", strict=True,
                                  persist=False, read_persisted=False)
        loaded = await registry.load(str(root))
        filesystem = next(row for row in loaded.to_mount_plan()["tools"] if row["module"] == "tool-filesystem")
        require(filesystem["config"]["fixture_option_0"] and filesystem["config"]["fixture_option_1"],
                "Configuration-only overrides were lost")
        require(selected.covers(filesystem["source"], base_path=fixture),
                "Merged standard module is not base-covered")
        # Work declares the public loop selector; Unified owns the installed
        # loop implementation. Raw Foundation preparation omits this mandatory
        # host adaptation and would request an uncaptured @main alias instead
        # of the selected installed package. Use the normal owners, not a new
        # fixture alias or relaxed source/ref comparison.
        from amplifier_web.host.session import live_plan, required_components, module_source, is_snapshot
        from amplifier_web.host.components import prepare_bundle
        adapted, _ = live_plan(loaded.to_mount_plan())
        loaded.session = adapted["session"]
        loaded.agents = adapted.get("agents", {})
        components = required_components()
        components.apply(loaded)
        prepared = await prepare_bundle(
            loaded, install_deps=False, strict=True, cache_dir=fixture / "absent-cache",
            source_resolver=lambda module, source: module_source(
                config, is_snapshot(loaded), module, source, components))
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
    actual_start = await native_start(home, fixture, root, runtime, report)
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
            "configOnlyOverrides": True, "lazyTaskExecutableRefused": True,
            "exactBindingRemount": True, "actualWorkerStart": actual_start,
            "installationPolicyDenied": True, "foreignOwnerRefused": True,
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
        result.update(asyncio.run(check(home, payload, args.manifest_sha256, result)))
    except BaseException as error:
        result["errorType"] = type(error).__name__
        result["failureChain"] = failure_chain(error)
        raise
    finally:
        args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    main()
