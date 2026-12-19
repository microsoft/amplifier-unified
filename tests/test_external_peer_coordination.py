"""End-to-end tests for peer coordination.followup / coordination.send routing to bound external agents."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amplifier_web.errors import AppError
from amplifier_web.service import AppService
from test_acp_participant import peer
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


async def test_coordination_followup_routes_to_bound_external_agent(tmp_path: Path):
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

        # Saved user message carries recipientAgentId/Label and peer provenance
        ext_session = service._session(ext_id)
        sent = next(m for m in ext_session["messages"] if m.get("inputId") == request_id and m["role"] == "user")
        assert sent["inputOrigin"] == "peer"
        assert sent["recipientAgentId"] == "ext-peer"
        assert sent["recipientAgentLabel"] == "Soren Peer"
        assert sent["delivery"]["status"] == "accepted"

        # External reply recorded with external provenance
        reply = next(m for m in ext_session["messages"] if m.get("inputId") == request_id and m["role"] == "assistant")
        assert reply["source"] == "external"
        assert reply["agentId"] == "ext-peer"
        assert "Ping Soren directly via coordination.followup" in reply["text"]

        # Coordination receipt settled as accepted via external mode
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

        # Send peer followup while Soren is mid-turn: must queue cleanly without invoking native runtime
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
    finally:
        await service.close()


async def test_shared_external_room_and_native_only_modes_refuse_cleanly(tmp_path: Path):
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
        service.runtime.collaboration_input.assert_not_called()

        # Direct external chat rejects mode="steer" cleanly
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
        assert service._session(ext_id).get("status") == "idle"
        service.runtime.collaboration_input.assert_not_called()
    finally:
        await service.close()
