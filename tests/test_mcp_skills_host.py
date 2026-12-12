"""Shared Skills through Unified's adapter and real SDK connection.

The finite peer supplies protocol data. Core mounts, shared policy, integrity
loader, host connection and bridge checks remain real; no model calls occur.
"""
import asyncio
import base64
import copy
import hashlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_core import ModuleCoordinator, ToolResult
from amplifier_module_tool_skills.mcp_skills import MCPSkills

from amplifier_web.errors import AppError
from amplifier_web.host.approvals import Approvals, REQUIRE_HUMAN
from amplifier_web.host.mcp_skills import Installer, inherits_context
from amplifier_web.host.storage import SessionStore
from amplifier_web.runtime_protocol import MAX_MESSAGE_BYTES, encode_message
from fixtures.mcp_followup_server import Peer, http
from test_smart_tools import manager


class Effect:
    name = "fixture_execute"
    description = "A counted native effect"
    input_schema = {"type": "object"}

    def __init__(self):
        self.calls = 0

    async def execute(self, arguments):
        self.calls += 1
        return ToolResult(success=True, output={"calls": self.calls})


@pytest.fixture
async def setup(manager, tmp_path):
    peer = Peer("streamable-http")
    runner, port = await http(peer)
    await manager.configure({"id": "peer", "name": "Skills peer", "transport": "streamable-http",
                             "url": f"http://127.0.0.1:{port}/mcp"})
    await manager.connect("peer")
    owner = {"runtimeOwnerId": "worker-one", "process": SimpleNamespace(returncode=None)}
    manager.service.runtime = SimpleNamespace(workers={"root": owner})
    ask = AsyncMock(return_value="deny")
    human_markers = []
    async def observed_ask(*_):
        human_markers.append(REQUIRE_HUMAN.get())
        return ask.return_value
    ask.side_effect = observed_ask
    store = SessionStore(tmp_path / "native")
    plan = {"tools": [{"module": "tool-skills",
                      "config": {"skills": [{"type": "mcp", "server": "peer"}]}}]}

    async def bridge(coordinator, operation, args):
        assert operation == "mcp.skills"
        result = await manager.skills_bridge.call(args, "root",
            {"_runtimeOwnerId": "worker-one", "_runtimeSessionId": coordinator.session_id})
        # Same strict transport envelope as the two native pipe endpoints.
        return json.loads(encode_message({"result": result}))["result"]

    async def install(identity="root", parent=None, inherit=False, selected=True):
        session = SimpleNamespace(session_id=identity, parent_id=None,
                                  config=copy.deepcopy(plan if selected else {"tools": []}))
        coordinator = ModuleCoordinator(session=session)
        store.directory(identity).mkdir(parents=True, exist_ok=True)
        installer = (parent.child(inherit=inherit) if parent else
                     Installer(bridge, store, Approvals(None, ask)))
        await installer.install(SimpleNamespace(coordinator=coordinator))
        return coordinator, installer

    try:
        coordinator, installer = await install()
        yield SimpleNamespace(peer=peer, manager=manager, coordinator=coordinator,
                              installer=installer, ask=ask, install=install, owner=owner, store=store,
                              bridge=bridge, plan=plan, human_markers=human_markers)
    finally:
        if any(row["id"] == "peer" for row in manager.state["servers"]):
            await manager.disconnect("peer")
        await runner.cleanup()


async def test_metadata_source_identity_needs_no_manifest_or_peer_rpc(setup):
    client = setup.coordinator.get_capability("mcp.skills_clients")["peer"]
    before = list(setup.peer.requests)
    first = await client.skills_source()
    assert first == await client.skills_source()
    assert set(first) == {"binding", "generation"}
    assert all(isinstance(value, str) and value for value in first.values())
    assert first["generation"] != client.record["binding"]
    assert setup.peer.requests == before
    assert not setup.installer.policy.export_state()["active"]
    setup.ask.assert_not_awaited()
    # The metadata-only path uses the same caller/token guard as content reads.
    args = {"method": "source", "binding": client.record["binding"]}
    with pytest.raises(AppError, match="another native session"):
        await setup.manager.skills_bridge.call(args, "root", {
            "_runtimeOwnerId": "worker-one", "_runtimeSessionId": "foreign-child"})
    with pytest.raises(AppError, match="Invalid skill source identity"):
        await setup.bridge(setup.coordinator, "mcp.skills", {**args, "uri": "not-needed"})
    assert setup.peer.requests == before


async def test_ordinary_root_without_sources_or_retained_policy_needs_no_bridge(tmp_path):
    bridge, ask = AsyncMock(side_effect=AssertionError("Unexpected MCP IPC")), AsyncMock()
    store = SessionStore(tmp_path / "ordinary")
    session = SimpleNamespace(session_id="ordinary", parent_id=None, config={"tools": []})
    coordinator = ModuleCoordinator(session=session)
    installer = Installer(bridge, store, Approvals(None, ask))
    await installer.install(SimpleNamespace(coordinator=coordinator))
    assert installer.policy is None
    assert coordinator.get_capability("mcp.skills_policy") is None
    assert coordinator.get_capability("web.mcp_skills.installer") is installer
    assert inherits_context(installer, None, {}, resumed=False) is False
    bridge.assert_not_awaited()
    ask.assert_not_awaited()


async def test_removed_selected_source_does_not_prevent_mount(setup):
    await setup.manager.execute("smartTools.remove", {"id": "peer"})
    coordinator, installer = await setup.install("removed-source")
    assert installer.policy is not None
    assert not coordinator.get_capability("mcp.skills_clients")["peer"].skills_supported
    setup.ask.assert_not_awaited()


async def test_child_can_select_source_when_parent_has_none(setup):
    _, parent = await setup.install("plain-parent", selected=False)
    assert parent.policy is None
    coordinator, child = await setup.install("selected-child", parent=parent, inherit=True)
    assert child.policy is not None and not child.policy.export_state()["active"]
    assert coordinator.get_capability("mcp.skills_clients")["peer"].skills_supported


async def test_catalog_metadata_cannot_survive_connection_replacement(setup):
    loader, entry, _ = await load(setup)
    state = setup.installer.policy.export_state()
    assert state["active"]
    old_client = setup.coordinator.get_capability("mcp.skills_clients")["peer"]
    old_identity = await old_client.skills_source()
    await setup.manager.disconnect("peer")
    await setup.manager.connect("peer")
    with pytest.raises(ValueError, match="source changed|unavailable"):
        await loader.get_info(entry.key)
    assert entry.key not in loader.entries
    assert not loader.catalogs and not loader.cache
    assert loader.held[entry.key] == entry
    assert setup.installer.policy.export_state()["active"] == state["active"]
    # Only the ordinary new native installation binds the replacement source.
    coordinator, _ = await setup.install("replacement")
    replacement = coordinator.get_capability("mcp.skills_clients")["peer"]
    assert (await replacement.skills_source())["generation"] != old_identity["generation"]
    with pytest.raises(AppError):
        await old_client.skills_source()


async def test_ui_discovery_and_native_manifest_lookup_share_durable_identity(setup, monkeypatch):
    from contextvars import ContextVar
    connection = setup.manager.connections["peer"]
    # Isolate the bridge mapping from account attestation (separately exercised
    # through the real OAuth fixture). Actual shared Skills list wire is retained.
    monkeypatch.setattr(type(connection), "durable_source_binding", property(lambda _: "verified-account-A"))
    setup.manager.service.clients = SimpleNamespace(current=ContextVar("ui-client", default="browser"))
    setup.manager.service.state["selectedSessionId"] = "root"
    setup.manager.service.runtime.control = AsyncMock(return_value={"plan": setup.plan, "policy": {}})
    observed = await setup.manager.skills_bridge.ui("skillsDiscover", {"sessionId": "root", "id": "peer"}, "ui")
    assert len(observed["entries"]) == 1
    coordinator, _ = await setup.install("new-mounted")
    client = coordinator.get_capability("mcp.skills_clients")["peer"]
    entry = observed["entries"][0]
    identity = await client.skills_source()
    assert await client.call("validate", entry=entry["_manifest"], manifestBinding=entry["manifestBinding"]) == identity["binding"]


async def test_unavailable_attestation_marks_only_source_unsupported(setup, monkeypatch):
    connection = setup.manager.connections["peer"]
    def unavailable(_):
        raise ValueError("synthetic unavailable attestation")
    monkeypatch.setattr(type(connection), "durable_source_binding", property(unavailable))
    coordinator, installer = await setup.install("unavailable-source")
    assert installer.policy is not None
    client = coordinator.get_capability("mcp.skills_clients")["peer"]
    assert not client.skills_supported
    with pytest.raises(ValueError, match="Connect this configured server"):
        await client.skills_list()
    setup.ask.assert_not_awaited()


async def load(setup):
    loader = MCPSkills(["peer"], setup.coordinator.get_capability)
    await loader.discover()
    entry = await loader.get("peer", setup.peer.manifest["uri"])
    result = await loader.load(entry.key, resolved=entry)
    return loader, entry, result


async def test_verified_load_companion_no_execution_grant_until_explicit_answer(setup):
    loader, entry, result = await load(setup)
    assert "name: demo" in result["content"]
    companion = await loader.companion(entry.key, resource="references/note.txt")
    assert "grüße\r\n" in companion["content"]
    setup.ask.assert_not_awaited()
    assert setup.installer.policy.export_state()["active"]
    effect = Effect()
    await setup.coordinator.mount("tools", effect, name=effect.name)
    assert (await setup.coordinator.get("tools")[effect.name].execute({})).success is False
    assert effect.calls == 0
    setup.ask.return_value = "allow"
    await setup.coordinator.get("tools")[effect.name].execute({})
    await setup.coordinator.get("tools")[effect.name].execute({})
    assert effect.calls == 2
    assert setup.ask.await_count == 2  # One decline, one grant, then reuse.
    await setup.installer.policy.revoke("peer", entry.uri, entry.binding)
    setup.ask.return_value = "deny"
    assert (await effect.execute({})).success is False  # Retained executor is guarded too.
    assert effect.calls == 2


async def test_changed_raw_bytes_never_activate(setup):
    setup.peer.resources[setup.peer.manifest["uri"]] += b"changed without manifest"
    with pytest.raises(ValueError):
        await load(setup)
    assert not setup.installer.policy.export_state()["active"]
    setup.ask.assert_not_awaited()


async def test_restored_root_and_context_child_share_revocation(setup):
    _, entry, _ = await load(setup)
    setup.ask.return_value = "allow"
    await setup.installer.policy.grant("peer", entry.uri, entry.binding)
    child, child_installer = await setup.install("child", setup.installer, inherit=True)
    effect = Effect()
    await child.mount("tools", effect, name=effect.name)
    await effect.execute({})
    assert effect.calls == 1
    await setup.installer.policy.revoke("peer", entry.uri, entry.binding)
    setup.ask.return_value = "deny"
    assert (await effect.execute({})).success is False
    assert effect.calls == 1
    restored, restored_installer = await setup.install("root")
    assert restored_installer.policy.export_state()["active"]
    another = Effect()
    await restored.mount("tools", another, name=another.name)
    assert (await another.execute({})).success is False
    assert another.calls == 0


@pytest.mark.parametrize("target", ["root", "child"])
async def test_host_preserves_approval_history_before_changed_manifest_load(setup, target):
    _, original, _ = await load(setup)
    setup.ask.return_value = "allow"
    await setup.installer.policy.grant("peer", original.uri, original.binding)
    await setup.installer.policy.revoke("peer", original.uri, original.binding)
    expected = [["peer", original.uri]]
    saved = json.loads((setup.store.directory("root") / "mcp-skills-policy.json").read_text())
    assert saved["approval_origins"] == expected
    assert not saved["grants"]["execution"]
    coordinator, installer = await setup.install("root")
    if target == "child":
        coordinator, installer = await setup.install("history-child", installer, inherit=True)
    assert installer.policy.export_state()["approval_origins"] == expected
    # A valid new resource set, not tampered bytes: fetching may succeed but
    # loading its body must wait for fresh activation consent after restoration.
    setup.peer.resources[original.uri] += b"\nChanged manifest body.\n"
    setup.peer.manifest["resources"] = [
        {"uri": uri, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        for uri, raw in setup.peer.resources.items()
    ]
    setup.ask.reset_mock()
    setup.ask.return_value = "deny"
    loader = MCPSkills(["peer"], coordinator.get_capability)
    await loader.discover()
    replacement = await loader.get("peer", original.uri)
    assert replacement.binding != original.binding
    setup.ask.assert_not_awaited()
    with pytest.raises(PermissionError, match="activation consent declined"):
        await loader.load(replacement.key, resolved=replacement)
    state = installer.policy.export_state()
    assert all(scope["binding"] != replacement.binding for scope in state["active"])
    assert state["approval_origins"] == expected and not state["grants"]["execution"]
    request = setup.ask.await_args.args[0]
    assert '"kind": "activation"' in request and replacement.binding in request
    persisted = json.loads((setup.store.directory(coordinator.session_id) / "mcp-skills-policy.json").read_text())
    assert persisted["approval_origins"] == expected
    setup.ask.return_value = "allow"
    loaded = await loader.load(replacement.key, resolved=replacement)
    assert "Changed manifest body." in loaded["content"]
    assert not installer.policy.export_state()["grants"]["execution"]
    setup.ask.return_value = "deny"
    effect = Effect()
    await coordinator.mount("tools", effect, name=effect.name)
    assert (await effect.execute({})).success is False
    assert effect.calls == 0


@pytest.mark.parametrize("resumed,messages,metadata,expected", [
    (False, None, {"context_inherited": True}, True),  # Formatted instruction.
    (False, None, {"context_inherited": False}, False),
    (False, [], {"context_inherited": False}, False),
    (False, [{"role": "user", "content": "parent history"}], {}, True),
    (True, [{"role": "user", "content": "own saved history"}], {"context_inherited": False}, False),
    (True, [{"role": "user", "content": "own saved history"}], {"context_inherited": True}, True),
])
async def test_child_context_witness_distinguishes_transferred_and_own_history(
        setup, resumed, messages, metadata, expected):
    await load(setup)
    assert inherits_context(setup.installer, messages, metadata, resumed=resumed) is expected


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("metadata", [{}, {"context_inherited": None}, {"context_inherited": 0},
                                   {"context_inherited": "false"}])
async def test_unknown_or_untyped_child_context_never_clears_active_origin(setup, resumed, metadata):
    await load(setup)
    with pytest.raises((PermissionError, ValueError)):
        inherits_context(setup.installer, None, metadata, resumed=resumed)


def test_direct_messages_cannot_claim_clean_and_legacy_empty_parent_stays_usable():
    with pytest.raises(ValueError, match="clean-context witness"):
        inherits_context(None, [{"role": "user", "content": "retained"}],
                         {"context_inherited": False}, resumed=False)
    assert inherits_context(None, None, {}, resumed=False) is False
    assert inherits_context(None, [], {}, resumed=False) is False
    assert inherits_context(None, [{"role": "user", "content": "own history"}], {}, resumed=True) is False


@pytest.mark.parametrize("inherit", [False, True])
async def test_recorded_child_context_reconnect_preserves_clean_or_shared_revocation(setup, inherit):
    _, entry, _ = await load(setup)
    setup.ask.return_value = "allow"
    await setup.installer.policy.grant("peer", entry.uri, entry.binding)
    metadata = {"context_inherited": inherit}
    inherited = inherits_context(setup.installer, None, metadata, resumed=False)
    child, child_installer = await setup.install("recorded-child", setup.installer, inherit=inherited)
    initial_effect = Effect()
    await child.mount("tools", initial_effect, name=initial_effect.name)
    assert (await initial_effect.execute({})).success
    await setup.installer.policy.revoke("peer", entry.uri, entry.binding)
    setup.ask.return_value = "deny"
    before = setup.ask.await_count
    # Restoring the child's transcript does not convert a clean child into a
    # context-inheriting child. A true witness rejoins live parent revocation.
    inherited = inherits_context(setup.installer, [{"role": "user", "content": "own history"}],
                                 metadata, resumed=True)
    resumed, resumed_installer = await setup.install("recorded-child", setup.installer, inherit=inherited)
    effect = Effect()
    await resumed.mount("tools", effect, name=effect.name)
    outcome = await effect.execute({})
    assert outcome.success is (not inherit)
    assert effect.calls == (0 if inherit else 1)
    assert bool(resumed_installer.policy.export_state()["active"]) is inherit
    assert setup.ask.await_count == before + int(inherit)


@pytest.mark.parametrize("depth,scope", [
    ("none", "full"), ("recent", "full"), ("all", "full"), ("direct", "full"),
    ("fork-none", "full"), ("fork-recent", "full"), ("fork-all", "full"),
    ("snapshots-only", "conversation"), ("snapshots-only", "full"),
])
async def test_actual_delegate_formatted_context_installs_policy_before_child_effect(setup, tmp_path, depth, scope):
    """Real delegate -> host spawn -> Foundation mount -> shared policy.

    The finite orchestrator replaces model inference only. Actual verified
    skill/companion content is loaded, formatted by DelegateTool and consumed by
    the child. Revocation happens after child initialization, before its effect.
    """
    from dataclasses import dataclass
    import importlib.util
    from pathlib import Path
    from amplifier_foundation.bundle import Bundle, BundleModuleResolver, PreparedBundle
    from amplifier_module_loop_live.runtime import Runtime
    from amplifier_web.host.children import install_children

    inherit = depth not in {"none", "fork-none", "snapshots-only"}
    delegate_depth = "recent" if depth == "snapshots-only" else depth
    observed, effects = [], []
    root_installer = Installer(setup.bridge, setup.store, Approvals(None, setup.ask))
    entry = None

    class ObserveChild:
        async def execute(self, prompt, context, providers, tools, hooks, coordinator):
            policy = coordinator.get_capability("mcp.skills_policy")
            assert policy is not None
            initial = policy.export_state()
            assert bool(initial["active"]) is inherit
            if not coordinator.get_capability("web.child.resumed"):
                child_text = prompt + json.dumps(await context.get_messages(), ensure_ascii=False)
                assert ("grüße" in child_text) is inherit
                await root_installer.policy.revoke("peer", entry.uri, entry.binding)
            setup.ask.return_value = "deny"
            result = await tools["fixture_execute"].execute({})
            assert result.success is (not inherit)
            observed.append((coordinator.session_id, coordinator.get_capability("web.child.resumed"),
                             policy.export_state()))
            await context.add_message({"role": "user", "content": prompt})
            await context.add_message({"role": "assistant", "content": "finite child result"})
            return "finite child result"

    @dataclass
    class Prepared(PreparedBundle):
        async def create_session(self, **kwargs):
            session = await super().create_session(**kwargs)
            if kwargs.get("parent_id"):
                # Policy must precede both this late executable mount and the
                # first request. No manual child Installer call in this test.
                assert session.coordinator.get_capability("mcp.skills_policy") is not None
                effect = Effect()
                effects.append(effect)
                await session.coordinator.mount("tools", effect, name=effect.name)
                await session.coordinator.mount("orchestrator", ObserveChild())
            return session

    plan = {"session": {"orchestrator": {"module": "loop-live"},
                        "context": {"module": "context-simple"}},
            "tools": [*copy.deepcopy(setup.plan["tools"]), {"module": "tool-delegate",
                       "config": {"settings": {"timeout": None}}}],
            "agents": {"worker": {"instruction": "Use only the finite fixture."}}}
    if depth.startswith("fork-"):
        skill_root = tmp_path / "local-skills"
        skill = skill_root / "finite-child"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: finite-child\ndescription: Finite context inheritance check\ncontext: fork\n---\n"
            "Perform the finite check.\n")
        plan["tools"][0]["config"]["skills"].append(str(skill_root))
    paths = {name: Path(importlib.util.find_spec("amplifier_module_" + name.replace("-", "_")).origin).parent
             for name in ("loop-live", "context-simple", "tool-skills", "tool-delegate")}
    bundle = Bundle.from_dict({"bundle": {"name": "skills-child-origin"}, **plan}, base_path=tmp_path)
    prepared = Prepared(copy.deepcopy(plan), BundleModuleResolver(paths), bundle)
    parent = await prepared.create_session(session_id="delegate-parent",
        approval_system=Approvals(None, setup.ask), before_initialize=root_installer.install)
    parent.coordinator.register_capability("session.working_dir", str(tmp_path))
    registry = await install_children(parent, prepared, Runtime(parent.session_id), setup.store,
                                      Approvals(None, setup.ask))
    try:
        actual = SimpleNamespace(**{**vars(setup), "coordinator": parent.coordinator,
                                    "installer": root_installer})
        loader, entry, result = await load(actual)
        companion = await loader.companion(entry.key, resource="references/note.txt")
        row = {"role": "user", "content": result["content"] + "\n" + companion["content"]}
        if depth == "snapshots-only":
            # Parent policy is active, but the actual selected transfer is empty.
            # Removing a replaceable snapshot must produce the same clean child
            # scope as depth=none, without bypassing the parent's launch guard.
            row["metadata"] = {"ephemeral": True, "persisted": True,
                               "reminder_placement": "tail"}
        await parent.coordinator.get("context").add_message(row)
        if depth != "direct":
            before_sessions, before_rows = set(registry.sessions), set(registry.rows)
            if depth.startswith("fork-"):
                denied = await parent.coordinator.get("tools")["load_skill"].execute({
                    "skill_name": "finite-child", "context_depth": depth.removeprefix("fork-"),
                    "context_scope": scope})
            else:
                denied = await parent.coordinator.get("tools")["delegate"].execute({
                    "agent": "worker", "instruction": "Perform the finite check.",
                    "context_depth": delegate_depth, "context_scope": scope})
            assert not denied.success
            assert set(registry.sessions) == before_sessions and set(registry.rows) == before_rows
            assert not observed and not effects
            assert setup.human_markers[-1] is True
        setup.ask.return_value = "allow"
        await root_installer.policy.grant("peer", entry.uri, entry.binding)
        # An old text-embedding producer without the new witness is unknown,
        # not clean. Refusal precedes child creation, mounts and effects.
        before = set(registry.sessions)
        with pytest.raises(PermissionError, match="child context origin is unavailable"):
            await registry.spawn("worker", "Unknown legacy context transfer", parent,
                                 sub_session_id="missing-origin")
        assert set(registry.sessions) == before and not observed and not effects
        assert "missing-origin" not in registry.rows
        if depth == "direct":
            await registry.spawn("worker", "Perform the finite check.", parent,
                                 parent_messages=await parent.coordinator.get("context").get_messages())
        elif depth.startswith("fork-"):
            tool = parent.coordinator.get("tools")["load_skill"]
            result = await tool.execute({"skill_name": "finite-child",
                                         "context_depth": depth.removeprefix("fork-"), "context_scope": scope})
            assert result.success, result.error
        else:
            delegate = parent.coordinator.get("tools")["delegate"]
            result = await delegate.execute({"agent": "worker", "instruction": "Perform the finite check.",
                                             "context_depth": delegate_depth, "context_scope": scope})
            assert result.success, result.error
        assert len(observed) == 1 and observed[0][1] is False
        identity = observed[0][0]
        saved = setup.store.load(identity)
        assert saved[1]["context_inherited"] is inherit
        assert effects[0].calls == (0 if inherit else 1)
        if depth in {"none", "recent", "all", "snapshots-only"}:
            denied_resume = await parent.coordinator.get("tools")["delegate"].execute({
                "session_id": identity, "instruction": "Check again with the retained policy.",
                "context_depth": "none"})
            assert not denied_resume.success
            assert len(observed) == 1 and len(effects) == 1
        # Resume uses the child's own transcript, never reinterprets it as new
        # inherited parent context, and rejoins revocation only when warranted.
        resumed = await registry.resume(identity, "Check again with the retained policy.", parent)
        assert resumed["output"] == "finite child result"
        assert len(observed) == 2 and observed[1][:2] == (identity, True)
        assert effects[1].calls == (0 if inherit else 1)
        assert setup.store.load(identity)[1]["context_inherited"] is inherit
    finally:
        await parent.cleanup()


@pytest.mark.parametrize("answer", ["deny", "allow"])
async def test_deselection_retains_origins_but_revokes_old_execution_grant(setup, answer):
    _, entry, _ = await load(setup)
    setup.ask.return_value = "allow"
    await setup.installer.policy.grant("peer", entry.uri, entry.binding)
    coordinator, installer = await setup.install("root", selected=False)
    assert installer.policy.export_state()["active"]
    assert installer.policy.export_state()["grants"]["execution"] == []
    effect = Effect()
    await coordinator.mount("tools", effect, name=effect.name)
    setup.ask.return_value = answer
    before = setup.ask.await_count
    for _ in range(2):
        assert (await effect.execute({})).success is (answer == "allow")
        assert installer.policy.export_state()["grants"]["execution"] == []
    assert effect.calls == (2 if answer == "allow" else 0)
    assert setup.ask.await_count == before + 2
    request = json.loads(setup.ask.await_args.args[0].split("\n", 1)[1])
    assert request["source_unverifiable"] and request["one_operation"]
    assert setup.human_markers[-1] is True


async def test_source_binding_rejects_cross_worker_forgery(setup):
    records = await setup.manager.skills_bridge.call({"method": "bind", "servers": ["peer"]},
        "root", {"_runtimeOwnerId": "worker-one", "_runtimeSessionId": "source"})
    with pytest.raises(AppError):
        await setup.manager.skills_bridge.call({"method": "list", "binding": records["peer"]["binding"]},
            "root", {"_runtimeOwnerId": "worker-one", "_runtimeSessionId": "other"})


async def test_revision_change_between_resource_admission_and_wire_refuses(setup):
    await load(setup)
    connection = setup.manager.connections["peer"]
    original = connection.before_request

    async def race(client, method, args, kwargs):
        await original(client, method, args, kwargs)
        if method == "resources/read":
            current = setup.installer.policy.authority_revision
            await setup.manager.skills_bridge.call({"method": "authority", "revision": current + 1},
                "root", {"_runtimeOwnerId": "worker-one", "_runtimeSessionId": "root"})
    connection.before_request = race
    before = sum(r["method"] == "resources/read" for r in setup.peer.requests)
    client = setup.coordinator.get_capability("mcp.skills_clients")["peer"]
    with pytest.raises(AppError, match="permission changed"):
        await client.skills_read_resource("skill://fixture/demo/data.bin")
    assert sum(r["method"] == "resources/read" for r in setup.peer.requests) == before


@pytest.mark.parametrize("kind", ["text", "binary"])
async def test_16mib_raw_sdk_resource_survives_native_bridge_envelope(setup, kind):
    client = setup.coordinator.get_capability("mcp.skills_clients")["peer"]
    result = await client.skills_read_resource("skill://large/" + kind)
    message = encode_message({"op": "bridge.result", "id": "large", "result": result})
    assert len(message) < MAX_MESSAGE_BYTES
    raw = base64.b64decode(json.loads(message)["result"]["contents"][0]["blob"], validate=True)
    assert len(raw) == 16 * 1024 * 1024
    assert hashlib.sha256(raw).hexdigest() == hashlib.sha256(b"\x00" * len(raw)).hexdigest()
    # Real OS worker stdin pipe and the maintained reader, not serialization
    # alone. The child returns only hashes/counts, never the large resource.
    program = """
import asyncio, base64, hashlib, json, sys
from amplifier_web.runtime_protocol import MAX_MESSAGE_BYTES
from amplifier_web.worker_input import ThreadedPipeReader
async def main():
    reader = ThreadedPipeReader.for_worker(sys.stdin, MAX_MESSAGE_BYTES)
    line = await reader.readline()
    value = json.loads(line)
    raw = base64.b64decode(value["result"]["contents"][0]["blob"], validate=True)
    print(json.dumps({"length": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}), flush=True)
asyncio.run(main())
"""
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", program,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(message), 30)
        assert process.returncode == 0, stderr.decode()
        assert json.loads(stdout) == {"length": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_late_work_wrapper_composes_without_executor_cycle_or_bypass(setup):
    from amplifier_web.app_guidance import install_app_access
    await load(setup)
    coordinator = setup.coordinator
    coordinator.register_capability("web.work_effect_check", AsyncMock(return_value={"allowed": True}))
    await install_app_access(coordinator, AsyncMock(return_value={}), execution_role="root")
    effect = Effect()
    await coordinator.mount("tools", effect, name=effect.name)
    mounted = coordinator.get("tools")[effect.name]
    assert mounted is not effect
    assert (await asyncio.wait_for(mounted.execute({}), 1)).success is False
    assert effect.calls == 0
    setup.ask.return_value = "allow"
    assert (await asyncio.wait_for(mounted.execute({}), 1)).success is True
    assert effect.calls == 1
    coordinator.get_capability("web.work_effect_check").return_value = {"allowed": False}
    assert (await mounted.execute({})).success is False
    assert effect.calls == 1