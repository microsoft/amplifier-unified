"""One common application, exact native runtimes and complete-stage admission."""
import copy
import hashlib
import importlib.metadata
import json
from pathlib import Path
import os
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace
import zipfile

import pytest

from amplifier_web import consumer_bundles as bundles
from amplifier_web import consumer_composition as composition


def application(tmp_path, version="1.0.0", revision="a" * 40, requires=("worker==2.0.0",), worker=b'[project]\ndependencies=["worker==2.0.0"]\n', reach=None):
    wheel = tmp_path / f"amplifier_unified-{version}-py3-none-any.whl"
    prefix = f"amplifier_unified-{version}.dist-info"
    with zipfile.ZipFile(wheel, "x") as archive:
        archive.writestr(prefix + "/METADATA", f"Metadata-Version: 2.1\nName: amplifier-unified\nVersion: {version}\n"
                         + "".join("Requires-Dist: " + requirement + "\n" for requirement in requires))
        archive.writestr(prefix + "/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(prefix + "/RECORD", "")
        archive.writestr("amplifier_web/__init__.py", "")
        archive.writestr("amplifier_web/cli.py", f"VERSION = {version!r}\n")
        archive.writestr("amplifier_web/static/index.html", "<h1>Amplifier</h1>")
        archive.writestr("amplifier_web/release-source.json", json.dumps({"schema": 1, "repository": "microsoft/amplifier-unified",
                                                                        "version": version, "revision": revision}))
        archive.writestr("amplifier_web/runtime_deps/pyproject.toml", worker)
        if reach is not None:
            archive.writestr(composition.REACH_SELECTION, reach)
    archive = tmp_path / f"application-{version}.zip"
    descriptor = composition.package_application(wheel, archive, version=version, revision=revision)
    return archive, descriptor


def complete_host(tmp_path, archive, descriptor, target):
    root = tmp_path / target
    root.mkdir()
    prefix = composition.site_packages(target)
    files = []

    def write(name, body, mode=0o644):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        path.chmod(mode)
        files.append(composition._facts(name, body, mode))

    python = "python/python.exe" if target.startswith("windows-") else "python/bin/python3.13"
    write(python, b"retained signed native interpreter, not executed by this fixture", 0o755)
    with zipfile.ZipFile(archive) as package:
        for row in descriptor["files"]:
            write(prefix + "/" + row["path"], package.read(row["path"]), row["mode"])
    # The old wheel installer made a platform-specific console shim. Product
    # launchers invoke modules; the common app removes this old app-owned file.
    shim = "python/Scripts/amplifier-unified.exe" if target.startswith("windows-") else "python/bin/amplifier-unified"
    write(shim, b"old console shim", 0o755)
    record_path = prefix + f"/amplifier_unified-{descriptor['version']}.dist-info/RECORD"
    record = (root / record_path).read_bytes()
    relative = "../../Scripts/amplifier-unified.exe" if target.startswith("windows-") else "../../../bin/amplifier-unified"
    record += (relative + ",,\n").encode()
    (root / record_path).write_bytes(record)
    files = [composition._facts(record_path, record) if row["path"] == record_path else row for row in files]
    dep = "worker-2.0.0.dist-info"
    write(prefix + "/" + dep + "/METADATA", b"Metadata-Version: 2.1\nName: worker\nVersion: 2.0.0\n")
    write(prefix + "/" + dep + "/direct_url.json", composition._json({"url": "file:///original/worker.whl",
                                                                   "archive_info": {"hashes": {"sha256": "b" * 64}}}))
    write(prefix + "/" + dep + "/RECORD", (dep + "/METADATA,,\n" + dep + "/direct_url.json,,\n" + dep + "/RECORD,,\n").encode())
    source_root = "runtime/sources/" + "f" * 24
    write(source_root + "/bundle.md", b"fixture Work declaration")
    write("runtime/sources.json", composition._json({"schema_version": 1, "sources": [{
        "uri": "git+https://github.com/example/work@main", "revision": "f" * 40,
        "root": source_root, "packages": []}]}))
    value = {"schema_version": 1, "product": "amplifier-unified", "version": descriptor["version"],
             "source": descriptor["revision"], "target": target, "python": python, "features": [],
             "runtime_roots": ["worker==2.0.0"], "build_inputs": {
                 "python": {"version": "3.13.18", "archive_sha256": "c" * 64}, "python_support_revision": "d" * 40,
                 "source_bindings": [], "wheels": [
                     {"name": "amplifier-unified", "version": descriptor["version"], "sha256": descriptor["wheel"]["sha256"]},
                     {"name": "worker", "version": "2.0.0", "sha256": "b" * 64}]},
             "runtime": {"schema_version": 1, "sources": "runtime/sources.json", "profiles": ["work"], "local_roots": [prefix]},
             "files": sorted(files, key=lambda row: row["path"])}
    if target.startswith("darwin-"):
        value["build_inputs"]["signing"] = {"identity": "fixture signing identity", "files": [{"path": python, "sha256": bundles._digest(root / python)}]}
    (root / "bundle.json").write_bytes(composition._json(value))
    return root, value


def asset(path, tag="v1.0.0"):
    return {"url": composition.RELEASE_URL + tag + "/" + path.name,
            "sha256": bundles._digest(path), "size": path.stat().st_size}


def selected(tmp_path, *, target="linux-x86_64"):
    app, descriptor = application(tmp_path)
    host, original = complete_host(tmp_path, app, descriptor, target)
    runtime = tmp_path / f"runtime-{target}.zip"
    split = composition.package_runtime(host, app, runtime, expected_manifest_sha256=bundles.manifest_digest(host), target=target)
    manifest = tmp_path / "composed.manifest.json"
    composition.write_manifest(app, runtime, manifest, expected_runtime_inputs=split["composition"]["inputSha256"])
    recipe = {"schemaVersion": 1, "kind": "amplifier-release", "version": "1.0.0", "revision": "a" * 40,
              "target": target, "sequence": 1, "application": asset(app), "runtime": asset(runtime), "manifest": asset(manifest)}
    return app, runtime, manifest, recipe, host, original


@pytest.mark.parametrize("target", sorted(bundles.TARGETS))
def test_same_common_app_composes_complete_target_and_keeps_native_bytes(tmp_path, target):
    app, runtime, manifest, recipe, host, original = selected(tmp_path, target=target)
    before = bundles.manifest_digest(host)
    result = composition.compose(app, runtime, manifest, tmp_path / "composed", recipe=recipe)
    complete = Path(result["directory"])
    checked = bundles.validate_bundle(complete, expected_sha256=recipe["manifest"]["sha256"], target=target)
    assert result["status"] == "staged"
    assert checked["version"] == "1.0.0"
    assert (complete / checked["python"]).read_bytes() == (host / original["python"]).read_bytes()
    assert checked["build_inputs"] == original["build_inputs"]
    assert bundles.manifest_digest(host) == before
    with zipfile.ZipFile(app) as common, zipfile.ZipFile(runtime) as native:
        assert not any("amplifier_web/" in name or "amplifier_unified-" in name or name.endswith("amplifier-unified.exe") for name in native.namelist())
        for name in common.namelist():
            if name != composition.APPLICATION:
                assert (complete / composition.site_packages(target) / name).read_bytes() == common.read(name)
    # Actual installed metadata is consumed by the existing graph owner, rather
    # than accepting only a fabricated descriptor or module list.
    from amplifier_web.consumer_updates import component_graph
    rows = []
    for distribution in importlib.metadata.distributions(path=[str(complete / composition.site_packages(target))]):
        row = {"name": distribution.metadata["Name"], "version": distribution.version,
               "direct": json.loads(distribution.read_text("direct_url.json"))}
        if row["name"] == "amplifier-unified":
            row["stamp"] = json.loads((complete / composition.site_packages(target) / "amplifier_web/release-source.json").read_bytes())
        rows.append(row)
    graph = component_graph(rows, SimpleNamespace(manifest=checked, sources=[]))
    assert next(row for row in graph if row["name"] == "amplifier-unified")["revision"] == "a" * 40


@pytest.mark.parametrize("operation", ["mkdir", "open", "chmod", "write_bytes"])
def test_composition_writes_use_io_paths(tmp_path, monkeypatch, operation):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path, target="windows-x86_64")
    destination = tmp_path / "composed"
    io_path = bundles._io_path
    native_destination = io_path(destination)
    original = getattr(Path, operation)
    writes = []

    class IOPath(type(tmp_path)):
        pass

    def guarded(path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if ((destination in path.parents or native_destination in path.parents)
                and (operation != "open" or mode in {"xb", "wb"})):
            assert isinstance(path, IOPath), f"{operation} bypassed _io_path: {path}"
            writes.append(path)
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(bundles, "_io_path", lambda path: IOPath(io_path(path)))
        patch.setattr(Path, operation, guarded)
        result = composition.compose(app, runtime, manifest, destination, recipe=recipe)

    assert writes
    assert result["directory"] == str(destination)
    assert (destination / bundles.MANIFEST).read_bytes() == manifest.read_bytes()
    assert bundles.validate_bundle(destination, expected_sha256=recipe["manifest"]["sha256"],
                                   target=recipe["target"])


@pytest.mark.parametrize("error_type", [InterruptedError, KeyboardInterrupt])
def test_composition_failure_removes_long_stage_through_io_path(tmp_path, monkeypatch, error_type):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path, target="windows-x86_64")
    destination = tmp_path / "failed"
    outside = tmp_path / "keep"
    outside.write_bytes(b"not owned by composition")
    io_path, remove = bundles._io_path, shutil.rmtree
    error = error_type("failed after runtime extraction")
    removed = []

    class IOPath(type(tmp_path)):
        pass

    def fail_validation(folder, **options):
        assert folder == destination
        member = destination.joinpath(*("nested-" + "x" * 70 for _ in range(4)), "file")
        assert len(str(member)) > 259
        io_path(member.parent).mkdir(parents=True)
        io_path(member).write_bytes(b"long runtime member")
        raise error

    def cleanup(path, *args, **kwargs):
        assert isinstance(path, IOPath), "cleanup bypassed _io_path"
        assert path == io_path(destination)
        removed.append(path)
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(bundles, "_io_path", lambda path: IOPath(io_path(path)))
    monkeypatch.setattr(bundles, "validate_bundle", fail_validation)
    monkeypatch.setattr(shutil, "rmtree", cleanup)
    with pytest.raises(error_type) as caught:
        composition.compose(app, runtime, manifest, destination, recipe=recipe)
    assert caught.value is error
    assert removed == [io_path(destination)]
    assert not destination.exists()
    assert outside.read_bytes() == b"not owned by composition"


def test_one_exact_application_archive_is_shared_by_all_six_targets(tmp_path):
    app, descriptor = application(tmp_path)
    original = app.read_bytes()
    for target in sorted(bundles.TARGETS):
        host, _ = complete_host(tmp_path, app, descriptor, target)
        runtime = tmp_path / (target + ".zip")
        split = composition.package_runtime(host, app, runtime, expected_manifest_sha256=bundles.manifest_digest(host), target=target)
        assert split["composition"]["applicationContract"] == descriptor["contract"]
    assert app.read_bytes() == original


def include_reach(root, manifest, descriptor):
    body = b'exact independently frozen Reach archive'
    archive = root / composition.REACH_ARCHIVE
    archive.parent.mkdir(parents=True)
    archive.write_bytes(body)
    archive.chmod(0o644)
    manifest['files'].append(composition._facts(composition.REACH_ARCHIVE, body))
    manifest['files'].sort(key=lambda row: row['path'])
    manifest['build_inputs']['reach'] = {
        'selectionSha256': descriptor['contract']['reachSelectionSha256'],
        'version': '0.4.4', 'sourceRevision': 'f' * 40,
        'platform': composition.REACH_PLATFORMS[manifest['target']],
        'archive': {'path': composition.REACH_ARCHIVE, 'sha256': bundles._digest(archive), 'size': len(body)}}
    (root / bundles.MANIFEST).write_bytes(composition._json(manifest))


@pytest.mark.parametrize('target', sorted(bundles.TARGETS))
def test_reach_requirement_reuses_only_exact_complete_runtime(tmp_path, target):
    reach = b'{"original": "selected caller"}'
    app, descriptor = application(tmp_path, reach=reach)
    assert descriptor['contract']['reachSelectionSha256'] == hashlib.sha256(reach).hexdigest()
    host, original = complete_host(tmp_path, app, descriptor, target)
    with pytest.raises(ValueError, match='selected Amplifier Reach'):
        composition.package_runtime(host, app, tmp_path / 'missing.zip',
                                    expected_manifest_sha256=bundles.manifest_digest(host), target=target)
    include_reach(host, original, descriptor)
    runtime = tmp_path / 'runtime.zip'
    split = composition.package_runtime(host, app, runtime,
        expected_manifest_sha256=bundles.manifest_digest(host), target=target)
    newer, next_app = application(tmp_path, version='1.0.1', revision='b' * 40, reach=reach)
    value = composition.composed_manifest(next_app, split)
    assert value['build_inputs']['reach'] == original['build_inputs']['reach']
    assert value['version'] == '1.0.1'
    different, changed_app = application(tmp_path, version='1.0.2', revision='c' * 40, reach=reach + b' ')
    with pytest.raises(ValueError, match='different runtime'):
        composition.composed_manifest(changed_app, split)
    with zipfile.ZipFile(runtime) as archived:
        assert archived.read(composition.REACH_ARCHIVE) == b'exact independently frozen Reach archive'
    with composition._application_archive(newer)[0] as archived:
        assert archived.read(composition.REACH_SELECTION) == reach


def test_new_reach_contract_refuses_legacy_runtime_without_rewriting_original(tmp_path):
    app, runtime, _, _, host, original = selected(tmp_path)
    original_bytes = runtime.read_bytes()
    _, legacy = composition._read_runtime_manifest(runtime)
    _, current = application(tmp_path, version='1.0.1', revision='b' * 40, reach=b'new selected release')
    with pytest.raises(ValueError, match='different runtime'):
        composition.composed_manifest(current, legacy)
    assert runtime.read_bytes() == original_bytes
    assert 'reachSelectionSha256' not in legacy['composition']['applicationContract']


@pytest.mark.parametrize('change', ['selection', 'platform', 'source', 'missing', 'digest', 'size', 'path'])
def test_reach_runtime_binding_cannot_escape_original_inventory(tmp_path, change):
    app, descriptor = application(tmp_path, reach=b'selected release')
    host, original = complete_host(tmp_path, app, descriptor, 'linux-x86_64')
    include_reach(host, original, descriptor)
    record = original['build_inputs']['reach']
    if change == 'selection':
        record['selectionSha256'] = 'c' * 64
    elif change == 'platform':
        record['platform'] = 'macos-x86_64'
    elif change == 'source':
        record['sourceRevision'] = 'invalid'
    elif change == 'missing':
        del original['build_inputs']['reach']
    elif change == 'digest':
        record['archive']['sha256'] = 'c' * 64
    elif change == 'size':
        record['archive']['size'] += 1
    elif change == 'path':
        record['archive']['path'] = '../outside'
    (host / bundles.MANIFEST).write_bytes(composition._json(original))
    with pytest.raises(ValueError):
        composition.package_runtime(host, app, tmp_path / 'refused.zip',
            expected_manifest_sha256=bundles.manifest_digest(host), target='linux-x86_64')
    assert not (tmp_path / 'refused.zip').exists()


@pytest.mark.parametrize("target", ["darwin-aarch64", "darwin-x86_64"])
def test_final_runtime_verification_reuses_original_signed_bytes_read_only(tmp_path, target):
    app, runtime, _, _, host, original = selected(tmp_path, target=target)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    verified = composition.verify_runtime(host, app, runtime,
        expected_manifest_sha256=bundles.manifest_digest(host), target=target)
    assert verified["build_inputs"]["signing"] == original["build_inputs"]["signing"]
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_final_runtime_verification_refuses_stale_split_after_signed_host_changed(tmp_path):
    app, runtime, _, _, host, original = selected(tmp_path, target="darwin-aarch64")
    python = host / original["python"]
    python.write_bytes(b"a changed signed interpreter")
    original["files"] = [composition._facts(row["path"], python.read_bytes(), row["mode"])
                         if row["path"] == original["python"] else row for row in original["files"]]
    original["build_inputs"]["signing"]["files"][0]["sha256"] = bundles._digest(python)
    (host / bundles.MANIFEST).write_bytes(composition._json(original))
    before = runtime.read_bytes()
    with pytest.raises(ValueError, match="final complete host"):
        composition.verify_runtime(host, app, runtime,
            expected_manifest_sha256=bundles.manifest_digest(host), target="darwin-aarch64")
    assert runtime.read_bytes() == before


@pytest.mark.parametrize("change", ["bytes", "size", "mode", "symlink", "extra", "missing", "duplicate"])
def test_final_runtime_verification_checks_actual_archived_members(tmp_path, change):
    app, runtime, _, _, host, original = selected(tmp_path, target="darwin-aarch64")
    with zipfile.ZipFile(runtime) as archive:
        rows = [(copy.copy(info), archive.read(info)) for info in archive.infolist()]
    replacement = tmp_path / "changed-runtime.zip"
    with zipfile.ZipFile(replacement, "x") as archive:
        for info, body in rows:
            if info.filename == original["python"]:
                if change == "missing":
                    continue
                if change == "bytes":
                    body = b"x" * len(body)
                elif change == "size":
                    body += b"extra"
                elif change in {"mode", "symlink"}:
                    info.external_attr = ((stat.S_IFLNK if change == "symlink" else stat.S_IFREG) | 0o644) << 16
            archive.writestr(info, body)
        if change == "extra":
            archive.writestr("unlisted", b"extra")
        if change == "duplicate":
            repeated = next(row for row in rows if row[0].filename == original["python"])
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr(copy.copy(repeated[0]), repeated[1])
    with pytest.raises(ValueError, match="runtime member"):
        composition.verify_runtime(host, app, replacement,
            expected_manifest_sha256=bundles.manifest_digest(host), target="darwin-aarch64")


def test_verify_runtime_archive_checks_linux_case_distinct_members_without_extracting(tmp_path, monkeypatch):
    app, runtime, _, _, host, original = selected(tmp_path, target="linux-x86_64")
    # Add case-distinct Linux terminfo entries (e.g. 2621a vs 2621A) directly inside
    # the sealed ZIPs so verification works even on case-insensitive macOS APFS.
    extra = {
        "python/share/terminfo/2/2621a": b"lower-terminfo",
        "python/share/terminfo/2/2621A": b"upper-terminfo",
    }
    host_manifest = copy.deepcopy(original)
    for rel, body in extra.items():
        host_manifest["files"].append(composition._facts(rel, body, 0o644))
    host_manifest["files"].sort(key=lambda row: row["path"])
    host_manifest_raw = composition._json(host_manifest)
    host_manifest_sha = hashlib.sha256(host_manifest_raw).hexdigest()

    host_archive = tmp_path / "complete-host-linux.zip"
    with zipfile.ZipFile(host_archive, "x") as zf:
        for row in host_manifest["files"]:
            body = extra[row["path"]] if row["path"] in extra else (host / row["path"]).read_bytes()
            info = zipfile.ZipInfo(row["path"], date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = (stat.S_IFREG | row["mode"]) << 16
            zf.writestr(info, body)
        info = zipfile.ZipInfo(bundles.MANIFEST, date_time=(1980, 1, 1, 0, 0, 0))
        info.external_attr = (stat.S_IFREG | 0o644) << 16
        zf.writestr(info, host_manifest_raw)

    # Rebuild runtime ZIP with the same two extra terminfo entries.
    _, rt_manifest = composition._read_runtime_manifest(runtime)
    rt_manifest["files"].extend(composition._facts(rel, body, 0o644) for rel, body in extra.items())
    rt_manifest["files"].sort(key=lambda row: row["path"])
    rt_manifest["composition"]["inputSha256"] = composition.runtime_input_digest(
        rt_manifest, rt_manifest["composition"]["applicationContract"],
        application_version=rt_manifest["composition"]["applicationVersion"])
    rt_manifest_raw = composition._json(rt_manifest)
    rt_archive = tmp_path / "runtime-linux.zip"
    with zipfile.ZipFile(rt_archive, "x") as zf:
        for row in rt_manifest["files"]:
            body = extra[row["path"]] if row["path"] in extra else (host / row["path"]).read_bytes()
            info = zipfile.ZipInfo(row["path"], date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = (stat.S_IFREG | row["mode"]) << 16
            zf.writestr(info, body)
        info = zipfile.ZipInfo(bundles.MANIFEST, date_time=(1980, 1, 1, 0, 0, 0))
        info.external_attr = (stat.S_IFREG | 0o644) << 16
        zf.writestr(info, rt_manifest_raw)

    monkeypatch.setattr(bundles, "stage_archive", lambda *a, **k: pytest.fail("must verify in memory"))
    verified = composition.verify_runtime_archive(
        host_archive, app, rt_archive,
        expected_archive_sha256=bundles._digest(host_archive),
        expected_manifest_sha256=host_manifest_sha,
        target="linux-x86_64",
    )
    assert verified == rt_manifest
    with pytest.raises(ValueError, match="archive differs"):
        composition.verify_runtime_archive(
            host_archive, app, rt_archive,
            expected_archive_sha256="0" * 64,
            expected_manifest_sha256=host_manifest_sha,
            target="linux-x86_64",
        )


def test_new_app_reuses_old_runtime_without_changing_its_files_or_signatures(tmp_path):
    old_app, runtime, _, _, host, original = selected(tmp_path, target="darwin-aarch64")
    native_before = runtime.read_bytes()
    new_app, descriptor = application(tmp_path, "1.0.1", "e" * 40)
    manifest = tmp_path / "new.manifest.json"
    value = composition.write_manifest(new_app, runtime, manifest)
    recipe = {"schemaVersion": 1, "kind": "amplifier-release", "version": "1.0.1", "revision": "e" * 40,
              "target": original["target"], "sequence": 2, "application": asset(new_app, "v1.0.1"),
              "runtime": asset(runtime), "manifest": asset(manifest, "v1.0.1")}
    composition.compose(new_app, runtime, manifest, tmp_path / "new", recipe=recipe)
    assert runtime.read_bytes() == native_before
    assert value["build_inputs"]["signing"] == original["build_inputs"]["signing"]
    assert not list((tmp_path / "new").rglob("amplifier_unified-1.0.0.dist-info"))
    assert (tmp_path / "new" / composition.site_packages(original["target"]) / "amplifier_web/cli.py").read_text() == "VERSION = '1.0.1'\n"


@pytest.mark.parametrize("changed", ["dependency", "worker", "closure"])
def test_runtime_reuse_refuses_changed_dependency_or_native_input_closure(tmp_path, changed):
    _, runtime, _, _, _, _ = selected(tmp_path)
    kwargs = {"requires": ("worker==3.0.0",)} if changed == "dependency" else {}
    if changed == "worker":
        kwargs["worker"] = b'[project]\ndependencies=["new-module"]\n'
    app, _ = application(tmp_path, "1.0.1", "e" * 40, **kwargs)
    with pytest.raises(ValueError, match="different runtime|input closure"):
        composition.write_manifest(app, runtime, tmp_path / "refused.json",
                                   expected_runtime_inputs="0" * 64 if changed == "closure" else None)
    assert not (tmp_path / "refused.json").exists()


@pytest.mark.parametrize("field", ["application", "runtime", "manifest"])
def test_modified_selected_artifact_refuses_before_creating_stage(tmp_path, field):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    path = {"application": app, "runtime": runtime, "manifest": manifest}[field]
    with path.open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="selected release"):
        composition.compose(app, runtime, manifest, tmp_path / "stage", recipe=recipe)
    assert not (tmp_path / "stage").exists()


def test_wrong_target_and_unselected_manifest_refuse_without_side_effects(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    recipe["target"] = "windows-x86_64"
    with pytest.raises(ValueError, match="recipe"):
        composition.compose(app, runtime, manifest, tmp_path / "stage", recipe=recipe)
    recipe["target"] = "linux-x86_64"
    value = json.loads(manifest.read_bytes())
    value["source"] = "f" * 40
    manifest.write_bytes(composition._json(value))
    recipe["manifest"] = asset(manifest)
    with pytest.raises(ValueError, match="published exact combination"):
        composition.compose(app, runtime, manifest, tmp_path / "stage", recipe=recipe)
    assert not (tmp_path / "stage").exists()


def test_existing_destination_and_input_remain_untouched(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    destination = tmp_path / "kept"
    destination.mkdir()
    (destination / "chat").write_text("kept")
    with pytest.raises(FileExistsError):
        composition.compose(app, runtime, manifest, destination, recipe=recipe)
    assert (destination / "chat").read_text() == "kept"
    assert bundles._digest(app) == recipe["application"]["sha256"]


def rewrite_zip(path, change):
    with zipfile.ZipFile(path) as source:
        entries = [(row, source.read(row)) for row in source.infolist()]
    with zipfile.ZipFile(path, "w") as destination:
        for row, body in entries:
            row, body = change(row, body)
            destination.writestr(row, body)


def test_corrupt_app_member_with_selected_transport_fails_inventory_and_cleans_stage(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    rewrite_zip(app, lambda row, body: (row, body.replace(b"Amplifier", b"Tampered!")) if row.filename.endswith("index.html") else (row, body))
    recipe["application"] = asset(app)
    with pytest.raises(ValueError, match="release inventory"):
        composition.compose(app, runtime, manifest, tmp_path / "stage", recipe=recipe)
    assert not (tmp_path / "stage").exists()


@pytest.mark.parametrize("suffix", ["latest/download/file.zip", "v1/file.zip?x=1", "v1/file.zip#x", "v1/%2e%2e", "v1/../file", "../file.zip"])
def test_recipe_rejects_mutable_or_ambiguous_downloads(tmp_path, suffix):
    _, _, _, recipe, _, _ = selected(tmp_path)
    recipe["runtime"]["url"] = composition.RELEASE_URL + suffix
    with pytest.raises(ValueError):
        composition.validate_recipe(recipe)


@pytest.mark.parametrize("change", ["extra", "boolean_sequence", "zero_sequence", "short_hash", "oversized_manifest"])
def test_recipe_is_strict_and_bounds_metadata(tmp_path, change):
    _, _, _, recipe, _, _ = selected(tmp_path)
    if change == "extra":
        recipe["fallback"] = True
    elif change == "boolean_sequence":
        recipe["sequence"] = True
    elif change == "zero_sequence":
        recipe["sequence"] = 0
    elif change == "short_hash":
        recipe["application"]["sha256"] = "a"
    else:
        recipe["manifest"]["size"] = bundles.MAX_MANIFEST_BYTES + 1
    with pytest.raises(ValueError):
        composition.validate_recipe(recipe)


def native_recipe(tmp_path, *, target="windows-x86_64"):
    _, _, _, recipe, _, _ = selected(tmp_path, target=target)
    installer = tmp_path / "AmplifierSetup.exe"
    installer.write_bytes(b"final installer identity; never executed by the recipe reader")
    return {**recipe, "schemaVersion": 2, "native": {
        "product": "amplifier-client-windows", "version": "0.1.0-preview.4",
        "source": "b" * 40, "manifestSha256": "c" * 64,
        "packageKind": "windows-inno-complete-installer", "installer": asset(installer)}}


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
def test_v2_native_recipe_copies_bindings_without_changing_the_input(tmp_path, target):
    recipe = native_recipe(tmp_path, target=target)
    raw = composition._json(recipe)
    decoded = json.loads(raw)
    parsed = composition.validate_recipe(decoded, target=target)
    assert parsed == recipe
    parsed["native"]["source"] = "d" * 40
    parsed["native"]["installer"]["sha256"] = "e" * 64
    parsed["runtime"]["sha256"] = "f" * 64
    assert decoded == recipe
    assert composition._json(recipe) == raw


@pytest.mark.parametrize("schema", [1, 2])
def test_host_only_recipes_remain_valid_without_an_inferred_native_app(tmp_path, schema):
    _, _, _, recipe, _, _ = selected(tmp_path)
    recipe["schemaVersion"] = schema
    assert composition.validate_recipe(recipe) == recipe
    assert "native" not in recipe


def test_recipe_name_preserves_v1_and_distinguishes_v2_sequences(tmp_path):
    _, _, _, old, _, _ = selected(tmp_path)
    assert composition.recipe_name(old) == "amplifier-release-1.0.0-linux-x86_64.json"
    current = {**old, "schemaVersion": 2, "sequence": 2}
    assert composition.recipe_name(current) == "amplifier-release-1.0.0-linux-x86_64-2.json"
    assert composition.recipe_name({**current, "sequence": 3}) == "amplifier-release-1.0.0-linux-x86_64-3.json"
    with pytest.raises(ValueError):
        composition.recipe_name({**current, "target": "../outside"})


@pytest.mark.parametrize("patch", [
    {"product": "amplifier-client-macos"}, {"product": None},
    {"packageKind": "windows-inno-online-bootstrap"},
    {"version": None}, {"version": True}, {"version": "0.1"},
    {"version": "0.1.0-preview..4"}, {"version": "0.1.0+"},
    {"source": "main"}, {"source": True}, {"manifestSha256": "c" * 63},
    {"manifestSha256": None}, {"command": "cmd.exe"}, {"path": "C:\\other\\app.exe"},
    {"arguments": ["/SILENT"]}, {"signed": True},
])
def test_native_recipe_refuses_ambiguous_or_executable_metadata(tmp_path, patch):
    recipe = native_recipe(tmp_path)
    recipe["native"].update(patch)
    with pytest.raises(ValueError, match="native Windows release"):
        composition.validate_recipe(recipe)


@pytest.mark.parametrize("change", ["v1", "posix", "null", "missing", "extra", "schema-boolean", "schema-unknown"])
def test_native_recipe_requires_its_exact_supported_schema(tmp_path, change):
    recipe = native_recipe(tmp_path)
    if change == "v1": recipe["schemaVersion"] = 1
    elif change == "posix": recipe["target"] = "linux-aarch64"
    elif change == "null": recipe["native"] = None
    elif change == "missing": del recipe["native"]["installer"]
    elif change == "extra": recipe["fallback"] = "headless"
    elif change == "schema-boolean": recipe["schemaVersion"] = True
    else: recipe["schemaVersion"] = 3
    with pytest.raises(ValueError):
        composition.validate_recipe(recipe)


@pytest.mark.parametrize("patch", [
    {"url": "https://example.com/Amplifier.exe"},
    {"url": composition.RELEASE_URL + "latest/download/Amplifier.exe"},
    {"url": composition.RELEASE_URL + "v1/Amplifier.exe?command=run"},
    {"url": composition.RELEASE_URL + "v1/%2e%2e"},
    {"url": "file:///C:/Amplifier.exe"},
    {"size": True}, {"size": 0}, {"sha256": "wrong"}, {"command": "execute"},
])
def test_native_installer_uses_the_same_immutable_artifact_boundary(tmp_path, patch):
    recipe = native_recipe(tmp_path)
    recipe["native"]["installer"].update(patch)
    with pytest.raises(ValueError):
        composition.validate_recipe(recipe)


def test_native_installer_cannot_alias_a_host_payload(tmp_path):
    recipe = native_recipe(tmp_path)
    recipe["native"]["installer"] = dict(recipe["runtime"])
    with pytest.raises(ValueError, match="distinct release asset"):
        composition.validate_recipe(recipe)


def test_v1_retained_receipt_and_v2_native_recipe_compose_identical_host_bytes(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path, target="windows-x86_64")
    retained = composition._json(recipe)
    original = composition.compose(app, runtime, manifest, tmp_path / "original", recipe=json.loads(retained))
    installer = tmp_path / "AmplifierSetup.exe"
    installer.write_bytes(b"qualified separately; never a host composition input")
    newer = {**recipe, "schemaVersion": 2, "sequence": 2, "native": {
        "product": "amplifier-client-windows", "version": "0.1.0", "source": "b" * 40,
        "manifestSha256": "c" * 64, "packageKind": "windows-inno-complete-installer",
        "installer": asset(installer)}}
    current = composition.compose(app, runtime, manifest, tmp_path / "current", recipe=newer)
    assert current["manifest_sha256"] == original["manifest_sha256"]
    assert {p.relative_to(tmp_path / "current"): p.read_bytes() for p in (tmp_path / "current").rglob("*") if p.is_file()} == {
        p.relative_to(tmp_path / "original"): p.read_bytes() for p in (tmp_path / "original").rglob("*") if p.is_file()}
    assert composition._json(recipe) == retained
    assert composition.validate_recipe(json.loads(retained)) == recipe


def test_source_application_distribution_cannot_share_runtime_files(tmp_path):
    app, descriptor = application(tmp_path)
    host, value = complete_host(tmp_path, app, descriptor, "linux-x86_64")
    name = composition.site_packages(value["target"]) + "/worker-2.0.0.dist-info/RECORD"
    body = (host / name).read_bytes() + b"amplifier_web/cli.py,,\n"
    (host / name).write_bytes(body)
    value["files"] = [composition._facts(name, body) if row["path"] == name else row for row in value["files"]]
    (host / "bundle.json").write_bytes(composition._json(value))
    with pytest.raises(ValueError, match="share"):
        composition.package_runtime(host, app, tmp_path / "runtime.zip", expected_manifest_sha256=bundles.manifest_digest(host), target=value["target"])
    assert not (tmp_path / "runtime.zip").exists()


def downloaded_delivery(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    for path, name in ((app, "application.zip"), (runtime, "runtime.zip"), (manifest, "manifest.json")):
        shutil.copyfile(path, downloads / name)
    delivery = {"kind": "composed", "recipe": recipe, "target": recipe["target"], "manifestSha256": recipe["manifest"]["sha256"]}
    return downloads, delivery


def test_staged_delivery_keeps_real_recipe_without_inventing_full_archive_hash(tmp_path):
    from amplifier_web import consumer_updates as updates
    source, delivery = downloaded_delivery(tmp_path)
    assert updates.validate_delivery(delivery, version="1.0.0", target="linux-x86_64") == delivery
    staged = updates.stage_payload(source, tmp_path / "stage", delivery)
    assert staged["manifest_sha256"] == delivery["manifestSha256"]
    assert "sha256" not in delivery and "url" not in delivery
    for key, bad in (("manifestSha256", "0" * 64), ("target", "windows-x86_64")):
        with pytest.raises(ValueError):
            updates.validate_delivery({**delivery, key: bad}, version="1.0.0", target="linux-x86_64")


def staged_rows(folder):
    prefix = folder / composition.site_packages("linux-x86_64")
    rows = []
    for distribution in importlib.metadata.distributions(path=[str(prefix)]):
        row = {"name": distribution.metadata["Name"], "version": distribution.version,
               "direct": json.loads(distribution.read_text("direct_url.json"))}
        if row["name"] == "amplifier-unified":
            row["stamp"] = json.loads((prefix / "amplifier_web/release-source.json").read_bytes())
        rows.append(row)
    return sorted(rows, key=lambda row: row["name"])


async def test_composed_candidate_uses_ordinary_graph_probe_and_no_activation(tmp_path, monkeypatch):
    from amplifier_web import consumer_updates as updates, application_generations as generations
    from test_consumer_updates import fake_runner
    source, delivery = downloaded_delivery(tmp_path)
    preview = tmp_path / "readback"
    updates.stage_payload(source, preview, delivery)
    runner, calls = fake_runner(staged_rows(preview))
    home = tmp_path / "home"
    inventories, runtime_hashes = [], []
    verify, digest = bundles._verify_members, bundles._digest

    def inventory(folder, wanted, **options):
        inventories.append((Path(folder), len(wanted)))
        return verify(folder, wanted, **options)

    def hash_file(path, **options):
        if Path(path) == source / "runtime.zip":
            runtime_hashes.append(path)
        return digest(path, **options)

    monkeypatch.setattr(bundles, "_verify_members", inventory)
    monkeypatch.setattr(bundles, "_digest", hash_file)
    result = await updates.stage_candidate(home, source, delivery=delivery, version="1.0.0",
                                           revision="a" * 40, target="linux-x86_64", run=runner)
    assert result["consumerBundle"] == delivery
    assert len(calls) == 2 and (result["folder"] / "validated.json").is_file()
    assert generations.active(home) is None
    # Exactly one complete inventory before the probes and one afterward;
    # extraction and descriptor construction do not add runtime-wide scans.
    count = len(json.loads((source / "manifest.json").read_bytes())["files"])
    assert inventories == [(result["folder"] / "payload", count)] * 2
    assert runtime_hashes == [source / "runtime.zip"]
    assert updates.selected_runtime(result["folder"], result).sha256 == delivery["manifestSha256"]


@pytest.mark.parametrize("change", ["same-size", "extra", "link"])
async def test_composed_candidate_refuses_probe_mutation_before_qualification(tmp_path, change):
    from amplifier_web import consumer_updates as updates, application_generations as generations
    from test_consumer_updates import fake_runner
    source, delivery = downloaded_delivery(tmp_path)
    preview = tmp_path / "readback"
    updates.stage_payload(source, preview, delivery)
    ordinary, calls = fake_runner(staged_rows(preview))
    home = tmp_path / "home"

    async def probe(*args, **options):
        output = await ordinary(*args, **options)
        if args[4] == updates.components.GRAPH_PROBE:
            folder = Path(options["env"]["AMPLIFIER_CONSUMER_BUNDLE"])
            member = folder / composition.site_packages("linux-x86_64") / "amplifier_web/cli.py"
            if change == "same-size":
                member.write_bytes(b"x" * member.stat().st_size)
            elif change == "extra":
                (folder / "extra.py").write_text("unexpected")
            else:
                member.unlink()
                member.symlink_to(preview / composition.site_packages("linux-x86_64") / "amplifier_web/cli.py")
        return output

    with pytest.raises(ValueError):
        await updates.stage_candidate(home, source, delivery=delivery, version="1.0.0",
            revision="a" * 40, target="linux-x86_64", generation="d" * 32, run=probe)
    folder = generations.directory(home, "a" * 40, "d" * 32)
    assert len(calls) == 2
    assert not (folder / "validated.json").exists()
    assert generations.active(home) is None


def test_corrupt_runtime_with_selected_transport_is_rejected_by_composed_inventory(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    replacement = tmp_path / "corrupt-runtime.zip"
    with zipfile.ZipFile(runtime) as original, zipfile.ZipFile(replacement, "x") as changed:
        for info in original.infolist():
            body = original.read(info.filename)
            if info.filename == "python/bin/python3.13":
                body = b"x" * len(body)
            changed.writestr(info, body)
    recipe["runtime"] = asset(replacement)
    with pytest.raises(ValueError, match="release inventory"):
        composition.compose(app, replacement, manifest, tmp_path / "stage", recipe=recipe)
    assert not (tmp_path / "stage").exists()


@pytest.mark.parametrize("field", ["version", "source"])
def test_composition_keeps_original_runtime_identity_checks(tmp_path, field):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)

    def invalid_identity(row, body):
        if row.filename == bundles.MANIFEST:
            value = json.loads(body)
            value[field] = "not-a-release-identity"
            body = composition._json(value)
        return row, body

    rewrite_zip(runtime, invalid_identity)
    recipe["runtime"] = asset(runtime)
    # The combined manifest replaces these fields with the app's valid identity.
    # Extraction must still reject the malformed original runtime declaration.
    with pytest.raises(ValueError, match="bundle identity"):
        composition.compose(app, runtime, manifest, tmp_path / "stage", recipe=recipe)
    assert not (tmp_path / "stage").exists()


async def test_composed_candidate_cancellation_joins_its_application_copy_and_cleanup(tmp_path, monkeypatch):
    import asyncio
    from amplifier_web import consumer_updates as updates, application_generations as generations
    from test_consumer_updates import fake_runner
    from test_update_readiness import HeldOwner

    source, delivery = downloaded_delivery(tmp_path)
    before = {path.name: bundles._digest(path) for path in source.iterdir()}
    runner, calls = fake_runner([])
    home = tmp_path / "home"
    folder = generations.directory(home, "a" * 40, "d" * 32)
    read, remove = zipfile.ZipExtFile.read, shutil.rmtree
    copying, cleaning = HeldOwner(None, 1), HeldOwner(None, 1)
    members = set()

    def incoming(stream, *args, **kwargs):
        if stream.name.startswith("amplifier_web/") and (folder / "payload/bundle.json").exists():
            if not members:
                copying(None)
            members.add(stream.name)
        return read(stream, *args, **kwargs)

    def cleanup(path, *args, **kwargs):
        assert Path(path) == folder / "payload"
        cleaning(None)
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", incoming)
    monkeypatch.setattr(shutil, "rmtree", cleanup)
    task = asyncio.create_task(updates.stage_candidate(home, source, delivery=delivery, version="1.0.0",
        revision="a" * 40, target="linux-x86_64", generation="d" * 32, run=runner))
    try:
        await copying.started(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        copying.go()
        await cleaning.started(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and (folder / "payload").exists()
        cleaning.go()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert len(members) == 1 and not calls
        assert not (folder / "payload").exists() and not (folder / "validated.json").exists()
        assert generations.active(home) is None and (folder / "selection.json").exists()
        assert before == {path.name: bundles._digest(path) for path in source.iterdir()}
    finally:
        copying.go()
        cleaning.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(os.name == "nt", reason="Existing POSIX setup owner")
async def test_composed_fresh_setup_retains_exact_recipe_and_repeat_is_passive(tmp_path, monkeypatch):
    from amplifier_web import consumer_installation as setup, consumer_updates as updates
    from test_consumer_updates import fake_runner
    source, delivery = downloaded_delivery(tmp_path)
    preview = tmp_path / "readback"
    updates.stage_payload(source, preview, delivery)
    runner, calls = fake_runner(staged_rows(preview))
    monkeypatch.setattr(setup, "_target", lambda: "linux-x86_64")
    root = tmp_path / "installation"
    result = await setup.prepare(source, root, delivery=delivery, version="1.0.0", revision="a" * 40,
                                 target="linux-x86_64", run=runner)
    assert result["delivery"] == delivery and result["status"] == "installed"
    assert len(calls) == 2
    assert setup.baseline_qualification(root / "app")["consumerBundle"] == delivery
    repeated = await setup.prepare(source, root, delivery=delivery, version="1.0.0", revision="a" * 40,
                                   target="linux-x86_64", run=runner)
    assert repeated["status"] == "current" and len(calls) == 2


def test_bootstrap_composes_with_standard_library_only(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_bytes(composition._json(recipe))
    script = Path(__file__).resolve().parents[1] / "scripts/package_consumer_composition.py"
    result = subprocess.run([sys.executable, "-B", "-I", "-S", str(script), "compose",
                             "--application", str(app), "--runtime", str(runtime), "--manifest", str(manifest),
                             "--recipe", str(recipe_path), "--output", str(tmp_path / "stdlib-stage")],
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["manifest_sha256"] == recipe["manifest"]["sha256"]


@pytest.mark.parametrize("requirement", [
    "amplifier-unified==1.0.0",
    "Amplifier.Unified[server] >= 1.0",
    "amplifier__UNIFIED @ https://example.test/amplifier_unified.whl",
    "amplifier-unified ; python_version >= '3.13'",
    "amplifier-unified",
])
def test_reverse_dependency_does_not_reuse_incompatible_app_version(tmp_path, requirement):
    app, descriptor = application(tmp_path)
    host, value = complete_host(tmp_path, app, descriptor, "linux-x86_64")
    name = composition.site_packages(value["target"]) + "/worker-2.0.0.dist-info/METADATA"
    body = (host / name).read_bytes() + f"Requires-Dist: {requirement}\n".encode()
    (host / name).write_bytes(body)
    value["files"] = [composition._facts(name, body) if row["path"] == name else row for row in value["files"]]
    (host / "bundle.json").write_bytes(composition._json(value))
    runtime = tmp_path / "runtime.zip"
    composition.package_runtime(host, app, runtime, expected_manifest_sha256=bundles.manifest_digest(host), target=value["target"])
    composition.write_manifest(app, runtime, tmp_path / "original.json")
    new_app, _ = application(tmp_path, "1.0.1", "e" * 40)
    with pytest.raises(ValueError, match="original application version"):
        composition.write_manifest(new_app, runtime, tmp_path / "new.json")


@pytest.mark.parametrize("requirement", [
    pytest.param("amplifier-unified-llm-client @ git+https://github.com/microsoft/amplifier-bundle-dot-runner@main#subdirectory=modules/unified-llm-client",
                 id="actual-llm-client"),
    pytest.param("amplifier_unified_llm_client>=1", id="underscore-name"),
    pytest.param("amplifier.unified.tools", id="dotted-name"),
])
def test_similarly_named_distribution_does_not_pin_application(tmp_path, requirement):
    app, descriptor = application(tmp_path)
    host, value = complete_host(tmp_path, app, descriptor, "windows-aarch64")
    name = composition.site_packages(value["target"]) + "/worker-2.0.0.dist-info/METADATA"
    body = (host / name).read_bytes() + f"Requires-Dist: {requirement}\n".encode()
    (host / name).write_bytes(body)
    value["files"] = [composition._facts(name, body) if row["path"] == name else row for row in value["files"]]
    (host / "bundle.json").write_bytes(composition._json(value))
    original = {path: path.read_bytes() for path in host.rglob("*") if path.is_file()}
    runtime = tmp_path / "runtime.zip"
    split = composition.package_runtime(host, app, runtime,
        expected_manifest_sha256=bundles.manifest_digest(host), target=value["target"])
    assert split["composition"]["applicationVersion"] is None
    new_app, _ = application(tmp_path, "1.0.1", "e" * 40)
    manifest = tmp_path / "new.json"
    composition.write_manifest(new_app, runtime, manifest)
    recipe = {"schemaVersion": 1, "kind": "amplifier-release", "version": "1.0.1", "revision": "e" * 40,
              "target": value["target"], "sequence": 2, "application": asset(new_app, "v1.0.1"),
              "runtime": asset(runtime), "manifest": asset(manifest, "v1.0.1")}
    destination = tmp_path / "new"
    composition.compose(new_app, runtime, manifest, destination, recipe=recipe)
    assert (destination / name).read_bytes() == body
    assert (destination / composition.site_packages(value["target"]) / "amplifier_web/cli.py").read_text() == "VERSION = '1.0.1'\n"
    assert {path: path.read_bytes() for path in original} == original
