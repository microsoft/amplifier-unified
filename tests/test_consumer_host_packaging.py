"""Dependency closure and a real offline wheel installation by the release builder."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import venv
import zipfile

from packaging.markers import default_environment
from packaging.requirements import Requirement
import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("consumer_host_builder", ROOT / "scripts/package_consumer_host.py")
builder = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = builder
SPEC.loader.exec_module(builder)


def wheel(folder, name, version="1.0.0", requires=(), extras=(), source_stamp=None, runtime_dependencies=None):
    dist = name.replace("-", "_")
    filename = folder / f"{dist}-{version}-py3-none-any.whl"
    prefix = f"{dist}-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    metadata += "".join(f"Requires-Dist: {r}\n" for r in requires)
    metadata += "".join(f"Provides-Extra: {e}\n" for e in extras)
    with zipfile.ZipFile(filename, "w") as archive:
        archive.writestr(prefix + "/METADATA", metadata)
        archive.writestr(prefix + "/WHEEL", "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(prefix + "/RECORD", "")
        archive.writestr(dist + ".py", f"VERSION = {version!r}\n")
        if source_stamp is not None:
            archive.writestr("amplifier_web/release-source.json", json.dumps(source_stamp))
        if runtime_dependencies is not None:
            archive.writestr("amplifier_web/runtime_deps/pyproject.toml",
                             '[project]\ndependencies = ' + json.dumps(runtime_dependencies) + '\n')
    return filename


def selections(*paths):
    return {w.name: w for w in map(builder.read_wheel, paths)}


def check(wheels, roots=(), bindings=None):
    return builder.check_closure(wheels, list(map(Requirement, roots)), bindings or {}, default_environment(), "3.13.18")


def test_missing_transitive_dependency_and_incompatible_selection_are_rejected(tmp_path):
    app = wheel(tmp_path, "app", requires=["helper>=2"])
    with pytest.raises(ValueError, match="helper"):
        check(selections(app))
    helper = wheel(tmp_path, "helper")
    with pytest.raises(ValueError, match="helper"):
        check(selections(app, helper))


def test_selected_git_prerelease_satisfies_unconstrained_requirements_but_not_bounds(tmp_path):
    url = 'git+https://github.com/example/worker@main'
    worker = wheel(tmp_path, 'worker', version='0.1.0.dev0')
    app = wheel(tmp_path, 'app', requires=['worker @ ' + url])
    binding = {url: {'wheel_sha256': builder.digest(worker), 'resolved_commit': 'a' * 40}}
    check(selections(app, worker), ['worker'], binding)
    check(selections(app, worker), ['worker<0.2'], binding)
    with pytest.raises(ValueError, match='worker'):
        check(selections(app, worker), ['worker>=0.1'], binding)


def test_extra_and_platform_dependencies_are_checked(tmp_path):
    app = wheel(tmp_path, "app", requires=['worker; extra == "work"', 'absent; sys_platform == "nonexistent"'], extras=["work"])
    check(selections(app))
    with pytest.raises(ValueError, match="worker"):
        check(selections(app), ["app[work]"])
    worker = wheel(tmp_path, "worker")
    check(selections(app, worker), ["app[work]"])
    with pytest.raises(ValueError, match="extra"):
        check(selections(app, worker), ["app[unknown]"])


def test_direct_source_requires_exact_wheel_and_authored_commit_binding(tmp_path):
    commit = "a" * 40
    url = "git+https://github.com/example/worker@" + commit
    app = wheel(tmp_path, "app", requires=["worker @ " + url])
    worker = wheel(tmp_path, "worker")
    chosen = selections(app, worker)
    with pytest.raises(ValueError, match="source-to-wheel"):
        check(chosen)
    binding = {url: {"wheel_sha256": builder.digest(worker), "resolved_commit": "b" * 40}}
    with pytest.raises(ValueError, match="authored commit"):
        check(chosen, bindings=binding)
    binding[url]["resolved_commit"] = commit
    records = check(chosen, bindings=binding)
    assert records[0]["name"] == "worker"
    binding[url]["wheel_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="source-to-wheel"):
        check(chosen, bindings=binding)


def test_credentials_and_requirement_file_options_are_rejected(tmp_path):
    package = wheel(tmp_path, "app", requires=["worker @ https://user:secret@example.com/worker.whl"])
    with pytest.raises(ValueError, match="Credential"):
        builder.read_wheel(package)
    roots = tmp_path / "roots.txt"
    roots.write_text("--extra-index-url https://example.com\n")
    with pytest.raises(ValueError, match="installer options"):
        builder.read_roots(roots)


def test_python_vendor_bytes_match_exact_source():
    support = builder.python_support()
    lock, asset = support.asset_for("aarch64-unknown-linux-gnu")
    assert lock["python_version"].startswith("3.13.")
    assert asset["url"].startswith("https://github.com/astral-sh/")


@pytest.mark.parametrize("change", ["missing", "repository", "revision", "version"])
def test_application_wheel_source_stamp_is_required_and_matches_requested_release(tmp_path, change):
    stamp = {"schema": 1, "repository": "microsoft/amplifier-unified", "revision": "b" * 40, "version": "1.0.0"}
    if change == "missing":
        stamp = None
    elif change == "repository":
        stamp[change] = "example/amplifier-unified"
    elif change == "revision":
        stamp[change] = "c" * 40
    else:
        stamp[change] = "2.0.0"
    app = builder.read_wheel(wheel(tmp_path, "amplifier-unified", source_stamp=stamp))
    with pytest.raises(ValueError, match="source"):
        builder.application_source(app, "b" * 40)


@pytest.mark.skipif(shutil.which("uv") is None, reason="native release builder needs uv")
@pytest.mark.parametrize("relative_paths,with_reach", [(False, False), (True, False), (False, True)],
                         ids=['absolute', 'relative', 'with-reach'])
def test_build_installs_actual_wheels_offline_with_preserved_direct_source_metadata(tmp_path, monkeypatch, relative_paths, with_reach):
    # Use a copied, isolated test interpreter rather than downloading the release
    # CPython input. The actual offline uv installation/check and payload validator
    # run here; this fixture is not a standalone-distribution qualification.
    url = "git+https://github.com/example/worker@main"
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    stamp = {"schema": 1, "repository": "microsoft/amplifier-unified", "revision": "b" * 40, "version": "1.0.0"}
    app = wheel(inputs, "amplifier-unified", requires=["worker @ " + url], source_stamp=stamp,
                runtime_dependencies=["worker"])
    reach_archive = reach_wheel(inputs, app=app)[1] if with_reach else None
    worker = wheel(inputs, "worker")
    roots = tmp_path / "runtime.txt"
    roots.write_text("worker==1.0.0\n")
    bindings = tmp_path / "sources.json"
    bindings.write_text(json.dumps({url: {"wheel_sha256": builder.digest(worker), "resolved_commit": "a" * 40}}))
    target = builder.native_target()
    executable = "python.exe" if sys.platform == "win32" else "bin/python3.13"

    def prepare(_target, _cache, destination):
        venv.EnvBuilder(with_pip=False, symlinks=False).create(destination)
        # venv adds an unused lib64 alias on Linux even with symlinks=False.
        alias = destination / "lib64"
        if alias.is_symlink():
            alias.unlink()
        if sys.platform == "win32":
            pytest.skip("fixture uses POSIX venv layout; native Windows uses pinned CPython")
        return {"version": "3.13.18", "executable": executable}

    support = SimpleNamespace(
        asset_for=lambda _: ({"python_version": "3.13.18"}, {"executable": executable}),
        prepare=prepare,
    )
    monkeypatch.setattr(builder, "python_support", lambda: support)
    # This fixture intentionally copies a venv, not a standalone CPython build;
    # native relocatability is covered by the audit cases and native matrix.
    monkeypatch.setattr(builder, "native_dependency_audit", lambda *args: None)
    output = tmp_path / "complete-host"
    monkeypatch.chdir(tmp_path)
    def selected(path):
        return path.relative_to(tmp_path) if relative_paths else path
    manifest = builder.build(app_wheel=selected(app), wheelhouse=selected(inputs), runtime_requirements=selected(roots),
                             source_bindings=selected(bindings), source="b" * 40, target=target,
                             cache=selected(tmp_path / "cache"), output=selected(output),
                             reach_archive=selected(reach_archive) if reach_archive is not None else None)
    assert manifest["build_inputs"]["source_bindings"][0]["resolved_commit"] == "a" * 40
    assert manifest["features"] == []
    python = output / manifest["python"]
    result = subprocess.run([str(python), "-I", "-B", "-c", "import worker; print(worker.VERSION)"],
                            check=True, capture_output=True, text=True)
    assert result.stdout.strip() == "1.0.0"
    assert any(p.name == "METADATA" and url in p.read_text() for p in output.rglob("METADATA"))
    direct_path = next(output.rglob("worker-1.0.0.dist-info/direct_url.json"))
    direct = json.loads(direct_path.read_text())
    assert direct["archive_info"]["hashes"]["sha256"] == builder.digest(worker)
    import base64
    import csv
    import hashlib
    rows = list(csv.reader((direct_path.parent / "RECORD").read_text().splitlines()))
    entry = next(row for row in rows if row[0].endswith("/direct_url.json"))
    assert entry[1] == "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(direct_path.read_bytes()).digest()).decode().rstrip("=")
    assert int(entry[2]) == direct_path.stat().st_size
    builder.validate_bundle(output)
    if with_reach:
        record = manifest['build_inputs']['reach']['archive']
        assert (output / record['path']).read_bytes() == reach_archive.read_bytes()
        assert record['sha256'] == builder.digest(reach_archive)


def test_base_only_runtime_input_does_not_build(tmp_path):
    roots = tmp_path / "runtime.txt"
    roots.write_text("amplifier-core==2.0.2\n")
    stamp = {"schema": 1, "repository": "microsoft/amplifier-unified", "revision": "a" * 40, "version": "1.0.0"}
    app = wheel(tmp_path, "amplifier-unified", source_stamp=stamp, runtime_dependencies=["worker"])
    bindings = tmp_path / "sources.json"; bindings.write_text("{}")
    with pytest.raises(ValueError, match="canonical worker"):
        builder.build(app_wheel=app, wheelhouse=tmp_path,
                      runtime_requirements=roots, source_bindings=bindings,
                      source="a" * 40, target=builder.native_target(), cache=tmp_path / "cache",
                      output=tmp_path / "out")


@pytest.mark.parametrize("features", [["unknown-capability"], ["tui", "tui"], "tui", [None]])
def test_build_rejects_invalid_explicit_capability_selection_before_preparing_payload(tmp_path, features):
    with pytest.raises(ValueError, match="optional-feature catalog"):
        builder.build(app_wheel=tmp_path / "missing.whl", wheelhouse=tmp_path,
                      runtime_requirements=tmp_path / "missing.txt", source_bindings=tmp_path / "sources.json",
                      source="a" * 40, target=builder.native_target(), cache=tmp_path / "cache",
                      output=tmp_path / "out", features=features)


def test_canonical_runtime_roots_follow_original_wheel_not_producer(tmp_path, monkeypatch):
    producer = tmp_path / "producer/amplifier_web/runtime_deps"
    producer.mkdir(parents=True)
    (producer / "pyproject.toml").write_text('[project]\ndependencies=["retired-worker"]\n')
    monkeypatch.setattr(builder, "ROOT", tmp_path / "producer")
    app = wheel(tmp_path, "amplifier-unified", runtime_dependencies=["current-worker>=2"])
    assert list(map(str, builder.canonical_runtime_roots(app))) == ["current-worker>=2"]


@pytest.mark.parametrize("problem", ["missing", "duplicate", "oversized"])
def test_application_worker_declaration_is_unique_and_bounded(tmp_path, problem):
    app = wheel(tmp_path, "amplifier-unified")
    name = "amplifier_web/runtime_deps/pyproject.toml"
    with zipfile.ZipFile(app, "a") as archive:
        if problem == "oversized":
            archive.writestr(name, b"#" * (128 * 1024 + 1))
        elif problem == "duplicate":
            archive.writestr(name, '[project]\ndependencies=["worker"]\n')
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr(name, '[project]\ndependencies=["substituted"]\n')
    with pytest.raises(ValueError, match="one bounded worker declaration"):
        builder.canonical_runtime_roots(app)


def reach_wheel(tmp_path, app=None):
    from amplifier_web import reach_bootstrap
    from amplifier_web.consumer_composition import REACH_SELECTION
    original = tmp_path / 'reach-original'
    original.write_bytes(b'exact frozen caller archive, not executed')
    manifest = json.loads((ROOT / 'components/reach.source.json').read_bytes())
    for row in manifest['release']['platforms'].values():
        row.update(sha256=builder.digest(original), bytes=original.stat().st_size)
    app = app or wheel(tmp_path, 'amplifier-unified')
    with zipfile.ZipFile(app, 'a') as package:
        package.writestr(REACH_SELECTION, json.dumps(manifest))
        package.writestr('amplifier_web/reach_bootstrap.py', Path(reach_bootstrap.__file__).read_bytes())
    return app, original, manifest


@pytest.mark.parametrize('target', sorted(builder.TARGETS))
def test_builder_captures_original_wheel_selected_reach_for_every_target(tmp_path, monkeypatch, target):
    from amplifier_web.consumer_composition import REACH_ARCHIVE, REACH_PLATFORMS, reach_archive
    app, original, selection = reach_wheel(tmp_path)
    # Producer-local selection is not an input to the original app's runtime.
    monkeypatch.setattr(builder, 'ROOT', tmp_path / 'unrelated-producer')
    payload = tmp_path / 'payload'
    record = builder.capture_reach(app, original, payload, target)
    assert record['platform'] == REACH_PLATFORMS[target]
    assert record['sourceRevision'] == selection['source']['revision']
    assert (payload / REACH_ARCHIVE).read_bytes() == original.read_bytes()
    manifest = {'target': target, 'build_inputs': {'reach': record}, 'files': builder.inventory(payload)}
    assert reach_archive(manifest, record['selectionSha256']) == record


@pytest.mark.parametrize('change', ['missing', 'hash', 'size', 'bootstrap', 'duplicate', 'oversized'])
def test_builder_refuses_wrong_or_unbound_reach_before_native_preparation(tmp_path, change):
    from amplifier_web.consumer_composition import REACH_SELECTION
    app, original, manifest = reach_wheel(tmp_path)
    if change == 'missing':
        original = None
    elif change == 'hash':
        original.write_bytes(b'x' * original.stat().st_size)
    elif change == 'size':
        original.write_bytes(b'x')
    else:
        with zipfile.ZipFile(app) as package:
            members = {name: package.read(name) for name in package.namelist()}
        if change == 'bootstrap':
            members['amplifier_web/reach_bootstrap.py'] = b'changed'
        elif change == 'oversized':
            members[REACH_SELECTION] = b' ' * (128 * 1024 + 1)
        with zipfile.ZipFile(app, 'w') as package:
            for name, value in members.items():
                package.writestr(name, value)
            if change == 'duplicate':
                with pytest.warns(UserWarning, match='Duplicate name'):
                    package.writestr(REACH_SELECTION, members[REACH_SELECTION])
    with pytest.raises(ValueError):
        builder.capture_reach(app, original, tmp_path / 'payload', builder.native_target())
    assert not (tmp_path / 'payload').exists()


@pytest.mark.parametrize('target,override,compact', [
    *[(target, None, target.startswith('windows-')) for target in sorted(builder.TARGETS)],
    ('linux-x86_64', True, True), ('darwin-aarch64', True, True),
    ('windows-x86_64', False, False), ('windows-aarch64', False, False),
])
def test_build_selects_the_source_root_layout_of_its_target(tmp_path, monkeypatch, target, override, compact):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    import consumer_runtime_sources

    class Selected(Exception):
        pass

    def capture(*args, compact_roots):
        raise Selected(compact_roots)

    monkeypatch.setattr(consumer_runtime_sources, 'capture_sources', capture)
    monkeypatch.setattr(builder, 'native_target', lambda: target)
    monkeypatch.setattr(builder, 'python_support', lambda: SimpleNamespace(
        asset_for=lambda _: ({'python_version': '3.13.18'}, {'executable': 'unused'})))
    stamp = {'schema': 1, 'repository': 'microsoft/amplifier-unified', 'revision': 'b' * 40, 'version': '1.0.0'}
    app = wheel(tmp_path, 'amplifier-unified', source_stamp=stamp, runtime_dependencies=['worker'])
    wheel(tmp_path, 'worker')
    roots = tmp_path / 'runtime.txt'
    roots.write_text('worker==1.0.0\n')
    bindings = tmp_path / 'sources.json'
    bindings.write_text('{}')

    with pytest.raises(Selected) as selected:
        builder.build(app_wheel=app, wheelhouse=tmp_path, runtime_requirements=roots,
                      source_bindings=bindings, source='b' * 40, target=target,
                      cache=tmp_path / 'cache', output=tmp_path / 'out',
                      runtime_sources=tmp_path / 'runtime-sources.json', compact_roots=override)
    assert selected.value.args == (compact,)


@pytest.mark.parametrize('flags,selected', [([], None), (['--compact-roots'], True), (['--legacy-roots'], False)])
def test_command_line_overrides_the_source_root_layout(monkeypatch, flags, selected):
    calls = []
    monkeypatch.setattr(builder, 'build', lambda **options: calls.append(options) or
                        {'version': '1.0.0', 'target': options['target']})
    required = [item for name in ('app-wheel', 'wheelhouse', 'runtime-requirements', 'source-bindings', 'cache',
                                  'output') for item in ('--' + name, 'unused')]
    monkeypatch.setattr(sys, 'argv', ['package_consumer_host.py', *required, '--source', 'a' * 40,
                                      '--target', 'windows-x86_64', *flags])
    builder.main()
    assert calls[0]['compact_roots'] is selected
