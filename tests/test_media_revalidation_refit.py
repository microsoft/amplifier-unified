"""Bounded pre-transport refit for prepared media when host revalidation changes content."""
from __future__ import annotations

import copy
import logging
from types import SimpleNamespace

import pytest

pytest.importorskip("amplifier_foundation.session.media_host")
from amplifier_core.message_models import ChatRequest, Message, ToolSpec
from amplifier_module_loop_streaming._request_refit import RefitProvider

from amplifier_web.coordination_delivery import CoordinationDelivery
from amplifier_web.host import media
from amplifier_web.host.session import SelectedProvider
from amplifier_web.request_refit import RequestFitChanged
from amplifier_web.surface_delivery import SurfaceProvider
from fixtures.narrow_tool_image_fixture import MediaOnlyDelivery, RecordingProvider
from test_coordination_delivery import Previous, available_requirements, empty_discovery
from test_narrow_tool_images import picture, read as read_tool_image, root


async def _stage_tool_image(current, tmp_path):
    """Stage a real PNG through read_file + tool:post + publish + durable checkpoint."""
    path, raw_bytes = picture(tmp_path)
    result, _, refs, canonical = await read_tool_image(current, path)
    assert result.success is True and len(refs) == 1
    return ChatRequest(
        messages=[Message(**row) for row in canonical],
        tools=[ToolSpec(name="app_control", description="app", parameters={"type": "object"})],
    ), raw_bytes


def _warning_request():
    return ChatRequest(
        messages=[
            Message(
                role="user",
                content="Inspect the image.",
                metadata={media.NAMESPACE: {"refs": []}},
            )
        ],
        tools=[ToolSpec(name="app_control", description="app", parameters={"type": "object"})],
    )


class _ValidatingProvider(RecordingProvider):
    """RecordingProvider that also tracks measured/transported requests and options."""

    def __init__(self, *, validate_capability=True, legacy_budget=False):
        super().__init__()
        self.validate_capability = validate_capability
        self.measured = []
        self.transported = []
        self.budget_options = []
        self.dispatch_options = []
        self.fail_on_count = None
        if legacy_budget:
            self.request_budget = self._legacy_budget

    async def _do_budget(self, request, *, request_options=None, **kwargs):
        merged = {**(request_options or {}), **{k: v for k, v in kwargs.items() if k != "context_estimate"}}
        if self.validate_capability and self.capability is not None:
            self.capability.validate(request, purpose="count", request_options=merged)
        self.counted = request
        self.measured.append(request)
        self.budget_options.append(copy.deepcopy(merged))
        self.observe("count", request)
        if self.fail_count or (self.fail_on_count is not None and len(self.measured) == self.fail_on_count):
            raise ValueError("offline count failed")
        return {"estimated_input_tokens": 100, "input_limit_tokens": 1000}

    async def request_budget(self, request, *, context_estimate=0, request_options=None):
        return await self._do_budget(request, request_options=request_options, context_estimate=context_estimate)

    async def _legacy_budget(self, request, *, context_estimate=0, **kwargs):
        return await self._do_budget(request, context_estimate=context_estimate, **kwargs)

    async def complete(self, request, **kwargs):
        if self.validate_capability and self.capability is not None:
            self.capability.validate(request, purpose="transport", request_options=kwargs)
        if request is not self.counted:
            raise ValueError("Count/send request object differs")
        self.transported.append(request)
        self.dispatch_options.append(copy.deepcopy(kwargs))
        self.observe("send", request)
        return "done"

    async def stream(self, request, **kwargs):
        if self.validate_capability and self.capability is not None:
            self.capability.validate(request, purpose="transport", request_options=kwargs)
        if request is not self.counted:
            raise ValueError("Streaming count/send request object differs")
        self.transported.append(request)
        self.dispatch_options.append(copy.deepcopy(kwargs))
        self.observe("stream", request)
        yield "done"


class _DetachedRevalidateDelivery(CoordinationDelivery):
    def __init__(self, previous, bridge, *, origin_scope, mode, state):
        super().__init__(previous, bridge, origin_scope=origin_scope)
        self.mode = mode
        self.state = state

    async def prepare(self, value, prov, *, commit=False):
        self.state.prepares += 1
        return await super().prepare(value, prov, commit=commit)

    async def revalidate(self, value):
        self.state.revalidations += 1
        if self.mode == "changed_once" and self.state.revalidations == 1:
            return value.model_copy(
                update={"messages": [*value.messages, Message(role="user", content="Stale memory dropped.")]}
            )
        if self.mode == "changed_repeatedly":
            return value.model_copy(
                update={
                    "messages": [
                        *value.messages,
                        Message(role="user", content=f"Changed #{self.state.revalidations}"),
                    ]
                }
            )
        if self.mode == "equal_detached":
            return value.model_copy(deep=True)
        return await super().revalidate(value)


def _install_scope_shift(delivery, scope):
    orig_check = delivery.check_execution_scope
    checks = {"count": 0}

    def shifting_check(expected):
        checks["count"] += 1
        # First check is in refit_request before _prepare; second is inside _prepare
        # AFTER replacement media has already been prepared and bound.
        if checks["count"] == 2:
            scope["stopRevision"] += 1
        return orig_check(expected)

    delivery.check_execution_scope = shifting_check


async def _build_media_refit_rig(
    tmp_path,
    *,
    projection="host_media",
    mode="changed_once",
    legacy_budget=False,
    mutate_scope_on_second_prepare=False,
):
    provider = _ValidatingProvider(
        validate_capability=(projection == "host_media"),
        legacy_budget=legacy_budget,
    )
    current = await root(tmp_path, provider=provider)
    if projection == "host_media":
        req, raw_bytes = await _stage_tool_image(current, tmp_path)
    else:
        current.coordinator.get_capability(media.NAMESPACE).enabled = False
        req, raw_bytes = _warning_request(), None

    state = SimpleNamespace(revalidations=0, refits=0, prepares=0)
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
    if mutate_scope_on_second_prepare:
        _install_scope_shift(delivery, scope)

    selected = SelectedProvider(
        provider,
        {"model": provider.default_model, "effort": "high", "max_output_tokens": 321},
        lambda _: surface,
    )

    async def refit(value, error, options, *, streaming):
        state.refits += 1
        return (
            await selected.refit_request(
                value, error=error, context_estimate=20, request_options=options
            )
            is not None
        )

    loop_provider = RefitProvider(selected, refit)
    return SimpleNamespace(
        current=current,
        provider=provider,
        delivery=delivery,
        surface=surface,
        selected=selected,
        loop_provider=loop_provider,
        request=req,
        raw_bytes=raw_bytes,
        state=state,
        scope=scope,
    )


def _assert_media_scope_clean(rig):
    assert not rig.surface._media
    # Entering hook_configuration proves no active request_scope leaked on the bridge.
    if rig.current.coordinator.get_capability(media.NAMESPACE).enabled:
        with media.hook_configuration(rig.current.coordinator):
            pass


async def _dispatch(provider, value, *, stream):
    if stream:
        return [item async for item in provider.stream(value, temperature=0.3)]
    return await provider.complete(value, temperature=0.3)


@pytest.mark.parametrize("projection", ["host_media", "warning"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("legacy_budget", [False, True])
async def test_media_revalidation_change_refits_once_and_delivers_replacement_candidate(
    tmp_path, projection, stream, legacy_budget
):
    rig = await _build_media_refit_rig(
        tmp_path, projection=projection, mode="changed_once", legacy_budget=legacy_budget
    )
    try:
        before = rig.request.model_copy(deep=True)
        options = {"temperature": 0.3}
        await rig.selected.request_budget(
            rig.request,
            context_estimate=20,
            **(options if legacy_budget else {"request_options": options}),
        )
        result = await _dispatch(rig.loop_provider, rig.request, stream=stream)
        assert result == (["done"] if stream else "done")
        assert rig.state.refits == 1
        assert len(rig.provider.measured) == 2
        assert len(rig.provider.transported) == 1
        assert rig.provider.transported[0] is rig.provider.measured[1]
        assert rig.provider.transported[0] is not rig.provider.measured[0]
        assert rig.provider.budget_options == rig.provider.dispatch_options * 2
        if projection == "host_media":
            send_obs = [row for row in rig.provider.observations if row[0] in {"send", "stream"}]
            assert len(send_obs) == 1
            assert any(img[3] == rig.raw_bytes for img in send_obs[0][2])
        assert rig.request == before
        assert not rig.selected._selected_requests and not rig.selected._refused_requests
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


@pytest.mark.parametrize("stream", [False, True])
async def test_media_equal_detached_revalidation_preserves_candidate_without_refit(tmp_path, stream):
    rig = await _build_media_refit_rig(tmp_path, projection="host_media", mode="equal_detached")
    try:
        await rig.selected.request_budget(
            rig.request, context_estimate=20, request_options={"temperature": 0.3}
        )
        result = await _dispatch(rig.loop_provider, rig.request, stream=stream)
        assert result == (["done"] if stream else "done")
        assert rig.state.refits == 0
        assert len(rig.provider.measured) == 1
        assert len(rig.provider.transported) == 1
        assert rig.provider.transported[0] is rig.provider.measured[0]
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


@pytest.mark.parametrize("projection", ["host_media", "warning"])
@pytest.mark.parametrize("stream", [False, True])
async def test_media_repeated_revalidation_change_fails_closed_after_one_refit(
    tmp_path, projection, stream
):
    rig = await _build_media_refit_rig(tmp_path, projection=projection, mode="changed_repeatedly")
    try:
        await rig.selected.request_budget(
            rig.request, context_estimate=20, request_options={"temperature": 0.3}
        )
        with pytest.raises(RequestFitChanged) as exc_info:
            await _dispatch(rig.loop_provider, rig.request, stream=stream)
        assert exc_info.value.reason == "content_changed"
        assert exc_info.value.local_refusal is True
        assert rig.state.refits == 1
        assert len(rig.provider.measured) == 2
        assert not rig.provider.transported
        assert not rig.selected._selected_requests and not rig.selected._refused_requests
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


@pytest.mark.parametrize("projection", ["host_media", "warning"])
async def test_media_refit_scope_change_releases_media_and_discards_provisional_work(
    tmp_path, projection
):
    rig = await _build_media_refit_rig(
        tmp_path,
        projection=projection,
        mode="changed_once",
        mutate_scope_on_second_prepare=True,
    )
    try:
        options = {"temperature": 0.3}
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        with pytest.raises(RequestFitChanged) as refused:
            await rig.surface.complete(rig.request, **options)
        assert refused.value.reason == "content_changed"
        row = next(item for item in rig.surface.refused if item[0] is rig.request)
        assert row[3] is None and row[4] is None
        with pytest.raises(RequestFitChanged) as exc_info:
            await rig.surface.refit_request(
                rig.request, error=refused.value, context_estimate=20, request_options=options
            )
        assert exc_info.value.reason == "native_scope_changed"
        assert exc_info.value.local_refusal is True
        assert len(rig.provider.measured) == 1
        assert not rig.provider.transported
        assert not rig.surface.prepared
        assert not rig.delivery.requests
        registry = rig.current.coordinator.get_capability("web.media.request_only")
        assert not registry.requests
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


@pytest.mark.parametrize("projection", ["host_media", "warning"])
async def test_media_refit_budget_failure_releases_media_and_prepared_entry(
    tmp_path, projection
):
    rig = await _build_media_refit_rig(tmp_path, projection=projection, mode="changed_once")
    try:
        rig.provider.fail_on_count = 2
        options = {"temperature": 0.3}
        await rig.surface.request_budget(rig.request, context_estimate=20, request_options=options)
        with pytest.raises(RequestFitChanged) as refused:
            await rig.surface.complete(rig.request, **options)
        assert refused.value.reason == "content_changed"
        with pytest.raises(ValueError, match="offline count failed"):
            await rig.surface.refit_request(
                rig.request, error=refused.value, context_estimate=20, request_options=options
            )
        assert len(rig.provider.measured) == 2
        assert not rig.provider.transported
        assert not rig.surface.prepared
        assert not rig.delivery.requests
        registry = rig.current.coordinator.get_capability("web.media.request_only")
        assert not registry.requests
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


async def test_abandoned_media_refit_releases_replacement_projection_and_registry(tmp_path):
    rig = await _build_media_refit_rig(tmp_path, projection="host_media", mode="changed_once")
    try:
        options = {"temperature": 0.3}
        await rig.selected.request_budget(rig.request, context_estimate=20, request_options=options)
        with pytest.raises(RequestFitChanged) as refused:
            await rig.selected.complete(rig.request, **options)
        decision = await rig.selected.refit_request(
            rig.request, error=refused.value, context_estimate=20, request_options=options
        )
        assert decision is not None
        assert len(rig.surface._media) == 1
        assert rig.selected.release_media_request(rig.request, request_options=options) is True
        registry = rig.current.coordinator.get_capability("web.media.request_only")
        assert not registry.requests
        assert not rig.selected._selected_requests
        _assert_media_scope_clean(rig)
    finally:
        await rig.current.session.cleanup()


async def test_media_revalidation_change_without_work_binding_fails_closed(tmp_path):
    provider = _ValidatingProvider(validate_capability=True)
    current = await root(tmp_path, provider=provider)
    try:
        req, _ = await _stage_tool_image(current, tmp_path)

        class DetachedMediaOnlyDelivery(MediaOnlyDelivery):
            async def revalidate(self, value):
                return value.model_copy(
                    update={"messages": [*value.messages, Message(role="user", content="Changed without work.")]}
                )

        surface = SurfaceProvider(provider, DetachedMediaOnlyDelivery(), coordinator=current.coordinator)
        await surface.request_budget(req, request_options={"temperature": 0.3})
        with pytest.raises(RequestFitChanged) as exc_info:
            await surface.complete(req, temperature=0.3)
        assert exc_info.value.reason == "content_changed"
        assert exc_info.value.local_refusal is True
        assert await surface.refit_request(req, error=exc_info.value) is None
        assert not surface._media
        with media.hook_configuration(current.coordinator):
            pass
    finally:
        await current.session.cleanup()


async def test_prepare_media_invalid_receipt_logs_bounded_reason_once(tmp_path, caplog):
    provider = _ValidatingProvider(validate_capability=False)
    current = await root(tmp_path, provider=provider)
    try:
        req = _warning_request()
        # Mutate mounted tools outside hook_configuration to invalidate the sealed receipt.
        current.coordinator.get("tools")["rogue"] = SimpleNamespace(name="rogue")
        with caplog.at_level(logging.WARNING, logger="amplifier_web.host.media"):
            first = await media.prepare_media(current.coordinator, provider, req)
            second = await media.prepare_media(current.coordinator, provider, req)
        first.release()
        second.release()
        assert current.coordinator.get_capability(media.NAMESPACE).enabled is False
        records = [r.getMessage() for r in caplog.records if "Session media disabled during preparation" in r.getMessage()]
        assert records == ["Session media disabled during preparation: media-graph-invalidated"]
    finally:
        await current.session.cleanup()


async def test_prepare_media_invalid_receipt_bounds_unexpected_explicit_reason(tmp_path, caplog):
    provider = _ValidatingProvider(validate_capability=False)
    current = await root(tmp_path, provider=provider)
    try:
        req = _warning_request()
        current.coordinator.register_capability("web.media.unavailable_reason", "unexpected/secret/path")
        current.coordinator.get("tools")["rogue"] = SimpleNamespace(name="rogue")
        with caplog.at_level(logging.WARNING, logger="amplifier_web.host.media"):
            view = await media.prepare_media(current.coordinator, provider, req)
        view.release()
        records = [r.getMessage() for r in caplog.records if "Session media disabled during preparation" in r.getMessage()]
        assert records == ["Session media disabled during preparation: media-receipt-invalid"]
        assert all("secret" not in msg for msg in records)
    finally:
        await current.session.cleanup()
