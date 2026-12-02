"""A same-connection model switch preserves portable history on an ordinary reply."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from amplifier_core import ChatRequest, Message, ProviderInfo
from amplifier_web.context_continuity import ContextRecoveryError, digest
from amplifier_web.host.session import SelectedProvider
from amplifier_web.surface_delivery import SurfaceProvider
from test_context_continuity import bind_continuity_recovery_guards, mount


CONFIG = {"durable_checkpoints": True, "archive_recovery": True, "foreground_continuation": True,
          "compaction_schedule": "after_turn", "max_tokens": 6000, "summarize_trigger": .4}
ROWS = [row for i in range(12) for row in (
    {"role": "user", "content": f"Research note {i}"},
    {"role": "assistant", "content": "Archived research, 月. " * 500})] + [
    {"role": "user", "content": "What was decided?"}]
NOTE = "Résumé: orbit 月."


async def session(path, model, *, selected=True, connection="physical-a", authorize=True):
    coord, raw, host, save, _ = await mount(path, ROWS, context_config=CONFIG)
    raw.name = "fixture"
    raw.get_info = lambda: ProviderInfo(id="fixture", display_name="Fixture", defaults={"model": "a"})
    raw.complete.return_value = SimpleNamespace(content=[SimpleNamespace(type="text", text=NOTE)])
    route = SelectedProvider(raw, {"instance": "fixture", "model": model}) if selected else raw
    coord.loop.root_provider = route
    coord.register_capability("web.provider_catalog", {"connectionKeys": {"fixture": connection}})
    choice = {"instance": "fixture", "model": model}
    bind_continuity_recovery_guards(coord, host, {"selection": choice})
    coord.register_capability("web.context_transition.foreground", lambda: {
        "generationId": "g", "inputId": "fresh", "selectionRevision": "choice",
        "selection": choice, "connection": connection} if authorize else None)
    return SimpleNamespace(coord=coord, host=host, route=route, raw=raw, save=save,
                           prepare=lambda: coord.context.get_messages_for_request(provider=route))


@pytest.fixture
async def saved(tmp_path):
    # The generating provider was the configured default, with no prior UI selection.
    source = await session(tmp_path, "a", selected=False)
    await source.prepare()
    await source.save()
    record = json.loads(source.host.path.read_bytes())
    assert record["summary"]["text"] == NOTE and record["unifiedPortableOrigin"]
    assert source.raw.complete.await_count > 0
    return source.host.path


@pytest.mark.parametrize("outcome", ["success", "truncated", "error", "stop", "rotated", "source_changed",
                                    "projection_removed", "writer_failed"])
async def test_only_a_confirmed_actual_target_request_can_replace_saved_note(saved, outcome, monkeypatch):
    original = saved.read_bytes()
    target = await session(saved.parent, "b")
    rows = await target.prepare()
    note = next(row["content"] for row in rows if isinstance(row.get("content"), str) and NOTE in row["content"])
    assert target.raw.complete.await_count == 0 and saved.read_bytes() == original
    response = SimpleNamespace(finish_reason="stop", metadata={"provider_response_completed": outcome != "truncated"})
    changed_file = b'{"modified":"separately"}'
    async def reply(outgoing, **kwargs):
        assert outgoing.model == "b"
        assert any(row.content == note for row in outgoing.messages) == (outcome != "projection_removed")
        if outcome == "error":
            raise RuntimeError("provider failed")
        if outcome == "stop":
            target.coord.get_capability("live.runtime").stop_requested = True
        if outcome == "rotated":
            target.coord.get_capability("web.provider_catalog")["connectionKeys"]["fixture"] = "physical-b"
        if outcome == "source_changed":
            saved.write_bytes(changed_file)
        if outcome == "writer_failed":
            def fail(*args):
                raise OSError("disk full")
            monkeypatch.setattr("amplifier_web.context_continuity.write_private", fail)
        return response
    target.raw.complete.side_effect = reply

    async def project(request, provider):
        if outcome == "projection_removed":
            return request.model_copy(update={"messages": [row for row in request.messages if row.content != note]})
        return request
    surface = SurfaceProvider(target.raw, SimpleNamespace(prepare=project, commit=lambda request: None))
    target.route.execution_adapter = lambda raw: surface
    request = ChatRequest(messages=[Message(**row) for row in rows])
    if outcome == "error":
        with pytest.raises(RuntimeError, match="provider failed"):
            await target.route.complete(request)
    else:
        assert await target.route.complete(request) is response
    assert target.raw.complete.await_count == 1
    if outcome == "success":
        accepted = json.loads(saved.read_bytes())
        assert accepted["identity"]["model"] == "b" and accepted["summary"]["text"] == NOTE
        assert accepted["unifiedPortableOrigin"] != json.loads(original)["unifiedPortableOrigin"]
        for ordinary in (target, await session(saved.parent, "b")):
            calls = ordinary.raw.complete.await_count
            assert NOTE in str(await ordinary.prepare())
            assert ordinary.raw.complete.await_count == calls
    else:
        assert saved.read_bytes() == (changed_file if outcome == "source_changed" else original)
    assert await target.coord.context.get_messages() == ROWS


@pytest.mark.parametrize("reason", ["changed_account", "unbound_input", "corrupt", "opaque", "damaged_proof"])
async def test_old_or_unbound_sources_keep_existing_recovery(saved, reason):
    rec = json.loads(saved.read_bytes())
    if reason == "damaged_proof":
        rec["unifiedPortableOrigin"] = None
    if reason == "opaque":
        rec["summary"] = {"kind": "native", "throughMessage": rec["summary"]["throughMessage"],
                          "message": {"role": "user", "content": "opaque control"}}
    rec["sha256"] = digest({key: value for key, value in rec.items() if key != "sha256"})
    if reason == "corrupt":
        rec["summary"]["text"] += "not verified"
    saved.write_text(json.dumps(rec), encoding="utf-8")
    original = saved.read_bytes()
    connection = "physical-b" if reason == "changed_account" else "physical-a"
    target = await session(saved.parent, "b", connection=connection, authorize=reason != "unbound_input")
    if reason == "unbound_input":
        with pytest.raises(ContextRecoveryError, match="transition_intent_required"):
            await target.prepare()
        target.raw.complete.assert_not_awaited()
    else:
        await target.prepare()
        assert target.raw.complete.await_count > 0
        # The pieces of the summary that the target builds are not saved over
        # the checkpoint that it cannot use, and they do not stop the request.
        assert saved.read_bytes() == original
    assert not target.route.portable_handoff
    await target.save()
    if reason in {"changed_account", "damaged_proof"}:
        # The target's own finished checkpoint replaces the one that it cannot
        # use. The next request restores it and pays for no second summary.
        record = json.loads(saved.read_bytes())
        assert record["identity"]["model"] == "b" and record["summary"]["text"] == NOTE
        assert not record.get("progress") and record["unifiedPortableOrigin"]
        again = await session(saved.parent, "b", connection=connection)
        assert NOTE in str(await again.prepare())
        again.raw.complete.assert_not_awaited()
        assert again.host.public()["status"] == "restored"
        assert await again.coord.context.get_messages() == ROWS
        await again.save()
        assert json.loads(saved.read_bytes()) == record
    else:
        assert saved.read_bytes() == original


@pytest.mark.parametrize("outcome", ["success", "stop", "failed", "incomplete", "wrong_model",
                                    "rotated", "changed_prefix", "changed_file", "changed_writer", "removed_note",
                                    "canceled_transport", "uncertain_terminal"])
async def test_confirmed_target_reply_binds_complete_legacy_note_without_rebuilding(saved, outcome):
    old = json.loads(saved.read_bytes())
    del old["unifiedPortableOrigin"]
    old["summary"]["text"] = NOTE
    old["sha256"] = digest({k: v for k, v in old.items() if k != "sha256"})
    saved.write_text(json.dumps(old), encoding="utf-8")
    original = saved.read_bytes()
    target = await session(saved.parent, "b")
    rows = await target.prepare()
    assert target.raw.complete.await_count == 0
    assert NOTE in str(rows)
    await target.save()
    assert saved.read_bytes() == original

    async def answer(request, **kwargs):
        assert (NOTE in str(request.messages)) == (outcome != "removed_note")
        if outcome == "failed":
            raise RuntimeError("target failed")
        if outcome == "canceled_transport":
            raise asyncio.CancelledError()
        if outcome == "stop":
            target.coord.get_capability("live.runtime").stop_requested = True
        if outcome == "rotated":
            target.coord.get_capability("web.provider_catalog")["connectionKeys"]["fixture"] = "another"
        if outcome == "changed_file":
            saved.write_bytes(b'{"externally":"changed"}')
        if outcome == "changed_prefix":
            changed = copy.deepcopy(ROWS)
            changed[0]["content"] = "User edit"
            await target.coord.context.set_messages(changed)
        if outcome == "changed_writer":
            target.host.writer_guard = lambda: True
        return SimpleNamespace(finish_reason="length" if outcome == "uncertain_terminal" else "stop",
                               metadata={"provider_response_completed": outcome != "incomplete"})
    target.raw.complete.side_effect = answer

    async def project(request, provider):
        if outcome == "removed_note":
            return request.model_copy(update={"messages": [row for row in request.messages if NOTE not in str(row.content)]})
        if outcome == "wrong_model":
            return request.model_copy(update={"model": "different"})
        return request
    surface = SurfaceProvider(target.raw, SimpleNamespace(prepare=project, commit=lambda request: None))
    target.route.execution_adapter = lambda raw: surface
    dispatch = ChatRequest(messages=[Message(**row) for row in rows])
    if outcome == "failed":
        with pytest.raises(RuntimeError, match="target failed"):
            await target.route.complete(dispatch)
    elif outcome == "canceled_transport":
        with pytest.raises(asyncio.CancelledError):
            await target.route.complete(dispatch)
    else:
        await target.route.complete(dispatch)
    assert target.raw.complete.await_count == 1
    if outcome == "success":
        completed = json.loads(saved.read_bytes())
        assert completed["identity"] == {"provider": "fixture", "model": "b"}
        assert completed["summary"]["text"] == NOTE and completed["unifiedPortableOrigin"]
        assert completed["sourceRevision"] == old["sourceRevision"]
        assert completed["summary"] == old["summary"]
        for ordinary in (target, await session(saved.parent, "b")):
            calls = ordinary.raw.complete.await_count
            assert NOTE in str(await ordinary.prepare())
            assert ordinary.raw.complete.await_count == calls
    else:
        assert saved.read_bytes() == (b'{"externally":"changed"}' if outcome == "changed_file" else original)
    if outcome != "changed_prefix":
        assert await target.coord.context.get_messages() == ROWS


@pytest.mark.parametrize("reason", ["unbound_input", "corrupt", "changed_prefix", "configuration",
                                   "partial", "opaque", "different_provider", "damaged_proof"])
async def test_legacy_note_still_requires_valid_readable_history_and_fresh_selection(saved, reason):
    rec = json.loads(saved.read_bytes())
    del rec["unifiedPortableOrigin"]
    if reason == "configuration":
        rec["configuration"] = "0" * 64
    if reason == "partial":
        rec["progress"] = {"completed": [NOTE]}
    if reason == "opaque":
        rec["summary"] = {"kind": "native", "throughMessage": rec["summary"]["throughMessage"],
                          "message": {"role": "user", "content": "opaque control"}}
    if reason == "different_provider":
        rec["identity"]["provider"] = "other"
    if reason == "damaged_proof":
        rec["unifiedPortableOrigin"] = None
    rec["sha256"] = digest({key: value for key, value in rec.items() if key != "sha256"})
    if reason == "corrupt":
        rec["summary"]["text"] += "unverified"
    saved.write_text(json.dumps(rec), encoding="utf-8")
    original = saved.read_bytes()
    target = await session(saved.parent, "b", authorize=reason != "unbound_input")
    messages = copy.deepcopy(ROWS)
    if reason == "changed_prefix":
        messages[0]["content"] = "Edited original"
        await target.coord.context.set_messages(messages)
    await target.host.preserve(messages)
    assert await target.host.portable.offer(messages, target.host.current_identity()) is None
    target.raw.complete.assert_not_awaited()
    await target.save()
    assert saved.read_bytes() == original


def test_sparse_or_partial_exports_are_never_given_an_origin():
    from amplifier_web.portable_handoff import PortableHandoff
    portable = PortableHandoff(SimpleNamespace(_accepted_record=None))
    for record in ({}, {"summary": {"text": NOTE}}, {"identity": {}, "summary": {"text": NOTE}},
                   {"progress": {"completed": [NOTE]}, "summary": {"text": NOTE}}):
        expected = copy.deepcopy(record)
        portable.stamp(record)
        assert record == expected
