"""Capture exact source snapshots and verify their independent wheel bindings."""
import importlib.util
import json
from pathlib import Path
import re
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


@pytest.mark.parametrize("compact_roots", [False, True])
def test_capture_sources_rollout_roots_and_prunes_non_runtime_trees(tmp_path, compact_roots):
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
    kwargs = {"compact_roots": True} if compact_roots else {}
    descriptor, _reqs = source_builder.capture_sources(
        selection, payload, {"packaged-example": wheel}, bindings, **kwargs
    )
    assert descriptor["sources"] == "runtime/sources.json"
    sources_doc = json.loads((payload / "runtime/sources.json").read_text())
    root_rel = sources_doc["sources"][0]["root"]
    if compact_roots:
        assert root_rel.startswith("runtime/") and len(root_rel) == len("runtime/") + 8
        assert not root_rel.startswith("runtime/sources/")
        file_len, folder_len = source_builder.windows_packaged_path_lengths(f"{root_rel}/{deep_live_module}")
        assert file_len == 257 < source_builder.WINDOWS_FILE_MAX_PATH
        assert folder_len == 230 <= source_builder.WINDOWS_FOLDER_MAX_PATH
    else:
        # A caller that names no target keeps runtime/sources/<24 hex>.
        assert root_rel.startswith("runtime/sources/") and len(root_rel) == len("runtime/sources/") + 24

    root_dir = payload / root_rel
    for rel in live_files:
        assert (root_dir / rel).is_file(), f"Live runtime file was unexpectedly pruned: {rel}"
    for rel in pruned_files:
        assert not (root_dir / rel).exists(), f"Non-runtime file should have been pruned: {rel}"


@pytest.mark.parametrize("compact_roots", [False, True])
def test_capture_sources_detects_short_identity_collision(tmp_path, monkeypatch, compact_roots):
    (tmp_path / "a").mkdir()
    source_a, _sel, uri_a, wheel_a, bindings_a = source_input(tmp_path / "a")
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

    def fake_hash(base, _rev, *, length=8):
        if length == 8:
            return "deadbeef"
        return ("deadbeef" + ("1" * 16 if "packaged-example" in base else "2" * 16))[:length]

    monkeypatch.setattr(source_builder, "_source_identity_hash", fake_hash)
    with pytest.raises(ValueError, match="identity collision"):
        source_builder.capture_sources(
            selection, tmp_path / "payload", wheels, bindings, compact_roots=compact_roots
        )


@pytest.mark.parametrize("compact_roots", [False, True])
@pytest.mark.parametrize("kind", ["file-over", "folder-over", "exact-fit"])
def test_capture_sources_enforces_windows_max_path_budget(tmp_path, compact_roots, kind):
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    # Worst-case Windows payload root (114) + '\' (1) + 'runtime/<8>' (16) + '\' (1) = 132.
    # Remaining budget: file <= 127 (259 - 132), parent folder <= 115 (247 - 132).
    # Enforced in both compact_roots=True and compact_roots=False (compact projection).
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
        source_builder.capture_sources(
            selection, payload, {"packaged-example": wheel}, bindings, compact_roots=compact_roots
        )
        sources_doc = json.loads((payload / "runtime/sources.json").read_text())
        root_rel = sources_doc["sources"][0]["root"]
        assert (payload / root_rel / rel).is_file()
    else:
        with pytest.raises(ValueError, match="Windows MAX_PATH budget"):
            source_builder.capture_sources(
                selection, payload, {"packaged-example": wheel}, bindings, compact_roots=compact_roots
            )


def test_capture_sources_protects_assets_referenced_by_bundle_behavior_profile_and_pyproject(tmp_path):
    """Referenced runtime assets inside otherwise-excluded directories are never pruned."""
    source, selection, uri, wheel, bindings = source_input(tmp_path)

    # Update root bundle.md and pyproject.toml with live references into evals/ and tests/.
    (source / "bundle.md").write_text(
        "---\n"
        "bundle:\n"
        "  name: packaged-example\n"
        "  version: 1.0.0\n"
        "  description: Uses tests/unreferenced_prose.py only in prose\n"
        "includes:\n"
        "  - bundle: behaviors/eval-skills.yaml\n"
        "  - bundle: evals/transitive-behavior.yaml\n"
        "---\n"
        "Follow @packaged-example:evals/context/rubric.md at runtime.\n"
        "```\n"
        "@packaged-example:tests/code_block_only.md\n"
        "```\n"
    )
    (source / "pyproject.toml").write_text(
        '[project]\n'
        'name="packaged-example"\n'
        'version="1.0.0"\n'
        'dependencies=[]\n'
        '[tool.hatch.build.targets.wheel.force-include]\n'
        '"tests/runtime_data/schema.json" = "packaged_example/schema.json"\n'
    )

    files = {
        # Live behavior referencing a skill file & directory inside evals/ plus a self-repo #subdirectory.
        "behaviors/eval-skills.yaml": (
            "bundle:\n"
            "  name: eval-skills\n"
            "  namespace_root: ..\n"
            "tools:\n"
            "  - module: tool-skills\n"
            "    config:\n"
            "      skills:\n"
            "        - \"@packaged-example:evals/skills/example/SKILL.md\"\n"
            "        - ../evals/skills/dir-skill\n"
            "  - module: custom-mod\n"
            "    source: git+https://github.com/example/packaged-example@main#subdirectory=evals/custom-mod\n"
        ),
        # Live profile referencing an agent inside evals/.
        "profiles/default.yaml": (
            "bundle:\n"
            "  name: default-profile\n"
            "agents:\n"
            "  include:\n"
            "    - evals/agents/grader.md\n"
        ),
        # Transitively included behavior inside evals/ referencing a file inside tests/.
        "evals/transitive-behavior.yaml": (
            "bundle:\n"
            "  name: transitive-eval\n"
            "context:\n"
            "  include:\n"
            "    - packaged-example:tests/shared/checklist.md\n"
        ),
        # Referenced assets (MUST be preserved):
        "evals/skills/example/SKILL.md": "# Referenced eval skill\n",
        "evals/skills/dir-skill/SKILL.md": "# Referenced dir skill\n",
        "evals/skills/dir-skill/references/guide.md": "# Companion guide\n",
        "evals/skills/dir-skill/__pycache__/ignored.pyc": "pyc",
        "evals/custom-mod/__init__.py": "CUSTOM = True\n",
        "evals/agents/grader.md": "# Grader agent\n",
        "evals/context/rubric.md": "# Rubric\n",
        "tests/shared/checklist.md": "# Checklist\n",
        "tests/runtime_data/schema.json": '{"ok": true}\n',
        # Declared sub-package rooted inside an otherwise-excluded directory (MUST be preserved,
        # while its own nested unreferenced tests/ directory is still pruned):
        "evals/my-pkg/pyproject.toml": '[project]\nname="eval-helper"\nversion="1.0.0"\ndependencies=[]\n',
        "evals/my-pkg/eval_helper/__init__.py": "HELPER = 1\n",
        "evals/my-pkg/tests/test_helper.py": "def test_helper(): pass\n",
        # Unreferenced non-runtime files (MUST still be pruned):
        "evals/harness/run.py": "# unreferenced eval harness\n",
        "tests/test_example.py": "def test_ok(): pass\n",
        "tests/unreferenced_prose.py": "# only mentioned in description prose\n",
        "tests/code_block_only.md": "# only inside fenced code block\n",
    }
    revision = _commit_files(source, files)

    wheel_helper = SimpleNamespace(version=Version("1.0.0"), sha256="e" * 64)
    doc = json.loads(selection.read_text())
    doc["sources"][0]["revision"] = revision
    doc["sources"][0]["packages"].append({"path": "evals/my-pkg", "extras": []})
    selection.write_text(json.dumps(doc))
    bindings[uri]["resolved_commit"] = revision
    bindings[f"{uri}#subdirectory=evals/my-pkg"] = {
        "resolved_commit": revision,
        "wheel_sha256": wheel_helper.sha256,
    }

    payload = tmp_path / "payload"
    source_builder.capture_sources(
        selection,
        payload,
        {"packaged-example": wheel, "eval-helper": wheel_helper},
        bindings,
    )
    sources_doc = json.loads((payload / "runtime/sources.json").read_text())
    root_dir = payload / sources_doc["sources"][0]["root"]

    protected = [
        "evals/transitive-behavior.yaml",
        "evals/skills/example/SKILL.md",
        "evals/skills/dir-skill/SKILL.md",
        "evals/skills/dir-skill/references/guide.md",
        "evals/custom-mod/__init__.py",
        "evals/agents/grader.md",
        "evals/context/rubric.md",
        "tests/shared/checklist.md",
        "tests/runtime_data/schema.json",
        "evals/my-pkg/pyproject.toml",
        "evals/my-pkg/eval_helper/__init__.py",
    ]
    for rel in protected:
        assert (root_dir / rel).is_file(), f"Referenced runtime asset was pruned: {rel}"

    pruned = [
        "evals/skills/dir-skill/__pycache__/ignored.pyc",
        "evals/my-pkg/tests/test_helper.py",
        "evals/harness/run.py",
        "tests/test_example.py",
        "tests/unreferenced_prose.py",
        "tests/code_block_only.md",
    ]
    for rel in pruned:
        assert not (root_dir / rel).exists(), f"Unreferenced non-runtime file should have been pruned: {rel}"


def test_capture_sources_protects_assets_in_single_and_multiline_yaml_flow_collections(tmp_path):
    """Single-line and multiline YAML flow sequences/mappings protect referenced assets from pruning."""
    source, selection, uri, wheel, bindings = source_input(tmp_path)

    (source / "bundle.md").write_text(
        "---\n"
        "bundle: {\n"
        "  name: packaged-example,\n"
        "  version: 1.0.0,\n"
        "}\n"
        "includes: [\n"
        "  {\n"
        "    bundle: evals/flow-behavior.yaml, # inline comment with ] and } ignored\n"
        "  },\n"
        "]\n"
        "context:\n"
        "  include: [\n"
        "    evals/context/rubric.md, # comment with ] must not close flow early\n"
        '    "evals/context/quoted.md",\n'
        "  ]\n"
        "---\n"
        "Included context.\n"
    )

    files = {
        # Single-line flow sequence in a live behavior:
        "behaviors/single-line-flow.yaml": (
            "bundle:\n"
            "  name: single-line-flow\n"
            "context:\n"
            "  include: [evals/context/single_line.md]\n"
        ),
        # Multiline flow sequence starting on the next line + block-sequence flow mapping with #subdirectory:
        "evals/flow-behavior.yaml": (
            "bundle:\n"
            "  name: flow-behavior\n"
            "agents:\n"
            "  include:\n"
            "    [\n"
            "      evals/agents/flow-grader.md,\n"
            "    ]\n"
            "tools:\n"
            "  - {\n"
            "      module: custom-flow-mod,\n"
            "      source: git+https://github.com/example/packaged-example@main#subdirectory=evals/custom-flow-mod,\n"
            "    }\n"
            "  - module: tool-skills\n"
            "    config:\n"
            "      skills: [\n"
            '        "@packaged-example:evals/skills/flow-skill/SKILL.md",\n'
            "        # comment line with ] and \" must be ignored\n"
            "      ]\n"
        ),
        # Referenced assets (MUST all be preserved):
        "evals/context/rubric.md": "# Multiline flow rubric\n",
        "evals/context/quoted.md": "# Multiline quoted flow context\n",
        "evals/context/single_line.md": "# Single-line flow context\n",
        "evals/agents/flow-grader.md": "# Flow grader agent\n",
        "evals/custom-flow-mod/__init__.py": "FLOW = True\n",
        "evals/skills/flow-skill/SKILL.md": "# Flow skill\n",
        # Unreferenced non-runtime file (MUST still be pruned):
        "evals/harness/unreferenced.py": "# unreferenced eval harness\n",
    }
    revision = _commit_files(source, files)
    _update_selection_revision(selection, uri, bindings, revision)

    payload = tmp_path / "payload"
    source_builder.capture_sources(selection, payload, {"packaged-example": wheel}, bindings)
    sources_doc = json.loads((payload / "runtime/sources.json").read_text())
    root_dir = payload / sources_doc["sources"][0]["root"]

    for rel in (
        "evals/flow-behavior.yaml",
        "evals/context/rubric.md",
        "evals/context/quoted.md",
        "evals/context/single_line.md",
        "evals/agents/flow-grader.md",
        "evals/custom-flow-mod/__init__.py",
        "evals/skills/flow-skill/SKILL.md",
    ):
        assert (root_dir / rel).is_file(), f"Flow-referenced runtime asset was pruned: {rel}"

    assert not (root_dir / "evals/harness/unreferenced.py").exists()


@pytest.mark.parametrize(
    ("manifest_body", "expected_kept"),
    [
        pytest.param(
            "bundle:\n  name: case-map\nmeta: {note: don't prune}\ncontext:\n  include: [evals/keep/me.md]\n",
            ["evals/keep/me.md"],
            id="apostrophe-in-flow-map",
        ),
        pytest.param(
            "bundle:\n  name: case-seq\ntags: [dev's, x]\ncontext:\n  include: [dev's, evals/keep/after_tags.md]\n",
            ["evals/keep/after_tags.md"],
            id="apostrophe-in-flow-seq",
        ),
        pytest.param(
            "bundle:\n  name: case-item\ntools:\n  - {module: a, note: it's ok}\n"
            "  - module: b\n    source: evals/keep\n"
            "  - {module: c, note: it's also ok, source: evals/keep_inline}\n",
            ["evals/keep/__init__.py", "evals/keep_inline/__init__.py"],
            id="apostrophe-in-seq-item-map",
        ),
        pytest.param(
            "bundle:\n  name: case-escaped\nmeta: {note: 'don''t } prune'}\n"
            "context:\n  include: [evals/keep/after_escaped.md]\n",
            ["evals/keep/after_escaped.md"],
            id="escaped-single-quote-in-flow",
        ),
        pytest.param(
            "bundle:\n  name: case-unclosed-flow\ncontext:\n  include: [\n"
            "    evals/keep/unclosed_a.md,\n    evals/keep/unclosed_b.md\n",
            ["evals/keep/unclosed_a.md", "evals/keep/unclosed_b.md"],
            id="unclosed-flow-at-eof",
        ),
        pytest.param(
            "bundle:\n  name: case-unclosed-quote\nmeta: {note: 'unclosed\n"
            "context:\n  include: [evals/keep/after_unclosed_quote.md]\n",
            ["evals/keep/after_unclosed_quote.md"],
            id="unclosed-quote-at-eof",
        ),
    ],
)
def test_capture_sources_apostrophes_in_plain_flow_scalars_and_unclosed_eof_flow(
    tmp_path, manifest_body, expected_kept
):
    """Apostrophes inside plain flow scalars and unclosed EOF flows never drop later references."""
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    files = {
        "behaviors/case.yaml": manifest_body,
        **{rel: "# kept\n" for rel in expected_kept},
        "evals/harness/unreferenced.py": "# unreferenced eval harness\n",
    }
    revision = _commit_files(source, files)
    _update_selection_revision(selection, uri, bindings, revision)

    payload = tmp_path / "payload"
    source_builder.capture_sources(selection, payload, {"packaged-example": wheel}, bindings)
    sources_doc = json.loads((payload / "runtime/sources.json").read_text())
    root_dir = payload / sources_doc["sources"][0]["root"]

    for rel in expected_kept:
        assert (root_dir / rel).is_file(), f"Referenced runtime asset was pruned: {rel}"
    assert not (root_dir / "evals/harness/unreferenced.py").exists()


def test_capture_sources_fails_loudly_if_protected_referenced_asset_exceeds_budget(tmp_path):
    """A referenced asset inside evals/ is protected, so if it blows MAX_PATH the build fails loudly."""
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    over_budget_skill = "evals/skills/" + "s" * 55 + "/" + "n" * 55 + "/SKILL.md"
    assert len(over_budget_skill) > 127

    revision = _commit_files(source, {
        "behaviors/eval.yaml": (
            "bundle:\n"
            "  name: eval-behavior\n"
            "skills:\n"
            f"  - {over_budget_skill}\n"
        ),
        over_budget_skill: "# Too deep\n",
    })
    _update_selection_revision(selection, uri, bindings, revision)

    with pytest.raises(ValueError, match="Windows MAX_PATH budget"):
        source_builder.capture_sources(selection, tmp_path / "payload", {"packaged-example": wheel}, bindings)


@pytest.mark.parametrize("target,compact", [
    ("windows-x86_64", True), ("windows-aarch64", True),
    ("linux-x86_64", False), ("linux-aarch64", False),
    ("darwin-x86_64", False), ("darwin-aarch64", False),
    ("macos-arm64", False), ("macos-x86_64", False),
])
def test_only_windows_targets_default_to_compact_source_roots(tmp_path, target, compact):
    source, selection, uri, wheel, bindings = source_input(tmp_path)
    # Fits the compact layout exactly (file 259). The legacy layout is 24 characters longer.
    rel = "modules/" + "d" * 53 + "/" + "e" * 53 + "/" + "f" * 11
    _update_selection_revision(selection, uri, bindings, _commit_files(source, {rel: "# budget probe\n"}))
    payload = tmp_path / "payload"

    source_builder.capture_sources(selection, payload, {"packaged-example": wheel}, bindings,
                                   compact_roots=source_builder.default_compact_roots(target))

    root = json.loads((payload / "runtime/sources.json").read_text())["sources"][0]["root"]
    assert re.fullmatch(r"runtime/[a-f0-9]{8}" if compact else r"runtime/sources/[a-f0-9]{24}", root)
    members = [p.relative_to(payload).as_posix() for p in (payload / root).rglob("*") if p.is_file()]
    over = source_builder.find_windows_path_budget_violations(members)
    assert not over if compact else [row[3] for row in over] == [f"{root}/{rel}"]
