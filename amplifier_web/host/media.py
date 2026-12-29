"""Root session image ownership and private provider projection.

No transcript writer, migration, historical image conversion or child expansion.
Foundation owns originals, final-hook witnessing and primary-checkpoint proof.
The host supplies current read policy and the existing checkpoint writer.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar

LOG = logging.getLogger(__name__)
NAMESPACE = "experimental.media.v1"
_ALLOWED_REFUSAL_CODES = frozenset({"refused", "source_policy"})
_ISSUED = ContextVar("unified_request_only_images", default=None)
_TOOL = object()


def _safe_error_detail(exc):
    parts = [type(exc).__name__]
    winerror = getattr(exc, "winerror", None)
    if type(winerror) is int:
        parts.append(f"winerror={winerror}")
    errno = getattr(exc, "errno", None)
    if type(errno) is int:
        parts.append(f"errno={errno}")
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in _ALLOWED_REFUSAL_CODES:
        parts.append(f"code={code}")
    return " ".join(parts)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode()).hexdigest()


def registration_coordinator(coordinator):
    getter = getattr(coordinator, "get_capability", None)
    return (getter("web.media.registration") if callable(getter) else None) or coordinator


def registration_hooks(coordinator):
    return registration_coordinator(coordinator).hooks


class HostRegistrationView:
    """Keep existing Work/computer wrappers on actual participating mounts."""
    def __init__(self, coordinator, participant):
        object.__setattr__(self, "native", coordinator)
        object.__setattr__(self, "participant", participant)

    def __getattr__(self, name):
        return getattr(self.participant, name)

    def get_capability(self, name):
        value = self.participant.get_capability(name)
        if name != "session.media.tool_post" or value is None:
            return value
        async def tool_post(event, *, hooks=None, coordinator=None):
            # The loop executes with this host's mount-decoration view. It is
            # not a Foundation-issued route token: translate ONLY our exact
            # pair to its actual issuer-owned participant, keeping the real
            # bridge, final-hook processing and witness unchanged.
            state = self.native.get_capability("web.media.construction")
            if (coordinator is not self or hooks is not self.participant.hooks
                    or self.native.get_capability("web.media.registration") is not self
                    or not state or state.bridge is not value
                    or self.native.get_capability(name) is not value
                    or value.participant("unified-host") is not self.participant):
                raise ValueError("Unknown host tool-post route")
            return await value(event, hooks=self.participant.hooks, coordinator=self.participant)
        return tool_post

    def __setattr__(self, name, value):
        setattr(self.participant, name, value)

    async def mount(self, kind, value, name=None):
        if kind == "tools":
            executor = self.native.get_capability("mcp.skills_guard_executor")
            if callable(executor):
                value = executor(value)
            guard = self.native.get_capability("web.work_guard_tools")
            if callable(guard):
                value = guard((name or getattr(value, "name", None), value))
        return await self.participant.mount(kind, value, name=name)

    async def mount_adapter(self, kind, value, *, previous, name):
        return await self.participant.mount_adapter(kind, value, previous=previous, name=name)


def replace_adapter(coordinator, kind, name, previous, wrapped):
    if previous is wrapped:
        return
    if coordinator.get_capability("web.media.registration") is None:
        (coordinator.get(kind) or {})[name] = wrapped
        return
    pending = coordinator.get_capability("web.media.adapters")
    if not any(row[0:2] == (kind, name) and row[2] is previous and row[3] is wrapped for row in pending):
        pending.append((kind, name, previous, wrapped))


async def flush_adapters(coordinator):
    pending = coordinator.get_capability("web.media.adapters") or []
    while pending:
        kind, name, previous, wrapped = pending[0]
        await registration_coordinator(coordinator).mount_adapter(
            kind, wrapped, previous=previous, name=name)
        pending.pop(0)


def apply_pending_adapters_direct(coordinator):
    """Apply pending adapter rows only when the slot still holds ``previous``."""
    pending = coordinator.get_capability("web.media.adapters") or []
    for kind, name, previous, wrapped in pending:
        slots = coordinator.get(kind)
        if isinstance(slots, dict) and slots.get(name) is previous:
            slots[name] = wrapped
    pending.clear()


def downgrade_media(coordinator, reason):
    """Pre-seal downgrade to text-only operation, preserving specific prior reasons."""
    apply_pending_adapters_direct(coordinator)
    state = coordinator.get_capability("web.media.construction")
    if state is not None:
        state.capability.enabled = False
    coordinator.register_capability("web.media.registration", None)
    coordinator.register_capability("web.media.construction", None)
    if not coordinator.get_capability("web.media.unavailable_reason"):
        coordinator.register_capability("web.media.unavailable_reason", reason)
    LOG.warning("Session media unavailable: %s", reason)


def ensure_pre_seal_media(coordinator):
    """Downgrade an unenterable pre-seal media graph before execution registration."""
    state = coordinator.get_capability("web.media.construction")
    if state is None or state.bridge.graph_receipt is not None:
        return None
    if state.graph.participants_evidence().get("state") != "open":
        downgrade_media(coordinator, "media-seal-refused")
        return "media-seal-refused"
    try:
        with state.configure():
            pass
    except ValueError:
        downgrade_media(coordinator, "media-seal-refused")
        return "media-seal-refused"
    return None


def media_unavailable_reason(coordinator):
    """Derive the current closed-vocabulary media unavailability reason on read."""
    if coordinator is None:
        return None
    explicit = coordinator.get_capability("web.media.unavailable_reason")
    if explicit:
        return explicit
    state = coordinator.get_capability("web.media.construction")
    if state is None:
        return None
    receipt = state.bridge.graph_receipt
    if receipt is not None:
        if not state.bridge.validate_receipt(receipt):
            return "media-graph-invalidated"
        if state.capability.enabled is not True:
            return "media-seal-refused"
        return None
    if state.graph.participants_evidence().get("state") != "open":
        return "media-seal-refused"
    return None


@contextmanager
def hook_configuration(coordinator):
    state = coordinator.get_capability("web.media.construction")
    if state is None:
        yield
        return
    with state.configure():
        yield


def seal_hook_graph(coordinator):
    state = coordinator.get_capability("web.media.construction")
    if state is None:
        return False
    try:
        sealed = state.seal()
    except ValueError:
        status = state.bridge.receipt_status(state.bridge.graph_receipt)
        detail = status.get("reason") if isinstance(status, dict) else None
        LOG.warning("Session media seal refused: %s", detail or "seal-refused")
        return False
    if not sealed:
        status = state.bridge.receipt_status(state.bridge.graph_receipt)
        detail = status.get("reason") if isinstance(status, dict) else None
        LOG.warning("Session media seal incomplete: %s", detail or "seal-incomplete")
    return sealed


def finish_initial_media_mounts(coordinator):
    """Keep ordinary host operation available when optional media cannot be certified."""
    binding = coordinator.get_capability("web.media.construction")
    if binding is None:
        return coordinator.get_capability("web.media.unavailable_reason")
    from ..provider_isolation import UnavailableProvider
    if any(isinstance(provider, UnavailableProvider) for provider in
           (coordinator.get("providers") or {}).values()):
        reason = "unavailable-provider"
    else:
        # Older tool modules may install a tool directly into Core's registry.
        # The tool works normally, but its registration has no media witness.
        loads = binding.graph.participants_evidence()["loads"]
        if not any(row["mounted"] and row["occurrence"] and row["occurrence"][0] == "tools"
                   and not any(kind == "tools" for kind, _ in row["slots"]) for row in loads):
            return None
        reason = "unobserved-tool-registration"
    # This is only a decision during native construction, before a first seal
    # or dispatch. Keep the disabled media capability, store policy, hook chain
    # and ordinary host controls. Existing refs use WarningProjection.
    if binding.capability.enabled or binding.bridge.graph_receipt is not None:
        raise RuntimeError("Media eligibility must be determined before the first request")
    coordinator.register_capability("web.media.registration", None)
    coordinator.register_capability("web.media.construction", None)
    coordinator.register_capability("web.media.unavailable_reason", reason)
    LOG.warning("Session media unavailable: %s", reason)
    return reason


class _RequestOnlyIssuance:
    """One task's ephemeral preparation, consumable by one active bind.

    Binding transfers its exact blocks to a request association. Exiting without
    binding discards them; retaining this object never permits a later bind.
    Upload input receipts have a separate, deliberately durable lifetime.
    """
    def __init__(self):
        self.task = asyncio.current_task()
        self.blocks = []
        self.open = True
        self.consumed = False

    def consume(self):
        if (not self.open or self.consumed or self.task is not asyncio.current_task()
                or _ISSUED.get() is not self):
            return ()
        self.consumed = True
        blocks, self.blocks = tuple(self.blocks), []
        return blocks

    def close(self):
        self.open = False
        self.blocks.clear()
        self.task = None


@contextmanager
def request_only_scope():
    issued = _RequestOnlyIssuance()
    token = _ISSUED.set(issued)
    try:
        yield issued
    finally:
        issued.close()
        _ISSUED.reset(token)


def record_request_only(message, *, validate):
    issued = _ISSUED.get()
    if (type(issued) is _RequestOnlyIssuance and issued.open and not issued.consumed
            and issued.task is asyncio.current_task()):
        for block in message.content if isinstance(message.content, list) else ():
            if getattr(block, "type", None) == "image":
                issued.blocks.append((block, validate))
    return message


class RequestOnlyRegistry:
    """Exact private request/block issuance; no metadata-only blanket grant."""
    def __init__(self, issuance_path=None):
        self.requests = {}
        self.uploads = {}
        self.issuance_path = issuance_path
        if issuance_path is not None:
            if issuance_path.is_symlink():
                raise ValueError("Upload issuance owner is unavailable")
            if issuance_path.exists():
                value = json.loads(issuance_path.read_text(encoding="utf-8"))
                if (not isinstance(value, dict) or set(value) != {"v", "inputs"} or value["v"] != 1
                        or not isinstance(value.get("inputs"), dict)):
                    raise ValueError("Invalid private upload issuance")
                self.uploads = value["inputs"]

    def issue_upload(self, input_id, content, *, refs=()):
        if not isinstance(input_id, str) or not input_id:
            raise ValueError("Upload issuance requires its actual admitted input ID")
        entry = {"content": _digest(content), "images": {
            str(index): _digest(block["source"]) for index, block in enumerate(content)
            if isinstance(block, dict) and block.get("type") == "image"}}
        if refs:
            entry["refs"] = _digest(refs)
        if input_id in self.uploads and self.uploads[input_id] != entry:
            raise ValueError("Admitted upload input identity cannot be rebound")
        if self.issuance_path is not None:
            if self.issuance_path.is_symlink():
                raise ValueError("Upload issuance owner is unavailable")
            text = json.dumps({"v": 1, "inputs": {**self.uploads, input_id: entry}})
            if os.name == "nt":
                from .storage import SessionStore
                # Shared session paths need the ordinary atomic writer's path
                # budget and bounded sharing-violation retry, not setup policy.
                SessionStore._atomic(self.issuance_path, text)
            else:
                from .config import write_private
                write_private(self.issuance_path, text)
        self.uploads[input_id] = entry

    def issued_composer_refs(self, input_id, content, refs):
        """Only the exact ordered images and content admitted with this user input."""
        row = self.uploads.get(input_id) if isinstance(input_id, str) else None
        return bool(refs and row and row.get("refs") == _digest(refs)
                    and row["content"] == _digest(content))

    def bind(self, request, issued=None):
        if id(request) in self.requests:
            return False  # A new bind cannot replace an existing association.
        ephemeral = issued.consume() if type(issued) is _RequestOnlyIssuance else ()
        task = asyncio.current_task()
        slots = []
        for i, message in enumerate(request.messages):
            input_id = ((message.metadata or {}).get("amplifier_input") or {}).get("id")
            upload = self.uploads.get(input_id, {}) if message.role == "user" else {}
            if upload and (not isinstance(message.content, list)
                           or upload["content"] != _digest([
                               block.model_dump(exclude_none=True) for block in message.content])):
                upload = {}
            for j, block in enumerate(message.content if isinstance(message.content, list) else ()):
                if getattr(block, "type", None) != "image":
                    continue
                validator = next((validate for original, validate in ephemeral if original is block), None)
                if upload.get("images", {}).get(str(j)) == _digest(block.source):
                    slots.append((i, j, block, _digest(block.source), None, None))
                elif validator is not None:
                    slots.append((i, j, block, _digest(block.source), validator, task))
        if slots:
            self.requests[id(request)] = (request, slots)
        return bool(slots)

    def validate(self, request, *, message_index, block_index, purpose, upload_only=False):
        row = self.requests.get(id(request))
        if row is None or row[0] is not request:
            return False
        block = request.messages[message_index].content[block_index]
        return any(i == message_index and j == block_index and original is block
                   and _digest(block.source) == digest
                   and (owner is None or not upload_only and owner is asyncio.current_task() and not owner.done())
                   and (validate is None or validate() is True)
                   for i, j, original, digest, validate, owner in row[1])

    def release(self, request):
        self.requests.pop(id(request), None)


class SourcePolicy:
    """Bind originals to actual top-level tool calls, rechecking read_file policy.

    Call arguments come only from the acknowledged canonical assistant/result
    pair. A producer-supplied path/ref marker alone is never a source grant.
    Nested tool dispatches (e.g. inside tool_exec) are intentionally excluded:
    this host does not supply a nested_verifier and nested call IDs never
    become canonical tool rows.
    """
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.pending = {}
        self.paths = {}
        self.tools = {}
        self.store = None

    async def observe(self, event, data):
        from amplifier_core import HookResult

        from ..read_policy import media_read_source
        if data.get("parent_tool_call_id") or data.get("dispatch_source"):
            return HookResult()
        tool_name = data.get("tool_name")
        call_id = data.get("tool_call_id")
        arguments = data.get("tool_input") or {}
        if tool_name == "read_file":
            if isinstance(arguments, dict) and isinstance(arguments.get("file_path"), str):
                source = media_read_source(self.coordinator, arguments["file_path"])
                if source is not None and isinstance(call_id, str) and call_id:
                    self.pending[call_id] = (arguments["file_path"], source)
        elif isinstance(tool_name, str) and tool_name and isinstance(call_id, str) and call_id:
            self.pending[call_id] = (_TOOL, tool_name)
        return HookResult()

    async def discard(self, event, data):
        from amplifier_core import HookResult
        call_id = data.get("tool_call_id") if isinstance(data, dict) else None
        if isinstance(call_id, str):
            self.pending.pop(call_id, None)
        return HookResult()

    async def clear_pending(self, event=None, data=None):
        from amplifier_core import HookResult
        self.pending.clear()
        return HookResult()

    def settle(self, canonical):
        from ..read_policy import media_read_source, tool_media_sources
        paths, tools = tool_media_sources(canonical, self.coordinator.session_id)
        self.paths = paths
        self.tools = tools
        classified = set()
        for row in canonical:
            for ref in ((row.get("metadata") or {}).get(NAMESPACE) or {}).get("refs", []):
                identity = (ref.get("provenance") or {}).get("id")
                if not isinstance(identity, str) or identity in classified:
                    continue
                pending = self.pending.get(identity)
                if pending is None:
                    continue
                if identity in paths:
                    path = paths[identity]
                    source = media_read_source(self.coordinator, path)
                    if (path, source) == pending:
                        self.store.classify_origin(ref, classification="read-file." + _digest([path, source]))
                        classified.add(identity)
                elif identity in tools and pending == (_TOOL, tools[identity]):
                    self.store.classify_origin(ref, classification="tool." + _digest([tools[identity]]))
                    classified.add(identity)
        for row in canonical:
            if row.get("role") == "tool" and isinstance(row.get("tool_call_id"), str):
                self.pending.pop(row.get("tool_call_id"), None)

    def validate(self, ref, *, purpose):
        from amplifier_foundation.session.media import MediaRefusal

        from ..read_policy import media_read_source
        origin = ref["provenance"]
        if origin["kind"] == "upload" and origin["session_id"] == self.coordinator.session_id:
            return self.store.get_origin_classification(ref) == "composer-upload"
        if origin["kind"] == "tool" and origin["session_id"] == self.coordinator.session_id:
            classification = self.store.get_origin_classification(ref)
            # Publication validates staged bytes before a canonical append exists.
            # This applies only to an unclassified in-flight observation; settled
            # refs always require their committed classification below.
            if origin["id"] in self.pending and classification is None:
                first, second = self.pending[origin["id"]]
                if first is _TOOL:
                    return isinstance(second, str) and bool(second)
                return second is not None and media_read_source(self.coordinator, first) == second
            tool_name = self.tools.get(origin["id"])
            if tool_name is not None and classification == "tool." + _digest([tool_name]):
                return True
            path = self.paths.get(origin["id"])
            source = media_read_source(self.coordinator, path)
            if (path is not None and source is not None
                    and classification == "read-file." + _digest([path, source])):
                return True
        raise MediaRefusal("Current tool media source policy is unavailable or refused", code="source_policy")


def bind_media(session, store):
    """Before initialize. Foundation verifies the actual cooperative graph."""
    coordinator = session.coordinator
    try:
        from amplifier_foundation.session.media import MediaRefusal
        from amplifier_foundation.session.media_hook_bridge import (
            participating_module_ids,
        )
        from amplifier_foundation.session.media_host import SessionMediaBinding
    except ImportError as exc:
        coordinator.register_capability("web.media.unavailable_reason", "media-import-unavailable")
        LOG.warning("Session media unavailable (media-import-unavailable): %s", _safe_error_detail(exc))
        return
    policy = SourcePolicy(coordinator)
    media = None
    owner = "unified-host"
    try:
        # This receipt is minted ONLY by the existing attachment encoder, not
        # loaded inline images. It contains hashes/positions, never pixels/paths.
        registry = RequestOnlyRegistry(store.directory(session.session_id) / "media-upload-issuance.json")
        media = store.media(session.session_id, policy_verifier=policy.validate,
                            request_only_verifier=registry.validate)
    except ImportError as exc:
        if media is not None:
            media.close()
        coordinator.register_capability("web.media.unavailable_reason", "media-import-unavailable")
        LOG.warning("Session media unavailable (media-import-unavailable): %s", _safe_error_detail(exc))
        return
    except (MediaRefusal, OSError, ValueError) as exc:
        if media is not None:
            media.close()
        coordinator.register_capability("web.media.unavailable_reason", "media-store-refused")
        LOG.warning("Session media unavailable (media-store-refused): %s", _safe_error_detail(exc))
        return
    policy.store = media
    try:
        # Foundation mutates the coordinator here. A constructor failure means
        # discarding this session, not attempting partial rollback/text fallback.
        binding = SessionMediaBinding(session, store=media, owner=owner,
                                      participants=(owner, *participating_module_ids(session)))
    except BaseException:
        media.close()
        raise
    registration = HostRegistrationView(coordinator, binding.registration)
    coordinator.register_capability("web.media.registration", registration)
    coordinator.register_capability("web.media.construction", binding)
    coordinator.register_capability("web.media.adapters", [])
    coordinator.register_capability("web.media.store", media)
    coordinator.register_capability("web.media.source_policy", policy)
    coordinator.register_capability("web.media.request_only", registry)
    registration.hooks.register("tool:pre", policy.observe, priority=-150, name="unified-media-source")
    registration.hooks.register("tool:error", policy.discard, priority=150, name="unified-media-source-error")
    registration.hooks.register("execution:end", policy.clear_pending, priority=150, name="unified-media-source-end")
    async def close():
        try:
            policy.pending.clear()
            policy.paths.clear()
            policy.tools.clear()
            registry.requests.clear()
            registry.uploads.clear()
        finally:
            # Foundation also closes its binding. Store close is idempotent;
            # retain an explicit host lifetime even after media is disabled.
            media.close()
    coordinator.register_cleanup(close)


def acknowledge_media(coordinator, store, session_id, canonical):
    media = coordinator.get_capability("web.media.store")
    if media is None:
        return
    # No extra checkpoint scan for the ordinary unselected/text-only path.
    policy = coordinator.get_capability("web.media.source_policy")
    if coordinator.get_capability("web.media.construction") is None:
        # A text-only session can save historical refs without opening their
        # files or accepting new media on behalf of an unverified tool chain.
        policy.pending.clear()
        return
    if any(NAMESPACE in (row.get("metadata") or {}) for row in canonical):
        store.acknowledge_media(session_id, canonical, media)
    policy.settle(canonical)


def has_media(request):
    return any(NAMESPACE in (message.metadata or {}) for message in request.messages)


def effective_options(request, options):
    result = copy.deepcopy(options or {})
    for name in ("model", "reasoning_effort"):
        value = getattr(request, name, None)
        if value is not None:
            result.setdefault(name, value)
    return result


def _support(provider, request, model, options):
    from amplifier_foundation.session.media_projection import (
        validate_media_request_support,
    )
    indexed = getattr(provider, "get_media_request_support_for_request", None)
    if indexed is not None:
        if not callable(indexed):
            raise ValueError("Indexed media support must be synchronous")
        snapshot, kwargs = request.model_copy(deep=True), copy.deepcopy(options)
        owner = _support_owner(provider)
        before = snapshot.model_dump_json()
        sources = [block.source for message in snapshot.messages
                   for block in message.content if isinstance(message.content, list)
                   if getattr(block, "type", None) == "image"]
        try:
            value = indexed(request=snapshot, model=model, request_options=kwargs)
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise ValueError("Indexed media support must be synchronous")
            if (snapshot.model_dump_json() != before or kwargs != options
                    or _support_owner(provider) != owner):
                raise ValueError("Indexed media support changed its read-only input")
            return validate_media_request_support(value, request)
        finally:
            for source in sources:
                source.clear()
            snapshot.messages = []
    raise ValueError("Media requires request-indexed provider support")


def _support_owner(provider, name="get_media_request_support_for_request"):
    """Retain the exact getter endpoint, not just its reproducible return value."""
    getter = getattr(provider, name, None)
    return (getattr(getter, "__self__", None), getattr(getter, "__func__", getter))


def _effective_model(provider, request, options):
    from ..provider_capture import provider_chain
    chain = provider_chain(provider)
    actual = chain[-1]() if chain else provider
    return options.get("model") or request.model or getattr(actual, "default_model", None)


class MediaBindingInvalidated(ValueError):
    """Pre-transport media capability, receipt, support or asset binding changed."""


class HostMediaProjection:
    """One private counted candidate; no hydrated data in canonical messages."""
    def __init__(self, coordinator, provider, source, options, prepared, lifetime, support, model, support_probe):
        self.coordinator, self.provider, self.source = coordinator, provider, source
        self.options, self.support = copy.deepcopy(options), copy.deepcopy(support)
        self.snapshot = source.model_copy(deep=True)
        self.capability = coordinator.get_capability(NAMESPACE)
        self.prepared, self.request, self.lifetime = prepared, prepared.request, lifetime
        self.model = model
        self.canonical = self.canonical_snapshot = None
        from ..provider_capture import provider_chain
        self.chain = provider_chain(provider)
        if not self.chain:
            raise ValueError("Prepared media provider identity is unavailable")
        self.binding = self._binding()
        self.support_probe = support_probe
        self.support_owner = self._support_owner()
        prepared.set_binding_validator(self.validate_binding)

    def _support_owner(self):
        # A legacy fit must also expire if the provider gains an indexed declaration.
        return (_support_owner(self.provider), _support_owner(self.provider, 'get_media_request_support')
                if self.support_probe is not _support else None)

    def _binding(self):
        from ..provider_capture import normalized_options
        actual = self.chain[-1]()
        return (normalized_options({name: getattr(actual, name, None) for name in
                                    ("name", "config", "default_model", "extra_request_params")}),
                self.coordinator.get_capability("web.worker_run"))

    def validate_binding(self):
        from ..provider_capture import same_chain
        if (self.prepared is None or self.source != self.snapshot
                or self.canonical is not None and self.canonical != self.canonical_snapshot
                or not same_chain(self.chain, self.provider)
                or self._binding() != self.binding
                or self.model != _effective_model(self.provider, self.source, self.options)
                or self.support_owner != self._support_owner()):
            raise ValueError("Prepared media source/provider/construction changed")
        if (self.coordinator.get_capability(NAMESPACE) is not self.capability
                or self.capability.enabled is not True
                or self.lifetime[1]() is not True
                or self.support != self.support_probe(self.provider, self.snapshot, self.model, self.options)):
            raise MediaBindingInvalidated("Prepared media source/provider/construction changed")
        if self.capability.enabled is not True:
            raise MediaBindingInvalidated("Media admission changed during validation")
        return True

    def bind_canonical(self, request):
        self.canonical, self.canonical_snapshot = request, request.model_copy(deep=True)

    def validate(self):
        self.validate_binding()
        try:
            self.prepared.validate(request_options=self.options)
        except Exception as exc:
            from amplifier_foundation.session.media import MediaRefusal
            if (isinstance(exc, MediaRefusal)
                    and str(exc) not in {
                        "canonical media request changed",
                        "private media projection changed",
                        "media request options changed",
                    }):
                raise MediaBindingInvalidated(str(exc)) from exc
            raise

    def release(self):
        if self.prepared is None:
            return
        try:
            self.prepared.release()
        finally:
            self.lifetime[0].__exit__(None, None, None)
            registry = self.coordinator.get_capability("web.media.request_only")
            registry.release(self.source)
            self.prepared = self.request = self.source = self.snapshot = None
            self.canonical = self.canonical_snapshot = None
            self.chain = None
            self.support_owner = None


class WarningProjection:
    """An unsupported root stays text usable without reading stored pixels."""
    def __init__(self, request, options, *, coordinator=None):
        from amplifier_core.message_models import TextBlock
        self.coordinator = coordinator
        self.source, self.snapshot = request, request.model_copy(deep=True)
        self.options = effective_options(request, options)
        self.request = request.model_copy(deep=True)
        # Clear the private sources even when a provider retains the request or
        # a block after its fit. The canonical messages are never touched.
        self.image_sources = [block.source for message in self.request.messages
                              if isinstance(message.content, list) for block in message.content
                              if block.type == "image"]
        for message in self.request.messages:
            if NAMESPACE in (message.metadata or {}):
                message.metadata = {key: value for key, value in message.metadata.items() if key != NAMESPACE}
                warning = TextBlock(text="[Image unavailable: no pixels supplied by the active session or provider.]")
                if isinstance(message.content, str):
                    message.content = [TextBlock(text=message.content), warning]
                else:
                    message.content.append(warning)

    def bind_canonical(self, request):
        self.canonical, self.canonical_snapshot = request, request.model_copy(deep=True)

    def validate(self):
        if self.source != self.snapshot or self.canonical != self.canonical_snapshot:
            raise ValueError("Reference-only request changed after fitting")

    def release(self):
        if self.request is None:
            return
        for source in self.image_sources:
            source.clear()
        self.image_sources.clear()
        self.request.messages = []
        registry = self.coordinator.get_capability("web.media.request_only") if self.coordinator is not None else None
        if registry is not None:
            registry.release(self.source)
        self.request = self.source = self.snapshot = self.canonical = self.canonical_snapshot = None


async def prepare_media(coordinator, provider, request, *, request_options=None):
    if coordinator is None or not has_media(request):
        return None  # Preserve the existing inline upload/surface path unchanged.
    cap = coordinator.get_capability(NAMESPACE)
    state = coordinator.get_capability("web.media.construction")
    if (cap is None or state is None or cap.enabled is not True
            or not state.bridge.validate_receipt(state.bridge.graph_receipt)):
        if cap is not None:
            was_enabled = cap.enabled is True
            cap.enabled = False
            if was_enabled and state is not None:
                try:
                    reason = media_unavailable_reason(coordinator)
                except Exception:
                    reason = None
                if reason not in ("media-graph-invalidated", "media-seal-refused"):
                    reason = "media-receipt-invalid"
                LOG.warning("Session media disabled during preparation: %s", reason)
        return WarningProjection(request, request_options, coordinator=coordinator)
    options = effective_options(request, request_options)
    if (request.metadata or {}).get("purpose") == "context-compaction":
        return WarningProjection(request, options, coordinator=coordinator)
    if getattr(provider, "get_media_request_support_for_request", None) is None:
        from .composer_replay import legacy_projection
        return await legacy_projection(coordinator, provider, request, options)
    model = _effective_model(provider, request, options)
    support = _support(provider, request, model, options)
    from .composer_replay import ordinary_upload_projection
    ordinary = await ordinary_upload_projection(coordinator, provider, request, options, model, support)
    if ordinary is not None:
        return ordinary
    if not support["positions"]:
        # Valid unsupported facts are an initial, unmarked text-only fit.
        # Never hydrate or hand a marked warning to a provider that correctly
        # refuses unsupported private carriers. A positive fitted candidate
        # changing support still fails validate_binding; it cannot downgrade.
        return WarningProjection(request, options, coordinator=coordinator)
    return await _prepare_supported(coordinator, provider, request, options, model, support, _support)


async def _prepare_supported(coordinator, provider, request, options, model, support, support_probe):
    cap = coordinator.get_capability(NAMESPACE)
    context = coordinator.get_capability("web.media.construction").bridge.request_scope()
    validate = context.__enter__()
    prepared = None
    try:
        if validate() is not True:
            raise ValueError("Media construction changed")
        prepared = await cap.prepare_request(
            request, provider_identity={"provider": type(provider).__module__,
                "account": str(id(provider)), "media_support": support,
                "generation": str(coordinator.get_capability("web.worker_run") or id(coordinator))},
                model=model, request_options=options, purpose="model", execution_scope=None)
        projection = HostMediaProjection(coordinator, provider, request, options, prepared,
                                         (context, validate), support, model, support_probe)
        projection.validate()
        return projection
    except BaseException:
        if prepared is not None:
            prepared.release()
        context.__exit__(None, None, None)
        coordinator.get_capability("web.media.request_only").release(request)
        raise
