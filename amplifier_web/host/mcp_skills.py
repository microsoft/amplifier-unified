"""Native capabilities over Unified's shared MCP connection, not another loader."""
from __future__ import annotations

import json


class Client:
    def __init__(self, bridge, record, server, coordinator):
        self.bridge, self.record, self.server, self.coordinator = bridge, record, server, coordinator
        self.skills_supported = record["supported"]

    async def call(self, method, **args):
        if not self.skills_supported:
            raise ValueError("Connect this configured server with the official Skills extension before loading.")
        return await self.bridge("mcp.skills", {"method": method, "binding": self.record["binding"], **args})

    async def skills_list(self, *, cursor=None):
        return await self.call("list", cursor=cursor)

    async def skills_source(self):
        """Metadata-only live identity check, including an empty catalog."""
        return await self.call("source")

    async def skills_get(self, uri):
        return await self.call("get", uri=uri)

    async def skills_read_resource(self, uri):
        guard = self.coordinator.get_capability("mcp.skills_resource_guard")
        if guard is None:
            raise PermissionError("The native skill resource guard is unavailable.")
        recheck = await guard(self.server, uri)
        policy = self.coordinator.get_capability("mcp.skills_policy")
        recheck()
        return await self.call("read", uri=uri, authorityRevision=policy.authority_revision)

    async def skills_directory_read(self, uri, *, cursor=None):
        return await self.call("directory", uri=uri, cursor=cursor)


def selected(plan):
    values = []
    for row in plan.get("tools", []):
        if row.get("module") != "tool-skills" or row.get("enabled") is False:
            continue
        for source in row.get("config", {}).get("skills", []):
            if isinstance(source, dict) and source.get("type") == "mcp":
                identity = source.get("server")
                if isinstance(identity, str) and identity not in values:
                    values.append(identity)
    return values


def inherits_context(parent, messages, metadata, *, resumed):
    """Resolve the spawner's context-transfer witness, never instruction prose.

    tool-delegate embeds selected history in the instruction, whereas direct
    spawners can supply messages. On resume, messages are the child's OWN saved
    transcript: only its saved witness describes the original parent transfer.
    Missing legacy metadata is not a clean-context assertion when the parent
    holds an active untrusted origin.
    """
    inherited = metadata.get("context_inherited")
    if "context_inherited" in metadata and type(inherited) is not bool:
        raise ValueError("context_inherited must be a boolean from the context-transfer owner")
    if not resumed and messages:
        if inherited is False:
            raise ValueError("A clean-context witness cannot accompany inherited parent messages")
        return True
    if inherited is not None:
        return inherited
    if parent is not None and parent.policy is not None and parent.policy.export_state()["active"]:
        raise PermissionError(
            "The child context origin is unavailable. Use a delegate that records actual "
            "context inheritance before starting a new child; this child was not run.")
    return False


class Installer:
    def __init__(self, bridge, store, approvals, *, parent=None, inherit=False):
        self.bridge, self.store, self.approvals = bridge, store, approvals
        self.parent, self.inherit = parent, inherit
        self.policy = None

    async def install(self, session):
        coordinator = session.coordinator
        path = self.store.directory(coordinator.session_id) / "mcp-skills-policy.json"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            initial = json.loads(path.read_text())
        except FileNotFoundError:
            initial = None
        self.admitted = set(selected(coordinator.config))
        if self.inherit and self.parent is not None:
            # Parent text retains its origin even when the child has fewer
            # tools. Selection authority stays with that live parent adapter.
            self.admitted.update(self.parent.admitted)
        identities = sorted(self.admitted)
        if not identities and initial is None and not (self.inherit and self.parent and self.parent.policy):
            # Ordinary roots without an MCP source or retained origin do not
            # acquire an IPC dependency on the optional Skills bridge. A saved
            # policy or inherited acting scope still installs enforcement.
            coordinator.register_capability("web.mcp_skills.installer", self)
            return
        from amplifier_module_tool_skills.mcp_policy import SkillPolicy, ToolEffect, install_policy
        records = await self.bridge(coordinator, "mcp.skills", {"method": "bind", "servers": identities})

        async def transport(operation, args):
            return await self.bridge(coordinator, operation, args)
        clients = {key: Client(transport, value, key, coordinator) for key, value in records.items()}
        coordinator.register_capability("mcp.skills_clients", clients)
        async def validate_source(server, entry, binding):
            client = clients.get(server)
            if client is None or server not in self.admitted:
                raise PermissionError("This MCP skill source is not selected in this session.")
            try:
                return await client.call("validate", entry=entry, manifestBinding=binding)
            except Exception:
                # A rejected IPC binding is unavailable source authority, not
                # disappearance of the text already held in native context.
                raise PermissionError("This MCP skill source cannot currently be verified.") from None

        async def consent(request):
            # Existing approval transport owns the human answer. Full access or
            # a source selection is not this per-manifest execution decision.
            return await self.approvals.request_approval(
                "MCP skill permission\n" + json.dumps(request, ensure_ascii=False),
                options=["allow", "deny"], require_human=True) == "allow"

        async def save(snapshot):
            from .storage import SessionStore
            SessionStore._atomic(path, json.dumps(snapshot, ensure_ascii=False))
            await transport("mcp.skills", {"method": "authority", "revision": snapshot["authority_revision"]})

        self.policy = SkillPolicy(validate_source=validate_source, request_consent=consent,
                                  save_state=save, initial_state=initial,
                                  reuse_grants=self.parent is None)
        if self.inherit and self.parent is not None and self.parent.policy is not None:
            if initial is None:
                self.policy.inherit_from(self.parent.policy)
            else:
                await self.policy.reconnect_parent(self.parent.policy)

        def classify(tool, arguments):
            name = tool.name
            # Unknown executable tools require consent; never let an untrusted
            # annotation, remote skill or model-supplied field declare safety.
            if name in {"read_file", "grep", "glob", "read_transcript", "session_transcript", "load_skill"}:
                return ToolEffect(kind="read")
            if name in {"delegate", "task"}:
                return ToolEffect(kind="delegate")
            if name == "app_control":
                operation, args = arguments.get("operation"), arguments.get("args", {})
                if operation in {"get_state", "list_actions", "history", "context.read"}:
                    return ToolEffect(kind="read")
                if operation == "dispatch" and args.get("action") == "smartTools.readResource":
                    # The worker bridge guards this exact resource at dispatch,
                    # with a host-side revision recheck after the async boundary.
                    return ToolEffect(kind="read")
            return ToolEffect(kind="execute")

        await install_policy(coordinator, self.policy, classify, children_enforced=True)
        for scope in self.policy.export_state()["active"]:
            if scope["server"] not in self.admitted:
                await self.policy.invalidate(scope["server"], scope["entry"]["uri"], scope["binding"])
        async def guard_tool(name, arguments):
            from types import SimpleNamespace
            await self.policy.guard_tool(name, arguments, effect=classify(SimpleNamespace(name=name), arguments))
        coordinator.register_capability("web.mcp_skills.guard_tool", guard_tool)
        await transport("mcp.skills", {"method": "authority", "revision": self.policy.authority_revision})
        coordinator.register_capability("web.mcp_skills.installer", self)

    def child(self, *, inherit):
        return Installer(self.bridge, self.store, self.approvals,
                         parent=self, inherit=inherit)