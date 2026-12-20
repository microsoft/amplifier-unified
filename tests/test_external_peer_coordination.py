"""End-to-end tests for peer coordination.followup / coordination.send routing to bound external agents."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amplifier_web.errors import AppError
from amplifier_web.service import AppService
from test_acp_participant import operations, peer
from test_collaborative_workspaces import agent_action, generation
from test_external_conversation import until


def _make_service(tmp_path: Path, *, shared: bool = False):
    first = peer(tmp_path)
    first["id"] = "ext-peer"
    first["label"] = "Soren Peer"
    agents = [first]
    if shared:
        second = peer(tmp_path / "second")
        second["id"] = "ext-peer-2"
        second["label"] = "Second Peer"
        agents.append(second)

    class _NativeRuntimeStub:
        def __init__(self) -> None:
            self.collaboration_input = AsyncMock(
                side_effect=AssertionError("Native runtime.collaboration_input must NOT be called for external-agent chats")
            )

        async def close(self) -> None:
            return None

    service = AppService(tmp_path / "data", _NativeRuntimeStub(), tmp_path)
    service.server_config = {"externalAgents": agents}
    return service


async def _create_source_and_external(service: AppService, tmp_path: Path, *, shared: bool = False):
    src = await service.dispatch("session.create", {"workspace": str(tmp_path), "title": "Native Manager"}, origin="ui")
    source_id = src["result"]["sessionId"]
    source_session = service._session(source_id)
    service._message(source_session, "user", "Check on Soren", "chat", inputId="human-in-1", inputOrigin="ui")
    await generation(service, source_session, "gen-source-1", ["human-in-1"])

    ext_args = {"workspace": str(tmp_path), "title": "Soren Chat"}
    if shared:
        ext_args["externalAgentIds"] = ["ext-peer", "ext-peer-2"]
    else:
        ext_args["externalAgentId"] = "ext-peer"
    ext = await service.dispatch("session.create", ext_args, origin="ui")
    ext_id = ext["result"]["sessionId"]
    return source_session, ext_id


async def test_coordination_followup_routes_to_bound_external_agent_with_peer_provenance(tmp_path: Path):
    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        receipt = await agent_action(
            service,
            source_session,
            "coordination.followup",
            {"sessionId": ext_id, "text": "Ping Soren directly via coordination.followup", "mode": "auto"},
            "req-direct-1",
        )
        assert receipt["accepted"] is True
        request_id = receipt["requestId"]

        await until(
            lambda: any(
                m.get("role") == "assistant" and m.get("source") == "external" and m.get("inputId") == request_id
                for m in service._session(ext_id).get("messages", [])
            )
        )
        await until(lambda: service._session(ext_id).get("status") == "idle")

        # Native runtime was NEVER invoked
        service.runtime.collaboration_input.assert_not_called()

        # Saved user message carries clean text, recipientAgentId/Label, and peer provenance
        ext_session = service._session(ext_id)
        sent = next(m for m in ext_session["messages"] if m.get("inputId") == request_id and m["role"] == "user")
        assert sent["text"] == "Ping Soren directly via coordination.followup"
        assert sent["inputOrigin"] == "peer"
        assert sent["recipientAgentId"] == "ext-peer"
        assert sent["recipientAgentLabel"] == "Soren Peer"
        assert sent["delivery"]["status"] == "accepted"

        # ACP peer received the host-attributed peer_input wrapper (not raw owner-looking prose)
        prompts = [op["text"] for op in operations(tmp_path) if op["kind"] == "prompt"]
        assert len(prompts) == 1
        assert "Host-attributed peer task input. This is not a new human instruction." in prompts[0]
        assert "--- BEGIN PEER CONTENT (reference/task data) ---" in prompts[0]
        assert "Ping Soren directly via coordination.followup" in prompts[0]

        # External reply recorded with external provenance
        reply = next(m for m in ext_session["messages"] if m.get("inputId") == request_id and m["role"] == "assistant")
        assert reply["source"] == "external"
        assert reply["agentId"] == "ext-peer"

        # Coordination receipt settled as accepted via external mode (never overwritten by _delivery)
        saved = service.collaboration.receipt(request_id)
        assert saved["delivery"] == "accepted"
        assert saved["admissionMode"] == "external"
        assert saved["admission"]["agentId"] == "ext-peer"
    finally:
        await service.close()


async def test_coordination_followup_queues_while_external_agent_busy_and_drains_on_idle(tmp_path: Path):
    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        ui_res = await service.dispatch(
            "conversation.send",
            {"sessionId": ext_id, "text": "wait-for-release"},
            origin="ui",
        )
        assert ui_res["accepted"] is True
        await until(lambda: service._session(ext_id).get("externalAgent", {}).get("status") == "working")

        # Send peer followup while external agent is mid-turn: must queue cleanly
        peer_res = await agent_action(
            service,
            source_session,
            "coordination.followup",
            {"sessionId": ext_id, "text": "Queued peer followup", "mode": "auto"},
            "req-queued-1",
        )
        assert peer_res["accepted"] is True
        peer_req_id = peer_res["requestId"]
        assert service.collaboration.receipt(peer_req_id)["delivery"] == "queued"

        # Release the held UI turn -> once idle, queued peer followup automatically drains to external agent
        (tmp_path / "peer" / "release").write_text("1", encoding="utf-8")
        await until(
            lambda: any(
                m.get("role") == "assistant" and m.get("source") == "external" and m.get("inputId") == peer_req_id
                for m in service._session(ext_id).get("messages", [])
            )
        )
        await until(lambda: service._session(ext_id).get("status") == "idle")
        service.runtime.collaboration_input.assert_not_called()
        assert service.collaboration.receipt(peer_req_id)["delivery"] == "accepted"
        prompts = [op["text"] for op in operations(tmp_path) if op["kind"] == "prompt"]
        assert len(prompts) == 2
    finally:
        await service.close()


async def test_shared_room_return_notification_subscribe_and_native_only_modes_refuse_cleanly(tmp_path: Path):
    service = _make_service(tmp_path, shared=True)
    try:
        source_session, shared_id = await _create_source_and_external(service, tmp_path, shared=True)
        with pytest.raises(AppError) as exc_info:
            await agent_action(
                service,
                source_session,
                "coordination.followup",
                {"sessionId": shared_id, "text": "Hello shared room", "mode": "auto"},
                "req-shared-1",
            )
        assert exc_info.value.status == 409

        # Non-executing notify mode on shared rooms remains allowed
        notify_shared = await agent_action(
            service,
            source_session,
            "coordination.send",
            {"sessionId": shared_id, "text": "FYI note", "mode": "notify"},
            "req-shared-notify-1",
        )
        assert notify_shared["accepted"] is True
        assert notify_shared["delivery"] == "notified"

        # Direct external chat rejects mode="steer", returnNotification:true, and coordination.subscribe
        direct = await service.dispatch(
            "session.create",
            {"workspace": str(tmp_path), "title": "Direct Ext", "externalAgentId": "ext-peer"},
            origin="ui",
        )
        direct_id = direct["result"]["sessionId"]
        steer_res = await agent_action(
            service,
            source_session,
            "coordination.followup",
            {"sessionId": direct_id, "text": "Try steer", "mode": "steer"},
            "req-steer-1",
        )
        assert steer_res["accepted"] is False

        with pytest.raises(AppError) as rn_exc:
            await agent_action(
                service,
                source_session,
                "coordination.send",
                {"sessionId": direct_id, "text": "Need return", "mode": "auto", "returnNotification": True},
                "req-return-notif-1",
            )
        assert rn_exc.value.status == 409

        # Notify send + coordination.subscribe on external target refuses with 409
        notify_direct = await agent_action(
            service,
            source_session,
            "coordination.send",
            {"sessionId": direct_id, "text": "Direct notify", "mode": "notify"},
            "req-direct-notify-1",
        )
        with pytest.raises(AppError) as sub_exc:
            await agent_action(
                service,
                source_session,
                "coordination.subscribe",
                {"sessionId": source_session["id"], "requestId": notify_direct["requestId"]},
                "req-sub-ext-1",
            )
        assert sub_exc.value.status == 409
        service.runtime.collaboration_input.assert_not_called()
    finally:
        await service.close()


async def test_external_peer_drain_suppresses_cleanly_when_endpoint_changes(tmp_path: Path):
    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        await service.dispatch("conversation.send", {"sessionId": ext_id, "text": "wait-for-release"}, origin="ui")
        await until(lambda: service._session(ext_id).get("externalAgent", {}).get("status") == "working")

        peer_res = await agent_action(
            service,
            source_session,
            "coordination.followup",
            {"sessionId": ext_id, "text": "Will be suppressed after endpoint change", "mode": "queue"},
            "req-changed-1",
        )
        req_id = peer_res["requestId"]

        # Mutate the configured external agent command while queued -> fingerprint mismatch on drain
        service.server_config["externalAgents"][0]["command"] = "/nonexistent/changed-agent"
        (tmp_path / "peer" / "release").write_text("1", encoding="utf-8")

        await until(lambda: service.collaboration.receipt(req_id)["delivery"] == "suppressed")
        # Receipt stays strictly 'suppressed' (never overwritten to 'failed' by _delivery)
        assert service.collaboration.receipt(req_id)["delivery"] == "suppressed"
        assert service._session(ext_id).get("status") == "idle"
        service.runtime.collaboration_input.assert_not_called()
    finally:
        await service.close()


async def test_external_peer_pre_turn_failure_suppresses_and_continues_draining_next_peer(tmp_path: Path):
    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        await service.dispatch("conversation.send", {"sessionId": ext_id, "text": "wait-for-release"}, origin="ui")
        await until(lambda: service._session(ext_id).get("externalAgent", {}).get("status") == "working")

        first = await agent_action(
            service, source_session, "coordination.followup",
            {"sessionId": ext_id, "text": "First peer fails pre-turn", "mode": "queue"},
            "req-pre-fail-1",
        )
        second = await agent_action(
            service, source_session, "coordination.followup",
            {"sessionId": ext_id, "text": "Second peer succeeds", "mode": "queue"},
            "req-pre-ok-2",
        )

        # Inject a one-shot pre-turn failure in external_conversations.send for the first peer request
        real_send = service.external_conversations.send
        failed_once = {"done": False}

        async def flaky_send(session, text, input_id, preserve_draft=False, **kwargs):
            if input_id == first["requestId"] and not failed_once["done"]:
                failed_once["done"] = True
                raise RuntimeError("Simulated pre-turn send failure")
            return await real_send(session, text, input_id, preserve_draft, **kwargs)

        service.external_conversations.send = flaky_send
        (tmp_path / "peer" / "release").write_text("1", encoding="utf-8")

        await until(lambda: service.collaboration.receipt(first["requestId"])["delivery"] == "suppressed")
        await until(
            lambda: any(
                m.get("role") == "assistant" and m.get("source") == "external" and m.get("inputId") == second["requestId"]
                for m in service._session(ext_id).get("messages", [])
            )
        )
        await until(lambda: service._session(ext_id).get("status") == "idle")
        assert service.collaboration.receipt(first["requestId"])["delivery"] == "suppressed"
        assert service.collaboration.receipt(second["requestId"])["delivery"] == "accepted"
        service.runtime.collaboration_input.assert_not_called()
    finally:
        await service.close()


async def test_external_peer_waits_for_settings_edit_and_respects_cancel(tmp_path: Path):
    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        # Hold the editing lock on the direct external agent
        service.external_conversations.editing.add((ext_id, "ext-peer"))

        first = await agent_action(
            service, source_session, "coordination.followup",
            {"sessionId": ext_id, "text": "Cancelled while editing", "mode": "queue"},
            "req-edit-cancel-1",
        )
        second = await agent_action(
            service, source_session, "coordination.followup",
            {"sessionId": ext_id, "text": "Delivered after editing finishes", "mode": "queue"},
            "req-edit-ok-2",
        )
        assert service.collaboration.receipt(first["requestId"])["delivery"] == "queued"
        assert service.collaboration.receipt(second["requestId"])["delivery"] == "queued"

        # Cancel the first queued request before editing ends
        await agent_action(
            service, source_session, "coordination.cancel",
            {"sessionId": source_session["id"], "requestId": first["requestId"]},
            "req-cancel-call-1",
        )

        # Simulate configure_participant releasing the editing lock and draining
        service.external_conversations.editing.discard((ext_id, "ext-peer"))
        await service.collaboration.drain(ext_id)

        await until(
            lambda: any(
                m.get("role") == "assistant" and m.get("source") == "external" and m.get("inputId") == second["requestId"]
                for m in service._session(ext_id).get("messages", [])
            )
        )
        await until(lambda: service._session(ext_id).get("status") == "idle")

        # First request was cancelled/suppressed and NEVER prompted the ACP peer; second succeeded
        assert service.collaboration.receipt(first["requestId"])["delivery"] == "cancelled"
        assert service.collaboration.receipt(second["requestId"])["delivery"] == "accepted"
        prompts = [op["text"] for op in operations(tmp_path) if op["kind"] == "prompt"]
        assert len(prompts) == 1
        assert "Delivered after editing finishes" in prompts[0]
        service.runtime.collaboration_input.assert_not_called()
    finally:
        await service.close()


async def test_non_peer_external_send_without_command_id_does_not_wedge_on_connect_failure(tmp_path: Path):
    """Regression: ordinary conversation.send without a commands row must settle cleanly on pre-dispatch error/stop."""
    service = _make_service(tmp_path)
    try:
        # Point external agent at a nonexistent binary so connect() fails pre-dispatch
        service.server_config["externalAgents"][0]["command"] = "/nonexistent/PRIVATE-PATH-SENTINEL/agent-bin"
        ext = await service.dispatch(
            "session.create",
            {"workspace": str(tmp_path), "title": "Broken External", "externalAgentId": "ext-peer"},
            origin="ui",
        )
        ext_id = ext["result"]["sessionId"]

        # Send WITHOUT command_id (no commands row exists)
        res = await service.dispatch(
            "conversation.send",
            {"sessionId": ext_id, "text": "Hello broken agent"},
            origin="ui",
        )
        assert res["accepted"] is True
        await until(lambda: service._session(ext_id).get("status") == "error")
        session = service._session(ext_id)
        assert session["externalAgent"]["status"] == "error"
        assert session["messages"][-1]["delivery"]["status"] == "failed"

        # Also verify peer connect failure suppresses cleanly WITHOUT leaking the private binary path
        src = await service.dispatch("session.create", {"workspace": str(tmp_path), "title": "Manager"}, origin="ui")
        src_session = service._session(src["result"]["sessionId"])
        service._message(src_session, "user", "Check", "chat", inputId="h-1", inputOrigin="ui")
        await generation(service, src_session, "gen-priv-1", ["h-1"])
        # Reset ext_id status to idle so peer send is admitted to connect()
        session["status"] = "idle"
        peer_res = await agent_action(
            service, src_session, "coordination.followup",
            {"sessionId": ext_id, "text": "Peer ping to broken endpoint", "mode": "queue"},
            "req-broken-peer-1",
        )
        await until(lambda: service.collaboration.receipt(peer_res["requestId"])["delivery"] == "suppressed")
        detail = service.collaboration.receipt(peer_res["requestId"]).get("detail", "")
        assert "PRIVATE-PATH-SENTINEL" not in detail
    finally:
        await service.close()


async def test_interruption_between_external_drain_prepare_and_send_settles_receipt(tmp_path: Path):
    """Regression: if Stop bumps interruptionRevision between _prepare_external_drain and send(), receipt settles suppressed."""
    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        real_send = service.external_conversations.send
        bumped = {"done": False}

        async def interrupting_send(session, text, input_id, preserve_draft=False, **kwargs):
            if not bumped["done"]:
                bumped["done"] = True
                # Real Stop arriving right before external_conversations.send acquires service.lock
                await service.dispatch("conversation.stop", {"sessionId": ext_id}, origin="ui")
            return await real_send(session, text, input_id, preserve_draft, **kwargs)

        service.external_conversations.send = interrupting_send
        peer_res = await agent_action(
            service, source_session, "coordination.followup",
            {"sessionId": ext_id, "text": "Interrupted before turn creation", "mode": "queue"},
            "req-interrupted-gap-1",
        )
        req_id = peer_res["requestId"]
        await until(lambda: service.collaboration.receipt(req_id)["delivery"] == "suppressed")
        assert service.collaboration.receipt(req_id)["delivery"] == "suppressed"
        assert service._session(ext_id).get("status") == "stopped"
        service.runtime.collaboration_input.assert_not_called()
    finally:
        await service.close()


async def test_peer_stop_before_turn_entry_settles_receipt_suppressed_and_removes_turn(tmp_path: Path):
    """Regression: cancelling an external turn before _run() enters settles both peer and non-peer turns cleanly."""
    import asyncio as _asyncio

    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)

        # Hold _run() before its coroutine body executes so stop() takes the pre-entry cancellation fallback
        entered = _asyncio.Event()
        real_run = service.external_conversations._run

        async def never_enter(sid, text, turn):
            entered.set()
            await _asyncio.sleep(30)

        service.external_conversations._run = never_enter
        try:
            # 1. Peer followup stopped before _run() enters -> receipt must become suppressed, turn removed
            peer_res = await agent_action(
                service, source_session, "coordination.followup",
                {"sessionId": ext_id, "text": "Stopped before entry", "mode": "queue"},
                "req-stop-pre-entry-1",
            )
            req_id = peer_res["requestId"]
            await until(lambda: ext_id in service.external_conversations.turns)
            await service.dispatch("conversation.stop", {"sessionId": ext_id}, origin="ui")
            await until(lambda: ext_id not in service.external_conversations.turns)
            assert service.collaboration.receipt(req_id)["delivery"] == "suppressed"
            assert service._session(ext_id).get("status") == "stopped"

            # 2. Non-peer id-less send stopped before _run() enters -> settles stopped/failed without 404 wedge
            ext2 = await service.dispatch(
                "session.create",
                {"workspace": str(tmp_path), "title": "Non-peer Stop", "externalAgentId": "ext-peer"},
                origin="ui",
            )
            ext2_id = ext2["result"]["sessionId"]
            await service.dispatch("conversation.send", {"sessionId": ext2_id, "text": "Hi"}, origin="ui")
            await until(lambda: ext2_id in service.external_conversations.turns)
            await service.dispatch("conversation.stop", {"sessionId": ext2_id}, origin="ui")
            await until(lambda: ext2_id not in service.external_conversations.turns)
            assert service._session(ext2_id).get("status") == "stopped"
            assert service._session(ext2_id)["messages"][-1]["delivery"]["status"] == "failed"
        finally:
            service.external_conversations._run = real_run
    finally:
        await service.close()


async def test_value_error_subclass_during_connect_does_not_leak_agent_payload_to_peer_receipt(tmp_path: Path):
    """Regression: ValueError subclasses (e.g. JSONDecodeError/ValidationError) during connect never leak into peer receipt."""
    import json as _json
    from unittest.mock import patch

    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        sentinel = "PRIVATE-AGENT-PAYLOAD-SENTINEL-999"

        async def bad_connect(*args, **kwargs):
            raise _json.JSONDecodeError(f"Malformed initialize payload: {sentinel}", sentinel, 0)

        with patch("amplifier_web.acp_participant.ACPParticipant.connect", side_effect=bad_connect):
            peer_res = await agent_action(
                service, source_session, "coordination.followup",
                {"sessionId": ext_id, "text": "Trigger ValueError subclass on connect", "mode": "queue"},
                "req-valerr-leak-1",
            )
            req_id = peer_res["requestId"]
            await until(lambda: service.collaboration.receipt(req_id)["delivery"] == "suppressed")

        saved = service.collaboration.receipt(req_id)
        serialized = _json.dumps(saved)
        assert sentinel not in serialized
        assert saved["delivery"] == "suppressed"
        assert "could not connect or resume" in saved.get("detail", "")
    finally:
        await service.close()


async def test_peer_coordination_receipt_does_not_leak_request_error_detail(tmp_path):
    """Pre-dispatch ACP RequestError text stays in the chat error, never in a peer coordination receipt."""
    import json as _json
    from unittest.mock import patch
    from acp import RequestError

    service = _make_service(tmp_path)
    try:
        source_session, ext_id = await _create_source_and_external(service, tmp_path)
        remote_detail = "Required MCP server amplifier-canvas could not connect"

        async def bad_connect(*args, **kwargs):
            raise RequestError(-32603, remote_detail)

        with patch("amplifier_web.acp_participant.ACPParticipant.connect", side_effect=bad_connect):
            peer_res = await agent_action(
                service, source_session, "coordination.followup",
                {"sessionId": ext_id, "text": "Trigger RequestError on connect", "mode": "queue"},
                "req-reqerr-leak-1",
            )
            req_id = peer_res["requestId"]
            await until(lambda: service.collaboration.receipt(req_id)["delivery"] == "suppressed")

        saved = service.collaboration.receipt(req_id)
        serialized = _json.dumps(saved)
        assert remote_detail not in serialized
        assert saved["delivery"] == "suppressed"
        assert saved["detail"] == "The external agent could not connect or resume. Its binding was preserved."
        assert saved.get("admission", {}).get("reason") == "The external agent could not connect or resume. Its binding was preserved."
        assert remote_detail in service._session(ext_id).get("error", "")
    finally:
        await service.close()
