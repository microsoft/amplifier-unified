"""Actual loop/Unified source join, not installed Worker or provider-wire proof."""
import asyncio
import base64
from contextlib import contextmanager
import copy
import hashlib
from pathlib import Path
import sys

import pytest
from amplifier_core import AmplifierSession, HookResult, ProviderInfo
from amplifier_core.message_models import ChatResponse, ToolCall, ToolCallBlock, TextBlock

from amplifier_web.host import media
from amplifier_web.host.storage import SessionStore
from amplifier_web.app_guidance import install_app_access
from amplifier_web.read_policy import mounted_read_file
from amplifier_module_loop_live.host import HostAdapter
from fixtures.narrow_tool_image_fixture import ActualConsumerLoader
from test_narrow_tool_images import picture


class ScriptedReadProvider:
    """Deterministic bottom: returns one actual read_file call, then text."""
    name = "openai"
    default_model = "gpt-6.1-sol"
    config = {}

    def __init__(self, path, *, read=True):
        self.path, self.read = path, read
        self.paths = [path] if read else []
        self.calls = 0
        self.counted = None
        self.capability = None
        self.observed = []
        self.checkpoint_seen = None

    def get_info(self):
        return ProviderInfo(id=self.name, display_name=self.name, defaults={"model": self.default_model})

    def get_media_request_support_for_request(self, *, request, **kwargs):
        return {"v": 2, "positions": [
            {"message_index": i, "role": m.role} for i, m in enumerate(request.messages)
            if m.role in {"tool", "user"}], "mime_types": ["image/png", "image/jpeg"]}

    async def request_budget(self, request, *, request_options=None, **kwargs):
        self.counted = request
        if any(media.NAMESPACE in (m.metadata or {}) for m in request.messages):
            self.capability.validate(request, purpose="count", request_options=request_options or {})
        return {"estimated_input_tokens": 10, "input_limit_tokens": 10000, "context_token_budget": 9000}

    async def complete(self, request, **kwargs):
        if any(media.NAMESPACE in (m.metadata or {}) for m in request.messages):
            assert request is self.counted, "Image count/send must share one private request"
            self.capability.validate(request, purpose="transport", request_options=kwargs)
            assert self.checkpoint_seen()
        images = [(m.role, m.tool_call_id, base64.b64decode(b.source["data"]))
                  for m in request.messages if isinstance(m.content, list)
                  for b in m.content if b.type == "image"]
        self.observed.append(images)
        self.calls += 1
        if self.calls <= len(self.paths):
            return ChatResponse(content=[ToolCallBlock(
                id="call-first-image" if self.calls == 1 else "call-followup-text",
                name="read_file", input={"file_path": str(self.paths[self.calls - 1])})])
        return ChatResponse(content=[TextBlock(text="offline completion")])

    def parse_tool_calls(self, response):
        return [ToolCall(id=b.id, name=b.name, arguments=b.input)
                for b in response.content if b.type == "tool_call"]


class FiniteSourceHost(HostAdapter):
    """Public late-registration protocol used by Unified's Worker adapter.

    This is a source integration fixture, not a substitute Worker harness.
    It invokes production app-access/Work wrappers and media registration gates.
    """
    def __init__(self, native):
        self.native = native
        self.sealed = False

    @contextmanager
    def execution_registration(self, coordinator, hooks):
        assert coordinator is self.native
        with media.hook_configuration(coordinator):
            view = media.registration_coordinator(coordinator)
            yield view, view.hooks
        self.sealed = media.seal_hook_graph(coordinator)

    async def prepare_execution(self, loop, coordinator, providers):
        from amplifier_web.host.session import SelectedProvider
        transform = self.native.get_capability("web.provider_transform")
        return self.native.get_capability("live.runtime"), {
                      name: SelectedProvider(provider, {"model": provider.default_model}, transform)
                      for name, provider in providers.items()}, None


async def actual_root(tmp_path, provider, *, post=None, store=None, deny_work=False, bridge=None):
    plan = {"session": {"orchestrator": {"module": "loop-live", "config": {
                "configured_bundle": True, "max_iterations": 4}},
            "context": {"module": "context-simple"}},
        "providers": [{"module": "provider-openai", "config": {
            "default_model": "gpt-6.1-sol"}}],
        "tools": [{"module": "tool-filesystem", "config": {
            "working_dir": str(tmp_path), "allowed_read_paths": [str(tmp_path)]}}]}
    session = AmplifierSession(plan, session_id="root-consumer-join")
    coordinator = session.coordinator
    coordinator.loader = ActualConsumerLoader(provider)
    store = store or SessionStore(tmp_path / "sessions")
    media.bind_media(session, store)
    try:
        await session.initialize()
        loop = coordinator.get("orchestrator")
        if not hasattr(loop, "_media_consumer"):
            pytest.fail("Selected actual loop must initialize its own media consumer")
        cap = coordinator.get_capability(media.NAMESPACE)
        provider.capability = cap
        report = cap.report("test", event="readiness", outcome="inspect")
        assert report["consumers"]["loop-live"]["ready"] is False
        assert coordinator.get_capability("session.durable_checkpoint") is None
        snapshots = []
        async def checkpoint():
            canonical = store.save(session.session_id,
                await coordinator.get("context").get_messages(), {})
            media.acknowledge_media(coordinator, store, session.session_id, canonical)
            snapshots.append(copy.deepcopy(canonical))
            return canonical
        coordinator.register_capability("session.durable_checkpoint", checkpoint)
        from amplifier_web.attachments import install_media_context
        await install_media_context(coordinator)
        provider.checkpoint_seen = lambda: bool(snapshots and any(
            media.NAMESPACE in (row.get("metadata") or {}) for row in snapshots[-1]))
        checks = []
        async def work_check(name, arguments):
            checks.append((name, copy.deepcopy(arguments)))
            # Synthetic host decision; the mounted Work wrapper is real.
            return {"allowed": not (deny_work and arguments.get("file_path") == str(provider.path))}
        async def app_bridge(operation, args):
            if bridge is not None:
                response = await bridge(operation, args)
                if response is not None:
                    return response
            if operation == "context.prepare":
                return {}
            if operation == "context.manifest":
                return {"surfaces": [], "inputIds": []}
            return {}
        coordinator.register_capability("web.work_effect_check", work_check)
        await install_app_access(coordinator, app_bridge, execution_role="root")
        await media.flush_adapters(coordinator)
        dispatch = coordinator.get_capability("tools.dispatch")
        assert type(dispatch).__name__ == "BoundDispatch"
        assert dispatch is not loop.approved_dispatch
        assert mounted_read_file(coordinator) is not None
        if post:
            media.registration_hooks(coordinator).register("tool:post", post, priority=900, name="join-post")
        host = FiniteSourceHost(coordinator)
        coordinator.register_capability("live.host", host)
        return session, store, checkpoint, snapshots, checks, host
    except BaseException:
        await session.cleanup()
        raise


async def test_host_registration_view_forwards_only_its_exact_post_route(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    provider = ScriptedReadProvider(tmp_path / "image", read=False)
    session, _, _, _, _, host = await actual_root(tmp_path, provider)
    try:
        native = session.coordinator
        loop = native.get("orchestrator")
        with host.execution_registration(native, native.hooks) as (view, hooks):
            assert await loop._media_consumer.refresh()
        assert host.sealed
        event = {"tool_name": "read_file", "tool_call_id": "actual-route", "result": None}
        boundary = view.get_capability("session.media.tool_post")
        settled = await boundary(event, hooks=hooks, coordinator=view)
        assert settled["complete"] is True and settled["result"] is None
        for args in ({"hooks": native.hooks, "coordinator": view},
                     {"hooks": hooks, "coordinator": object()}):
            with pytest.raises(ValueError):
                await boundary(event, **args)
    finally:
        await session.cleanup()


@pytest.mark.parametrize("format", ["PNG", "JPEG"])
@pytest.mark.parametrize("redact", [False, True])
async def test_actual_consumer_first_read_without_manual_readiness(tmp_path, monkeypatch, format, redact):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    path, original = picture(tmp_path, format)
    posts = []
    async def post(event, data):
        posts.append(data["tool_call_id"])
        return HookResult(action="modify", data={"result": None}) if redact else HookResult()
    provider = ScriptedReadProvider(path)
    session, store, checkpoint, snapshots, checks, host = await actual_root(tmp_path, provider, post=post)
    try:
        assert await session.execute("Inspect the authorized local image") == "offline completion"
        assert host.sealed
        assert posts == ["call-first-image"]
        assert checks == [("read_file", {"file_path": str(path)})]
        assert provider.calls == 2
        assert provider.observed[-1] == ([] if redact else [("tool", "call-first-image", original)])
        canonical = await checkpoint()
        refs = [row for row in canonical if media.NAMESPACE in (row.get("metadata") or {})]
        assert bool(refs) is (not redact)
        assert not session.coordinator.get_capability("web.media.request_only").requests
    finally:
        await session.cleanup()
    assert provider.capability.report("test", event="readiness", outcome="inspect")[
        "consumers"]["loop-live"]["ready"] is False
    if redact:
        return
    path.unlink()
    reload_provider = ScriptedReadProvider(path, read=False)
    resumed, _, checkpoint, _, checks, host = await actual_root(tmp_path, reload_provider, store=store)
    try:
        loaded, _ = store.load("root-consumer-join")
        await resumed.coordinator.get("context").set_messages(loaded)
        await checkpoint()
        await resumed.execute("Use the retained image without replay")
        assert reload_provider.observed == [[("tool", "call-first-image", original)]]
        assert checks == [] and host.sealed
    finally:
        await resumed.cleanup()


@pytest.mark.parametrize("failure", ["post-null", "read-policy", "work-denial"])
async def test_actual_loop_image_refusal_then_plaintext_recovery(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    path, _ = picture(tmp_path)
    text = tmp_path / "plaintext"
    text.write_text("plaintext after refused image")
    provider = ScriptedReadProvider(path)
    provider.paths.append(text)
    async def post(event, data):
        if failure == "post-null" and data["tool_call_id"] == "call-first-image":
            return HookResult(action="modify", data={"result": None})
        return HookResult()
    session, _, checkpoint, _, checks, host = await actual_root(
        tmp_path, provider, post=post, deny_work=failure == "work-denial")
    try:
        if failure == "read-policy":
            mounted_read_file(session.coordinator).denied_read_paths = [str(path)]
        assert await session.execute("Read image then plaintext") == "offline completion"
        canonical = await checkpoint()
        assert host.sealed and provider.calls == 3
        assert all(images == [] for images in provider.observed)
        assert not any(media.NAMESPACE in (row.get("metadata") or {}) for row in canonical)
        results = [row for row in canonical if row.get("role") == "tool"]
        assert results[0]["tool_call_id"] == "call-first-image"
        assert results[-1]["tool_call_id"] == "call-followup-text"
        assert "plaintext after refused image" in results[-1]["content"]
        assert checks[-1] == ("read_file", {"file_path": str(text)})
    finally:
        await session.cleanup()


async def test_live_composer_checkpoints_inline_upload_before_transport(tmp_path, monkeypatch):
    from amplifier_module_loop_live.runtime import Input, Runtime
    from amplifier_web.attachments import encode, save

    home = tmp_path / "app"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    path, original = picture(tmp_path)
    encoded = base64.b64encode(original).decode()
    upload = save(home, path.name, encoded)
    class UploadProvider(ScriptedReadProvider):
        async def complete(self, request, **kwargs):
            assert any(((row.get("metadata") or {}).get("amplifier_input") or {}).get("id")
                       == command.id for row in snapshots[-1])
            return await super().complete(request, **kwargs)
    provider = UploadProvider(path, read=False)
    # A different selected model is not a host decision.
    provider.default_model = "fixture-vision"
    session, store, checkpoint, snapshots, _, host = await actual_root(tmp_path, provider)
    runtime = Runtime(session.session_id)
    session.coordinator.register_capability("live.runtime", runtime)
    session.coordinator.register_capability("live.attachments.encode", encode)
    command = Input("user", "Inspect my upload", attachments=({"id": upload["id"]},))
    execution = asyncio.create_task(session.execute(""))
    try:
        await runtime.submit(command)
        async with asyncio.timeout(5):
            while not any(row["type"] == "generation.finished" for row in runtime.events):
                if execution.done():
                    await execution
                    pytest.fail("Live loop ended without a generation")
                await asyncio.sleep(0.01)
        assert host.sealed
        assert provider.observed == [[("user", None, original)]]
        rows = await checkpoint()
        user = next(row for row in rows if row["role"] == "user"
                    and ((row.get("metadata") or {}).get("amplifier_input") or {}).get("id") == command.id)
        assert user["metadata"]["amplifier_input"]["id"] == command.id
        assert media.NAMESPACE not in user["metadata"]
        assert encoded in (store.directory(session.session_id) / "transcript.jsonl").read_text()
        assert not list((store.directory(session.session_id) / "media" / "assets").glob("*"))
    finally:
        if not execution.done():
            await runtime.submit(Input("stop"))
        try:
            await asyncio.gather(asyncio.wait_for(execution, timeout=5), return_exceptions=True)
        finally:
            await session.cleanup()


async def test_new_process_rehydrates_checkpoint_without_source_or_tool_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    path, original = picture(tmp_path)
    provider = ScriptedReadProvider(path)
    session, store, checkpoint, _, _, _ = await actual_root(tmp_path, provider)
    try:
        await session.execute("Read the image")
        await checkpoint()
    finally:
        await session.cleanup()
    path.unlink()
    script = """
import asyncio, hashlib, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_tool_image_consumer_join import actual_root, ScriptedReadProvider

async def main():
    root = Path(sys.argv[1])
    provider = ScriptedReadProvider(Path(sys.argv[2]), read=False)
    session, store, checkpoint, _, checks, host = await actual_root(root, provider)
    try:
        rows, _ = store.load(session.session_id)
        await session.coordinator.get('context').set_messages(rows)
        await checkpoint()
        await session.execute('Use the saved image')
        assert not checks and host.sealed
        [[(role, call_id, pixels)]] = provider.observed
        assert (role, call_id) == ('tool', 'call-first-image')
        print(hashlib.sha256(pixels).hexdigest())
    finally:
        await session.cleanup()

asyncio.run(main())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(tmp_path), str(path),
        cwd=Path(__file__).resolve().parents[1],
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        output, errors = await asyncio.wait_for(process.communicate(), timeout=15)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, errors.decode()
    assert output.strip().decode() == hashlib.sha256(original).hexdigest()

@pytest.mark.parametrize("issued", [True, False], ids=["admitted-upload", "unissued-history"])
async def test_resumed_composer_refs_share_count_and_send_without_rewriting_history(tmp_path, monkeypatch, issued):
    """Seed a future reference-format row beside a real legacy inline image."""
    from io import BytesIO
    from uuid import uuid4
    from amplifier_module_loop_live.runtime import Input
    from amplifier_web.attachments import save, encode

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    path, png = picture(tmp_path, "PNG")
    _, jpeg = picture(tmp_path, "JPEG")
    original = ScriptedReadProvider(path, read=False)
    session, store, checkpoint, _, _, _ = await actual_root(tmp_path, original)
    try:
        media_store = session.coordinator.get_capability("web.media.store")
        refs = []
        content = []
        for label, body, mime in (("first", png, "image/png"), ("second", jpeg, "image/jpeg"),
                                  ("repeat", png, "image/png")):
            origin = {"kind": "upload", "session_id": session.session_id, "id": uuid4().hex}
            staged = media_store.ingest_sync({"stream": BytesIO(body), "mime": mime},
                source_format="image-bytes", origin=origin, policy=None)["staged_refs"]
            media_store.classify_origin(origin, classification="composer-upload")
            media_store.publish_sync(staged, origin=origin, disposition="retain")
            refs.extend(staged)
            content.extend([{"type": "text", "text": label},
                            {"type": "text", "text": f"[Session image {staged[0]['sha256']}]"}])
        reference = {"role": "user", "content": content, "metadata": {media.NAMESPACE: {"refs": refs}}}
        upload = save(tmp_path / "app", "legacy.jpg", base64.b64encode(jpeg).decode())
        command = Input("user", "Already inline", attachments=({"id": upload["id"]},))
        legacy = {"role": "user", "content": list(encode(command, session.coordinator if issued else None)),
                  "metadata": {"amplifier_input": {"id": command.id}}}
        rows = [legacy, {"role": "assistant", "content": "OK"}, reference]
        await session.coordinator.get("context").set_messages(rows)
        rows = await checkpoint()
    finally:
        await session.cleanup()
    path.unlink()
    class ReplayProvider(ScriptedReadProvider):
        async def complete(self, request, **kwargs):
            assert request is self.counted and self.checkpoint_seen()
            self.reference_blocks = [
                [b.text if b.type == "text" else b.source["media_type"] for b in m.content]
                for m in request.messages if isinstance(m.content, list) and
                any(getattr(b, "text", None) == "first" for b in m.content)]
            return await super().complete(request, **kwargs)

    replay = ReplayProvider(path, read=False)
    resumed, _, checkpoint, _, tool_calls, host = await actual_root(tmp_path, replay, store=store)
    try:
        loaded, _ = store.load(resumed.session_id)
        assert loaded == rows
        await resumed.coordinator.get("context").set_messages(loaded)
        await checkpoint()
        await resumed.execute("Compare the saved images")
        assert host.sealed and not tool_calls
        expected = ([jpeg] if issued else []) + [png, jpeg, png]
        assert replay.observed == [[("user", None, body) for body in expected]]
        assert replay.reference_blocks == [["first", "image/png", "second", "image/jpeg",
                                            "repeat", "image/png"]]
        assert (await checkpoint())[:len(rows)] == rows
    finally:
        await resumed.cleanup()


def _rename_canonical_tool(rows, call_id, new_name):
    tampered = copy.deepcopy(rows)
    for row in tampered:
        if row.get("role") == "assistant":
            for call in row.get("tool_calls") or []:
                if call.get("id") == call_id:
                    call["tool"] = new_name
            for block in row.get("content") if isinstance(row.get("content"), list) else ():
                if isinstance(block, dict) and block.get("id") == call_id:
                    block["name"] = new_name
        elif row.get("role") == "tool" and row.get("tool_call_id") == call_id:
            row["name"] = new_name
    return tampered


async def test_computers_screenshot_publishes_hydrates_and_reloads_without_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    _, original = picture(tmp_path, "PNG")
    encoded = base64.b64encode(original).decode()
    dispatches = []
    call_input = {"operation": "call", "method": "desktop.observe",
                  "params": {"target": {"kind": "display", "display_id": 1}, "accessibility": False}}

    async def computers_bridge(operation, args):
        if operation == "dispatch" and args.get("action") == "computers.call":
            dispatches.append(copy.deepcopy(args))
            return {"accepted": True, "result": {"content": [
                {"type": "text", "text": '{"ok": true}'},
                {"type": "image", "mimeType": "image/png", "data": encoded},
            ]}}
        return None

    class ScriptedComputerProvider(ScriptedReadProvider):
        async def complete(self, request, **kwargs):
            if any(media.NAMESPACE in (m.metadata or {}) for m in request.messages):
                assert request is self.counted, "Image count/send must share one private request"
                self.capability.validate(request, purpose="transport", request_options=kwargs)
                assert self.checkpoint_seen()
            images = [(m.role, m.tool_call_id, base64.b64decode(b.source["data"]))
                      for m in request.messages if isinstance(m.content, list)
                      for b in m.content if b.type == "image"]
            self.observed.append(images)
            self.calls += 1
            if self.calls == 1 and self.read:
                return ChatResponse(content=[ToolCallBlock(
                    id="call-computer-observe", name="computers", input=call_input)])
            return ChatResponse(content=[TextBlock(text="offline completion")])

    provider = ScriptedComputerProvider(tmp_path / "unused")
    session, store, checkpoint, _, checks, host = await actual_root(
        tmp_path, provider, bridge=computers_bridge)
    try:
        assert await session.execute("Observe the screen") == "offline completion"
        assert host.sealed and len(dispatches) == 1
        assert checks == [("computers", call_input)]
        assert provider.calls == 2
        assert provider.observed[-1] == [("tool", "call-computer-observe", original)]
        canonical = await checkpoint()
        assert any(media.NAMESPACE in (row.get("metadata") or {}) for row in canonical)
    finally:
        await session.cleanup()

    reload_provider = ScriptedComputerProvider(tmp_path / "unused", read=False)
    resumed, _, checkpoint, _, checks, host = await actual_root(
        tmp_path, reload_provider, store=store)
    try:
        loaded, _ = store.load("root-consumer-join")
        await resumed.coordinator.get("context").set_messages(loaded)
        await checkpoint()
        await resumed.execute("Describe the saved screenshot")
        assert reload_provider.observed == [[("tool", "call-computer-observe", original)]]
        assert checks == [] and host.sealed

        # Renaming the canonical tool call cannot borrow the original tool's classification.
        await resumed.coordinator.get("context").set_messages(
            _rename_canonical_tool(loaded, "call-computer-observe", "other_tool"))
        await checkpoint()
        reload_provider.observed.clear()
        await resumed.execute("Attempt tampered replay")
        assert reload_provider.observed == [[]]
    finally:
        await resumed.cleanup()


async def test_app_control_multi_image_publishes_hydrates_and_reloads(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    _, png = picture(tmp_path, "PNG")
    _, jpeg = picture(tmp_path, "JPEG")
    call_input = {"operation": "dispatch", "args": {
        "action": "computers.call",
        "args": {"name": "amplifier_reach_call", "arguments": {"method": "desktop.observe", "params": {}}},
    }}

    async def multi_bridge(operation, args):
        if operation == "dispatch" and args.get("action") == "computers.call":
            return {"accepted": True, "result": {"content": [
                {"type": "text", "text": '{"ok": true}'},
                {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png).decode()},
                {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(jpeg).decode()},
            ]}}
        return None

    class MultiImageProvider(ScriptedReadProvider):
        async def complete(self, request, **kwargs):
            if any(media.NAMESPACE in (m.metadata or {}) for m in request.messages):
                assert request is self.counted and self.checkpoint_seen()
                self.capability.validate(request, purpose="transport", request_options=kwargs)
            self.observed.append([(m.role, m.tool_call_id, base64.b64decode(b.source["data"]))
                                  for m in request.messages if isinstance(m.content, list)
                                  for b in m.content if b.type == "image"])
            self.calls += 1
            if self.calls == 1 and self.read:
                return ChatResponse(content=[ToolCallBlock(
                    id="call-app-multi", name="app_control", input=call_input)])
            return ChatResponse(content=[TextBlock(text="offline completion")])

    provider = MultiImageProvider(tmp_path / "unused")
    session, store, checkpoint, _, _, host = await actual_root(tmp_path, provider, bridge=multi_bridge)
    try:
        assert await session.execute("Capture two images") == "offline completion"
        assert host.sealed and provider.calls == 2
        assert provider.observed[-1] == [("tool", "call-app-multi", png), ("tool", "call-app-multi", jpeg)]
        await checkpoint()
    finally:
        await session.cleanup()

    reload_provider = MultiImageProvider(tmp_path / "unused", read=False)
    resumed, _, checkpoint, _, checks, host = await actual_root(tmp_path, reload_provider, store=store)
    try:
        loaded, _ = store.load("root-consumer-join")
        await resumed.coordinator.get("context").set_messages(loaded)
        await checkpoint()
        await resumed.execute("Describe both saved images")
        assert reload_provider.observed == [[("tool", "call-app-multi", png), ("tool", "call-app-multi", jpeg)]]
        assert checks == [] and host.sealed
    finally:
        await resumed.cleanup()


async def test_read_file_image_cannot_rebind_to_other_tool_or_pending_reuse(tmp_path, monkeypatch):
    from amplifier_foundation.session.media import MediaRefusal

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    path, original = picture(tmp_path, "PNG")
    provider = ScriptedReadProvider(path)
    session, store, checkpoint, _, _, _ = await actual_root(tmp_path, provider)
    try:
        assert await session.execute("Read the image") == "offline completion"
        assert provider.observed[-1] == [("tool", "call-first-image", original)]
        canonical = await checkpoint()
        ref = next(row["metadata"][media.NAMESPACE]["refs"][0]
                   for row in canonical if row.get("tool_call_id") == "call-first-image")

        # Denying read_file path must still refuse validation even if an in-flight
        # non-read_file tool call reuses the same call_id in policy.pending.
        mounted_read_file(session.coordinator).denied_read_paths = [str(tmp_path)]
        policy = session.coordinator.get_capability("web.media.source_policy")
        await policy.observe("tool:pre", {"tool_name": "computers", "tool_call_id": "call-first-image", "tool_input": {}})
        with pytest.raises(MediaRefusal):
            policy.validate(ref, purpose="model")
    finally:
        await session.cleanup()

    # Cleanly rewriting both assistant and tool rows to 'computers' cannot bypass read_file classification.
    reload_provider = ScriptedReadProvider(path, read=False)
    resumed, _, checkpoint, _, _, _ = await actual_root(tmp_path, reload_provider, store=store)
    try:
        loaded, _ = store.load("root-consumer-join")
        await resumed.coordinator.get("context").set_messages(
            _rename_canonical_tool(loaded, "call-first-image", "computers"))
        await checkpoint()
        await resumed.execute("Attempt read_file rebind as computers")
        assert reload_provider.observed == [[]]
    finally:
        await resumed.cleanup()


async def test_source_policy_pending_lifecycle_nested_errors_and_malformed_ids(tmp_path, monkeypatch):
    from amplifier_web.read_policy import tool_media_sources

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    provider = ScriptedReadProvider(tmp_path / "unused", read=False)
    session, _, _, _, _, _ = await actual_root(tmp_path, provider)
    try:
        coordinator = session.coordinator
        policy = coordinator.get_capability("web.media.source_policy")

        # Nested tool dispatches never enter policy.pending.
        await coordinator.hooks.emit("tool:pre", {
            "tool_name": "computers", "tool_call_id": "nested-1", "parent_tool_call_id": "outer-1", "tool_input": {}})
        await coordinator.hooks.emit("tool:pre", {
            "tool_name": "computers", "tool_call_id": "nested-2", "dispatch_source": "tool_exec", "tool_input": {}})
        assert policy.pending == {}

        # tool:error clears only the failed call, preserving concurrent calls.
        await coordinator.hooks.emit("tool:pre", {"tool_name": "computers", "tool_call_id": "c-1", "tool_input": {}})
        await coordinator.hooks.emit("tool:pre", {"tool_name": "computers", "tool_call_id": "c-2", "tool_input": {}})
        await coordinator.hooks.emit("tool:error", {"tool_name": "computers", "tool_call_id": "c-1"})
        assert set(policy.pending) == {"c-2"}

        # cancel:completed must NOT wipe pending before the terminal cancelled checkpoint settles.
        await coordinator.hooks.emit("cancel:completed", {})
        assert set(policy.pending) == {"c-2"}

        # execution:end clears remaining pending observations after a turn completes.
        await coordinator.hooks.emit("execution:end", {})
        assert policy.pending == {}

        # session.cleanup() clears pending entries even without terminal hook events.
        await coordinator.hooks.emit("tool:pre", {"tool_name": "computers", "tool_call_id": "c-4", "tool_input": {}})
        assert "c-4" in policy.pending
    finally:
        await session.cleanup()
    assert policy.pending == {}

    # Unhashable / malformed canonical IDs never raise TypeError.
    malformed = [
        {"role": "assistant", "tool_calls": [{"id": ["unhashable"], "name": "computers", "arguments": {}}]},
        {"role": "tool", "name": "computers", "tool_call_id": {"bad": 1}, "metadata": {media.NAMESPACE: {"refs": [{}]}}},
    ]
    assert tool_media_sources(malformed, "root-consumer-join") == ({}, {})


async def test_stop_during_parallel_batch_classifies_completed_image_and_clears_pending(tmp_path, monkeypatch):
    from amplifier_module_loop_live.runtime import Input, Runtime

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    _, original = picture(tmp_path, "PNG")
    encoded = base64.b64encode(original).decode()
    image_posted = asyncio.Event()
    slow_started = asyncio.Event()

    async def on_post(event, data):
        if data.get("tool_call_id") == "call-fast-shot":
            image_posted.set()
        return HookResult()

    async def batch_bridge(operation, args):
        if operation == "dispatch" and args.get("action") == "computers.call":
            method = (args.get("args") or {}).get("arguments", {}).get("method")
            if method == "desktop.observe":
                return {"accepted": True, "result": {"content": [
                    {"type": "text", "text": '{"ok": true}'},
                    {"type": "image", "mimeType": "image/png", "data": encoded},
                ]}}
        if operation == "dispatch" and args.get("action") == "computers.list":
            slow_started.set()
            await asyncio.Event().wait()
        return None

    class ParallelStopProvider(ScriptedReadProvider):
        async def complete(self, request, **kwargs):
            if any(media.NAMESPACE in (m.metadata or {}) for m in request.messages):
                assert request is self.counted and self.checkpoint_seen()
                self.capability.validate(request, purpose="transport", request_options=kwargs)
            self.observed.append([(m.role, m.tool_call_id, base64.b64decode(b.source["data"]))
                                  for m in request.messages if isinstance(m.content, list)
                                  for b in m.content if b.type == "image"])
            self.calls += 1
            if self.calls == 1 and self.read:
                return ChatResponse(content=[
                    ToolCallBlock(id="call-fast-shot", name="computers",
                                  input={"operation": "call", "method": "desktop.observe",
                                         "params": {"target": {"kind": "display", "display_id": 1}}}),
                    ToolCallBlock(id="call-slow-status", name="computers",
                                  input={"operation": "status"}),
                ])
            return ChatResponse(content=[TextBlock(text="offline completion")])

    provider = ParallelStopProvider(tmp_path / "unused")
    session, store, checkpoint, _, _, host = await actual_root(
        tmp_path, provider, post=on_post, bridge=batch_bridge)
    runtime = Runtime(session.session_id)
    session.coordinator.register_capability("live.runtime", runtime)
    policy = session.coordinator.get_capability("web.media.source_policy")
    execution = asyncio.create_task(session.execute(""))
    try:
        await runtime.submit(Input("user", "Capture and check status"))
        async with asyncio.timeout(5):
            await image_posted.wait()
            await slow_started.wait()
        await asyncio.sleep(0.05)
        await runtime.submit(Input("stop"))
        await asyncio.wait_for(execution, timeout=5)
        await checkpoint()
        assert host.sealed and policy.pending == {}
    finally:
        if not execution.done():
            await runtime.submit(Input("stop"))
        try:
            await asyncio.gather(asyncio.wait_for(execution, timeout=5), return_exceptions=True)
        finally:
            await session.cleanup()

    reload_provider = ParallelStopProvider(tmp_path / "unused", read=False)
    resumed, _, checkpoint, _, checks, host = await actual_root(tmp_path, reload_provider, store=store)
    try:
        loaded, _ = store.load("root-consumer-join")
        await resumed.coordinator.get("context").set_messages(loaded)
        await checkpoint()
        await resumed.execute("Describe the image saved before Stop")
        assert reload_provider.observed == [[("tool", "call-fast-shot", original)]]
        assert checks == [] and host.sealed
    finally:
        await resumed.cleanup()


async def test_resumed_session_after_prior_image_unavailable_delivers_staged_image_without_contradictory_text(
    tmp_path, monkeypatch,
):
    """A resumed session with a prior ImageUnavailable error delivers fresh read_file
    pixels cleanly without 'pixels have not been sent' text alongside the ImageBlock.

    Scope: ScriptedReadProvider declares tool-position image support directly; this
    exercises the tool-filesystem -> loop -> host media join, not provider-openai's
    separate apply_patch/computer/compaction hydration gate.
    """
    import json

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    path, original = picture(tmp_path, "PNG")
    store = SessionStore(tmp_path / "sessions")
    prior_error = "Image unavailable: session media delivery is not enabled; no pixels were sent."
    prior_messages = [
        {"role": "user", "content": "Inspect the earlier screenshot"},
        {
            "role": "assistant",
            "content": [{"type": "tool_call", "id": "call-prior-unavailable",
                         "name": "read_file", "input": {"file_path": str(path)}}],
            "tool_calls": [{"id": "call-prior-unavailable", "tool": "read_file",
                            "arguments": {"file_path": str(path)}}],
        },
        {
            "role": "tool",
            "name": "read_file",
            "tool_call_id": "call-prior-unavailable",
            "content": json.dumps({
                "success": False,
                "output": {"file_path": str(path), "is_image": True, "content": prior_error},
                "error": {"message": prior_error, "type": "ImageUnavailable"},
            }),
        },
        {"role": "assistant", "content": "I could not view the screenshot earlier."},
    ]
    store.save("root-consumer-join", prior_messages, {"status": "completed"})

    class ResumedReadProvider(ScriptedReadProvider):
        def __init__(self, target):
            super().__init__(target)
            self.observed_tool_snapshots = []

        async def complete(self, request, **kwargs):
            if self.calls == 1:
                self.observed_tool_snapshots = [
                    (
                        m.tool_call_id,
                        [b.text for b in m.content if b.type == "text"]
                        if isinstance(m.content, list) else [m.content],
                        [base64.b64decode(b.source["data"]) for b in m.content if b.type == "image"]
                        if isinstance(m.content, list) else [],
                    )
                    for m in request.messages if m.role == "tool"
                ]
            response = await super().complete(request, **kwargs)
            if self.calls == 1:
                return ChatResponse(content=[ToolCallBlock(
                    id="call-resumed-image", name="read_file",
                    input={"file_path": str(self.paths[0])},
                )])
            return response

    provider = ResumedReadProvider(path)
    resumed, _, checkpoint, _, checks, host = await actual_root(tmp_path, provider, store=store)
    try:
        loaded, _ = store.load("root-consumer-join")
        await resumed.coordinator.get("context").set_messages(loaded)
        await checkpoint()
        assert await resumed.execute("Try reading the screenshot again") == "offline completion"
        assert host.sealed
        assert checks == [("read_file", {"file_path": str(path)})]
        assert provider.observed[-1] == [("tool", "call-resumed-image", original)]

        canonical = await checkpoint()
        prior_row = next(r for r in canonical if r.get("tool_call_id") == "call-prior-unavailable")
        assert "ImageUnavailable" in prior_row["content"]
        assert "no pixels were sent" in prior_row["content"]

        new_row = next(r for r in canonical if r.get("tool_call_id") == "call-resumed-image")
        expected_text = (
            "Image staged. Its pixels accompany this tool result when the "
            "session delivers them; if no image is attached, treat it as not seen."
        )
        assert expected_text in new_row["content"]
        assert "not been sent" not in new_row["content"].lower()
        assert "no pixels" not in new_row["content"].lower()

        _, text_blocks, image_payloads = next(
            row for row in provider.observed_tool_snapshots if row[0] == "call-resumed-image"
        )
        assert image_payloads == [original]
        joined_text = "\n".join(text_blocks)
        assert expected_text in joined_text
        assert "not been sent" not in joined_text.lower()
        assert "no pixels" not in joined_text.lower()
        assert "[Image unavailable" not in joined_text
    finally:
        await resumed.cleanup()
