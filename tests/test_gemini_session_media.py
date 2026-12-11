"""Real Unified/Foundation/Gemini boundary, with only Google transport replaced.

Run with AMPLIFIER_TEST_GEMINI_WIRE=1 and the selected Gemini package installed.
The ordinary host dev group intentionally does not install every provider.
No Google entitlement, inference, or full live-loop turn is claimed here.
"""
import json
import os
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from amplifier_core import AmplifierSession
from amplifier_core.llm_errors import InvalidRequestError
from amplifier_core.message_models import ChatRequest, ImageBlock, Message, TextBlock

from amplifier_web.host import media
from amplifier_web.host.storage import SessionStore
from amplifier_web.surface_delivery import SurfaceProvider
from fixtures.narrow_tool_image_fixture import ActualConsumerLoader, MediaOnlyDelivery

pytestmark = pytest.mark.skipif(
    os.environ.get("AMPLIFIER_TEST_GEMINI_WIRE") != "1",
    reason="requires selected Gemini package; set AMPLIFIER_TEST_GEMINI_WIRE=1",
)


@pytest.fixture
async def gemini_media(tmp_path, monkeypatch, request):
    import amplifier_module_provider_gemini as gemini
    from google import genai
    from google.genai import types
    sdk_client = genai.Client

    def no_network(*args, **kwargs):
        pytest.fail("Gemini session-media qualification cannot open a socket")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr("google.genai.Client", no_network)
    for name in ("GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI",
                 "GOOGLE_GENAI_USE_ENTERPRISE"):
        monkeypatch.delenv(name, raising=False)

    selected = getattr(request, "param", "gemini-3.7-flash")
    model = selected[0] if isinstance(selected, tuple) else selected
    managed = isinstance(selected, tuple)

    class Loader(ActualConsumerLoader):
        async def load(self, module_id, config, **kwargs):
            if module_id == "provider-gemini":
                async def mount(coordinator):
                    return await gemini.mount(coordinator, config)
                return mount
            if module_id == "context-managed":
                from amplifier_module_context_managed import mount as context_mount
                async def mount(coordinator):
                    return await context_mount(coordinator, config)
                return mount
            return await super().load(module_id, config, **kwargs)

    plan = {
        "session": {"orchestrator": {"module": "loop-live", "config": {
            "configured_bundle": True}}, "context": {
                "module": "context-managed" if managed else "context-simple",
                "config": {"foreground_continuation": True} if managed else {}}},
        "providers": [{"module": "provider-gemini", "config": {
            "api_key": "offline-placeholder", "default_model": model, "max_retries": 0}}],
    }
    session = AmplifierSession(plan, session_id="gemini-media-boundary")
    coordinator = session.coordinator
    coordinator.loader = Loader(None)
    media.bind_media(session, SessionStore(tmp_path / "sessions"))
    await session.initialize()
    provider = coordinator.get("providers")["gemini"]
    try:
        async def checkpoint():
            return []
        coordinator.register_capability("session.durable_checkpoint", checkpoint)
        assert await coordinator.get("orchestrator")._media_consumer.refresh()
        assert media.seal_hook_graph(coordinator)
        capability = coordinator.get_capability(media.NAMESPACE)
        assert capability.enabled is True

        counted = []
        real_client = httpx.AsyncClient
        def receive(outgoing):
            if outgoing.method == "GET":
                assert outgoing.url.path == "/v1beta/models"
                return httpx.Response(200, json={"models": [
                    {"name": "models/" + known, "inputTokenLimit": 1_048_576,
                     "outputTokenLimit": 65_536,
                     "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"]}
                    for known in ("gemini-3.7-flash", "gemini-4-neon")
                ]})
            counted.append(json.loads(outgoing.content))
            return httpx.Response(200, json={"totalTokens": 12})
        def count_client(*, timeout):
            return real_client(timeout=timeout, transport=httpx.MockTransport(receive))
        discovery_client = sdk_client(api_key="offline-placeholder", http_options=types.HttpOptions(
            async_client_args={"transport": httpx.MockTransport(receive)}))
        monkeypatch.setattr(httpx, "AsyncClient", count_client)
        response = types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(parts=[types.Part(text="OK")]))],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=12, candidates_token_count=1, total_token_count=13),
        )
        async def chunks():
            yield response
        models = SimpleNamespace(
            generate_content=AsyncMock(return_value=response),
            generate_content_stream=AsyncMock(side_effect=lambda **kwargs: chunks()),
        )
        client = SimpleNamespace(aio=SimpleNamespace(models=models), vertexai=False,
                                 _api_client=discovery_client._api_client)
        provider._client = provider._count_route_client = client
        provider._client_uses_canonical_developer_route = True
        wrapper = SurfaceProvider(provider, MediaOnlyDelivery(), coordinator=coordinator)
        yield SimpleNamespace(session=session, coordinator=coordinator, provider=provider,
                              wrapper=wrapper, capability=capability, models=models, counted=counted)
    finally:
        # The synthetic client has no real transport to close.
        provider._client = provider._count_route_client = None
        await session.cleanup()
        if "discovery_client" in locals():
            await discovery_client.aio.aclose()
            discovery_client.close()


async def invoke(rig, request, operation):
    if operation == "budget":
        result = await rig.wrapper.request_budget(request, context_estimate=100)
        if rig.provider.default_model in {"gemini-3.7-flash", "gemini-4-neon"}:
            assert result["estimated_input_tokens"] == 12
        else:
            # The explicit synthetic unknown is absent from this HTTP catalogue.
            # No media refusal is progress, not an invented token count.
            assert result is None
    else:
        # Gemini exposes streaming through complete(), not a separate stream().
        rig.provider.use_streaming = operation == "stream"
        result = await rig.wrapper.complete(request)
        assert result.content[0].text == "OK"
    return result


def assert_no_generation(rig):
    rig.models.generate_content.assert_not_called()
    rig.models.generate_content_stream.assert_not_called()


@pytest.mark.parametrize("gemini_media", ["gemini-4-neon", "gemini-99-absent-fixture", "gemini-3.7-flash"], indirect=True)
@pytest.mark.parametrize("operation", ["budget", "complete", "stream"])
async def test_plain_text_skips_projection_without_media_refusal(gemini_media, operation):
    rig = gemini_media
    request = ChatRequest(messages=[Message(role="user", content="Hi")], max_output_tokens=32)
    before = request.model_dump_json()
    assert await media.prepare_media(rig.coordinator, rig.provider, request) is None
    try:
        await invoke(rig, request, operation)
    except InvalidRequestError:
        # The old full package must fail before either Google boundary, not
        # merely return an error after a count or partial generation.
        assert not rig.counted
        assert_no_generation(rig)
        raise
    assert request.model_dump_json() == before
    assert not rig.wrapper._media
    assert not rig.coordinator.get_capability("web.media.request_only").requests
    if operation == "budget":
        assert len(rig.counted) == (0 if rig.provider.default_model == "gemini-99-absent-fixture" else 1)
        assert_no_generation(rig)
    else:
        assert not rig.counted
        assert (rig.models.generate_content_stream if operation == "stream"
                else rig.models.generate_content).await_count == 1


async def warning_fit(rig):
    # Empty refs deliberately create a registered, warning-only private view.
    # This is not the host's unsupported-provider WarningProjection fallback.
    request = ChatRequest(messages=[Message(role="user", content="Remember this",
        metadata={media.NAMESPACE: {"refs": []}})], max_output_tokens=32)
    await rig.wrapper.request_budget(request, context_estimate=100)
    assert len(rig.counted) == 1
    projection = rig.wrapper._media[id(request)][1]
    assert projection.request is not request
    assert rig.capability.validate(projection.request, purpose="transport", request_options={})["valid"]
    return request, projection


@pytest.mark.parametrize("operation", ["complete", "stream"])
async def test_registered_projection_count_send_then_release(gemini_media, operation):
    rig = gemini_media
    request, projection = await warning_fit(rig)
    private = projection.request
    before = request.model_dump_json()
    await invoke(rig, request, operation)
    assert request.model_dump_json() == before
    assert not rig.wrapper._media and private.messages == []
    with pytest.raises(ValueError):
        rig.capability.validate(private, purpose="transport", request_options={})


@pytest.mark.parametrize("operation", ["complete", "stream"])
@pytest.mark.parametrize("change", ["carrier-stripped", "contents-stripped", "options", "released"])
async def test_fitted_warning_cannot_bypass_host_validation(gemini_media, operation, change):
    rig = gemini_media
    request, projection = await warning_fit(rig)
    private = projection.request
    if change == "carrier-stripped":
        for message in private.messages:
            message.metadata = {}
    elif change == "contents-stripped":
        private.messages.clear()
    elif change == "released":
        projection.prepared.release()
    rig.provider.use_streaming = operation == "stream"
    with pytest.raises((ValueError, InvalidRequestError)):
        await rig.wrapper.complete(request, **({"temperature": 0.1} if change == "options" else {}))
    assert_no_generation(rig)
    assert not rig.wrapper._media
    # A refused media attempt must not poison an independent text turn.
    await invoke(rig, ChatRequest(messages=[Message(role="user", content="Continue in text")]), operation)


@pytest.mark.parametrize("operation", ["complete", "stream"])
async def test_copied_marked_projection_has_no_foundation_witness(gemini_media, operation):
    rig = gemini_media
    request, projection = await warning_fit(rig)
    detached = projection.request.model_copy(deep=True)
    # Exercise the real provider boundary, rather than replacing private host
    # cache fields with a state that no ordinary wrapper operation produces.
    rig.provider.use_streaming = operation == "stream"
    with pytest.raises(InvalidRequestError, match="session media validation refused"):
        await rig.provider.complete(detached)
    assert_no_generation(rig)
    # Rejecting a detached copy does not revoke the original issued projection.
    await invoke(rig, request, operation)


@pytest.mark.parametrize("operation", ["budget", "complete", "stream"])
async def test_forged_inline_image_is_not_plain_text(gemini_media, operation):
    rig = gemini_media
    request = ChatRequest(messages=[Message(role="user", content=[
        TextBlock(text="not an admitted upload"),
        ImageBlock(source={"type": "base64", "media_type": "image/png", "data": "cGl4ZWxz"}),
    ])])
    with pytest.raises(InvalidRequestError, match="session media validation refused"):
        await invoke(rig, request, operation)
    assert not rig.counted
    assert_no_generation(rig)


@pytest.mark.parametrize("gemini_media", ["gemini-99-absent-fixture"], indirect=True)
async def test_unknown_count_reaches_optional_loop_completion(gemini_media, monkeypatch):
    """Do not fabricate provider-count support to force the measured branch."""
    rig = gemini_media
    rig.provider.use_streaming = False
    decisions = []
    original = rig.wrapper.request_budget
    async def observe(request, *, request_options=None, **kwargs):
        result = await original(request, request_options=request_options, **kwargs)
        decisions.append(result)
        return result
    monkeypatch.setattr(rig.wrapper, "request_budget", observe)
    diagnostic = AsyncMock(wraps=rig.provider._report_request_budget_unavailable)
    monkeypatch.setattr(rig.provider, "_report_request_budget_unavailable", diagnostic)
    monkeypatch.setattr(rig.coordinator.get("orchestrator"), "root_provider", rig.wrapper)
    # Cold discovery advertises an asynchronous counting seam, not a fabricated
    # limit. Once the HTTP catalogue omits this model it must settle unavailable.
    assert await rig.session.execute("Hi") == "OK"
    assert "request_budget:provider_count" not in rig.provider.get_info().capabilities
    assert decisions and all(value is None for value in decisions)
    assert diagnostic.await_count and all(call.args == ("unsupported_model",)
                                         for call in diagnostic.await_args_list)
    assert not rig.counted
    rig.models.generate_content.assert_awaited_once()
    rig.models.generate_content_stream.assert_not_awaited()
    assert rig.capability.enabled and not rig.wrapper._media


@pytest.mark.parametrize("gemini_media", [("gemini-99-absent-fixture", "context-managed")], indirect=True)
async def test_optional_context_final_count_keeps_local_fit(gemini_media):
    """Real Context final-count capability; not loop-driven measured selection."""
    rig = gemini_media
    rig.provider.use_streaming = False
    await rig.coordinator.get("context").set_messages([{"role": "user", "content": "Hi"}])
    attempts = []
    async def count_view(rows):
        request = ChatRequest(messages=[Message(**row) for row in rows], max_output_tokens=32)
        decision = await rig.wrapper.request_budget(request, context_estimate=100)
        attempt = {"dispatch": request, "budget_decision": decision}
        attempts.append(attempt)
        return attempt
    measured = rig.coordinator.get_capability("context.measured_request_view")
    result = await measured(provider=rig.wrapper, retain_contents=[], count_view=count_view)
    final = result["final_attempt"]
    assert any(final is attempt for attempt in attempts)
    assert final["budget_decision"] is None
    assert result["measured_before"] is result["measured_after"] is None
    assert result["outcome"] == "unchanged"
    assert (await rig.wrapper.complete(final["dispatch"])).content[0].text == "OK"
    assert not rig.counted
    rig.models.generate_content.assert_awaited_once()
