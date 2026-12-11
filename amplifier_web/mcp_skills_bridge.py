"""Typed worker access to already connected, explicitly selected MCP sources.

The worker's pre-initialize adapter submits its actual tool-skills declaration.
Neither app_control nor model arguments expose this private bridge operation.
Shared Skills owns parsing, integrity, activation and consent semantics.
"""
from __future__ import annotations

import copy
import hashlib
import json
import secrets

from .errors import AppError
from .smart_tools import configuration_key
from .mcp_view_recovery import account

METHODS = {
    "list": "skills_list", "get": "skills_get",
    "read": "skills_read_resource", "directory": "skills_directory_read",
}


class SkillsBridge:
    def __init__(self, manager):
        self.manager = manager
        self.bindings = {}
        self.entries = {}
        self.authority_revisions = {}
        manager.service.db.execute(
            "CREATE TABLE IF NOT EXISTS smart_tool_skill_manifests (source TEXT, uri TEXT, binding TEXT, value TEXT,"
            " PRIMARY KEY(source,uri,binding))")
        manager.state.setdefault("skills", {})

    def caller(self, session_id, transport):
        service = self.manager.service
        worker = getattr(service.runtime, "workers", {}).get(session_id)
        if (not worker or not transport.get("_runtimeOwnerId")
                or worker.get("runtimeOwnerId") != transport["_runtimeOwnerId"]
                or worker["process"].returncode is not None
                or any(worker.get(k) for k in ("closing", "yielded", "yielding"))):
            raise AppError("The native skills bridge no longer has its execution owner.", 403)
        native = transport.get("_runtimeSessionId")
        if not isinstance(native, str) or not native:
            raise AppError("The native skills caller is unavailable.", 403)
        return worker["runtimeOwnerId"], native

    def guard(self, bound):
        server = self.manager._server(bound["server"])
        connection = bound["connection"]
        # Only the host's current authenticated attestation can outlive token
        # rotation; default/native connections retain their full live digest.
        try:
            source_current = (
                getattr(connection, "durable_source_binding", connection.source_binding)
                == bound.get("durableSource", bound["source"])
            )
        except Exception:
            raise AppError("This skill source's connection or account is unavailable. Refresh it explicitly.", 409) from None
        if (self.manager.closed or self.manager.connections.get(bound["server"]) is not bound["connection"]
                or not bound["connection"].is_connected
                or bound["connection"].session is not bound["connectionSession"]
                or configuration_key(server) != bound["configuration"] or account(server) != bound["account"]
                or not source_current
                or server.get("accountBinding") and server.get("account", {}).get("status") != "verified"):
            raise AppError("This skill source's connection or account changed. Refresh it explicitly.", 409)

    @staticmethod
    def source_binding(bound):
        return hashlib.sha256(json.dumps([bound["server"], bound["configuration"], bound["account"],
                                         bound.get("durableSource", bound["source"])],
                                         sort_keys=True).encode()).hexdigest()

    def remember(self, token, parsed):
        self.remember_bound(self.bindings[token], parsed)

    def remember_bound(self, bound, parsed):
        key = (self.source_binding(bound), parsed.uri, parsed.binding)
        self.entries[key] = parsed.wire()
        self.manager.service.db.execute("INSERT OR REPLACE INTO smart_tool_skill_manifests VALUES (?,?,?,?)",
                                       (*key, json.dumps(parsed.wire())))
        self.manager.service.db.commit()

    async def call(self, args, session_id, transport):
        owner, native = self.caller(session_id, transport)
        operation = args.get("method")
        if operation == "authority":
            revision = args.get("revision")
            if type(revision) is not int or revision < 0:
                raise AppError("Invalid skill authority revision.", 400)
            old = self.authority_revisions.get((owner, native), -1)
            if revision < old:
                raise AppError("The skill authority revision moved backwards.", 409)
            self.authority_revisions[owner, native] = revision
            return {"revision": revision}
        if operation == "bind":
            if set(args) != {"method", "servers"}:
                raise AppError("Invalid skill source binding.", 400)
            servers = args["servers"]
            if (not isinstance(servers, list) or len(servers) > 100
                    or any(not isinstance(s, str) or not s or len(s) > 100 for s in servers)
                    or len(set(servers)) != len(servers)):
                raise AppError("Choose explicitly configured skill sources.", 400)
            result = {}
            # Replace only this exact native mount's disposable access bindings.
            for key, bound in list(self.bindings.items()):
                if (bound["owner"], bound["native"]) == (owner, native):
                    self.bindings.pop(key)
            for identity in servers:
                connection = self.manager.connections.get(identity)
                if not connection or not connection.skills_supported:
                    result[identity] = {"supported": False}
                    continue
                try:
                    row = self.manager._server(identity)
                    source = connection.source_binding
                    durable = getattr(connection, "durable_source_binding", source)
                    if row.get("auth") == "oauth" and not connection.account_checked.is_set():
                        raise ValueError("Initial account check is not settled")
                    if row.get("accountBinding") and row.get("account", {}).get("status") != "verified":
                        raise ValueError("Current account needs review")
                except Exception:
                    # One unavailable source cannot prevent an ordinary worker
                    # mounting. Reads and saved-origin enforcement still fail
                    # closed until the source is explicitly ready again.
                    result[identity] = {"supported": False}
                    continue
                token = secrets.token_urlsafe(24)
                self.bindings[token] = {"session": session_id, "native": native, "owner": owner,
                    "server": identity, "configuration": configuration_key(row), "account": account(row),
                    "connection": connection, "connectionSession": connection.session,
                    "generation": secrets.token_urlsafe(24), "source": source,
                    "durableSource": durable}
                result[identity] = {"supported": True, "binding": token,
                    "origin": row.get("url") or "stdio:" + identity}
            return result
        token = args.get("binding")
        bound = self.bindings.get(token)
        if not bound or (bound["owner"], bound["native"], bound["session"]) != (owner, native, session_id):
            raise AppError("This skill source binding belongs to another native session.", 403)
        self.guard(bound)
        if operation == "source":
            if set(args) != {"method", "binding"}:
                raise AppError("Invalid skill source identity request.", 400)
            # Host IPC only: no listing, resource read, reconnect or new binding.
            # Neither credentials nor the disposable access token are returned.
            return {"binding": self.source_binding(bound), "generation": bound["generation"]}
        if operation == "validate":
            entry = args.get("entry")
            from amplifier_module_tool_skills.mcp_skills import parse_entry
            parsed = parse_entry(bound["server"], entry)
            key = (self.source_binding(bound), parsed.uri, parsed.binding)
            known = self.entries.get(key)
            if known is None:
                saved = self.manager.service.db.execute(
                    "SELECT value FROM smart_tool_skill_manifests WHERE source=? AND uri=? AND binding=?", key).fetchone()
                known = json.loads(saved[0]) if saved else None
            if known != parsed.wire() or parsed.binding != args.get("manifestBinding"):
                raise AppError("This skill manifest was not observed on its selected connection.", 409)
            return key[0]
        if operation not in METHODS:
            raise AppError("Unsupported skill source operation.", 400)
        uri = args.get("uri")
        if operation != "list" and (not isinstance(uri, str) or not 1 <= len(uri) <= 8192):
            raise AppError("Choose a bounded skill resource URI.", 400)
        connection = bound["connection"]
        def dispatch_guard():
            self.caller(session_id, transport)
            self.guard(bound)
            if operation == "read" and (
                    type(args.get("authorityRevision")) is not int
                    or self.authority_revisions.get((owner, native)) != args["authorityRevision"]):
                raise AppError("Skill permission changed before this resource was read.", 409)
        options = {"dispatch_guard": dispatch_guard}
        # These public module methods own typed requests and extension gates.
        if operation in {"list", "directory"}:
            options["cursor"] = args.get("cursor")
        positional = () if operation == "list" else (uri,)
        result = await getattr(connection, METHODS[operation])(*positional, **options)
        self.caller(session_id, transport)
        dispatch_guard()
        from amplifier_module_tool_skills.mcp_skills import parse_entry
        if operation in {"list", "get"}:
            entries = result.get("skills", []) if operation == "list" else [result.get("skill")]
            for entry in entries:
                parsed = parse_entry(bound["server"], entry)
                self.remember(token, parsed)
        # Shared Skills transport owns raw-size checks and UTF-8-to-blob
        # normalization; this bridge forwards complete bytes, never a preview.
        return result

    def close(self):
        self.bindings.clear()
        self.entries.clear()
        self.authority_revisions.clear()

    def resource_guard(self, captured, owner, session_id):
        native, revision = captured.get("native"), captured.get("revision")
        def check():
            workers = getattr(self.manager.service.runtime, "workers", {})
            worker = workers.get(session_id)
            if (not worker or worker.get("runtimeOwnerId") != owner
                    or worker["process"].returncode is not None or type(revision) is not int
                    or self.authority_revisions.get((owner, native)) != revision):
                raise AppError("Skill permission changed before resource dispatch.", 409)
        check()
        return check

    async def inspect(self, session_id, identity):
        service = self.manager.service
        result = await service.runtime.control(session_id, "mcp.skills.inspect", {})
        plan = result["plan"]
        server = self.manager._server(identity)
        from .host.mcp_skills import selected
        rows = self.manager.state["skills"].setdefault(session_id, {})
        previous = rows.get(identity, {})
        key = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        record = {"revision": previous.get("revision", 0) + 1,
                  "configurationKey": key, "enabled": identity in selected(plan),
                  "origin": server.get("url") or "stdio:" + identity,
                  "supported": bool(getattr(self.manager.connections.get(identity), "skills_supported", False)),
                  "status": "ready", "entries": previous.get("entries", [])}
        state = result.get("policy") or {}
        active = {(r["server"], r["entry"]["uri"], r["binding"]) for r in state.get("active", [])}
        grants = set(state.get("grants", {}).get("execution", []))
        for entry in record["entries"]:
            entry["loaded"] = (identity, entry["uri"], entry["manifestBinding"]) in active
            entry["executionGranted"] = any(
                json.loads(grant)[:3] == [identity, entry["uri"], entry["manifestBinding"]] for grant in grants)
        await self.manager._change(lambda _: rows.update({identity: record}))
        return record, plan

    async def ui(self, action, args, origin):
        service = self.manager.service
        sid, identity = args["sessionId"], args["id"]
        if origin not in {"ui", "user"}:
            raise AppError("Change skill sources and execution permissions in the conversation's settings.", 403)
        client = service.clients.current.get()
        if not client or service.state.get("selectedSessionId") != sid:
            raise AppError("Open this conversation before changing its skills.", 403)
        if sid not in getattr(service.runtime, "workers", {}):
            raise AppError("Load this conversation's runtime before changing its skill sources.", 409)
        prior = self.manager.state["skills"].get(sid, {}).get(identity)
        if action in {"skillsSource", "skillsGrant"}:
            if prior is None or prior["revision"] != args["expectedRevision"]:
                raise AppError("Refresh this skill source before changing it.", 409)
            expected_key = prior["configurationKey"]
        current, plan = await self.inspect(sid, identity)
        if action in {"skillsSource", "skillsGrant"} and current["configurationKey"] != expected_key:
            raise AppError("The conversation configuration changed. Refresh its skill sources.", 409)
        if action == "skillsSource":
            candidates = [row for row in plan.get("tools", []) if row.get("module") == "tool-skills"]
            if len(candidates) != 1:
                raise AppError("Choose one configured Skills loader before changing its sources.", 409)
            source = {"type": "mcp", "server": identity}
            sources = candidates[0].setdefault("config", {}).setdefault("skills", [])
            sources[:] = [row for row in sources if row != source]
            if args["enabled"]:
                sources.append(source)
            receipt = await service.dispatch("configuration.apply",
                {"id": sid, "config": plan, "whenIdle": True}, origin=origin,
                command_id=hashlib.sha256((args["_commandId"] + ":skills").encode()).hexdigest())
            await self.manager._change(lambda _: current.update(status="applying"))
            return receipt
        if action == "skillsGrant":
            row = next((entry for entry in current["entries"] if entry["uri"] == args["uri"]
                        and entry["manifestBinding"] == args["manifestBinding"]), None)
            if row is None:
                raise AppError("Refresh the skill's current manifest before changing permission.", 409)
            await service.runtime.control(sid, "mcp.skills.grant",
                {"server": identity, "uri": row["uri"], "binding": row["manifestBinding"],
                 "allowed": args["allowed"], "entry": row["_manifest"]})
            return (await self.inspect(sid, identity))[0]
        if action == "skillsDiscover":
            if not current["supported"]:
                await self.manager._change(lambda _: current.update(status="unsupported"))
                return current
            connection = await self.manager._connection(identity)
            server = self.manager._server(identity)
            bound = {"server": identity, "connection": connection,
                     "connectionSession": connection.session,
                     "configuration": configuration_key(server), "account": account(server),
                     "source": connection.source_binding,
                     "durableSource": getattr(connection, "durable_source_binding", connection.source_binding)}
            result = await connection.skills_list(cursor=args.get("cursor"), dispatch_guard=lambda: self.guard(bound))
            self.guard(bound)
            from amplifier_module_tool_skills.mcp_skills import parse_entry
            entries = []
            for value in result["skills"]:
                entry = parse_entry(identity, value)
                self.remember_bound(bound, entry)
                entries.append({"uri": entry.uri, "name": entry.frontmatter["name"],
                    "description": entry.frontmatter["description"], "manifestBinding": entry.binding,
                    "resources": entry.wire()["resources"], "_manifest": entry.wire(),
                    "loaded": False, "executionGranted": False})
            await self.manager._change(lambda _: current.update(entries=entries, nextCursor=result.get("nextCursor"),
                                                                 revision=current["revision"] + 1))
            return current
        return current