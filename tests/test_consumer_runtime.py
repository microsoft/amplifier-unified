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


def content_fixture(tmp_path, runtime, uri):
    """Five private-style YAML documents, with six external includes.

    Four includes select base content and two select separate local content
    roots. Names and text are synthetic; no private source is a test input.
    """
    from amplifier_web.host.config import HostConfig
    root = tmp_path / "extension"
    root.mkdir()
    (root / "context").mkdir()
    (root / "context/guide.md").write_text("Synthetic support instructions.\n")
    (root / "skills").mkdir()
    (root / "skills/SKILL.md").write_text("---\nname: fixture\ndescription: fixture\n---\nSynthetic skill.\n")
    external = []
    for index in range(2):
        other = tmp_path / f"external-{index}"
        other.mkdir()
        (other / "bundle.yaml").write_text(f"bundle:\n  name: external-{index}\n  version: 1.0.0\n")
        external.append(str(other))
    (root / "bundle.yaml").write_text(
        "bundle:\n  name: extension\n  version: 1.0.0\nincludes:\n" +
        "".join(f"  - bundle: extension:part-{index}.yaml\n" for index in range(4)))
    for index in range(4):
        includes = [uri, *([external[index]] if index < 2 else [])]
        body = (f"bundle:\n  name: part-{index}\n  version: 1.0.0\nincludes:\n" +
                "".join(f"  - bundle: {value}\n" for value in includes))
        if index < 2:
            body += f"tools:\n  - module: tool-example\n    config:\n      option{index}: true\n"
        if index == 3:
            body += "context:\n  include:\n    - extension:context/guide.md\n"
        (root / f"part-{index}.yaml").write_text(body)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    config = HostConfig(home, tmp_path, {"bundle": {"app": [str(root)]}}, home / "foundation")
    return config, root


async def test_transitive_content_uses_base_modules_without_install_or_import_overlay(
        tmp_path, monkeypatch, no_source_preparation):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.sources.policy import source_resolution_policy, SourceResolutionDenied
    from amplifier_web.consumer_runtime import qualify_content
    payload, uri = bundle(tmp_path)
    base = payload / ("runtime/sources/" + "b" * 24)
    (base / "bundle.md").write_text(
        '---\nbundle:\n  name: packaged-example\n  version: 1.0.0\ntools:\n'
        f'  - module: tool-example\n    source: {uri}\n---\n')
    reseal(payload)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    original = {path: path.read_bytes() for path in payload.rglob("*") if path.is_file()}
    settings = json.dumps(config.settings, sort_keys=True)
    path_before = sys.path[:]
    selected = await qualify_content(runtime, config, "work", "chat")
    assert len(selected.content) == 3 and not runtime.content
    assert selected.python == runtime.python and selected.sha256 == runtime.sha256
    assert sys.path == path_before
    try:
        with source_resolution_policy(selected.admit):
            registry = BundleRegistry(home=tmp_path / "worker-registry", strict=True,
                                      persist=False, read_persisted=False)
            loaded = await registry.load(str(root))
            tools = loaded.to_mount_plan()["tools"]
            assert tools[0]["source"] == uri
            assert tools[0]["config"] == {"option0": True, "option1": True}
            prepared = await loaded.prepare(install_deps=False, strict=True,
                                            cache_dir=tmp_path / "absent")
            assert prepared.resolver.resolve("tool-example", uri).resolve() == base
            # A child/lazy attempt cannot borrow the content admission as code.
            async def child():
                from amplifier_foundation.modules import ModuleActivator
                with pytest.raises(SourceResolutionDenied):
                    await ModuleActivator(cache_dir=tmp_path / "absent", install_deps=False,
                        strict=True).activate("tool-example", str(root))
            await asyncio.create_task(child())
    finally:
        sys.path[:] = path_before
    assert settings == json.dumps(config.settings, sort_keys=True)
    assert all(path.read_bytes() == value for path, value in original.items())


@pytest.mark.parametrize("covered", [True, False])
@pytest.mark.parametrize("field", ["skills", "skills_dirs", "skills_dir"])
async def test_selected_behavior_acquires_skill_only_content_before_merged_worker_binding(
        tmp_path, monkeypatch, covered, field):
    from amplifier_foundation import Bundle
    from amplifier_foundation.modules import ModuleActivator
    from amplifier_foundation.sources.policy import source_resolution_policy, SourceResolutionDenied
    from amplifier_foundation.sources.shared import SharedSourceStore
    from amplifier_web import consumer_runtime as owner
    from amplifier_web.host.components import compose_bundles, declarations
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import session_registry, load_configured_bundle

    # Real source-store acquisition from an empty cache, with Git's ordinary
    # URL rewrite keeping the synthetic repository local to this test.
    origin = tmp_path / "origins/skill-only"
    (origin / "skills").mkdir(parents=True)
    (origin / "skills/SKILL.md").write_text("Synthetic retained skill.\n")
    subprocess.run(["git", "init", "-qb", "main", str(origin)], check=True)
    subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
    subprocess.run(["git", "-C", str(origin), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "content"], check=True)
    revision = subprocess.check_output(["git", "-C", str(origin), "rev-parse", "HEAD"], text=True).strip()
    skill_source = "git+https://example.invalid/skill-only@" + revision
    skill = skill_source + "#subdirectory=skills"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url." + origin.parent.as_uri() + "/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://example.invalid/")
    monkeypatch.delenv("AMPLIFIER_SOURCE_STORE", raising=False)

    payload, packaged_uri = bundle(tmp_path)
    packaged_skills = payload / "runtime/sources" / ("b" * 24) / "skills"
    packaged_skills.mkdir()
    (packaged_skills / "SKILL.md").write_text("Packaged default skill.\n")
    packaged_skill = packaged_uri + "#subdirectory=skills"
    behavior = (payload / "runtime/sources" / ("b" * 24) if covered else tmp_path / "behavior")
    behavior.mkdir(exist_ok=True)
    value = skill if field == "skills_dir" else [skill]
    (behavior / "bundle.md").write_text(
        "---\nbundle: {name: behavior}\ntools:\n  - module: tool-skills\n"
        "    config:\n      " + field + ": " + json.dumps(value) + "\n---\n")
    reseal(payload)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "bundle.yaml").write_text(
        "bundle: {name: custom}\ntools:\n  - module: tool-skills\n    config:\n"
        "      skills_dirs: " + json.dumps([packaged_skill]) + "\n")
    home = tmp_path / "home"
    home.mkdir()
    reference = packaged_uri if covered else str(behavior)
    unused = "git+https://example.invalid/unused@main"
    config = HostConfig(home, tmp_path,
        {"bundle": {"app": [reference, str(custom)], "added": {"unused": unused}}}, home / "foundation")
    before = {p: p.read_bytes() for p in payload.rglob("*") if p.is_file()}
    settings = json.dumps(config.settings, sort_keys=True)
    acquired = []
    resolve = SharedSourceStore.resolve
    async def acquire(self, source, cache, **kwargs):
        acquired.append(source)
        return await resolve(self, source, cache, **kwargs)
    monkeypatch.setattr(SharedSourceStore, "resolve", acquire)
    def forbidden(*args, **kwargs):
        pytest.fail("Content discovery attempted executable preparation or repeated acquisition")
    monkeypatch.setattr(Bundle, "prepare", forbidden)
    monkeypatch.setattr(ModuleActivator, "activate", forbidden)
    monkeypatch.setattr(ModuleActivator, "_install_dependencies", forbidden)
    assert not (home / "source-store").exists()
    selected = await owner.qualify_content(runtime, config, "work", "chat")
    assert acquired == [skill_source]
    captured = next(row for row in selected.content if row["uri"] == skill_source)
    assert captured["owner"] == "chat"
    assert settings == json.dumps(config.settings, sort_keys=True)
    assert all(p.read_bytes() == body for p, body in before.items())

    # The normal merged worker plan reads the captured skill after its authored
    # source changes, with acquisition disabled and package activation refused.
    monkeypatch.setattr(SharedSourceStore, "resolve", forbidden)
    (origin / "skills/SKILL.md").write_text("Later authored change.\n")
    with source_resolution_policy(selected.admit):
        registry = session_registry(config)
        registry.register(config.registrations)
        base, _ = await load_configured_bundle(registry, config, reference)
        overlay, _ = await load_configured_bundle(registry, config, str(custom))
        loaded = compose_bundles(base, overlay)
        declared = set()
        for row in declarations(loaded.to_mount_plan()):
            if row.get("module") == "tool-skills":
                for key in ("skills", "skills_dirs", "skills_dir"):
                    values = row.get("config", {}).get(key, [])
                    declared.update([values] if isinstance(values, str) else values)
        assert declared == {skill, packaged_skill}
        for source in declared:
            assert selected.admit(source, base_path=tmp_path, purpose="source").active_path.is_dir()
        token = owner._selected_content_runtime.set(selected)
        try:
            owner.bind_bundle_content(loaded)
        finally:
            owner._selected_content_runtime.reset(token)
        result = loaded.tools[0]["config"][field]
        bound = Path(result if isinstance(result, str) else result[0])
        assert bound == Path(captured["root"]) / "skills"
        assert (bound / "SKILL.md").read_text() == "Synthetic retained skill.\n"
        with pytest.raises(SourceResolutionDenied):
            selected.admit(skill, base_path=tmp_path, purpose="package")
    assert owner.content_bindings(list(selected.content), home=home, identity="chat")
    assert acquired == [skill_source]


@pytest.mark.parametrize("change", ["original", "snapshot", "link", "new-file"])
async def test_content_snapshot_binds_reads_and_refuses_changed_captured_bytes(tmp_path, change):
    from amplifier_web.consumer_runtime import qualify_content, content_bindings
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    selected = await qualify_content(runtime, config, "work", "chat")
    captured = Path(selected.content[0]["root"])
    expected = (captured / "context/guide.md").read_bytes()
    if change == "original":
        (root / "context/guide.md").write_text("Later local edit")
        assert selected.admit(str(root / "context/guide.md"), base_path=tmp_path).active_path.read_bytes() == expected
        assert content_bindings(list(selected.content), home=config.home, identity="chat")
    else:
        selected.admit(str(root), base_path=tmp_path)
        if change == "snapshot":
            (captured / "context/guide.md").write_text("Changed snapshot")
        elif change == "link":
            (captured / "escape").symlink_to(root, target_is_directory=True)
        else:
            (captured / "new-file").write_text("unexpected")
        with pytest.raises(SourceResolutionDenied):
            selected.admit(str(root), base_path=tmp_path)
        with pytest.raises(ValueError):
            content_bindings(list(selected.content), home=config.home, identity="chat")


async def test_content_owner_binding_and_unchanged_admission_hash_budget(tmp_path, monkeypatch):
    from amplifier_web import consumer_runtime as owner
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    selected = await owner.qualify_content(runtime, config, "work", "chat")
    with pytest.raises(ValueError, match="another session"):
        owner.content_bindings(list(selected.content), home=config.home, identity="other")
    original, reads = owner.content_digest, []
    def observe(path, **kwargs):
        if not kwargs.get("witness"):
            reads.append(path)
        return original(path, **kwargs)
    monkeypatch.setattr(owner, "content_digest", observe)
    for _ in range(10):
        selected.admit(str(root / "context/guide.md"), base_path=tmp_path)
    assert len(reads) == 1  # Metadata witnesses remain checked on every admission.


@pytest.mark.parametrize("fault", ["missing-remote", "missing-remote-root", "namespace-escape", "executable"])
async def test_content_discovery_refuses_unavailable_content_and_executable_closure(
        tmp_path, monkeypatch, no_source_preparation, fault):
    from amplifier_web.consumer_runtime import qualify_content, ContentRuntimeUnavailable
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.modules.activator import ModuleActivationError
    from amplifier_foundation.sources.policy import source_resolution_policy, SourceResolutionDenied
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    if fault in {"missing-remote", "missing-remote-root"}:
        from amplifier_foundation.sources.shared import SharedSourceStore
        async def unavailable(self, source, cache):
            assert source == "git+https://example.invalid/absent@main"
            raise ValueError("Declared content is unavailable")
        monkeypatch.setattr(SharedSourceStore, "resolve", unavailable)
        (root / ("part-3.yaml" if fault == "missing-remote" else "bundle.yaml")).write_text(
            "bundle: {name: absent}\nincludes:\n  - bundle: git+https://example.invalid/absent@main\n")
    elif fault == "namespace-escape":
        (root / "bundle.yaml").write_text("bundle: {name: escaped, namespace_root: '..'}\n")
    else:
        (root / "bundle.yaml").write_text(
            "bundle: {name: executable}\ntools:\n  - module: tool-example\n    source: ./module\n")
        (root / "module").mkdir()
        (root / "module/tool.py").write_text("raise AssertionError('must never import')\n")
    if fault != "executable":
        with pytest.raises(ContentRuntimeUnavailable):
            await qualify_content(runtime, config, "work", "chat")
    else:
        selected = await qualify_content(runtime, config, "work", "chat")
        with source_resolution_policy(selected.admit):
            loaded = await BundleRegistry(home=tmp_path / "registry", strict=True,
                                          persist=False, read_persisted=False).load(str(root))
            with pytest.raises(ModuleActivationError) as failure:
                await loaded.prepare(install_deps=False, strict=True, cache_dir=tmp_path / "absent")
            assert isinstance(failure.value.__cause__, SourceResolutionDenied)


async def test_valid_include_cycle_does_not_count_as_content_admission_denial(
        tmp_path, no_source_preparation):
    from amplifier_web.consumer_runtime import qualify_content
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.sources.policy import source_resolution_policy
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    (root / "part-3.yaml").write_text(
        "bundle: {name: circular-part}\nincludes:\n"
        "  - bundle: extension:bundle.yaml\n"
        f"  - bundle: {uri}\n")
    selected = await qualify_content(runtime, config, "work", "chat")
    assert len(selected.content) == 3
    with source_resolution_policy(selected.admit):
        loaded = await BundleRegistry(home=tmp_path / "cycle-registry", strict=True,
                                      persist=False, read_persisted=False).load(str(root))
        assert "packaged-example" in loaded.source_base_paths
        assert {"external-0", "external-1"} <= set(loaded.source_base_paths)


async def test_late_swallowed_content_denial_cannot_qualify_partial_selection(tmp_path, monkeypatch):
    from amplifier_web import consumer_runtime as owner
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    original = owner._bind_bundle_content
    def late_reader(bundle, admit, roots, origins=()):
        original(bundle, admit, roots, origins)
        try:
            admit("git+https://example.invalid/late-missing@main", base_path=root)
        except SourceResolutionDenied:
            pass  # A content reader's suppression cannot bless a partial result.
    monkeypatch.setattr(owner, "_bind_bundle_content", late_reader)
    with pytest.raises(owner.ContentRuntimeUnavailable):
        await owner.qualify_content(runtime, config, "work", "chat")


@pytest.mark.parametrize("selector", ["main", "pin", "wrong-pin", "missing-alias"])
async def test_existing_shared_git_content_keeps_its_exact_selector(tmp_path, monkeypatch, selector):
    from amplifier_foundation.sources import shared
    from amplifier_foundation.sources.shared import SharedSourceStore
    from amplifier_web.consumer_runtime import qualify_content, ContentRuntimeUnavailable
    from amplifier_web.host.config import HostConfig
    payload, _ = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    origin = tmp_path / "authored"
    origin.mkdir()
    (origin / "bundle.yaml").write_text("bundle: {name: synthetic-private, version: 1.0.0}\n")
    subprocess.run(["git", "init", "-q", str(origin)], check=True)
    subprocess.run(["git", "-C", str(origin), "add", "bundle.yaml"], check=True)
    subprocess.run(["git", "-C", str(origin), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "content"], check=True)
    revision = subprocess.check_output(["git", "-C", str(origin), "rev-parse", "HEAD"], text=True).strip()
    home = tmp_path / "home"
    home.mkdir()
    store_path = home / "source-store"
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", str(store_path))
    store = SharedSourceStore(store_path)
    url = "https://example.invalid/private-content"
    ref = revision if selector == "pin" else "a" * 40 if selector == "wrong-pin" else "main"
    await store.bind(home / "foundation/cache", url, ref, revision, existing=origin)
    uri = "git+" + url + "@" + ("unbound-alias" if selector == "missing-alias" else ref)
    config = HostConfig(home, tmp_path, {"bundle": {"app": [uri]}}, home / "foundation")
    async def unavailable(url, ref):
        assert selector == "missing-alias" and ref == "unbound-alias"
        raise ValueError("The authored reference is unavailable")
    monkeypatch.setattr(shared, "remote_revision", unavailable)
    from amplifier_foundation.sources.git import GitSourceHandler
    monkeypatch.setattr(GitSourceHandler, "resolve",
                        lambda *args, **kwargs: pytest.fail("Content attempted acquisition"))
    if selector in {"wrong-pin", "missing-alias"}:
        with pytest.raises(ContentRuntimeUnavailable):
            await qualify_content(runtime, config, "work", "chat")
    else:
        selected = await qualify_content(runtime, config, "work", "chat")
        assert [row["uri"] for row in selected.content] == [uri]
        assert selected.admit(uri, base_path=tmp_path).active_path.is_dir()
        assert not (home / "updates/active.json").exists()


async def test_empty_content_store_loads_transitive_bundles_without_installing(tmp_path, monkeypatch):
    """Reset may discard sources; native content loading recreates them once."""
    from amplifier_foundation import Bundle
    from amplifier_foundation.modules import ModuleActivator
    from amplifier_foundation.sources.shared import SharedSourceStore
    from amplifier_foundation.sources.policy import source_resolution_policy, SourceResolutionDenied
    from amplifier_web import consumer_runtime as owner
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.components import compose_bundles
    from amplifier_web.host.session import session_registry, load_configured_bundle

    payload, packaged_uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    origins = tmp_path / "origins"
    uri = "git+https://example.invalid/content/root@main"
    leaf_uri = "git+https://example.invalid/content/leaf@main"
    for name, text in (
        ("leaf", "bundle: {name: leaf}\nincludes:\n  - bundle: " + packaged_uri +
         "\ncontext:\n  include: [leaf:guide.md]\n"),
        ("root", "bundle: {name: root}\nincludes:\n  - bundle: " + leaf_uri +
         "\ntools:\n  - module: tool-skills\n    config:\n      skills: ['@leaf:skills']\n"),
    ):
        source = origins / name
        source.mkdir(parents=True)
        (source / "bundle.yaml").write_text(text)
        if name == "leaf":
            (source / "guide.md").write_text("Retained transitive instructions.\n")
            (source / "skills").mkdir()
            (source / "skills/SKILL.md").write_text("Synthetic skill.\n")
        subprocess.run(["git", "init", "-qb", "main", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "content"], check=True)
    # Exercise the real Git/store/native recursion without a network dependency.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url." + origins.as_uri() + "/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://example.invalid/content/")
    monkeypatch.delenv("AMPLIFIER_SOURCE_STORE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    app = tmp_path / "app"
    app.mkdir()
    workspace_skills = tmp_path / "workspace-skills"
    workspace_skills.mkdir()
    discovery = ["~/.amplifier/skills", "@workspace/skills", str(workspace_skills)]
    (app / "bundle.yaml").write_text(
        "bundle: {name: app}\ncontext:\n  include: [app:guide.md]\ntools:\n"
        "  - module: tool-skills\n    config:\n"
        "      skills_dirs: " + json.dumps(discovery) + "\n")
    (app / "guide.md").write_text("Retained app instructions.\n")
    user_skills = tmp_path / "user-skills"
    user_skills.mkdir()
    expanduser = Path.expanduser
    monkeypatch.setattr(Path, "expanduser", lambda path: user_skills
                        if str(path) == "~/.amplifier/skills" else expanduser(path))
    config = HostConfig(home, tmp_path, {"bundle": {"added": {"custom": uri}, "app": [str(app)]}},
                        home / "foundation")
    before = {p: p.read_bytes() for p in payload.rglob("*") if p.is_file()}
    settings = json.dumps(config.settings, sort_keys=True)
    original_paths = sys.path[:]
    acquired = []
    resolve = SharedSourceStore.resolve
    async def acquire(self, source, cache, **kwargs):
        acquired.append(source)
        return await resolve(self, source, cache, **kwargs)
    monkeypatch.setattr(SharedSourceStore, "resolve", acquire)
    def forbidden(*args, **kwargs):
        pytest.fail("Content loading attempted executable preparation or installation")
    monkeypatch.setattr(Bundle, "prepare", forbidden)
    monkeypatch.setattr(ModuleActivator, "activate", forbidden)
    monkeypatch.setattr(ModuleActivator, "_install_dependencies", forbidden)
    assert not (home / "source-store").exists()
    selected = await owner.qualify_content(runtime, config, "custom", "chat")
    assert acquired == [uri, leaf_uri]
    assert len(selected.content) == 3
    assert selected.sha256 == runtime.sha256 and selected.python == runtime.python
    assert settings == json.dumps(config.settings, sort_keys=True)
    assert sys.path == original_paths and all(p.read_bytes() == body for p, body in before.items())
    assert "AMPLIFIER_SOURCE_STORE" not in os.environ

    # The worker's merged root/app plan and continuation read captured content,
    # independently of subsequent authored edits or acquisition availability.
    monkeypatch.setattr(SharedSourceStore, "resolve", forbidden)
    (origins / "leaf/guide.md").write_text("Later authored edit.\n")
    (app / "guide.md").write_text("Later app edit.\n")
    with source_resolution_policy(selected.admit):
        registry = session_registry(config)
        registry.register(config.registrations)
        root, _ = await load_configured_bundle(registry, config, "custom")
        overlay, _ = await load_configured_bundle(registry, config, str(app))
        loaded = compose_bundles(root, overlay)
        token = owner._selected_content_runtime.set(selected)
        try:
            owner.bind_bundle_content(loaded)
        finally:
            owner._selected_content_runtime.reset(token)
        assert Path(loaded.context["leaf:guide.md"]).read_text() == "Retained transitive instructions.\n"
        assert Path(loaded.context["app:guide.md"]).read_text() == "Retained app instructions.\n"
        skill = Path(loaded.tools[0]["config"]["skills"][0])
        assert skill.is_relative_to(home / "sessions/chat/runtime-content")
        assert loaded.tools[0]["config"]["skills_dirs"] == discovery
        with pytest.raises(SourceResolutionDenied):
            selected.admit(leaf_uri, base_path=tmp_path, purpose="package")
    assert owner.content_bindings(list(selected.content), home=home, identity="chat")
    assert not (home / "updates/active.json").exists()


async def test_persisted_content_configuration_forks_without_source_capture_custody(tmp_path, monkeypatch):
    import shutil
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.sources.policy import source_resolution_policy
    from amplifier_web import consumer_runtime as owner
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.session_store import fork_session
    from test_session_fork import source, transcript
    from test_task_continuity import controls
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, root = content_fixture(tmp_path, runtime, uri)
    selected = await owner.qualify_content(runtime, config, "work", "source-session")
    captured = Path(selected.content[0]["root"])
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(config.home))
    control = controls("source-session")
    physical = {"tools": [{"module": "tool-skills", "config": {
        "skills": [str(captured / "skills")], "unrelated": str(captured / "skills")}}]}
    control.coordinator.config.update(physical)
    token = owner._selected_content_runtime.set(selected)
    try:
        control.persist()
    finally:
        owner._selected_content_runtime.reset(token)
        await control.close()
    effective = json.loads((config.home / "sessions/source-session/effective-configuration.json").read_text())
    assert effective["tools"][0]["config"]["skills"] == [str(root / "skills")]
    assert effective["tools"][0]["config"]["unrelated"] == str(captured / "skills")
    store = SessionStore.for_app(config.home, config.workspace)
    store.save("source-session", transcript(), {"bundle_name": "work"}, preserve_system=True)
    fork_session(config.home, {**source(), "workspace": str(config.workspace)}, "fork-session")
    fork_plan = json.loads((config.home / "sessions/fork-session/configuration.json").read_text())
    assert fork_plan["tools"][0]["config"]["skills"] == [str(root / "skills")]
    # Source-owned capture removal cannot break the fork's authored skill input.
    shutil.rmtree(config.home / "sessions/source-session/runtime-content")
    target = await owner.qualify_content(runtime, config, "work", "fork-session")
    with source_resolution_policy(target.admit):
        loaded = await BundleRegistry(home=tmp_path / "fork-registry", strict=True,
                                      persist=False, read_persisted=False).load(str(root))
        loaded.tools = fork_plan["tools"]
        token = owner._selected_content_runtime.set(target)
        try:
            owner.bind_bundle_content(loaded)
        finally:
            owner._selected_content_runtime.reset(token)
        path = Path(loaded.tools[0]["config"]["skills"][0])
        assert path.is_relative_to(config.home / "sessions/fork-session/runtime-content")
        assert (path / "SKILL.md").read_text().endswith("Synthetic skill.\n")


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


async def test_prepare_bundle_attributes_uncovered_module_source_even_with_extension_content(tmp_path):
    """Uncovered @main overrides report release absence and module identity, not content scope."""
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy
    from amplifier_web import consumer_runtime as owner
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import module_source, required_components
    from amplifier_web.session_health import failure_details
    from amplifier_web.worker_diagnostics import _startup_exception_facts

    payload, unversioned_uri = bundle(tmp_path, unversioned=True)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    config, _content_root = content_fixture(tmp_path, runtime, unversioned_uri)
    selected = await owner.qualify_content(runtime, config, "work", "chat")
    assert selected.content

    overridden = HostConfig(
        config.home,
        tmp_path,
        {"sources": {"modules": {"hooks-approval": unversioned_uri + "@main"}}},
        config.registry_home,
    )
    components = required_components()
    failing = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[{"module": "hooks-approval", "source": unversioned_uri}],
    )
    with source_resolution_policy(selected.admit):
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
    assert "outside the selected extension content" not in message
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
    ordinary = HostConfig(config.home, tmp_path, {}, config.registry_home)
    supported = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[{"module": "hooks-approval", "source": unversioned_uri}],
    )
    with source_resolution_policy(selected.admit):
        prepared = await prepare_bundle(
            supported,
            install_deps=False,
            source_resolver=lambda module, source: module_source(ordinary, False, module, source, components),
        )
    assert prepared.mount_plan["hooks"][0]["module"] == "hooks-approval"


async def test_extension_content_cannot_activate_executable_hook_package(tmp_path):
    """A captured content tree declaring a Python hook is refused with module attribution."""
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy
    from amplifier_web import consumer_runtime as owner
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import module_source, required_components
    from amplifier_web.session_health import failure_details

    tmp_path = tmp_path.resolve()
    payload, packaged_uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    home = tmp_path / "home"
    home.mkdir()
    extension = tmp_path / "wayfinder-ext"
    (extension / "behaviors").mkdir(parents=True)
    (extension / "behaviors/wayfinder.yaml").write_text(
        "bundle:\n  name: wayfinder-behavior\n  version: 0.1.0\n"
        "hooks:\n  - module: hooks-wayfinder\n    source: ../modules/hooks-wayfinder\n"
    )
    hook_dir = extension / "modules/hooks-wayfinder"
    (hook_dir / "amplifier_module_hooks_wayfinder").mkdir(parents=True)
    (hook_dir / "pyproject.toml").write_text(
        '[project]\nname="amplifier-module-hooks-wayfinder"\nversion="0.1.0"\ndependencies=[]\n'
    )
    (hook_dir / "amplifier_module_hooks_wayfinder/__init__.py").write_text(
        "def mount(*args, **kwargs):\n    raise AssertionError('Extension hook must never run')\n"
    )
    (extension / "bundle.yaml").write_text(
        "bundle:\n  name: wayfinder\n  version: 0.1.0\n"
        "includes:\n  - bundle: wayfinder:behaviors/wayfinder.yaml\n"
    )
    config = HostConfig(home, tmp_path, {"bundle": {"app": [str(extension)]}}, home / "foundation")
    selected = await owner.qualify_content(runtime, config, "work", "chat")
    captured_hook = Path(selected.content[0]["root"]) / "modules/hooks-wayfinder"
    assert captured_hook.is_dir()

    original_sys_path = sys.path[:]
    components = required_components()
    with_hook = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[
            {"module": "hooks-approval", "source": packaged_uri},
            {"module": "hooks-wayfinder", "source": str(captured_hook)},
        ],
    )
    with source_resolution_policy(selected.admit):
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
    assert "Extension content cannot activate an executable package" in message
    assert str(captured_hook) not in message

    detail = failure_details(f"SourceResolutionDenied: {message}", "SourceResolutionDenied")
    assert detail["category"] == "bundle_configuration"
    assert detail["errorType"] == "SourceResolutionDenied"
    assert "hooks-wayfinder" in detail["summary"]
    assert "extension content" in detail["summary"].lower()
    assert "Disable this module" in detail["guidance"]

    # Content-only bundle (with hooks-wayfinder omitted/disabled) prepares cleanly.
    content_only = Bundle(
        name="work-amp-dev",
        version="1.0.0",
        hooks=[{"module": "hooks-approval", "source": packaged_uri}],
    )
    with source_resolution_policy(selected.admit):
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
