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


async def test_bound_dispatch_resolves_current_call_across_media_views_and_rejects_foreign(
    tmp_path, monkeypatch
):
    from amplifier_core.message_models import ToolCall
    from amplifier_web.host import media
    from test_tool_image_consumer_join import ScriptedReadProvider, actual_root

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    provider = ScriptedReadProvider(tmp_path / "image", read=False)
    session, _, _, _, _, host = await actual_root(tmp_path, provider)
    foreign = AmplifierSession(
        {"session": {"orchestrator": {"module": "loop-live"}, "context": {"module": "context-simple"}}}
    )
    try:
        native = session.coordinator
        loop = native.get("orchestrator")
        dispatch = native.get_capability("tools.dispatch")
        assert type(dispatch).__name__ == "BoundDispatch"
        binding = native.get_capability("web.media.construction")
        participant_view = binding.graph.participant("tool-filesystem")
        forged_view = SimpleNamespace(_bridge=binding.bridge, _participant="tool-filesystem")
        wrong_bridge = SimpleNamespace(_bridge=object(), _participant="tool-filesystem")

        with host.execution_registration(native, native.hooks) as (view, hooks):
            assert view is native.get_capability("web.media.registration")
            call = ToolCall(id="call-read", name="read_file", arguments={"file_path": "a.txt"})
            with loop.approved_dispatch.run_scope(view):
                with loop.approved_dispatch.call_scope(call, native.get("tools"), hooks, None):
                    for legitimate in (native, view, participant_view):
                        observed = dispatch.current_call(legitimate)
                        assert observed is not None
                        assert observed.call_id == "call-read"
                        assert observed.name == "read_file"
                    for untrusted in (foreign.coordinator, forged_view, wrong_bridge, object()):
                        assert dispatch.current_call(untrusted) is None

        # Even if media registration/construction are later cleared (e.g. degraded mode),
        # a module that was mounted with its verified _CoordinatorView still resolves.
        native.register_capability("web.media.registration", None)
        native.register_capability("web.media.construction", None)
        call2 = ToolCall(id="call-native", name="read_file", arguments={"file_path": "b.txt"})
        with loop.approved_dispatch.run_scope(native):
            with loop.approved_dispatch.call_scope(call2, native.get("tools"), native.hooks, None):
                assert dispatch.current_call(participant_view).call_id == "call-native"
                assert dispatch.current_call(native).call_id == "call-native"
                assert dispatch.current_call(forged_view) is None
    finally:
        await session.cleanup()


def _request_text(request) -> str:
    parts = []
    for message in request.messages:
        if isinstance(message.content, str):
            parts.append(message.content)
        elif isinstance(message.content, list):
            parts.extend(getattr(block, "text", str(block)) for block in message.content)
    return "\n".join(parts)


class _ScriptedEditProvider:
    name = "openai"
    default_model = "gpt-6.1-sol"
    config = {}

    def __init__(self, scripted_calls):
        self.scripted_calls = scripted_calls
        self.step = 0
        self.seen_requests = []

    def get_info(self):
        from amplifier_core import ProviderInfo
        return ProviderInfo(id=self.name, display_name=self.name, defaults={"model": self.default_model})

    def get_media_request_support_for_request(self, *, request, **kwargs):
        return {
            "v": 2,
            "positions": [
                {"message_index": i, "role": m.role}
                for i, m in enumerate(request.messages)
                if m.role in {"tool", "user"}
            ],
            "mime_types": ["image/png", "image/jpeg"],
        }

    async def request_budget(self, request, *, request_options=None, **kwargs):
        return {"estimated_input_tokens": 10, "input_limit_tokens": 10000, "context_token_budget": 9000}

    async def complete(self, request, **kwargs):
        from amplifier_core.message_models import ChatResponse, TextBlock
        self.seen_requests.append(request)
        if self.step < len(self.scripted_calls):
            block = self.scripted_calls[self.step]
            self.step += 1
            return ChatResponse(content=[block])
        return ChatResponse(content=[TextBlock(text="all edits checked")])

    def parse_tool_calls(self, response):
        from amplifier_core.message_models import ToolCall
        return [
            ToolCall(id=b.id, name=b.name, arguments=b.input)
            for b in response.content
            if b.type == "tool_call"
        ]


def _edit_feedback_plan(workspace: Path) -> dict:
    return {
        "session": {
            "orchestrator": {"module": "loop-live", "config": {"configured_bundle": True, "max_iterations": 8}},
            "context": {"module": "context-simple"},
        },
        "providers": [{"module": "provider-openai", "config": {"default_model": "gpt-6.1-sol"}}],
        "tools": [
            {
                "module": "tool-filesystem",
                "config": {
                    "working_dir": str(workspace),
                    "allowed_read_paths": [str(workspace)],
                    "allowed_write_paths": [str(workspace)],
                },
            },
            {
                "module": "tool-apply-patch",
                "config": {
                    "working_dir": str(workspace),
                    "allowed_write_paths": [str(workspace)],
                },
            },
        ],
        "hooks": [
            {
                "module": "hooks-python-check",
                "config": {
                    "checks": ["ruff", "complexity", "structure"],
                    "missing_tool_policy": "skip",
                    "show_clean": False,
                },
            },
            {"module": "hooks-ts-check", "config": {"checks": ["structure", "complexity"], "show_clean": False}},
            {"module": "hooks-rust-check", "config": {"checks": ["structure"], "show_clean": False}},
        ],
    }


async def _build_media_edit_session(tmp_path, workspace, provider):
    from amplifier_web.app_guidance import install_app_access
    from amplifier_web.attachments import install_media_context
    from amplifier_web.host import media
    from amplifier_web.host.storage import SessionStore
    from fixtures.narrow_tool_image_fixture import ActualConsumerLoader
    from test_tool_image_consumer_join import FiniteSourceHost

    class EditFeedbackLoader(ActualConsumerLoader):
        async def load(self, module_id, config, *, source_hint=None, coordinator=None):
            if module_id in {"loop-live", "context-simple", "tool-filesystem", "provider-openai"}:
                return await super().load(module_id, config, source_hint=source_hint, coordinator=coordinator)
            mod = importlib.import_module("amplifier_module_" + module_id.replace("-", "_"))

            async def mount(current):
                await mod.mount(current, config)

            return mount

    session = AmplifierSession(_edit_feedback_plan(workspace), session_id="media-edit-feedback-e2e")
    coordinator = session.coordinator
    coordinator.loader = EditFeedbackLoader(provider)
    coordinator.register_capability("session.working_dir", str(workspace))
    store = SessionStore(tmp_path / "sessions")
    media.bind_media(session, store)
    await session.initialize()

    async def checkpoint():
        canonical = store.save(session.session_id, await coordinator.get("context").get_messages(), {})
        media.acknowledge_media(coordinator, store, session.session_id, canonical)
        return canonical

    coordinator.register_capability("session.durable_checkpoint", checkpoint)
    await install_media_context(coordinator)
    coordinator.register_capability("web.work_effect_check", lambda name, args: _allow_effect())
    await install_app_access(coordinator, _noop_app_bridge, execution_role="root")
    await media.flush_adapters(coordinator)
    host = FiniteSourceHost(coordinator)
    coordinator.register_capability("live.host", host)
    return session, host


async def test_media_bound_session_apply_patch_and_write_file_deliver_feedback_and_preserve_outputs(
    tmp_path, monkeypatch
):
    """End-to-end regression test through real SessionMediaBinding, HostRegistrationView,
    BoundDispatch, loop-live, tool-filesystem, tool-apply-patch, and all 3 edit hooks.
    """
    pytest.importorskip("amplifier_module_hooks_python_check")
    pytest.importorskip("amplifier_module_hooks_ts_check")
    pytest.importorskip("amplifier_module_hooks_rust_check")
    pytest.importorskip("amplifier_module_tool_apply_patch")

    from amplifier_core.message_models import ToolCallBlock

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    monkeypatch.setenv("PATH", "")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    complex_py = (
        "def complex_fn(x):\n"
        + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(15))
        + "    return -1\n"
    )
    complex_ts = (
        "export function complexTs(x: number): number {\n"
        + "".join(f"  if (x === {i}) {{ return {i}; }}\n" for i in range(25))
        + "  return -1;\n}\n"
    )
    long_rs = "".join(f"pub fn f{i:03d}() -> i32 {{ {i} }}\n" for i in range(510))
    create_diff = lambda text: "\n".join("+" + line for line in text.splitlines()) + "\n"

    provider = _ScriptedEditProvider([
        ToolCallBlock(
            id="call-write-py", name="write_file",
            input={"file_path": str(workspace / "w_complex.py"), "content": complex_py},
        ),
        ToolCallBlock(
            id="call-patch-py", name="apply_patch",
            input={"type": "create_file", "path": "p_complex.py", "diff": create_diff(complex_py)},
        ),
        ToolCallBlock(
            id="call-patch-ts", name="apply_patch",
            input={"type": "create_file", "path": "p_complex.ts", "diff": create_diff(complex_ts)},
        ),
        ToolCallBlock(
            id="call-patch-rs", name="apply_patch",
            input={"type": "create_file", "path": "p_long.rs", "diff": create_diff(long_rs)},
        ),
    ])

    session, host = await _build_media_edit_session(tmp_path, workspace, provider)
    try:
        assert await session.execute("Run write_file and apply_patch across py, ts, rs") == "all edits checked"
        assert host.sealed

        all_messages = await session.coordinator.get("context").get_messages()
        tool_by_id = {m["tool_call_id"]: m for m in all_messages if m.get("role") == "tool"}
        for call_id in ("call-write-py", "call-patch-py", "call-patch-ts", "call-patch-rs"):
            assert tool_by_id[call_id]["content"] != "null", f"{call_id} tool result was clobbered to null"
        write_payload = json.loads(tool_by_id["call-write-py"]["content"])
        assert write_payload["file_path"].endswith("w_complex.py") and write_payload["bytes"] > 0

        steps = [_request_text(req) for req in provider.seen_requests[1:]]
        assert 'source="hooks-python-check"' in steps[0] and "w_complex.py" in steps[0]
        assert 'source="hooks-python-check"' in steps[1] and "p_complex.py" in steps[1]
        assert 'source="hooks-ts-check"' in steps[2] and "p_complex.ts" in steps[2]
        assert 'source="hooks-rust-check"' in steps[3] and "p_long.rs" in steps[3]
    finally:
        await session.cleanup()


async def _allow_effect():
    return {"allowed": True}


async def _noop_app_bridge(operation, args):
    return {"surfaces": [], "inputIds": []} if operation == "context.manifest" else {}
