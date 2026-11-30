"""Real Foundation source/activation policy with a relocated packaged snapshot."""
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from packaging.version import Version
import pytest

from amplifier_web.consumer_bundles import manifest_digest
from amplifier_web.consumer_runtime import load_runtime, source_identity
from amplifier_web.runtime_preparation import preparation_scope

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("consumer_source_builder", ROOT / "scripts/consumer_runtime_sources.py")
source_builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(source_builder)


def git(folder, *args):
    return subprocess.check_output(["git", "-C", str(folder), *args], stderr=subprocess.DEVNULL).decode().strip()


def source_input(tmp_path, *, extra="", unversioned=False):
    source = tmp_path / "checkout"
    source.mkdir()
    (source / "pyproject.toml").write_text('[project]\nname="packaged-example"\nversion="1.0.0"\ndependencies=[]\n')
    (source / "bundle.md").write_text('---\nbundle:\n  name: packaged-example\n  version: 1.0.0\n---\nIncluded context.\n')
    (source / "packaged_example").mkdir()
    (source / "packaged_example/__init__.py").write_text('VALUE = "from packaged source"\n')
    if extra:
        (source / ".gitattributes").write_text(extra)
    git(source, "init", "-q")
    git(source, "config", "user.name", "Packaging test")
    git(source, "config", "user.email", "packaging-test@example.invalid")
    git(source, "remote", "add", "origin", "https://github.com/example/packaged-example")
    git(source, "add", ".")
    git(source, "commit", "-qm", "Fixture source")
    revision = git(source, "rev-parse", "HEAD")
    uri = "git+https://github.com/example/packaged-example" + ("" if unversioned else "@main")
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps({"schema_version": 1, "profiles": ["work"], "sources": [
        {"uri": uri, "revision": revision, "checkout": "checkout", "packages": [{"path": ".", "extras": []}]}]}))
    wheel = SimpleNamespace(version=Version("1.0.0"), sha256="c" * 64)
    bindings = {uri: {"resolved_commit": revision, "wheel_sha256": wheel.sha256}}
    return source, selection, uri, wheel, bindings


def bundle(tmp_path, *, unversioned=False):
    _source, selection, uri, wheel, bindings = source_input(tmp_path, unversioned=unversioned)
    payload = tmp_path / "payload"
    payload.mkdir()
    descriptor, requirements = source_builder.capture_sources(selection, payload, {"packaged-example": wheel}, bindings)
    assert str(requirements[0]) == "packaged-example==1.0.0"
    python = payload / "python/bin/python3.13"
    python.parent.mkdir(parents=True)
    python.write_text("private interpreter fixture\n")
    python.chmod(0o755)
    site = payload / "python/lib/python3.13/site-packages"
    site.mkdir(parents=True)
    (site / "host_component").mkdir()
    (site / "host_component/__init__.py").write_text("# host-selected component fixture\n")
    (site / "host_component/bundle.yaml").write_text("bundle: {name: shipped}\n")
    (site / "host_component/behaviors").mkdir()
    (site / "host_component/behaviors/resource.yaml").write_text(
        "bundle: {name: resource-behavior, namespace_root: '..'}\n")
    descriptor["local_roots"] = [site.relative_to(payload).as_posix()]
    files = []
    for path in sorted(payload.rglob("*")):
        if path.is_file():
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            path.chmod(mode)
            files.append({"path": path.relative_to(payload).as_posix(), "size": path.stat().st_size,
                          "mode": mode, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    manifest = {"schema_version": 1, "product": "amplifier-unified", "version": "1.0.0", "source": "a" * 40,
                "target": "linux-aarch64", "python": "python/bin/python3.13", "runtime": descriptor, "files": files,
                "build_inputs": {"wheels": [{"name": "packaged-example", "version": "1.0.0", "sha256": wheel.sha256}]}}
    (payload / "bundle.json").write_text(json.dumps(manifest))
    return payload, uri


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


@pytest.mark.parametrize("change", ["dirty", "origin", "binding", "export-ignore"])
def test_snapshot_capture_does_not_mislabel_missing_or_different_sources(tmp_path, change):
    source, selection, _uri, wheel, bindings = source_input(
        tmp_path, extra="bundle.md export-ignore\n" if change == "export-ignore" else "")
    if change == "dirty":
        (source / "bundle.md").write_text("uncommitted content")
    elif change == "origin":
        git(source, "remote", "set-url", "origin", "https://github.com/different/project")
    elif change == "binding":
        bindings.clear()
    with pytest.raises(ValueError):
        source_builder.capture_sources(selection, tmp_path / "payload", {"packaged-example": wheel}, bindings)


@pytest.mark.parametrize("matches", [True, False])
def test_known_foundation_cache_metadata_is_verified_but_not_shipped(tmp_path, matches):
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    revision = bindings[uri]["resolved_commit"]
    (source / ".amplifier_cache_meta.json").write_text(json.dumps({
        "git_url": "https://github.com/example/packaged-example",
        "commit": revision if matches else "a" * 40,
    }))
    if not matches:
        with pytest.raises(ValueError, match="cache metadata"):
            source_builder.capture_sources(selection, tmp_path / "payload", {"packaged-example": wheel}, bindings)
        return
    source_builder.capture_sources(selection, tmp_path / "payload", {"packaged-example": wheel}, bindings)
    assert not list((tmp_path / "payload").rglob(".amplifier_cache_meta.json"))


def test_source_archive_substitution_cannot_change_the_selected_commit_bytes(tmp_path):
    source, selection, uri, wheel, bindings = source_input(tmp_path, extra="bundle.md export-subst\n")
    (source / "bundle.md").write_text("$Format:%H$\n")
    git(source, "add", "bundle.md")
    git(source, "commit", "-qm", "Archive substitution fixture")
    revision = git(source, "rev-parse", "HEAD")
    value = json.loads(selection.read_text())
    value["sources"][0]["revision"] = revision
    selection.write_text(json.dumps(value))
    bindings[uri]["resolved_commit"] = revision
    with pytest.raises(ValueError, match="committed content"):
        source_builder.capture_sources(selection, tmp_path / "payload", {"packaged-example": wheel}, bindings)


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


def test_source_package_without_a_prebuilt_wheel_is_rejected_before_handler_fallback(tmp_path):
    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    root = payload / runtime.sources[0]["root"]
    # Changing the in-memory receipt alone must not admit an unbuilt package.
    runtime.sources[0]["packages"] = []
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    with pytest.raises(SourceResolutionDenied, match="selected wheel"):
        runtime.admit(uri, base_path=root)
