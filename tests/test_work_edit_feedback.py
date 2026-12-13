"""Default Work composition and real Core edit-feedback event delivery.

Uses the same immutable offline exports as ordinary Work media tests. No model,
network, compiler or linter installation is allowed during these tests. File
writes and committed patch receipts are driven explicitly; this does not claim
an installed-package/loop end-to-end test.
"""
import importlib
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace
import tomllib

import pytest

from amplifier_core import AmplifierSession
from amplifier_core.hooks import HookRegistry
from fixtures.ordinary_work_image_fixture import compose_work

ROOT = Path(__file__).resolve().parents[1]
HOOKS = {"hooks-python-check", "hooks-ts-check", "hooks-rust-check"}


class CallIdentity:
    """Weak-referenceable identity retained through committed patch delivery."""


def test_offline_edit_feedback_packages_are_pinned_without_host_dependencies():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages = {row["name"]: row for row in lock["package"]}
    pins = json.loads((ROOT / "scripts/default-installed-pins.json").read_text())
    repositories = {row["name"]: row for row in pins["repositories"]}
    for language, release in (("python", "0.3.2"), ("ts", "0.2.0"), ("rust", "0.4.2")):
        name = f"amplifier-module-hooks-{language}-check"
        library = f"amplifier-bundle-{language}-dev"
        pin = repositories[library]
        assert pin["packages"] == [".", f"modules/hooks-{language}-check"]
        assert packages[name]["version"] == packages[library]["version"] == release
        assert packages[name]["source"]["git"].endswith("#" + pin["commit"])
        assert packages[library]["source"]["git"].endswith("#" + pin["commit"])
        assert packages[name]["dependencies"] == [{"name": library}]
        assert not packages[library].get("dependencies")
        assert any(req.startswith(name + " @ ") for req in metadata["dependency-groups"]["work-media"])
        assert not any(name in req or library in req for req in metadata["project"]["dependencies"])


async def test_consumer_preparation_collects_declared_edit_hooks(tmp_path, monkeypatch):
    from amplifier_foundation import Bundle
    from amplifier_foundation.modules.batch import DependencyBatch
    from amplifier_web.host.components import prepare_bundle

    _, plan, roots = await compose_work(tmp_path, monkeypatch)
    # Isolate the changed declarations, not a second handwritten hook manifest.
    # This is the same collect-only preparation used by collect_consumer_inputs.
    selection = Bundle(name="work-feedback-collection", hooks=[
        row for row in plan["hooks"] if row["module"] in HOOKS])

    def refuse(*args, **kwargs):
        pytest.fail("Collect-only preparation attempted network or installation")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(DependencyBatch, "install", refuse)
    batch = DependencyBatch()
    await prepare_bundle(selection, strict=True, refresh_dependencies=True,
                         dependency_batch=batch, cache_dir=tmp_path / "cache")
    assert batch.names == {
        f"amplifier-module-hooks-{language}-check":
        roots[f"{language}_dev"] / f"modules/hooks-{language}-check"
        for language in ("python", "ts", "rust")
    }
    assert not batch.installed and batch.install_count == 0


@pytest.fixture
async def feedback(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("Edit feedback attempted a network operation")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    _, plan, _ = await compose_work(tmp_path, monkeypatch)
    rows = [row for row in plan["hooks"] if row["module"] in HOOKS]
    assert len(rows) == 3 and {row["module"] for row in rows} == HOOKS
    assert all(row["config"]["show_clean"] is False for row in rows)
    # A host without any language toolchain still delivers structure/complexity.
    monkeypatch.setenv("PATH", "")
    assert shutil.which("ruff") is None
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    session = AmplifierSession(plan)
    coordinator = session.coordinator
    assert isinstance(coordinator.hooks, HookRegistry)
    coordinator.register_capability("session.working_dir", str(tmp_path / "workspace"))
    call = SimpleNamespace(name="apply_patch", call_id="patch", identity=CallIdentity())
    coordinator.register_capability("tools.dispatch", SimpleNamespace(current_call=lambda _: call))
    for row in rows:
        module = importlib.import_module("amplifier_module_" + row["module"].replace("-", "_"))
        mounted = await module.mount(coordinator, row["config"])
        assert mounted["name"] == row["module"]
    for event in ("tool:post", "apply-patch:applied"):
        assert len(coordinator.hooks.list_handlers(event)[event]) == 3
    return coordinator.hooks, tmp_path / "workspace"


async def post(hooks, path, tool):
    if tool == "apply_patch":
        committed = await hooks.emit("apply-patch:applied", {"written_path": str(path)})
        assert committed.action == "continue" and not committed.context_injection
    return await hooks.emit("tool:post", {
        "tool_name": tool, "tool_call_id": "patch",
        "tool_input": {"file_path": "unconfirmed-mention"},
        "result": {"success": True, "output": {"file_path": str(path)}},
    })


@pytest.mark.parametrize("tool", ["write_file", "apply_patch"])
@pytest.mark.parametrize("suffix,source", [
    ("md", "# Notes\n"),
    ("py", "def answer():\n    return 42\n"),
    ("ts", "export function answer() { return 42; }\n"),
    ("js", "export function answer() { return 42; }\n"),
    ("rs", "fn answer() -> i32 { 42 }\n"),
])
async def test_clean_and_noncode_edits_are_quiet(feedback, suffix, source, tool):
    hooks, workspace = feedback
    path = workspace / f"clean.{suffix}"
    path.write_text(source)
    result = await post(hooks, path, tool)
    assert result.action == "continue"
    assert not result.context_injection and not result.user_message


@pytest.mark.parametrize("tool", ["write_file", "apply_patch"])
@pytest.mark.parametrize("suffix,language", [("py", "python"), ("ts", "ts"), ("js", "ts"), ("rs", "rust")])
async def test_oversized_edits_deliver_advisory_reminders(feedback, suffix, language, tool):
    hooks, workspace = feedback
    path = workspace / f"large.{suffix}"
    path.write_text(("# row\n" if suffix == "py" else "// row\n") * 505)
    result = await post(hooks, path, tool)
    assert result.action == "inject_context"
    assert f'<system-reminder source="hooks-{language}-check">' in result.context_injection
    assert "review prompts" in result.context_injection
    assert "TOOL-NOT-FOUND" not in result.context_injection
    assert result.ephemeral and result.append_to_last_tool_result
    repeated = await post(hooks, path, tool)
    assert repeated.action == "continue" and not repeated.context_injection


@pytest.mark.parametrize("tool", ["write_file", "apply_patch"])
@pytest.mark.parametrize("suffix,language", [("py", "python"), ("ts", "ts")])
async def test_complexity_warns_without_language_tools(feedback, suffix, language, tool):
    hooks, workspace = feedback
    source = ("def choose(value):\n" + "".join(
        f"    if value == {i}:\n        return {i}\n" for i in range(25)) + "    return -1\n"
        if suffix == "py" else "export function choose(value: number) {\n" + "".join(
        f"  if (value === {i}) {{ return {i}; }}\n" for i in range(25)) + "  return -1;\n}\n")
    path = workspace / f"complex.{suffix}"
    path.write_text(source)
    result = await post(hooks, path, tool)
    assert result.action == "inject_context"
    assert f'source="hooks-{language}-check"' in result.context_injection
    assert "complexity" in result.context_injection.lower()
    assert "TOOL-NOT-FOUND" not in result.context_injection


async def test_multilanguage_patch_keeps_every_hook_warning(feedback):
    hooks, workspace = feedback
    for suffix in ("py", "ts", "rs"):
        path = workspace / f"multi.{suffix}"
        path.write_text(("# row\n" if suffix == "py" else "// row\n") * 510)
        await hooks.emit("apply-patch:applied", {"written_path": str(path)})
    result = await hooks.emit("tool:post", {
        "tool_name": "apply_patch", "tool_call_id": "patch", "result": {"success": True},
    })
    assert result.action == "inject_context"
    for module in HOOKS:
        assert f'source="{module}"' in result.context_injection
