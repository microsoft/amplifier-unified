"""Runtime admission from synthetic immutable payloads, without a release producer."""
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from amplifier_web.consumer_bundles import manifest_digest
from amplifier_web.consumer_runtime import load_runtime, source_identity, source_scope
from amplifier_web.runtime_preparation import preparation_scope


def bundle(tmp_path, *, unversioned=False):
    payload = tmp_path / "payload"
    source = payload / ("runtime/sources/" + "b" * 24)
    source.mkdir(parents=True)
    (source / "pyproject.toml").write_text('[project]\nname="packaged-example"\nversion="1.0.0"\ndependencies=[]\n')
    (source / "bundle.md").write_text('---\nbundle:\n  name: packaged-example\n  version: 1.0.0\n---\nIncluded context.\n')
    (source / "packaged_example").mkdir()
    (source / "packaged_example/__init__.py").write_text('VALUE = "from packaged source"\n')
    uri = "git+https://github.com/example/packaged-example" + ("" if unversioned else "@main")
    wheel = {"name": "packaged-example", "version": "1.0.0", "sha256": "c" * 64}
    (payload / "runtime/sources.json").write_text(json.dumps({"schema_version": 1, "sources": [{
        "uri": uri, "revision": "b" * 40, "root": source.relative_to(payload).as_posix(),
        "packages": [{"path": ".", "name": wheel["name"], "version": wheel["version"],
                      "wheel_sha256": wheel["sha256"]}]}]}))
    python = payload / "python/bin/python3.13"
    python.parent.mkdir(parents=True)
    python.write_text("private interpreter fixture, never invoked\n")
    python.chmod(0o755)
    site = payload / "python/lib/python3.13/site-packages"
    site.mkdir(parents=True)
    (site / "host_component").mkdir()
    (site / "host_component/__init__.py").write_text("# host-selected component fixture\n")
    (site / "host_component/bundle.yaml").write_text("bundle: {name: shipped}\n")
    (site / "host_component/behaviors").mkdir()
    (site / "host_component/behaviors/resource.yaml").write_text(
        "bundle: {name: resource-behavior, namespace_root: '..'}\n")
    files = []
    for path in sorted(payload.rglob("*")):
        if path.is_file():
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            path.chmod(mode)
            files.append({"path": path.relative_to(payload).as_posix(), "size": path.stat().st_size,
                          "mode": mode, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    manifest = {"schema_version": 1, "product": "amplifier-unified", "version": "1.0.0", "source": "a" * 40,
                "target": "linux-aarch64", "python": "python/bin/python3.13", "files": files,
                "runtime": {"schema_version": 1, "sources": "runtime/sources.json", "profiles": ["work"],
                            "local_roots": [site.relative_to(payload).as_posix()]},
                "build_inputs": {"wheels": [wheel]}}
    (payload / "bundle.json").write_text(json.dumps(manifest))
    return payload, uri


def reseal(payload):
    """Capture the fixture's changed source bytes as a new immutable selection."""
    manifest = json.loads((payload / "bundle.json").read_text())
    manifest["files"] = []
    for path in sorted(payload.rglob("*")):
        if path.is_file() and path != payload / "bundle.json":
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            path.chmod(mode)
            manifest["files"].append({"path": path.relative_to(payload).as_posix(),
                "size": path.stat().st_size, "mode": mode,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    (payload / "bundle.json").write_text(json.dumps(manifest))


@pytest.fixture
def no_source_preparation(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Bundled preparation attempted a subprocess or installer")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "check_output", forbidden)
    for name, kind in (("file", "File"), ("git", "Git"), ("http", "Http"), ("zip", "Zip")):
        module = __import__("amplifier_foundation.sources." + name, fromlist=["x"])
        monkeypatch.setattr(getattr(module, kind + "SourceHandler"), "resolve", forbidden)


@pytest.mark.parametrize("external_module", [False, True])
async def test_behavior_from_a_cli_project_prepares_without_its_cli_wheel(
        tmp_path, monkeypatch, no_source_preparation, external_module):
    """DTU/Evaluation shapes: real CLI project, content or external modules only."""
    from amplifier_foundation import BundleRegistry

    payload, uri = bundle(tmp_path)
    sources = json.loads((payload / "runtime/sources.json").read_text())
    sources["sources"][0]["packages"] = []
    root = payload / sources["sources"][0]["root"]
    (root / "pyproject.toml").write_text(
        '[project]\nname="packaged-example"\nversion="1.0.0"\n'
        'dependencies=["unrelated-cli-dependency"]\n'
        '[project.scripts]\nunrelated-cli="packaged_example:main"\n'
        '[build-system]\nrequires=["hatchling"]\nbuild-backend="hatchling.build"\n')
    if external_module:
        module_uri = "git+https://github.com/example/external-tool@main"
        module_root = payload / ("runtime/sources/" + "d" * 24)
        module_root.mkdir()
        (module_root / "pyproject.toml").write_text(
            '[project]\nname="packaged-tool"\nversion="1.0.0"\ndependencies=[]\n')
        (module_root / "tool.py").write_text("# Prepared module fixture; not imported\n")
        (root / "bundle.md").write_text(
            '---\nbundle:\n  name: packaged-example\ntools:\n'
            f'  - module: tool-example\n    source: {module_uri}\n---\nIncluded context.\n')
        wheel = {"name": "packaged-tool", "version": "1.0.0", "sha256": "e" * 64}
        sources["sources"].append({"uri": module_uri, "revision": "d" * 40,
            "root": module_root.relative_to(payload).as_posix(), "packages": [{
                "path": ".", "name": wheel["name"], "version": wheel["version"],
                "wheel_sha256": wheel["sha256"]}]})
        manifest = json.loads((payload / "bundle.json").read_text())
        manifest["build_inputs"]["wheels"].append(wheel)
        (payload / "bundle.json").write_text(json.dumps(manifest))
    (payload / "runtime/sources.json").write_text(json.dumps(sources))
    reseal(payload)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    previous_path = sys.path[:]
    try:
        with preparation_scope():
            registry = BundleRegistry(home=tmp_path / "registry", strict=True,
                                      persist=False, read_persisted=False)
            loaded = await registry.load(uri)
            prepared = await loaded.prepare(install_deps=False, strict=True,
                                            cache_dir=tmp_path / "absent-cache")
            assert prepared.bundle.name == "packaged-example"
            assert str(root) not in sys.path and str(root / "src") not in sys.path
            if external_module:
                assert prepared.resolver.resolve("tool-example", module_uri).resolve() == module_root
    finally:
        sys.path[:] = previous_path



@pytest.mark.parametrize("suffix", ["../escape", "%2e%2e/escape", "/absolute", "sub&other=value"])
def test_source_binding_rejects_escaping_or_ambiguous_subdirectories(suffix):
    with pytest.raises(ValueError):
        source_identity("git+https://github.com/example/repo@main#subdirectory=" + suffix)


def test_authored_unversioned_selector_needs_its_own_exact_commit_binding(tmp_path):
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    payload, uri = bundle(tmp_path, unversioned=True)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    resolved = runtime.admit(uri, base_path=tmp_path)
    assert resolved.active_path == payload / runtime.sources[0]["root"]
    with pytest.raises(SourceResolutionDenied, match="not included"):
        runtime.admit(uri + "@main", base_path=tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    versioned_payload, versioned_uri = bundle(other)
    versioned_runtime = load_runtime(versioned_payload, expected_sha256=manifest_digest(versioned_payload))
    with pytest.raises(SourceResolutionDenied, match="not included"):
        versioned_runtime.admit(versioned_uri.removesuffix("@main"), base_path=other)


@pytest.mark.asyncio
async def test_installed_file_uri_preserves_resource_namespace_root(tmp_path):
    from amplifier_foundation.registry import BundleRegistry
    from amplifier_foundation.sources.policy import source_resolution_policy
    payload, _ = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    resources = payload / "python/lib/python3.13/site-packages/host_component"
    uri = resources.as_uri() + "#subdirectory=behaviors/resource.yaml"
    admitted = runtime.admit(uri, base_path=tmp_path)
    assert admitted.source_root == resources
    with source_resolution_policy(runtime.admit):
        loaded = await BundleRegistry(home=tmp_path / "registry", strict=True).load(uri)
    assert Path(loaded.source_base_paths["shipped"]) == resources


async def test_composition_only_bundle_needs_no_fictitious_python_wheel(tmp_path):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.sources.policy import source_resolution_policy
    payload, uri = bundle(tmp_path)
    sources = json.loads((payload / "runtime/sources.json").read_text())
    sources["sources"][0]["packages"] = []
    source = payload / sources["sources"][0]["root"]
    with (source / "pyproject.toml").open("a") as stream:
        stream.write("\n[tool.uv]\npackage = false\n")
    (payload / "runtime/sources.json").write_text(json.dumps(sources))
    manifest = json.loads((payload / "bundle.json").read_text())
    for row in manifest["files"]:
        path = payload / row["path"]
        row.update(size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    (payload / "bundle.json").write_text(json.dumps(manifest))
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    with source_resolution_policy(runtime.admit):
        registry = BundleRegistry(home=tmp_path / "registry", strict=True, persist=False, read_persisted=False)
        assert (await registry.load(uri)).name == "packaged-example"


async def test_foundation_prepares_root_and_child_from_relocated_snapshot_without_git_or_installer(tmp_path, monkeypatch):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.modules import ModuleActivator
    from amplifier_foundation.sources.resolver import SimpleSourceResolver
    from amplifier_foundation.sources.policy import SourceResolutionDenied

    payload, uri = bundle(tmp_path)
    moved = tmp_path / "installed elsewhere"
    payload.rename(moved)
    digest = manifest_digest(moved)
    runtime = load_runtime(moved, expected_sha256=digest)
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("A packaged source invoked a subprocess"))
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: pytest.fail("A packaged source invoked Git"))
    original_path = sys.path[:]
    try:
        with preparation_scope() as report:
            assert report["runtimePreparation"]["sourceResolution"] == "packaged"
            registry = BundleRegistry(home=tmp_path / "registry", strict=True, persist=False, read_persisted=False)
            loaded = await registry.load(uri)
            assert loaded.name == "packaged-example"
            activator = ModuleActivator(cache_dir=tmp_path / "cache", strict=True, install_deps=False)
            active = await activator.activate("packaged-example", uri)
            assert (active / "packaged_example/__init__.py").read_text().startswith("VALUE")
            # Native installation roots commonly contain spaces. The source
            # producer uses Path.as_uri(), whose escaping must survive moves.
            relocated = await SimpleSourceResolver().resolve((active / "bundle.md").as_uri())
            assert relocated.active_path == active / "bundle.md"
            async def child():
                selected = await SimpleSourceResolver().resolve(uri + "#subdirectory=packaged_example")
                assert selected.source_root == active
                return selected.active_path
            assert await asyncio.create_task(child()) == active / "packaged_example"
            with pytest.raises(SourceResolutionDenied):
                await SimpleSourceResolver().resolve("git+https://github.com/example/unshipped@main")
            with pytest.raises(SourceResolutionDenied):
                await SimpleSourceResolver().resolve(str(tmp_path))
            (active / "bundle.md").write_text("changed after worker admission")
            with pytest.raises(SourceResolutionDenied, match="changed"):
                await SimpleSourceResolver().resolve(uri)
    finally:
        sys.path[:] = original_path


def test_consumer_launch_requires_both_selected_identity_and_immutable_policy(tmp_path, monkeypatch):
    payload, _uri = bundle(tmp_path)
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload))
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    with pytest.raises(ValueError, match="Incomplete"):
        with preparation_scope():
            pytest.fail("Incomplete selection entered the worker")


@pytest.mark.parametrize("cached", [False, True])
async def test_actual_package_without_a_prebuilt_wheel_refuses_even_without_installation(
        tmp_path, no_source_preparation, cached):
    from amplifier_foundation.modules import ModuleActivator
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy

    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    root = payload / runtime.sources[0]["root"]
    activator = ModuleActivator(cache_dir=tmp_path / "absent-cache", strict=True, install_deps=False)
    previous_path = sys.path[:]
    try:
        with source_resolution_policy(runtime.admit):
            if cached:
                assert await activator.activate("tool-example", uri) == root
            runtime.sources[0]["packages"] = []
            # Content remains readable; an actual package cannot reuse that admission.
            assert runtime.admit(uri, base_path=root).active_path == root
            before_refusal = sys.path[:]
            with pytest.raises(SourceResolutionDenied, match="selected wheel"):
                await activator.activate("tool-example", uri)
            assert sys.path == before_refusal
    finally:
        sys.path[:] = previous_path


@pytest.mark.parametrize("field,value", [("wheel_sha256", "f" * 64), ("version", "2.0.0")])
def test_mismatched_package_wheel_binding_refuses_before_preparation(tmp_path, field, value):
    payload, _ = bundle(tmp_path)
    sources = json.loads((payload / "runtime/sources.json").read_text())
    sources["sources"][0]["packages"][0][field] = value
    (payload / "runtime/sources.json").write_text(json.dumps(sources))
    reseal(payload)
    with pytest.raises(ValueError, match="differs from installed wheel selection"):
        load_runtime(payload, expected_sha256=manifest_digest(payload))


@pytest.mark.parametrize("source_form", ["relative", "git"])
@pytest.mark.parametrize("root_wheel", [False, True])
async def test_contained_module_requires_its_root_package_in_packaged_snapshots(
        tmp_path, no_source_preparation, source_form, root_wheel):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy

    payload, uri = bundle(tmp_path)
    sources = json.loads((payload / "runtime/sources.json").read_text())
    source = sources["sources"][0]
    root = payload / source["root"]
    module = root / "modules/tool"
    module.mkdir(parents=True)
    (module / "pyproject.toml").write_text(
        '[project]\nname="nested-tool"\nversion="1.0.0"\ndependencies=[]\n')
    (module / "tool.py").write_text("# Module relies on its bundle's root package\n")
    module_uri = "./modules/tool" if source_form == "relative" else uri + "#subdirectory=modules/tool"
    (root / "bundle.md").write_text(
        f'---\nbundle:\n  name: packaged-example\ntools:\n'
        f'  - module: tool-example\n    source: {module_uri}\n---\n')
    wheel = {"name": "nested-tool", "version": "1.0.0", "sha256": "e" * 64}
    if not root_wheel:
        source["packages"] = []
    source["packages"].append({"path": "modules/tool", "name": wheel["name"],
                               "version": wheel["version"], "wheel_sha256": wheel["sha256"]})
    (payload / "runtime/sources.json").write_text(json.dumps(sources))
    manifest = json.loads((payload / "bundle.json").read_text())
    manifest["build_inputs"]["wheels"].append(wheel)
    (payload / "bundle.json").write_text(json.dumps(manifest))
    reseal(payload)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    original_path = sys.path[:]
    try:
        with source_resolution_policy(runtime.admit):
            loaded = await BundleRegistry(home=tmp_path / "registry", strict=True,
                persist=False, read_persisted=False).load(uri)
            if root_wheel:
                prepared = await loaded.prepare(install_deps=False, strict=True,
                                                cache_dir=tmp_path / "absent-cache")
                assert prepared.resolver.get_module_source("tool-example") == str(module)
            else:
                with pytest.raises(SourceResolutionDenied, match="selected wheel"):
                    await loaded.prepare(install_deps=False, strict=True,
                                         cache_dir=tmp_path / "absent-cache")
                assert sys.path == original_path
    finally:
        sys.path[:] = original_path


@pytest.mark.parametrize("version", [1, 3])
def test_packaged_worker_requires_purpose_aware_foundation_policy(tmp_path, monkeypatch, version):
    from amplifier_foundation.sources import policy

    payload, _ = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(policy, "SOURCE_RESOLUTION_POLICY_VERSION", version)
    monkeypatch.setattr(policy, "source_resolution_policy",
                        lambda *args: pytest.fail("Incompatible policy entered"))
    with pytest.raises(RuntimeError, match="compatible Foundation source policy"):
        with source_scope():
            pytest.fail("Incompatible packaged worker started")
