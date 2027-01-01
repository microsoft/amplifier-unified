"""Independent client presentation over shared session/runtime state.

These records are disposable UI state, not conversation history. Binding is
task-local: an awaited action cannot borrow another browser's current selection.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import math
import re
import time
import uuid
from collections import Counter
from collections.abc import MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar


def _json_digest(encoded: str) -> bytes:
    return hashlib.sha256(encoded.encode('utf-8')).digest()


LOCAL_KEYS = frozenset({"view", "selectedSessionId", "selectedWorkspaceId", "canvas", "canvasTabs", "deviceCommands"})
# Repeat POST /api/clients/attach polls only need persisted updatedAt refreshed
# coarsely (30-day inactivity expiry tolerates 1-hour granularity). Avoiding a
# SQLite write on every 3-second re-attach keeps app.sqlite3 page caches warm.
REATTACH_PERSIST_INTERVAL = 3600.0


def _sanitize_nav_status_collapsed(view):
    """Never persist or restore 'unread' collapsed across launches or client resumes."""
    if isinstance(view, dict) and isinstance(view.get("navStatusCollapsed"), list):
        if "unread" in view["navStatusCollapsed"]:
            view["navStatusCollapsed"] = [
                item for item in view["navStatusCollapsed"] if item != "unread"
            ]


class ClientState(MutableMapping):
    def __init__(self, shared, local, on_dirty=None):
        self.shared, self.local = shared, local
        self._on_dirty = on_dirty

    def _mark_dirty(self):
        if self._on_dirty is not None:
            self._on_dirty()

    def __getitem__(self, key):
        if key in LOCAL_KEYS:
            value = self.local[key]
            if isinstance(value, (dict, list)):
                self._mark_dirty()
            return value
        return self.shared[key]

    def __setitem__(self, key, value):
        if key in LOCAL_KEYS:
            self.local[key] = value
            self._mark_dirty()
        else:
            self.shared[key] = value

    def __delitem__(self, key):
        if key in LOCAL_KEYS:
            del self.local[key]
            self._mark_dirty()
        else:
            del self.shared[key]

    def __iter__(self):
        return iter(self.shared.keys() | (self.local.keys() & LOCAL_KEYS))

    def __len__(self):
        return len(set(self))

    def copy(self):
        return dict(self)

    def snapshot_dict(self):
        """Read-only merged copy of shared and local keys without marking dirty."""
        return {**self.shared, **{key: self.local[key] for key in LOCAL_KEYS if key in self.local}}

    def __deepcopy__(self, memo):
        return copy.deepcopy(dict(self), memo)


class ClientViews:
    def __init__(self, service):
        self.service = service
        self.current = ContextVar("amplifier_client", default=None)
        self.records = {}
        self.saved = {}
        self.dirty = set()
        self.saved_raw_digest = {}
        self._pending_raw_digest = {}
        self.startup_selections = {}
        self.transport_meta = {}
        self._bound_counts = Counter()
        self._last_activity = {}
        self._started_at = time.monotonic()
        self._activity_baseline = None
        service.db.execute("CREATE TABLE IF NOT EXISTS client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        service.db.execute("CREATE TABLE IF NOT EXISTS client_views_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        existing_rows = service.db.execute("SELECT id,value FROM client_views").fetchall()
        baseline_row = service.db.execute(
            "SELECT value FROM client_views_meta WHERE key='activity_baseline'"
        ).fetchone()
        if baseline_row is not None:
            try:
                parsed_base = float(baseline_row[0])
                if math.isfinite(parsed_base):
                    self._activity_baseline = parsed_base
            except (TypeError, ValueError):
                pass
        elif existing_rows:
            # Existing pre-upgrade rows stored creation time rather than last use.
            # Establish a one-time baseline so recently used pre-upgrade clients
            # are never pruned immediately on upgrade.
            self._activity_baseline = time.time()
            was_in_tx = service.db.in_transaction
            try:
                service.db.execute(
                    "INSERT OR IGNORE INTO client_views_meta VALUES ('activity_baseline', ?)",
                    (repr(self._activity_baseline),),
                )
                if not was_in_tx:
                    service.db.commit()
            except Exception:
                pass
        for identity, value in existing_rows:
            self.records[identity] = json.loads(value)
            self.records[identity]["canvasTabs"] = self.records[identity].get("canvasTabs") or {}
            _sanitize_nav_status_collapsed(self.records[identity].get("view"))
            self.saved[identity] = value
            self.saved_raw_digest[identity] = _json_digest(json.dumps(self.records[identity]))
            self.startup_selections[identity] = (
                self.records[identity].get('selectedSessionId'),
                self.records[identity].get('selectedWorkspaceId'))

    @staticmethod
    def _has_ip_peer(remote) -> bool:
        if not isinstance(remote, str):
            return False
        addr = remote.strip()
        if not addr:
            return False
        if addr.lower() == "localhost":
            return True
        try:
            ipaddress.ip_address(addr)
            return True
        except ValueError:
            return False

    def observe_transport(self, identity, request=None, *, remote=None, host=None, user_agent=None):
        """Record ephemeral, non-identifying client locality and platform in memory only.

        Informational hint only, never an authorization signal. Replaces prior metadata
        atomically on each observation so stale values never survive an unknown transport.
        Reuses ``browser_entry._on_this_computer`` when an HTTP request is supplied so
        loopback-forwarded remote browsers (e.g. ``tailscale serve --tcp``) with a
        non-loopback ``Host`` report ``remote`` instead of a false ``local``. A local
        port forward using a ``localhost`` Host (such as ``ssh -L``) cannot be told apart
        from a local browser; a same-machine browser using a LAN/Tailscale hostname
        safely reports ``remote``. Never persists to SQLite and never stores raw IP
        addresses or raw User-Agent headers.
        """
        if not isinstance(identity, str) or identity not in self.records:
            return
        from urllib.parse import urlsplit

        from .browser_entry import _on_this_computer, loopback_host
        from .deployment import canonical_host, is_loopback
        from .setup_page import detect_platform

        meta = {}
        if request is not None:
            peer = request.remote
            transport = getattr(request, "transport", None)
            if transport is not None:
                peername = transport.get_extra_info("peername")
                if isinstance(peername, tuple) and peername and isinstance(peername[0], str):
                    peer = peername[0]
            if self._has_ip_peer(peer):
                meta["locality"] = "local" if _on_this_computer(request) else "remote"
            ua = request.headers.get("User-Agent")
        else:
            if self._has_ip_peer(remote):
                peer_local = loopback_host(remote.strip())
                host_local = True
                if host is not None:
                    try:
                        host_local = is_loopback(canonical_host(urlsplit("//" + host).hostname or ""))
                    except ValueError:
                        host_local = False
                meta["locality"] = "local" if (peer_local and host_local) else "remote"
            ua = user_agent

        if isinstance(ua, str) and ua.strip():
            meta["platform"] = detect_platform(ua).value

        if meta:
            self.transport_meta[identity] = meta
        else:
            self.transport_meta.pop(identity, None)

    def clear_transport_metadata(self):
        self.transport_meta.clear()

    def transport_metadata(self, identity) -> dict[str, str]:
        if not isinstance(identity, str) or identity not in self.records:
            return {}
        return dict(self.transport_meta.get(identity) or {})

    @staticmethod
    def validate(identity):
        if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identity):
            from .errors import AppError
            raise AppError("Choose a valid client ID.")
        return identity

    def attach(self, identity, resume=None, kind="web", *, device=None):
        from .errors import AppError
        self.validate(identity)
        if kind not in {"web", "tui", "native", "api"}:
            raise AppError("Unsupported client kind.")
        if resume is not None:
            self.validate(resume)
        if device is not None:
            for candidate in (identity, resume):
                if candidate is None:
                    continue
                previous = self.records.get(candidate)
                if (candidate == resume and previous is None) or (previous is not None and previous.get('deviceOwner') != device):
                    raise AppError("This client belongs to another connection.", 403)
        if identity not in self.records:
            previous = self.records.get(resume)
            if previous:
                record = copy.deepcopy(previous)
                # Resume keeps one existing private answer-file custodian, not
                # stale cloned arrays that lose uploads still settling in the
                # previous document. Fresh clients never receive this binding.
                record.pop('questionAttachments', None)
                record['questionAttachmentClientId'] = previous.get('questionAttachmentClientId', resume)
                if feedback := getattr(self.service, "feedback", None):
                    feedback.capture_on_attach(resume, identity)
                if additions := getattr(getattr(self.service, "feedback", None), "additions", None):
                    additions.capture_on_attach(resume, previous, record)
                if handoffs := getattr(self.service, "handoffs", None):
                    handoffs.capture_on_attach(resume, previous, record)
            else:
                shared = self.service._state
                first_migration = device is None and not shared.get("clientViewsMigrated")
                skip_drafts = frozenset({
                    "moduleEditor", "themeDraft", "themeDraftName", "providerEditor",
                    "aiConnectionEditor", "routingEditor", "registryDraft", "bundleManager",
                    "bundleDefaultsDraft", "smartToolsEditor", "canvasDraft", "messageEdit",
                    "feedbackDraft", "feedbackFollowupDraft", "feedbackCorrectionDraft",
                    "feedbackLifecycleDraft", "diagnosticsDraft", "maintenanceDraft",
                    "newSessionDraft", "workerDraft", "workspaceDraft", "locationPicker",
                    "newChatText",
                })
                record = {}
                for key in LOCAL_KEYS:
                    if key == "view" and not first_migration and isinstance(shared.get("view"), dict):
                        record["view"] = {
                            k: copy.deepcopy(v)
                            for k, v in shared["view"].items()
                            if k not in skip_drafts
                        }
                    else:
                        record[key] = copy.deepcopy(shared.get(key))
                record["view"] = record.get("view") or {}
                if kind == 'web':
                    record['view']['workSurface'] = 'home'
                    record['view']['navPinned'] = False
                    record['view'].pop('workHomeView', None)
                record["canvas"] = record.get("canvas") or {}
                record["drafts"] = {}
                record["attachments"] = {}
                # Preserve pre-client drafts during the first migration only.
                if first_migration:
                    for session in shared.get("sessions", []):
                        if session.get("draft"):
                            record["drafts"][session["id"]] = session["draft"]
                        if session.get("draftAttachments"):
                            record["attachments"][session["id"]] = copy.deepcopy(session["draftAttachments"])
                    if record["view"].get("draft"):
                        record["drafts"][record["selectedSessionId"] or ""] = record["view"]["draft"]
                    shared["clientViewsMigrated"] = True
                else:
                    record["view"]["draft"] = ""
                    record["view"]["panel"] = None
            if device is not None:
                record['deviceOwner'] = device
            record.update(kind=kind, updatedAt=time.time(), activityTracked=True, deviceCommands=[])
            # A new document may restore its editor and preferences, but not an
            # uncommitted appearance preview or a collapsed Unread status section.
            record["view"]["themePreview"] = False
            _sanitize_nav_status_collapsed(record.get("view"))
            # A new page mounts its own inline viewers. Copying their leases
            # would retain invisible frames and stale commands from the old tab.
            views = record.get('canvasViews', {})
            for view_id, binding in views.pop('inline', {}).items():
                views.get('preferences', {}).pop(view_id + ':' + binding['resourceId'], None)
                views.pop(view_id + 'Binding', None)
            record["canvasTabs"] = record.get("canvasTabs") or {}
            # A new page has no surviving JavaScript memory. Latest opens fresh;
            # reconnecting the same client identity above keeps its binding.
            from .canvas_versions import ordinary_preview
            current = record.get('canvas', {})
            if ordinary_preview(current):
                from .canvas_library import load, scope
                scoped = {**self.service._state, **record}
                if any(row['id'] == current.get('id') and scope(scoped, row)
                       for row in self.service._state.get('canvasArtifacts', [])):
                    load(scoped, self.service.db, current['id'],
                         open_panel=current.get('open', False), version=current.get('selectedVersion'))
                    record['canvas'] = scoped['canvas']
                    # Reload replaces executable state, not the client's choice
                    # to show this exact version inline or as a saved card.
                    if current.get('_presentationDisposed'):
                        record['canvas']['_presentationDisposed'] = True
                    views.pop('primaryBinding', None)
                    views.pop('retained', None)
                    preference = views.get('preferences', {}).get('primary:' + current['id'], {})
                    preference.update(dirty=False, renderReports={})
                    for key in ('activation', 'document', 'interaction', 'events'):
                        preference.pop(key, None)
            setup = record.get('view', {}).get('newSessionDraft') or {}
            location = [setup.get('workspace', ''), setup.get('location')]
            if not record.get('attachmentDraftId') or record.get('attachmentDraftLocation') != location:
                record['attachmentDraftId'] = uuid.uuid4().hex
                record['attachmentDraftLocation'] = location
            self.records[identity] = record
            self.dirty.add(identity)
            if resume:
                shell = self.service.shell.client(resume)
                if shell:
                    shell.update(preview=None, reported=None)
                    shell.pop('preferenceCommand', None)
                    self.service.shell.put("client", identity, shell)
        else:
            now = time.time()
            self._last_activity[identity] = now
            # Refresh persisted updatedAt coarsely when an existing client
            # reattaches so 30-day inactivity expiry measures last use without
            # rewriting SQLite on every polling re-attach.
            record = self.records[identity]
            prev_updated = record.get('updatedAt')
            if (record.get('activityTracked') is not True
                    or isinstance(prev_updated, bool)
                    or not isinstance(prev_updated, (int, float))
                    or not math.isfinite(prev_updated)
                    or abs(now - prev_updated) >= REATTACH_PERSIST_INTERVAL):
                record['updatedAt'] = now
                record['activityTracked'] = True
            # Mark as a dirty candidate so has_unsaved_changes() (saved_raw_digest)
            # persists any genuine reconciliation/canvas_apps.sync() mutations while
            # discarding no-op re-attaches without touching SQLite.
            self.dirty.add(identity)
        # Retire the saved modal route on upgrade. Do not auto-open a new
        # Canvas document over a retained viewer or its edits; the existing
        # Overview/Chat info entry opens the inspector when requested.
        if self.records[identity].get('view', {}).get('panel') == 'context-inspector':
            self.records[identity]['view']['panel'] = None
            self.dirty.add(identity)
        view = self.records[identity].setdefault('view', {})
        if 'navAge' not in view:
            # Import only the former builtin list choice, once. Prefer the list
            # being viewed; retain all other filters and custom module state.
            from .chat_navigation import AGE_SECONDS, DEFAULT_AGE
            from .shell_components import resolved
            shell = (self.service.shell.get('client', identity)
                     or (self.service.shell.get('client', resume) if resume else None) or {})
            composition = shell.get('composition', {'instances': []})
            choices = []
            for instance in resolved(composition):
                if instance['package'] != 'builtin.chats':
                    continue
                local = {**shell.get('baselineView', {}),
                         **shell.get('views', {}).get(instance['id'], {}).get('view', {})}
                search = local.get('navRecentView', {})
                choices.extend([search.get('navAge'), local.get('navAge')]
                               if view.get('workSurface') == 'chats'
                               else [local.get('navAge'), search.get('navAge')])
            choices.extend([view.get('navRecentView', {}).get('navAge'), DEFAULT_AGE])
            view['navAge'] = next(age for age in choices if isinstance(age, str) and age in (*AGE_SECONDS, 'all'))
            self.dirty.add(identity)
        self.reconcile(identity)
        self.selection_revision(identity)
        return self.records[identity]

    def reconcile(self, identity):
        from .canvas_apps import sync
        sync(self.service, identity=identity)
        record = self.records[identity]
        before_sid = record.get("selectedSessionId")
        before_wid = record.get("selectedWorkspaceId")
        before_canvas = record.get("canvas")
        before_canvas_open = before_canvas.get("open") if isinstance(before_canvas, dict) else None
        before_focused = record.get("view", {}).get("canvasFocused")
        self.service.computer_visual.reconcile(identity)
        sid = record.get("selectedSessionId")
        projections = getattr(self.service, '_projections', None)
        index = projections.values.get(('session-index',)) if projections is not None else None
        rows = self.service._state.get('sessions', [])
        position = index.positions.get(sid) if index is not None else None
        if index is not None and (len(rows) != len(index.positions) or sid is not None and
                (position is None or position >= len(rows) or rows[position] is not index.by_id.get(sid))):
            # A command can alter membership before publication invalidates its
            # saved index. Reconcile against live membership, never stale cache.
            index = None
        selected = (index.by_id.get(sid) if index is not None else
                    next((row for row in rows if row['id'] == sid), None))
        directory = getattr(self.service, 'directory', None)
        if selected is None and sid is not None and directory is not None:
            selected = directory.resolve(sid)
        shared_history = self.service._state.get('sharedHistory', {})
        phase = shared_history.get('reconciliation', {}).get('phase')
        catalog_incomplete = bool(shared_history.get('loading') or shared_history.get('error')
                                  or shared_history.get('issues') or shared_history.get('issueCount')
                                  or phase is not None and phase != 'complete')
        startup = self.startup_selections.get(identity)
        # A completed bounded discovery step is not a complete directory.
        # Absence during recovery cannot discard a saved browser selection.
        unchanged = startup == (sid, record.get('selectedWorkspaceId'))
        awaiting_catalog = bool(catalog_incomplete and startup and unchanged and selected is None)
        if awaiting_catalog:
            from .managed_deletion import removed
            awaiting_catalog = not (sid in getattr(self.service, '_forgotten_session_ids', ())
                or sid in getattr(self.service, '_deleted_session_ids', ())
                or removed(self.service.db, identity=sid)
                or record.get('selectedWorkspaceId') in self.service._state.get('hiddenNativeWorkspaces', ()))
        if not awaiting_catalog or selected is not None:
            self.startup_selections.pop(identity, None)
        if sid is not None and selected is None and not awaiting_catalog:
            record["selectedSessionId"] = None
            record["canvas"] = {}
        self.service.computer_visual.reconcile(identity)
        self.service.ink_overlay.reconcile_client(identity)
        from .managed_chats import is_managed
        selected = selected or {}
        managed = is_managed(selected) or (sid is None and is_managed(record.get("view", {}).get("newSessionDraft", {})))
        workspace = record.get("selectedWorkspaceId")
        if managed and workspace is None:
            pass
        else:
            workspaces = self.service._state.get('workspaces', [])
            position = index.workspace_positions.get(workspace) if index is not None else None
            indexed_workspace = (index.workspaces.get(workspace) if index is not None
                                 and len(workspaces) == len(index.workspaces) and position is not None
                                 and position < len(workspaces) and workspaces[position] is index.workspaces.get(workspace)
                                 else None)
            available = indexed_workspace is not None or any(row['id'] == workspace for row in workspaces)
            if not available and not (awaiting_catalog and startup[1] == workspace):
                record["selectedWorkspaceId"] = self.service._state.get("selectedWorkspaceId")
        if record.get('selectedSessionId') is None:
            # Older clients could persist an open Canvas without a chat. Hide
            # that presentation on reconnect; never discard its saved content.
            if record.get('canvas', {}).get('open'):
                record['canvas']['open'] = False
            if record['view'].get('canvasFocused'):
                record['view']['canvasFocused'] = False
        from .canvas_library import restore_body, sync_mcp_context
        restore_body(record.get("canvas", {}), self.service.db)
        if sync_mcp_context(record.get("canvas", {}), self.service._state, self.service.db):
            self.dirty.add(identity)
        # The empty key is the client's pre-conversation draft. Unlike None,
        # it keeps its identity through JSON persistence and reload.
        record["view"]["messageReply"] = copy.deepcopy(record.get("messageReplies", {}).get(record.get("selectedSessionId")))
        draft = record.get("drafts", {}).get(record.get("selectedSessionId") or "", "")
        record["view"]["draftDocument"] = copy.deepcopy(record.get("draftDocuments", {}).get(record.get("selectedSessionId") or ""))
        if record["view"].get("draft") != draft:
            record["view"]["draft"] = draft
            self.dirty.add(identity)
        after_canvas = record.get("canvas")
        after_canvas_open = after_canvas.get("open") if isinstance(after_canvas, dict) else None
        if (record.get("selectedSessionId") != before_sid
                or record.get("selectedWorkspaceId") != before_wid
                or after_canvas_open != before_canvas_open
                or record.get("view", {}).get("canvasFocused") != before_focused):
            self.dirty.add(identity)

    @contextmanager
    def bind(self, identity):
        if identity is not None:
            self.validate(identity)
            if identity not in self.records:
                from .errors import AppError
                raise AppError("Attach this client before using the session service.", 409, code="client_not_attached")
            self._bound_counts[identity] += 1
            self._last_activity[identity] = time.time()
            try:
                self.reconcile(identity)
            except BaseException:
                self._bound_counts[identity] -= 1
                if self._bound_counts[identity] <= 0:
                    self._bound_counts.pop(identity, None)
                raise
        token = self.current.set(identity)
        try:
            yield
        finally:
            self.current.reset(token)
            if identity is not None:
                self._bound_counts[identity] -= 1
                if self._bound_counts[identity] <= 0:
                    self._bound_counts.pop(identity, None)

    def state(self, shared):
        identity = self.current.get()
        if identity is not None:
            return ClientState(shared, self.records[identity], lambda: self.dirty.add(identity))
        return shared

    def current_record(self):
        """Read-only lookup of the bound client record without marking it dirty."""
        identity = self.current.get()
        return self.records.get(identity) if identity is not None else None

    def record(self):
        identity = self.current.get()
        if identity is not None:
            self.dirty.add(identity)
        return self.records.get(identity) if identity is not None else None

    def prepare_draft(self, session_id, text, document=...):
        """Validate retained quoted commentary before a mixed view edit commits."""
        record = self.records[self.current.get()]
        if document is ...:
            previous = record.get("draftDocuments", {}).get(session_id or "")
            old_text = record.get("drafts", {}).get(session_id or "", "")
            document = None
            if previous and text:
                if not text.startswith(old_text):
                    from .errors import AppError
                    raise AppError('Quoted content was kept. Edit its commentary in the composer.', 409)
                document = copy.deepcopy(previous)
                if text != old_text:
                    document['segments'].append({'type': 'text', 'text': text[len(old_text):]})
        return document

    def draft(self, session_id, text, document=...):
        document = self.prepare_draft(session_id, text, document)
        record = self.record()
        key = session_id or ""
        if (record.get("drafts", {}).get(key, "") != text
                or record.get("draftDocuments", {}).get(key) != document):
            # Monotonic: editing and reverting still invalidates an observed revision.
            revisions = record.setdefault("draftRevisions", {})
            revisions[key] = revisions.get(key, 1) + 1
        record.setdefault("drafts", {})[session_id or ""] = text
        documents = record.setdefault("draftDocuments", {})
        if document is None:
            documents.pop(session_id or "", None)
        else:
            documents[session_id or ""] = copy.deepcopy(document)
        if session_id == record.get("selectedSessionId"):
            record["view"]["draft"] = text
            record["view"]["draftDocument"] = copy.deepcopy(document)

    def attachments(self, session):
        record = self.record()
        if record is None:
            if session is None:
                from .errors import AppError
                raise AppError('Attach a client to add files before starting a chat.')
            return session.setdefault("draftAttachments", [])
        return record.setdefault("attachments", {}).setdefault(session["id"] if session else "", [])

    def attachment_draft_id(self):
        """Identity for the private unnamed draft, not the selected chat."""
        record = self.current_record()
        if record is None:
            return None
        setup = record.get('view', {}).get('newSessionDraft') or {}
        location = [setup.get('workspace', ''), setup.get('location')]
        if not record.get('attachmentDraftId') or record.get('attachmentDraftLocation') != location:
            record['attachmentDraftId'] = uuid.uuid4().hex
            record['attachmentDraftLocation'] = location
            self.dirty.add(self.current.get())
        return record['attachmentDraftId']

    def bind_attachment_draft(self, session_id):
        record = self.record()
        identity = self.attachment_draft_id()
        bindings = record.setdefault('attachmentDraftBindings', {})
        bindings[identity] = session_id
        record['attachmentDraftBindings'] = dict(list(bindings.items())[-16:])
        record['attachmentDraftId'] = uuid.uuid4().hex
        self.dirty.add(self.current.get())

    def attachment_target(self, target, expected_draft_id):
        if expected_draft_id is None:
            return target  # Public explicit-chat API retains its existing contract.
        from .errors import AppError
        record = self.record()
        if record is None or target is not None:
            raise AppError('This upload is not bound to an unnamed draft.', 409)
        binding = record.get('attachmentDraftBindings', {}).get(expected_draft_id)
        if binding is not None:
            return binding
        if expected_draft_id != self.attachment_draft_id():
            raise AppError('The original new-chat draft changed. Choose the remaining files again in the intended chat.', 409)
        return None

    def consume_attachments(self, session, attachments):
        """Settle exact uploaded IDs with positive delivery, not the later RPC."""
        consumed = {row['id'] for row in attachments}
        if not consumed:
            return
        # Uploads mint unique IDs. A resumed page can copy the same draft while
        # its send is pending; settle those copies too, but only in this chat.
        # Never use the runtime callback's ambient client or current selection.
        for identity, record in self.records.items():
            draft = record.get('attachments', {}).get(session['id'], [])
            remaining = [row for row in draft if row['id'] not in consumed]
            if len(remaining) != len(draft):
                draft[:] = remaining
                self.dirty.add(identity)
        draft = session.get('draftAttachments', [])
        draft[:] = [row for row in draft if row['id'] not in consumed]

    def project(self, snapshot):
        record = self.current_record()
        if record is None:
            return snapshot
        if handoffs := getattr(self.service, "handoffs", None):
            snapshot["handoffs"] = handoffs.project()
        if feedback := getattr(self.service, "feedback", None):
            snapshot["feedback"] = feedback.followups.project(snapshot.get("feedback", {}))
        snapshot.pop("canvasTabs", None)
        snapshot['canvasWorkspace'] = self.service.canvas_views.project()
        from .canvas_library import presentation
        snapshot["canvasArtifacts"] = [{**row, **copy.deepcopy(presentation(self.service.state, row))}
                                       for row in snapshot.get("canvasArtifacts", [])]
        snapshot["client"] = {"id": self.current.get(), "kind": record["kind"], "protocolVersion": 1,
                              "hostInstanceId": self.service.instance_id, "reconnect": "snapshot"}
        if record['kind'] == 'web':
            snapshot['client']['build'] = self.service.installed_build.project()
            appearance = self.service.appearance.read(self.current.get())
            snapshot['appearance'] = appearance
            if hasattr(self.service, 'client_preferences'):
                snapshot['clientPreferences'] = self.service.client_preferences.project(self.current.get())
            if appearance.get('availability') != 'failed':
                snapshot['view'] = {**snapshot.get('view', {}), **{
                    key: value for key, value in appearance['effective'].items() if key in ('scheme', 'layout')}}
        snapshot["computers"] = self.service.computers.project(snapshot.get("selectedSessionId"))
        snapshot["computerVisual"] = self.service.computer_visual.project(self.current.get())
        snapshot["draftAttachments"] = copy.deepcopy(record.get("attachments", {}).get("", []))
        snapshot["attachmentDraftId"] = self.attachment_draft_id()
        from .cold_display import detached
        snapshot["sessions"] = [detached(row) for row in snapshot.get("sessions", [])]
        for session in snapshot["sessions"]:
            session["draft"] = record.get("drafts", {}).get(session["id"], "")
            session["draftAttachments"] = copy.deepcopy(record.get("attachments", {}).get(session["id"], []))
            session["deepVerificationAuthorized"] = self.service.is_deep_verification_authorized(session["id"])
            if record['kind'] == 'web' and session['id'] == record.get('selectedSessionId'):
                has_media, media_ids = self.service.outputs.media.linked_message_ids(session['id'])
                session['linkedMediaAvailable'] = has_media
                if media_ids and session.get('messages'):
                    session['messages'] = self.service.outputs.media.annotate_messages(session['messages'], media_ids)
                linked = self.service.outputs.store.has_linked_chat_references(session['id'])
                session['linkedChatReferencesAvailable'] = linked
                if linked:
                    import json
                    session['chatReferenceRevision'] = json.dumps([
                        session.get('chatReferenceVersion', 0),
                        self.service.directory.navigation_revision,
                        self.service.directory.workspace_revision,
                        # Archive/restore commits belong to organization, not
                        # directory metadata. Include its unknown epoch too.
                        self.service.shell.resources._epochs({'conversationOrganization'})])
        return snapshot

    def remember_canvas(self, record=None):
        """Keep only presentation, never another copy of an artifact body."""
        record = record if record is not None else self.record()
        if record is None or not record.get('selectedSessionId'):
            return
        canvas = record.get('canvas', {})
        record.setdefault('chatCanvas', {})[record['selectedSessionId']] = {
            'canvas': {key: copy.deepcopy(canvas[key]) for key in
                       ('id', 'open', 'selectedVersion', 'view', '_presentationDisposed') if key in canvas},
            'view': {key: copy.deepcopy(value) for key, value in record['view'].items()
                     if key.startswith('canvas')},
        }

    def restore_canvas(self):
        from .canvas_library import empty, load, restore
        record = self.record()
        if record is None:
            restore(self.service.state, self.service.db)
            return
        saved = record.get('chatCanvas', {}).get(record.get('selectedSessionId'), {})
        for key in list(record['view']):
            if key.startswith('canvas'):
                record['view'].pop(key)
        record['view'].update(copy.deepcopy(saved.get('view', {})))
        record['view'].setdefault('canvasFocused', False)
        views = record.get('canvasViews', {})
        # Inline viewers belong to the displayed conversation, not a future
        # visit. Parent transition guards have already protected dirty edits.
        for identity, binding in views.pop('inline', {}).items():
            views.get('preferences', {}).pop(identity + ':' + binding['resourceId'], None)
            views.pop(identity + 'Binding', None)
        views.pop('retained', None)
        views.pop('primaryBinding', None)
        canvas = saved.get('canvas', {})
        # Deleted artifacts must not make the chat itself impossible to open.
        from .canvas_library import scope
        available = any(row['id'] == canvas.get('id') and scope(self.service.state, row)
                        for row in self.service._state.get('canvasArtifacts', []))
        if available:
            load(self.service.state, self.service.db, canvas['id'],
                 open_panel=bool(canvas.get('open')), version=canvas.get('selectedVersion'))
            record['canvas']['view'] = copy.deepcopy(canvas.get('view', {}))
            if canvas.get('_presentationDisposed'):
                record['canvas']['_presentationDisposed'] = True
        else:
            empty(self.service.state, open_panel=bool(canvas.get('open')) and bool(record.get('selectedSessionId')))

    def selection_revision(self, identity):
        record = self.records[identity]
        canvas = record.get('canvas') or {}
        binding = [record.get('selectedSessionId'), record.get('selectedWorkspaceId'),
                   canvas.get('id'), canvas.get('selectedVersion'), bool(canvas.get('open'))]
        if record.get('_selectionBinding') != binding:
            record['_selectionBinding'] = copy.deepcopy(binding)
            record['selectionRevision'] = record.get('selectionRevision', 0) + 1
            self.dirty.add(identity)
        return record.get('selectionRevision', 0)

    def commit(self, identity, command_id, fingerprint, receipt):
        """Commit a private view with its receipt; the caller owns rollback."""
        db = self.service.db
        if command_id:
            db.execute('INSERT INTO commands VALUES (?,?,?)', (command_id, fingerprint, json.dumps(receipt)))
        written = self.save(identity, defer_ack=True)
        db.commit()
        self.acknowledge(written)

    def publish_presentation(self, identity, previous_revision, receipt, *, include_state):
        """Publish committed layout or Canvas changes to the initiating client's subscriptions."""
        service = self.service
        revision = receipt['revision']
        # The caller updated or invalidated its own projection. Unchanged peers
        # keep their expensive history projections, and receive no frame.
        for key, snapshot in service._client_snapshots.items():
            if snapshot['revision'] == previous_revision:
                service._client_snapshots[key] = {**snapshot, 'revision': revision}
        shared = getattr(service, '_browser_snapshot', None)
        if shared and shared['revision'] == previous_revision:
            service._browser_snapshot = {**shared, 'revision': revision}

        browser = None
        for queue in service.queues:
            if service.queue_clients.get(queue) != identity:
                continue
            session_id = service.queue_sessions.get(queue)
            if session_id is None:
                if browser is None:
                    browser = service.browser_state(respect_http_context=False)
                current = service.queue_snapshot(queue, browser)
            else:
                current = service.session_state(session_id)
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(current)
        if include_state:
            return {**receipt, 'state': service.browser_state()}
        return receipt

    def save(self, identity=None, *, defer_ack=False):
        pending = set(self.dirty) if identity is None else self.dirty.intersection({identity})
        written = {}
        migrated_written = False
        for identity in pending:
            self.remember_canvas(self.records[identity])
            self.selection_revision(identity)
            raw_before = json.dumps(self.records[identity])
            raw_digest = _json_digest(raw_before)
            if self.saved_raw_digest.get(identity) == raw_digest and identity in self.saved:
                self._pending_raw_digest[identity] = raw_digest
                written[identity] = self.saved[identity]
                continue
            if self.saved_raw_digest.get(identity) != raw_digest:
                # Refresh persisted updatedAt ONLY when the client record genuinely
                # changed so 30-day inactivity tracks last use without churning SQLite
                # on false-dirty reads.
                now_ts = time.time()
                self.records[identity]['updatedAt'] = now_ts
                self.records[identity]['activityTracked'] = True
                self._last_activity[identity] = now_ts
                raw_digest = _json_digest(json.dumps(self.records[identity]))
            self._pending_raw_digest[identity] = raw_digest
            value = copy.deepcopy(self.records[identity])
            # The artifact store already owns large bodies. A presentation
            # record keeps only the currently selected artifact and controls.
            canvas = value.get("canvas", {})
            if isinstance(canvas, dict) and canvas.get("kind") == "setup-proxy":
                # Transient local setup proxy views must never persist across host restarts (LH4).
                value["canvas"] = {}
                canvas = value["canvas"]
            artifact = next((a for a in self.service._state.get("canvasArtifacts", []) if a["id"] == canvas.get("id")), None)
            if artifact and artifact.get("body"):
                from .canvas_versions import view_definition
                canvas["contentResource"] = view_definition(artifact, canvas, self.service.db)["body"]
                canvas.pop("content", None)
                canvas.pop("surface", None)
            encoded = json.dumps(value)
            if self.saved.get(identity) != encoded:
                if not migrated_written and self.service._state.get('clientViewsMigrated'):
                    # Commit the one-time draft migration with its private client rows,
                    # including navigation/preference paths that don't save app globals.
                    from .state_records import UPSERT
                    self.service.db.execute(UPSERT, ('global', 'clientViewsMigrated',
                        json.dumps({'present': True, 'value': True})))
                    migrated_written = True
                self.service.db.execute("INSERT OR REPLACE INTO client_views VALUES (?,?)", (identity, encoded))
            written[identity] = encoded
        if not defer_ack:
            self.acknowledge(written)
        return written

    def has_unsaved_changes(self):
        """True only if any dirty client record actually differs from its last acknowledged save.

        Compares raw record JSON digest against saved_raw_digest (so clients with Canvas
        documents whose bodies are externalized to contentResource in saved[]
        still match like-for-like) and prunes false-dirty read entries.
        """
        if not self.dirty:
            return False
        for identity in list(self.dirty):
            record = self.records.get(identity)
            if record is None:
                self.dirty.discard(identity)
                continue
            baseline_digest = self.saved_raw_digest.get(identity)
            if baseline_digest is None:
                saved = self.saved.get(identity)
                baseline_digest = _json_digest(saved) if saved is not None else None
            if baseline_digest is not None and _json_digest(json.dumps(record)) == baseline_digest:
                self.dirty.discard(identity)
                continue
            return True
        return False

    def acknowledge(self, written):
        self.saved.update(written)
        for identity in written:
            digest = self._pending_raw_digest.pop(identity, None)
            if digest is not None:
                self.saved_raw_digest[identity] = digest
            elif identity in self.records:
                self.saved_raw_digest[identity] = _json_digest(json.dumps(self.records[identity]))
        self.dirty.difference_update(written)

    def prune_stale(self, *, max_age_days=30, now=None, startup_grace_seconds=300):
        """Prune disconnected client_views untouched for more than `max_age_days`.

        Caller must hold `service.lock`. Never prunes connected clients (SSE or
        ink-overlay streams), in-flight bound clients, dirty clients, clients with
        pending question attachments (or pointing to a custodian with pending
        question attachments), transitive `questionAttachmentClientId` custodians
        of retained clients, clients missing a valid numeric timestamp, or the
        final remaining client record (preventing legacy pre-client fallback).
        """
        if max_age_days is None or max_age_days < 0:
            return {'removed': 0, 'reclaimedBytes': 0}
        if startup_grace_seconds and (time.monotonic() - self._started_at) < startup_grace_seconds:
            return {'removed': 0, 'reclaimedBytes': 0}
        db = getattr(self.service, 'db', None)
        if db is None or db.in_transaction or len(self.records) <= 1:
            return {'removed': 0, 'reclaimedBytes': 0}
        now = time.time() if now is None else now
        cutoff = now - max_age_days * 86400

        connected = set(getattr(self.service, 'queue_clients', {}).values())
        ink = getattr(self.service, 'ink_overlay', None)
        ink_subs = getattr(ink, '_subscribers', None) if ink is not None else None
        if isinstance(ink_subs, dict):
            for key, sub in ink_subs.items():
                if isinstance(sub, dict) and isinstance(sub.get('client_id'), str):
                    connected.add(sub['client_id'])
                elif isinstance(key, str):
                    connected.add(key)
        connected.update(self._bound_counts.keys())
        current = self.current.get()
        if current is not None:
            connected.add(current)

        def _activity_ts(identity, record):
            ts = record.get('updatedAt')
            if ts is None:
                ts = record.get('lastSeen')
            if ts is None:
                ts = record.get('createdAt')
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
                return None
            # Pre-upgrade records (without activityTracked=True) only recorded
            # creation time, not last use. Bound their age by the upgrade baseline.
            if record.get('activityTracked') is not True and self._activity_baseline is not None:
                ts = max(ts, self._activity_baseline)
            elif record.get('activityTracked') is True:
                # Repeat attach throttles persisted updatedAt by REATTACH_PERSIST_INTERVAL;
                # add that conservative grace so a restart never prunes a client early.
                ts = ts + REATTACH_PERSIST_INTERVAL
            mem = self._last_activity.get(identity)
            if isinstance(mem, (int, float)) and math.isfinite(mem) and mem > ts:
                return mem
            return ts

        custodians_with_qattach = {
            cid for cid, rec in self.records.items()
            if isinstance(rec, dict) and rec.get('questionAttachments')
        }

        retained = set()
        candidates = []  # (activity_ts, identity)
        for identity, record in list(self.records.items()):
            if identity in connected or identity in self.dirty:
                retained.add(identity)
                continue
            if not isinstance(record, dict) or identity in custodians_with_qattach:
                retained.add(identity)
                continue
            custodian = record.get('questionAttachmentClientId')
            if isinstance(custodian, str) and custodian in custodians_with_qattach:
                retained.add(identity)
                continue
            ts = _activity_ts(identity, record)
            if ts is None or ts > cutoff:
                retained.add(identity)
                continue
            candidates.append((ts, identity))

        if not candidates:
            return {'removed': 0, 'reclaimedBytes': 0}

        # Never empty client_views: keep at least the single most recently active
        # client record so legacy pre-client heuristics never reopen after cleanup.
        if not retained:
            candidates.sort(key=lambda item: (item[0], item[1]))
            _, newest = candidates.pop()
            retained.add(newest)

        # Protect transitive questionAttachmentClientId custodians referenced by any retained client.
        queue = list(retained)
        while queue:
            cid = queue.pop()
            rec = self.records.get(cid)
            custodian = rec.get('questionAttachmentClientId') if isinstance(rec, dict) else None
            if isinstance(custodian, str) and custodian in self.records and custodian not in retained:
                retained.add(custodian)
                queue.append(custodian)

        expired = [cid for _ts, cid in candidates if cid not in retained]
        if not expired:
            return {'removed': 0, 'reclaimedBytes': 0}

        reclaimed = 0
        try:
            for cid in expired:
                saved = self.saved.get(cid)
                reclaimed += len(saved.encode('utf-8')) if isinstance(saved, str) else 0
                db.execute("DELETE FROM client_views WHERE id = ?", (cid,))
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            return {'removed': 0, 'reclaimedBytes': 0}

        snapshots = getattr(self.service, '_client_snapshots', None)
        snapshot_prefs = getattr(self.service, '_client_snapshot_preferences', None)
        for cid in expired:
            self.records.pop(cid, None)
            self.saved.pop(cid, None)
            self.saved_raw_digest.pop(cid, None)
            self._pending_raw_digest.pop(cid, None)
            self.startup_selections.pop(cid, None)
            self.transport_meta.pop(cid, None)
            self._last_activity.pop(cid, None)
            if isinstance(snapshots, dict):
                snapshots.pop(cid, None)
            if isinstance(snapshot_prefs, dict):
                snapshot_prefs.pop(cid, None)
        return {'removed': len(expired), 'reclaimedBytes': reclaimed}
