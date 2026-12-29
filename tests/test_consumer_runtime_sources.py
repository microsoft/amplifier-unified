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


def _commit_files(source: Path, files: dict[str, str]) -> str:
    for rel, body in files.items():
        target = source / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    git(source, "add", ".")
    git(source, "commit", "-qm", "Add fixture files")
    return git(source, "rev-parse", "HEAD")


def _update_selection_revision(selection: Path, uri: str, bindings: dict, revision: str) -> None:
    doc = json.loads(selection.read_text())
    doc["sources"][0]["revision"] = revision
    selection.write_text(json.dumps(doc))
    bindings[uri]["resolved_commit"] = revision


def test_capture_sources_uses_compact_8_hex_root_and_prunes_non_runtime_trees(tmp_path):
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    deep_live_module = (
        "modules/tool-context-intelligence-transcript/"
        "amplifier_module_tool_context_intelligence_transcript/session_transcript_tool.py"
    )
    assert len(deep_live_module) == 125

    live_files = {
        deep_live_module: "TOOL = 'transcript'\n",
        "modules/tool-x/amplifier_module_tool_x/tests/data.json": "{}\n",
        "behaviors/core.yaml": "bundle: {name: core}\n",
        "agents/helper.md": "# helper\n",
        "skills/test/SKILL.md": "# test skill\n",
        "context/tests/guide.md": "# guide\n",
        ".amplifier/skills/local-skill/SKILL.md": "# local skill\n",
        ".amplifier/modes/review.md": "# review mode\n",
        "docs/BUNDLE_GUIDE.md": "# bundle guide\n",
    }
    pruned_files = {
        "tests/test_example.py": "def test_ok(): pass\n",
        "test/unit_check.py": "def test_ok(): pass\n",
        "test-fixtures/misaligned/bundle.md": "# fixture\n",
        "evals/harness/run.py": "# eval\n",
        "evaluations/adopter/fixtures/repo/pyproject.toml": "[project]\nname='x'\n",
        "benchmarks/bench.py": "# bench\n",
        "amplifier-benchmark/cases/a.py": "# bench\n",
        "conformance/composition/fixtures/sample-good/modules/hooks-guard/amplifier_module_hooks_guard/__init__.py": "# c\n",
        ".github/workflows/ci.yml": "name: ci\n",
        # Very deep non-runtime eval & module-test fixtures (exceeding 259 if unpruned)
        ".amplifier/evaluations/tasks/01-evaluate-amplifier-bundle/workspace/"
        "amplifier-bundle-crusty-reminder/modules/hooks-crusty-reminder/"
        "amplifier_module_hooks_crusty_reminder/__init__.py": "# eval fixture\n",
        ".amplifier/digital-twin-universe/profiles/support/fixtures/metadata.json": "{}\n",
        "modules/tool-context-intelligence-upload/tests/fixtures/ground_truth/"
        "63cc3feb-564a-40de-9f8b-a7cb5fd510a4/context-intelligence/metadata.json": "{}\n",
        "docs/lanes/zc6t-lean-head-ship/patches/context-files/"
        "02-amplifier-bundle-amplifier-tester-amplifier-tester-awareness.md.lean.md": "# patch\n",
        "docs/patches/fix.patch": "---\n",
        "packaged_example/__pycache__/stale.cpython-313.pyc": "pyc",
    }
    revision = _commit_files(source, {**live_files, **pruned_files})
    _update_selection_revision(selection, uri, bindings, revision)

    payload = tmp_path / "payload"
    descriptor, _reqs = source_builder.capture_sources(
        selection, payload, {"packaged-example": wheel}, bindings
    )
    assert descriptor["sources"] == "runtime/sources.json"
    sources_doc = json.loads((payload / "runtime/sources.json").read_text())
    root_rel = sources_doc["sources"][0]["root"]
    assert root_rel.startswith("runtime/") and len(root_rel) == len("runtime/") + 8
    assert not root_rel.startswith("runtime/sources/")

    root_dir = payload / root_rel
    for rel in live_files:
        assert (root_dir / rel).is_file(), f"Live runtime file was unexpectedly pruned: {rel}"
    for rel in pruned_files:
        assert not (root_dir / rel).exists(), f"Non-runtime file should have been pruned: {rel}"

    # Deepest live module file stays strictly under 259 chars at worst-case Windows MAX_ROOT=59.
    file_len, folder_len = source_builder.windows_packaged_path_lengths(f"{root_rel}/{deep_live_module}")
    assert file_len == 257 < source_builder.WINDOWS_FILE_MAX_PATH
    assert folder_len == 230 <= source_builder.WINDOWS_FOLDER_MAX_PATH


def test_capture_sources_detects_short_identity_collision(tmp_path, monkeypatch):
    source_a, _sel, uri_a, wheel_a, bindings_a = source_input(tmp_path / "a" if (tmp_path / "a").mkdir() or True else tmp_path)
    source_b = tmp_path / "b" / "checkout"
    source_b.mkdir(parents=True)
    (source_b / "pyproject.toml").write_text('[project]\nname="packaged-second"\nversion="1.0.0"\ndependencies=[]\n')
    (source_b / "bundle.md").write_text("---\nbundle:\n  name: packaged-second\n  version: 1.0.0\n---\n")
    git(source_b, "init", "-q")
    git(source_b, "config", "user.name", "Packaging test")
    git(source_b, "config", "user.email", "packaging-test@example.invalid")
    git(source_b, "remote", "add", "origin", "https://github.com/example/packaged-second")
    git(source_b, "add", ".")
    git(source_b, "commit", "-qm", "Second fixture")
    rev_a = bindings_a[uri_a]["resolved_commit"]
    rev_b = git(source_b, "rev-parse", "HEAD")
    uri_b = "git+https://github.com/example/packaged-second@main"
    wheel_b = SimpleNamespace(version=Version("1.0.0"), sha256="d" * 64)

    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps({
        "schema_version": 1,
        "profiles": ["work"],
        "sources": [
            {"uri": uri_a, "revision": rev_a, "checkout": str(source_a), "packages": [{"path": ".", "extras": []}]},
            {"uri": uri_b, "revision": rev_b, "checkout": str(source_b), "packages": [{"path": ".", "extras": []}]},
        ],
    }))
    bindings = {**bindings_a, uri_b: {"resolved_commit": rev_b, "wheel_sha256": wheel_b.sha256}}
    wheels = {"packaged-example": wheel_a, "packaged-second": wheel_b}

    monkeypatch.setattr(source_builder, "_source_identity_hash", lambda _base, _rev: "deadbeef")
    with pytest.raises(ValueError, match="identity collision"):
        source_builder.capture_sources(selection, tmp_path / "payload", wheels, bindings)


@pytest.mark.parametrize("kind", ["file-over", "folder-over", "exact-fit"])
def test_capture_sources_enforces_windows_max_path_budget(tmp_path, kind):
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    # Worst-case Windows payload root (114) + '\' (1) + 'runtime/<8>' (16) + '\' (1) = 132.
    # Remaining budget: file <= 127 (259 - 132), parent folder <= 115 (247 - 132).
    if kind == "file-over":
        # 128-char relative path -> worst-case file len 260 > 259 (folder len 190 <= 247).
        rel = "modules/" + "m" * 50 + "/" + "f" * 66 + ".py"
        assert len(rel) == 128
    elif kind == "folder-over":
        # 116-char parent folder -> worst-case folder len 248 > 247, while file len 250 <= 259.
        rel = "modules/" + "d" * 53 + "/" + "e" * 54 + "/a"
        assert len(rel.rsplit("/", 1)[0]) == 116 and len(rel) == 118
    else:
        # Exact boundary fit: file len 259 (rel 127), folder len 247 (parent 115).
        rel = "modules/" + "d" * 53 + "/" + "e" * 53 + "/" + "f" * 11
        assert len(rel.rsplit("/", 1)[0]) == 115 and len(rel) == 127

    revision = _commit_files(source, {rel: "# budget probe\n"})
    _update_selection_revision(selection, uri, bindings, revision)

    payload = tmp_path / "payload"
    if kind == "exact-fit":
        source_builder.capture_sources(selection, payload, {"packaged-example": wheel}, bindings)
        sources_doc = json.loads((payload / "runtime/sources.json").read_text())
        root_rel = sources_doc["sources"][0]["root"]
        assert (payload / root_rel / rel).is_file()
    else:
        with pytest.raises(ValueError, match="Windows MAX_PATH budget"):
            source_builder.capture_sources(selection, payload, {"packaged-example": wheel}, bindings)
