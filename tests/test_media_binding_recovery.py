"""Deterministic tests for #3139: private-media binding invalidation, next-turn recovery,
sanitized repeat-failure diagnostics, and interrupted capture metadata status semantics.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import openai
import pytest

pytest.importorskip("amplifier_foundation.session.media_host")
from amplifier_core.llm_errors import InvalidRequestError
from amplifier_core.message_models import ChatRequest, Message
from amplifier_module_loop_streaming._request_refit import RefitProvider

from amplifier_web import feedback_diagnostics, session_files
from amplifier_web.coordination_delivery import CoordinationDelivery
from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.host import media
from amplifier_web.host.session import SelectedProvider
from amplifier_web.read_policy import mounted_read_file
from amplifier_web.request_refit import RequestFitChanged
from amplifier_web.service import AppService
from amplifier_web.session_health import (
    exception_details,
    generation_failure,
    terminal_exception_failure,
)
from amplifier_web.support_diagnostics import (
    exception_chain,
    public_exception_chain,
    terminal_exception_capture,
    terminal_media_binding_failure,
)
from amplifier_web.surface_delivery import SurfaceProvider
from test_coordination_delivery import Previous, available_requirements, empty_discovery
from test_media_revalidation_refit import (
    _DetachedRevalidateDelivery,
    _ValidatingProvider,
    _assert_media_scope_clean,
    _dispatch,
    _stage_tool_image,
)
from test_narrow_tool_images import picture, read as read_tool_image, root


class _MarkedValidatingProvider(_ValidatingProvider):
    """Validate private media capability only on marked requests, matching real providers."""

    async def _do_budget(self, request, *, request_options=None, **kwargs):
        prev = self.validate_capability
        self.validate_capability = prev and media.has_media(request)
        try:
            return await super()._do_budget(request, request_options=request_options, **kwargs)
        finally:
            self.validate_capability = prev

    async def complete(self, request, **kwargs):
        prev = self.validate_capability
        self.validate_capability = prev and media.has_media(request)
        try:
            return await super().complete(request, **kwargs)
        finally:
            self.validate_capability = prev

    async def stream(self, request, **kwargs):
        prev = self.validate_capability
        self.validate_capability = prev and media.has_media(request)
        try:
            async for item in super().stream(request, **kwargs):
                yield item
        finally:
            self.validate_capability = prev


async def _build_binding_rig(tmp_path, *, validate_capability=True):
    provider = _MarkedValidatingProvider(validate_capability=validate_capability)
    current = await root(tmp_path, provider=provider)
    req, raw_bytes = await _stage_tool_image(current, tmp_path)

    state = SimpleNamespace(refits=0, accepted_refits=0)
    scope = dict(
        rootSessionId="owner-1",
        runtimeSessionId="owner-1",
        generationId="generation-1",
        inputIds=["input-1"],
        inputCoverage="complete",
        stopRevision=0,
    )
    required = available_requirements()

    async def bridge(operation, args):
        if operation == "coordination.current":
            return {"work": {"available": True, "required": required, "discovery": empty_discovery()}}
        assert operation == "work.invocation.revalidate"
        return {"current": True, "effectAuthorized": False, "required": required}

    delivery = CoordinationDelivery(Previous(), bridge, origin_scope=lambda: copy.deepcopy(scope))
    surface = SurfaceProvider(provider, delivery, coordinator=current.coordinator)
    selected = SelectedProvider(
        provider,
        {"model": provider.default_model, "effort": "high", "max_output_tokens": 321},
        lambda _: surface,
    )

    async def refit(value, error, options, *, streaming):
        state.refits += 1
        decision = await selected.refit_request(
            value, error=error, context_estimate=20, request_options=options
        )
        if decision is not None:
            state.accepted_refits += 1
        return decision is not None

    return SimpleNamespace(
        current=current,
        provider=provider,
        delivery=delivery,
        surface=surface,
        selected=selected,
        loop_provider=RefitProvider(selected, refit),
        request=req,
        raw_bytes=raw_bytes,
        state=state,
        scope=scope,
    )


def _offline_openai_provider(wire, *, revoke_once, provider_box):
    from amplifier_module_provider_openai import OpenAIProvider

    async def before_http(request):
        if revoke_once["armed"] and request.url.path == "/v1/responses":
            body = json.loads(request.content)
            has_image = any(
                isinstance(block, dict) and block.get("type") == "input_image"
                for item in body.get("input", [])
                for block in (item.get("output", []) if item.get("type") == "function_call_output" else [])
            )
            if has_image:
                revoke_once["armed"] = False
                provider_box["coordinator"].get_capability(media.NAMESPACE).enabled = False

    async def respond(request):
        body = json.loads(request.content)
        wire.append((request.url.path, copy.deepcopy(body)))
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 42})
        return httpx.Response(
            200,
            json={
                "id": "resp-recovered",
                "object": "response",
                "created_at": 1,
                "model": "gpt-6.1-sol",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg-recovered",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "Recovered on next turn", "annotations": []}],
                    }
                ],
                "usage": {"input_tokens": 42, "output_tokens": 5, "total_tokens": 47},
            },
        )

    provider = OpenAIProvider(
        api_key="offline-fixture",
        config={"default_model": "gpt-6.1-sol", "use_streaming": False, "max_retries": 0},
    )
    provider._client = openai.AsyncOpenAI(
        api_key="offline-fixture",
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
            event_hooks={"request": [before_http]},
        ),
    )
    return provider


def _real_openai_media_refusal():
    from amplifier_module_provider_openai import OpenAIProvider, _media_request

    provider = OpenAIProvider(
        api_key="offline-fixture",
        config={"default_model": "gpt-6.1-sol", "use_streaming": False, "max_retries": 0},
    )
    marked_req = ChatRequest(
        messages=[Message(role="user", content="check", metadata={media.NAMESPACE: {"refs": []}})],
        model="gpt-6.1-sol",
    )
    try:
        _media_request.binding(provider, marked_req, {"model": "gpt-6.1-sol"})
    except InvalidRequestError as exc:
        return exc
    raise AssertionError("Expected OpenAI _media_request.binding to raise InvalidRequestError")


@pytest.mark.parametrize("invalidation", ["cap_disabled", "graph_invalidated", "source_policy", "asset_missing"])
@pytest.mark.parametrize("stream", [False, True])
async def test_media_binding_invalidation_between_count_and_send_refits_once_and_delivers(
    tmp_path, invalidation, stream
):
    rig = await _build_binding_rig(tmp_path)
    try:
        options = {"temperature": 0.3}
        await rig.selected.request_budget(rig.request, context_estimate=20, request_options=options)
        assert len(rig.provider.measured) == 1
        assert rig.surface.has_prepared_media_request(rig.selected._selected_requests[-1].selected)

        # Invalidate the media binding AFTER counting and BEFORE sending.
        if invalidation == "cap_disabled":
            rig.current.coordinator.get_capability(media.NAMESPACE).enabled = False
        elif invalidation == "graph_invalidated":
            rig.current.coordinator.get("tools")["rogue"] = SimpleNamespace(name="rogue")
        elif invalidation == "source_policy":
            mounted_read_file(rig.current.coordinator).denied_read_paths = [str(tmp_path)]
        elif invalidation == "asset_missing":
            media_dir = rig.current.store.directory("root-media") / "media" / "assets"
            for asset in media_dir.rglob("*"):
                if asset.is_file():
                    asset.unlink()

        result = await _dispatch(rig.loop_provider, rig.request, stream=stream)
        assert result == (["done"] if stream else "done")
        assert rig.state.accepted_refits == 1
        assert len(rig.provider.measured) == 2
        assert len(rig.provider.transported) == 1
        assert rig.provider.transported[0] is rig.provider.measured[1]
        assert rig.provider.transported[0] is not rig.provider.measured[0]
        sent_obs = [row for row in rig.provider.observations if row[0] in {"send", "stream"}]
        assert len(sent_obs) == 1 and sent_obs[0][2] == []
        # Old unsent provisional Work binding was discarded; only the delivered replacement remains.
        assert len(rig.delivery.requests) == 1
        assert not rig.selected._selected_requests and not rig.selected._refused_requests
        _assert_media_scope_clean(rig)

        # Next plain-text turn in the same conversation also succeeds cleanly.
        followup = ChatRequest(
            messages=[*rig.request.messages, Message(role="user", content="Continue in plain text")],
            tools=rig.request.tools,
        )
        await rig.selected.request_budget(followup, context_estimate=25, request_options=options)
        assert await _dispatch(rig.loop_provider, followup, stream=stream) == (["done"] if stream else "done")
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


@pytest.mark.parametrize("stream", [False, True])
async def test_repeated_media_binding_invalidation_fails_closed_and_next_text_turn_recovers(
    tmp_path, stream
):
    rig = await _build_binding_rig(tmp_path)
    try:
        options = {"temperature": 0.3}
        await rig.selected.request_budget(rig.request, context_estimate=20, request_options=options)

        def always_invalid_after_count():
            raise media.MediaBindingInvalidated("Prepared media source/provider/construction changed")

        rig.surface._media[id(rig.selected._selected_requests[-1].selected)][1].validate = always_invalid_after_count
        orig_refit = rig.surface.refit_request

        async def invalidating_refit(req, **kwargs):
            decision = await orig_refit(req, **kwargs)
            row = rig.surface._media.get(id(req))
            if row is not None:
                row[1].validate = always_invalid_after_count
            return decision

        rig.surface.refit_request = invalidating_refit
        with pytest.raises(RequestFitChanged) as exc_info:
            await _dispatch(rig.loop_provider, rig.request, stream=stream)
        assert exc_info.value.reason == "binding_changed"
        assert exc_info.value.local_refusal is True
        assert isinstance(exc_info.value.__cause__, media.MediaBindingInvalidated)
        assert rig.state.accepted_refits == 1
        assert len(rig.provider.measured) == 2
        assert not rig.provider.transported
        assert not rig.delivery.requests
        assert not rig.surface.prepared
        assert not rig.selected._selected_requests and not rig.selected._refused_requests
        _assert_media_scope_clean(rig)

        # Subsequent plain-text turn in the same conversation succeeds cleanly.
        rig.surface.refit_request = orig_refit
        plain_turn = ChatRequest(
            messages=[Message(role="user", content="New plain-text turn after interrupted media fit")],
            tools=rig.request.tools,
        )
        await rig.selected.request_budget(plain_turn, context_estimate=10, request_options=options)
        assert await _dispatch(rig.loop_provider, plain_turn, stream=stream) == (["done"] if stream else "done")
        assert len(rig.provider.transported) == 1
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


async def test_direct_binding_invalidation_discards_provisional_work_and_scope_mutation_never_refits(
    tmp_path,
):
    rig = await _build_binding_rig(tmp_path)
    try:
        options = {"temperature": 0.3}
        # 1) Direct binding invalidation without RefitProvider must still discard provisional Work.
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        assert len(rig.delivery.requests) == 1
        rig.current.coordinator.get_capability(media.NAMESPACE).enabled = False
        with pytest.raises(RequestFitChanged) as exc_info:
            await rig.surface.complete(rig.request, **options)
        assert exc_info.value.reason == "binding_changed"
        assert not rig.delivery.requests
        assert not rig.surface._media and not rig.surface.prepared

        # 2) Caller/request mutation must NOT be refitted or re-counted.
        rig.current.coordinator.get_capability(media.NAMESPACE).enabled = True
        rig.state.accepted_refits = 0
        await rig.selected.request_budget(rig.request, context_estimate=20, request_options=options)
        measured_before = len(rig.provider.measured)
        assert len(rig.delivery.requests) == 1
        rig.request.messages[0].content = "mutated by caller after count"
        with pytest.raises(ValueError) as mutate_exc:
            await rig.loop_provider.complete(rig.request, **options)
        assert not isinstance(mutate_exc.value, RequestFitChanged)
        assert rig.state.accepted_refits == 0
        assert len(rig.provider.measured) == measured_before
        assert not rig.provider.transported
        assert not rig.delivery.requests
        assert not rig.surface._media and not rig.surface.prepared
    finally:
        await rig.current.session.cleanup()


async def test_openai_provider_media_binding_error_recovers_on_next_text_turn_without_tool_replay(
    tmp_path,
):
    """Real OpenAIProvider._media_request count/send invalidation followed by a new text turn."""
    wire = []
    revoke_once = {"armed": True}
    provider_box = {}
    provider = _offline_openai_provider(wire, revoke_once=revoke_once, provider_box=provider_box)

    current = await root(tmp_path, provider=provider)
    provider.coordinator = current.coordinator
    provider_box["coordinator"] = current.coordinator
    try:
        path, _ = picture(tmp_path)
        result, _, refs, canonical = await read_tool_image(current, path)
        assert result.success is True and len(refs) == 1

        turn1 = ChatRequest(messages=[Message(**row) for row in canonical], model="gpt-6.1-sol")
        await current.wrapper.request_budget(turn1, context_estimate=20)
        assert any(url.endswith("/input_tokens") for url, _ in wire)

        with pytest.raises(InvalidRequestError, match="Private media request is unavailable") as exc_info:
            await current.wrapper.complete(turn1)

        detail = exception_details(exc_info.value)
        assert detail["category"] == "invalid_request"
        assert detail["code"] == "media_binding_changed"
        assert detail["replayed"] is False and detail["retryable"] is False
        assert not any(url == "/v1/responses" for url, _ in wire)
        assert not current.wrapper._media and not current.wrapper.prepared
        assert not current.coordinator.get_capability("web.media.request_only").requests

        # Turn 2: subsequent plain-text turn in the same conversation succeeds without tool replay.
        turn2 = ChatRequest(
            messages=[
                *[Message(**row) for row in canonical],
                Message(role="user", content="Continue without reattaching the screenshot."),
            ],
            model="gpt-6.1-sol",
        )
        await current.wrapper.request_budget(turn2, context_estimate=25)
        response = await current.wrapper.complete(turn2)
        assert response.content[0].text == "Recovered on next turn"
        sends = [body for url, body in wire if url == "/v1/responses"]
        assert len(sends) == 1 and "Image unavailable" in json.dumps(sends[0])
        assert not current.wrapper._media and not current.wrapper.prepared
    finally:
        await current.session.cleanup()


async def test_repeat_openai_media_binding_failures_preserve_sanitized_diagnostics_without_leak():
    """Repeat InvalidRequestError from _media_request preserves sanitized diagnostics on both turns."""
    from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure

    events = ExecutionEvents("root", lambda _: None)

    class FailingMediaProvider:
        def __init__(self, exc):
            self._exc = exc

        def get_info(self):
            return SimpleNamespace(id="openai", defaults={"model": "gpt-6.1-sol"})

        async def complete(self, request):
            raise self._exc

    for turn_idx in (1, 2):
        err = _real_openai_media_refusal()
        gen_id, input_id = f"gen-{turn_idx}", f"input-{turn_idx}"
        events.lifecycle({"type": "generation.started", "generation_id": gen_id, "initial_input_id": input_id})
        events.lifecycle({"type": "input.delivered", "input_id": input_id})
        provider = events.instrument_provider("root", FailingMediaProvider(err))
        with pytest.raises(InvalidRequestError):
            await provider.complete(SimpleNamespace(model="gpt-6.1-sol"))

        node = [n for n in events.nodes.values() if n.get("generationId") == gen_id][-1]
        assert (node["phase"], node["failure"]["category"], node["failure"]["code"]) == (
            "error",
            "invalid_request",
            "media_binding_changed",
        )
        native = turn_failure(err)
        wrapper = ManagerTurnError(native)
        wrapper.__cause__ = err
        session = {
            "id": "root",
            "status": "interrupted",
            "failure": {**generation_failure(native), "generationId": gen_id, "inputIds": [input_id], "recordedAt": turn_idx},
            "generations": [{"event": "generation.failed", "generation_id": gen_id, "input_ids": [input_id], **native}],
        }
        capture = {"generationId": gen_id, "inputIds": [input_id], "errorType": native["error_type"],
                   "exceptionChain": exception_chain(wrapper)}
        assert terminal_exception_capture(capture) is not None
        assert terminal_media_binding_failure(public_exception_chain(capture["exceptionChain"])) is True

        enriched = terminal_exception_failure(session, capture)
        assert enriched is not None and enriched["code"] == "media_binding_changed"
        assert enriched["replayed"] is False and enriched["retryable"] is False
        assert "binding changed" in enriched["summary"]

        session["failure"] = enriched
        report = feedback_diagnostics.failure_report(session)
        assert report["code"] == "media_binding_changed"
        assert report["exceptionChain"][1]["providerFailure"] == {"code": "media_binding_changed"}
        assert any(frame["file"] == "_media_request.py" for frame in report["exceptionChain"][1]["frames"])
        snap = feedback_diagnostics.snapshot({"revision": 1, "selectedSessionId": "root", "sessions": [session]}, now=10)
        assert snap["conversation"]["status"] == "interrupted"
        assert snap["troubleshooting"]["recordedFailure"]["code"] == "media_binding_changed"

    # Forged InvalidRequestError outside _media_request must NEVER be certified as media_binding_changed.
    try:
        raise InvalidRequestError(
            "Private media request is unavailable or its count/send binding changed; PRIVATE_SECRET",
            provider="openai",
            retryable=False,
        )
    except InvalidRequestError as forged:
        assert terminal_media_binding_failure(exception_chain(forged)) is False
        forged_detail = exception_details(forged)
        assert forged_detail.get("code") != "media_binding_changed"
        assert "PRIVATE_SECRET" not in json.dumps(forged_detail)


def test_interrupted_runtime_capture_metadata_does_not_report_completed(tmp_path):
    """Capture metadata must reflect interrupted runtime instead of stale completed status."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session_id = "sess-interrupted-capture"
    capture_path = session_files.capture_dir(workspace, session_id)
    capture_path.mkdir(parents=True)
    meta_path = capture_path / "metadata.json"

    meta_path.write_text(
        json.dumps(
            {
                "format": "context-intelligence",
                "version": "1.0.0",
                "session_id": session_id,
                "workspace": "proj",
                "working_dir": str(workspace),
                "started_at": "2026-12-18T09:30:00+00:00",
                "last_event_at": "2026-12-18T09:32:35+00:00",
                "ended_at": "2026-12-18T09:32:35+00:00",
                "status": "completed",
                "custom_hook_field": "preserve-me",
            }
        )
    )

    # Ordinary non-terminal event must not clobber existing hook metadata.
    session_files.append_event(
        workspace,
        session_id,
        "runtime:error",
        {"timestamp": "2026-12-18T09:32:42+00:00", "event_id": "err-1", "errorType": "InvalidRequestError"},
    )
    assert json.loads(meta_path.read_text())["status"] == "completed"

    # Confirmed interrupted runtime exit updates capture metadata from completed -> interrupted.
    session_files.append_event(
        workspace,
        session_id,
        "runtime:ended",
        {"timestamp": "2026-12-18T09:32:43+00:00", "event_id": "end-1", "status": "interrupted"},
    )
    updated = json.loads(meta_path.read_text())
    assert updated["status"] == "interrupted"
    assert updated["ended_at"] == "2026-12-18T09:32:43+00:00"
    assert updated["last_event_at"] == "2026-12-18T09:32:43+00:00"
    assert updated["custom_hook_field"] == "preserve-me"

    # More specific non-completed terminal status (failed) is preserved, never downgraded.
    meta_path.write_text(json.dumps({**updated, "status": "failed"}))
    session_files.append_event(
        workspace,
        session_id,
        "runtime:ended",
        {"timestamp": "2026-12-18T09:36:27+00:00", "event_id": "end-2", "status": "interrupted"},
    )
    assert json.loads(meta_path.read_text())["status"] == "failed"

    # Fresh capture directory created by runtime:ended (interrupted) starts as interrupted, not running.
    fresh_id = "sess-fresh-interrupted"
    session_files.append_event(
        workspace,
        fresh_id,
        "runtime:ended",
        {"timestamp": "2026-12-18T09:36:27+00:00", "event_id": "end-3", "status": "interrupted"},
    )
    fresh_meta = json.loads((session_files.capture_dir(workspace, fresh_id) / "metadata.json").read_text())
    assert fresh_meta["status"] == "interrupted"
    assert fresh_meta["ended_at"] == "2026-12-18T09:36:27+00:00"


async def test_diagnostics_collector_flushes_interrupted_runtime_into_capture_metadata(tmp_path):
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        session = app._session()
        sid = session["id"]
        now = datetime.now(timezone.utc).isoformat()
        capture_path = session_files.capture_dir(tmp_path, sid)
        capture_path.mkdir(parents=True, exist_ok=True)
        meta_path = capture_path / "metadata.json"
        meta_path.write_text(
            json.dumps(
                {
                    "format": "context-intelligence",
                    "version": "1.0.0",
                    "session_id": sid,
                    "workspace": "proj",
                    "working_dir": str(tmp_path),
                    "started_at": now,
                    "last_event_at": now,
                    "status": "completed",
                }
            )
        )
        app.diagnostics.runtime_event("runtime.ended", {"sessionId": sid, "status": "interrupted"}, session)
        await app.diagnostics.flush()
        assert json.loads(meta_path.read_text())["status"] == "interrupted"
    finally:
        await app.close()


@pytest.mark.parametrize(("outcome", "expected"), [("error", "failed"), ("interrupted", "interrupted")])
async def test_worker_cleanup_aligns_session_end_status_after_failed_or_interrupted_generation(
    outcome, expected
):
    from amplifier_web.runtime_worker import Worker

    emitted = []

    class FakeSession:
        def __init__(self):
            self.status = SimpleNamespace(status="completed")

        async def cleanup(self):
            emitted.append(self.status.status)

    worker = Worker()
    worker.session = FakeSession()
    worker.root_generation_outcome = outcome
    worker.shutdown.set()

    async def noop_read():
        return None

    worker.read = noop_read
    await worker._run()
    assert emitted == [expected]


@pytest.mark.parametrize("status_kind", ["missing", "none", "readonly"])
@pytest.mark.parametrize("outcome", ["error", "interrupted"])
async def test_worker_cleanup_runs_when_session_status_is_missing_none_or_readonly(
    status_kind, outcome
):
    from amplifier_web.runtime_worker import Worker

    cleaned = []

    class ReadOnlyStatus:
        @property
        def status(self):
            return "running"

    class FakeSession:
        def __init__(self):
            if status_kind == "none":
                self.status = None
            elif status_kind == "readonly":
                self.status = ReadOnlyStatus()

        async def cleanup(self):
            cleaned.append(status_kind)

    worker = Worker()
    worker.session = FakeSession()
    worker.root_generation_outcome = outcome
    worker.shutdown.set()

    async def noop_read():
        return None

    worker.read = noop_read
    await worker._run()
    assert cleaned == [status_kind]


def _track_discarded_work(delivery):
    discarded = []
    orig_discard = delivery.discard_work

    def tracked(binding):
        discarded.append(binding)
        orig_discard(binding)

    delivery.discard_work = tracked
    return discarded


async def test_unconsumed_provisional_work_is_discarded_on_prepare_budget_stream_close_and_release(
    tmp_path, monkeypatch
):
    rig = await _build_binding_rig(tmp_path)
    discarded = _track_discarded_work(rig.delivery)
    options = {"temperature": 0.3}
    try:
        # 1) prepare_media() raising after work_request(cached) captures a binding.
        async def fail_prepare_media(*args, **kwargs):
            raise RuntimeError("prepare_media boom")

        monkeypatch.setattr(media, "prepare_media", fail_prepare_media)
        with pytest.raises(RuntimeError, match="prepare_media boom"):
            await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        assert len(discarded) == 1
        assert not rig.delivery.requests and not rig.surface.prepared and not rig.surface._media
        monkeypatch.undo()

        # 2) Initial provider budget measurement raising (both media and plain-text requests).
        for req in (
            rig.request,
            ChatRequest(messages=[Message(role="user", content="plain text")], tools=rig.request.tools),
        ):
            discarded.clear()
            rig.provider.fail_on_count = len(rig.provider.measured) + 1
            with pytest.raises(ValueError, match="offline count failed"):
                await rig.surface.request_budget(req, context_estimate=20, request_options=options)
            assert len(discarded) == 1
            assert not rig.delivery.requests and not rig.surface.prepared and not rig.surface._media
        rig.provider.fail_on_count = None

        # 3) Never-started _ClosingMediaStream closure discards provisional Work (media and plain-text).
        for req in (
            rig.request,
            ChatRequest(messages=[Message(role="user", content="stream never started")], tools=rig.request.tools),
        ):
            discarded.clear()
            await rig.surface.request_budget(req, context_estimate=20, request_options=options)
            expected_binding = rig.surface.prepared[-1][3]
            assert any(row is expected_binding for row in rig.delivery.requests.values())
            stream = rig.surface.stream(req, **options)
            await stream.aclose()
            assert len(discarded) == 1 and discarded[0] is expected_binding
            assert not rig.delivery.requests and not rig.surface.prepared and not rig.surface._media

        # 4) Explicit release_media_request() discards provisional Work.
        discarded.clear()
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        explicit_binding = rig.surface.prepared[-1][3]
        assert rig.surface.release_media_request(rig.request, request_options=options) is True
        assert len(discarded) == 1 and discarded[0] is explicit_binding
        assert not rig.delivery.requests and not rig.surface.prepared and not rig.surface._media
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


async def test_provisional_work_is_discarded_on_cache_eviction_and_kept_when_committed(tmp_path):
    rig = await _build_binding_rig(tmp_path)
    discarded = _track_discarded_work(rig.delivery)
    options = {"temperature": 0.3}
    try:
        # 1) Prepared-entry eviction discards the evicted older unconsumed provisional Work.
        orig_remember = rig.delivery._remember_work
        # Keep all bindings in delivery.requests so only SurfaceProvider's discard_work can remove evicted ones.
        rig.delivery._remember_work = lambda identity, binding: rig.delivery.requests.__setitem__(identity, binding)
        try:
            reqs = [
                rig.request,
                *[
                    ChatRequest(messages=[Message(role="user", content=f"turn {i}")], tools=rig.request.tools)
                    for i in range(1, 5)
                ],
            ]
            await rig.surface.request_budget(reqs[0], context_estimate=20, request_options=options)
            first_binding = rig.surface.prepared[0][3]
            assert first_binding is not None and rig.surface.has_prepared_media_request(reqs[0])
            for req in reqs[1:]:
                await rig.surface.request_budget(req, context_estimate=20, request_options=options)
            assert len(discarded) == 1 and discarded[0] is first_binding
            assert all(row is not first_binding for row in rig.delivery.requests.values())
            assert len(rig.surface.prepared) == 4 and len(rig.delivery.requests) == 4
            assert not rig.surface.has_prepared_media_request(reqs[0])
            for req in reqs[1:]:
                rig.surface._release_media(req)
            assert not rig.delivery.requests and not rig.surface.prepared
        finally:
            rig.delivery._remember_work = orig_remember

        # 2) Committed complete() and started stream() MUST NOT discard committed Work.
        discarded.clear()
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        complete_binding = rig.surface.prepared[-1][3]
        assert await rig.surface.complete(rig.request, **options) == "done"
        assert discarded == []
        assert any(row is complete_binding for row in rig.delivery.requests.values())
        assert not rig.surface.prepared and not rig.surface._media

        discarded.clear()
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        stream_binding = rig.surface.prepared[-1][3]
        stream = rig.surface.stream(rig.request, **options)
        chunks = [chunk async for chunk in stream]
        await stream.aclose()
        assert chunks == ["done"]
        assert discarded == []
        assert any(row is stream_binding for row in rig.delivery.requests.values())
        assert not rig.surface.prepared and not rig.surface._media
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


async def _build_bare_surface_refit_rig(tmp_path, *, mode="changed_once"):
    provider = _MarkedValidatingProvider(validate_capability=True)
    current = await root(tmp_path, provider=provider)
    req, raw_bytes = await _stage_tool_image(current, tmp_path)

    state = SimpleNamespace(revalidations=0, refits=0, accepted_refits=0, prepares=0)
    scope = dict(
        rootSessionId="owner-1",
        runtimeSessionId="owner-1",
        generationId="generation-1",
        inputIds=["input-1"],
        inputCoverage="complete",
        stopRevision=0,
    )
    required = available_requirements()

    async def bridge(operation, args):
        if operation == "coordination.current":
            return {"work": {"available": True, "required": required, "discovery": empty_discovery()}}
        assert operation == "work.invocation.revalidate"
        return {"current": True, "effectAuthorized": False, "required": required}

    delivery = _DetachedRevalidateDelivery(
        Previous(), bridge, origin_scope=lambda: copy.deepcopy(scope), mode=mode, state=state
    )
    surface = SurfaceProvider(provider, delivery, coordinator=current.coordinator)

    async def refit(value, error, options, *, streaming):
        state.refits += 1
        decision = await surface.refit_request(
            value, error=error, context_estimate=20, request_options=options
        )
        if decision is not None:
            state.accepted_refits += 1
        return decision is not None

    return SimpleNamespace(
        current=current,
        provider=provider,
        delivery=delivery,
        surface=surface,
        loop_provider=RefitProvider(surface, refit),
        request=req,
        raw_bytes=raw_bytes,
        state=state,
        scope=scope,
    )


async def test_bare_surface_provider_streaming_refit_preserves_refit_candidate_on_old_stream_close(
    tmp_path,
):
    """Bare SurfaceProvider + RefitProvider streaming refit must not clobber the refit candidate."""
    rig = await _build_bare_surface_refit_rig(tmp_path, mode="changed_once")
    discarded = _track_discarded_work(rig.delivery)
    options = {"temperature": 0.3}
    try:
        # 1) Media request: revalidation alters content once -> old candidate discarded once,
        # refit candidate survives the refused stream's aclose() and completes cleanly.
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        old_binding = rig.surface.prepared[-1][3]
        assert len(rig.provider.measured) == 1
        assert rig.surface.has_prepared_media_request(rig.request)

        chunks = await _dispatch(rig.loop_provider, rig.request, stream=True)
        assert chunks == ["done"]
        assert rig.state.accepted_refits == 1
        assert len(rig.provider.measured) == 2
        assert len(rig.provider.transported) == 1
        assert rig.provider.transported[0] is rig.provider.measured[1]
        assert rig.provider.transported[0] is not rig.provider.measured[0]
        assert len(discarded) == 1 and discarded[0] is old_binding
        assert len(rig.delivery.requests) == 1
        assert all(row is not old_binding for row in rig.delivery.requests.values())
        assert not rig.surface.prepared and not rig.surface._media
        _assert_media_scope_clean(rig)

        # 2) Plain-text reduced refit reusing the same Work binding: old stream close still must
        # not clobber the new refit entry or discard the reused binding.
        discarded.clear()
        rig.state.revalidations = 0
        rig.state.accepted_refits = 0
        plain_req = ChatRequest(
            messages=[Message(role="user", content="Plain-text streaming refit")],
            tools=rig.request.tools,
        )
        await rig.surface.request_budget(plain_req, context_estimate=20, request_options=options)
        reused_binding = rig.surface.prepared[-1][3]
        chunks = await _dispatch(rig.loop_provider, plain_req, stream=True)
        assert chunks == ["done"]
        assert rig.state.accepted_refits == 1
        assert rig.provider.transported[-1] is rig.provider.measured[-1]
        assert discarded == []
        assert any(row is reused_binding for row in rig.delivery.requests.values())
        assert not rig.surface.prepared and not rig.surface._media
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


async def test_never_started_stream_close_does_not_clobber_newly_prepared_refit_candidate(
    tmp_path,
):
    """Closing a never-started stream after revalidation + refit never clobbers the new candidate."""
    rig = await _build_bare_surface_refit_rig(tmp_path, mode="changed_once")
    discarded = _track_discarded_work(rig.delivery)
    options = {"temperature": 0.3}
    try:
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        old_entry = rig.surface.prepared[-1]
        old_binding = old_entry[3]
        never_started = rig.surface.stream(rig.request, **options)

        # Simulate pre-transport revalidation altering content on the same canonical request
        # and RefitProvider caching a replacement candidate BEFORE never_started.aclose() runs.
        with pytest.raises(RequestFitChanged) as exc_info:
            await anext(rig.surface.stream(rig.request, **options))
        assert exc_info.value.reason == "content_changed"
        assert len(discarded) == 1 and discarded[0] is old_binding

        decision = await rig.surface.refit_request(
            rig.request, error=exc_info.value, context_estimate=20, request_options=options
        )
        assert decision is not None
        assert len(rig.surface.prepared) == 1
        new_entry = rig.surface.prepared[-1]
        new_binding = new_entry[3]
        new_media = rig.surface._media[id(rig.request)][1]
        assert new_entry is not old_entry and new_binding is not old_binding

        # Closing the older never-started stream must leave the replacement candidate intact.
        await never_started.aclose()
        assert rig.surface.prepared == [new_entry]
        assert rig.surface.has_prepared_media_request(rig.request)
        assert rig.surface._media[id(rig.request)][1] is new_media
        assert len(discarded) == 1 and discarded[0] is old_binding
        assert any(row is new_binding for row in rig.delivery.requests.values())

        # Streaming through RefitProvider consumes the intact refit candidate cleanly.
        chunks = await _dispatch(rig.loop_provider, rig.request, stream=True)
        assert chunks == ["done"]
        assert rig.state.accepted_refits == 0
        assert len(rig.provider.measured) == 2
        assert rig.provider.transported == [rig.provider.measured[1]]
        assert len(discarded) == 1 and discarded[0] is old_binding
        assert any(row is new_binding for row in rig.delivery.requests.values())
        assert not rig.surface.prepared and not rig.surface._media
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()
