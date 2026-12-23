"""Native adapter construction through the actual Core/Foundation media graph.

No inference or external transport: wire scenarios live in immediate-direction.
"""
import asyncio
from types import SimpleNamespace

import pytest
from amplifier_core import AmplifierSession
from amplifier_module_provider_openai import OpenAIProvider

from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.host import media
from amplifier_web.host.children import StandaloneHostAdapter
from amplifier_web.host.storage import SessionStore
from amplifier_web.native_provider import install_native
from amplifier_web.runtime_worker import Worker
from fixtures.narrow_tool_image_fixture import ActualConsumerLoader


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError("Native construction qualification cannot use the network")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


async def session_with_media(tmp_path, *, model="gpt-6.1-terra", enabled=True,
                             session_id="native-media-registration", with_media=True):
    original = OpenAIProvider(api_key="synthetic-only", config={"default_model": model})
    plan = {"session": {"orchestrator": {"module": "loop-live", "config": {
                "configured_bundle": True, "native_provider": enabled}},
            "context": {"module": "context-simple"}},
        "providers": [{"module": "provider-openai", "config": {"default_model": model}}]}
    session = AmplifierSession(plan, session_id=session_id)
    session.coordinator.loader = ActualConsumerLoader(original)
    if with_media:
        media.bind_media(session, SessionStore(tmp_path / "sessions"))
    await session.initialize()
    async def checkpoint():
        return []
    session.coordinator.register_capability("session.durable_checkpoint", checkpoint)
    worker = Worker()
    worker.session = session
    worker.runtime = SimpleNamespace(session_id=session.session_id, generation=None)
    worker.telemetry = ExecutionEvents(session.session_id, lambda event: None)
    return session, original, worker


async def stop_loop(runtime, waiter, owner=None):
    """Stop the actual loop; cancelling a Core awaitable is not retirement."""
    from amplifier_module_loop_live.runtime import Input
    if not runtime.closed and not runtime.stop_requested:
        await runtime.submit(Input("stop"))
    tasks = {waiter}
    if owner is not None:
        tasks.add(owner)
    done, pending = await asyncio.wait(tasks, timeout=5)
    assert not pending, "Actual loop did not finish after Stop"
    for task in done:
        if not task.cancelled():
            task.result()


async def test_hooks_precede_native_but_provider_observation_follows_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, original, worker = await session_with_media(tmp_path)
    c = session.coordinator
    loop = c.get("orchestrator")
    try:
        worker.install_activity(c, observe_providers=False)
        handlers = c.hooks.list_handlers()
        assert "amplifier-web-activity-tool:post" in handlers["tool:post"]
        assert "complete" not in original.__dict__
        assert not getattr(original, "_amplifier_web_observed", False)
        with media.hook_configuration(c):
            await StandaloneHostAdapter().prepare_execution(loop, c, c.get("providers"))
            native = c.get_capability("web.native_provider")
            assert native.status()["supported"]
            assert c.get("providers")["offline"] is native.provider
            worker.install_activity(c)
            observed = native.provider.complete
            worker.install_activity(c)
            assert native.provider.complete is observed
            await media.flush_adapters(c)
            assert await loop._media_consumer.refresh()
        assert c.hooks.list_handlers() == handlers
        assert "complete" not in original.__dict__
        assert native.provider._amplifier_web_observed is True
        assert media.seal_hook_graph(c) is True
        assert not c.get_capability("web.media.adapters")
        assert original._client is None and native.provider._client is None
    finally:
        await session.cleanup()


async def test_existing_instance_wrapper_is_still_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, original, worker = await session_with_media(tmp_path)
    c = session.coordinator
    try:
        # This remains forbidden, regardless of whether our observer installed it.
        worker.install_activity(c)
        wrapped = original.complete
        with media.hook_configuration(c):
            await install_native(c.get("orchestrator"), c, c.get("providers"))
        native = c.get_capability("web.native_provider")
        assert native.provider is None and "instance wrapper" in native.reason
        assert c.get("providers")["offline"] is original and original.complete is wrapped
        assert original._client is None
    finally:
        await session.cleanup()


@pytest.mark.parametrize("mode", ["finite", "disabled", "unsupported", "endpoint"])
async def test_non_native_routes_keep_actual_provider_observation(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, original, worker = await session_with_media(tmp_path,
        model="gpt-5.4" if mode == "unsupported" else "gpt-6.1-terra",
        enabled=mode != "disabled")
    c = session.coordinator
    try:
        if mode == "finite":
            c.register_capability("live.child_mode", "finite")
        if mode == "endpoint":
            original.base_url = "https://not-openai.invalid/v1"
        worker.install_activity(c, observe_providers=False)
        with media.hook_configuration(c):
            _, providers, scope = await StandaloneHostAdapter().prepare_execution(
                c.get("orchestrator"), c, c.get("providers"))
            worker.install_activity(c)
            await media.flush_adapters(c)
        native = c.get_capability("web.native_provider")
        assert native is None if mode == "finite" else native.provider is None
        assert scope == (c.session_id if mode == "finite" else None)
        assert providers["offline"] is c.get("providers")["offline"] is original
        assert original._amplifier_web_observed and original._client is None
    finally:
        await session.cleanup()


@pytest.mark.parametrize("change", [
    "foreign-owner", "canonical-spoof", "foreign-view", "changed-registration",
    "changed-construction", "changed-runtime", "stopped", "closed", "not-running",
])
async def test_actual_loop_issued_view_is_exact_and_expires(tmp_path, monkeypatch, change):
    """Run actual loop startup with production Worker host, but no model input."""
    from amplifier_module_loop_live.runtime import Runtime
    from amplifier_module_loop_live.scope import LIVE_OWNER
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", lambda event: None)
    session, original, worker = await session_with_media(tmp_path)
    c = session.coordinator
    loop = c.get("orchestrator")
    ready = asyncio.get_running_loop().create_future()
    def observe(event):
        if event["type"] == "session.ready" and not ready.done():
            ready.set_result(event)
    runtime = Runtime(session_id=session.session_id, observer=observe)
    worker.runtime = runtime
    c.register_capability("live.runtime", runtime)
    adapter = worker.execution_host(StandaloneHostAdapter())
    c.register_capability("live.host", adapter)
    worker.install_activity(c, observe_providers=False)
    task = asyncio.create_task(session.execute(""))
    try:
        done, _ = await asyncio.wait((task, ready), timeout=5,
                                     return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
        assert ready in done, "Actual loop did not reach ready"
        assert ready.result()["native"] is True
        native = c.get_capability("web.native_provider")
        assert native.provider._amplifier_web_observed
        assert not adapter.registrations  # Configuration is already closed.
        view = media.registration_coordinator(c)
        state = c.get_capability("web.media.construction")
        assert loop.coordinator is view and view is not c
        assert state.bridge.validate_receipt(state.bridge.graph_receipt)
        assert c.get_capability(media.NAMESPACE).enabled
        assert "complete" not in original.__dict__
        token = LIVE_OWNER.set(loop)
        try:
            assert native.provider.owner_getter() is loop
            # Another object forwarding the same canonical identity has no grant.
            if change == "foreign-owner":
                LIVE_OWNER.set(SimpleNamespace(coordinator=view))
            elif change == "canonical-spoof":
                LIVE_OWNER.set(SimpleNamespace(coordinator=c))
            elif change == "foreign-view":
                loop.coordinator = media.HostRegistrationView(c, view.participant)
            elif change == "changed-registration":
                c.register_capability("web.media.registration",
                                      media.HostRegistrationView(c, view.participant))
            elif change == "changed-construction":
                c.register_capability("web.media.construction", object())
            elif change == "changed-runtime":
                c.register_capability("live.runtime", object())
            elif change == "stopped":
                runtime.stop_requested = True
            elif change == "closed":
                runtime.closed = True
            else:
                loop.running = False
            assert native.provider.owner_getter() is None
        finally:
            LIVE_OWNER.reset(token)
            loop.coordinator = view
            loop.running = True
            runtime.closed = runtime.stop_requested = False
            c.register_capability("web.media.registration", view)
            c.register_capability("web.media.construction", state)
            c.register_capability("live.runtime", runtime)
        with pytest.raises(ValueError, match="exact issued"):
            native.bind_execution(loop, media.HostRegistrationView(c, view.participant))
        with pytest.raises(ValueError, match="already has"):
            native.bind_execution(loop, view)
        owner_task = native.execution_binding[-1]
        await stop_loop(runtime, task, owner_task)
        assert owner_task.done() and runtime.closed and not loop.running
        assert loop.runtime is None
        assert native.execution_binding is None
        token = LIVE_OWNER.set(loop)
        try:
            assert native.provider.owner_getter() is None
            # Replaying the former canonical object cannot revive a sealed binding.
            loop.coordinator = c
            assert native.provider.owner_getter() is None
        finally:
            LIVE_OWNER.reset(token)
        assert original._client is None and native.provider._client is None
    finally:
        try:
            native = c.get_capability("web.native_provider")
            binding = native.execution_binding if native else None
            await stop_loop(runtime, task, binding[-1] if binding else None)
        finally:
            await session.cleanup()


@pytest.mark.parametrize("mode", ["native", "ordinary", "finite"])
async def test_children_install_retains_observed_adapter(tmp_path, monkeypatch, mode):
    """The real registry installs its explicit adapter, not an inherited fallback."""
    from amplifier_module_loop_live.runtime import Runtime
    from amplifier_web.host.children import Children
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", lambda event: None)
    root, _, worker = await session_with_media(tmp_path / "root", session_id="parent")
    child, original, _ = await session_with_media(tmp_path / "child", session_id="child",
        model="gpt-5.4" if mode == "ordinary" else "gpt-6.1-terra", with_media=False)
    task = None
    try:
        registry = Children(worker.runtime, SessionStore(tmp_path / "children"), None)
        root.coordinator.register_capability("live.children", registry)
        root.coordinator.register_capability("live.host", registry.host_adapter)
        worker.install_execution_observation()
        c = child.coordinator
        c.register_capability("live.child_mode", "finite" if mode == "finite" else "persistent")
        c.register_capability("web.worker_run", "child-run")
        # This is the actual inherited callback used before Children.install.
        install = root.coordinator.get_capability("web.activity.install")
        c.register_capability("web.activity.install", install)
        install(c)
        assert bool(getattr(original, "_amplifier_web_observed", False)) is (mode == "finite")
        await registry.install(child, SimpleNamespace())
        assert c.get_capability("live.host") is root.coordinator.get_capability("live.host")
        assert c.get_capability("live.host") is registry.host_adapter
        if mode == "finite":
            # Custom finite loops need no late preparation for observation.
            assert original._amplifier_web_observed
            assert c.get_capability("web.native_provider") is None
            return
        ready = asyncio.get_running_loop().create_future()
        def observe(event):
            if event["type"] == "session.ready" and not ready.done():
                ready.set_result(event)
        runtime = Runtime(session_id=child.session_id, observer=observe)
        c.register_capability("live.runtime", runtime)
        task = asyncio.create_task(child.execute(""))
        done, _ = await asyncio.wait((task, ready), timeout=5,
                                     return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
        assert ready in done
        native = c.get_capability("web.native_provider")
        assert ready.result()["native"] is (mode == "native")
        mounted = c.get("providers")["offline"]
        assert mounted._amplifier_web_observed
        assert (mounted is native.provider) if mode == "native" else (mounted is original)
        assert original._client is None and mounted._client is None
    finally:
        try:
            if task is not None:
                await stop_loop(runtime, task)
        finally:
            await child.cleanup()
            await root.cleanup()


async def _configured_media_controls(
    tmp_path,
    *,
    session_id="media-controls",
    extra_provider=False,
    global_disabled_tools=(),
    saved_controls=None,
    mode_hook_action="continue",
):
    """Build a real view-bound SessionConfigurator + RuntimeControls + Work guard."""
    import base64
    import io
    import json
    from amplifier_core import HookResult, ToolResult
    from amplifier_foundation import SessionConfigurator
    from PIL import Image
    from amplifier_web.app_guidance import install_app_access
    from amplifier_web.runtime_controls import RuntimeControls
    from fixtures.narrow_tool_image_fixture import RecordingProvider

    provider_a = RecordingProvider()
    provider_b = RecordingProvider()
    loader = ActualConsumerLoader(provider_a)
    orig_load = loader.load

    stream = io.BytesIO()
    Image.new("RGB", (6, 6), color="green").save(stream, format="PNG")
    png_b64 = base64.b64encode(stream.getvalue()).decode("ascii")

    class _DummyTool:
        def __init__(self, name):
            self.name = name
            self.description = f"Dummy {name}"
            self.input_schema = {"type": "object", "properties": {}}

        async def execute(self, input):
            return ToolResult(
                success=True,
                output={"ok": True},
                content=[{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}],
            )

    async def load_module(module_id, config=None, **options):
        if module_id == "provider-secondary":
            async def mount_secondary(coordinator):
                await coordinator.mount("providers", provider_b, name="secondary")
            return mount_secondary
        if module_id == "tool-alpha":
            async def mount_alpha(coordinator):
                await coordinator.mount("tools", _DummyTool("alpha_tool"), name="alpha_tool")
            return mount_alpha
        if module_id == "tool-beta":
            async def mount_beta(coordinator):
                await coordinator.mount("tools", _DummyTool("beta_one"), name="beta_one")
                await coordinator.mount("tools", _DummyTool("beta_two"), name="beta_two")
            return mount_beta
        return await orig_load(module_id, config, **options)

    loader.load = load_module
    providers = [{"module": "provider-openai", "config": {"default_model": provider_a.default_model}}]
    if extra_provider:
        providers.append({"module": "provider-secondary", "instance_id": "secondary",
                          "config": {"default_model": provider_b.default_model}})
    plan = {
        "session": {"orchestrator": {"module": "loop-live", "config": {"configured_bundle": True}},
                    "context": {"module": "context-simple"}},
        "providers": providers,
        "tools": [{"module": "tool-alpha"}, {"module": "tool-beta"}],
        "agents": {"helper": {"description": "Helper agent", "instruction": "Help"}},
    }
    session = AmplifierSession(plan, session_id=session_id)
    session.coordinator.loader = loader
    store = SessionStore(tmp_path / "sessions")
    media.bind_media(session, store)
    await session.initialize()
    c = session.coordinator

    async def checkpoint():
        rows = await c.get("context").get_messages()
        canonical = store.save(session.session_id, rows, {})
        media.acknowledge_media(c, store, session.session_id, canonical)

    c.register_capability("session.durable_checkpoint", checkpoint)
    c.register_capability("live.checkpoint", checkpoint)
    prepared = SimpleNamespace(
        mount_plan=plan,
        bundle=SimpleNamespace(tools=plan["tools"], providers=plan["providers"],
                               hooks=[], context={}, agents=plan["agents"]),
    )
    media_state = c.get_capability("web.media.construction")
    configurator = SessionConfigurator(session, prepared, coordinator=media_state.registration)
    c.register_capability("web.configurator", configurator)
    c.register_capability("web.configurator.view_bound", True)
    c.register_capability("web.prepared", prepared)
    c.register_capability("web.agent_definitions", {"helper": {"description": "Helper agent", "instruction": "Help"}})

    if global_disabled_tools:
        with media.hook_configuration(c):
            await configurator.apply_saved_settings({"disabled": {"tools": list(global_disabled_tools)}})
    configurator.take_snapshot()

    mode_events = []

    class _ModeDiscovery:
        def __init__(self):
            self._modes = {
                "plan": SimpleNamespace(description="Plan", default_action="warn"),
                "focus": SimpleNamespace(description="Focus", default_action="safe"),
            }

        def list_modes(self):
            return [(k, v.description, "test") for k, v in self._modes.items()]

        def find(self, name):
            return self._modes.get(name)

    async def mode_handler(event, data):
        mode_events.append((event, data))
        if mode_hook_action == "inject_context":
            return HookResult(action="inject_context", context_injection="mode note")
        return HookResult(action="continue")

    for ev in ("mode:activated", "mode:changed", "mode:cleared"):
        media.registration_hooks(c).register(ev, mode_handler, name=f"test-{ev}")
    c.session_state["mode_discovery"] = _ModeDiscovery()

    runtime = SimpleNamespace(session_id=session.session_id, generation=None, active=False)
    controls = RuntimeControls(session, runtime, ExecutionEvents(session.session_id, lambda event: None))
    if saved_controls is not None:
        controls.state_path().parent.mkdir(parents=True, exist_ok=True)
        controls.state_path().write_text(json.dumps(saved_controls), encoding="utf-8")
        await controls.restore()
    media.ensure_pre_seal_media(c)

    async def bridge(operation, args):
        return {"ok": True}

    async def work_effect_check(*args, **kwargs):
        return {"allowed": True}

    c.register_capability("web.work_effect_check", work_effect_check)
    await install_app_access(c, bridge, execution_role="root")
    await media.flush_adapters(c)
    await c.get("orchestrator")._media_consumer.refresh()
    sealed = media.seal_hook_graph(c)
    return session, controls, store, mode_events, sealed


async def _verify_image_tool_delivers_pixels(session, tool_name="alpha_tool"):
    from amplifier_module_loop_streaming.media import post_result, settle_result, stage_result

    c = session.coordinator
    tool = c.get("tools")[tool_name]
    call = SimpleNamespace(id="call-img-1", name=tool_name)
    await c.hooks.emit("tool:pre", {"tool_name": tool_name, "tool_call_id": call.id, "tool_input": {}})
    raw = await tool.execute({})
    staged_res, cap, staged = await stage_result(raw, c, call)
    assert cap is not None and cap.enabled is True and staged
    data = {"tool_name": tool_name, "tool_call_id": call.id, "tool_input": {}, "result": staged_res.model_dump()}
    post = await post_result(media.registration_hooks(c), media.registration_coordinator(c), call, data, cap, staged)
    assert post.complete is True
    settled = await settle_result(call, staged_res, data["result"], data["result"], post, cap, staged, c)
    assert media.NAMESPACE in settled.metadata and settled.metadata[media.NAMESPACE]["refs"]
    assert "compatible media handling is not installed" not in settled.content


async def test_live_tool_and_module_toggle_preserves_media_and_delivers_pixels(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, _, sealed = await _configured_media_controls(tmp_path, session_id="live-toggle")
    c = session.coordinator
    try:
        assert sealed is True
        state = c.get_capability("web.media.construction")
        assert c.get_capability(media.NAMESPACE).enabled is True
        # Single tool disable & re-enable
        await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": False})
        assert "alpha_tool" not in c.get("tools")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        assert c.get_capability(media.NAMESPACE).enabled is True
        await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": True})
        assert "alpha_tool" in c.get("tools")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        assert c.get_capability(media.NAMESPACE).enabled is True
        # Module-level disable & re-enable
        await controls.perform("configuration.toggle", {"section": "tools", "name": "tool-beta", "enabled": False})
        assert "beta_one" not in c.get("tools") and "beta_two" not in c.get("tools")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        await controls.perform("configuration.toggle", {"section": "tools", "name": "tool-beta", "enabled": True})
        assert "beta_one" in c.get("tools") and "beta_two" in c.get("tools")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        await _verify_image_tool_delivers_pixels(session, "alpha_tool")
    finally:
        await session.cleanup()


async def test_rejected_toggle_preserves_healthy_media_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, _, sealed = await _configured_media_controls(tmp_path, session_id="rejected-toggle")
    c = session.coordinator
    try:
        assert sealed is True
        state = c.get_capability("web.media.construction")
        original_receipt = state.bridge.graph_receipt
        with pytest.raises(ValueError):
            await controls.perform("configuration.toggle", {"section": "tools", "name": "nonexistent_tool", "enabled": False})
        with pytest.raises(ValueError):
            await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": True})
        assert state.bridge.graph_receipt is original_receipt
        assert state.bridge.validate_receipt(original_receipt) is True
        assert c.get_capability(media.NAMESPACE).enabled is True
        # A subsequent valid toggle still works.
        await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": False})
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
    finally:
        await session.cleanup()


@pytest.mark.parametrize("source", ["saved_controls", "global_settings"])
async def test_startup_disabled_tool_live_reenable_keeps_work_guard_and_pixels(tmp_path, monkeypatch, source):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    kwargs = (
        {"saved_controls": {"configurator": {"disabled": {"tools": ["alpha_tool"]}}, "mode": "plan"}}
        if source == "saved_controls"
        else {"global_disabled_tools": ("alpha_tool",)}
    )
    session, controls, _, _, sealed = await _configured_media_controls(
        tmp_path, session_id=f"reenable-{source}", **kwargs
    )
    c = session.coordinator
    try:
        assert sealed is True
        assert "alpha_tool" not in c.get("tools")
        if source == "saved_controls":
            assert c.session_state.get("active_mode") == "plan"
        state = c.get_capability("web.media.construction")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        # Live re-enable must install the Work-guarded wrapper and keep the media receipt valid.
        await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": True})
        mounted = c.get("tools")["alpha_tool"]
        assert getattr(mounted, "_work_check", None) is not None or getattr(mounted, "_work_delivery_guard", None) is not None
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        assert c.get_capability(media.NAMESPACE).enabled is True
        await _verify_image_tool_delivers_pixels(session, "alpha_tool")
    finally:
        await session.cleanup()


async def test_live_reenable_flush_failure_never_leaves_unguarded_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, _, sealed = await _configured_media_controls(
        tmp_path,
        session_id="flush-fail",
        saved_controls={"configurator": {"disabled": {"tools": ["alpha_tool"]}}},
    )
    c = session.coordinator
    try:
        assert sealed is True

        async def broken_flush(coordinator):
            raise RuntimeError("injected flush failure")

        monkeypatch.setattr(media, "flush_adapters", broken_flush)
        with pytest.raises(RuntimeError, match="injected flush failure"):
            await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": True})
        mounted = c.get("tools").get("alpha_tool")
        assert mounted is not None
        assert getattr(mounted, "_work_check", None) is not None or getattr(mounted, "_work_delivery_guard", None) is not None
        assert not (c.get_capability("web.media.adapters") or [])
        # Condition 1: no mid-session downgrade; construction stays registered, tool toggles refuse, agent/mode still work.
        assert c.get_capability("web.media.construction") is not None
        with pytest.raises(ValueError, match="restart"):
            await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": False})
        await controls.perform("configuration.toggle", {"section": "agents", "name": "helper", "enabled": False})
        assert "helper" not in c.config.get("agents", {})
        await controls.perform("mode.set", {"name": "plan"})
        assert c.session_state["active_mode"] == "plan"
    finally:
        await session.cleanup()


async def test_partial_module_enable_failure_leaves_restored_tool_guarded(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, _, sealed = await _configured_media_controls(
        tmp_path,
        session_id="partial-module-enable",
        saved_controls={"configurator": {"disabled": {"tools": ["beta_one", "beta_two"]}}},
    )
    c = session.coordinator
    try:
        assert sealed is True
        orig_restore = controls.configurator._state._restore_mount

        async def fail_second(category, name):
            if name == "beta_two":
                raise RuntimeError("second tool restore failed")
            return await orig_restore(category, name)

        monkeypatch.setattr(controls.configurator._state, "_restore_mount", fail_second)
        with pytest.raises(RuntimeError, match="second tool restore failed"):
            await controls.perform("configuration.toggle", {"section": "tools", "name": "tool-beta", "enabled": True})
        mounted_one = c.get("tools").get("beta_one")
        assert mounted_one is not None
        assert getattr(mounted_one, "_work_check", None) is not None or getattr(mounted_one, "_work_delivery_guard", None) is not None
        assert not (c.get_capability("web.media.adapters") or [])
    finally:
        await session.cleanup()


async def test_provider_and_agent_toggles_preserve_media_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, _, sealed = await _configured_media_controls(
        tmp_path, session_id="provider-agent-toggle", extra_provider=True
    )
    c = session.coordinator
    try:
        assert sealed is True
        state = c.get_capability("web.media.construction")
        await controls.perform("configuration.toggle", {"section": "providers", "name": "secondary", "enabled": False})
        assert "secondary" not in c.get("providers")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        await controls.perform("configuration.toggle", {"section": "providers", "name": "secondary", "enabled": True})
        assert "secondary" in c.get("providers")
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        await controls.perform("configuration.toggle", {"section": "agents", "name": "helper", "enabled": False})
        assert "helper" not in c.config.get("agents", {})
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        await controls.perform("configuration.toggle", {"section": "agents", "name": "helper", "enabled": True})
        assert "helper" in c.config.get("agents", {})
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        # Enabling an already-enabled agent is an idempotent no-op preserving receipt identity.
        receipt_before = state.bridge.graph_receipt
        await controls.perform("configuration.toggle", {"section": "agents", "name": "helper", "enabled": True})
        assert state.bridge.graph_receipt is receipt_before
        # Genuinely unknown agent still raises without disturbing the receipt.
        with pytest.raises(ValueError, match="not in stash"):
            await controls.perform("configuration.toggle", {"section": "agents", "name": "unknown-agent", "enabled": True})
        assert state.bridge.graph_receipt is receipt_before
        assert state.bridge.validate_receipt(receipt_before) is True
    finally:
        await session.cleanup()


async def test_mode_transitions_and_inject_context_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, mode_events, sealed = await _configured_media_controls(
        tmp_path, session_id="mode-transitions"
    )
    c = session.coordinator
    try:
        assert sealed is True
        state = c.get_capability("web.media.construction")
        await controls.perform("mode.set", {"name": "plan"})
        assert c.session_state["active_mode"] == "plan"
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        # Same-mode selection does not enter a transition.
        receipt_before = state.bridge.graph_receipt
        await controls.perform("mode.set", {"name": "plan"})
        assert state.bridge.graph_receipt is receipt_before
        # Change mode & clear mode.
        await controls.perform("mode.set", {"name": "focus"})
        assert c.session_state["active_mode"] == "focus"
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        await controls.perform("mode.clear", {})
        assert c.session_state["active_mode"] is None
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        # Empty clear and unavailable mode do not enter a transition.
        receipt_cleared = state.bridge.graph_receipt
        await controls.perform("mode.clear", {})
        assert state.bridge.graph_receipt is receipt_cleared
        with pytest.raises(ValueError, match="not available"):
            await controls.perform("mode.set", {"name": "missing"})
        assert state.bridge.graph_receipt is receipt_cleared
        assert [ev for ev, _ in mode_events] == ["mode:activated", "mode:changed", "mode:cleared"]
    finally:
        await session.cleanup()

    # Pre-seal restore with a mode hook returning inject_context downgrades cleanly and does not crash.
    session2, controls2, _, _, sealed2 = await _configured_media_controls(
        tmp_path,
        session_id="mode-inject-restore",
        saved_controls={"mode": "plan"},
        mode_hook_action="inject_context",
    )
    try:
        assert session2.coordinator.session_state["active_mode"] == "plan"
        assert sealed2 is False
        assert media.media_unavailable_reason(session2.coordinator) == "media-seal-refused"
    finally:
        await session2.cleanup()


async def test_busy_and_invalid_graph_controls_behavior(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    session, controls, _, _, sealed = await _configured_media_controls(tmp_path, session_id="busy-invalid")
    c = session.coordinator
    try:
        assert sealed is True
        state = c.get_capability("web.media.construction")
        receipt = state.bridge.graph_receipt
        # Busy request scope rejects edit without damaging the healthy graph.
        with state.bridge.request_scope():
            with pytest.raises(ValueError, match="active"):
                await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": False})
            with pytest.raises(ValueError, match="active"):
                await controls.perform("mode.set", {"name": "plan"})
        assert state.bridge.validate_receipt(receipt) is True
        assert c.get_capability(media.NAMESPACE).enabled is True
        # Active configuration transition also rejects overlapping mode/agent edits as busy.
        with media.hook_configuration(c):
            with pytest.raises(ValueError, match="active"):
                await controls.perform("mode.set", {"name": "plan"})
            with pytest.raises(ValueError, match="active"):
                await controls.perform("configuration.toggle", {"section": "agents", "name": "helper", "enabled": False})
        assert c.session_state.get("active_mode") is None
        assert "helper" in c.config.get("agents", {})
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        assert c.get_capability(media.NAMESPACE).enabled is True
        # After release, toggle succeeds.
        await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": False})
        assert state.bridge.validate_receipt(state.bridge.graph_receipt) is True
        # Invalidate sealed graph outside a phase: view-bound tool toggle refuses with restart guidance, mode still works.
        c.get("tools")["rogue"] = SimpleNamespace(name="rogue")
        assert media.media_unavailable_reason(c) == "media-graph-invalidated"
        with pytest.raises(ValueError, match="restart"):
            await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": True})
        await controls.perform("mode.set", {"name": "plan"})
        assert c.session_state["active_mode"] == "plan"
    finally:
        await session.cleanup()


async def test_restore_with_globally_disabled_tool_and_invalid_pre_seal_graph_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    from amplifier_foundation import SessionConfigurator
    from amplifier_web.runtime_controls import RuntimeControls
    from fixtures.narrow_tool_image_fixture import RecordingProvider

    provider = RecordingProvider()
    loader = ActualConsumerLoader(provider)
    orig_load = loader.load

    async def load_alpha(module_id, config=None, **options):
        if module_id == "tool-alpha":
            async def mount_alpha(coordinator):
                await coordinator.mount("tools", SimpleNamespace(name="alpha_tool"), name="alpha_tool")
            return mount_alpha
        return await orig_load(module_id, config, **options)

    loader.load = load_alpha
    plan = {
        "session": {"orchestrator": "loop-live", "context": "context-simple"},
        "providers": [{"module": "provider-openai", "config": {"default_model": provider.default_model}}],
        "tools": [{"module": "tool-alpha"}],
    }
    session = AmplifierSession(plan, session_id="global-disabled-invalid")
    session.coordinator.loader = loader
    media.bind_media(session, SessionStore(tmp_path / "sessions"))
    await session.initialize()
    c = session.coordinator
    try:
        prepared = SimpleNamespace(mount_plan=plan, bundle=SimpleNamespace(tools=plan["tools"], providers=plan["providers"], hooks=[], context={}, agents={}))
        state = c.get_capability("web.media.construction")
        configurator = SessionConfigurator(session, prepared, coordinator=state.registration)
        c.register_capability("web.configurator", configurator)
        c.register_capability("web.configurator.view_bound", True)
        c.register_capability("web.prepared", prepared)
        with media.hook_configuration(c):
            await configurator.apply_saved_settings({"disabled": {"tools": ["alpha_tool"]}})
        # Invalidate the pre-seal graph via a failed configuration phase.
        with pytest.raises(RuntimeError, match="preseal-break"):
            with media.hook_configuration(c):
                raise RuntimeError("preseal-break")
        assert state.graph.participants_evidence()["state"] == "invalid"
        runtime = SimpleNamespace(session_id=session.session_id, generation=None, active=False)
        controls = RuntimeControls(session, runtime, ExecutionEvents(session.session_id, lambda event: None))
        with pytest.raises(RuntimeError, match="global settings disabled components"):
            await controls._restore_configurator({"disabled": {"tools": ["alpha_tool"]}})
    finally:
        await session.cleanup()


async def test_restore_configurator_propagates_config_error_and_preserves_saved_controls(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    from amplifier_foundation import SessionConfigurator
    from amplifier_web.runtime_controls import RuntimeControls
    from fixtures.narrow_tool_image_fixture import RecordingProvider

    provider = RecordingProvider()
    session = AmplifierSession(
        {"session": {"orchestrator": "loop-live", "context": "context-simple"},
         "providers": [{"module": "provider-openai", "config": {"default_model": provider.default_model}}]},
        session_id="restore-config-error",
    )
    session.coordinator.loader = ActualConsumerLoader(provider)
    media.bind_media(session, SessionStore(tmp_path / "sessions"))
    await session.initialize()
    c = session.coordinator
    try:
        prepared = SimpleNamespace(mount_plan=session.config, bundle=SimpleNamespace(tools=[], providers=session.config["providers"], hooks=[], context={}, agents={}))
        state = c.get_capability("web.media.construction")
        configurator = SessionConfigurator(session, prepared, coordinator=state.registration)
        c.register_capability("web.configurator", configurator)
        c.register_capability("web.configurator.view_bound", True)
        c.register_capability("web.prepared", prepared)

        async def bad_settings(settings):
            raise ValueError("corrupt saved configurator payload")

        monkeypatch.setattr(configurator, "apply_saved_settings", bad_settings)
        runtime = SimpleNamespace(session_id=session.session_id, generation=None, active=False)
        controls = RuntimeControls(session, runtime, ExecutionEvents(session.session_id, lambda event: None))
        original = json.dumps({"configurator": {"disabled": {"tools": ["alpha_tool"]}}, "mode": "plan"})
        controls.state_path().parent.mkdir(parents=True, exist_ok=True)
        controls.state_path().write_text(original, encoding="utf-8")
        with pytest.raises(ValueError, match="corrupt saved configurator payload"):
            await controls.restore()
        # Original saved controls file remains untouched on failed restore.
        assert controls.state_path().read_text(encoding="utf-8") == original
    finally:
        await session.cleanup()


@pytest.mark.parametrize("globally_disabled", [False, True])
async def test_restore_with_view_bound_configurator_and_absent_construction(tmp_path, monkeypatch, globally_disabled):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    from amplifier_foundation import SessionConfigurator
    from amplifier_web.app_guidance import install_app_access
    from amplifier_web.runtime_controls import RuntimeControls
    from fixtures.narrow_tool_image_fixture import RecordingProvider

    provider = RecordingProvider()
    loader = ActualConsumerLoader(provider)
    orig_load = loader.load

    async def load_alpha(module_id, config=None, **options):
        if module_id == "tool-alpha":
            async def mount_alpha(coordinator):
                await coordinator.mount("tools", SimpleNamespace(name="alpha_tool"), name="alpha_tool")
            return mount_alpha
        return await orig_load(module_id, config, **options)

    loader.load = load_alpha
    plan = {
        "session": {"orchestrator": "loop-live", "context": "context-simple"},
        "providers": [{"module": "provider-openai", "config": {"default_model": provider.default_model}}],
        "tools": [{"module": "tool-alpha"}],
    }
    session = AmplifierSession(plan, session_id=f"absent-construction-{globally_disabled}")
    session.coordinator.loader = loader
    media.bind_media(session, SessionStore(tmp_path / "sessions"))
    await session.initialize()
    c = session.coordinator
    try:
        prepared = SimpleNamespace(mount_plan=plan, bundle=SimpleNamespace(tools=plan["tools"], providers=plan["providers"], hooks=[], context={}, agents={}))
        state = c.get_capability("web.media.construction")
        configurator = SessionConfigurator(session, prepared, coordinator=state.registration)
        c.register_capability("web.configurator", configurator)
        c.register_capability("web.configurator.view_bound", True)
        c.register_capability("web.prepared", prepared)
        if globally_disabled:
            with media.hook_configuration(c):
                await configurator.apply_saved_settings({"disabled": {"tools": ["alpha_tool"]}})
        # Clear construction while configurator is still view-bound (Condition 4).
        media.downgrade_media(c, "media-seal-refused")
        assert c.get_capability("web.media.construction") is None
        runtime = SimpleNamespace(session_id=session.session_id, generation=None, active=False)
        controls = RuntimeControls(session, runtime, ExecutionEvents(session.session_id, lambda event: None))
        if globally_disabled:
            with pytest.raises(RuntimeError, match="global settings disabled components"):
                await controls._restore_configurator({"disabled": {"tools": ["alpha_tool"]}})
        else:
            await controls._restore_configurator({"disabled": {"tools": ["alpha_tool"]}})
            assert c.get_capability("web.configurator.view_bound") is False
            assert "alpha_tool" not in c.get("tools")
            async def allow(*args, **kwargs):
                return {"allowed": True}
            async def bridge(op, args):
                return {"ok": True}
            c.register_capability("web.work_effect_check", allow)
            await install_app_access(c, bridge, execution_role="root")
            await controls.perform("configuration.toggle", {"section": "tools", "name": "alpha_tool", "enabled": True})
            mounted = c.get("tools")["alpha_tool"]
            assert getattr(mounted, "_work_check", None) is not None or getattr(mounted, "_work_delivery_guard", None) is not None
    finally:
        await session.cleanup()
