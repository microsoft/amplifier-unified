"""Strict ordinary Work counting with real composition/loop and offline SDK wire.

Not installed-host or Google acceptance. Both SDK and count HTTP requests use a
refusing mock transport; no count_view, budget decision, or context policy is
substituted. The parent separately owns real fresh-chat acceptance.
"""
import asyncio
import copy
import functools
import json
import os
import socket
import traceback
from pathlib import Path
from contextvars import ContextVar
from contextlib import asynccontextmanager

import httpx
import pytest

from amplifier_module_loop_live.runtime import Input
from amplifier_core import HookResult
from fixtures.ordinary_work_image_fixture import work_root

pytestmark = pytest.mark.skipif(
    os.environ.get("AMPLIFIER_TEST_NEON_WORK") != "1",
    reason="requires exact selected Gemini and immutable full Work sources",
)
NEON = "gemini-4-neon"
WINDOW = 1_048_576


class Wire:
    def __init__(self, monkeypatch, *, streaming=False, failure=None):
        from google import genai
        from google.genai import types

        self.counted, self.sent, self.budgets, self.dispatched = [], [], [], []
        self.streaming, self.failure, self.provider = streaming, failure, None
        self.violations = []
        self.budget_events = []
        self.catalog_requests = []
        self.budget_active = ContextVar("neon_budget_active", default=False)
        self.surface_fits, self.surface_commits = [], []
        self.failures = []
        from amplifier_module_loop_live import orchestrator
        original_failure = orchestrator.turn_failure
        def observe_failure(error, *args, **kwargs):
            self.failures.append({
                "type": type(error).__name__, "message": str(error)[:1200],
                "frames": [{"file": Path(frame.filename).name, "line": frame.lineno,
                            "function": frame.name} for frame in traceback.extract_tb(error.__traceback__)[-12:]],
            })
            return original_failure(error, *args, **kwargs)
        monkeypatch.setattr(orchestrator, "turn_failure", observe_failure)
        def forbidden(*args, **kwargs):
            raise AssertionError("Offline Work check attempted a real network connection")
        for name in ("connect", "connect_ex"):
            monkeypatch.setattr(socket.socket, name, forbidden)
        monkeypatch.setattr(socket, "create_connection", forbidden)
        monkeypatch.setattr(socket, "getaddrinfo", forbidden)
        for name in ("GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE"):
            monkeypatch.delenv(name, raising=False)
        self.client = genai.Client(api_key="offline-fixture", http_options=types.HttpOptions(
            async_client_args={"transport": httpx.MockTransport(self.receive)}))
        # The real SDK is already constructed with its mock transport. Any later
        # unexpected provider construction must not obtain an unguarded client.
        monkeypatch.setattr(genai, "Client", forbidden)
        original_client = httpx.AsyncClient
        def count_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(self.receive)
            return original_client(*args, **kwargs)
        monkeypatch.setattr(httpx, "AsyncClient", count_client)

    def receive(self, outgoing):
        if outgoing.method == "GET":
            assert outgoing.url.path == "/v1beta/models"
            self.catalog_requests.append({
                "url": str(outgoing.url), "duringBudget": self.budget_active.get(),
                "callers": [{"file": Path(frame.filename).name, "function": frame.name}
                            for frame in traceback.extract_stack(limit=30)
                            if "routing" in frame.filename or "provider_gemini" in frame.filename],
            })
            # Public SDK catalogue response, not an injected provider cache.
            # These are synthetic declared limits, never vendor observations.
            return httpx.Response(200, json={"models": [
                {"name": "models/" + model, "inputTokenLimit": WINDOW,
                 "outputTokenLimit": 65_536,
                 "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"]}
                for model in (NEON, "gemini-3.8-flash")
            ]})
        body = json.loads(outgoing.content)
        if outgoing.url.path.endswith(":countTokens"):
            self.counted.append({"url": str(outgoing.url), "body": body})
            if self.failure == "http-error":
                return httpx.Response(503, json={"error": {"message": "synthetic unavailable"}})
            return httpx.Response(200, json={"totalTokens": True if self.failure == "invalid-count" else 120})
        assert outgoing.url.path.endswith(":streamGenerateContent" if self.streaming else ":generateContent")
        self.sent.append({"url": str(outgoing.url), "body": body})
        expected = copy.deepcopy(self.counted[-1]["body"]["generateContentRequest"]) if self.counted else {}
        model = expected.pop("model", None)
        if model != "models/" + NEON or expected != body:
            self.violations.append("SDK send differs from final counted request")
        response = {"candidates": [{"content": {"role": "model", "parts": [{"text": "NEON-WORK-OK"}]},
                                     "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 4, "totalTokenCount": 124}}
        if self.streaming:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(response)}\n\n")
        return httpx.Response(200, json=response)

    def setup(self, provider):
        self.provider = provider
        provider._client = provider._count_route_client = self.client
        # Explicit synthetic canonical route witness, not evidence about Google.
        provider._client_uses_canonical_developer_route = self.failure != "route"
        provider.use_streaming = self.streaming

    def observe(self, monkeypatch):
        from amplifier_web.surface_delivery import SurfaceProvider
        original_prepare = SurfaceProvider._prepare
        @functools.wraps(original_prepare)
        async def surface_prepare(surface, request, *args, **kwargs):
            # Observe identity where SurfaceProvider owns the fitted request.
            # Its plaintext delivery layers may return equal detached copies to
            # the raw provider. Private media has a different identity contract.
            owner = surface.original
            seen = set()
            while owner is not self.provider and id(owner) not in seen:
                seen.add(id(owner))
                # Unified's request-recovery wrapper is intentionally between
                # SurfaceProvider and the actual transport provider.
                owner = vars(owner).get("original")
                if owner is None:
                    break
            ours = owner is self.provider
            before = request.model_dump_json() if ours else None
            if ours and kwargs.get("explicit_budget"):
                self.surface_fits.append((surface, request, before))
            if ours and kwargs.get("commit"):
                self.surface_commits.append(any(
                    owner is surface and counted is request and frozen == before
                    for owner, counted, frozen in self.surface_fits))
            return await original_prepare(surface, request, *args, **kwargs)
        monkeypatch.setattr(SurfaceProvider, "_prepare", surface_prepare)
        raw_budget, raw_complete = self.provider.request_budget, self.provider.complete
        @functools.wraps(raw_budget)
        async def budget(request, **kwargs):
            row = {"request": request, "before": request.model_dump_json(), "options": copy.deepcopy(kwargs)}
            self.budgets.append(row)
            token = self.budget_active.set(True)
            try:
                row["decision"] = await raw_budget(request, **kwargs)
            finally:
                self.budget_active.reset(token)
            assert request.model_dump_json() == row["before"], "Counting changed the frozen request"
            return row["decision"]
        @functools.wraps(raw_complete)
        async def complete(request, **kwargs):
            self.dispatched.append(request)
            def options(values):
                return {**(values.get("request_options") or {}),
                        **{k: v for k, v in values.items()
                           if k not in {"request_options", "context_estimate", "require_measurement"}}}
            matched = [row for row in self.budgets if row.get("decision") is not None
                       and row["before"] == request.model_dump_json()
                       and options(row["options"]) == options(kwargs)]
            assert matched and self.surface_commits and self.surface_commits[-1], (
                "Generation bypassed frozen wrapper identity or exact counted contents/options")
            return await raw_complete(request, **kwargs)
        monkeypatch.setattr(self.provider, "request_budget", budget)
        monkeypatch.setattr(self.provider, "complete", complete)

    async def close(self):
        if self.provider:
            self.provider._client = self.provider._count_route_client = None
        await self.client.aio.aclose()
        self.client.close()

    async def budget_event(self, event, data):
        self.budget_events.append(copy.deepcopy(data))
        return HookResult()


@asynccontextmanager
async def ordinary_turn(tmp_path, monkeypatch, *, default, streaming=False, output=None,
                        selected=NEON, failure=None):
    wire = Wire(monkeypatch, streaming=streaming, failure=failure)
    session = execution = finished = None
    try:
        # This finite source host receives the root choice before preparation;
        # the actual SelectedProvider/SurfaceProvider then own count and send.
        selection = {"model": selected}
        if output is not None:
            selection["max_output_tokens"] = output
        session, store, checkpoint, checks, host = await work_root(
            tmp_path, monkeypatch, None, provider_module="provider-gemini", model=default,
            provider_setup=wire.setup, prepared_host=True, worker_observers=True, live=True,
            selection=selection, budget_observer=wire.budget_event)
        c = session.coordinator
        context, runtime = c.get("context"), c.get_capability("live.runtime")
        assert context.config["foreground_continuation"] is True
        assert context.config["compaction_schedule"] == "after_turn"
        assert context.config["durable_checkpoints"] and context.config["archive_recovery"]
        assert context.requires_measured_foreground is True
        assert callable(c.get_capability("session.durable_checkpoint"))
        assert wire.provider.default_model == default
        wire.observe(monkeypatch)
        command = Input("user", "Reply exactly NEON-WORK-OK. Do not use tools.")
        execution = asyncio.create_task(session.execute(""))
        await runtime.submit(command)
        finished = await runtime.wait_for(lambda row: row["type"] in {
            "generation.finished", "generation.failed"} and command.id in row.get("input_ids", []), timeout=20)
        yield wire, finished, session, store, checkpoint, host, checks
    finally:
        try:
            if execution is not None:
                if not execution.done() and not (finished and finished["type"] == "generation.failed"):
                    await runtime.submit(Input("stop"))
                if finished and finished["type"] == "generation.failed":
                    # Core's published native bridge flattens the Python error
                    # to RuntimeError. Validate that exact terminal envelope,
                    # rather than losing the test assertion during teardown.
                    with pytest.raises(RuntimeError) as raised:
                        await asyncio.wait_for(execution, 10)
                    expected = finished["error_message"] + (
                        " Work was not automatically replayed; earlier effects were not rolled back.")
                    assert str(raised.value) in {
                        expected, "Execution failed: ManagerTurnError: " + expected}
                else:
                    await asyncio.wait_for(execution, 10)
        finally:
            try:
                if session is not None:
                    await session.cleanup()
            finally:
                evidence = os.environ.get("NEON_TEST_EVIDENCE")
                if evidence:
                    report = {
                        "terminal": finished, "failures": wire.failures,
                        "counted": wire.counted, "sent": wire.sent,
                        "decisions": [row.get("decision") for row in wire.budgets],
                        "budgetEvents": wire.budget_events, "catalogRequests": wire.catalog_requests,
                        "surfaceIdentityMatches": wire.surface_commits,
                        "violations": wire.violations,
                    }
                    (Path(evidence) / (tmp_path.name + ".json")).write_text(
                        json.dumps(report, default=str, indent=2) + "\n")
                await wire.close()


@pytest.mark.parametrize("default", ["gemini-3.8-flash", NEON])
async def test_baseline_neon_refuses_strict_work_before_generation(tmp_path, monkeypatch, default):
    """Only selected by the baseline subprocess, never a candidate skip/xfail."""
    async with ordinary_turn(tmp_path, monkeypatch, default=default) as (wire, result, *rest):
        assert result["type"] == "generation.failed", result
        assert result["error_category"] == "context_measurement", result
        assert result["error_stage"] == "context_preparation", result
        assert wire.budgets and all(row["decision"] is None for row in wire.budgets)
        assert not wire.counted and not wire.sent and not wire.dispatched


@pytest.mark.parametrize("default", ["gemini-3.8-flash", NEON])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("output", [None, 256])
async def test_neon_counts_full_strict_work_before_sdk_send(tmp_path, monkeypatch, default, streaming, output):
    async with ordinary_turn(tmp_path, monkeypatch, default=default, streaming=streaming,
                             output=output) as (wire, result, session, store, checkpoint, host, checks):
        assert result["type"] == "generation.finished", result
        assert result["text"] == "NEON-WORK-OK"
        assert host.sealed and not checks
        # Routing may prime this same API snapshot before the budget call.
        # Cold counting may discover it itself. Neither path may bypass the API
        # or fetch a second catalogue for dispatch.
        assert len(wire.catalog_requests) == 1, wire.catalog_requests
        assert wire.counted and len(wire.sent) == len(wire.dispatched) == 1
        assert wire.violations == []
        assert wire.surface_commits and all(wire.surface_commits)
        cap = output or 65_536
        for row in wire.budgets:
            decision = row["decision"]
            assert decision["measurement"] == {"kind": "provider_count",
                "source": "gemini.developer.countTokens", "input_tokens": 120}
            assert decision["input_limit_tokens"] == WINDOW - cap
            assert decision["max_output_tokens"] == cap
            # Raw provider arithmetic, separately joined to the consumer below.
            assert decision["input_limit_tokens"] + decision["max_output_tokens"] == WINDOW
        measured = [event for event in wire.budget_events if event.get("measurement_kind") == "provider_count"]
        assert measured, wire.budget_events
        assert all(event["input_limit_tokens"] == event["policy_budget"] == WINDOW - cap
                   and event["measured_after"] == 120 and event["result"] == "fits"
                   for event in measured), measured
        assert all("/models/" + NEON + ":" in row["url"] for row in [*wire.counted, *wire.sent])
        assert wire.sent[0]["body"]["generationConfig"]["maxOutputTokens"] == cap
        assert wire.sent[0]["body"].get("tools") and wire.sent[0]["body"].get("systemInstruction")
        rows = await checkpoint()
        loaded, _ = store.load(session.session_id)
        assert loaded == rows and any(row["role"] == "assistant" for row in rows)


@pytest.mark.parametrize("fault", ["unknown", "route", "invalid-count", "http-error", "whole-window"])
async def test_strict_work_keeps_unavailable_count_fail_closed(tmp_path, monkeypatch, fault):
    async with ordinary_turn(tmp_path, monkeypatch, default="gemini-3.8-flash",
            selected=NEON + "-unknown" if fault == "unknown" else NEON,
            output=WINDOW if fault == "whole-window" else None,
            failure=fault) as (wire, result, *rest):
        assert result["type"] == "generation.failed", result
        assert wire.budgets and all(row.get("decision") is None for row in wire.budgets)
        assert not wire.sent and not wire.dispatched
        assert bool(wire.counted) is (fault in {"invalid-count", "http-error"})
        assert len(wire.catalog_requests) == 1, wire.catalog_requests
