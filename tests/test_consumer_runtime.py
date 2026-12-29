"""Runtime admission from synthetic immutable payloads, without a release producer."""
import asyncio
import hashlib
import json
import os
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
    # For purpose="source", an uncovered ref falls through to Foundation (None);
    # for purpose="package", it is strictly denied.
    assert runtime.admit(uri + "@main", base_path=tmp_path, purpose="source") is None
    with pytest.raises(SourceResolutionDenied, match="not included"):
        runtime.admit(uri + "@main", base_path=tmp_path, purpose="package")
    other = tmp_path / "other"
    other.mkdir()
    versioned_payload, versioned_uri = bundle(other)
    versioned_runtime = load_runtime(versioned_payload, expected_sha256=manifest_digest(versioned_payload))
    assert versioned_runtime.admit(versioned_uri.removesuffix("@main"), base_path=other, purpose="source") is None
    with pytest.raises(SourceResolutionDenied, match="not included"):
        versioned_runtime.admit(versioned_uri.removesuffix("@main"), base_path=other, purpose="package")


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
            # Unpackaged executable packages are strictly denied without touching handlers.
            with pytest.raises(SourceResolutionDenied):
                await SimpleSourceResolver().resolve(
                    "git+https://github.com/example/unshipped@main", purpose="package"
                )
            with pytest.raises(SourceResolutionDenied):
                await SimpleSourceResolver().resolve(str(tmp_path), purpose="package")
            # Unsupported schemes remain denied even for purpose="source".
            with pytest.raises(SourceResolutionDenied):
                await SimpleSourceResolver().resolve("https://example.invalid/raw.yaml", purpose="source")
            # Unpackaged local content falls through cleanly for purpose="source".
            assert (await SimpleSourceResolver().resolve(str(tmp_path), purpose="source")).active_path == tmp_path.resolve()
            # Tampered packaged sources always raise (never fall through).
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


def test_source_scope_falls_back_cleanly_for_older_foundation_policy(tmp_path, monkeypatch):
    """Retained paused workers running older Foundation still enter source_scope cleanly."""
    from contextlib import contextmanager
    from amplifier_foundation.sources import policy

    payload, _ = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)

    seen = []

    @contextmanager
    def legacy_policy(admit):
        seen.append(admit)
        yield

    monkeypatch.setattr(policy, "source_resolution_policy", legacy_policy)
    with source_scope() as scoped:
        assert scoped is not None
        assert scoped.sha256 == runtime.sha256
    assert len(seen) == 1


async def test_custom_content_falls_through_while_packages_remain_strict(tmp_path, monkeypatch):
    """Custom local/symlinked content loads via fallthrough; custom packages are refused."""
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.modules import ModuleActivator
    from amplifier_foundation.sources.policy import SourceResolutionDenied

    payload, uri = bundle(tmp_path)
    base = payload / ("runtime/sources/" + "b" * 24)
    (base / "bundle.md").write_text(
        '---\nbundle:\n  name: packaged-example\n  version: 1.0.0\ntools:\n'
        f'  - module: tool-example\n    source: {uri}\n---\n'
    )
    reseal(payload)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)

    custom = tmp_path / "custom-behavior"
    (custom / "context").mkdir(parents=True)
    (custom / "context/guide.md").write_text("Custom content instructions.\n")
    (custom / "context/link.md").symlink_to(custom / "context/guide.md")
    (custom / "bundle.yaml").write_text(
        "bundle:\n  name: custom-behavior\n  version: 1.0.0\n"
        f"includes:\n  - bundle: {uri}\n"
        "tools:\n  - module: tool-example\n    config:\n      custom_opt: true\n"
        "context:\n  include:\n    - custom-behavior:context/guide.md\n"
    )

    path_before = sys.path[:]
    try:
        with preparation_scope():
            registry = BundleRegistry(
                home=tmp_path / "registry", strict=True, persist=False, read_persisted=False
            )
            loaded = await registry.load(str(custom))
            tools = loaded.to_mount_plan()["tools"]
            assert tools[0]["source"] == uri
            assert tools[0]["config"] == {"custom_opt": True}
            prepared = await loaded.prepare(
                install_deps=False, strict=True, cache_dir=tmp_path / "absent"
            )
            assert prepared.resolver.resolve("tool-example", uri).resolve() == base.resolve()
            # Custom content cannot activate an executable module.
            with pytest.raises(SourceResolutionDenied):
                await ModuleActivator(
                    cache_dir=tmp_path / "absent", install_deps=False, strict=True
                ).activate("tool-example", str(custom))
    finally:
        sys.path[:] = path_before


async def test_optional_app_behavior_isolation_skips_unbundled_and_broken_behaviors(tmp_path, monkeypatch):
    """Incompatible optional bundle.app behaviors are skipped with attribution; core stays strict."""
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import source_resolution_policy
    from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import compose_configured_bundle, session_registry

    tmp_path = tmp_path.resolve()
    payload, packaged_uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))

    # 1. Valid content-only optional behavior (with source-less config overlay for bundled tool).
    good = tmp_path / "good-behavior"
    good.mkdir()
    (good / "bundle.yaml").write_text(
        "bundle:\n  name: good-behavior\n  version: 1.0.0\n"
        "tools:\n  - module: tool-packaged\n    config:\n      enabled_flag: true\n"
    )

    # 2. Optional behavior with direct unbundled Python tool.
    bad_tool = tmp_path / "bad-tool-behavior"
    (bad_tool / "modules/tool-youtube").mkdir(parents=True)
    (bad_tool / "bundle.yaml").write_text(
        "bundle:\n  name: bad-tool\n  version: 1.0.0\n"
        "tools:\n  - module: tool-youtube\n    source: ./modules/tool-youtube\n"
    )

    # 3. Optional behavior whose unbundled tool is only declared inside an agent file.
    bad_agent = tmp_path / "bad-agent-behavior"
    (bad_agent / "agents").mkdir(parents=True)
    (bad_agent / "modules/tool-secret").mkdir(parents=True)
    (bad_agent / "agents/helper.md").write_text(
        "---\nmeta:\n  name: helper\n  description: helper\n"
        "tools:\n  - module: tool-secret\n    source: ../modules/tool-secret\n---\nHelper.\n"
    )
    (bad_agent / "bundle.yaml").write_text(
        "bundle:\n  name: bad-agent\n  version: 1.0.0\n"
        "agents:\n  include:\n    - bad-agent:helper\n"
    )

    # 4. Missing optional behavior path (load error).
    missing = tmp_path / "does-not-exist"

    # 5. Unreachable Git optional behavior (raises subprocess.CalledProcessError via SharedSourceStore).
    unreachable_git = "git+https://example.invalid/private-org/private-repo@main"

    # 6. Malformed URL optional behavior (urlsplit raises ValueError).
    malformed_url = "git+https://[::1/bad-bracket@main"

    home = tmp_path / "home"
    home.mkdir()
    config = HostConfig(
        home,
        tmp_path,
        {
            "bundle": {"app": [str(good), str(bad_tool), str(bad_agent), str(missing), unreachable_git, malformed_url]},
            "web_bundles": {"excluded": list(DEFAULT_BEHAVIORS)},
        },
        home / "foundation",
    )
    root = Bundle(
        name="work",
        version="1.0.0",
        tools=[{"module": "tool-packaged", "source": packaged_uri}],
    )
    registry = session_registry(config)

    # Simulate SharedSourceStore raising CalledProcessError for unreachable git behavior.
    from amplifier_foundation.sources.git import GitSourceHandler
    original_git_resolve = GitSourceHandler.resolve

    async def fail_unreachable_git(self, parsed, cache_dir):
        if "private-org/private-repo" in str(parsed.path):
            raise subprocess.CalledProcessError(128, ["git", "ls-remote"])
        return await original_git_resolve(self, parsed, cache_dir)

    monkeypatch.setattr(GitSourceHandler, "resolve", fail_unreachable_git)

    with source_resolution_policy(runtime.admit, allow_source_fallthrough=True):
        composed = await compose_configured_bundle(registry, root, config)

    # Good optional behavior merged cleanly.
    tool_rows = [r for r in composed.tools if r.get("module") == "tool-packaged"]
    assert tool_rows and tool_rows[0].get("config", {}).get("enabled_flag") is True

    # All five bad optional behaviors were skipped with exact sanitized attribution.
    skipped = list(getattr(composed, "_host_skipped_behaviors", ()))
    assert len(skipped) == 5
    by_name = {row["behavior"]: row for row in skipped}
    assert by_name["bad-tool-behavior"]["module"] == "tool-youtube"
    assert by_name["bad-agent-behavior"]["module"] == "tool-secret"
    assert "does-not-exist" in by_name
    assert unreachable_git in by_name and "CalledProcessError" in by_name[unreachable_git]["reason"]
    assert "invalid-url" in by_name
    assert not any(r.get("module") in {"tool-youtube", "tool-secret"} for r in composed.tools)
    assert "bad-agent:helper" not in (composed.agents or {})


@pytest.mark.parametrize("fault", [
    None, "unmounted", "unloaded", "placeholder", "wrapper-only", "outside",
    "other-source", "wheel-copy", "wrong-hash", "wrong-size", "wrong-wheel",
    "missing-file", "missing-source", "unobserved",
])
def test_native_provider_witness_requires_mounted_selected_implementation(tmp_path, fault):
    """The native oracle must not equate a loaded import or payload path with a mount."""
    import runpy
    from types import SimpleNamespace
    fixture = runpy.run_path(str(Path(__file__).parent / "fixtures/runtime_isolation_packaged.py"))
    verify = fixture["verify_provider_provenance"]
    relative = "runtime/sources/provider/amplifier_module_provider_openai/__init__.py"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(b"# synthetic provider\n")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    package = {"path": ".", "name": "amplifier-module-provider-openai",
               "version": "1.0.0", "wheel_sha256": "c" * 64}
    source = {"uri": fixture["PROVIDER_SOURCE"], "revision": "b" * 40,
              "root": "runtime/sources/provider", "packages": [package]}
    runtime = SimpleNamespace(folder=tmp_path, sources=[source], manifest={
        "files": [{"path": relative, "size": path.stat().st_size, "sha256": sha}],
        "build_inputs": {"wheels": [{"name": package["name"], "version": "1.0.0", "sha256": "c" * 64}]}})
    module = {"module": "amplifier_module_provider_openai", "loaded": True, "origin": str(path),
              "fileStatus": "observed", "currentFileSha256": sha, "bytes": path.stat().st_size,
              "importedBytesVerified": False}
    mounts = [
        {"section": "providers", "name": "fixture-account", "wrapperDepth": 0,
         "module": "amplifier_web.provider_environment", "class": "ProviderWrapper"},
        {"section": "providers", "name": "fixture-account", "wrapperDepth": 1,
         "module": module["module"], "class": "OpenAIProvider"}]
    observed = {"status": "observed", "identityStable": True, "mounted": True,
                "python": str(tmp_path / "python/bin/python"),
                "mounts": mounts, "modules": [module]}
    if fault == "unmounted":
        observed["mounted"] = False
    elif fault == "unloaded":
        module["loaded"] = False
    elif fault == "placeholder":
        mounts[-1]["class"] = "UnavailableProvider"
    elif fault == "wrapper-only":
        mounts.pop()  # A loaded but unmounted real provider cannot qualify.
    elif fault in {"outside", "other-source", "wheel-copy"}:
        module["origin"] = str({
            "outside": tmp_path.parent / "elsewhere/__init__.py",
            "other-source": tmp_path / "runtime/sources/unselected/amplifier_module_provider_openai/__init__.py",
            "wheel-copy": tmp_path / "python/lib/python3.13/site-packages/amplifier_module_provider_openai/__init__.py",
        }[fault])
    elif fault == "wrong-hash":
        module["currentFileSha256"] = "d" * 64
    elif fault == "wrong-size":
        module["bytes"] += 1
    elif fault == "wrong-wheel":
        runtime.manifest["build_inputs"]["wheels"][0]["sha256"] = "d" * 64
    elif fault == "missing-file":
        runtime.manifest["files"] = []
    elif fault == "missing-source":
        runtime.sources = []
    elif fault == "unobserved":
        module["fileStatus"] = "unknown"
    summary = fixture["provenance_summary"](observed, runtime)
    assert summary["modules"][0]["loaded"] == module["loaded"]
    assert str(tmp_path) not in json.dumps(summary)
    if fault:
        with pytest.raises(AssertionError):
            verify(observed, runtime)
    else:
        result = verify(observed, runtime)
        assert result["providerOrigin"] == relative
        assert result["providerFileSha256"] == sha
        assert result["providerSourceRevision"] == source["revision"]
        assert result["providerWheelSha256"] == package["wheel_sha256"]
        assert result["importedBytesVerified"] is False


def test_native_provider_witness_normalizes_windows_extended_length_origin(tmp_path, monkeypatch):
    """Provider provenance checks must accept \\\\?\\\\ drive prefixes from deep Windows admissions."""
    import runpy
    from types import SimpleNamespace
    from amplifier_web import consumer_runtime

    fixture = runpy.run_path(str(Path(__file__).parent / "fixtures/runtime_isolation_packaged.py"))
    verify = fixture["verify_provider_provenance"]
    relative = "runtime/sources/provider/amplifier_module_provider_openai/__init__.py"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(b"# synthetic provider\n")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    package = {"path": ".", "name": "amplifier-module-provider-openai",
               "version": "1.0.0", "wheel_sha256": "c" * 64}
    source = {"uri": fixture["PROVIDER_SOURCE"], "revision": "b" * 40,
              "root": "runtime/sources/provider", "packages": [package]}
    runtime = SimpleNamespace(folder=tmp_path, sources=[source], manifest={
        "files": [{"path": relative, "size": path.stat().st_size, "sha256": sha}],
        "build_inputs": {"wheels": [{"name": package["name"], "version": "1.0.0", "sha256": "c" * 64}]}})
    seen = []
    real_strip = consumer_runtime._strip_windows_io_prefix

    def spy_strip(value):
        seen.append(value)
        return real_strip(value)

    monkeypatch.setattr(consumer_runtime, "_strip_windows_io_prefix", spy_strip)
    origin_str = ("\\\\?\\" + str(path)) if os.name == "nt" else str(path)
    module = {"module": "amplifier_module_provider_openai", "loaded": True, "origin": origin_str,
              "fileStatus": "observed", "currentFileSha256": sha, "bytes": path.stat().st_size,
              "importedBytesVerified": False}
    mounts = [
        {"section": "providers", "name": "fixture-account", "wrapperDepth": 0,
         "module": "amplifier_web.provider_environment", "class": "ProviderWrapper"},
        {"section": "providers", "name": "fixture-account", "wrapperDepth": 1,
         "module": module["module"], "class": "OpenAIProvider"}]
    observed = {"status": "observed", "identityStable": True, "mounted": True,
                "python": str(tmp_path / "python/bin/python"),
                "mounts": mounts, "modules": [module]}

    summary = fixture["provenance_summary"](observed, runtime)
    assert summary["modules"][0]["origin"] == relative
    result = verify(observed, runtime)
    assert result["providerOrigin"] == relative
    assert origin_str in seen

    # Symlinked provider origin must still be rejected even after prefix normalization.
    if os.name != "nt":
        real_copy = tmp_path / "elsewhere_init.py"
        real_copy.write_bytes(b"# synthetic provider\n")
        path.unlink()
        path.symlink_to(real_copy)
        with pytest.raises(AssertionError, match="Mounted provider origin differs"):
            verify(observed, runtime)


def test_admit_ignores_generated_pycache_but_rejects_orphan_pyc(tmp_path):
    import py_compile
    from amplifier_foundation.sources.policy import SourceResolutionDenied

    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    module = payload / runtime.sources[0]["root"] / "packaged_example/__init__.py"
    cache = module.parent / "__pycache__/__init__.cpython-313.pyc"
    cache.parent.mkdir(exist_ok=True)
    py_compile.compile(str(module), cfile=str(cache), doraise=True)

    assert runtime.admit(uri, base_path=tmp_path).active_path == payload / runtime.sources[0]["root"]

    orphan = module.parent / "__pycache__/orphan.cpython-313.pyc"
    orphan.write_bytes(b"orphan")
    with pytest.raises(SourceResolutionDenied, match="orphan.cpython-313.pyc"):
        runtime.admit(uri, base_path=tmp_path)


def test_source_scope_skips_full_bundle_rehash_but_verifies_manifest_and_sources(tmp_path, monkeypatch):
    from amplifier_web import consumer_bundles

    payload, uri = bundle(tmp_path)
    digest = manifest_digest(payload)
    runtime = load_runtime(payload, expected_sha256=digest)
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)

    monkeypatch.setattr(
        consumer_bundles,
        "_verify_members",
        lambda *a, **k: pytest.fail("source_scope must not re-hash the entire bundle on worker startup"),
    )
    with source_scope() as scoped:
        assert scoped is not None
        assert scoped.sha256 == digest
        assert scoped.admit(uri, base_path=tmp_path).active_path == payload / runtime.sources[0]["root"]

    (payload / "runtime/sources.json").write_text('{"schema_version": 1, "sources": []}')
    with pytest.raises(ValueError, match="differs from its release inventory"):
        with source_scope():
            pytest.fail("Tampered runtime/sources.json entered worker")


async def test_prepare_bundle_attributes_uncovered_module_source(tmp_path):
    """Uncovered @main overrides report release absence and module identity."""
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import module_source, required_components
    from amplifier_web.session_health import failure_details
    from amplifier_web.worker_diagnostics import _startup_exception_facts

    payload, unversioned_uri = bundle(tmp_path, unversioned=True)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    home = tmp_path / "home"
    home.mkdir()
    overridden = HostConfig(
        home,
        tmp_path,
        {"sources": {"modules": {"hooks-approval": unversioned_uri + "@main"}}},
        home / "foundation",
    )
    components = required_components()
    failing = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[{"module": "hooks-approval", "source": unversioned_uri}],
    )
    with source_resolution_policy(runtime.admit, allow_source_fallthrough=True):
        with pytest.raises(SourceResolutionDenied) as excinfo:
            await prepare_bundle(
                failing,
                install_deps=False,
                source_resolver=lambda module, source: module_source(overridden, False, module, source, components),
            )
    message = str(excinfo.value)
    assert "hooks-approval" in message
    assert "purpose=package" in message
    assert "not included in the selected release" in message
    assert unversioned_uri not in message

    detail = failure_details(f"SourceResolutionDenied: {message}", "SourceResolutionDenied")
    assert detail["category"] == "bundle_configuration"
    assert detail["errorType"] == "SourceResolutionDenied"
    assert "hooks-approval" in detail["summary"]
    assert "sources.modules" in detail["guidance"]
    assert _startup_exception_facts(excinfo.value) == {
        "errors": [{"class": "SourceResolutionDenied"}],
        "truncated": False,
    }

    # Without the @main override, the packaged unversioned declaration prepares cleanly.
    ordinary = HostConfig(home, tmp_path, {}, home / "foundation")
    supported = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[{"module": "hooks-approval", "source": unversioned_uri}],
    )
    with source_resolution_policy(runtime.admit, allow_source_fallthrough=True):
        prepared = await prepare_bundle(
            supported,
            install_deps=False,
            source_resolver=lambda module, source: module_source(ordinary, False, module, source, components),
        )
    assert prepared.mount_plan["hooks"][0]["module"] == "hooks-approval"


async def test_extension_content_cannot_activate_executable_hook_package(tmp_path):
    """A custom content tree declaring a Python hook is refused with module attribution."""
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import module_source, required_components
    from amplifier_web.session_health import failure_details

    tmp_path = tmp_path.resolve()
    payload, packaged_uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    home = tmp_path / "home"
    home.mkdir()
    hook_dir = tmp_path / "wayfinder-ext/modules/hooks-wayfinder"
    (hook_dir / "amplifier_module_hooks_wayfinder").mkdir(parents=True)
    (hook_dir / "pyproject.toml").write_text(
        '[project]\nname="amplifier-module-hooks-wayfinder"\nversion="0.1.0"\ndependencies=[]\n'
    )
    (hook_dir / "amplifier_module_hooks_wayfinder/__init__.py").write_text(
        "def mount(*args, **kwargs):\n    raise AssertionError('Extension hook must never run')\n"
    )
    config = HostConfig(home, tmp_path, {}, home / "foundation")

    original_sys_path = sys.path[:]
    components = required_components()
    with_hook = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[
            {"module": "hooks-approval", "source": packaged_uri},
            {"module": "hooks-wayfinder", "source": str(hook_dir)},
        ],
    )
    with source_resolution_policy(runtime.admit, allow_source_fallthrough=True):
        with pytest.raises(SourceResolutionDenied) as excinfo:
            await prepare_bundle(
                with_hook,
                install_deps=False,
                source_resolver=lambda module, source: module_source(config, False, module, source, components),
            )
    assert sys.path == original_sys_path
    message = str(excinfo.value)
    assert "hooks-wayfinder" in message
    assert "purpose=package" in message
    assert "outside the selected release" in message
    assert str(hook_dir) not in message

    detail = failure_details(f"SourceResolutionDenied: {message}", "SourceResolutionDenied")
    assert detail["category"] == "bundle_configuration"
    assert detail["errorType"] == "SourceResolutionDenied"
    assert "hooks-wayfinder" in detail["summary"]

    # Content-only bundle (with hooks-wayfinder omitted/disabled) prepares cleanly.
    content_only = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[{"module": "hooks-approval", "source": packaged_uri}],
    )
    with source_resolution_policy(runtime.admit, allow_source_fallthrough=True):
        prepared = await prepare_bundle(
            content_only,
            install_deps=False,
            source_resolver=lambda module, source: module_source(config, False, module, source, components),
        )
    assert [row["module"] for row in prepared.mount_plan["hooks"]] == ["hooks-approval"]


def test_packaged_worker_command_and_environment_exclude_user_site_packages(tmp_path):
    """Packaged workers must ignore ~/.local user site-packages (no shadowing packaged Core)."""
    from amplifier_web.runtime import RuntimeManager

    payload, _uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    env = runtime.environment()
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"

    command = RuntimeManager()._command(None, home=tmp_path / "home", packaged=runtime)
    assert command[:3] == [str(runtime.python), "-B", "-s"]
    assert command[3].endswith("runtime_worker.py")

    # Prove -s + PYTHONNOUSERSITE=1 prevents a shadowed package in PYTHONUSERBASE from loading.
    userbase = tmp_path / "userbase"
    shadow_dir = userbase / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    shadow_pkg = shadow_dir / "shadowed_packaged_only_probe"
    shadow_pkg.mkdir(parents=True)
    (shadow_pkg / "__init__.py").write_text("SHADOWED = True\n")
    child_env = {**os.environ, "PYTHONUSERBASE": str(userbase), "PYTHONNOUSERSITE": env["PYTHONNOUSERSITE"]}
    result = subprocess.run(
        [sys.executable, "-B", "-s", "-c",
         "import importlib.util, json, site, sys; "
         "print(json.dumps({'enable_user_site': site.ENABLE_USER_SITE, "
         "'found': importlib.util.find_spec('shadowed_packaged_only_probe') is not None}))"],
        env=child_env, capture_output=True, text=True, check=True, timeout=30,
    )
    observed = json.loads(result.stdout)
    assert observed == {"enable_user_site": False, "found": False}


def _packaged_sub_module_payload(payload_dir, *, revision="a" * 40, source_id="b" * 24,
                                 uri="git+https://github.com/example/packaged-example@main"):
    """Build a sealed consumer payload with a subdirectory module package."""
    payload = Path(payload_dir)
    root = payload / f"runtime/sources/{source_id}"
    mod_dir = root / "modules/tool-demo"
    mod_dir.mkdir(parents=True)
    (mod_dir / "pyproject.toml").write_text(
        '[project]\nname="packaged-tool-demo"\nversion="1.0.0"\ndependencies=[]\n')
    (mod_dir / "__init__.py").write_text('VALUE = "packaged"\n')
    wheel = {"name": "packaged-tool-demo", "version": "1.0.0", "sha256": "c" * 64}
    (payload / "runtime/sources.json").write_text(json.dumps({
        "schema_version": 1,
        "sources": [{
            "uri": uri,
            "revision": "b" * 40,
            "root": root.relative_to(payload).as_posix(),
            "packages": [{
                "path": "modules/tool-demo",
                "name": wheel["name"],
                "version": wheel["version"],
                "wheel_sha256": wheel["sha256"],
            }],
        }],
    }))
    python = payload / "python/bin/python3.13"
    python.parent.mkdir(parents=True)
    python.write_text("private interpreter fixture, never invoked\n")
    python.chmod(0o755)
    site = payload / "python/lib/python3.13/site-packages"
    site.mkdir(parents=True)
    (site / "host_component").mkdir()
    (site / "host_component/__init__.py").write_text("# host-selected component fixture\n")
    files = []
    for path in sorted(payload.rglob("*")):
        if path.is_file():
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            path.chmod(mode)
            files.append({
                "path": path.relative_to(payload).as_posix(),
                "size": path.stat().st_size,
                "mode": mode,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
    manifest = {
        "schema_version": 1,
        "product": "amplifier-unified",
        "version": "1.0.0",
        "source": revision,
        "target": "linux-aarch64",
        "python": "python/bin/python3.13",
        "files": files,
        "runtime": {
            "schema_version": 1,
            "sources": "runtime/sources.json",
            "profiles": ["work"],
            "local_roots": [site.relative_to(payload).as_posix()],
        },
        "build_inputs": {"wheels": [wheel]},
    }
    (payload / "bundle.json").write_text(json.dumps(manifest))
    return payload, root, mod_dir, site / "host_component", manifest_digest(payload), uri


def _write_validated(gen_dir, *, revision, generation, manifest_sha):
    (Path(gen_dir) / "validated.json").write_text(json.dumps({
        "revision": revision,
        "generation": generation,
        "version": "1.0.0",
        "consumerBundle": {"manifestSha256": manifest_sha, "target": "linux-aarch64"},
    }))


@pytest.mark.parametrize("layout", ["env", "applications", "compact"])
def test_portable_module_sources_normalizes_packaged_runtime_layouts(tmp_path, monkeypatch, layout):
    """Packaged runtime source paths convert to canonical git+ URIs across all layouts."""
    from amplifier_web import consumer_runtime
    from amplifier_web.host.components import portable_module_sources

    # Include a space in the home path to verify percent-encoded file:// URIs work.
    home = tmp_path / "my app home"
    home.mkdir()
    rev, gen = "a" * 40, "1" * 32
    if layout == "env":
        payload_dir = tmp_path / "standalone payload"
    elif layout == "applications":
        payload_dir = home / "updates/applications" / rev / gen / "payload"
    else:
        payload_dir = home / "updates/a" / gen / "payload"

    payload, root, mod_dir, host_pkg, sha, uri = _packaged_sub_module_payload(payload_dir, revision=rev)
    if layout == "env":
        monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload))
        monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", sha)
    else:
        monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
        monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
        _write_validated(payload.parent, revision=rev, generation=gen, manifest_sha=sha)

    loads, verified = [], []
    original_load = consumer_runtime._load_runtime_for_worker
    original_verify = consumer_runtime.PackagedRuntime._verify_tree

    def counted_load(*args, **kwargs):
        loads.append(args[0])
        return original_load(*args, **kwargs)

    def counted_verify(self, target):
        verified.append(target)
        return original_verify(self, target)

    monkeypatch.setattr(consumer_runtime, "_load_runtime_for_worker", counted_load)
    monkeypatch.setattr(consumer_runtime.PackagedRuntime, "_verify_tree", counted_verify)
    plan = {
        "tools": [
            {"module": "tool-demo", "source": str(mod_dir)},
            {"module": "tool-demo-file-uri", "source": root.as_uri() + "#subdirectory=modules/tool-demo"},
            {"module": "tool-root", "source": str(root)},
            {"module": "tool-host", "source": str(host_pkg)},
        ],
        "agents": {
            "specialist": {
                "tools": [{"module": "tool-demo", "source": str(mod_dir)}],
            },
        },
    }
    converted = portable_module_sources(plan, home)
    assert converted["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"
    assert converted["tools"][1]["source"] == uri + "#subdirectory=modules/tool-demo"
    assert converted["tools"][2]["source"] == uri
    assert converted["tools"][3]["source"] == str(host_pkg)
    assert converted["agents"]["specialist"]["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"
    assert loads == [payload.resolve()]
    # Native path and file:// URI spellings for mod_dir share one subtree verification.
    assert verified == [mod_dir, root]


def test_normalized_local_path_handles_file_uris_encoding_and_rejects_remote_or_traversal(tmp_path):
    """file:// URIs unquote paths, strip Windows drive slashes, and reject remote hosts or traversal."""
    from amplifier_web.host.components import _normalized_local_path

    base = tmp_path / "my app"
    assert _normalized_local_path("file://evil.invalid/tmp/x") is None
    assert _normalized_local_path(f"{base.as_uri()}/a/../b", reject_traversal=True) is None
    assert _normalized_local_path(f"{base.as_uri()}#subdirectory=a/../b", reject_traversal=True) is None
    parsed = _normalized_local_path(f"{base.as_uri()}#subdirectory=modules/tool%20demo", reject_traversal=True)
    assert parsed == base / "modules" / "tool demo"
    # Windows drive-letter stripping is handled via Foundation's strip_uri_drive_prefix.
    from amplifier_foundation.paths.resolution import strip_uri_drive_prefix
    assert strip_uri_drive_prefix("/C:/Users/me/my app") == "C:/Users/me/my app"


@pytest.mark.parametrize("tamper", [
    "tampered-file", "extra-file", "missing-file", "hardlink", "empty-untracked-dir",
    "missing-validated", "sha-mismatch", "revision-mismatch",
    "compact-revision-mismatch", "compact-version-mismatch", "compact-target-mismatch",
    "symlink-in-root", "symlink-valid-id", "parent-traversal",
])
def test_portable_module_sources_never_guesses_on_unverified_packaged_sources(tmp_path, monkeypatch, tamper):
    """Unverified, modified, hardlinked, or symlinked packaged paths stay verbatim with no cross-call cache."""
    from amplifier_web.host.components import portable_module_sources

    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
    home = tmp_path / "home"
    rev, gen = "a" * 40, "1" * 32
    is_compact = tamper.startswith("compact-")
    payload_dir = (home / "updates/a" / gen / "payload" if is_compact
                   else home / "updates/applications" / rev / gen / "payload")
    payload, root, mod_dir, _host_pkg, sha, uri = _packaged_sub_module_payload(payload_dir, revision=rev)
    _write_validated(payload.parent, revision=rev, generation=gen, manifest_sha=sha)

    # Confirm clean baseline converts first (and that no cross-call cache hides later tampering).
    baseline = {"tools": [{"module": "tool-demo", "source": str(mod_dir)}]}
    assert portable_module_sources(baseline, home)["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"

    source = str(mod_dir)
    if tamper == "tampered-file":
        (mod_dir / "__init__.py").write_text('VALUE = "tampered"\n')
    elif tamper == "extra-file":
        (mod_dir / "extra.py").write_text("EXTRA = True\n")
    elif tamper == "missing-file":
        (mod_dir / "__init__.py").unlink()
    elif tamper == "hardlink":
        os.link(mod_dir / "__init__.py", tmp_path / "outside-hardlink.py")
    elif tamper == "empty-untracked-dir":
        untracked = root / "modules/untracked"
        untracked.mkdir()
        source = str(untracked)
    elif tamper == "missing-validated":
        (payload.parent / "validated.json").unlink()
    elif tamper == "sha-mismatch":
        _write_validated(payload.parent, revision=rev, generation=gen, manifest_sha="0" * 64)
    elif tamper in {"revision-mismatch", "compact-revision-mismatch"}:
        _write_validated(payload.parent, revision="f" * 40, generation=gen, manifest_sha=sha)
    elif tamper == "compact-version-mismatch":
        receipt = json.loads((payload.parent / "validated.json").read_text())
        receipt["version"] = "9.9.9"
        (payload.parent / "validated.json").write_text(json.dumps(receipt))
    elif tamper == "compact-target-mismatch":
        receipt = json.loads((payload.parent / "validated.json").read_text())
        receipt["consumerBundle"]["target"] = "windows-x86_64"
        (payload.parent / "validated.json").write_text(json.dumps(receipt))
    elif tamper == "symlink-in-root":
        link = root / "modules/link-demo"
        link.symlink_to(mod_dir, target_is_directory=True)
        source = str(link)
    elif tamper == "symlink-valid-id":
        alias = root.parent / ("f" * 24)
        alias.symlink_to(root, target_is_directory=True)
        source = str(alias / "modules/tool-demo")
    elif tamper == "parent-traversal":
        alias = root.parent / "alias"
        alias.symlink_to(root, target_is_directory=True)
        source = f"{alias}/../{root.name}/modules/tool-demo"

    plan = {"tools": [{"module": "tool-demo", "source": source}]}
    assert portable_module_sources(plan, home) == plan


@pytest.mark.parametrize("recovery", [False, True])
async def test_fork_and_recovery_from_packaged_release_survive_app_update(tmp_path, monkeypatch, recovery):
    """Recovered/forked chats store portable git+ URIs and prepare cleanly after updating releases."""
    import shutil
    from amplifier_foundation import Bundle
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.session_store import fork_session

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    rev1, gen1 = "a" * 40, "1" * 32
    rev2, gen2 = "e" * 40, "2" * 32
    payload1, _r1, mod1, _h1, sha1, uri = _packaged_sub_module_payload(
        home / "updates/applications" / rev1 / gen1 / "payload", revision=rev1, source_id="b" * 24)
    _write_validated(payload1.parent, revision=rev1, generation=gen1, manifest_sha=sha1)
    payload2, _r2, _mod2, _h2, sha2, _uri2 = _packaged_sub_module_payload(
        home / "updates/applications" / rev2 / gen2 / "payload", revision=rev2, source_id="d" * 24)
    _write_validated(payload2.parent, revision=rev2, generation=gen2, manifest_sha=sha2)

    store = SessionStore.for_app(home, workspace)
    store.save("origin", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
               {"bundle_name": "work"}, preserve_system=True)
    origin_dir = home / "sessions/origin"
    origin_dir.mkdir(parents=True)
    (origin_dir / "effective-configuration.json").write_text(json.dumps({
        "tools": [{"module": "tool-demo", "source": str(mod1)}],
    }))
    src = {
        "id": "origin", "status": "idle", "workspace": str(workspace), "bundle": "work",
        "messages": [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"}],
    }
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
    fork_session(home, src, "child", recovery=recovery)

    saved = json.loads((home / "sessions/child/configuration.json").read_text())
    assert saved["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"
    assert "updates/applications/" not in json.dumps(saved)

    # Remove Release 1 entirely and prepare the recovered/forked plan under Release 2.
    shutil.rmtree(home / "updates/applications" / rev1)
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload2))
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", sha2)
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    with source_scope():
        prepared = await prepare_bundle(
            Bundle(name="work", version="1.0.0", tools=saved["tools"]),
            source_home=home,
            install_deps=False,
        )
    assert prepared.mount_plan["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"


async def test_prepare_bundle_active_retired_and_deleted_packaged_sources(tmp_path, monkeypatch):
    """Active paths stay physically pinned; retained retired paths migrate; deleted paths fail closed."""
    import shutil
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web.host.components import prepare_bundle

    home = tmp_path / "home"
    rev1, gen1 = "a" * 40, "1" * 32
    rev2, gen2 = "e" * 40, "2" * 32
    payload1, _r1, mod1, _h1, sha1, uri = _packaged_sub_module_payload(
        home / "updates/applications" / rev1 / gen1 / "payload", revision=rev1, source_id="b" * 24)
    _write_validated(payload1.parent, revision=rev1, generation=gen1, manifest_sha=sha1)
    payload2, _r2, mod2, _h2, sha2, _uri2 = _packaged_sub_module_payload(
        home / "updates/applications" / rev2 / gen2 / "payload", revision=rev2, source_id="d" * 24)
    _write_validated(payload2.parent, revision=rev2, generation=gen2, manifest_sha=sha2)

    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload2))
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", sha2)
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    expected_uri = uri + "#subdirectory=modules/tool-demo"

    # 1. Active-release path: mount_plan stores portable URI, resolver receives physical path.
    seen_active = []
    with source_scope():
        prepared_active = await prepare_bundle(
            Bundle(name="work", version="1.0.0", tools=[{"module": "tool-demo", "source": str(mod2)}]),
            source_home=home,
            install_deps=False,
            source_resolver=lambda module, src: (seen_active.append((module, src)), src)[1],
        )
    assert prepared_active.mount_plan["tools"][0]["source"] == expected_uri
    assert seen_active == [("tool-demo", str(mod2))]

    # 2. Retained retired-release path: not pinned back to Release 1; resolver receives portable URI.
    seen_retired = []
    with source_scope():
        prepared_retired = await prepare_bundle(
            Bundle(name="work", version="1.0.0", tools=[{"module": "tool-demo", "source": str(mod1)}]),
            source_home=home,
            install_deps=False,
            source_resolver=lambda module, src: (seen_retired.append((module, src)), src)[1],
        )
    assert prepared_retired.mount_plan["tools"][0]["source"] == expected_uri
    assert seen_retired == [("tool-demo", expected_uri)]

    # 3. Deleted retired-release path: cannot verify provenance, fails closed with SourceResolutionDenied.
    shutil.rmtree(home / "updates/applications" / rev1)
    with source_scope():
        with pytest.raises(SourceResolutionDenied, match="outside the selected release"):
            await prepare_bundle(
                Bundle(name="work", version="1.0.0", tools=[{"module": "tool-demo", "source": str(mod1)}]),
                source_home=home,
                install_deps=False,
            )


@pytest.mark.parametrize("layout", ["applications", "compact"])
@pytest.mark.parametrize("gc_shape", ["removed-dir", "reclaimed-shell"])
@pytest.mark.parametrize("recovery", [False, True])
async def test_fork_and_recovery_fall_back_to_current_bundle_on_garbage_collected_release(
    tmp_path, monkeypatch, recovery, gc_shape, layout,
):
    """Fork/recovery drops stale effective-configuration.json when its packaged release was GC'd."""
    import shutil
    from amplifier_foundation import Bundle
    from amplifier_module_context_managed.boundary import BoundaryContextManager
    from amplifier_web.automatic_history import display_message, revision as history_revision
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.session_files import project_slug
    from amplifier_web.session_store import fork_session

    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    rev1, gen1 = "a" * 40, "1" * 32
    rev2, gen2 = "e" * 40, "2" * 32
    payload_dir = (home / "updates/a" / gen1 / "payload" if layout == "compact"
                   else home / "updates/applications" / rev1 / gen1 / "payload")
    payload1, root1, mod1, _h1, sha1, uri = _packaged_sub_module_payload(payload_dir, revision=rev1, source_id="b" * 24)
    _write_validated(payload1.parent, revision=rev1, generation=gen1, manifest_sha=sha1)
    payload2, _r2, _mod2, _h2, sha2, _uri2 = _packaged_sub_module_payload(
        home / "updates/applications" / rev2 / gen2 / "payload", revision=rev2, source_id="d" * 24)
    _write_validated(payload2.parent, revision=rev2, generation=gen2, manifest_sha=sha2)

    canonical = [
        {"role": "system", "content": "old release prompt"},
        {"role": "user", "content": "turn one"},
        {"role": "assistant", "content": "reply one"},
        {"role": "user", "content": "turn two"},
        {"role": "assistant", "content": "reply two"},
    ]
    store = SessionStore.for_app(home, workspace)
    store.save("origin", canonical, {"bundle_name": "work"}, preserve_system=True)
    origin_dir = home / "sessions/origin"
    origin_dir.mkdir(parents=True)
    ctx_config = {"engine": "boundary", "durable_checkpoints": True}
    (origin_dir / "effective-configuration.json").write_text(json.dumps({
        "session": {"context": {"module": "context-managed", "config": ctx_config}},
        "tools": [
            {"module": "tool-demo", "source": str(mod1)},
            {"module": "tool-portable", "source": uri},
            {"module": "tool-skills", "config": {"skills": [str(root1 / "skills")]}},
        ],
    }))
    (origin_dir / "control-state.json").write_text(json.dumps({
        "selection": {"provider": "openai", "model": "gpt-5"},
        "configurator": {"disabled": {"tools": ["tool-extra"]}},
        "configurationCheckpoint": {"operationId": "op-old"},
    }))
    # Build a genuinely restorable boundary context checkpoint.
    identity = {"provider": "openai", "model": "gpt-5"}
    manager = BoundaryContextManager(ctx_config)
    manager.messages = list(canonical)
    manager.summary = (3, "Accepted summary of turn one.")
    manager.summary_identity = identity
    record = manager.export_checkpoint(identity)
    assert record is not None
    (origin_dir / "context-checkpoint.json").write_text(json.dumps(record))

    src = {
        "id": "origin", "status": "idle", "workspace": str(workspace), "bundle": "work",
        "nativeProject": project_slug(workspace),
        "selection": {"provider": "openai", "model": "gpt-5"},
    }
    src["nativeRevision"] = history_revision(src)
    src["messages"] = [view for i, row in enumerate(canonical)
                       if (view := display_message(row, i, src, include_internal=True)) is not None]

    # Positive control: while Release 1 is still present, plain fork retains the checkpoint and does not fall back.
    if not recovery and gc_shape == "reclaimed-shell":
        retained = fork_session(home, src, "retained-child", recovery=False)
        assert "configurationFallback" not in retained
        assert retained["forkContinuity"]["status"] == "checkpoint-retained"
        assert (home / "sessions/retained-child/context-checkpoint.json").is_file()
        assert (home / "sessions/retained-child/configuration.json").is_file()

    # Garbage-collect Release 1 (either full dir removal or application_retention's reclaimed shell).
    if gc_shape == "reclaimed-shell":
        shutil.rmtree(payload1)
        assert (payload1.parent / "validated.json").is_file()
    else:
        shutil.rmtree(payload1.parent if layout == "compact" else home / "updates/applications" / rev1)

    result = fork_session(home, src, "child", recovery=recovery)

    target_dir = home / "sessions/child"
    assert result["configurationFallback"] == "current-bundle"
    assert result["forkContinuity"]["status"] == "originals-only"
    assert not (target_dir / "configuration.json").exists()
    assert not (target_dir / "context-checkpoint.json").exists()
    control = json.loads((target_dir / "control-state.json").read_text())
    assert control["selection"] == {"provider": "openai", "model": "gpt-5"}
    assert control["configurator"]["disabled"]["tools"] == ["tool-extra"]
    assert control["configurationCheckpoint"] is None

    # Transcript anchors stay in sync after stripping system rows, allowing follow-up partial forks.
    saved_messages, _ = store.load("child")
    assert all(m.get("role") != "system" for m in saved_messages)
    assert result["forkTranscript"]["messageCount"] == len(saved_messages)
    for view in result["messages"]:
        idx = view["nativeIndex"]
        assert saved_messages[idx]["role"] == view["role"]
        assert saved_messages[idx]["content"] == view["text"]
    child_src = {**src, **result, "id": "child"}
    followup = fork_session(home, child_src, "grandchild", turn=1)
    assert len(followup["messages"]) == 2

    # Fallback child starts cleanly from Release 2's current bundle under restricted source_scope.
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload2))
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", sha2)
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    with source_scope():
        prepared = await prepare_bundle(
            Bundle(name="work", version="1.0.0", tools=[{"module": "tool-demo", "source": uri + "#subdirectory=modules/tool-demo"}]),
            source_home=home,
            install_deps=False,
        )
    assert prepared.mount_plan["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"


@pytest.mark.parametrize("case,recovery", [
    ("explicit-configuration-override", False),
    ("explicit-configuration-override", True),
    ("present-tampered-release", False),
    ("present-tampered-release", True),
    ("present-missing-validated", True),
    ("mixed-external-local", False),
    ("mixed-external-local", True),
    ("mixed-relative-local", True),
    ("mixed-git-file", True),
    ("malformed-file-uri", True),
    ("symlink-generation", True),
    ("symlink-revision", True),
    ("symlink-payload", True),
    ("file-ancestor", True),
    ("unreadable-ancestor", True),
    ("parent-traversal", True),
])
async def test_fork_and_recovery_never_fallback_on_explicit_override_tampered_or_external_sources(
    tmp_path, monkeypatch, case, recovery,
):
    """Explicit overrides, tampered/present releases, symlinks, unreadable dirs, and external sources stay fail-closed."""
    import shutil
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.session_store import fork_session

    if case == "unreadable-ancestor" and (os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0):
        pytest.skip("POSIX non-root chmod 000 permission check")

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    rev1, gen1 = "a" * 40, "1" * 32
    rev2, gen2 = "e" * 40, "2" * 32
    payload1, root1, mod1, _h1, sha1, _uri1 = _packaged_sub_module_payload(
        home / "updates/applications" / rev1 / gen1 / "payload", revision=rev1, source_id="b" * 24)
    _write_validated(payload1.parent, revision=rev1, generation=gen1, manifest_sha=sha1)
    payload2, _r2, _mod2, _h2, sha2, _uri2 = _packaged_sub_module_payload(
        home / "updates/applications" / rev2 / gen2 / "payload", revision=rev2, source_id="d" * 24)
    _write_validated(payload2.parent, revision=rev2, generation=gen2, manifest_sha=sha2)

    tools = [{"module": "tool-demo", "source": str(mod1)}]
    store = SessionStore.for_app(home, workspace)
    store.save("origin", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
               {"bundle_name": "work"}, preserve_system=True)
    origin_dir = home / "sessions/origin"
    origin_dir.mkdir(parents=True)
    locked_dir = None

    try:
        if case == "explicit-configuration-override":
            shutil.rmtree(home / "updates/applications" / rev1)
            (origin_dir / "configuration.json").write_text(json.dumps({"tools": tools}))
        elif case == "present-tampered-release":
            (mod1 / "__init__.py").write_text('VALUE = "tampered"\n')
        elif case == "present-missing-validated":
            (payload1.parent / "validated.json").unlink()
        elif case == "mixed-external-local":
            shutil.rmtree(home / "updates/applications" / rev1)
            external = tmp_path / "custom-local-tool"
            external.mkdir()
            tools.append({"module": "tool-custom", "source": str(external)})
        elif case == "mixed-relative-local":
            shutil.rmtree(home / "updates/applications" / rev1)
            tools.append({"module": "tool-custom", "source": "./local-tool"})
        elif case == "mixed-git-file":
            shutil.rmtree(home / "updates/applications" / rev1)
            tools.append({"module": "tool-custom", "source": f"git+{(tmp_path / 'repo').as_uri()}@main"})
        elif case == "malformed-file-uri":
            shutil.rmtree(home / "updates/applications" / rev1)
            tools.append({"module": "tool-custom", "source": "file://[bad"})
        elif case == "symlink-generation":
            gen_dir = payload1.parent
            shutil.rmtree(gen_dir)
            gen_dir.symlink_to(tmp_path / "missing-target", target_is_directory=True)
        elif case == "symlink-revision":
            rev_dir = home / "updates/applications" / rev1
            shutil.rmtree(rev_dir)
            rev_dir.symlink_to(tmp_path / "missing-target", target_is_directory=True)
        elif case == "symlink-payload":
            shutil.rmtree(payload1)
            payload1.symlink_to(tmp_path / "missing-target", target_is_directory=True)
        elif case == "file-ancestor":
            rev_dir = home / "updates/applications" / rev1
            shutil.rmtree(rev_dir)
            rev_dir.write_text("not a directory")
        elif case == "unreadable-ancestor":
            shutil.rmtree(payload1)
            locked_dir = payload1.parent
            locked_dir.chmod(0)
        elif case == "parent-traversal":
            shutil.rmtree(home / "updates/applications" / rev1)
            tools = [{"module": "tool-demo", "source": f"{root1}/../{root1.name}/modules/tool-demo"}]

        (origin_dir / "effective-configuration.json").write_text(json.dumps({"tools": tools}))
        src = {
            "id": "origin", "status": "idle", "workspace": str(workspace), "bundle": "work",
            "messages": [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"}],
        }
        monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
        monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
        result = fork_session(home, src, "child", recovery=recovery)

        assert "configurationFallback" not in result
        saved_path = home / "sessions/child/configuration.json"
        assert saved_path.is_file()
        saved = json.loads(saved_path.read_text())
        assert saved["tools"] == tools

        # Preparing the saved plan under Release 2 still fails closed with SourceResolutionDenied.
        monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload2))
        monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", sha2)
        monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
        with source_scope():
            with pytest.raises(SourceResolutionDenied):
                await prepare_bundle(
                    Bundle(name="work", version="1.0.0", tools=saved["tools"]),
                    source_home=home,
                    install_deps=False,
                )
    finally:
        if locked_dir is not None:
            locked_dir.chmod(0o700)


@pytest.mark.parametrize("raw, expected", [
    ("\\\\?\\C:\\Users\\alice\\payload", "C:\\Users\\alice\\payload"),
    ("\\\\?\\d:\\short", "d:\\short"),
    ("\\\\?\\UNC\\server\\share\\payload", "\\\\server\\share\\payload"),
    ("\\\\?\\Volume{12345678-1234-1234-1234-1234567890ab}\\payload",
     "\\\\?\\Volume{12345678-1234-1234-1234-1234567890ab}\\payload"),
    ("\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\payload",
     "\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\payload"),
    ("\\\\?\\C:relative", "\\\\?\\C:relative"),
    ("C:\\Users\\alice\\payload", "C:\\Users\\alice\\payload"),
    ("/home/alice/payload", "/home/alice/payload"),
])
def test_strip_windows_io_prefix_only_strips_drive_and_unc(raw, expected):
    from amplifier_web.consumer_runtime import _strip_windows_io_prefix

    assert _strip_windows_io_prefix(raw) == expected


def test_runtime_verification_routes_io_through_io_path_and_fails_closed_on_walk_error(
        tmp_path, monkeypatch):
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web import consumer_bundles, consumer_runtime

    payload, uri = bundle(tmp_path)
    digest = manifest_digest(payload)

    seen = []
    real_io_path = consumer_bundles._io_path

    def record_io_path(path):
        seen.append(Path(path))
        return real_io_path(path)

    monkeypatch.setattr(consumer_runtime, "_io_path", record_io_path)
    monkeypatch.setattr(consumer_bundles, "_io_path", record_io_path)

    runtime = consumer_runtime._load_runtime_for_worker(payload, expected_sha256=digest)
    source_root = payload / runtime.sources[0]["root"]
    site_root = payload / "python/lib/python3.13/site-packages"
    assert payload / "runtime/sources.json" in seen
    assert source_root in seen
    assert site_root in seen

    seen.clear()
    admitted = runtime.admit(uri, base_path=tmp_path)
    assert admitted.active_path == source_root
    assert source_root in seen

    seen.clear()
    host_bundle = site_root / "host_component/behaviors/resource.yaml"
    admitted_local = runtime.admit(host_bundle.as_uri(), base_path=tmp_path)
    assert admitted_local.active_path == host_bundle
    assert site_root / "host_component" in seen

    def failing_walk(top, *, followlinks=False, onerror=None):
        if onerror is not None:
            onerror(PermissionError(13, "Simulated unreadable subtree", str(top)))
        return iter(())

    monkeypatch.setattr(consumer_runtime.os, "walk", failing_walk)
    with pytest.raises(SourceResolutionDenied, match="Simulated unreadable subtree"):
        runtime.admit(uri, base_path=tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="Real Windows long-path I/O requires native Windows")
def test_windows_long_paths_off_runtime_admission_and_tamper_detection(tmp_path):
    import _winapi
    import shutil
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web.consumer_runtime import _load_runtime_for_worker

    def native(path: Path) -> Path:
        return Path("\\\\?\\" + str(path.absolute()))

    # Establish that LongPathsEnabled=0 is enforced in this process.
    control_parent = tmp_path / "rt-lp-control"
    while len(str(control_parent)) < 270:
        control_parent /= "nested-control-dir"
    native(control_parent).mkdir(parents=True)
    try:
        control_file = control_parent / "control.bin"
        native(control_file).write_bytes(b"long-path control")
        try:
            control_file.read_bytes()
        except OSError as error:
            assert error.winerror in (3, 206) or error.errno == 2, error
        else:
            reason = "This Windows process accepts ordinary paths over 260 characters"
            if os.environ.get("AMPLIFIER_REQUIRE_LONG_PATHS_OFF") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
    finally:
        shutil.rmtree(native(tmp_path / "rt-lp-control"))

    def make_windows_payload(payload_dir: Path, *, deep_suffix: str) -> tuple[str, str, Path, Path]:
        source_rel = "runtime/sources/" + "b" * 24
        site_rel = "python/Lib/site-packages"
        uri = "git+https://github.com/example/packaged-example@main"
        wheel = {"name": "packaged-example", "version": "1.0.0", "sha256": "c" * 64}
        deep_source_rel = f"{source_rel}/{deep_suffix}/deep_fixture.py"
        deep_site_rel = f"{site_rel}/host_component/{deep_suffix}/deep_resource.yaml"
        sources_doc = json.dumps({"schema_version": 1, "sources": [{
            "uri": uri, "revision": "b" * 40, "root": source_rel,
            "packages": [{"path": ".", "name": wheel["name"], "version": wheel["version"],
                          "wheel_sha256": wheel["sha256"]}],
        }]}).encode()
        bodies = {
            "python/python.exe": b"fixture interpreter, never invoked\n",
            "runtime/sources.json": sources_doc,
            f"{source_rel}/pyproject.toml": b'[project]\nname="packaged-example"\nversion="1.0.0"\ndependencies=[]\n',
            f"{source_rel}/bundle.md": b"---\nbundle:\n  name: packaged-example\n  version: 1.0.0\n---\nIncluded.\n",
            f"{source_rel}/packaged_example/__init__.py": b'VALUE = "ok"\n',
            deep_source_rel: b"DEEP_FIXTURE = True\n",
            f"{site_rel}/host_component/__init__.py": b"# host component\n",
            f"{site_rel}/host_component/bundle.yaml": b"bundle: {name: shipped}\n",
            deep_site_rel: b"bundle: {name: deep-resource, namespace_root: '..'}\n",
        }
        files = []
        for rel, body in sorted(bodies.items()):
            target = payload_dir / rel
            native(target.parent).mkdir(parents=True, exist_ok=True)
            native(target).write_bytes(body)
            files.append({
                "path": rel,
                "size": len(body),
                "mode": 0o644,
                "sha256": hashlib.sha256(body).hexdigest(),
            })
        manifest = {
            "schema_version": 1, "product": "amplifier-unified", "version": "0.145.15",
            "source": "a" * 40, "target": "windows-x86_64", "python": "python/python.exe",
            "files": files,
            "runtime": {"schema_version": 1, "sources": "runtime/sources.json",
                        "profiles": ["work"], "local_roots": [site_rel]},
            "build_inputs": {"wheels": [wheel]},
        }
        native(payload_dir / "bundle.json").write_bytes(json.dumps(manifest).encode())
        return uri, source_rel, payload_dir / deep_source_rel, payload_dir / deep_site_rel

    # Case A: short payload root (< 160 chars) with deep descendants >= 280 chars (real 0.145.15 shape).
    short_root = tmp_path.resolve(strict=True) / "a" / "payload"
    deep_segments = "/".join(f"nested-segment-{i:02d}" for i in range(12))
    junction_path = None
    try:
        uri, source_rel, deep_source_file, deep_site_file = make_windows_payload(
            short_root, deep_suffix=deep_segments,
        )
        assert len(str(short_root)) < 160
        assert len(str(deep_source_file)) >= 280
        assert len(str(deep_site_file)) >= 280
        # Confirm ordinary Win32 APIs cannot see or read the deep file.
        assert not deep_source_file.is_file()
        with pytest.raises(OSError):
            deep_source_file.read_bytes()

        digest = manifest_digest(short_root)
        runtime = load_runtime(short_root, expected_sha256=digest)
        worker_runtime = _load_runtime_for_worker(short_root, expected_sha256=digest)
        source_root = short_root / source_rel
        site_component = short_root / "python/Lib/site-packages/host_component"

        # 1. git+ root admission verifies the full tree including >= 280-char files.
        admitted = worker_runtime.admit(uri, base_path=tmp_path)
        assert admitted.active_path == source_root
        assert admitted.source_root == source_root
        assert not str(admitted.active_path).startswith("\\\\?\\")
        assert admitted.active_path.as_uri().startswith("file:///")

        # 2. git+ deep #subdirectory pointing directly at a >= 280-char file.
        deep_sub = f"{deep_segments}/deep_fixture.py"
        admitted_deep = runtime.admit(f"{uri}#subdirectory={deep_sub}", base_path=tmp_path)
        assert admitted_deep.active_path == deep_source_file
        assert admitted_deep.source_root == source_root
        assert not str(admitted_deep.active_path).startswith("\\\\?\\")
        assert admitted_deep.active_path.as_uri().startswith("file:///")

        # 3. file:// URI containing '..' that resolves onto a >= 280-char packaged file.
        traversal_uri = f"{source_root.as_uri()}/packaged_example/../{deep_sub}"
        admitted_traversal = worker_runtime.admit(traversal_uri, base_path=tmp_path)
        assert admitted_traversal.active_path == deep_source_file
        assert admitted_traversal.source_root == source_root
        assert not str(admitted_traversal.active_path).startswith("\\\\?\\")

        # 4. file:// URI into packaged site-packages with >= 280-char member preserves namespace root.
        site_uri = f"{site_component.as_uri()}#subdirectory={deep_segments}/deep_resource.yaml"
        admitted_site = worker_runtime.admit(site_uri, base_path=tmp_path)
        assert admitted_site.active_path == deep_site_file
        assert admitted_site.source_root == site_component
        assert not str(admitted_site.active_path).startswith("\\\\?\\")
        assert admitted_site.source_root.as_uri().startswith("file:///")

        # 5. Tamper detection on the >= 280-char file: same-size byte modification.
        original_bytes = native(deep_source_file).read_bytes()
        native(deep_source_file).write_bytes(b"!" + original_bytes[1:])
        with pytest.raises(SourceResolutionDenied, match="bytes changed"):
            worker_runtime.admit(uri, base_path=tmp_path)
        native(deep_source_file).write_bytes(original_bytes)

        # 6. Tamper detection: unlisted extra file beside the >= 280-char file.
        extra_file = deep_source_file.parent / "unlisted.txt"
        native(extra_file).write_bytes(b"extra")
        with pytest.raises(SourceResolutionDenied, match="inventory changed"):
            worker_runtime.admit(uri, base_path=tmp_path)
        native(extra_file).unlink()

        # 7. Tamper detection: missing >= 280-char file.
        native(deep_source_file).unlink()
        with pytest.raises(SourceResolutionDenied, match="incomplete"):
            worker_runtime.admit(uri, base_path=tmp_path)
        native(deep_source_file).write_bytes(original_bytes)

        # 8. Directory junction inside the source tree must be denied.
        junction_target = tmp_path / "junction-target"
        junction_target.mkdir()
        junction_path = source_root / "linked-dir"
        _winapi.CreateJunction(str(junction_target), str(junction_path))
        with pytest.raises(SourceResolutionDenied, match="link"):
            worker_runtime.admit(uri, base_path=tmp_path)
        os.rmdir(junction_path)
        junction_path = None
    finally:
        if junction_path is not None and junction_path.exists():
            os.rmdir(junction_path)
        if native(tmp_path.resolve(strict=True) / "a").exists():
            shutil.rmtree(native(tmp_path.resolve(strict=True) / "a"))

    # Case B: deep payload root (> 250 chars) so runtime/sources.json and source root exceed 260 chars.
    deep_parent = tmp_path.resolve(strict=True) / "deep-root"
    while len(str(deep_parent)) < 255:
        deep_parent /= "nested-payload-root"
    deep_payload = deep_parent / "payload"
    try:
        uri, source_rel, deep_source_file, _ = make_windows_payload(
            deep_payload, deep_suffix="sub",
        )
        assert len(str(deep_payload / "runtime/sources.json")) >= 260
        assert len(str(deep_payload / source_rel)) >= 260
        deep_digest = manifest_digest(deep_payload)
        deep_runtime = _load_runtime_for_worker(deep_payload, expected_sha256=deep_digest)
        admitted = deep_runtime.admit(uri, base_path=tmp_path)
        assert admitted.active_path == deep_payload / source_rel
        assert not str(admitted.active_path).startswith("\\\\?\\")
    finally:
        if native(tmp_path.resolve(strict=True) / "deep-root").exists():
            shutil.rmtree(native(tmp_path.resolve(strict=True) / "deep-root"))


def test_windows_path_length_and_long_path_decision_boundaries():
    """Verify UTF-16 MAX_PATH arithmetic and exact subtree boundaries without mutating os.name."""
    from amplifier_web.consumer_runtime import (
        _WINDOWS_DIR_MAX_PATH,
        _WINDOWS_MAX_PATH,
        _requires_windows_long_path,
        _strip_windows_io_prefix,
        _windows_path_length,
    )

    assert _WINDOWS_MAX_PATH == 260
    assert _WINDOWS_DIR_MAX_PATH == 248
    # ASCII: 1 UTF-16 code unit per character; non-BMP (surrogate pair): 2 UTF-16 code units.
    assert _windows_path_length("C:\\Users\\charl") == 14
    assert _windows_path_length("C:\\Users\\\U0001f600") == 11  # 9 ASCII + 2 UTF-16 units

    # Exact 259 vs 260 file boundary (ASCII).
    folder = "C:\\Users\\charl\\AppData\\Local\\Amplifier\\app\\updates\\a\\" + "a" * 32 + "\\payload"
    source_root = "runtime/sources/" + "b" * 24
    mod_rel = f"{source_root}/modules/tool-x"
    sibling_rel = f"{source_root}/modules/tool-x-y"
    # len(folder) = 93 -> base + "\\" = 94; target member len = 259 - 94 = 165 vs 166.
    assert _windows_path_length(folder) == 93
    prefix_len = len(mod_rel) + 1
    file_259 = f"{mod_rel}/{'a' * (165 - prefix_len)}"
    file_260 = f"{mod_rel}/{'a' * (166 - prefix_len)}"
    assert _windows_path_length(folder) + 1 + _windows_path_length(file_259) == 259
    assert _windows_path_length(folder) + 1 + _windows_path_length(file_260) == 260

    assert not _requires_windows_long_path(folder, mod_rel, [{"path": file_259}])
    assert _requires_windows_long_path(folder, mod_rel, [{"path": file_260}])

    # Exact 259 vs 260 boundary with a supplementary Unicode character (2 UTF-16 units, 1 code point).
    unicode_folder = "C:\\Users\\\U0001f600\\" + "x" * 81  # 10 ASCII + 2 UTF-16 + 81 ASCII = 93 UTF-16 units (92 code points)
    assert len(unicode_folder) == 92 and _windows_path_length(unicode_folder) == 93
    assert not _requires_windows_long_path(unicode_folder, mod_rel, [{"path": file_259}])
    assert _requires_windows_long_path(unicode_folder, mod_rel, [{"path": file_260}])

    # Directory boundary: sibling 'tool-x-y' must NOT trigger long-path mode for 'tool-x'.
    sibling_long = f"{sibling_rel}/{'z' * 200}.py"
    assert not _requires_windows_long_path(folder, mod_rel, [{"path": file_259}, {"path": sibling_long}])
    assert _requires_windows_long_path(folder, sibling_rel, [{"path": file_259}, {"path": sibling_long}])

    # Active path itself is a file (member == active_rel) at 260 vs 259.
    assert not _requires_windows_long_path(folder, file_259, [{"path": file_259}], is_dir=False)
    assert _requires_windows_long_path(folder, file_260, [{"path": file_260}], is_dir=False)

    # Active directory reaching _WINDOWS_DIR_MAX_PATH (248) vs 247.
    dir_247 = f"{source_root}/{'d' * (247 - 94 - len(source_root) - 1)}"
    dir_248 = dir_247 + "d"
    assert _windows_path_length(folder) + 1 + _windows_path_length(dir_247) == 247
    assert _windows_path_length(folder) + 1 + _windows_path_length(dir_248) == 248
    assert not _requires_windows_long_path(folder, dir_247, [])
    assert _requires_windows_long_path(folder, dir_248, [])

    # Prefix stripping leaves device/volume namespaces intact while unwrapping drive/UNC forms.
    assert _strip_windows_io_prefix("\\\\?\\C:\\Users\\charl\\file.py") == "C:\\Users\\charl\\file.py"
    assert _strip_windows_io_prefix("\\\\?\\UNC\\server\\share\\file.py") == "\\\\server\\share\\file.py"
    assert _strip_windows_io_prefix("\\\\?\\Volume{1234}\\file.py") == "\\\\?\\Volume{1234}\\file.py"


def test_packaged_portable_source_rejects_symlink_escape_and_converts_cleanly(tmp_path, monkeypatch):
    """Portable source conversion rejects symlinks escaping payload and never emits \\\\?\\."""
    from amplifier_web.host.components import portable_module_sources

    home = tmp_path / "app"
    rev, gen = "a" * 40, "c" * 32
    payload = home / "updates" / "applications" / rev / gen / "payload"
    payload, root, mod_dir, _site_comp, digest, uri = _packaged_sub_module_payload(payload, revision=rev)
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload))
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", digest)

    plan = {"tools": [{"module": "tool-demo", "source": str(mod_dir)}]}
    converted = portable_module_sources(plan, home)
    assert converted["tools"][0]["source"] == f"{uri}#subdirectory=modules/tool-demo"
    assert "\\\\?\\" not in json.dumps(converted)

    # A symlink inside the source tree pointing outside the payload must be rejected (not converted).
    outside = tmp_path / "outside-target"
    outside.mkdir()
    link = root / "escaped-link"
    link.symlink_to(outside, target_is_directory=True)
    escaped_plan = {"tools": [{"module": "escaped", "source": str(link)}]}
    escaped_converted = portable_module_sources(escaped_plan, home)
    assert escaped_converted["tools"][0]["source"] == str(link)


def test_windows_long_paths_off_packaged_module_import_and_core_validation(tmp_path, monkeypatch):
    """Native Windows regression: packaged modules at >= 260 chars import and validate with LongPathsEnabled=0.

    Exercises real Foundation source_resolution_policy + ModuleActivator + BundleModuleResolver
    + activate_bundle_package and real Core ModuleLoader.load() at both the 38-char root shape
    (__init__.py < 260, submodule == 260) and the 59-char MAX_ROOT shape (__init__.py >= 260,
    submodule >= 280), plus portable_module_sources persistence checks.
    """
    if os.name != "nt":
        pytest.skip("Native Windows long-paths-off test")
    import asyncio
    import importlib
    import shutil
    from amplifier_core.loader import ModuleLoader
    from amplifier_foundation.bundle._prepared import BundleModuleResolver
    from amplifier_foundation.modules.activator import ModuleActivator
    from amplifier_foundation.sources.policy import (
        check_prepared_source,
        source_resolution_policy,
    )
    from amplifier_web.consumer_bundles import _io_path, manifest_digest
    from amplifier_web.consumer_runtime import _load_runtime_for_worker, load_runtime
    from amplifier_web.host.components import portable_module_sources

    def native(path: Path) -> Path:
        return _io_path(path)

    # Control: verify LongPathsEnabled is actually off AND ordinary Python import fails at 260 chars
    # (matching the real failure: __init__.py fits at 253 chars while its submodule hits 260 chars).
    control_root = tmp_path.resolve(strict=True) / "lp-mod-ctrl"
    ctrl_pkg_name = "amplifier_module_lp_ctrl_pkg"
    ctrl_sub_name = "sub_ctrl_module.py"
    ctrl_pad = max(1, 260 - len(str(control_root)) - 1 - 1 - len(ctrl_pkg_name) - 1 - len(ctrl_sub_name))
    ctrl_pkg = control_root / ("p" * ctrl_pad) / ctrl_pkg_name
    ctrl_init = ctrl_pkg / "__init__.py"
    ctrl_sub = ctrl_pkg / ctrl_sub_name
    assert len(str(ctrl_init)) < 260 and len(str(ctrl_sub)) == 260
    try:
        native(ctrl_pkg).mkdir(parents=True, exist_ok=True)
        native(ctrl_init).write_text("from .sub_ctrl_module import VALUE\n", encoding="utf-8")
        native(ctrl_sub).write_text("VALUE = 'ctrl'\n", encoding="utf-8")
        if ctrl_sub.is_file():
            reason = "Windows LongPathsEnabled is on; run in the native long-paths-off CI job"
            if os.environ.get("AMPLIFIER_REQUIRE_LONG_PATHS_OFF") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        assert ctrl_init.is_file()
        ctrl_parent = str(ctrl_pkg.parent)
        sys.path.insert(0, ctrl_parent)
        try:
            with pytest.raises(ModuleNotFoundError):
                importlib.import_module("amplifier_module_lp_ctrl_pkg")
        finally:
            if ctrl_parent in sys.path:
                sys.path.remove(ctrl_parent)
            for mod_name in [k for k in sys.modules if k.startswith("amplifier_module_lp_ctrl_pkg")]:
                sys.modules.pop(mod_name, None)
    finally:
        if native(control_root).exists():
            shutil.rmtree(native(control_root))

    def build_module_payload(payload_dir: Path, *, tag: str, pad_dir: str) -> dict:
        source_rel = "runtime/sources/" + "e" * 24
        site_rel = "python/Lib/site-packages"
        uri = f"git+https://github.com/example/ci-longpath-{tag}@main"
        deep_mod_id = f"tool-lp-deep-{tag}"
        deep_pkg = f"amplifier_module_tool_lp_deep_{tag}"
        deep_mod_rel = f"{source_rel}/modules/{pad_dir}"
        short_mod_id = f"tool-lp-short-{tag}"
        short_pkg = f"amplifier_module_tool_lp_short_{tag}"
        short_mod_rel = f"{source_rel}/m/{short_mod_id}"
        fixture_mod_id = f"tool-lp-fixture-{tag}"
        fixture_pkg = f"amplifier_module_tool_lp_fixture_{tag}"
        fixture_mod_rel = f"{source_rel}/m/{fixture_mod_id}"
        sub_bundle_rel = f"{source_rel}/sub-bundle"

        def mod_init(pkg_name: str, tool_name: str, *, import_sub: bool) -> bytes:
            body = (
                "from .sub_tool_long_name import TOOL_VALUE\n" if import_sub else "TOOL_VALUE = 'direct'\n"
            ) + (
                "__amplifier_module_type__ = 'tool'\n"
                "class _Tool:\n"
                f"    name = '{tool_name}'\n"
                "    description = 'long-path regression tool'\n"
                "    input_schema = {'type': 'object', 'properties': {}}\n"
                "    async def execute(self, input):\n"
                "        return {'value': TOOL_VALUE}\n"
                "async def mount(coordinator, config=None):\n"
                "    tool = _Tool()\n"
                "    if coordinator is not None:\n"
                "        await coordinator.mount('tools', tool, name=tool.name)\n"
                "    return tool\n"
            )
            return body.encode("utf-8")

        wheels = [
            {"name": f"amplifier-bundle-lp-{tag}", "version": "1.0.0", "sha256": "1" * 64},
            {"name": f"amplifier-sub-bundle-lp-{tag}", "version": "1.0.0", "sha256": "2" * 64},
            {"name": f"amplifier-module-{deep_mod_id}", "version": "1.0.0", "sha256": "3" * 64},
            {"name": f"amplifier-module-{short_mod_id}", "version": "1.0.0", "sha256": "4" * 64},
            {"name": f"amplifier-module-{fixture_mod_id}", "version": "1.0.0", "sha256": "5" * 64},
        ]
        packages = [
            {"path": ".", "name": wheels[0]["name"], "version": "1.0.0", "wheel_sha256": wheels[0]["sha256"]},
            {"path": "sub-bundle", "name": wheels[1]["name"], "version": "1.0.0", "wheel_sha256": wheels[1]["sha256"]},
            {"path": f"modules/{pad_dir}", "name": wheels[2]["name"], "version": "1.0.0", "wheel_sha256": wheels[2]["sha256"]},
            {"path": f"m/{short_mod_id}", "name": wheels[3]["name"], "version": "1.0.0", "wheel_sha256": wheels[3]["sha256"]},
            {"path": f"m/{fixture_mod_id}", "name": wheels[4]["name"], "version": "1.0.0", "wheel_sha256": wheels[4]["sha256"]},
        ]
        sources_doc = json.dumps({
            "schema_version": 1,
            "sources": [{"uri": uri, "revision": "e" * 40, "root": source_rel, "packages": packages}],
        }).encode("utf-8")
        bodies = {
            "python/python.exe": b"fixture interpreter\n",
            "runtime/sources.json": sources_doc,
            f"{source_rel}/pyproject.toml": f'[project]\nname="{wheels[0]["name"]}"\nversion="1.0.0"\ndependencies=[]\n'.encode(),
            f"{source_rel}/bundle.md": b"---\nbundle:\n  name: lp-test\n  version: 1.0.0\n---\n",
            f"{sub_bundle_rel}/pyproject.toml": f'[project]\nname="{wheels[1]["name"]}"\nversion="1.0.0"\ndependencies=[]\n'.encode(),
            f"{sub_bundle_rel}/bundle.md": b"---\nbundle:\n  name: lp-sub\n  version: 1.0.0\n---\n",
            f"{deep_mod_rel}/pyproject.toml": f'[project]\nname="{wheels[2]["name"]}"\nversion="1.0.0"\ndependencies=[]\n'.encode(),
            f"{deep_mod_rel}/{deep_pkg}/__init__.py": mod_init(deep_pkg, deep_mod_id, import_sub=True),
            f"{deep_mod_rel}/{deep_pkg}/sub_tool_long_name.py": f"TOOL_VALUE = 'from-packaged-{tag}'\n".encode(),
            f"{short_mod_rel}/pyproject.toml": f'[project]\nname="{wheels[3]["name"]}"\nversion="1.0.0"\ndependencies=[]\n'.encode(),
            f"{short_mod_rel}/{short_pkg}/__init__.py": mod_init(short_pkg, short_mod_id, import_sub=False),
            f"{fixture_mod_rel}/pyproject.toml": f'[project]\nname="{wheels[4]["name"]}"\nversion="1.0.0"\ndependencies=[]\n'.encode(),
            f"{fixture_mod_rel}/{fixture_pkg}/__init__.py": mod_init(fixture_pkg, fixture_mod_id, import_sub=False),
            f"{fixture_mod_rel}/tests/fixtures/{'f' * 120}/unused.json": b"{}\n",
            f"{site_rel}/placeholder/__init__.py": b"# site-packages\n",
        }
        files = []
        for rel, body in sorted(bodies.items()):
            target = payload_dir / rel
            native(target.parent).mkdir(parents=True, exist_ok=True)
            native(target).write_bytes(body)
            files.append({
                "path": rel,
                "size": len(body),
                "mode": 0o644,
                "sha256": hashlib.sha256(body).hexdigest(),
            })
        manifest = {
            "schema_version": 1, "product": "amplifier-unified", "version": "0.145.24",
            "source": "a" * 40, "target": "windows-x86_64", "python": "python/python.exe",
            "files": files,
            "runtime": {"schema_version": 1, "sources": "runtime/sources.json",
                        "profiles": ["work"], "local_roots": [site_rel]},
            "build_inputs": {"wheels": wheels},
        }
        native(payload_dir / "bundle.json").write_bytes(json.dumps(manifest).encode("utf-8"))
        return {
            "uri": uri,
            "source_root": payload_dir / source_rel,
            "sub_bundle_root": payload_dir / sub_bundle_rel,
            "deep_mod_id": deep_mod_id,
            "deep_pkg": deep_pkg,
            "deep_uri": f"{uri}#subdirectory=modules/{pad_dir}",
            "deep_init": payload_dir / deep_mod_rel / deep_pkg / "__init__.py",
            "deep_sub": payload_dir / deep_mod_rel / deep_pkg / "sub_tool_long_name.py",
            "short_mod_id": short_mod_id,
            "short_pkg": short_pkg,
            "short_uri": f"{uri}#subdirectory=m/{short_mod_id}",
            "fixture_mod_id": fixture_mod_id,
            "fixture_pkg": fixture_pkg,
            "fixture_uri": f"{uri}#subdirectory=m/{fixture_mod_id}",
        }

    class _FakeCoordinator:
        def __init__(self, resolver):
            self._resolver = resolver
            self.mounted = {}

        def get(self, name):
            if name == "module-source-resolver":
                return self._resolver
            raise ValueError(name)

        async def mount(self, mount_point, obj, name=None):
            self.mounted[(mount_point, name)] = obj

    async def exercise_case(tag: str, *, require_init_over_limit: bool):
        case_root = tmp_path.resolve(strict=True) / tag
        payload_dir = case_root / "p"
        # Size pad_dir so sub_tool_long_name.py is exactly 260 (Case 1: __init__.py 250 < 260)
        # or 281 (Case 2: __init__.py 271 >= 260, matching MAX_ROOT=59).
        probe_base = len(str(payload_dir / "runtime" / "sources" / ("e" * 24) / "modules")) + 1
        pkg_len = len(f"amplifier_module_tool_lp_deep_{tag}")
        target_sub_len = 281 if require_init_over_limit else 260
        pad_len = max(8, target_sub_len - probe_base - 1 - pkg_len - 1 - len("sub_tool_long_name.py"))
        pad_dir = "t" * pad_len

        added_sys_paths = []
        created_modules = []
        try:
            info = build_module_payload(payload_dir, tag=tag, pad_dir=pad_dir)
            if require_init_over_limit:
                assert len(str(info["deep_init"])) >= 260
                assert len(str(info["deep_sub"])) >= 280
                assert not info["deep_init"].is_file()
            else:
                assert len(str(info["deep_init"])) < 260
                assert len(str(info["deep_sub"])) >= 260
                assert info["deep_init"].is_file()
            assert not info["deep_sub"].is_file()

            digest = manifest_digest(payload_dir)
            runtime = _load_runtime_for_worker(payload_dir, expected_sha256=digest)
            assert load_runtime(payload_dir, expected_sha256=digest).sha256 == digest

            with source_resolution_policy(runtime.admit, allow_source_fallthrough=True):
                # 1. purpose="source" stays ordinary (no \\?\) even for the deep URI.
                source_admitted = runtime.admit(info["deep_uri"], base_path=case_root, purpose="source")
                assert not str(source_admitted.active_path).startswith("\\\\?\\")
                assert not str(source_admitted.source_root).startswith("\\\\?\\")

                # 2. activate_bundle_package on both top-level and subdirectory bundle roots succeeds.
                activator = ModuleActivator(cache_dir=case_root / "cache", install_deps=False, base_path=case_root)
                await activator.activate_bundle_package(info["source_root"], module_sources=[info["deep_uri"]])
                await activator.activate_bundle_package(info["sub_bundle_root"], module_sources=[info["deep_uri"]])

                # 3. Activate deep, short, and fixture-only-long modules.
                deep_path = await activator.activate(info["deep_mod_id"], info["deep_uri"])
                short_path = await activator.activate(info["short_mod_id"], info["short_uri"])
                fixture_path = await activator.activate(info["fixture_mod_id"], info["fixture_uri"])
                added_sys_paths.extend([str(deep_path), str(short_path), str(fixture_path)])

                assert str(deep_path).startswith("\\\\?\\")
                assert not str(short_path).startswith("\\\\?\\")
                assert str(fixture_path).startswith("\\\\?\\")

                # 4. Repeated check_prepared_source with and without source_hint succeeds.
                check_prepared_source(deep_path, source_hint=info["deep_uri"], purpose="package")
                check_prepared_source(deep_path, source_hint=None, purpose="package")

                # 5. Real Core ModuleLoader.load(..., coordinator=...) validates and mounts all three,
                #    plus a second load of the same module ID exercises Core's cached-path check.
                resolver = BundleModuleResolver(
                    {
                        info["deep_mod_id"]: deep_path,
                        info["short_mod_id"]: short_path,
                        info["fixture_mod_id"]: fixture_path,
                    },
                    activator=activator,
                )
                coordinator = _FakeCoordinator(resolver)
                loader = ModuleLoader(coordinator=coordinator)
                created_modules.extend([info["deep_pkg"], info["short_pkg"], info["fixture_pkg"]])

                mount_fn = await loader.load(
                    info["deep_mod_id"], source_hint=info["deep_uri"], coordinator=coordinator
                )
                tool = await mount_fn(coordinator)
                assert (await tool.execute({}))["value"] == f"from-packaged-{tag}"

                # Cached second load (with and without hint) must match without refusal.
                mount_fn_cached = await loader.load(
                    info["deep_mod_id"], source_hint=info["deep_uri"], coordinator=coordinator
                )
                assert (await (await mount_fn_cached(coordinator)).execute({}))["value"] == f"from-packaged-{tag}"
                mount_fn_no_hint = await loader.load(info["deep_mod_id"], coordinator=coordinator)
                assert (await (await mount_fn_no_hint(coordinator)).execute({}))["value"] == f"from-packaged-{tag}"

                # Confirm the imported module actually came from the packaged runtime/sources tree.
                loaded_mod = sys.modules[info["deep_pkg"]]
                assert loaded_mod.__file__ is not None
                assert Path(loaded_mod.__file__).resolve() == native(info["deep_init"]).resolve()

                # Short and fixture-only-long modules also load cleanly.
                short_tool = await (await loader.load(
                    info["short_mod_id"], source_hint=info["short_uri"], coordinator=coordinator
                ))(coordinator)
                assert (await short_tool.execute({}))["value"] == "direct"
                fixture_tool = await (await loader.load(
                    info["fixture_mod_id"], source_hint=info["fixture_uri"], coordinator=coordinator
                ))(coordinator)
                assert (await fixture_tool.execute({}))["value"] == "direct"

            # 6. Persisted mount plan conversion strips \\?\ and emits portable git+ URI.
            monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload_dir))
            monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", digest)
            converted = portable_module_sources(
                {"tools": [{"module": info["deep_mod_id"], "source": str(deep_path)}]},
                case_root / "app",
            )
            assert converted["tools"][0]["source"] == info["deep_uri"]
            assert "\\\\?\\" not in json.dumps(converted)
        finally:
            for entry in added_sys_paths:
                while entry in sys.path:
                    sys.path.remove(entry)
            for prefix in created_modules:
                for mod_name in [k for k in sys.modules if k == prefix or k.startswith(prefix + ".")]:
                    sys.modules.pop(mod_name, None)
            if native(case_root).exists():
                shutil.rmtree(native(case_root))

    asyncio.run(exercise_case("c38", require_init_over_limit=False))
    asyncio.run(exercise_case("c59", require_init_over_limit=True))


@pytest.mark.parametrize("root_rel", [
    "runtime/sources/" + "b" * 24,  # legacy v0.145.x 24-hex layout
    "runtime/" + "a1b2c3d4",        # compact 8-hex Windows-budgeted layout
])
def test_consumer_runtime_accepts_both_legacy_24_hex_and_compact_8_hex_roots(tmp_path, root_rel):
    """Both legacy runtime/sources/<24> and compact runtime/<8> roots load and admit cleanly."""
    from amplifier_web.consumer_runtime import _load_runtime_for_worker

    payload, uri = bundle(tmp_path)
    sources = json.loads((payload / "runtime/sources.json").read_text())
    old_root = payload / sources["sources"][0]["root"]
    new_root = payload / root_rel
    if new_root != old_root:
        new_root.parent.mkdir(parents=True, exist_ok=True)
        old_root.rename(new_root)
        sources["sources"][0]["root"] = root_rel
        (payload / "runtime/sources.json").write_text(json.dumps(sources))
        reseal(payload)

    digest = manifest_digest(payload)
    for loader in (load_runtime, _load_runtime_for_worker):
        runtime = loader(payload, expected_sha256=digest)
        admitted = runtime.admit(uri, base_path=tmp_path, purpose="package")
        assert admitted.active_path == new_root
        assert admitted.source_root == new_root


@pytest.mark.parametrize("bad_root", [
    "runtime/sources/" + "b" * 12,
    "runtime/sources/" + "b" * 23,
    "runtime/sources/" + "B" * 24,
    "runtime/" + "a" * 7,
    "runtime/" + "a" * 9,
    "runtime/" + "A" * 8,
    "runtime/sandbox",
    "runtime/sources/../" + "a" * 8,
    "other/" + "a" * 8,
])
def test_consumer_runtime_rejects_invalid_or_traversal_source_roots(tmp_path, bad_root):
    payload, _uri = bundle(tmp_path)
    sources = json.loads((payload / "runtime/sources.json").read_text())
    sources["sources"][0]["root"] = bad_root
    (payload / "runtime/sources.json").write_text(json.dumps(sources))
    reseal(payload)

    with pytest.raises(ValueError, match="Invalid|Duplicate or invalid"):
        load_runtime(payload, expected_sha256=manifest_digest(payload))


@pytest.mark.parametrize("layout", ["env", "applications", "compact"])
def test_portable_module_sources_supports_compact_8_hex_runtime_root(tmp_path, monkeypatch, layout):
    """Portable source conversion and GC detection support compact runtime/<8 hex> roots."""
    import shutil
    from amplifier_web.host.components import _is_garbage_collected_packaged_source, portable_module_sources

    home = tmp_path / "app home"
    home.mkdir()
    rev, gen = "a" * 40, "1" * 32
    if layout == "env":
        payload_dir = tmp_path / "standalone payload"
    elif layout == "applications":
        payload_dir = home / "updates/applications" / rev / gen / "payload"
    else:
        payload_dir = home / "updates/a" / gen / "payload"

    payload, root, mod_dir, host_pkg, sha, uri = _packaged_sub_module_payload(
        payload_dir, revision=rev, source_id="b" * 24
    )
    # Relocate source from legacy runtime/sources/<24> to compact runtime/<8>.
    compact_root = payload / "runtime/a1b2c3d4"
    root.rename(compact_root)
    mod_dir = compact_root / "modules/tool-demo"
    sources = json.loads((payload / "runtime/sources.json").read_text())
    sources["sources"][0]["root"] = "runtime/a1b2c3d4"
    (payload / "runtime/sources.json").write_text(json.dumps(sources))
    reseal(payload)
    sha = manifest_digest(payload)

    if layout == "env":
        monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload))
        monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", sha)
    else:
        monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
        monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
        _write_validated(payload.parent, revision=rev, generation=gen, manifest_sha=sha)

    plan = {
        "tools": [
            {"module": "tool-demo", "source": str(mod_dir)},
            {"module": "tool-root", "source": str(compact_root)},
            {"module": "tool-host", "source": str(host_pkg)},
        ],
    }
    converted = portable_module_sources(plan, home)
    assert converted["tools"][0]["source"] == uri + "#subdirectory=modules/tool-demo"
    assert converted["tools"][1]["source"] == uri
    assert converted["tools"][2]["source"] == str(host_pkg)

    # Reject non-hex sibling under runtime/ (e.g., runtime/sandbox).
    sandbox_mod = payload / "runtime/sandbox/bin"
    sandbox_mod.mkdir(parents=True)
    sandbox_plan = {"tools": [{"module": "sandbox-bin", "source": str(sandbox_mod)}]}
    assert portable_module_sources(sandbox_plan, home) == sandbox_plan

    if layout != "env":
        assert not _is_garbage_collected_packaged_source(mod_dir, home)
        shutil.rmtree(payload)
        assert _is_garbage_collected_packaged_source(mod_dir, home)
