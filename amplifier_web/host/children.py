"""Standalone child lifecycle on public Foundation and loop-live mechanisms."""
from __future__ import annotations

import asyncio
import contextvars
import copy
import inspect
from dataclasses import replace
from functools import partial
from pathlib import Path
import uuid

from .model_selection import (
    inherited_selection, child_routing, child_preferences,
    pinned_delegate_input, prepare_default_routing, ProviderSelectionError,
    automatic_default_routing, routing_hooks,
)
from .components import merge_modules, compose_bundles
from amplifier_module_loop_live.host import HostAdapter
from amplifier_module_loop_live.runtime import Input, Runtime
from amplifier_module_loop_live.scope import JOB_CALL

_CHILD_ADMISSION = contextvars.ContextVar("amplifier_unified_child_admission", default=None)

_PERSISTENT = contextvars.ContextVar("amplifier_unified_persistent_child", default=False)
_PREFERENCES_SOURCE = contextvars.ContextVar("amplifier_unified_preferences_source", default=None)
_CALL_ROLE = contextvars.ContextVar("amplifier_unified_call_role", default=None)
_SUBPROCESS_UNSUPPORTED = (
    "Subprocess child sessions are not supported by Amplifier yet. "
    "Use an in-process recipe step (omit spawn_mode: subprocess) or run this recipe in amplifier-app-cli."
)


def _module_id(row):
    return row.get("module") or row.get("id")




def _restrict_child_tools(rows, policies, working_dir, modules):
    """Permission lists are boundaries, not additive configuration lists."""
    writers = [row for row in rows if row.get("module") in modules]
    if not writers and modules != {"tool-image"}:
        return {}
    from .config import expand_environment
    root = Path(working_dir or Path.cwd()).expanduser().resolve()

    def paths(values):
        values = expand_environment(values)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError("File-access paths must be lists of strings.")
        return [((path if path.is_absolute() else root / path).resolve())
                for value in values for path in (Path(value).expanduser(),)]

    restrictions = {}
    for kind in ("read", "write"):
        allowed, denied = f"allowed_{kind}_paths", f"denied_{kind}_paths"
        limits = [paths(policy[allowed]) for policy in policies if allowed in policy
                  and not (kind == "read" and policy[allowed] is None)]
        if limits:
            effective = limits[0]
            for limit in limits[1:]:
                effective = [a if a.is_relative_to(b) else b
                             for a in effective for b in limit
                             if a.is_relative_to(b) or b.is_relative_to(a)]
            restrictions[allowed] = list(dict.fromkeys(str(path) for path in effective))
        if any(denied in policy for policy in policies):
            restrictions[denied] = list(dict.fromkeys(str(path) for policy in policies
                for path in paths(policy.get(denied, []))))
    if any(policy.get("allow_paid") is False for policy in policies):
        restrictions["allow_paid"] = False
    if modules == {"tool-image"} and any(policy.get("routing_blocked") is True for policy in policies):
        restrictions["routing_blocked"] = True
        # Explicit compatibility backends also obey allow_paid. A child must
        # not escape a routing denial by switching to that older dispatch path.
        restrictions["allow_paid"] = False
    # Changing a declaration's instance ID must not bypass the parent boundary.
    for row in writers:
        row.setdefault("config", {}).update(copy.deepcopy(restrictions))
    return restrictions


def child_plan(parent, overlay, *, tool_inheritance=None, hook_inheritance=None, working_dir=None,
               retained_image_tools=None, retained_image_policy=None):
    """Compose immutable agent settings and honor explicit inheritance policies."""
    from amplifier_foundation import deep_merge
    from ..decision_accounts import logical_plan, check_child_sources
    parent, overlay = logical_plan(parent), logical_plan(overlay)
    check_child_sources(parent, overlay)
    agent_filter = overlay.pop("agents", None)
    from ..provider_recording import apply_provider_recording
    # Compose explicit child choices before reapplying host defaults. Otherwise
    # an inherited provenance marker can wrongly claim a child's raw:true.
    apply_provider_recording(parent, enabled=False)
    apply_provider_recording(overlay, enabled=False)
    if isinstance(agent_filter, dict):
        apply_provider_recording({'agents': agent_filter}, enabled=False)
    agents = parent.get("agents", {})
    spawn = parent.get("spawn") or {}
    if retained_image_tools is not None and not isinstance(retained_image_tools, list):
        raise ValueError("Saved child tools must be a list of module declarations.")
    image_policies = [parent.get("_unified_image_policy", {})]
    if retained_image_policy is not None:
        image_policies.append(retained_image_policy)
    if any(not isinstance(policy, dict) for policy in image_policies):
        raise ValueError("Inherited image policy must be a dictionary.")
    for policy in image_policies:
        if any(key in policy and type(policy[key]) is not bool
               for key in ("allow_paid", "routing_blocked")):
            raise ValueError("Inherited image policy flags must be booleans.")
    file_policies = []
    patch_policies = []
    search_configs = []
    for index, rows in enumerate((parent.get("tools", []), spawn.get("tools", []), overlay.get("tools", []),
                                  retained_image_tools or [])):
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("module") == "tool-search":
                search_configs.append(copy.deepcopy(row.get("config", {})))
            if not isinstance(row, dict) or row.get("module") not in {"tool-image", "tool-filesystem", "tool-apply-patch"}:
                continue
            config = row.get("config", {})
            if not isinstance(config, dict):
                raise ValueError("File tool configuration must be dictionaries.")
            policy = {key: copy.deepcopy(value) for key, value in config.items()
                      if key in {"allowed_read_paths", "allowed_write_paths", "denied_read_paths", "denied_write_paths"}}
            if row["module"] == "tool-image":
                if index != 2 or "allow_paid" in config:
                    # Mounted/replacement declarations are disabled unless literally
                    # True. Only an overlay omission means inherit the parent grant.
                    policy["allow_paid"] = config.get("allow_paid") is True
                if config.get("routing_blocked") is True:
                    policy["routing_blocked"] = True
            if row["module"] == "tool-apply-patch":
                patch_policies.append(policy)
            else:
                image_policies.append(policy)
                if row["module"] == "tool-filesystem":
                    file_policies.append(policy)
    if isinstance(spawn.get("tools"), list):
        parent["tools"] = copy.deepcopy(spawn["tools"])
    if spawn.get("exclude_tools"):
        parent["tools"] = [item for item in parent.get("tools", []) if _module_id(item) not in spawn["exclude_tools"]]
    result = deep_merge(parent, overlay)
    for section, policy in (("providers", None), ("tools", tool_inheritance), ("hooks", hook_inheritance)):
        inherited = parent.get(section, [])
        declared = overlay.get(section, [])
        if not isinstance(inherited, list) or not isinstance(declared, list):
            raise ValueError(f"{section} must be a list of module declarations")
        if policy:
            allow = policy.get(f"inherit_{section}")
            exclude = policy.get(f"exclude_{section}", [])
            if allow is not None:
                inherited = [item for item in inherited if _module_id(item) in allow]
            elif exclude:
                inherited = [item for item in inherited if _module_id(item) not in exclude]
            if section == "hooks":
                # Approval/security gate modules are not optional child UI hooks.
                gates = [item for item in parent.get("hooks", []) if any(word in str(_module_id(item)).lower() for word in ("approval", "permission", "security"))]
                inherited = merge_modules(inherited, gates)
        if section == "providers":
            # Foundation merges by legacy id; Rust Core mounts by instance_id.
            # Preserve both aliases so distinct provider instances never collapse.
            for item in inherited + declared:
                if item.get("instance_id") and not item.get("id"):
                    item["id"] = item["instance_id"]
                if item.get("id") and not item.get("instance_id"):
                    item["instance_id"] = item["id"]
        result[section] = merge_modules(inherited, declared)
    if retained_image_tools is not None and not any(
            isinstance(row, dict) and row.get("module") == "tool-image" for row in retained_image_tools):
        result["tools"] = [row for row in result.get("tools", []) if row.get("module") != "tool-image"]
    _restrict_child_tools(result.get("tools", []), file_policies, working_dir, {"tool-filesystem"})
    _restrict_child_tools(result.get("tools", []), [*file_policies, *patch_policies], working_dir, {"tool-apply-patch"})
    # Carry only the effective restrictions, even through an image-free child.
    # Compose from ancestor/saved authority, not an overlay's internal marker.
    # Paths become absolute here so a later child's cwd cannot relocate them.
    result["_unified_image_policy"] = _restrict_child_tools(
        result.get("tools", []), image_policies, working_dir, {"tool-image"})
    from ..read_policy import policy_paths, restrict_search
    for row in result.get("tools", []):
        if row.get("module") == "tool-search":
            row["config"] = restrict_search(row.get("config", {}), files=file_policies,
                searches=search_configs, paths=lambda values: policy_paths(values, working_dir or Path.cwd()))
    if agent_filter == "none":
        result["agents"] = {}
    elif isinstance(agent_filter, list):
        result["agents"] = {key: copy.deepcopy(value) for key, value in agents.items() if key in agent_filter}
    elif isinstance(agent_filter, dict):
        result["agents"] = {**agents, **agent_filter}
    else:
        result["agents"] = copy.deepcopy(agents)
    # A descendant's dictionary roster may add declarations, but cannot restore
    # names removed by an ancestor access selector. Overlay markers are not grants.
    ceiling = parent.get("_unified_agent_ceiling")
    if agent_filter == "none" or isinstance(agent_filter, list):
        ceiling = list(result["agents"]) if ceiling is None else [
            name for name in ceiling if name in result["agents"]]
    result.pop("_unified_agent_ceiling", None)
    if ceiling is not None:
        result["_unified_agent_ceiling"] = copy.deepcopy(ceiling)
        result["agents"] = {name: value for name, value in result["agents"].items() if name in ceiling}
    from ..builtin_behaviors import retire_control_modules
    return copy.deepcopy(retire_control_modules(result))


def _check_retained_image_selection(plan, retained_plan):
    """Refuse a changed image binding, never restore saved provider credentials.

    Restrictions are already intersected by child_plan. The saved mount plan is
    evidence to compare, not authority to replace the current plan. Providers own
    their configuration vocabulary, so compare the whole credential-free config
    for image-bearing providers rather than guess which account fields matter.
    """
    if not isinstance(retained_plan, dict):
        return
    current = [row for row in plan.get("tools", []) if row.get("module") == "tool-image"]
    if not current:
        return  # A current or retained tool exclusion cannot dispatch an image.
    retained = [row for row in retained_plan.get("tools", [])
                if isinstance(row, dict) and row.get("module") == "tool-image"]

    def selections(rows):
        result = []
        for row in rows:
            config = row.get("config", {})
            if not isinstance(config, dict):
                raise ValueError("Saved child image configuration must be a dictionary.")
            result.append({
                "instance": row.get("instance_id") or row.get("id") or row["module"],
                "backend": config.get("backend") or None,
                "model_role": config.get("model_role", "image-gen"),
                "provider_preferences": config.get("provider_preferences"),
                # Explicit built-in compatibility backends bind their model here.
                "builtin": config.get("builtin"),
                "model": config.get("model"),
                "vertexai": config.get("vertexai"),
            })
        return result

    if selections(current) != selections(retained):
        raise ValueError("Saved child image selection has changed; review the image configuration before resuming.")

    from .storage import _SECRET_KEYS
    from ..provider_recording import apply_provider_recording
    from ..runtime_controls import credential_field
    routed = any(not row.get("config", {}).get("backend") for row in current)

    def credential_free(value, *, module=None):
        # Checkpoints preserve host credential markers, while the current plan
        # contains their rebound values. Neither form identifies the account:
        # instance/source and every noncredential setting do. Match the store's
        # legacy secret keys plus the snapshot serializer's field/module rules.
        # Credential rebinding/authorization remains with its existing owner.
        if isinstance(value, dict):
            return {key: credential_free(
                        item, module=value.get("module") if key == "config" else None)
                    for key, item in value.items()
                    if key.lower() not in _SECRET_KEYS and not credential_field(key, module=module)}
        if isinstance(value, list):
            return [credential_free(item) for item in value]
        return value

    def bindings(value):
        # Normalize host-added recording defaults and id aliases without changing
        # either plan. Credential stripping matches SessionStore's saved evidence.
        # Main saves logical decision accounts but mounts them as hooks. Use the
        # same validated projection on both sides; those accounts are not image
        # providers and their restoration must not reorder the image comparison.
        from ..decision_accounts import DecisionAccounts
        value = DecisionAccounts(value, None, lambda module, source: source).plan
        value = copy.deepcopy({"providers": value.get("providers", [])})
        apply_provider_recording(value, enabled=False)
        result = []
        for row in value["providers"]:
            config = row.get("config", {})
            if not routed and "image_generation" not in config:
                continue
            result.append({
                "module": row["module"],
                "instance": row.get("instance_id") or row.get("id") or row["module"],
                "source": row.get("source"),
                "enabled": row.get("enabled", True),
                "config": credential_free({key: item for key, item in config.items()
                                          if key not in {"raw", "raw_debug"}}, module=row["module"]),
            })
        return result

    # Routed images may use any mounted provider. Legacy backends depend on the
    # nested image_generation declaration and its exact provider instance/source.
    if bindings(plan) != bindings(retained_plan):
        raise ValueError("Saved child image provider binding has changed; review the image configuration before resuming.")


def _dispatch(coordinator):
    return (getattr(coordinator, "_tool_dispatch_contexts", {}).get(asyncio.current_task())
            or getattr(coordinator, "_tool_dispatch_context", {}) or {})


from ..execution_suspension import child_workspace as _child_workspace, cancel_saved_children


class _ChildPaused(BaseException):
    """A per-run receipt created only after native child teardown completed."""
    def __init__(self, owner):
        self.owner = owner


class _ChildExecution:
    """Keep a proved native pause with its child owner across Core's string return.

    Core still owns session.execute and its prompt/start/cancellation lifecycle.
    Only this invocation's acknowledged checkpoint may cross that boundary as
    a private return; Children consumes it before publishing any completion.
    """
    def __init__(self, orchestrator, owner):
        self.orchestrator, self.owner = orchestrator, owner
        self.suspended = None

    def __getattr__(self, name):
        return getattr(self.orchestrator, name)

    def check(self, frame):
        record = self.owner.current()
        if (not self.owner.requested() or not record or record["state"] != "checkpointed"
                or record["epoch"] != self.owner.runtime.pause_epoch
                or self.owner.acknowledged != frame or record["frame"] != frame):
            raise ValueError("Child did not acknowledge this invocation's native pause")

    async def execute(self, *args, **kwargs):
        from amplifier_module_loop_streaming.suspension import ExecutionSuspended
        from ..execution_suspension import exact
        try:
            return await self.orchestrator.execute(*args, **kwargs)
        except ExecutionSuspended as suspended:
            self.check(suspended.continuation)
            self.suspended = exact(suspended.continuation)
            return ""  # Private Core return; never a delegate result or model message.


class _ChildSuspension:
    def __init__(self, parent_owner, identity, binding, workspace, held, guard, checkpoint, options, assignment):
        from ..execution_suspension import exact, read
        self.parent_owner, self.identity = parent_owner, identity
        self.home, self.binding = parent_owner.home, parent_owner.binding
        self.runtime = parent_owner.runtime
        self.stop_revision = parent_owner.stop_revision
        self.interruption_revision = parent_owner.interruption_revision
        self.delegation, self.workspace = exact(binding), str(workspace)
        self.options = exact(options)
        self.assignment = exact(assignment)
        self.held, self.guard, self.history_checkpoint = held, guard, checkpoint
        self.record = read(self.home, identity)
        self.acknowledged = None
        self.torn_down = False

    def check_writer(self):
        self.parent_owner.check_writer()
        self.held.check()
        self.guard.check()

    def check(self):
        self.parent_owner.check()
        self.check_writer()

    def current(self):
        from ..execution_suspension import read, retained
        self.check()
        record = read(self.home, self.identity)
        if record != self.record:
            raise ValueError("Saved child execution changed")
        if retained(record) and (record.get("kind") != "child" or record["runtime"] != self.binding
                or record["delegation"] != self.delegation or record["workspace"] != self.workspace
                or record["interruptionRevision"] != self.stop_revision):
            raise ValueError("Saved child execution authority changed")
        return record

    def store(self, record, *, cancelling=False):
        from ..execution_suspension import exact, save
        save(self.home, self.identity, record, self.check_writer if cancelling else self.check)
        self.record = exact(record)

    def requested(self):
        return self.parent_owner.requested()

    def _pause_record(self):
        from ..execution_suspension import child_references, retained
        previous = self.current()
        epoch = self.runtime.pause_epoch
        if not epoch or not self.requested():
            raise ValueError("The child checkpoint has no current parent pause")
        if previous and previous["epoch"] != epoch and retained(previous) and previous["state"] != "claimed":
            raise ValueError("The child's earlier pause has not been consumed")
        # Anchor the entire chain before a descendant publishes its frame.
        self.parent_owner.register_child({"sessionId": self.identity, "workspace": self.workspace,
                                          "delegation": self.delegation})
        if previous and previous["epoch"] == epoch:
            child_references(previous)
            return previous
        self.store({"version": 1, "kind": "child", "state": "requested",
                    "sessionId": self.identity, "epoch": epoch,
                    "revision": (previous or {}).get("revision", 0) + 1,
                    "interruptionRevision": self.stop_revision, "runtime": self.binding,
                    "delegation": self.delegation, "workspace": self.workspace,
                    "options": self.options, "assignment": self.assignment, "children": []})
        return self.record

    def register_child(self, reference):
        from ..execution_suspension import with_child
        record = self._pause_record()
        updated = with_child(record, reference)
        if updated is not record:
            self.store(updated)

    async def checkpoint(self, frame):
        from ..execution_suspension import exact
        from amplifier_module_loop_streaming.suspension import fingerprint
        self._pause_record()
        frame = exact(frame)
        messages = await self.history_checkpoint("paused")
        current = self.current()
        if messages is None or frame.get("history") != fingerprint(messages):
            raise ValueError("Saved child history does not match its continuation")
        self.store({**current, "state": "checkpointed", "frame": frame,
                    "revision": current["revision"] + 1})
        self.acknowledged = exact(frame)
        return True

    async def claim(self, frame):
        record = self.current()
        if not record or record["state"] != "paused" or record["frame"] != frame:
            raise ValueError("The child continuation was consumed or changed")
        self.store({**record, "state": "claimed", "revision": record["revision"] + 1})
        return True

    def paused(self, frame):
        record = self.current()
        if not self.torn_down or self.acknowledged != frame or not record or record["frame"] != frame:
            raise ValueError("Child teardown or checkpoint was not acknowledged")
        self.store({**record, "state": "paused", "revision": record["revision"] + 1})

    def finish(self, state):
        from ..execution_suspension import read, retained
        self.check_writer()
        record = read(self.home, self.identity)
        if record != self.record:
            raise ValueError("Saved child execution changed before settlement")
        if retained(record):
            self.store({**record, "state": state, "resumeAfterHandoff": False,
                        "revision": record["revision"] + 1}, cancelling=True)


class _ChildCapture:
    def __init__(self, children, parent):
        self.children, self.parent = children, parent

    def capture(self, error, delegation):
        from ..execution_suspension import read, exact
        from amplifier_module_loop_streaming.suspension import ToolExecutionSuspended
        if not isinstance(error, _ChildPaused):
            return None
        owner = error.owner
        parent_owner = self.parent.coordinator.get_capability("web.execution.suspension")
        if owner.parent_owner is not parent_owner or not owner.torn_down:
            raise ValueError("Child suspension belongs to another native owner")
        parent_owner.check()
        record = read(owner.home, owner.identity)
        if (record != owner.record or record["state"] != "paused"
                or any(delegation.get(key) != value for key, value in owner.delegation.items())
                or _dispatch(self.parent.coordinator).get("tool_call_id") != owner.delegation["tool_call_id"]):
            raise ValueError("Child suspension does not belong to this original call")
        return ToolExecutionSuspended({"version": 1, "kind": "delegate", "delegation": exact(delegation),
            "child": {"sessionId": owner.identity, "frameId": record["frame"]["id"], "epoch": record["epoch"]}})


class StandaloneHostAdapter(HostAdapter):
    def __init__(self, registry=None):
        self.registry = registry

    async def prepare_execution(self, loop, coordinator, providers):
        if coordinator and coordinator.get_capability("live.child_mode") == "finite":
            return None, providers, coordinator.session_id
        if coordinator:
            from ..native_provider import install_native
            providers = await install_native(loop, coordinator, providers)
        return coordinator.get_capability("live.runtime") if coordinator else None, providers, None

    def finite_finished(self, scope, coordinator, status, result=""):
        if scope and self.registry:
            self.registry.finished(scope, status, result)


class Children:
    def __init__(self, root, store, approvals, host_adapter=None):
        self.root = root
        self.store = store
        self.approvals = approvals
        self.rows = {}
        self.admissions = {}
        self.admission_gate = None
        self.prepared = {}
        self.sessions = {}
        self.host_adapter = host_adapter or StandaloneHostAdapter(self)
        self.host_adapter.registry = self

    @staticmethod
    def _public(row):
        return {key: copy.deepcopy(value) for key, value in row.items() if not key.startswith("_") and key not in {"runtime", "task"}}

    def snapshot(self):
        return [self._public(row) for row in self.rows.values()]

    def assert_settled(self, parent_session_id):
        descendants = {parent_session_id}
        for _ in range(len(self.rows) + 1):
            found = {identity for identity, row in self.rows.items() if row["parentSessionId"] in descendants}
            if found <= descendants:
                break
            descendants.update(found)
        if (any(row["parentSessionId"] in descendants for row in self.admissions.values())
                or any((row.get("task") and not row["task"].done()) or row.get("_teardownUnconfirmed")
                       for identity, row in self.rows.items() if identity in descendants)):
            raise ValueError("An owned child has not confirmed teardown")

    def _emit(self, row, event=None):
        payload = self._public(row)
        if event:
            payload["event"] = event
        self.root.inbox.put_nowait(("child_event", payload))

    def finished(self, identity, status, result=""):
        row = self.rows.get(identity)
        if not row:
            return
        report = str(result)[-20000:]
        if report and (report != row.get("report") or not row.get("reportId")):
            row.update(report=report, reportId=str(uuid.uuid4()), reports=row.get("reports", 0) + 1, reportSourceChars=len(str(result)), reportTruncated=len(str(result)) > 20000, reportWindow="tail")
        row["status"] = status
        if row.get("runtime"):
            row["runtime"].closed = True
        # Finite delegate results already return through the original tool/job
        # receipt. A second lifecycle observation would make the manager answer
        # the same result twice. Still publish UI status without another turn.
        self._emit(row, "session.closed" if row.get("persistent") else "execution.finished")

    def _runtime(self, row):
        def observe(event):
            kind = event["type"]
            if kind == "session.ready":
                row.update(status="running", steering=event.get("steering"), native=event.get("native", False))
            elif kind == "input.delivered":
                row["status"] = "running"
            elif kind == "session.idle":
                row.update(status="idle", report=event.get("text", "")[-20000:], reportId=str(uuid.uuid4()), reports=row["reports"] + 1, reportSourceChars=len(event.get("text", "")), reportTruncated=len(event.get("text", "")) > 20000, reportWindow="tail")
                self.root.inbox.put_nowait(("child_report", self._public(row)))
            elif kind == "session.closed":
                row["status"] = event.get("status", "interrupted")
            if kind in {"session.ready", "input.delivered", "session.idle", "session.closed", "steering.accepted", "steering.deferred"}:
                self._emit(row, kind)
        return Runtime(row["sessionId"], observer=observe, max_input_chars=200000)

    async def install(self, session, prepared):
        from .prompt_events import install
        install(session.coordinator)
        from .mentions import install as install_mentions
        install_mentions(session.coordinator)
        self.prepared[session.session_id] = prepared
        self.sessions[session.session_id] = session
        coordinator = session.coordinator
        from .approvals import Approvals
        coordinator.register_capability("approval.interactive",
            isinstance(self.approvals, Approvals) and self.approvals.interactive)
        coordinator.register_capability("session.spawn", self.spawn)
        async def resume(sub_session_id, instruction, parent_session=None, provider_preferences=None, model_role=None):
            return await self.resume(sub_session_id, instruction, parent_session or session, provider_preferences, model_role)
        coordinator.register_capability("session.resume", resume)
        coordinator.register_capability("session.suspension", _ChildCapture(self, session))
        coordinator.register_capability("session.execution_resume", partial(self.resume_execution, parent_session=session))
        coordinator.register_capability("session.cancel", partial(self.cancel_execution, parent_session=session))
        coordinator.register_capability("live.children", self)
        coordinator.register_capability("live.host", self.host_adapter)
        delegate = (coordinator.get("tools") or {}).get("delegate")
        if delegate and not isinstance(delegate, PersistentDelegate):
            from .media import registration_coordinator
            registration = registration_coordinator(coordinator)
            wrapped = PersistentDelegate(delegate, self, coordinator)
            if registration is coordinator:
                await coordinator.mount("tools", wrapped, name="delegate")
            else:
                # Keep this existing root-host wrapper attached to the actual
                # configured delegate occurrence before saved-settings setup.
                await registration.mount_adapter("tools", wrapped, previous=delegate, name="delegate")
            await registration.mount("tools", WorkerControl(self), name="live_worker")

    async def spawn(self, agent_name, instruction, parent_session, agent_configs=None, sub_session_id=None,
                    tool_inheritance=None, hook_inheritance=None, orchestrator_config=None,
                    parent_messages=None, provider_preferences=None, self_delegation_depth=0,
                    session_metadata=None, use_subprocess=False, **kwargs):
        if kwargs:
            raise ValueError("Unsupported child session options: " + ", ".join(kwargs))
        # Community recipes always supply this flag, including False. Keep
        # ordinary children on the existing approval/checkpoint/live-host path.
        if not isinstance(use_subprocess, bool):
            raise ValueError("use_subprocess must be a boolean")
        if use_subprocess:
            raise ValueError(_SUBPROCESS_UNSUPPORTED)
        configs = agent_configs or parent_session.coordinator.config.get("agents", {})
        ceiling = parent_session.coordinator.config.get("_unified_agent_ceiling")
        if agent_name != "self" and ceiling is not None and agent_name not in ceiling:
            raise ValueError(f"Agent is outside the inherited access ceiling: {agent_name}")
        if agent_name == "self":
            overlay = {}
        elif agent_name in configs and isinstance(configs[agent_name], dict):
            overlay = copy.deepcopy(configs[agent_name])
        else:
            raise ValueError(f"Unknown agent: {agent_name}")
        identity = sub_session_id or str(uuid.uuid4())
        return await self._execute(identity, instruction, parent_session, agent_name, overlay,
            tool_inheritance=tool_inheritance, hook_inheritance=hook_inheritance,
            orchestrator_config=orchestrator_config, parent_messages=parent_messages,
            provider_preferences=provider_preferences, self_delegation_depth=self_delegation_depth,
            session_metadata=session_metadata)

    async def resume(self, sub_session_id, instruction, parent_session, provider_preferences=None, model_role=None):
        if sub_session_id in self.rows and self.rows[sub_session_id].get("status") in {"starting", "running", "idle", "stopping"}:
            raise ValueError("This child is already active; use live_worker to message or steer it")
        saved = self.store.load(sub_session_id) or self.store.import_cli(sub_session_id)
        if not saved:
            raise FileNotFoundError("No saved child session exists with this ID")
        messages, metadata = saved
        actual_parent = metadata.get("parent_id") or metadata.get("parent_session_id")
        if actual_parent and actual_parent != parent_session.session_id:
            raise ValueError("This saved session belongs to a different parent")
        ceiling = getattr(getattr(parent_session, "coordinator", None), "config", {}).get("_unified_agent_ceiling")
        agent = metadata.get("agent_name", "resumed")
        if agent != "self" and ceiling is not None and agent not in ceiling:
            raise ValueError(f"Agent is outside the inherited access ceiling: {agent}")
        overlay = copy.deepcopy(metadata.get("agent_overlay", {}))
        if model_role is not None:
            overlay["model_role"] = model_role
        retained_preferences = metadata.get("provider_preferences")
        if model_role is not None and metadata.get("preferences_source") == "role":
            retained_preferences = None
        call_role = _CALL_ROLE.get()
        from_delegate = call_role is not None and call_role[0] is parent_session.coordinator
        call_source = _PREFERENCES_SOURCE.get() if from_delegate else None
        if (model_role is not None and (not from_delegate or call_source == "role")
                and metadata.get("preferences_source") == "default_fallback"):
            # An actual new role request replaces a derived fallback just as it
            # replaces derived preferences. A delegate replaying its cached role
            # on ordinary resume is not a new request.
            metadata = {**metadata, "preferences_source": "role"}
            metadata.pop("effective_selection", None)
        if call_source == "role" and (
                (metadata.get("preferences_source") == "explicit" and retained_preferences)
                or overlay.get("provider_preferences") or overlay.get("providers")):
            # The delegate may already have resolved its call role. That derived
            # list still cannot override a saved explicit pin/provider declaration.
            provider_preferences = None
        if provider_preferences:
            source = (call_source or metadata.get("preferences_source", "explicit")) if from_delegate else "explicit"
            metadata = {**metadata, "preferences_source": source}
        return await self._execute(sub_session_id, instruction, parent_session,
            metadata.get("agent_name", "resumed"), overlay, provider_preferences=provider_preferences or retained_preferences,
            parent_messages=messages, resumed=True, session_metadata=metadata)

    async def resume_execution(self, continuation, *, parent_session):
        from ..execution_suspension import read
        parent_owner = parent_session.coordinator.get_capability("web.execution.suspension")
        if parent_owner is None:
            raise ValueError("The original child suspension owner is unavailable")
        parent_owner.check()
        delegation, reference = continuation.get("delegation", {}), continuation.get("child", {})
        identity = delegation.get("child_session_id")
        if (continuation.get("version") != 1 or continuation.get("kind") != "delegate"
                or delegation.get("parent_session_id") != parent_session.session_id
                or delegation.get("tool_call_id") != _dispatch(parent_session.coordinator).get("tool_call_id")
                or not identity or reference.get("sessionId") != identity):
            raise ValueError("Child continuation does not belong to this original call")
        record = read(parent_owner.home, identity)
        if (not record or record.get("kind") != "child" or record["state"] != "paused"
                or record["runtime"] != parent_owner.binding
                or record["interruptionRevision"] != parent_owner.stop_revision
                or record["epoch"] != reference.get("epoch")
                or record["frame"].get("id") != reference.get("frameId")
                or any(delegation.get(key) != value for key, value in record["delegation"].items())):
            raise ValueError("Saved child continuation was changed or consumed")
        saved = self.store.load(identity)
        if not saved:
            raise ValueError("Saved native child history is unavailable")
        messages, metadata = saved
        agent = metadata.get("agent_name")
        ceiling = parent_session.coordinator.config.get("_unified_agent_ceiling")
        if (metadata.get("parent_id") != parent_session.session_id
                or metadata.get("tool_call_id") != delegation["tool_call_id"]
                or metadata.get("persistent") or not agent
                or agent != "self" and ceiling is not None and agent not in ceiling):
            raise ValueError("Saved child access or original call changed")
        options = record.get("options")
        if not isinstance(options, dict) or set(options) != {
                "tool_inheritance", "hook_inheritance", "orchestrator_config", "self_delegation_depth"}:
            raise ValueError("Saved child preparation options are unavailable")
        return await self._execute(identity, None, parent_session, agent,
            copy.deepcopy(metadata.get("agent_overlay", {})), resumed=True,
            session_metadata=metadata, parent_messages=messages,
            provider_preferences=metadata.get("provider_preferences"), native_record=record, **options)

    async def cancel_execution(self, *, session_id, parent_session):
        from ..execution_suspension import read, retained, save
        from amplifier_foundation.session.shared_state import SharedSessionStore
        parent_owner = parent_session.coordinator.get_capability("web.execution.suspension")
        if parent_owner is None:
            return False
        parent_owner.check_writer()  # Stop may already have invalidated the parent frame.
        call_id = _dispatch(parent_session.coordinator).get("tool_call_id")
        row = self.rows.get(session_id)
        was_active = False
        if row and row.get("task") and not row["task"].done():
            if (row["parentSessionId"] != parent_session.session_id or row["callId"] != call_id
                    or row["task"] is asyncio.current_task()):
                return False
            was_active = True
            row["task"].cancel()
            await asyncio.gather(row["task"], return_exceptions=True)
            parent_owner.check_writer()
            if row.get("_teardownUnconfirmed") or row.get("task"):
                return False
        if row and row.get("_teardownUnconfirmed"):
            return False
        record = read(parent_owner.home, session_id)
        if record is None:
            return was_active and row["status"] == "cancelled"
        if (not record or record.get("kind") != "child" or record["runtime"] != parent_owner.binding
                or record["delegation"]["parent_session_id"] != parent_session.session_id
                or record["delegation"]["tool_call_id"] != call_id):
            return False
        held = await SharedSessionStore(_child_workspace(record), session_id).acquire_async(app="amplifier-unified")
        try:
            def check():
                parent_owner.check_writer()
                held.check()
            check()
            if read(parent_owner.home, session_id) != record:
                return False
            await cancel_saved_children(parent_owner.home, session_id, check)
            if retained(record):
                save(parent_owner.home, session_id, {**record, "state": "cancelled", "resumeAfterHandoff": False,
                     "revision": record["revision"] + 1}, check)
            elif record["state"] != "cancelled":
                return False
        finally:
            held.release()
        if row:
            self.finished(session_id, "cancelled")
        return True

    async def _execute(self, identity, instruction, parent, agent, overlay, **kwargs):
        # Capture before preparation's first await. A checkout move must retain
        # existing preparation too, not just children that already have UI rows.
        dispatch = _dispatch(parent.coordinator)
        call_id = JOB_CALL.get() or dispatch.get("tool_call_id") or (
            (kwargs.get("session_metadata") or {}).get("tool_call_id") if not kwargs.get("resumed") else None)
        entry = {"sessionId": identity, "parentSessionId": parent.session_id,
                 "callId": call_id, "parallelGroupId": dispatch.get("parallel_group_id"),
                 "runId": str(uuid.uuid4()), "task": asyncio.current_task()}
        if self.admission_gate:
            self.admission_gate(entry)
        self.admissions[entry["runId"]] = entry
        token = _CHILD_ADMISSION.set((self, entry))
        held = None
        try:
            owner = parent.coordinator.get_capability("web.execution.suspension")
            native_record = kwargs.get("native_record")
            if owner is None and native_record is not None:
                raise ValueError("The native child continuation has no current owner")
            # Capture the invoking assignment synchronously before any await
            # (including native writer acquisition or provider setup) can
            # observe a finished or newer parent generation. The bound installer
            # never recaptures it.
            capture_access = parent.coordinator.get_capability("web.app_access.install")
            assignment = install_access = None
            if native_record is not None and native_record.get("assignment") is not None and not capture_access:
                raise ValueError("The original child app-access owner is unavailable")
            if capture_access:
                if native_record is not None:
                    from ..execution_suspension import child_assignment
                    assignment, install_access = capture_access(child_assignment(native_record.get("assignment")))
                else:
                    assignment, install_access = capture_access()
            if owner is not None and not _PERSISTENT.get() and call_id:
                from ..execution_suspension import read, retained
                from amplifier_foundation.session.shared_state import SharedSessionStore
                from amplifier_foundation.session.transcript_guard import NativeTranscriptGuard
                owner.check()
                workspace = Path(parent.coordinator.get_capability("web.history_workspace")
                                 or parent.coordinator.get_capability("session.working_dir") or Path.cwd()).resolve(strict=True)
                held = await SharedSessionStore(workspace, identity).acquire_async(app="amplifier-unified")
                owner.check()
                saved = read(owner.home, identity)
                guard = NativeTranscriptGuard(self.store.directory(identity) / "transcript.jsonl")
                if native_record is not None:
                    if (saved != native_record or _child_workspace(saved) != workspace
                            or self.store.load(identity) != (kwargs.get("parent_messages"), kwargs.get("session_metadata"))):
                        raise ValueError("Saved child changed while acquiring native ownership")
                elif retained(saved):
                    raise ValueError("A saved child execution requires its original continuation")
                guard.check()
                kwargs["native_owner"] = (owner, held, guard, workspace)
            elif native_record is not None:
                raise ValueError("The native child continuation has no current owner")
            return await self._execute_admitted(identity, instruction, parent, agent, overlay,
                                                admission=entry, captured_access=(assignment, install_access), **kwargs)
        finally:
            if held is not None:
                held.release()
            self.admissions.pop(entry["runId"], None)
            _CHILD_ADMISSION.reset(token)

    async def _execute_admitted(self, identity, instruction, parent, agent, overlay, *, admission,
                       captured_access=(None, None), tool_inheritance=None,
                       hook_inheritance=None, orchestrator_config=None, parent_messages=None,
                       provider_preferences=None, self_delegation_depth=0, session_metadata=None, resumed=False,
                       native_record=None, native_owner=None):
        assignment, install_access = captured_access
        skills_parent = parent.coordinator.get_capability("web.mcp_skills.installer")
        from .mcp_skills import inherits_context
        session_metadata = copy.deepcopy(session_metadata or {})
        context_inherited = inherits_context(
            skills_parent, parent_messages, session_metadata, resumed=resumed)
        session_metadata["context_inherited"] = context_inherited
        skills_installer = skills_parent.child(inherit=context_inherited) if skills_parent else None
        from amplifier_foundation import Bundle, ProviderPreference, apply_provider_preferences_with_resolution
        from amplifier_core import HookResult
        if identity in self.rows and self.rows[identity].get("_computerCleanup") is not None:
            raise ValueError("The child's computer cleanup is unconfirmed; this identity cannot resume")
        if identity in self.rows and self.rows[identity].get("task") and not self.rows[identity]["task"].done():
            raise ValueError("A child with this identity is already active")
        prepared = self.prepared.get(parent.session_id)
        if prepared is None:
            raise RuntimeError("Parent bundle is not attached to the standalone host")
        call_role = _CALL_ROLE.get()
        call_source = (_PREFERENCES_SOURCE.get()
                       if call_role and call_role[0] is parent.coordinator else None)
        if call_role and call_role[0] is parent.coordinator and call_role[1]:
            # Delegate resolves call roles before spawn and can pass None for
            # an empty route. Retain that role so it cannot look unspecified,
            # fall back under an explicit matrix, or resolve the agent's old role.
            overlay = {**overlay, "model_role": call_role[1]}
        working_dir = getattr(parent.coordinator, "get_capability", lambda _: None)("session.working_dir")
        cwd = Path(working_dir or Path.cwd())
        retained_plan = (session_metadata or {}).get("mount_plan") if resumed else None
        retained_image_policy = retained_plan.get("_unified_image_policy", {}) if isinstance(retained_plan, dict) else {}
        if not isinstance(retained_image_policy, dict):
            raise ValueError("Saved child image policy must be a dictionary.")
        plan = child_plan(parent.coordinator.config, overlay, tool_inheritance=tool_inheritance,
                          hook_inheritance=hook_inheritance, working_dir=cwd,
                          retained_image_tools=retained_plan.get("tools", []) if isinstance(retained_plan, dict) else None,
                          retained_image_policy=retained_image_policy)
        if isinstance(retained_plan, dict):
            from ..decision_accounts import restore_child_accounts
            current_overlay = parent.coordinator.config.get("agents", {}).get(agent, {}) if agent != "self" else {}
            authorized = child_plan(parent.coordinator.config, current_overlay, working_dir=cwd)
            plan = restore_child_accounts(plan, retained_plan, authorized)
        components = getattr(getattr(prepared, "bundle", None), "_host_components", None)
        if components is not None:
            # Late and resumed overlays follow the same supported-loop policy
            # as declared agents; custom child orchestrators remain untouched.
            if ('loop-live' in components.installed and plan.get('session', {}).get('orchestrator', {}).get('module')
                    in {'loop-live', 'loop-streaming'}):
                from .session import live_plan
                plan, _ = live_plan(plan)
            plan = components.normalize(plan)
        # Never silently run an agent requesting process isolation in-process.
        if plan.get("spawn_mode") == "subprocess":
            raise ValueError(_SUBPROCESS_UNSUPPORTED)
        self.store.directory(identity)
        while len(self.rows) >= 256 and identity not in self.rows:
            oldest = next((key for key, value in self.rows.items()
                           if value["status"] in {"completed", "cancelled", "error", "interrupted"}
                           and value.get("_computerCleanup") is None
                           and (not value.get("task") or value["task"].done())), None)
            if oldest is None:
                raise RuntimeError("The active worker limit has been reached")
            del self.rows[oldest]
        if orchestrator_config:
            session_config = plan.setdefault("session", {})
            orchestrator = session_config.setdefault("orchestrator", {})
            if not isinstance(orchestrator, dict):
                raise ValueError("Agent orchestrator must be configured as a module declaration")
            orchestrator.setdefault("config", {}).update(copy.deepcopy(orchestrator_config))
        routing_policy = parent.coordinator.get_capability("web.default_routing_policy") is True
        routing_saved = session_metadata if resumed else None
        automatic_routing = routing_policy and automatic_default_routing(
            parent.coordinator, overlay, saved=routing_saved)
        preferences_source = ((None if resumed else call_source)
                              or ((session_metadata or {}).get("preferences_source", "explicit")
                                  if provider_preferences else
                                  "explicit" if overlay.get("provider_preferences") else "role"))
        if routing_policy:
            if not provider_preferences and not overlay.get("provider_preferences") and overlay.get("providers"):
                from .model_selection import prioritize_agent_providers
                plan = prioritize_agent_providers(plan, overlay["providers"])
            provider_preferences = await child_preferences(
                parent.coordinator, overlay, provider_preferences, saved=routing_saved)
            # The child selection below is authoritative. Do not retain a parent
            # role or an old agent pin for a lifecycle hook to reapply afterward.
            plan.pop("provider_preferences", None)
            plan.pop("model_role", None)
        preferences = [ProviderPreference.from_dict(p) if isinstance(p, dict) else p for p in provider_preferences or []]
        default_fallback = bool(automatic_routing and overlay.get("model_role")
                                and not preferences and not overlay.get("providers"))
        selection = inherited_selection(parent, overlay, preferences, session_metadata,
                                        default_fallback=default_fallback)
        if default_fallback:
            preferences_source = "default_fallback"
        from ..provider_recording import apply_provider_recording, install_request_redaction
        parent_isolation = parent.coordinator.get_capability("web.provider_isolation")
        preference_resolution = []
        if preferences:
            apply_provider_recording(plan, enabled=False)
            selected_plan = await apply_provider_preferences_with_resolution(
                plan, preferences, parent.coordinator, diagnostics=preference_resolution)
            if (routing_policy and selected_plan is plan or parent_isolation is not None
                    and (not preference_resolution or not preference_resolution[-1].resolved_model
                         or not preference_resolution[-1].provider)):
                raise ProviderSelectionError("No requested child provider/model is available; no default was substituted.")
            plan = selected_plan
        apply_provider_recording(plan)
        overlay_bundle = Bundle.from_dict({key: value for key, value in overlay.items() if key != "agents"}, base_path=prepared.bundle.base_path)
        overlay_bundle.instruction = overlay.get("instruction") or (overlay.get("system") or {}).get("instruction")
        effective = compose_bundles(prepared.bundle, overlay_bundle)
        # Preserve the qualified file boundaries in the prepared bundle as well
        # as its mount plan, including child tool-inheritance exclusions.
        file_modules = {"tool-image", "tool-filesystem", "tool-apply-patch", "tool-search"}
        effective.tools = [row for row in effective.tools if row.get("module") not in file_modules]
        effective.tools.extend(copy.deepcopy(row) for row in plan.get("tools", [])
                               if row.get("module") in file_modules)
        effective.agents = copy.deepcopy(plan.get("agents", {}))
        from .session import _retire_control_plan
        effective = _retire_control_plan(effective)
        if components is not None:
            components.apply(effective)
        child_prepared = replace(prepared, mount_plan=plan, bundle=effective)
        isolation = None
        if parent_isolation is not None:
            from ..provider_isolation import ProviderIsolation
            from ..provider_environment import materialize_bundle_providers
            from types import SimpleNamespace
            isolation = ProviderIsolation()
            isolation.preparation = copy.deepcopy(parent_isolation.preparation)
            # Validate this child's effective declaration, not a stale parent
            # outcome. An explicit repair may differ even for the same account.
            await materialize_bundle_providers(
                SimpleNamespace(providers=plan.get("providers", []), agents=plan.get("agents", {})),
                child_prepared, isolation=isolation)
        from ..decision_accounts import DecisionAccounts, AccountResolver
        decision_accounts = DecisionAccounts(child_prepared.mount_plan, isolation, lambda module, source: source)
        child_prepared.mount_plan = decision_accounts.plan
        if decision_accounts.aliases:
            child_prepared.resolver = AccountResolver(child_prepared.resolver, decision_accounts.aliases)
        # Compare the final effective binding, including late provider environment
        # expansion. Saved declarations never restore credentials or authorize a
        # changed endpoint. Refusal still precedes child creation and publication.
        _check_retained_image_selection(child_prepared.mount_plan, retained_plan)
        persistent = _PERSISTENT.get()
        call_id = admission["callId"]
        row = {"sessionId": identity, "parentSessionId": parent.session_id, "callId": call_id, "runId": admission["runId"],
               "agent": agent, "status": "starting", "persistent": persistent, "report": "", "reports": 0,
               "routing": child_routing(parent, overlay, preferences, selection,
                                        preferences_source=preferences_source if routing_policy else None),
               "task": asyncio.current_task()}
        self.rows[identity] = row
        self._emit(row)
        child = None
        ledger = None
        unregister = None
        from ..provider_environment import credential_bindings
        metadata = {**(session_metadata or {}), "parent_id": parent.session_id, "agent_name": agent,
                    "tool_call_id": call_id,
                    "agent_overlay": copy.deepcopy(overlay), "workspace": str(cwd), "persistent": persistent,
                    "provider_preferences": [p.to_dict() for p in preferences],
                    "preferences_source": preferences_source, "mount_plan": credential_bindings(plan),
                    "automatic_default_routing": bool(
                        automatic_routing and routing_hooks(plan) == routing_hooks(parent.coordinator.config))}
        if selection:
            metadata["effective_selection"] = selection
        else:
            # SessionStore merges metadata: omission would resurrect a prior
            # fallback snapshot after an explicit/role selection replaced it.
            metadata["effective_selection"] = None
        continuity = None
        child_suspension = None
        suspended_frame = None
        terminal_state = None
        checkpoint_ready = False
        async def checkpoint(status=None):
            # Setup callbacks and failure handling can run before saved history
            # is fully restored. Never publish that empty or partial context.
            if not child or not checkpoint_ready:
                return
            context = child.coordinator.get("context")
            messages = await context.get_messages() if context else []
            if native_owner:
                native_owner[0].check_writer()
                native_owner[1].check()
                native_owner[2].check()
            saved_rows = self.store.save(identity, messages, {**metadata, "status": status or row["status"]},
                                         preserve_system=status == "paused")
            if native_owner:
                native_owner[2].saved()
            if continuity:
                continuity.save()
            return saved_rows
        completion = {}
        async def completed(event, data):
            completion.update(data)
            return HookResult()
        from amplifier_module_loop_streaming.suspension import ExecutionSuspended
        try:
            from .initialization import initialization_hooks
            routing = (partial(prepare_default_routing, automatic=metadata["automatic_default_routing"])
                       if routing_policy else None)
            def retain_child(constructing):
                nonlocal child
                child = constructing
            initialization = initialization_hooks(isolation=isolation, decision_accounts=decision_accounts,
                                                  routing=routing, retain=retain_child,
                                                  providers=child_prepared.mount_plan.get("providers", []),
                                                  hooks=child_prepared.mount_plan.get("hooks", []),
                                                  mcp_skills=skills_installer.install if skills_installer else None)
            from ..module_failures import ConfiguredModuleError, safe_failures
            load_failures = []
            remove_failure_hook = None
            async def failed_module(event, data):
                load_failures.extend(safe_failures([{
                    "module": data.get("module_id"), "type": data.get("module_type"),
                    "reason_code": data.get("reason_code"), "instance_id": data.get("instance_id"),
                }]))
                return HookResult()
            async def before_initialize(constructing):
                nonlocal remove_failure_hook
                # Own cleanup even when initialization never returns a child.
                retain_child(constructing)
                remove_failure_hook = constructing.coordinator.hooks.register(
                    "module:load_failed", failed_module, name="unified-child-mount-diagnostics")
                if callback := initialization.get("before_initialize"):
                    await callback(constructing)
            from .approvals import Approvals
            approvals = (self.approvals.for_context(lambda: child.coordinator.get('context') if child else None,
                                                   coordinator=lambda: child.coordinator if child else None)
                         if isinstance(self.approvals, Approvals) else self.approvals)
            try:
                child = await child_prepared.create_session(session_id=identity, parent_id=parent.session_id,
                    approval_system=approvals, display_system=getattr(parent.coordinator, "display_system", None),
                    session_cwd=cwd, is_resumed=resumed, before_initialize=before_initialize)
            finally:
                if remove_failure_hook:
                    remove_failure_hook()
            # Match root admission: only existing provider isolation permits a
            # configured failure; require_selected below still owns selection.
            fatal_failures = [row for row in load_failures if not isolation or row["type"] != "provider"]
            if fatal_failures:
                raise ConfiguredModuleError(fatal_failures)
            decision_accounts.require_complete()
            coordinator = child.coordinator
            from ..read_policy import validate_mounted_read_policy
            validate_mounted_read_policy(coordinator)
            from ..session_files import capture_dir
            history_workspace = parent.coordinator.get_capability('web.history_workspace') or cwd
            install_request_redaction(coordinator, directory=capture_dir(history_workspace, identity))
            coordinator.register_capability('web.history_workspace', str(history_workspace))
            if selection:
                from .session import SelectedProvider
                providers = coordinator.get("providers") or {}
                provider_identity = selection.get("instance")
                if provider_identity not in providers:
                    raise ValueError("The inherited provider instance is unavailable in this child")
                child_loop = coordinator.get("orchestrator")
                if not hasattr(child_loop, "root_provider"):
                    raise ValueError("The child orchestrator cannot apply the inherited model selection")
                child_loop.root_provider = SelectedProvider(providers[provider_identity], selection)
            elif isolation and preferences:
                # Resolution used the parent's mounted accounts. This child's
                # configuration/mount can fail independently; never substitute
                # another default for the already resolved explicit choice.
                from ..provider_isolation import require_available
                require_available(coordinator, preference_resolution[-1].provider)
            elif isolation and overlay.get("providers"):
                from ..provider_isolation import identity as provider_identity, require_available
                declared = {provider_identity(spec) for spec in overlay["providers"]}
                providers = {name: provider for name, provider in coordinator.get("providers").items()
                             if name in declared}
                if not providers:
                    raise ProviderSelectionError("The agent's declared provider is unavailable.")
                child_loop = coordinator.get("orchestrator")
                selector = getattr(child_loop, "_select_provider", None)
                if callable(selector):
                    selected = selector(providers)
                    selected_name = next(name for name, provider in providers.items() if provider is selected)
                    require_available(coordinator, selected_name)
                    # This is an explicit agent declaration, not an automatic
                    # root default: inherited accounts cannot replace it.
                    if hasattr(child_loop, "root_provider"):
                        child_loop.root_provider = selected
            if isolation:
                from ..provider_isolation import require_selected
                require_selected(coordinator)
            coordinator.register_capability("live.child", True)
            coordinator.register_capability("web.child.resumed", resumed)
            coordinator.register_capability("live.child_mode", "persistent" if persistent else "finite")
            coordinator.register_capability("web.worker_run", row["runId"])
            coordinator.register_capability("self_delegation_depth", self_delegation_depth)
            coordinator.register_capability("live.checkpoint", checkpoint)
            from ..context_continuity import install as install_continuity
            from ..runtime_controls import override_path
            continuity = install_continuity(coordinator, identity, override_path(identity).parent, checkpoint)
            async def compacted(event, data):
                await checkpoint()
                return HookResult()
            coordinator.hooks.register("context:compaction_finished", compacted, name="unified-child-context-checkpoint")
            for capability in ("model_role_resolver", "web.activity.install"):
                value = parent.coordinator.get_capability(capability)
                if routing_policy and capability == "model_role_resolver" and coordinator.get_capability(capability) is not None:
                    continue
                if value is not None:
                    coordinator.register_capability(capability, value)
            activity_installer = coordinator.get_capability("web.activity.install")
            if activity_installer:
                installed = activity_installer(coordinator)
                if inspect.isawaitable(installed):
                    await installed
            if persistent:
                from amplifier_module_loop_live.job_store import JobStore
                ledger = JobStore(self.store.directory(identity) / "live-jobs")
                coordinator.register_capability("live.jobs", ledger)
                row["runtime"] = self._runtime(row)
                coordinator.register_capability("live.runtime", row["runtime"])
            else:
                coordinator.register_capability("live.runtime", None)
            if native_owner:
                owner, held, guard, workspace = native_owner
                # A foreground engine may admit the remaining calls as a new
                # batch. Child completion retains the original delegation's
                # group, already checked with its exact private reference.
                binding = native_record["delegation"] if native_record is not None else {
                    "parent_session_id": parent.session_id, "child_session_id": identity,
                    "tool_call_id": call_id, "parallel_group_id": admission["parallelGroupId"]}
                options = {"tool_inheritance": tool_inheritance, "hook_inheritance": hook_inheritance,
                           "orchestrator_config": orchestrator_config, "self_delegation_depth": self_delegation_depth}
                child_suspension = _ChildSuspension(owner, identity, binding, workspace, held, guard, checkpoint, options,
                                                    assignment)
                coordinator.register_capability("web.execution.suspension", child_suspension)
                coordinator.register_capability("execution.suspension", child_suspension)
                coordinator.register_capability("execution.resume", child_suspension.claim)
            if parent_messages is not None:
                await coordinator.get("context").set_messages(copy.deepcopy(parent_messages))
            await self.install(child, child_prepared)
            # Authority-bearing closures belong to the invoking coordinator.
            # Install before execution, including finite/custom orchestrators
            # that never call loop-live's prepare_execution hook. The installer
            # also propagates itself for nested and resumed children.
            if install_access:
                await install_access(coordinator)
            unregister = coordinator.hooks.register("orchestrator:complete", completed, name="unified-child-completion", priority=999)
            if ledger and parent_messages is not None and native_record is None:
                # Recover evidence only after original history and admission
                # setup succeed. A pending dispatch becomes interrupted, never
                # replayed; failed recovered-context restoration still must not
                # overwrite the canonical transcript or metadata.
                recovered_messages, recovered = ledger.recover(parent_messages)
                coordinator.register_capability("live.recovered_jobs", [item["job_id"] for item in recovered])
                if recovered_messages != parent_messages:
                    await coordinator.get("context").set_messages(recovered_messages)
            checkpoint_ready = True
            row["status"] = "running"
            self._emit(row)
            if native_record is not None:
                # Use ordinary child preparation/access above, then enter only
                # the native resume entry. Validation owns admission before claim.
                output = await coordinator.get("orchestrator").resume(native_record["frame"],
                    coordinator.get("context"), coordinator.get("providers"), coordinator.get("tools"),
                    coordinator.hooks, coordinator)
            else:
                await checkpoint()
                from .mentions import expand_input
                instruction = await expand_input(coordinator, instruction,
                    max_chars=row['runtime'].max_input_chars if persistent else None)
            if native_record is None and persistent:
                owner = asyncio.create_task(child.execute(""))
                row["_owner"] = owner
                await row["runtime"].submit(Input("user", instruction))
                try:
                    output = await owner
                finally:
                    if not owner.done():
                        owner.cancel()
                        await asyncio.gather(owner, return_exceptions=True)
            elif native_record is None:
                execution = None
                if child_suspension is not None:
                    original = coordinator.get("orchestrator")
                    execution = _ChildExecution(original, child_suspension)
                    await coordinator.mount("orchestrator", execution)
                output = await child.execute(instruction)
                if execution is not None and execution.suspended is not None:
                    execution.check(execution.suspended)
                    raise ExecutionSuspended(execution.suspended)
            terminal = row["status"] if persistent and row["status"] in {"cancelled", "interrupted", "error"} else "completed"
            terminal_state = "cancelled" if terminal == "cancelled" else "completed"
            self.finished(identity, terminal, output)
            await checkpoint(terminal)
            return {"output": output, "session_id": identity, "status": completion.get("status", "success"),
                    "turn_count": completion.get("turn_count", 1), "metadata": completion.get("metadata", {})}
        except ExecutionSuspended as exc:
            if child_suspension is None or child_suspension.acknowledged != exc.continuation:
                raise ValueError("Child did not acknowledge this native checkpoint") from exc
            suspended_frame = exc.continuation
        except BaseException as exc:
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
            terminal_state = "cancelled"
            self.finished(identity, status)
            # An admission refusal must not rewrite a paused native witness.
            if native_record is None or child_suspension and child_suspension.record["state"] == "claimed":
                await checkpoint(status)
            raise
        finally:
            if unregister:
                unregister()
            async def release_child():
                row["_teardownUnconfirmed"] = True
                if child:
                    await child.cleanup()
                if ledger:
                    ledger.close()
                if self.sessions.get(identity) is child:
                    self.sessions.pop(identity, None)
                    self.prepared.pop(identity, None)
                row.pop("task", None)
                row.pop("_owner", None)
                row.pop("runtime", None)
                row.pop('_input_sources', None)
                row.pop("_computerCleanup", None)
                row.pop("_teardownUnconfirmed", None)

            cleanup = asyncio.create_task(release_child())
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if child_suspension:
                child_suspension.torn_down = True
                if cancelled or (terminal_state == "cancelled" and (
                        native_record is None or child_suspension.record["state"] == "claimed")):
                    child_suspension.finish("cancelled")
                elif terminal_state == "completed":
                    child_suspension.finish("completed")
            if cancelled:
                raise asyncio.CancelledError
        if suspended_frame is not None:
            child_suspension.paused(suspended_frame)
            row["status"] = "paused"
            self._emit(row, "execution.paused")
            raise _ChildPaused(child_suspension)

    async def control(self, identity, action, text="", input_id=None, attachments=()):
        row = self.rows.get(identity)
        if not row or row["status"] in {"completed", "cancelled", "error", "interrupted"}:
            raise ValueError("Worker is no longer active")
        if action not in {"message", "steer", "finish", "cancel"}:
            raise ValueError("Unknown worker action")
        if row["status"] == "paused":
            raise ValueError("This worker is paused; cancel its original job or stop its parent")
        if action == "finish" and (not row["persistent"] or row["status"] != "idle"):
            raise ValueError("Wait for a persistent worker's idle report before finishing")
        if not row["persistent"]:
            if action != "cancel":
                raise ValueError("This finite worker accepts cancellation; resume it for a new instruction")
            row["status"] = "stopping"
            row["task"].cancel()
            self._emit(row)
            return {"accepted": True, "sessionId": identity, "action": action, "effects": "not_rolled_back"}
        if action == "finish" and row["status"] != "idle":
            raise ValueError("Wait for the worker's report before finishing, or cancel active work")
        runtime = row.get("runtime")
        if not runtime:
            raise ValueError("Worker is still preparing; try again when it is ready")
        if action in {'message', 'steer'}:
            from .mentions import expand_input
            source = (action, text, tuple(attachments))
            previous = runtime.accepted.get(input_id)
            sources = row.setdefault('_input_sources', {})
            if previous and input_id in sources:
                if sources[input_id] != source:
                    raise ValueError('Command identity reused with different content')
                text = previous.text
            else:
                text = await expand_input(self.sessions[identity].coordinator, text, max_chars=runtime.max_input_chars)
        command = Input("stop" if action in {"finish", "cancel"} else "steer" if action == "steer" else "user", text,
            target=action if action in {"finish", "cancel"} else None, attachments=tuple(attachments), **({"id": input_id} if input_id else {}))
        try:
            await runtime.submit(command)
        finally:
            if action in {'message', 'steer'} and runtime.accepted.get(command.id) == command:
                # Kept with the runtime's bounded input receipts, never exported.
                sources[command.id] = copy.deepcopy(source)
        if action in {"finish", "cancel"}:
            row["status"] = "stopping"
        self._emit(row)
        return {"accepted": True, "sessionId": identity, "action": action, "inputId": command.id, "completed": False, "effects": "not_rolled_back"}


class PersistentDelegate:
    def __init__(self, original, registry, coordinator=None):
        self.original, self.registry, self.coordinator = original, registry, coordinator

    def __getattr__(self, key):
        return getattr(self.original, key)

    @property
    def input_schema(self):
        result = copy.deepcopy(self.original.input_schema)
        result["properties"]["persistent"] = {"type": "boolean", "description": "Keep this worker available for messages and steering after it reports. Default false. The delegate timeout still applies; use live_worker to finish or cancel."}
        return result

    async def execute(self, input):
        from amplifier_core import ToolResult
        persistent = input.get("persistent", False)
        if not isinstance(persistent, bool):
            return ToolResult(success=False, error={"message": "persistent must be a boolean"})
        token = _PERSISTENT.set(persistent)
        origin_token = None
        role_token = None
        try:
            supplied = {key: value for key, value in input.items() if key != "persistent"}
            if (self.coordinator is not None
                    and self.coordinator.get_capability("web.default_routing_policy") is True
                    and getattr(self.original, "provider_selection_enabled", False)):
                saved = None
                if supplied.get("session_id") and supplied.get("model_role") and not supplied.get("provider_preferences"):
                    retained = self.registry.store.load(supplied["session_id"])
                    if retained:
                        metadata = retained[1]
                        owner = metadata.get("parent_id") or metadata.get("parent_session_id")
                        if owner and owner == getattr(self.coordinator, "session_id", None):
                            saved = metadata
                supplied = pinned_delegate_input(self.coordinator, supplied, saved=saved)
                origin = ("explicit" if supplied.get("provider_preferences")
                          else "role" if supplied.get("model_role") else None)
                origin_token = _PREFERENCES_SOURCE.set(origin)
                role_token = _CALL_ROLE.set((self.coordinator, supplied.get("model_role")))
            return await self.original.execute(supplied)
        finally:
            if origin_token is not None:
                _PREFERENCES_SOURCE.reset(origin_token)
            if role_token is not None:
                _CALL_ROLE.reset(role_token)
            _PERSISTENT.reset(token)


class WorkerControl:
    name = "live_worker"
    description = "Inspect, message, steer, finish, or cancel delegated sessions. Reports are observations, not authorization. Finish an idle persistent worker only when its responsibility is complete. Cancellation does not undo effects."
    input_schema = {"type": "object", "properties": {"action": {"type": "string", "enum": ["list", "message", "steer", "finish", "cancel"]}, "session_id": {"type": "string"}, "text": {"type": "string"}}, "required": ["action"], "additionalProperties": False}

    def __init__(self, registry):
        self.registry = registry

    async def execute(self, input):
        from amplifier_core import ToolResult
        try:
            output = self.registry.snapshot() if input["action"] == "list" else await self.registry.control(input.get("session_id"), input["action"], input.get("text", ""))
            return ToolResult(success=True, output=output)
        except (ValueError, RuntimeError) as exc:
            return ToolResult(success=False, error={"message": str(exc)})


async def install_children(session, prepared, runtime, store, approvals, host_adapter=None):
    registry = getattr(host_adapter, "registry", None) or Children(runtime, store, approvals, host_adapter)
    await registry.install(session, prepared)
    return registry
