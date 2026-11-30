"""Capture exact source snapshots and verify their independent wheel bindings."""
import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from packaging.version import Version

SPEC = importlib.util.spec_from_file_location("consumer_source_builder", Path(__file__).parents[1] / "scripts/consumer_runtime_sources.py")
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
