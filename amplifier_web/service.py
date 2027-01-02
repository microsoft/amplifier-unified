"""Durable app state and the shared UI/agent command surface."""
from __future__ import annotations

import asyncio
import copy
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import socket
import time
import uuid
from weakref import WeakValueDictionary

from jsonschema import validate, ValidationError
from .errors import AppError
from .execution import ensure_turn, ingest as ingest_execution, finish as finish_execution, finish_background, interrupt_unfinished, restore_voice_usage
from .execution_working_set import current as current_execution, exact as execution_record, turns_for_inputs
from .updates import CHECK_INTERVAL_HOURS, DEFAULT_CHECK_INTERVAL_HOURS, new_work_paused, work_paused
from .managed_chats import LOCATION
from .attachments import MAX_ENCODED_BYTES
from .external_queue import queue_send as queue_external_send
from .performance_diagnostics import PerformanceDiagnostics, measure, measured, TimedLock
from .side_chat import (SideChats, definitions as side_chat_definitions, guard as guard_side_chat,
                        interests, is_side, redact as redact_side_chats)
from .action_schema import schema, string


_STOP_OBSERVATION = ContextVar('unified_stop_observation', default=None)


def settle_stream(session):
    """Preserve interrupted display text without claiming a completed response."""
    text = session.pop('streaming', None)
    identity = session.pop('streamingId', None)
    input_id = session.pop('streamingInputId', None)
    if text:
        messages = session.setdefault('messages', [])
        from .conversation_participants import interrupted_stream_author
        author = interrupted_stream_author(session, input_id, messages=messages)
        messages.append({
            'id': str(uuid.uuid4()), 'role': 'assistant', 'text': '[Interrupted response]\n\n' + text, 'via': 'call' if str(input_id or '').startswith('voice:') else 'chat',
            'source': 'interrupted-stream', 'partial': True, 'createdAt': time.time(),
            **({'streamId': identity} if identity else {}),
            **({'inputId': input_id} if input_id else {}),
            **author,
        })


def command_fingerprint(action, args, origin, client_id, *, caller_session_id=None):
    # One ledger identity for admission and passive receipt retrieval.
    values = [action, args, origin]
    if client_id is not None and action not in {'conversation.send', 'worker.message'} and (not action.startswith('question.') or action.startswith('question.attachment.')) and not (action=='session.create' and args.get('fromDraft')):
        values.append(client_id)
    # Later-file receipts belong to their conversation even when no browser is
    # attached. This is a stable replay identity, not a fresh permission check.
    if (origin in {'agent', 'system'} and caller_session_id and
            (action in {'session.select', 'conversation.configure', 'bundle.default'} or action.startswith('feedback.attachments.') or
             action.startswith('configuration.operation.') and args.get('sessionId') != caller_session_id or
             action in {'feedback.attachment.add', 'feedback.attachment.remove'} and args.get('feedbackId'))):
        values.append({'sourceSessionId': caller_session_id})
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


ACTION_DEFINITIONS = {
    "runtime.dependencies": ("Inspect exact host and already-running session runtime paths, public artifact package versions, and optional rendering tools. Set verifyImports to probe the six public authoring libraries in isolated child processes. Does not install dependencies, start a session, select a chat or prove rendering success.", schema({"sessionId": string(200), "verifyImports": {"type": "boolean"}}, [])),
    "terminal.prepare": ("Prepare a private, short-lived terminal setup download for a configured service address. Installs on the computer where the user runs it; does not install on the server.", schema({"server": string(500), "platform": {"enum": ["macos-arm64", "linux-arm64"]}, "name": string(80)}, ["server", "platform", "name"])),
    "terminal.devices": ("List enrolled terminal connections without revealing credentials.", schema({})),
    "terminal.revoke": ("Remove one terminal connection's access; accepted work continues on the host.", schema({"id": string(100)}, ["id"])),
    "diagnostics.configure": ("Configure local Context Intelligence capture and explicitly enabled per-server stream routes. API keys are environment references. Changing a destination cancels its queued deliveries; already accepted or in-flight data cannot be recalled.", schema({"config":{"type":"object"},"patch":{"type":"object"}}, [])),
    "diagnostics.test": ("Test saved destination authentication and write access by sending one synthetic probe; no conversation content.", schema({"id":string(100)})),
    "diagnostics.environment": ("Check that a credential environment variable exists in the service without revealing it.",schema({"name":string(200)})),
    "diagnostics.retry": ("Retry failed deliveries still authorized by this destination's current policy; never replay historical unselected data.",schema({"id":string(100)})),
    "diagnostics.records": ("Read retained diagnostics by session and stream glob, newest first. Continue using nextBefore. Metadata is the default; conversation text is captured only if explicitly enabled.",schema({"sessionId":string(200),"stream":string(100),"before":{"type":"integer","minimum":1},"limit":{"type":"integer","minimum":1,"maximum":100}},[])),
    "diagnostics.export": ("Download the explicitly inspected page of local Context Intelligence records as JSONL, including only those visible records.",schema()),
    "workspace.add": ("Register an existing workspace folder and use it for new chats", schema({"path":string(4000),"name":string(200),"fromDraft":{"type":"boolean"}},["path"])),
    "workspace.list": ("List available workspace folders, including empty workspaces, with bounded search. Saved chats come from native history.", schema({"query":string(500),"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":100}},[])),
    "workspace.prepare": ("Resolve a name and snapshot an optional starter without creating files or chats. Inspect disposition and exact starter before creating.", schema({"name":string(200),"root":string(4000),"starterId":string(100)},["name"])),
    "workspace.create": ("Create the reviewed workspace plan with a stable command ID. fromDraft preserves the unsent chat and selects the result. Legacy explicit path remains supported.", schema({"planId":string(100),"path":{**string(4000),"minLength":1},"name":string(200),"fromDraft":{"type":"boolean"}},[])),
    "workspace.select": ("Select the workspace used for new chats and canvas files", schema({"id":string(100)})),
    "workspace.archive": ("Archive a workspace without deleting files, stopping work or changing chat history.", schema({"id":string(100)})),
    "workspace.restore": ("Restore an archived workspace to active navigation.", schema({"id":string(100)})),
    "workspace.rename": ("Rename a workspace registration", schema({"id":string(100),"name":string(200)})),
    "workspace.remove": ("Remove a workspace registration without deleting folders or chats", schema({"id":string(100)})),
    "workspace.previewFile": ("Read up to 512 KiB of a file inside an available registered workspace without opening a chat. Never executes content or changes selection.", schema({"workspace":string(4000), "path":string(4000)}, ["workspace", "path"])),
    "workspace.pin": ("Pin or unpin a registered workspace, including one with no chats. A passive ordered app preference, independent of chat pins, selection and recency. Unavailable registrations retain their pins; explicit removal prunes them.", schema({"id": {**string(100), "minLength": 1}, "pinned": {"type": "boolean"}}, ["id", "pinned"])),
    "workspace.pinOrder": ("Reorder every currently pinned workspace ID exactly once, including unavailable folders. Read the complete pinnedWorkspaceIds vector from shell.query; no selection or execution.", schema({"ids": {"type": "array", "maxItems": 10000, "uniqueItems": True, "items": {**string(100), "minLength": 1}}})),
    "workspace.starters.list": ("List built-in and custom workspace starters. Reading never creates files or changes existing workspaces.", schema()),
    "workspace.starters.save": ("Create or revise a custom starter. Built-ins are immutable; updates need the observed starter revision. Changes affect future plans only.", schema({"id":string(100),"expectedRevision":{"type":"integer","minimum":1},"starter":{"type":"object"}},["starter"])),
    "workspace.starters.duplicate": ("Copy a starter into an independent custom definition without creating a workspace.", schema({"id":string(100),"name":string(200)},["id"])),
    "workspace.starters.remove": ("Delete only a custom starter definition, never its created workspaces or files.", schema({"id":string(100),"expectedRevision":{"type":"integer","minimum":1}})),
    "workspace.setup.inspect": ("Inspect retained setup status, exact repository revisions, preserved instruction files and failed imports. Does not retry work.", schema({"workspaceId":string(100)})),
    "workspace.setup.retry": ("Explicitly retry only unfinished setup steps at the observed receipt revision. Completed repositories are untouched; interrupted unknown imports require inspection.", schema({"workspaceId":string(100),"expectedRevision":{"type":"integer","minimum":1}})),
    "workspace.setup.reconcile": ("Inspect retained unknown imports with local read-only Git checks and record their observed qualification. Does not fetch, clone, reset or delete files.", schema({"workspaceId":string(100)})),
    "workspace.resources.list": ("Read retained external resource inventory; recording is not teardown.", schema({"workspaceId":string(100)})),
    "workspace.resources.add": ("Record an external resource and its owner. Does not create or delete infrastructure.", schema({"workspaceId":string(100),"kind":string(1000),"resourceId":string(1000),"owner":string(1000),"note":string(1000)},["workspaceId","kind","resourceId","owner"])),
    "workspace.resources.update": ("Record observed resource status with evidence at an exact revision. Never performs teardown or treats observation as ownership.", schema({"workspaceId":string(100),"id":string(100),"expectedRevision":{"type":"integer","minimum":1},"status":{"enum":["active","reaped","observed_absent"]},"evidence":string(4000)})),
    "canvas.show": ("Save a durable artifact and choose one full presentation: canvas (default), inline, or saved (compact card only). Inline needs an attached client and an originating turn, and preserves unrelated Canvas work. Direct content creates an artifact; a canonical file reuses its tab and versions changes. Formats: sandboxed HTML, interactive MCP App (kind:'mcp-app', standard MCP Apps 2026-01-26 HTML/JS that completes ui/initialize -> ui/notifications/initialized over window.parent.postMessage, with optional initial data object, live theme/resize hostContext, and ui/update-model-context feedback), Markdown, Mermaid, DOT, structured data, text, code, image, PDF workspace files (20 MB, read-only original download), auto-detected file, Babylon.js HTML, A2UI, browser URL, live Settings, context-inspector or side-chat (sessionId is the main chat; its one side chat, allowed to the person or that chat's root agent). PDF/browser/A2UI/mcp-app/Settings/context-inspector/side-chat open in Canvas, not inline. Live views accept no body or path. HTML/Babylon/mcp-app files support 20 MB; embedded data/blob media only, no remote media. Browser embedding can fail; inspect render reports. A2UI supports Text, Row, Column, Card, Button and Divider. Saving is not render verification.", schema({"kind":{"enum":["auto","text","markdown","code","html","mermaid","dot","json","jsonl","image","pdf","a2ui","browser","babylon","mcp-app","settings","context-inspector","side-chat"]},"title":string(200),"content":string(7000000),"path":string(4000),"url":string(4000),"sessionId":string(200),"clientId":string(100),"surface":{"type":"object"},"data":{"type":"object"},"presentation":{"enum":["canvas","inline","saved"],"default":"canvas"}},["kind"])),
    "canvas.view": ("Adjust shared canvas viewer controls", schema({"id":string(100),"patch":schema({"source":{"type":"boolean"},"help":{"type":"boolean"},"reload":{"type":"number","minimum":0},"zoom":{"type":"number","minimum":0.2,"maximum":64},"panX":{"type":"number","minimum":-10000,"maximum":10000},"panY":{"type":"number","minimum":-10000,"maximum":10000},"engine":{"enum":["dot","neato","fdp","sfdp","circo","twopi"]},"node":string(500),"query":string(500)}, [])})),
    "canvas.report": ("Report browser rendering success or failure for a canvas part; this is display evidence only", schema({"id":string(100),"part":string(100),"status":{"enum":["pending","ready","unverified","error"]},"message":string(2000),"sourceLine":{"type":"integer","minimum":1},"parts":{"type":"array","maxItems":99,"uniqueItems":True,"items":{"type":"string","pattern":"^fence-[0-9]+$","maxLength":100}},"partsComplete":{"type":"boolean"}},["id","part","status"])),
    "canvas.snapshot": ("Report visible HTML preview text and standard controls as untrusted display data", schema({"id":string(100),"document":schema({"text":string(16000),"controls":{"type":"array","maxItems":100,"items":schema({"id":string(100),"tag":string(30),"type":string(30),"label":string(200),"value":string(4000),"disabled":{"type":"boolean"}},["id","tag","type","label","value","disabled"])}})})),
    "canvas.interact": ("Operate a standard HTML preview control from the current canvas.document snapshot. Never executes arbitrary JavaScript.", schema({"id":string(100),"controlId":string(100),"event":{"enum":["click","input"]},"value":string(4000)},["id","controlId","event"])),
    "canvas.copyPath": ("Copy the selected artifact file path on the app server, absolute or relative to its original workspace; never opens a file or submits a message.", schema({"id":string(100),"format":{"enum":["absolute","relative"]}},["id","format"])),
    "canvas.copy": ("Copy the current canvas source to the browser clipboard", schema({"id":string(100)})),
    "canvas.openAttachment": ("Open a sent text attachment from the currently displayed conversation in Canvas; never submits or replays work.", schema({"sessionId":string(200),"id":string(32),"clientId":string(200)}, ["sessionId","id"])),
    "canvas.openGif": ("Open an exact retained assistant GIF in the originating browser client's Canvas, only on an explicit UI click. Does not send, generate, or attach anything.", schema({"sessionId":string(200),"messageId":string(200),"id":string(100),"version":{"type":"integer","minimum":1},"sha256":{"type":"string","pattern":"^[a-f0-9]{64}$"},"clientId":string(200)}, ["sessionId","messageId","id","version","sha256"])),
    "canvas.openFile": ("Open a local file in Canvas for the selected chat and its unchanged workspace. Exact artifact references verify reported bytes in the recorded execution folder. Optional showConversation opens the named chat from that workspace's Files page atomically with a successful preview; stale pages and unavailable files do not navigate. Never submits a message.", schema({"sessionId":string(200),"workspace":string(4000),"path":string(4000),"clientId":string(200),"showConversation":{"type":"boolean"},"referenceRequestId":string(200),"referenceResponseRevision":{"type":"integer","minimum":1},"expectedSha256":{"type":"string","pattern":"^[a-f0-9]{64}$"}}, ["sessionId","workspace","path"])),
    "canvas.download": ("Download the current canvas source", schema({"id":string(100)})),
    "canvas.openExternal": ("Open the active browser preview URL in a browser tab; popup permissions may apply", schema({"id":string(100)})),
    "canvas.select": ("Present an existing artifact in canvas (default), inline, or saved (compact card only), without creating content or replaying work. A source-bound presentation requires an exact version and either publication messageId or questionId plus immutable questionContentRevision, never both. Inline requires one of these bindings. Omit version for Latest in Canvas; exact versions are read-only unless liveIfLatest is true for a non-question Canvas MCP App whose version is still latest. Preserves unrelated Canvas and drafts; dirty transitions refuse. Moving a mounted HTML/3D preview requires an explicit UI resetPreview choice, never an agent reset. Does not force full-frame focus. Supply clientId when needed.", schema({"id":string(100),"clientId":string(100),"sessionId":string(200),"version":{"type":"integer","minimum":1},"messageId":string(200),"questionId":string(200),"questionContentRevision":{"type":"integer","minimum":1},"presentation":{"enum":["canvas","inline","saved"],"default":"canvas"},"resetPreview":{"type":"boolean"},"liveIfLatest":{"type":"boolean"}}, ["id"])),
    "canvas.visibility": ("Show or hide this client's retained Canvas viewer without discarding edits. Bind sessionId and canvasId from the current state; optionally address an attached clientId.", schema({"open":{"type":"boolean"},"sessionId":{"type":["string","null"]},"canvasId":{"type":["string","null"]},"clientId":string(200)},["open","sessionId","canvasId"])),
    "canvas.reopen": ("Show this chat's canvas and saved artifacts", schema()),
    "canvas.tabClose": ("Close a canvas tab and collapse Canvas when the last open tab closes; keep the artifact in chat history", schema({"id":string(100)})),
    "canvas.close": ("Close the canvas without losing its content", schema()),
    "canvas.event": ("Record an A2UI button interaction in shared agent-visible state", schema({"surfaceId":string(100),"componentId":string(100),"name":string(200),"value":{}},["surfaceId","componentId","name"])),
    "session.draft": ("Open configurable new-chat setup without creating a conversation or starting work. Optional workspaceId binds an explicit workspace path to an available registration. Edit view.newSessionDraft. The user must submit the first message to create this chat; an agent cannot finish this through raw session.create. For an authorized task in the caller's inherited workspace, use coordination.create instead. For an authorized independent chat and opening brief in another existing folder, including unattended Full access, use session.handoff.start without a second confirmation; use session.handoff.propose for suggestions.", schema({"workspace": string(4000), "workspaceId": {**string(100), "minLength": 1}, "location": LOCATION}, [])),
    "session.create": ("Create a conversation through the human UI or host-managed creation flow. Direct agent calls are refused, including after session.draft; coordination.create commissions a task in the caller's inherited workspace, not an independent chat in another folder. session.handoff.start creates and delivers an independent chat directly under Full access or an explicit user request; session.handoff.propose reserves human review for suggestions; session.handoff.read inspects its durable outcome without replay. location.kind managed allocates a private app-owned folder (not a security sandbox); workspace uses an existing or explicitly supplied new folder. Reviewed inheritance does not copy history, tasks or running work; select:false preserves the view. agentCreated:true marks a new root chat as agent-created for sidebar filtering without changing permissions. purpose creates (or reuses an idle matching) internal session omitted from chat lists, never selected, e.g. terminal-tool. expectedDraftId guards the originating private unnamed draft during fromDraft creation. Optional executionSessionId binds a native conversation's Foundation execution session ID independently of conversation id.", schema({"id": string(100), "executionSessionId": {**string(100), "minLength": 1}, "location": LOCATION, "title": string(200), "purpose": {"type": "string", "pattern": "^[a-z][a-z0-9_.-]{0,79}$"}, "bundle": string(2000), "workspace": string(4000), "select": {"type": "boolean"}, "agentCreated": {"type": "boolean"}, "fromDraft": {"type": "boolean"}, "expectedDraftId": {"type": "string", "pattern": "^[a-f0-9]{32}$"}, "selection": {"type": "object", "properties": {"instance": string(200), "model": string(500), "effort": string(100)}, "additionalProperties": False}, "inheritConfiguration": schema({"sessionId": string(200), "configurationHash": string(100)}, ["sessionId", "configurationHash"]), "scheduledRun": schema({"sessionId": string(200), "runId": string(200)}, ["sessionId", "runId"])}, [])),
    "session.plans": ("Read current plan progress and recorded trajectory for up to 50 chats without selecting them. Include items for at most one chat to inspect its todo list.", schema({"ids":{"type":"array","minItems":1,"maxItems":50,"uniqueItems":True,"items":string(200)},"includeItems":{"type":"boolean"}},["ids"])),
    "session.select": ("Select an existing conversation without preparing a runtime or sending input. Agents require an originating or explicitly named connected client displaying the calling chat; no detached/global fallback. The selection receipt is not render confirmation; session.selection reads its current client-bound status. Saved chatReference and peerPreview proofs remain UI-only.", schema({"id": string(100), "clientId": string(100), "chatReference": schema({
        "id": string(100), "version": {"type": "integer", "minimum": 1},
        "sourceSessionId": string(200), "messageId": string(200),
        "expectedRevision": {"type": "integer", "minimum": 1}},
        ["id", "version", "sourceSessionId", "messageId", "expectedRevision"]),
        "peerPreview": schema({"proof": string(4096), "sourceSessionId": string(200)}, ["proof", "sourceSessionId"])}, ["id"])),
    "session.selection": ("Read current non-content selection metadata for your exact saved navigation command. Passive: does not select, read drafts/history, prepare a runtime or repeat the command. A selected host view is not proof of browser rendering.", schema({"commandId": string(200)}, ["commandId"])),
    "peer.preview": ("Inspect a receipt-bound source in a read-only Canvas preview without selecting or starting it.", schema({
        "proof": string(4096), "sourceSessionId": string(200)}, ["proof", "sourceSessionId"])),
    "session.warm": ("Prepare a conversation in the background without sending input or requesting takeover. A Full-access agent may prepare another Full-access chat, except another manager's commissioned worker.", schema({"id": string(200)})),
    "runtime.retention.update": ("Set this host's idle worker count, lifetime, and optional warm RSS budget", schema({"patch": {
        "type": "object", "properties": {
            "max_warm_workers": {"type": "integer", "minimum": 0},
            "idle_timeout_hours": {"type": "number", "minimum": 0},
            "max_warm_rss_mb": {"anyOf": [{"type": "number", "exclusiveMinimum": 0, "maximum": 16777216}, {"type": "null"}]}}, "additionalProperties": False}}, ["patch"])),
    "session.takeover": ("Explicitly request execution ownership here; the current owner saves and releases automatically.", schema({"id": string(200)})),
    "session.rename": ("Rename a conversation", schema({"id": string(100), "title": string(200)})),
    "session.naming.backfill": ("Name existing chats that still have a fallback or placeholder title and Auto naming on, without starting a conversation worker or replaying work: one naming call per chat with the default provider, at most two at a time. Manual and generated names, Auto=false, busy chats and worker/internal sessions are skipped. Omit ids to take the most recent eligible chats up to limit (default 20, max 200). Progress is each chat's naming.status; the summary (named, skipped and failed with reasons) is /namingBackfill.", schema({"ids": {"type": "array", "items": string(100), "maxItems": 200}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, [])),
    "session.naming": ("Enable or disable future automatic naming, or generate a name once without sending a chat turn. Regeneration preserves the Auto preference and rejects late results after a newer edit.", schema({"id": string(100), "automatic": {"type": "boolean"}, "regenerate": {"const": True}}, ["id"])),
    "session.pin": ("Pin or unpin a top-level chat in workspace and All chats lists. This app preference does not change shared conversation files.", schema({"id": {**string(200), "minLength": 1}, "pinned": {"type": "boolean"}}, ["id", "pinned"])),
    "session.deletePreview": ("Inspect permanent deletion scope for an idle chat. Managed chats remove their owned files and history; workspace chats remove saved chat history while keeping all workspace files on disk. Includes ownership-aware Git status and linked worktree warnings.", schema({"id": string(100)})),
    "session.promoteToWorkspace": ("Promote an idle managed chat folder in place into a registered workspace, preserving its conversation ID, history, files, and Git repositories so future chats and worktrees can share the folder and chat deletion preserves workspace files.", schema({"id": string(100), "name": string(200)}, ["id"])),
    "session.delete": ("Permanently delete an idle chat after explicit user confirmation. Interactive UI callers may omit confirmationToken; non-UI/agent callers must supply an unexpired confirmationToken from session.deletePreview. Managed chats remove their owned folder and history; workspace chats remove saved chat history while keeping all workspace files on disk. Active work refuses.", schema({"id": string(100), "confirmationToken": string(100)}, ["id"])),
    "session.export": ("Freeze user-visible Markdown history. Optional scope=all/from/range uses exact fromMessageId/throughMessageId boundaries; minimal omits nonessential metadata. destination=none previews an immutable snapshot with counts/size; read result.statePath with get_state and follow every nextOffset for exact text, then session.exportDeliver can deliver those reviewed bytes. Use format=markdown for readable text; the snapshot stays unchanged as the conversation continues. Hidden instructions, reasoning and tool payloads are omitted; visible text is not automatically redacted. Default JSON is unchanged.", schema({"id": string(200), "format": {"enum": ["json", "markdown"]}, "scope": {"enum": ["all", "from", "range"]}, "fromMessageId": string(200), "throughMessageId": string(200), "minimal": {"type": "boolean"}, "includeExecution": {"type": "boolean"}, "includeConversationId": {"type": "boolean"}, "includeTimestamps": {"type": "boolean"}, "includeReferenceIds": {"type": "boolean"}, "destination": {"enum": ["download", "clipboard", "none"]}}, ["id"])),
    "session.exportDeliver": ("Copy or download an existing reviewed Markdown snapshot without rereading or rerunning its conversation. Delivery requires a connected browser; inspect view.conversationExport for its delivery report. A download receipt means started, not proof of a saved file.", schema({"id": string(200), "clientId": string(200), "snapshotId": string(200), "destination": {"enum": ["download", "clipboard"]}}, ["id", "snapshotId", "destination"])),
    "session.exportResult": ("Report conversation export browser delivery; a download report means started, not proof of a saved file.", schema({"requestId": string(100), "status": {"enum": ["ready", "error"]}, "message": string(2000)}, ["requestId", "status"])),
    "session.titlePreview": ("Read a bounded first-message label for one unnamed chat without loading its history or running work.", schema({"sessionId": string(200)}, ["sessionId"])),
    "session.inspect": ("Inspect conversation identity, status and recorded failure without running work.", schema({"id": string(200)}, ["id"])),
    "session.recover": ("Create an independent recovery copy with readable history, excluding old native tool/image payloads. Preserve the original and safety stops. Never start or replay work.", schema({"id": string(200)}, ["id"])),
    "session.fork": ("Fork conversation history through an optional user turn or exact saved user message", schema({"id": string(100),"turn":{"type":"integer","minimum":1},"afterMessageId":string(200)},["id"])),
    "message.copy": ("Copy the entire message text as Markdown on the connected browser",schema({"sessionId":string(200),"messageId":string(200)})),
    "message.copyResult": ("Report clipboard success or failure",schema({"requestId":string(100),"status":{"enum":["ready","error"]},"message":string(2000)},["requestId","status"])),
    "message.edit": ("Edit a user message and regenerate in the current conversation (mode current), or fork a new conversation (mode fork, also the legacy default). Later active context is replaced; original events and external tool effects remain.",schema({"sessionId":string(200),"messageId":string(200),"text":string(100000),"mode":{"enum":["current","fork"]}},["sessionId","messageId","text"])),
    "conversation.send": ("Send a message to this conversation. Its native owner chooses live provider steering first when ready, otherwise the next model-request boundary within the current turn, or a new turn when idle. expectedInterruptionRevision fences intent captured before Stop; it never chooses a route. expectedGenerationId explicitly requests strict steering of only that run; an ended or changed run is refused, never converted into new work.", schema({"sessionId":string(200),"text": string(100000), "expectedSource":schema({"workspace":{"type":["string","null"],"minLength":1,"maxLength":4000},"nativeIdentity":{**string(200),"minLength":1}},["workspace","nativeIdentity"]), "document":{"type":"object"}, "expectedGenerationId":{**string(128),"minLength":1}, "expectedInterruptionRevision":{"type":"integer","minimum":0}, "preserveDraft":{"type":"boolean"}, "replyId":string(64), "attachmentIds":{"type":"array","maxItems":8,"uniqueItems":True,"items":string(32)}, "via": {"enum": ["chat", "text", "call"]}}, ["text"])),
    "attachment.add": ("Attach a file or image up to 32 MB to a conversation draft. Provider-specific image limits still apply. expectedDraftId binds an upload admitted from an unnamed browser draft, including its exact creation handoff.", schema({"sessionId":{"type":["string","null"],"maxLength":200},"expectedDraftId":{"type":"string","pattern":"^[a-f0-9]{32}$"},"name":string(200),"base64":string(MAX_ENCODED_BYTES),"source":{"type":"string","enum":["clipboard-text"]}},["name","base64"])),
    "attachment.remove": ("Remove an attachment from a conversation draft", schema({"sessionId":{"type":["string","null"],"maxLength":200},"id":string(32)},["id"])),
    "conversation.delivery": ("Check a saved input's delivery without sending or starting work. Missing evidence remains uncertain.", schema({"sessionId": string(200), "inputId": string(200)}, ["sessionId", "inputId"])),
    "conversation.pause": ("Pause this exact active run at its native boundary. The request does not claim completion; repeat the same command ID to inspect its outcome without sending it again.", schema({"sessionId": {**string(200), "minLength": 1}, "generationId": {**string(128), "minLength": 1}, "interruptionRevision": {"type": "integer", "minimum": 0}}, ["sessionId", "generationId", "interruptionRevision"])),
    "conversation.resume": ("Resume the exact saved pause in this conversation. Preserve its original turn and input; Cancel or changed ownership refuses admission. A Full-access agent may resume another Full-access chat, except another manager's commissioned worker. Repeat the same command ID to observe an uncertain request without replay.", schema({"sessionId": {**string(200), "minLength": 1}, "epoch": {**string(128), "minLength": 1}, "interruptionRevision": {"type": "integer", "minimum": 0}}, ["sessionId", "epoch", "interruptionRevision"])),
    "conversation.retry": ("Explicitly resend an unconfirmed latest message, preserving its input identity and attachments. Unknown delivery requires confirmUncertain after the user accepts that prior effects might repeat. Never call as a passive check.", schema({"sessionId": string(200), "inputId": string(200), "confirmUncertain": {"type": "boolean"}}, ["sessionId", "inputId"])),
    "conversation.stop": ("Stop session execution. Optional expectedExecution fences the original Stop intent against newer input or another interruption. Optional participantId='local' in a mixed room cancels only the local Amplifier participant without interrupting concurrent external peers.", schema({"sessionId": string(200), "participantId": {"enum": ["local"]}, "expectedExecution": schema({
        "interruptionRevision": {"type": "integer", "minimum": 0},
        "inputId": {"type": ["string", "null"], "maxLength": 200}}, ["interruptionRevision", "inputId"])}, [])),
    "worker.spawn": ("Start a worker lane for heavier work", schema({"sessionId": string(200), "instruction": string(100000), "bundle": string(2000)}, ["instruction"])),
    "worker.stop": ("Stop one worker lane", schema({"sessionId": string(200), "id": string(100)}, ["id"])),
    "worker.message": ("Send a follow-up to an active persistent worker", schema({"sessionId": string(200), "id": string(100), "text": string(100000)}, ["sessionId", "id", "text"])),
    "worker.steer": ("Send a correction to a worker", schema({"sessionId": string(200), "id": string(100), "text": string(100000)}, ["id", "text"])),
    "approval.respond": ("Respond to an Amplifier permission request", schema({"sessionId": string(200), "id": string(100), "decision": {"enum": ["allow", "deny", "approve", "reject"]}, "optionId": string(200), "comment": string(4000), "expectedRequestHash": string(64), "expectedApprovalScope": string(64)}, ["id", "decision"])),
    "presentation.dismiss": ("Hide exact observed updates across this owner's clients without reading, answering, approving or stopping work.", schema({"items":{"type":"array","minItems":1,"maxItems":100,"items":schema({"id":string(1024),"fingerprint":string(100)},["id","fingerprint"])}},["items"])),
    "attention.read": ("Mark reviewed attention items as read without resolving the underlying condition. Reviewing the exact conversation error clears its historical navigation marker without changing saved errors, replaying work, or answering questions/approvals. Include fingerprints from /attention/items to avoid acknowledging newer results by mistake.", schema({"ids":{"type":"array","items":string(300),"maxItems":500},"fingerprints":{"type":"object","maxProperties":500,"additionalProperties":string(100)}},["ids"])),
    "view.update": ("Change panels, modality, draft, appearance or layout. Chat controls: panel=runtime, runtimeDraft.tab=overview/direction/limits/tools/computer. runtimeDraft.section reveals a known section (overview, direction, limits, tools, computer, screen-source, desktop-host, capture), opens its tab/panel and increments revealRevision; repeat requests reveal again. For visible agent navigation, choose clientId from canvasContext.connectedClientIds; disconnected saved clients are ineligible. Supply clientId when multiple connected browsers display the calling chat; opening controls never grants capture permission. Optional sessionId binds draft updates to that conversation without changing selection; null saves the attached client's draft before a conversation exists. Agent draft updates are limited to the calling conversation; other saved chats and the new-chat draft remain private. Canvas: canvasWidth and canvasOverviewWidth (300–16384 preferred pixels, separate artifact and overview widths), canvasFocused (full frame), canvasControlsPinned/Expanded (booleans). Navigation: navWidth (216–16384 preferred pixels), navPinned/Expanded (booleans). Workspace explorer: navWorkspacePath browses folders from /workspaceExplorer without selecting a chat, navWorkspaceFilter searches paths or aliases with case-insensitive fnmatch or plain text, navWorkspacePage selects a 1-based page, navWorkspaceAncestorsOpen toggles the ancestor menu. Use view.update workSurface=workspaces/chats/workspace and workWorkspaceId to browse without changing the active chat or its execution folder; workSurface=chat shows the selected conversation. Use session.select with an explicit id to open a particular chat. workWorkspaceTab=chats/work/files/details changes the workspace page tab. Use workspace.select to change the active workspace. Browser fits widths to the available space, preserving a 360px chat.", schema({"patch": {"type": "object"}, "clientId": string(100), "sessionId": {"type": ["string", "null"], "minLength": 1, "maxLength": 200}}, ["patch"])),
    "providers.credentials": ("Check provider credential environment availability without revealing values",schema({"sessionId":string(200),"module":string(200),"envVar":string(200)},["module"])),
    "providers.reorder": ("Save complete provider preference order atomically; expectedIds must match the current order",schema({"ids":{"type":"array","uniqueItems":True,"maxItems":1000,"items":string(200)},"expectedIds":{"type":"array","items":string(200)},"scope":{"enum":["global","project","local"]},"sessionId":string(200)},["ids","expectedIds"])),
    "bundles.reorder": ("Save composition order of enabled app capabilities; excludes standalone aliases",schema({"ids":{"type":"array","uniqueItems":True,"maxItems":1000,"items":string(200)},"expectedIds":{"type":"array","items":string(200)}},["ids","expectedIds"])),
    "providers.move": ("Reorder saved provider connections",schema({"id":string(200),"beforeId":{"type":["string","null"]},"scope":{"enum":["global","project","local"]},"sessionId":string(200)},["id"])),
    "locations.create": ("Create a new folder inside the chosen existing parent. Does not create a workspace registration or conversation.",schema({"path":string(4000),"name":string(255),"controlId":string(200)},["path","name","controlId"])),
    "locations.list": ("Browse local folders and files for a location control",schema({"path":string(4000),"directoriesOnly":{"type":"boolean"},"controlId":string(200)},["controlId"])),
    "providers.schema": ("Read a provider module’s configuration fields and choices",schema({"module":string(200),"id":string(200),"sessionId":string(200)},["module"])),
    "configuration.defaults": ("Resolve new-chat bundle and model without creating a conversation",schema({"location": LOCATION,"workspace":string(4000),"bundle":string(4000)},[])),
    "providers.list": ("List provider connections and setup status without creating a conversation",schema({"refresh":{"type":"boolean"},"location": LOCATION,"sessionId":string(200),"workspace":string(4000)},[])),
    "providers.save": ("Add or edit a provider connection",schema({"sessionId":string(200),"id":string(200),"previousId":string(200),"label":string(120),"module":string(200),"source":string(4000),"config":{"type":"object"},"apiKey":string(16000),"apiKeyEnv":string(200),"useGitHubCli":{"type":"boolean"},"scope":{"enum":["global","project","local"]}},["module","config"])),
    "providers.rename": ("Rename a saved provider connection's display label without changing credentials or configuration",schema({"sessionId":string(200),"id":string(200),"label":string(120),"scope":{"enum":["global","project","local"]}},["id","label"])),
    "providers.finishSetup": ("Save a connection's default model and optional reasoning effort while preserving credentials, other provider fields and model rules. Omitted effort preserves it; null uses the provider default, distinct from the literal effort none. expectedModel rejects a stale default edit. Optionally initialize balanced routing only for the first connection without custom routing.",schema({"sessionId":string(200),"id":string(200),"model":string(200),"effort":{"type":["string","null"],"maxLength":100},"expectedModel":string(200),"scope":{"enum":["global","project","local"]},"initializeRouting":{"type":"boolean"}},["id","model"])),
    "providers.decisionModels": ("List installed optional decision backends and saved per-surface preferences. No inference or credential discovery.", schema({"sessionId":string(200),"workspace":string(4000),"location":LOCATION}, [])),
    "providers.imageModels": ("Discover compatible image models through a saved connection without generating an image",schema({"location":LOCATION,"id":string(200),"sessionId":string(200),"workspace":string(4000),"refresh":{"type":"boolean"}},["id"])),
    "providers.remove": ("Remove a provider connection",schema({"sessionId":string(200),"id":string(200),"scope":{"enum":["global","project","local"]}},["id"])),
    "providers.testMessage": ("Send a small real inference request using a saved provider and model. May incur provider usage charges. Creates no conversation.",schema({"id":string(200),"sessionId":string(200),"workspace":string(4000),"model":string(200)},["id"])),
    "providers.test": ("Test a configured provider",schema({"id":string(200),"sessionId":string(200)},["id"])),
    "providers.models": ("Browse cached provider models; refresh only this provider when requested",schema({"location": LOCATION,"id":string(200),"sessionId":string(200),"workspace":string(4000),"refresh":{"type":"boolean"}},["id"])),
    "providers.login": ("Sign in to a provider",schema({"id":string(200),"sessionId":string(200),"scope":{"enum":["global","project","local"]},"authMode":{"enum":["chatgpt_codex","chatgpt_plan","legacy_codex"]},"enablePlan":{"type":"boolean"}},["id"])),
    "providers.loginStatus": ("Check provider sign-in progress",schema({"id":string(200)},["id"])),
    "providers.loginCancel": ("Cancel provider sign-in",schema({"id":string(200)},["id"])),
    "routing.list": ("List model routing presets",schema()),
    "routing.show": ("Inspect a routing preset",schema({"name":string(200)})),
    "routing.use": ("Use a model routing preset",schema({"name":string(200),"scope":{"enum":["global","project","local"]}},["name"])),
    "routing.save": ("Save a custom routing preset",schema({"activate":{"type":"boolean"},"name":string(200),"matrix":{"type":"object"},"scope":{"enum":["global","project","local"]}},["name","matrix"])),
    "bundle.preview": ("Preview a replacement root bundle for an idle conversation", schema({"sessionId":string(200),"bundle":string(2000)},["sessionId","bundle"])),
    "bundle.switch": ("Switch an idle conversation; optional previewId checks a reviewed preview; preserve history and compatible model selection", schema({"sessionId":string(200),"bundle":string(2000),"previewId":string(100),"resetModel":{"type":"boolean"}},["sessionId","bundle"])),
    "bundle.fork": ("Fork history into a different root bundle; optional previewId checks a reviewed preview", schema({"sessionId":string(200),"bundle":string(2000),"previewId":string(100),"resetModel":{"type":"boolean"}},["sessionId","bundle"])),
    "bundle.default": ("Set or clear the default root for this app, workspace, or shared Amplifier settings", schema({"scope":{"enum":["app","workspace","shared"]},"bundle":{"type":["string","null"],"minLength":1,"maxLength":2000},"workspace":string(4000)},["scope","bundle"])),
    "workspace.bundleDefault.inspect": ("Read bundle defaults for an explicitly registered workspace", schema({"workspaceId":string(100)},["workspaceId"])),
    "bundle.discover": ("Browse bundles and behaviors in a Git repository", schema({"url":string(4000)})),
    "bundles.list": ("List app behaviors and standalone bundles",schema()),
    "bundles.add": ("Add a behavior or standalone bundle",schema({"uri":string(4000),"reviewId":string(32),"name":string(200),"role":{"enum":["behavior","standalone"]}},["uri","role"])),
    "bundles.toggle": ("Enable or disable an app behavior",schema({"id":string(200),"enabled":{"type":"boolean"}})),
    "bundles.remove": ("Remove a registered bundle",schema({"id":string(200)})),
    "bundles.move": ("Reorder app behaviors",schema({"id":string(200),"direction":{"enum":["up","down"]},"beforeId":{"type":["string","null"]}},["id"])),
    "bundle.export": ("Export the conversation's customized bundle",schema({"sessionId":string(200),"name":string(200),"description":string(1000)},["sessionId"])),
    "bundle.save": ("Save and use the conversation's customized bundle",schema({"sessionId":string(200),"name":string(200),"description":string(1000)},["sessionId","name"])),
    "configuration.cancel": ("Cancel queued changes or a stopped worker's unfinished configuration load; saved settings remain",schema({"id":string(200)})),
    "configuration.inspect": ("Inspect resolved modules and configuration",schema({"id":string(200)})),
    "configuration.apply": ("Apply edits to the loaded session mount plan, optionally waiting for idle",schema({"id":string(200),"config":{"type":"object"},"whenIdle":{"type":"boolean"}},["id","config"])),
    "runtime.control": ("Manage runtime modes, goals, provider, budgets, skills, tools and explicit context recovery (context.recovery.request, context.recovery.status)",schema({"sessionId":string(200),"operation":string(100),"args":{"type":"object"}},["sessionId","operation"])),
    "modules.list": ("List scoped module configuration",schema({"scope":{"enum":["global","project","local"]}},[])),
    "modules.diagnostics": ("Inspect retained capability restrictions and their configuration scopes without changing them",schema({"scope":{"enum":["global","project","local"]}},["scope"])),
    "modules.reconcile": ("Explicitly reconcile one supported retained preference at its source scope. Requires fresh diagnostic revision and confirmation; other restrictions and existing chats remain unchanged.",schema({"id":string(200),"scope":{"enum":["global","project","local"]},"expectedRevision":string(64),"resolution":{"enum":["inherit"]},"confirm":{"const":True}},["id","scope","expectedRevision","resolution","confirm"])),
    "modules.save": ("Add or override a scoped module (for example section='tools', module='tool-bash' for bash command safety settings)",schema({"section":{"enum":["tools","hooks","providers","orchestrator","context"]},"module":string(200),"id":string(200),"source":string(4000),"config":{"type":"object"},"enabled":{"type":"boolean"},"scope":{"enum":["global","project","local"]}},["section","module"])),
    "modules.remove": ("Remove a scoped module override",schema({"section":string(100),"id":string(200),"scope":{"enum":["global","project","local"]}},["section","id"])),
    "modules.validate": ("Validate a module using its public Core contract",schema({"behavioral":{"type":"boolean"},"section":string(100),"id":string(200),"scope":{"enum":["global","project","local"]}},["section","id"])),
    "sources.list": ("List scoped source overrides",schema({"scope":{"enum":["global","project","local"]}},[])),
    "sources.validate": ("Validate a candidate module source without saving it",schema({"kind":{"enum":["module"]},"name":string(200),"source":string(4000),"section":{"enum":["tools","hooks","providers","orchestrator","context"]},"scope":{"enum":["global","project","local"]}},["kind","name","source","section"])),
    "sources.save": ("Set a scoped bundle or module source; validate=true validates the candidate first and saves only on success",schema({"kind":{"enum":["module","bundle"]},"name":string(200),"source":string(4000),"validate":{"type":"boolean"},"section":{"enum":["tools","hooks","providers","orchestrator","context"]},"scope":{"enum":["global","project","local"]}},["kind","name","source"])),
    "sources.remove": ("Remove a scoped source override",schema({"kind":{"enum":["module","bundle"]},"name":string(200),"scope":{"enum":["global","project","local"]}},["kind","name"])),
    "history.importFile": ("Import a transcript as an independent conversation",schema({"content":string(1000000),"format":{"enum":["json","jsonl"]},"title":string(200),"bundle":string(2000)},["content","format"])),
    "notifications.get": ("Inspect notification delivery preferences",schema()),
    "notifications.status": ("Inspect notification delivery preferences, channel status, quiet hours, and Telegram pairing status",schema()),
    "notifications.save": ("Configure Amplifier browser, ntfy, and Telegram notification preferences",schema({"patch":{"type":"object"}})),
    "notifications.configure": ("Configure Amplifier notification preferences, triggers, quiet hours, and channel toggles. Credentials (botToken, token, topic) must be saved via POST /api/notifications/credentials; routing targets and two-way settings require a human UI session.",schema({
        "patch":{"type":"object"},
        "desktop":{"type":"boolean"},
        "needsInput":{"type":"boolean"},
        "completionBadge":{"type":"boolean"},
        "preview":{"type":"boolean"},
        "previewMode":{"enum":["minimal","summary"]},
        "quietHours":{"type":"object"},
        "channels":{"type":"object"},
        "enabled":{"type":"boolean"},
        "server":string(4000),
    },[])),
    "notifications.test": ("Send a test notification to turned-on channels or one named configured channel (bypasses quiet hours). Read per-channel results in the return payload or at /managementResults/<operationId>; it never includes credentials.",schema({"channel":{"enum":["all","ntfy","telegram"],"default":"all"}},[])),
    "notifications.telegram.pairStart": ("Start 2-stroke Telegram owner pairing; returns a deep link and inline SVG QR code",schema()),
    "notifications.telegram.pairPoll": ("Poll once for a matching /start <nonce> message from the Telegram owner",schema()),
    "notifications.telegram.pairCancel": ("Cancel an active Telegram owner pairing session",schema()),
    "notifications.telegram.approvePairing": ("Approve or reject a pending two-way Telegram DM pairing code (chat access only, never tool approvals)",schema({"code":{**string(32),"minLength":1},"approve":{"type":"boolean"}},["code","approve"])),
    "permissions.get": ("Inspect scoped write settings. scope=session requires sessionId and returns this chat’s overrides, inherited workspace defaults and a revision for save/reset; this is saved policy, not mounted access.",schema({"sessionId":string(200),"scope":{"enum":["global","project","local","session"]}},[])),
    "permissions.save": ("Save scoped write settings. scope=session changes only this chat and requires sessionId plus expectedRevision from permissions.get. Agents require file_access authority at the selected scope.",schema({"sessionId":string(200),"scope":{"enum":["global","project","local","session"]},"expectedRevision":string(64),"allowed":{"type":"array","maxItems":256,"items":string(4000)},"denied":{"type":"array","maxItems":256,"items":string(4000)}},["allowed","denied"])),
    "permissions.reset": ("Return this chat’s write overrides to workspace defaults. Removes only session allowed/denied write overrides, preserving read policy and shared settings. May widen access; agents need file_access/session authority. Preview with permissions.get first.",schema({"sessionId":string(200),"scope":{"enum":["session"]},"expectedRevision":string(64)},["sessionId","scope","expectedRevision"])),
    "history.list": ("Browse persisted and optionally legacy sessions",schema({"legacy":{"type":"boolean"}},[])),
    "history.refresh": ("Refresh automatically discovered CLI workspaces and chats without mounting or replaying sessions", schema()),
    "session.history": ("Refresh saved chat text, or load earlier messages before an offset. This never starts an Amplifier runtime.", schema({"id":string(200),"before":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":100}},["id"])),
    "history.shared.list": ("List common shared sessions for a workspace without mounting a worker",schema({"workspace":string(4000)},[])),
    "history.shared.view": ("View common shared session history without mounting a worker",schema({"id":string(200),"workspace":string(4000),"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":100}},["id","workspace"])),
    "history.shared.open": ("Open the same shared conversation without copying its runtime history",schema({"id":string(200),"workspace":string(4000)},["id","workspace"])),
    "history.import": ("Open a persisted or legacy session",schema({"id":string(200)})),
    "history.export": ("Export runtime transcript and metadata",schema({"sessionId":string(200),"format":{"enum":["json","jsonl"]}},["sessionId"])),
    "history.cleanup": ("Preview old conversation entries with days and purge choices; apply only that client's unchanged reviewed selection using its confirmationToken. A new preview or host restart requires fresh review. Shared CLI transcripts and event files are retained.",schema({"days":{"type":"integer","minimum":1},"apply":{"type":"boolean"},"purge":{"type":"boolean"},"confirmationToken":string(32)},[])),
    "maintenance.backup": ("Back up shared session files, app settings, artifacts and receipts",schema()),
    "maintenance.canonicalizeBundleReferences": ("Preview or repair legacy Work chat IDs to work without replacing bundles or replaying messages", schema({"apply": {"type": "boolean"}})),
    "maintenance.restoreResource": ("Restore missing saved content from an exact hash-matching JSON value without replaying tools",schema({"id":string(64),"value":{"type":"object"}},["id","value"])),
    "maintenance.reset": ("Preview or reset selected app data. Preferences keeps connections. Start fresh clears only its named settings and access, keeping chats and installed software; it requires the same client's unchanged preview and explicit shared-home consent.",schema({"parts":{"type":"array","items":{"enum":["runtime","cache","settings","conversations","preferences","cleanStart"]}},"apply":{"type":"boolean"},"confirmation":string(20),"confirmationToken":string(32),"operationId":string(32),"sharedHome":{"type":"boolean"}},["parts"])),
    "maintenance.resetCleanup": ("Retry older successful reset recovery cleanup without repeating the reset",schema({},[])),
    "maintenance.repair": ("Repair runtime dependency installation while idle",schema()),
    "maintenance.repairInfo": ("Read this installation's supported repair entry without starting repair",schema({},[])),
    "updates.app": ("Stage a published application release and restart when idle",schema()),
    "updates.featureInstall": ("Explicitly add optional decision-provider support to the same serving app revision, preserving installed dependencies and extras. Qualifies an isolated candidate, installs and restarts through existing idle/queue guards. Does not configure a model, grant OS permission or grant control. Inspect updates.featureResults for the durable outcome; do not replay an unknown result.", schema({"feature":{"enum":["decisions-openai","decisions-azure","decisions-jev","decisions-local"]},"hostInstanceId":string(200)})),
    "updates.smartToolRetry": ("Retry one failed Smart Tool update using its current update resultId (or previous installation ID when no resultId is present). Healthy tools are not repeated.", schema({"id":string(200)},["id"])),
    "updates.smartToolSkip": ("Skip one failed Smart Tool revision using its current update resultId (or previous installation ID when no resultId is present). Retain the current installation; newer revisions remain eligible.", schema({"id":string(200)},["id"])),
    "updates.check": ("Check published application releases and ecosystem sources for updates", schema()),
    "updates.waitForIdle": ("Apply one prepared application update after existing work finishes. Immediately holds new work, without interrupting existing work or changing automatic update preferences.", schema({"hostInstanceId":string(200),"revision":string(40),"generation":string(32),"attemptId":string(200)}, ["hostInstanceId","revision","generation","attemptId"])),
    "updates.cancelWait": ("Cancel only the exact unstarted update wait. Preserve the prepared candidate, existing work and held input; automatic installation of this candidate stays deferred until a new explicit decision or changed candidate.", schema({"hostInstanceId":string(200),"revision":string(40),"generation":string(32),"attemptId":string(200),"requestId":string(200)}, ["hostInstanceId","revision","generation","attemptId","requestId"])),
    "updates.diagnostics": ("Collect a sanitized update support report, including source provenance, without credentials, chat content or private paths.", schema()),
    "updates.safeResume": ("Queue new work, let active tasks save and yield, then resume after the prepared app and its included components are ready.", schema({"hostInstanceId":string(200),"revision":string(40),"generation":string(32),"attemptId":string(200)}, ["hostInstanceId","revision","generation","attemptId"])),
    "updates.forceRestart": ("Explicitly confirm interrupting active work to restart into one staged qualified app. Saved history and unresolved checkout fences remain; no work is replayed.", schema({"confirm":{"enum":[True]},"hostInstanceId":string(200),"revision":string(40),"generation":string(32),"attemptId":string(200)}, ["confirm","hostInstanceId","revision","generation","attemptId"])),
    "updates.install": ("Update this installation's application, components and installed desktop app through their existing owners. The application restarts when ready; a prepared desktop update finishes when its app reopens.", schema()),
    "updates.reconcileManualHandoff": ("Verify an already completed manual Windows app handoff against the exact retained pre-effect refusal and the actual installed official wheel, owner, launcher, dependencies and pinned listener. Does not install, restart or promote. Preserves existing whole-sequence Install intent. Read updates.manualHandoffResults for the durable result; never replay an unknown request.", schema({"hostInstanceId":string(200),"revision":string(40),"generation":string(32),"attemptId":string(32)}, ["hostInstanceId","revision","generation","attemptId"])),
    "settings.update": ("Change voice, workspace or update defaults. Update checks support intervalHours 1, 4, 8 or 24.", schema({"patch": {"type": "object"}}, ["patch"])),
    "state.export": ("Export app state and attached device views", schema()),
    "notification.request": ("Request notification permission on this device", schema()),
    "call.start": ("Start a realtime voice call on the connected browser", schema({"attemptId": string(200), "replyMode": {"enum": ["silent", "spoken"]}}, [])),
    "call.mute": ("Mute or unmute the call microphone", schema({"muted": {"type": "boolean"}, "callId": string(200), "attemptId": string(200), "controlId": string(200)}, ["muted"])),
    "call.replyMode": ("Switch voice replies between silent (actions & on-screen text) and spoken (talk back)", schema({"replyMode": {"enum": ["silent", "spoken"]}, "callId": string(200), "attemptId": string(200), "controlId": string(200)}, ["replyMode"])),
    "call.keepAwake": ("Keep the calling browser screen awake while its voice call is active; does not grant background execution.", schema({"enabled": {"type": "boolean"}}, ["enabled"])),
    "call.resumeAudio": ("Retry speaker playback on the calling browser without starting a new call or microphone capture.", schema()),
    "call.end": ("End the call, stop listening, and pause unfinished work", schema({"callId": string(200), "attemptId": string(200), "controlId": string(200)}, [])),
}


def _register_actions(definitions):
    """Register schemas once and retain their exact names for routing."""
    ACTION_DEFINITIONS.update(definitions)
    return frozenset(definitions)


from .voice_settings import definitions as voice_settings_definitions
ACTION_DEFINITIONS.update(voice_settings_definitions(schema, string))

from .new_chat import definitions as new_chat_definitions
ACTION_DEFINITIONS.update(new_chat_definitions(schema, string))

from .storage_cleanup import definitions as storage_cleanup_definitions
STORAGE_CLEANUP_ACTIONS = _register_actions(storage_cleanup_definitions(schema, string))

from .storage_usage import definitions as storage_definitions
ACTION_DEFINITIONS.update(storage_definitions(schema, string))
from .operations import definitions as operation_definitions
ACTION_DEFINITIONS.update(operation_definitions())
from .computation import definitions as computation_definitions
ACTION_DEFINITIONS.update(computation_definitions())

from .capacity import definitions as capacity_definitions
ACTION_DEFINITIONS.update(capacity_definitions(schema, string))
from .model_capacity_settings import definitions as model_capacity_definitions
ACTION_DEFINITIONS.update(model_capacity_definitions(schema, string))
from .configuration_authority import definitions as configuration_authority_definitions
ACTION_DEFINITIONS.update(configuration_authority_definitions(schema, string))
from .access_mode import definitions as access_mode_definitions
ACTION_DEFINITIONS.update(access_mode_definitions(schema, string))


from .appearance_packages import validate_theme


from .theme_library import definitions as theme_library_definitions
ACTION_DEFINITIONS.update(theme_library_definitions(schema, string))

from .smart_canvas import definitions as smart_tool_definitions
ACTION_DEFINITIONS.update(smart_tool_definitions(schema, string))
from .computers import Computers, definitions as computer_definitions
ACTION_DEFINITIONS.update(computer_definitions(schema, string))
from .ink_overlay import InkOverlayManager, definitions as ink_definitions
ACTION_DEFINITIONS.update(ink_definitions(schema, string))
from .conversation_library import definitions as library_definitions
LIBRARY_ACTIONS = library_definitions(schema, string)
ACTION_DEFINITIONS.update(LIBRARY_ACTIONS)
from .recall import definitions as recall_definitions
ACTION_DEFINITIONS.update(recall_definitions(schema, string))
from .chat_search import definitions as chat_search_definitions
ACTION_DEFINITIONS.update(chat_search_definitions(schema, string))
from .outputs import definitions as output_definitions
ACTION_DEFINITIONS.update(output_definitions(schema, string))
from .publishing import definitions as publishing_definitions
ACTION_DEFINITIONS.update(publishing_definitions(schema, string))
from .feedback import definitions as feedback_definitions
ACTION_DEFINITIONS.update(feedback_definitions(schema, string))
from .new_chat_handoffs import definitions as handoff_definitions
ACTION_DEFINITIONS.update(handoff_definitions(schema, string))
ACTION_DEFINITIONS.update(side_chat_definitions())


from .shell_modules import ShellModules, definitions as shell_definitions
ACTION_DEFINITIONS.update(shell_definitions(schema, string))
from .canvas_views import CanvasViews, definitions as canvas_view_definitions
ACTION_DEFINITIONS.update(canvas_view_definitions(schema, string))
from .canvas_apps import definitions as canvas_app_definitions
ACTION_DEFINITIONS.update(canvas_app_definitions(schema, string))
from .canvas_versions import definitions as canvas_version_definitions
ACTION_DEFINITIONS.update(canvas_version_definitions(schema, string))
from .canvas_reference import definitions as canvas_reference_definitions
ACTION_DEFINITIONS.update(canvas_reference_definitions(schema, string))
from .message_interactions import definitions as message_interaction_definitions, ACTIONS as MESSAGE_INTERACTIONS
ACTION_DEFINITIONS.update(message_interaction_definitions(schema, string))
from .questions import definitions as question_definitions
ACTION_DEFINITIONS.update(question_definitions(schema, string))
from .task_continuity import definitions as task_definitions
ACTION_DEFINITIONS.update(task_definitions(schema, string))
from .context_inspection_read import definitions as context_inspection_definitions
ACTION_DEFINITIONS.update(context_inspection_definitions(schema, string))
from .context_maintenance import definitions as context_maintenance_definitions
ACTION_DEFINITIONS.update(context_maintenance_definitions(schema, string))
from .context_continuity import definitions as context_recovery_definitions
ACTION_DEFINITIONS.update(context_recovery_definitions(schema, string))
from .coordination import definitions as coordination_definitions
ACTION_DEFINITIONS.update(coordination_definitions())
from .integration_evidence import definitions as integration_definitions
INTEGRATION_EVIDENCE_ACTIONS = _register_actions(integration_definitions(schema, string))
from .collaboration import definitions as collaboration_definitions
ACTION_DEFINITIONS.update(collaboration_definitions(schema, string))
from .assignments import definitions as assignment_definitions
ACTION_DEFINITIONS.update(assignment_definitions(schema, string))
from .workspace_awareness import definitions as workspace_awareness_definitions
ACTION_DEFINITIONS.update(workspace_awareness_definitions(schema, string))
from .workspace_work import definitions as workspace_work_definitions
ACTION_DEFINITIONS.update(workspace_work_definitions(schema, string))
for _peer_action in ("conversation.send", "coordination.followup"):
    ACTION_DEFINITIONS[_peer_action][1]["properties"].update({
        "grantId": string(200), "mode": {"enum": ["auto", "notify", "queue", "steer"]},
        "senderSessionId": string(200),
        "replyToRequestId": string(200),
        "expiresInSeconds": {"type": "integer", "minimum": 1, "maximum": 86400},
        "references": {"type": "array", "maxItems": 16, "items": string(2000)},
    })
from .schedules import definitions as schedule_definitions
ACTION_DEFINITIONS.update(schedule_definitions(schema, string))
from .external_returns import definitions as requested_return_definitions
ACTION_DEFINITIONS.update(requested_return_definitions(schema, string))
from .observations import definitions as observation_definitions
ACTION_DEFINITIONS.update(observation_definitions(schema, string))
from .voice_visual import VoiceVisual, definitions as visual_definitions
ACTION_DEFINITIONS.update(visual_definitions(schema, string))
from .computer_visual import ComputerVisuals, definitions as computer_visual_definitions
ACTION_DEFINITIONS.update(computer_visual_definitions(schema, string))
from .worktrees import definitions as worktree_definitions
ACTION_DEFINITIONS.update(worktree_definitions(schema, string))


from .workspace_resources import definitions as workspace_resource_definitions
WORKSPACE_RESOURCE_ACTIONS = _register_actions(workspace_resource_definitions(schema, string))
from .task_environments import definitions as environment_definitions
ENVIRONMENT_ACTIONS = _register_actions(environment_definitions(schema, string))
from .test_capacity_settings import definitions as test_capacity_definitions
TEST_CAPACITY_ACTIONS = _register_actions(test_capacity_definitions(schema, string))
from .registered_test_runners import definitions as test_runner_definitions
TEST_RUNNER_ACTIONS = _register_actions(test_runner_definitions(schema, string))
from .test_execution_settings import definitions as test_execution_definitions
TEST_EXECUTION_ACTIONS = _register_actions(test_execution_definitions(schema, string))
from .test_queue import definitions as test_queue_definitions
TEST_QUEUE_ACTIONS = _register_actions(test_queue_definitions(schema, string))
from .portability import definitions as portability_definitions
ACTION_DEFINITIONS.update(portability_definitions(schema, string))
from .appearance_preferences import definitions as appearance_definitions
ACTION_DEFINITIONS.update(appearance_definitions(schema, string))
from .client_preferences import definitions as client_preferences_definitions, ACTIONS as CLIENT_PREFERENCE_ACTIONS
ACTION_DEFINITIONS.update(client_preferences_definitions(schema, string))




from .profiling_host import DEFINITIONS as PROFILING_DEFINITIONS
ACTION_DEFINITIONS.update(PROFILING_DEFINITIONS)
from .configuration_recovery import definitions as configuration_recovery_definitions
ACTION_DEFINITIONS.update(configuration_recovery_definitions(schema, string))
from .patch_placement import definitions as patch_placement_definitions
ACTION_DEFINITIONS.update(patch_placement_definitions(schema, string))
from .next_message_configuration import definitions as next_message_definitions
ACTION_DEFINITIONS.update(next_message_definitions(schema, string))
from .message_queue import definitions as message_queue_definitions
ACTION_DEFINITIONS.update(message_queue_definitions(schema, string))
ACTION_DEFINITIONS['conversation.send'][1]['properties']['deliveryMode'] = {'enum': ['now', 'after_turn']}
ACTION_DEFINITIONS['conversation.send'][1]['properties']['expectedConfigurationRevision'] = {'type': 'integer', 'minimum': 0}
from .transition_allowance import MAX_ADDITIONAL_CALLS
ACTION_DEFINITIONS['conversation.send'][1]['properties']['recoveryAllowance'] = schema({
    'offerId': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
    'additionalCalls': {'type': 'integer', 'minimum': 1, 'maximum': MAX_ADDITIONAL_CALLS},
    'cacheMove': schema({'cacheMoveId': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
                         'fromGeneration': {'type': 'string', 'pattern': '^[0-9a-f]{32}$'},
                         'toGeneration': {'type': 'string', 'pattern': '^[0-9a-f]{32}$'}},
                        ['cacheMoveId', 'fromGeneration', 'toGeneration'])
}, ['offerId', 'additionalCalls'])


from .settings_actions import definitions as settings_definitions, ACTIONS as SETTINGS_ACTIONS, NAVIGATION_ACTIONS as SETTINGS_NAVIGATION
ACTION_DEFINITIONS.update(settings_definitions(schema, string))
from .chat_helpers import action_specs as chat_helpers_definitions
from .prompt_suggestions import definitions as suggestion_definitions
ACTION_DEFINITIONS.update(chat_helpers_definitions(schema, string))
ACTION_DEFINITIONS.update(suggestion_definitions(schema, string))
from .instance_branding import InstanceBranding, definitions as instance_branding_definitions
INSTANCE_BRANDING_ACTIONS = _register_actions(instance_branding_definitions(schema, string))
from .deliverable_verification import definitions as verification_definitions
VERIFICATION_ACTIONS = _register_actions(verification_definitions(schema, string))
from .provider_handoff import ProviderHandoffs, definitions as provider_handoff_definitions
PROVIDER_HANDOFF_ACTIONS = _register_actions(provider_handoff_definitions(schema, string))
from .setup_proxy import SetupProxyManager, definitions as setup_proxy_definitions
SETUP_PROXY_ACTIONS = _register_actions(setup_proxy_definitions(schema, string))
from .browser_handoff import BrowserHandoffManager, definitions as browser_handoff_definitions
BROWSER_HANDOFF_ACTIONS = _register_actions(browser_handoff_definitions(schema, string))
from .private_secrets import PrivateSecretStore, definitions as private_secrets_definitions
PRIVATE_SECRETS_ACTIONS = _register_actions(private_secrets_definitions(schema, string))
from .remote_install import RemoteInstaller, definitions as remote_install_definitions
REMOTE_INSTALL_ACTIONS = _register_actions(remote_install_definitions(schema, string))

from .session_identity import ID_ACTIONS as SESSION_ID_ACTIONS
# Host-owned classifications, not capabilities inferred from an action's suffix.
# Domain entries only defer to their existing ownership/provenance checks.
ACTION_POLICIES = {}
for _access, _actions in {
    "caller_controlled": {
        *ink_definitions(schema, string), 'computers.mode', 'computers.setClientDefault',
        "conversation.send", "conversation.stop", "conversation.retry", "conversation.configure", "worker.spawn",
        "conversation.pause", "conversation.resume",
        "worker.message", "worker.steer", "worker.stop", "runtime.control", "context.recovery.request", "message.edit",
        "session.warm", "session.takeover", "session.fork", "session.promoteToWorkspace", "configuration.apply",
        "configuration.cancel", "bundle.switch", "bundle.fork", "bundle.save", "bundle.export",
        "call.start", "permissions.save", "permissions.reset", "providers.save", "providers.rename", "providers.finishSetup",
        "providers.remove", "providers.move", "providers.reorder", "providers.login",
        "providers.test", "providers.testMessage", "providers.models", "providers.imageModels",
        "routing.use", "routing.save", "modules.save", "modules.remove", "modules.validate", "modules.reconcile",
        "sources.save", "sources.remove", "sources.validate",
        "worktree.remove", "worktree.archive", "worktree.restore", "worktree.reconcile",
        "coordination.intent",
        "requestedReturn.cancel",
        "setupProxy.keepOpen", "setupProxy.end",
        "computers.handoff.continue", "computers.handoff.complete", "computers.handoff.cancel",
    },
    "presentation": {
        *SETTINGS_NAVIGATION,
        "client.preferences.update",
        "session.select", "session.pin", "session.markUnread", "session.archive", "session.restore", "session.rename",
        "workspace.archive", "workspace.restore", "canvas.visibility", "view.update", "attachment.add", "attachment.remove",
    },
    "peer_read": {
        "client.preferences.read",
        "newChat.default.get",
        "maintenance.repairInfo",
        "instanceBranding.get",
        "verification.surfaces",
        "providerHandoff.status",
        "setupProxy.status",
        "computers.handoff.status",
        "secrets.status",
        "remoteInstall.discover", "remoteInstall.probe", "remoteInstall.plan", "remoteInstall.status",
        "notifications.get",
        "notifications.status",
        "settings.connection.services",
        "session.inspect", "session.titlePreview", "session.history", "session.deletePreview", "session.export",
        "session.exportDeliver", "session.sharePreview", "session.shareRead", "session.shareList",
        "message.copy", "history.export", "conversation.delivery", "conversation.configuration", "runtime.dependencies",
        "permissions.get", "providers.credentials", "providers.schema", "providers.list", "providers.decisionModels", "providers.chatHelpers",
        "diagnostics.records", "task.get", "task.history", "task.detail", "task.receipt",
        "capacity.read", "modelCapacity.read", "question.list", "question.read",
        "requestedReturn.list",
        "context.inspect", "context.maintenance.status", "context.recovery.status",
        "schedule.list", "schedule.read", "schedule.overview", "session.plans", "storage.inspect", "workspace.deleteFilesPreview", "feedback.destination",
        "worktree.inspect", "worktree.list", "worktree.status", "worktree.check",
        "coordination.awareness", "coordination.intent.read",
        "chats.search",
    },
    "domain_authoritative": {
        # Writes are admitted by configuration authority (model_defaults).
        "newChat.default.set",
        *suggestion_definitions(schema, string),
        "providers.configureChatHelpers",
        "instanceBranding.update", "instanceBranding.reset",
        "verification.authorize", "verification.fast", "verification.deep",
        "providerHandoff.request",
        "setupProxy.request",
        "computers.handoff.request",
        "secrets.request",
        "secrets.revoke",
        "remoteInstall.apply",
        "notifications.save",
        "notifications.configure",
        "notifications.test",
        "notifications.telegram.pairStart",
        "notifications.telegram.pairPoll",
        "notifications.telegram.pairCancel",
        "notifications.telegram.approvePairing",
        *configuration_recovery_definitions(schema, string),
        *patch_placement_definitions(schema, string),
        "worktree.create", "worktree.attach", "worktree.handoff",
        "coordination.review",
        *INTEGRATION_EVIDENCE_ACTIONS,
        "workspace.deleteFiles", "configuration.inspect", "session.recover", "approval.respond",
        "canvas.show", "canvas.openFile", "canvas.openAttachment", "canvas.openGif", "canvas.select", "canvas.reference",
        *MESSAGE_INTERACTIONS,
        *operation_definitions(), *observation_definitions(schema, string),
        *visual_definitions(schema, string), *computer_visual_definitions(schema, string),
        *canvas_view_definitions(schema, string), *canvas_app_definitions(schema, string),
        *canvas_version_definitions(schema, string),
        *publishing_definitions(schema, string),
        *WORKSPACE_RESOURCE_ACTIONS,
        *ENVIRONMENT_ACTIONS,
        *TEST_QUEUE_ACTIONS,
        *TEST_CAPACITY_ACTIONS,
        *TEST_RUNNER_ACTIONS,
        *assignment_definitions(schema, string),
        *workspace_work_definitions(schema, string),
        *handoff_definitions(schema, string),
        *side_chat_definitions(),
    },
}.items():
    for _action in _actions:
        ACTION_POLICIES[_action] = {
            "access": _access,
            "target": "id" if _action in SESSION_ID_ACTIONS or _action == "configuration.cancel" else "sessionId",
        }
ACTION_POLICIES["session.create"] = {"access": "grant_creation", "target": None}
ACTION_POLICIES["session.naming"] = {"access": "naming", "target": "id"}
from .configuration_authority import BUNDLE_GLOBAL
from .owned_history import SESSION_READS, SCOPE as HISTORY_SCOPE, guard_action as guard_history_action
from .history_query import SCHEMA as HISTORY_QUERY_SCHEMA
for _action in SESSION_READS:
    ACTION_DEFINITIONS[_action][1]['properties']['scope'] = HISTORY_SCOPE
for _action in {'history.list', 'history.shared.list', 'history.shared.view'}:
    _properties=ACTION_DEFINITIONS[_action][1]['properties']
    _properties['scope']=HISTORY_SCOPE
    _properties.setdefault('offset',{'type':'integer','minimum':0})
    _properties.setdefault('limit',{'type':'integer','minimum':1,'maximum':50})
    _properties['include_discovery_issues']=HISTORY_QUERY_SCHEMA['properties']['include_discovery_issues']
for _action in BUNDLE_GLOBAL:
    ACTION_POLICIES[_action] = {"access": "caller_controlled", "target": "sessionId"}
    ACTION_DEFINITIONS[_action][1]["properties"]["sessionId"] = string(200)

for _action in {"routing.use", "routing.save", "modules.save", "modules.remove", "modules.validate",
                "sources.save", "sources.remove", "sources.validate", "call.start"}:
    ACTION_DEFINITIONS[_action][1]["properties"]["sessionId"] = string(200)
from .configuration_target import PREFIXES as CONFIGURATION_PREFIXES
for _action, (_, _spec) in ACTION_DEFINITIONS.items():
    if _action.startswith(CONFIGURATION_PREFIXES):
        _spec['properties'].setdefault('scope', {'enum': ['global', 'project', 'local']})
        _spec['properties']['configurationTarget'] = {'oneOf': [
            schema({'kind': {'const': 'global'}}, ['kind']),
            schema({'kind': {'const': 'workspace'}, 'workspaceId': string(200)}, ['kind', 'workspaceId']),
        ]}
for _action, (_, _spec) in ACTION_DEFINITIONS.items():
    if (_action not in {'workspace.environments.removal.read', 'workspace.environments.removal.list'}
            and ('sessionId' in _spec.get('properties', {}) or _action in SESSION_ID_ACTIONS)):
        _spec['properties']['nativeProject'] = string(4000)


ACTION_DEFINITIONS["session.create"][1]["properties"]["externalAgentId"] = string(100)
ACTION_DEFINITIONS["session.create"][1]["properties"]["externalAgentIds"] = {
    'type': 'array', 'items': string(100), 'minItems': 1, 'uniqueItems': True}
ACTION_DEFINITIONS["session.create"][1]["properties"]["includeLocalAgent"] = {'type': 'boolean'}
ACTION_DEFINITIONS["conversation.send"][1]["properties"]["recipientAgentId"] = string(100)
from .external_agent_settings import definitions as external_agent_definitions
ACTION_DEFINITIONS.update(external_agent_definitions(schema, string))
from .participant_membership import definitions as participant_membership_definitions
ACTION_DEFINITIONS.update(participant_membership_definitions(schema, string))


class AppService:
    @property
    def state(self):
        clients = getattr(self, 'clients', None)
        return clients.state(self._state) if clients else self._state

    @state.setter
    def state(self, value):
        self._state = value

    def __init__(self, data_dir: Path, runtime=None, workspace=None, *, server_config=None):
        from .runtime_event_batches import EventSink
        self.on_runtime_event = EventSink(self.on_runtime_event, self.on_runtime_events)
        from .installed_build import capture
        self.installed_build = capture()
        self.data_dir = Path(data_dir).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        from .history_projection_process import cleanup_stale_spools
        cleanup_stale_spools(self.data_dir)
        from .linked_instances import LinkedInstances
        self.linked_instances = LinkedInstances(self.data_dir, server_config or {"public_origins": []})
        self.remote_install = RemoteInstaller(self.linked_instances, spawn=lambda coroutine: self._task(coroutine))
        self.db = sqlite3.connect(self.data_dir / "app.sqlite3")
        (self.data_dir / "app.sqlite3").chmod(0o600)
        from .storage_migration import check_storage_layout
        try:
            check_storage_layout(self.db)
        except BaseException:
            self.db.close()
            raise
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA cache_size=-32000")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("PRAGMA mmap_size=536870912")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL)")
        self.db.execute("CREATE INDEX IF NOT EXISTS integration_receipts ON commands(json_extract(receipt,'$.commandAction'),json_extract(receipt,'$.result.sessionId'))")
        self.db.execute("CREATE TABLE IF NOT EXISTS state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        from .state_records import initialize as initialize_records
        initialize_records(self.db)
        self.db.commit()
        self.shell = ShellModules(self)
        self.canvas_views = CanvasViews(self)
        from .surface_context import SurfaceContext
        self.surface_context = SurfaceContext(self)
        self.default_workspace = str(Path(workspace or os.getcwd()).resolve())
        self.runtime = runtime
        from .external_conversation import ExternalConversations
        self.external_conversations = ExternalConversations(self)
        if runtime is not None and hasattr(runtime, "home"):
            runtime.home = self.data_dir
        from .next_message_configuration import bind
        bind(self, runtime)
        from .update_drain import bind as bind_update
        bind_update(self, runtime)
        self.voice_service = None
        self.voice_visual = VoiceVisual(self)
        self.computer_visual = ComputerVisuals(self)
        self.ink_overlay = InkOverlayManager(self)
        self.update_manager = None
        self.management = None
        self._telegram_poller_task = None
        self._telegram_pairing_expiry_task = None
        self._telegram_pairing_expiry_at = None
        self.smart_tools = None
        self.computers = Computers(self)
        self._deep_verification_grants: set[str] = set()
        self.smart_canvas = None
        self.queues = set()
        self.queue_tokens = {}
        self.queue_clients = {}
        self.queue_sessions = {}
        self.queue_browser_reportable = {}
        from .streaming_preview import StreamBuffers
        self.stream_buffers = StreamBuffers()
        self._stream_seq = 0
        self._progress_stream_only = False
        self._startup_consumed_previews = set()
        self.instance_id = str(uuid.uuid4())
        self.tasks = set()
        self.workspace_setup_tasks = set()
        self.deletion_purge_tasks = {}
        self.smart_tool_tasks = set()
        self.smart_tool_requests = {}
        self.lock = TimedLock(self, 'state.lock.wait')
        self._creation_locks = WeakValueDictionary()
        self._reserved_session_ids = {}
        # RuntimeManager.close() is terminal.  Every host-continuing operation
        # that retires it therefore shares this exclusion and installs a fresh
        # manager before reopening normal work.
        self.runtime_lifecycle_lock = asyncio.Lock()
        self._runtime_lifecycle_tasks = set()
        self._runtime_alias = None
        self.closed = False
        self._close_started = False
        self.performance_diagnostics = PerformanceDiagnostics()
        from .history_directory import HistoryDirectory, ready as directory_ready
        self.directory = HistoryDirectory(self)
        self.side_chats = SideChats(self)
        # Finish schema initialization before a legacy storage upgrade backs up
        # this connection. SQLite backup waits indefinitely on its own writer;
        # no application state has been loaded or changed at this boundary.
        self.db.commit()
        self._directory_migrated = directory_ready(self.db)
        migrating_directory = not self._directory_migrated
        from .session_warmup import SessionWarmup
        self.warmup = SessionWarmup(self)
        row = self.db.execute("SELECT value FROM state WHERE id=1").fetchone()
        from .state_records import load as load_records, load_working
        from . import __version__
        self.state = (load_working(self.db) if self._directory_migrated else load_records(self.db)) if row else {
            "schemaVersion": 1, "revision": 0, "sessions": [], "selectedSessionId": None,
            # Only genuinely new state starts here. Existing installations must
            # retain unread migration guidance, including skipped releases.
            "releaseNoticeStartVersion": __version__,
            "updates": {"initialPreparation": True},
            "settings": {"preferredVoice": "gpt-live-1", "fallbackVoice": "gpt-realtime-2.1", "bundle": "work", "workspace": self.default_workspace},
            "theme": {"name": "Amplifier", "css": self.default_theme()},
            "view": {"setupJourney":"welcome", "mode": "chat", "panel": None, "draft": "", "scheme": "system", "layout": "balanced"},
            "voice": {"status": "disconnected"}, "runtime": {"available": runtime is not None}, "devices": {}, "events": [],
        }
        self.state['settings'].pop('suggestedMessages', None)
        self.state['settings'].pop('suggestedMessagesRevision', None)
        from .managed_deletion import recover as recover_managed_deletions
        # Confirmed deletion recovery is an explicit offline reconciliation of
        # complete durable state. Ordinary warm starts admit only selected or
        # pending owners, and must never feed that partial set to checkpoint().
        recovering_deletion = bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='managed_deletions'").fetchone()
            and self.db.execute("SELECT 1 FROM managed_deletions WHERE phase='confirmed' LIMIT 1").fetchone())
        if recovering_deletion and self._directory_migrated:
            self.state = load_records(self.db)
        recover_managed_deletions(self.data_dir, self.db, self.state)
        if recovering_deletion and self._directory_migrated:
            self.state = load_working(self.db)
            from .managed_deletion import pending_cleanup_summary
            remaining_cleanups = pending_cleanup_summary(self.db)
            if remaining_cleanups:
                self.state['pendingDeletionCleanups'] = remaining_cleanups
            else:
                self.state.pop('pendingDeletionCleanups', None)
        from .deployment import DEFAULT_SERVER
        self.instance_branding = InstanceBranding(self.data_dir, server_config or DEFAULT_SERVER)
        self.state['instanceBranding'] = self.instance_branding.snapshot()
        from .managed_deletion import tombstones
        self._deleted_session_ids = {sid for row in tombstones(self.db) for sid in row['ids']}
        # Retain older theme bytes inert. The new appearance generation does not
        # upgrade, seed from, reconstruct or delete legacy user presentation.
        from .settings_migration import migrate_settings
        migrate_settings(self.data_dir, {self.default_workspace, *[s["workspace"] for s in self.state["sessions"] if not s.get("historyManaged") and s.get("workspace")]})
        if row and not self.state.get("sharedVoiceMigration"):
            from .preferences import SettingsStore
            def migrate_voice(settings):
                voice = settings.setdefault("voice", {})
                for old, key in (("preferredVoice", "preferred_model"), ("fallbackVoice", "fallback_model"), ("voiceName", "voice"), ("fallbackVoiceName", "fallback_voice"), ("voiceInterruptions", "interruptions")):
                    if self.state["settings"].get(old):
                        voice.setdefault(key, self.state["settings"][old])
            SettingsStore(self.data_dir).update(self.default_workspace, "global", migrate_voice)
        self.state["sharedVoiceMigration"] = True
        self._view_cache = {}
        from .message_preparation import MessagePreparation
        self._message_preparation = MessagePreparation()
        from .execution_preparation import ExecutionPreparation
        self._execution_preparation = ExecutionPreparation()
        self._session_projection_refs = {item['id']: copy.deepcopy(item) for item in self.state['sessions']}
        self._history_local_revision = 0
        from .cold_display import ColdDisplay
        self.cold_display = ColdDisplay(self)
        from .session_projection import hydrate
        hydrate(self.data_dir, self.state, self.db)
        from .storage_migration import upgrade
        upgrade(self)
        from .cold_display import compact_execution_references
        compact_execution_references(self._state, self.db)
        from .chat_navigation import initialize as initialize_chat_navigation
        initialize_chat_navigation(self.state)
        from .conversation_library import ConversationLibrary
        self.conversation_library = ConversationLibrary(self)
        from .recall import Recall
        self.recall = Recall(self)
        self.state["voice"] = {"status": "disconnected"}
        self.state["runtime"] = {"available": runtime is not None, "description": "Isolated Amplifier sessions; runtime is prepared on first use."}
        from .session_ownership import restore
        from . import streaming_preview
        self._startup_consumed_previews = streaming_preview.restore_on_startup(self.db, self.state["sessions"])
        paused_on_restore = set()
        for session in self.state["sessions"]:
            from .capacity import restore_observation
            session['executionSuspensionSupported'] = False  # Live capability is not restart authority.
            restore_observation(session)
            restore(session)
            self.adapter_for(session).restore(session)
            settle_stream(session)
            session["configurationBusy"]=False
            if session.get("bundleChange", {}).get("phase") == "working":
                session["bundleChange"] = {"phase":"error", "error":"The app restarted during a bundle change. Load the conversation and preview again; work was not replayed."}
            session.pop("bundlePreview", None)
            restore_voice_usage(session)
            from .conversation_participants import is_mixed_conversation
            from .execution import restore_suspension
            native_paused = restore_suspension(session, self.data_dir)
            if native_paused:
                paused_on_restore.add(session['id'])
                if is_mixed_conversation(session):
                    self.external_conversations.shared._status(session)
            if not native_paused:
                interrupt_unfinished(session)
                from .execution import interrupt_unfinished_workers
                interrupt_unfinished_workers(session)
            if not native_paused and self._native_status(session) in {"working", "starting", "ready", "stopping", "paused", "pausing", "resuming"}:
                self._set_native_status(session, "interrupted")
                session["activity"] = {"phase": "interrupted", "label": "Previous work was interrupted; it has not been replayed.", "activeTools": [], "updatedAt": time.time()}
            for worker in session.get("workers", []):
                if not native_paused and (worker.get("status") in {"working", "running", "starting", "queued", "pending", "stopping", "paused"} or worker.get("persistent") and worker.get("status") == "idle"):
                    worker["status"] = "interrupted"
        if not self.state.get("defaultBundleMigration"):
            if self.state["settings"].get("bundle") == "foundation":
                self.state["settings"]["bundle"] = "anchors"
            self.state["defaultBundleMigration"] = True
        update_options = self.state["settings"].setdefault("updates", {})
        from .release_channel_settings import apply_setup
        apply_setup(self)
        update_options.setdefault("channel", "recommended")
        update_options.setdefault("autoCheck", True)
        update_options.setdefault("autoInstall", update_options["autoCheck"])
        update_options.setdefault("intervalHours", DEFAULT_CHECK_INTERVAL_HOURS)
        self.state["devices"] = {}
        from .workspace_selection import initialize
        initialize(self.state)
        from .workspace_provisioning import recover as recover_setup
        for workspace_row in self.state['workspaces']:
            if workspace_row.get('setupId'):
                try:
                    workspace_row['setup'] = recover_setup(self.data_dir, workspace_row['setupId'])
                    if workspace_row['setup'].get('scaffolded'):
                        self.state['configurationRevision'] = self.state.get('configurationRevision', 0) + 1
                        self.state['draftDefaults'] = {}
                except (ValueError, OSError):
                    workspace_row['setup'] = {**workspace_row.get('setup', {}), 'status': 'failed',
                                              'error': 'Setup receipt is unavailable. Preserve the folder and inspect it.'}
        from .workspace_placement import defaults as workspace_root
        self.state['settings'].setdefault('workspaces', {})
        self.state['workspaceDefaults'] = {'root': workspace_root(self), 'hostLabel': socket.gethostname()}
        from .canvas_library import recover_legacy
        recover_legacy(self.state,self.db,self.data_dir)
        from .naming import reconcile_startup
        for session in self.state['sessions']:
            reconcile_startup(self.data_dir, session)
        from .feedback import Feedback
        self.feedback = Feedback(self)
        from .new_chat_handoffs import NewChatHandoffs
        self.handoffs = NewChatHandoffs(self)
        from .diagnostics import Diagnostics
        self.diagnostics = Diagnostics(self)
        for session in self.state['sessions']:
            if session['id'] in paused_on_restore:
                continue  # The acknowledged native envelope still owns these inputs.
            for message in session.get('messages', []):
                if (message.get('steering') or {}).get('disposition') in {'sending', 'queued'}:
                    from .conversation_steering import record as record_steering
                    record_steering(self, session, message.get('inputId'), 'unknown',
                                    'The app restarted before steering application was confirmed. Nothing was resent.',
                                    preserve_pending_post=True)
                if message.get('delivery', {}).get('status') == 'sending':
                    self._delivery(session, message.get('inputId'), 'unknown')
        # A durable request receipt is not an acknowledgement from a retired
        # worker. Preserve uncertainty and never replay its message on restart.
        for identity, saved_receipt in self.db.execute("SELECT id,receipt FROM commands WHERE json_extract(receipt,'$.commandAction')='worker.message' AND json_extract(receipt,'$.delivery')='requested'").fetchall():
            receipt = json.loads(saved_receipt)
            receipt["delivery"] = "unknown"
            self.db.execute("UPDATE commands SET receipt=? WHERE id=?", (json.dumps(receipt), identity))
        from .history_revision import recover_views
        recover_views(self)
        from .automatic_history import AutomaticHistory
        self.history = AutomaticHistory(self)
        from .native_catalog import NativeCatalog
        try:
            self.directory.bind(NativeCatalog(self.data_dir / 'native-catalog.sqlite3', self.history.index.home))
        except (OSError, ValueError, sqlite3.Error):
            # Disposable native cache failure must not hide saved app owners or
            # prevent startup. Discovery reports/rebuilds it independently.
            logging.getLogger(__name__).warning('Native directory cache unavailable; saved app records retained.', exc_info=True)
        from .outputs import Outputs
        self.outputs = Outputs(self)
        from .event_log_view import EventLogView
        self.event_log_view = EventLogView(self)
        from .client_views import ClientViews
        self.clients = ClientViews(self)
        from .prompt_suggestions import PromptSuggestions
        self.prompt_suggestions = PromptSuggestions(self)
        from .chat_helpers import describe as describe_chat_helpers
        self.state['settings']['chatHelpers'] = describe_chat_helpers(self.prompt_suggestions.manager, str(self.data_dir))
        from .appearance_preferences import AppearancePreferences
        self.appearance = AppearancePreferences(self)
        from .client_preferences import ClientPreferences
        self.client_preferences = ClientPreferences(self)
        self._client_snapshots = {}
        from .browser_state import SnapshotCopies
        self._snapshot_copies = SnapshotCopies()
        from .questions import Questions
        self.questions = Questions(self)
        from .coordination import Coordination
        self.coordination = Coordination(self)
        from .collaboration import Collaboration
        self.collaboration = Collaboration(self, native_paused=paused_on_restore)
        from .configuration_authority import ConfigurationAuthority
        self.configuration_authority = ConfigurationAuthority(self)
        self.provider_handoff = ProviderHandoffs(self)
        self.setup_proxy = SetupProxyManager(self)
        self.browser_handoff = BrowserHandoffManager(self)
        self.private_secrets = PrivateSecretStore(self)
        from .access_mode import AccessMode
        self.access_mode = AccessMode(self)
        from .assignments import Assignments
        self.assignments = Assignments(self)
        from .workspace_work import WorkspaceWork
        self.workspace_work = WorkspaceWork(self)
        from .workspace_work_invocation import WorkInvocation
        self.work_invocation = WorkInvocation(self)
        from .test_queue import TestQueue
        self.test_queue = TestQueue(self)
        from .peer_attribution import PeerAttribution
        from .peer_preview import PeerPreview
        self.peer_preview = PeerPreview(self)
        self.peer_attribution = PeerAttribution(self.db, self.peer_preview.describe)
        self.projections.resolver = self.peer_attribution.resolve
        from .schedules import Schedules
        self.schedules = Schedules(self)
        from .external_returns import ExternalReturns
        self.external_returns = ExternalReturns(self)
        from .observations import Observations
        self.observations = Observations(self)
        from .worktrees import Worktrees
        self.worktrees = Worktrees(self)
        from .publishing import Publishing
        self.publishing = Publishing(self)
        from .portability import Portability
        self.portability = Portability(self)
        self._refresh_shared_preferences()
        from .operations import Operations
        self.operations = Operations(self)
        self._save_full(reason='Startup reconciles persisted stores and interrupted operations')
        if migrating_directory:
            # The one-time legacy checkpoint has now indexed every owner. No
            # application caller can yet hold a mutable owner alias, so retain
            # only startup obligations before accepting the first request.
            retained = {identity for identity, in self.db.execute('SELECT id FROM history_local_rows WHERE startup=1')}
            retained.add(self._state.get('selectedSessionId'))
            self._state['sessions'] = [item for item in self._state['sessions'] if item['id'] in retained]
            self._state['runtimeControl'] = {identity: value for identity, value in self._state.get('runtimeControl', {}).items()
                                            if identity in retained}
            self._session_projection_refs = {identity: value for identity, value in self._session_projection_refs.items()
                                             if identity in retained}
            self._saved_detail_facts = {identity: value for identity, value in self._saved_detail_facts.items()
                                       if identity in retained}
            self._view_cache.clear()
            self._message_preparation.entries.clear()
            self._execution_preparation.retain(())
            for identity in tuple(self.cold_display.recent):
                if identity not in retained:
                    self.cold_display.recent.pop(identity, None)
            self.projections.invalidate(state=self._state)
        self.cold_display.track_restored()
        from .status_emitter import create as create_status_emitter
        self.status_emitter = create_status_emitter(self)
        from .conversation_models import bind_runtime
        bind_runtime(self)

    def default_theme(self):
        for name in ("unified.amplifier.css", "default-theme.css"):
            path = Path(__file__).parent / "static" / name
            if path.exists():
                return path.read_text()
        return "/* Amplifier uses the app's bundled default styling. */"

    def _refresh_shared_preferences(self):
        from collections import OrderedDict
        from .shared_settings import read_settings, settings_paths
        selected = next((row for row in self.state.get("workspaces", []) if row["id"] == self.state.get("selectedWorkspaceId")), {})
        workspace = selected.get("path") or self.state["settings"]["workspace"]
        app_bundle = self.state["settings"].get("appBundle")
        def stamp(path):
            try:
                st = path.stat()
                return (str(path), st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            except (FileNotFoundError, NotADirectoryError):
                return (str(path), None)
        from .new_chat import defaults_path as new_chat_defaults_path, describe_new_chat_defaults
        def current_stamp():
            # Managed scopes and symlink targets can change independently of
            # the files. Preserve ordered scope identity and the output path.
            return (str(Path(workspace).expanduser().resolve()), app_bundle,
                    stamp(new_chat_defaults_path(self.data_dir)),
                    tuple((scope, stamp(path)) for scope, path in settings_paths(workspace).items()))
        stamp_value = current_stamp()
        if getattr(self, "_shared_preferences_stamp", None) == stamp_value:
            return
        if not hasattr(self, '_shared_preferences_cache'):
            self._shared_preferences_cache = OrderedDict()
        cache = self._shared_preferences_cache
        if stamp_value in cache:
            cache.move_to_end(stamp_value)
            preferences = copy.deepcopy(cache[stamp_value])
        else:
            settings = read_settings(workspace)
            voice = settings.get("voice", {})
            from .bundle_selection import defaults
            preferences = {
                'bundleDefaults': defaults(self.data_dir, workspace, app_bundle),
                'newChatDefaults': describe_new_chat_defaults(self.data_dir, workspace),
                'preferredVoice': voice.get("preferred_model", "gpt-live-1"),
                'fallbackVoice': voice.get("fallback_model", "gpt-realtime-2.1"),
                'voiceName': voice.get('voice','marin'),
                'fallbackVoiceName': voice.get('fallback_voice',''),
                'voiceInterruptions': voice.get('interruptions',True),
                'voiceLanguage': voice.get('language', 'en'),
            }
            # Retain derived preferences only, never complete configuration or
            # credentials. A changing file must be read again on the next call.
            if current_stamp() == stamp_value:
                cache[stamp_value] = copy.deepcopy(preferences)
                while len(cache) > 128:
                    cache.popitem(last=False)
            else:
                stamp_value = None
        bundle_defaults = preferences['bundleDefaults']
        new_chat_defaults = preferences['newChatDefaults']
        self.state["bundleDefaults"] = bundle_defaults
        self.state["newChatDefaults"] = new_chat_defaults
        self.state["settings"].update(
            bundle=bundle_defaults["effective"],
            newChatDefault=copy.deepcopy(new_chat_defaults.get("app")),
            preferredVoice=preferences['preferredVoice'],
            fallbackVoiceName=preferences['fallbackVoiceName'],fallbackVoice=preferences['fallbackVoice'],voiceName=preferences['voiceName'],voiceInterruptions=preferences['voiceInterruptions'],voiceLanguage=preferences['voiceLanguage'])
        self._shared_preferences_stamp = stamp_value
        self._browser_snapshot = None
        # A different client can select a different workspace. Its preferences
        # do not change shared navigation or invalidate other clients' snapshots.

    @property
    def projections(self):
        from .state_projections import StateProjections
        if getattr(self, '_projections', None) is None:
            self._projections = StateProjections(service=self)
        return self._projections

    def state_context(self, *, complete=False):
        """Read-only active context; complete legacy snapshots are explicit."""
        if not complete:
            # Navigation, attention and workspace projections consume the same
            # admitted metadata. Prepare it once within this synchronous read,
            # as the bundled browser does, rather than per derived section.
            return self.directory.read_frame(self._state_context)
        return self._state_context(complete=True)

    def _state_context(self, *, complete=False):
        from .attention import snapshot
        from .workspace_navigation import snapshot as workspace_snapshot
        from .browser_state import navigation
        self._refresh_shared_preferences()
        result = dict(self.state)
        if not complete:
            result.update(self.projections.browser(self.state))
            result.pop('attentionRead', None)
            return self.clients.project(result)
        # This deliberately complete compatibility read is never used by the
        # ordinary browser shell. Durable owners stay authoritative off-resident.
        from .state_records import load as load_records
        from .session_projection import hydrate
        durable = load_records(self.db)
        hydrate(self.data_dir, durable, self.db)
        rows = {row['id']: row for row in durable.get('sessions', [])}
        residents = {row['id']: row for row in self.state['sessions']}
        result['sessions'] = [residents.get(metadata['id']) or {**rows.get(metadata['id'], {}), **metadata}
                              for metadata in self.directory.select(limit=-1, order='ordinal,id')]
        result["attention"] = snapshot(result)
        result.update(navigation(result))
        result["workspaceExplorer"] = workspace_snapshot(result, local_filters=True)
        result.pop("attentionRead", None)
        return self.clients.project(result)

    def get_state(self):
        # Explicit full reads remain compatible; browser hot paths use pages.
        return copy.deepcopy(self.state_context(complete=True))

    @measured('browser.snapshot')
    def browser_state(self, session_id=None, *, respect_http_context=True):
        # Full/session and non-web reads bypass the bound-web read frame; cold
        # session rows are materialized into detached copies by browser_state.
        client = self.clients.current_record()
        if session_id is not None or client is None or client['kind'] != 'web':
            return self._browser_state(session_id, respect_http_context=respect_http_context)
        return self.directory.read_frame(self._browser_state, session_id, respect_http_context=respect_http_context)

    def _browser_state(self, session_id=None, *, respect_http_context=True):
        self._refresh_shared_preferences()
        client_id = self.clients.current.get()
        selected = session_id or self.state.get('selectedSessionId')
        if selected is not None:
            try:
                self._session(selected, hydrate=False, allow_deleting=True)
            except AppError as exc:
                if exc.status != 404:
                    raise
        if client_id is not None:
            self.clients.reconcile(client_id)
            cached = self._client_snapshots.get(client_id)
            preferences_stamp = (self._shared_preferences_stamp, self.shell.resources.list_clock(client_id))
            if (cached is None or cached['revision'] != self.state['revision'] or session_id is not None
                    or self._client_snapshot_preferences.get(client_id) != preferences_stamp):
                from .browser_state import snapshot
                from .live_clients import HTTP_BROWSER_REPORTABLE
                derived = self.projections.browser(self.state, selected_context=(
                    session_id is None and self.clients.records[client_id]['kind'] == 'web'))
                if session_id is not None:
                    self._session(session_id, allow_deleting=True)
                # Build the canonical client snapshot independent of the current HTTP
                # request's auth context so _client_snapshots never leaks a cookie
                # projection to a Bearer request or poisons a cookie request with None.
                http_token = HTTP_BROWSER_REPORTABLE.set(None)
                try:
                    cached = self.clients.project(snapshot(self.state, derived, session_id=session_id, index=self.projections.sessions(self.state),
                        copies=self._snapshot_copies if session_id is None else None, client_id=client_id,
                        detail_project=self.projections.detail, demand=self.clients.records[client_id]['kind'] == 'web', directory=self.directory))
                finally:
                    HTTP_BROWSER_REPORTABLE.reset(http_token)
                if self.clients.records[client_id]['kind'] == 'web':
                    # Descriptor identity exists before resource registration,
                    # including the first frame after a host restart. Clients
                    # can then discard the previous host's resources and load
                    # its new descriptors without an ambiguous missing key.
                    cached.update(self.shell.resources.browser_projection(client_id))
                else:
                    cached['shellDataKey'] = self.projections.shell_key(self.state)
                    cached['shellChangeToken'] = self.shell.change_token(client_id)
                if session_id is None:
                    self._client_snapshots[client_id] = cached
                    self._client_snapshot_preferences[client_id] = preferences_stamp
            if respect_http_context:
                from .live_clients import HTTP_BROWSER_REPORTABLE
                if HTTP_BROWSER_REPORTABLE.get() is False and cached.get('clientPreferences') is not None:
                    return {**cached, 'clientPreferences': None}
            return cached
        cached = getattr(self, '_browser_snapshot', None)
        if cached is None or cached['revision'] != self.state['revision']:
            from .browser_state import snapshot
            derived = self.projections.browser(self.state)
            self._browser_snapshot = snapshot(self.state, derived, index=self.projections.sessions(self.state),
                                              copies=self._snapshot_copies, detail_project=self.projections.detail, directory=self.directory)
            self._browser_snapshot['shellDataKey'] = self.projections.shell_key(self.state)
        if session_id is not None:
            self._session(session_id, allow_deleting=True)
            from .browser_state import snapshot
            derived = {key: self._browser_snapshot[key] for key in ('attention', 'workspaceExplorer',
                'chatNavigation', 'headerChatNavigation', 'subagentNavigation')}
            return snapshot(self.state, derived, session_id=session_id, index=self.projections.sessions(self.state), directory=self.directory)
        return self._browser_snapshot

    def session_state(self, session_id):
        """Single-session transport projection, independent of browser navigation."""
        try:
            row = self._session(session_id, hydrate=False, allow_deleting=True)
        except AppError as exc:
            if exc.status != 404:
                raise
            return {'revision': self.state['revision'], 'sessions': []}
        index = self.projections.sessions(self.state)
        from .cold_display import ColdRecord, materialize as materialize_cold
        session = copy.deepcopy(materialize_cold(row, self.db) if isinstance(row, ColdRecord) else row)
        from .browser_detail import PRIVATE_SESSION_FIELDS
        for field in list(session):
            if field in PRIVATE_SESSION_FIELDS or field.startswith('_cold'):
                session.pop(field, None)
        from .shared_conversation import public_output
        session = public_output(session)
        from .input_status import annotate as input_annotation, PREFIX as input_status_prefix
        session['messages'] = [input_annotation(row, message) for message in session.get('messages', [])]
        session['messageAnnotations'] = {key: value for key, value in session.get('messageAnnotations', {}).items()
                                         if not key.startswith(input_status_prefix)}
        if session_id == self.state.get('selectedSessionId'):
            session['subagentCount'] = len(index.children(row))
        from .chat_agents import summaries as agent_summaries
        session['agentSummary'] = agent_summaries(self.state, [row], sessions=index.children(row),
                                                  directory=self.directory)[row['id']][0]
        from .conversation_participants import participants_for
        session['participants'] = participants_for(row)
        session['workers'] = [{key: value for key, value in worker.items() if key != 'reportReceipts'}
                              for worker in session.get('workers', [])]
        record = self.clients.current_record()
        if record is not None:
            session['draft'] = record.get('drafts', {}).get(session_id, '')
            session['draftAttachments'] = copy.deepcopy(record.get('attachments', {}).get(session_id, []))
        return {'revision': self.state['revision'], 'sessions': [session]}

    def get_actions(self):
        return [{"name": name, "description": desc, "inputSchema": copy.deepcopy(spec)} for name, (desc, spec) in ACTION_DEFINITIONS.items()]

    def forget_session_records(self, identities):
        """Stage explicit local record deletion; a missing resident is not deletion."""
        removed = set(identities)
        self._forgotten_session_ids = getattr(self, '_forgotten_session_ids', set()) | removed
        self._deep_verification_grants.difference_update(removed)
        private_secrets = getattr(self, 'private_secrets', None)
        if private_secrets is not None:
            for sid in removed:
                private_secrets.end_for_session(sid)

    @measured('state.save')
    def _save(self, *, session_ids=None, record_only=False):
        if session_ids is None:
            session_ids = getattr(self, '_publish_save_scope', None)
        worktrees = getattr(self, 'worktrees', None)
        if worktrees is not None:
            worktrees.resolve_placements(session_ids)
        if getattr(self, 'event_log_view', None) is not None:
            self.event_log_view.invalidate(session_ids, notify=False)
        if session_ids is None:
            self._history_local_revision += 1
        detail_only = getattr(self, '_publish_detail_only', False)
        record_only = bool(session_ids is not None and
                           (record_only or getattr(self, '_publish_record_only', False)))
        global_keys = getattr(self, '_publish_global_keys', set())
        if record_only and global_keys.intersection({'canvas', 'canvasArtifacts'}):
            from .canvas_apps import sync
            from .canvas_versions import sync as sync_versions
            sync(self)
            sync_versions(self)
        if not detail_only and not record_only:
            self.questions.sync()
            self.schedules.sync()
            self.external_returns.sync()
            self.worktrees.sync()
            self.portability.sync()
            from .canvas_apps import sync
            sync(self)
            from .canvas_versions import sync as sync_versions
            sync_versions(self)
        prior_revision = getattr(self, '_saved_revision', None)
        from .state_projections import detail_facts
        index = self.projections.sessions(self._state) if session_ids is not None else None
        for row in (self._state['sessions'] if session_ids is None else
                    (index.by_id[sid] for sid in session_ids if sid in index.by_id)):
            self._refresh_receipts(row)
        facts = {sid: detail_facts(index.by_id[sid]) for sid in session_ids or () if sid in index.by_id}
        prior_facts = getattr(self, '_saved_detail_facts', {})
        narrow = bool(record_only and detail_only and session_ids is not None
                      and not global_keys
                      and all(prior_facts.get(sid) == facts.get(sid) for sid in session_ids))
        self._publish_client_narrow = narrow
        if getattr(self, '_projections', None) is not None:
            self._projections.invalidate(state=self.state, session_ids=session_ids,
                                         detail_only=narrow)
        from .state_storage import normalize_state
        index = self.projections.sessions(self.state) if session_ids is not None else None
        normalized = self.state if index is None else {
            **({key: self.state[key] for key in global_keys | ({'canvasTabs','selectedSessionId','selectedWorkspaceId'} if 'canvas' in global_keys else set()) if key in self.state} if record_only else self.state),
            'sessions': [index.by_id[key] for key in session_ids if key in index.by_id],
            'runtimeControl': {key: self._state.get('runtimeControl', {}).get(key, {})
                               for key in session_ids} if record_only else self._state.get('runtimeControl', {})}
        from .session_projection import persist
        pending_views = dict(self._view_cache)
        pending_messages = {}
        pending_execution = {}
        pending_references = dict(self._session_projection_refs)
        normalization_undo, view_undo = [], []
        from .cold_display import saved as saved_cold, MARKER
        from .state_records import save_working
        admitted_ids = ({row['id'] for row in self._state['sessions']}
                        if session_ids is None else set(session_ids))
        admitted_index = {row['id']: row for row in self._state['sessions']} if index is None else index.by_id
        # A scoped publication may name an owner whose metadata is still cold.
        # Absence from this working set is never permission to clear its record.
        admitted_ids.intersection_update(admitted_index)
        forgotten = set(getattr(self, '_forgotten_session_ids', ()))
        deleted_ids = self._deleted_session_ids | forgotten
        self._last_save_was_stream_only = False
        # Stream-only fast path: when ONLY ephemeral streaming deltas changed
        # since the last durable commit (no real unsaved client changes,
        # globals, pending deletions, or unprojected sessions), write ONLY
        # streaming_preview + revision without re-serializing session blobs
        # or rewriting view.json.
        stream_only = (
            bool(getattr(self, '_publish_stream_only', False))
            and narrow
            and not self.clients.has_unsaved_changes()
            and not self._has_pending_deletions()
            and not global_keys
            and bool(admitted_ids)
            and all(sid in self._session_projection_refs for sid in admitted_ids)
        )
        if stream_only:
            from . import streaming_preview
            from .state_records import UPSERT
            try:
                streaming_preview.sync_durable_commit(self.db, admitted_index, admitted_ids)
                self.db.execute(UPSERT, ('revision', '', json.dumps(self._state['revision'])))
                self.db.commit()
            except BaseException:
                self.db.rollback()
                self._browser_snapshot = None
                self._client_snapshots.clear()
                self._client_snapshot_preferences = {}
                raise
            self._last_save_was_stream_only = True
            self.stream_buffers.mark_checkpointed(admitted_ids)
            self._saved_revision = self._state['revision']
            self._saved_detail_facts.update(facts)
            while len(self._saved_detail_facts) > 256:
                self._saved_detail_facts.pop(next(iter(self._saved_detail_facts)))
            self._advance_client_snapshots(session_ids, narrow, prior_revision, ())
            return
        # File replacement may precede SQLite commit; it is not rolled back.
        # Private client acknowledgements and SQLite overlays become current
        # only after commit. A failed transaction retains all retry scopes.
        try:
            staged_work_inputs = []
            if getattr(self, 'workspace_work', None):
                from .workspace_work_coverage import stage_saved_inputs
                staged_work_inputs = stage_saved_inputs(self.workspace_work, admitted_index, admitted_ids, deleted_ids)
            with self.performance_diagnostics.measure('state.serialize', synchronous=True,
                    serialization=(session_ids is None, admitted_index, admitted_ids)):
                normalize_state(normalized, self.db, undo=normalization_undo)
                saved = persist(self.data_dir, self._state, pending_views,
                                session_ids=admitted_ids, by_id=admitted_index,
                                references=pending_references, scoped_result=True,
                                undo=view_undo, db=self.db,
                                retain_native=lambda row: not self.directory.native_backing(row),
                                message_preparation=self._message_preparation, pending_messages=pending_messages,
                                execution_preparation=self._execution_preparation, pending_execution=pending_execution)
            pending_clients = self.clients.save(defer_ack=True)
            if pending_clients:
                from .performance_diagnostics import count_bytes
                count_bytes(self, 'save.client_views.bytes',
                            sum(len(raw) for raw in pending_clients.values()))
            if view_undo:
                from .performance_diagnostics import count_bytes
                count_bytes(self, 'save.view_json.bytes',
                            sum(len(pending_views.get(str(p), '')) for p, _ in view_undo))
            preserve_globals = {'updates'} if getattr(
                getattr(self, 'update_manager', None), '_manual_handoff_commit_unknown', False) else set()
            if record_only:
                # Persist sanitized global presentation just as full checkpoints
                # do (not the live canvas body that persist() externalized).
                record_state = {**self._state, **{key: saved[key] for key in global_keys if key in saved}}
                changed_global_keys = save_working(self.db, record_state, pending_references, admitted_ids, global_keys=global_keys,
                                                   deleted=deleted_ids, preserve_globals=preserve_globals)
            else:
                if session_ids is None:
                    # Full reconciliation retires recovery uncertainty in this
                    # transaction, not in a later save. Keep the live marker
                    # until commit succeeds so failed saves still fence GC.
                    saved.pop('_viewRecoveryPending', None)
                saved['runtimeControl'] = {identity: saved_cold(record)
                                           for identity, record in saved.get('runtimeControl', {}).items()}
                changed_global_keys = save_working(self.db, saved, pending_references, admitted_ids,
                    deleted=deleted_ids, preserve_globals=preserve_globals)
            self.directory.sync((row for row in self._state['sessions']
                                 if row['id'] in admitted_ids and row['id'] in pending_references), self._state,
                                deleted=(admitted_ids - pending_references.keys()) | deleted_ids)
            self.directory.finish_migration()
            from . import streaming_preview
            startup_previews = set(getattr(self, '_startup_consumed_previews', ()))
            streaming_preview.sync_durable_commit(
                self.db, admitted_index, admitted_ids, deleted_ids | startup_previews,
            )
            self.db.commit()
            if startup_previews:
                self._startup_consumed_previews = set()
            if hasattr(self, 'stream_buffers'):
                for sid in admitted_ids:
                    row = admitted_index.get(sid)
                    if row is None or not dict.get(row, 'streaming'):
                        self.stream_buffers.clear(sid)
                self.stream_buffers.mark_checkpointed(admitted_ids)
            if getattr(self, 'workspace_work', None):
                from .workspace_work_coverage import acknowledge_saved_inputs
                acknowledge_saved_inputs(self.workspace_work, staged_work_inputs)
        except BaseException:
            self.db.rollback()
            # Keep preparation reusable for retry, but never present the prior
            # snapshot as fresh peer provenance after a failed owner save.
            windows = getattr(getattr(self, 'history', None), 'windows', None)
            if windows is not None:
                windows.peer_save_failed(admitted_ids)
            for record, key, value in reversed(normalization_undo):
                record[key] = value
            from .presentation_files import atomic_write, remove
            for path, text in reversed(view_undo):
                try:
                    if text is None:
                        remove(path, missing_ok=True)
                    else:
                        atomic_write(path, text)
                except OSError:
                    # This presentation may already contain new blob roots.
                    # Mark storage uncertain until a successful save repairs it;
                    # GC below refuses collection while recovery is unresolved.
                    self._state['_viewRecoveryPending'] = True
                    self._view_cache.pop(str(path), None)
            self._browser_snapshot = None
            self._client_snapshots.clear()
            self._client_snapshot_preferences = {}
            raise
        self._message_preparation.committed(pending_messages, admitted_index, deleted_ids)
        windows = getattr(getattr(self, 'history', None), 'windows', None)
        if windows is not None:
            windows.peer_save_committed(admitted_ids | deleted_ids)
        self._execution_preparation.committed(pending_execution, admitted_index, deleted_ids)
        self._execution_preparation.retain({sid for sid, row in admitted_index.items()
                                           if sid not in deleted_ids and dict.__contains__(row, 'execution')
                                           and 'execution' not in dict.get(row, MARKER, {})})
        changed_clients = {identity for identity, value in pending_clients.items()
                           if self.clients.saved.get(identity) != value}
        self.clients.acknowledge(pending_clients)
        if 'workspaces' in changed_global_keys:
            # Native reconciliation may replace registrations without changing
            # their count. Refresh the admitted index on committed registry
            # changes, while retaining it during ordinary streaming updates.
            self.projections.values.pop(('session-index',), None)
        self.shell.resources.invalidate(changed_global_keys)
        self._view_cache = pending_views
        self._session_projection_refs = pending_references
        self._directory_migrated = True
        self._forgotten_session_ids = getattr(self, '_forgotten_session_ids', set()) - forgotten
        for identity in deleted_ids:
            self._session_projection_refs.pop(identity, None)
        if session_ids is None:
            self._state.pop('_viewRecoveryPending', None)
        self._saved_revision = self._state['revision']
        if session_ids is None:
            # Disposable facts, not another unbounded hot library. First update
            # of an untracked native row falls back to ordinary invalidation.
            selected = set().union(*(interests(self, record) for record in self.clients.records.values()))
            self._saved_detail_facts = {row['id']: detail_facts(row)
                for row in self._state['sessions']
                if not row.get('historyManaged') or row['id'] in selected}
        else:
            self._saved_detail_facts.update(facts)
        while len(self._saved_detail_facts) > 256:
            self._saved_detail_facts.pop(next(iter(self._saved_detail_facts)))
        self._advance_client_snapshots(session_ids, narrow, prior_revision, changed_clients)
        from .storage_migration import maintenance
        try:
            maintenance(self)
        except (OSError, ValueError, sqlite3.Error):
            # The durable revision is already committed. Optional maintenance
            # failure must not be reported as an uncommitted publication.
            self.db.rollback()
            logging.getLogger(__name__).warning('Storage maintenance deferred.', exc_info=True)

    def _affected_detail(self, session_ids):
        """One dependency boundary for queue routing and retained snapshots."""
        from .browser_state import direct_child
        affected = set(session_ids or ())
        index = self.projections.sessions(self._state)
        for identity in session_ids or ():
            row = index.by_id.get(identity, {})
            affected.add(row.get('parentId'))
            if row.get('nativeParentId'):
                for record in self.clients.records.values():
                    for sid in (record.get('selectedSessionId'),
                                (record.get('view', {}).get('subagentHistory') or {}).get('sessionId')):
                        if direct_child(row, index.by_id.get(sid)):
                            affected.add(sid)
        return affected - {None}

    def _advance_client_snapshots(self, session_ids, narrow, previous, local_changes=()):
        self._browser_snapshot = None
        if not narrow or previous is None:
            self._client_snapshots.clear()
            self._client_snapshot_preferences = {}
            return
        affected = self._affected_detail(session_ids)
        index = self.projections.sessions(self._state)
        for client, frame in list(self._client_snapshots.items()):
            record = self.clients.records.get(client, {})
            wanted = interests(self, record, voice=True, subagent=True)
            local_changed = client in local_changes and (
                any(frame.get(key) != record.get(key) for key in
                    ('view', 'selectedSessionId', 'selectedWorkspaceId', 'canvas', 'deviceCommands'))
                or any(row.get('draft', '') != record.get('drafts', {}).get(row['id'], '')
                       or row.get('draftAttachments', []) != record.get('attachments', {}).get(row['id'], [])
                       for row in frame['sessions']))
            if local_changed or frame['revision'] != previous or wanted.intersection(affected):
                self._client_snapshots.pop(client, None)
                self._client_snapshot_preferences.pop(client, None)
                continue
            # Preserve issued frames. Streaming recency is a scalar visible in
            # session summaries even though navigation ordering stays settled.
            rows = frame['sessions']
            if any(row['id'] in session_ids and row.get('recentActivityAt') !=
                   index.by_id[row['id']].get('recentActivityAt') for row in rows):
                rows = [{**row, 'recentActivityAt': index.by_id[row['id']].get('recentActivityAt')}
                        if row['id'] in session_ids else row for row in rows]
            self._client_snapshots[client] = {**frame, 'revision': self._state['revision'], 'sessions': rows}

    def _publish_full(self, *, reason):
        """Explicit catalog-wide reconciliation, never the default for a field edit."""
        if not reason:
            raise ValueError('Full state reconciliation requires a reason')
        self._last_full_save_reason = reason
        self._publish()

    def _save_full(self, *, reason):
        if not reason:
            raise ValueError('Full state reconciliation requires a reason')
        self._last_full_save_reason = reason
        self._save()

    def _save_changes(self, *, sessions=(), globals=()):
        """Commit declared records without visiting unrelated session history.

        The caller owns its lock, receipt and in-memory rollback. This does not
        flush or acknowledge an independently scheduled progress publication.
        """
        scope = (self._publish_save_scope, self._publish_detail_only,
                 self._publish_record_only, self._publish_global_keys) if hasattr(self, '_publish_save_scope') else (None, False, False, set())
        self._publish_save_scope = set(sessions)
        self._publish_detail_only = False
        self._publish_record_only = True
        self._publish_global_keys = set(globals)
        try:
            self._save()
        finally:
            (self._publish_save_scope, self._publish_detail_only,
             self._publish_record_only, self._publish_global_keys) = scope

    def _publish_changes(self, *, sessions=(), globals=(), detail_only=False):
        """Save only changed authority, then publish the affected projection.

        Empty sessions means no conversation writes. Callers must declare every
        changed owner and global, including during catalog reconciliation; unknown
        scope uses the explicit full path. Pending progress scopes are joined by
        _publish, so a receipt never loses earlier work.
        """
        globals = set(globals)
        updater = getattr(self, 'update_manager', None)
        if updater is not None and updater.configuration_changed():
            globals.add('updates')
        self._publish(session_ids=set(sessions), global_keys=globals,
                      record_only=True, detail_only=detail_only)

    @measured('state.publish')
    def _publish(self, *, session_ids=None, detail_only=False, record_only=False, global_keys=(), stream_only=False):
        # Exact input receipts can change an independent-chat review displayed
        # in its source conversation. Join that projection scope to this same
        # canonical commit; do not publish from inside the delivery transaction.
        handoff_sources = set(getattr(getattr(self, 'handoffs', None), 'changed_sources', ()))
        if session_ids is not None:
            session_ids = set(session_ids) | handoff_sources
        if handoff_sources:
            stream_only = False
        if getattr(self, 'event_log_view', None) is not None:
            self.event_log_view.invalidate(session_ids, notify=False)
        # A mixed publication commits the union, never just the newer writer's
        # scope. Unknown writers retain the conservative complete-save path.
        if getattr(self, '_progress_dirty', False):
            pending = (getattr(self, '_progress_session_ids', None)
                       if getattr(self, '_progress_scope_known', False) else None)
            session_ids = (set(session_ids) | pending
                           if session_ids is not None and pending is not None else None)
            detail_only = detail_only and getattr(self, '_progress_detail_only', False)
            record_only = record_only and getattr(self, '_progress_record_only', False)
            stream_only = stream_only and getattr(self, '_progress_stream_only', False)
            global_keys = set(global_keys) | getattr(self, '_progress_global_keys', set())
        task = getattr(self, '_progress_publish_task', None)
        if task and task is not asyncio.current_task():
            task.cancel()
            self._progress_publish_task = None
        authority = getattr(self, 'configuration_authority', None)
        if authority is not None:
            for owner in self.state['sessions']:
                if session_ids is None or owner['id'] in session_ids:
                    authority.reconcile(owner)
        previous = self.state["revision"]
        self.state["revision"] = previous + 1
        self._publish_save_scope = session_ids
        self._publish_detail_only = detail_only and session_ids is not None
        self._publish_record_only = record_only and session_ids is not None
        self._publish_stream_only = stream_only and session_ids is not None and not global_keys
        self._publish_global_keys = set(global_keys)
        try:
            # Keep the original no-argument boundary for host save hooks and
            # error-injection checks. The owned scope is visible only while
            # this synchronous publication commits.
            self._save()
        except Exception:
            self.state["revision"] = previous
            self._browser_snapshot = None
            # Retain every attempted writer, including a newly introduced
            # scoped commit. An ordinary retry flush must not omit that record.
            self._progress_dirty = True
            self._progress_scope_known = True
            self._progress_session_ids = set(session_ids) if session_ids is not None else None
            self._progress_detail_only = detail_only and session_ids is not None
            self._progress_record_only = record_only and session_ids is not None
            self._progress_stream_only = stream_only and session_ids is not None and not global_keys
            self._progress_global_keys = set(global_keys)
            raise
        finally:
            self._publish_save_scope = None
            self._publish_detail_only = False
            self._publish_record_only = False
            self._publish_stream_only = False
            self._publish_global_keys = set()
        # The save guard compares all shared navigation facts. A requested
        # detail publication must broaden when status/attention actually changed.
        if handoff_sources:
            self.handoffs.changed_sources.difference_update(handoff_sources)
        if getattr(self, 'status_emitter', None):
            self.status_emitter.publish(session_ids)
        if record_only:
            detail_only = self._publish_client_narrow
        published = {}
        affected_detail = self._affected_detail(session_ids) if session_ids is not None else set()
        if detail_only and session_ids is not None:
            index = self.projections.sessions(self.state)
            affected_detail.update(index.by_id[key].get('parentId') for key in session_ids
                                   if key in index.by_id)
            affected_detail.discard(None)
        failed = set()
        def deliver(queues):
            for queue in queues:
                key = (self.queue_clients.get(queue), self.queue_sessions.get(queue))
                if key in failed:
                    continue
                if session_ids is not None and key[1] is not None and key[1] not in session_ids:
                    continue
                if detail_only and session_ids is not None and key[1] is None and key[0] is not None:
                    record = self.clients.records.get(key[0], {})
                    if not interests(self, record, voice=True, subagent=True).intersection(affected_detail):
                        continue
                if key not in published:
                    try:
                        with self.clients.bind(key[0]):
                            published[key] = (self.session_state(key[1]) if key[1] is not None
                                              else self.browser_state(respect_http_context=False))
                    except AssertionError:
                        raise
                    except Exception as exc:
                        # Durable state already committed in _save(); isolate
                        # one client's projection error from peers and callers.
                        failed.add(key)
                        logging.getLogger(__name__).warning(
                            'Failed to project state for client %s (session %s, %s); skipping queue delivery.',
                            key[0], key[1], type(exc).__name__,
                        )
                        continue
                snapshot = self.queue_snapshot(queue, published[key])
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(snapshot)
        # Full/session readers may hydrate mutable owners. Deliver them first,
        # then share one read_frame across all bound web projections even when
        # a session/non-web subscriber is also connected.
        web_queues = []
        other_queues = []
        for queue in self.queues:
            if (self.queue_sessions.get(queue) is None
                    and self.clients.records.get(self.queue_clients.get(queue), {}).get('kind') == 'web'):
                web_queues.append(queue)
            else:
                other_queues.append(queue)
        if other_queues:
            deliver(other_queues)
        if web_queues:
            self.directory.read_frame(deliver, web_queues)
        if hasattr(self, "coordination"):
            self.coordination.notify(session_ids)
        if self.update_manager:
            self.update_manager.notify_idle()
        # Clear committed progress flags BEFORE cold_display.retire() so
        # retirement is not blocked by stale _progress_dirty on every publish.
        remaining_due = {}
        if session_ids is not None:
            for sid, due in getattr(self, '_progress_due_by_session', {}).items():
                if sid not in session_ids:
                    remaining_due[sid] = due
        self._progress_due_by_session = remaining_due
        if remaining_due:
            self._progress_dirty = True
            self._progress_session_ids = set(remaining_due)
            self._progress_scope_known = True
            self._progress_publish_due = min(remaining_due.values())
            if getattr(self, '_progress_publish_task', None) is None:
                self._progress_publish_wake = asyncio.Event()
                self._progress_publish_task = self._task(self._flush_progress())
        else:
            self._progress_dirty = False
            self._progress_session_ids = set()
            self._progress_scope_known = False
            self._progress_detail_only = True
            self._progress_record_only = True
            self._progress_stream_only = False
            self._progress_global_keys = set()
        self._progress_publish_error = None
        if getattr(self, 'event_log_view', None) is not None:
            self.event_log_view.flush_work_notifications()
        if getattr(self, '_last_save_was_stream_only', False):
            return
        # Only after the publication committed and its snapshots were handed
        # out. Dirty/error retries remain hot; retirement itself emits no work.
        try:
            self.cold_display.retire()
        except (OSError, ValueError, sqlite3.Error):
            # Publication already committed. Optional cold retirement failure
            # cannot turn its successful durable command into a failed receipt.
            logging.getLogger(__name__).warning('Cold display retirement deferred; resident data kept.', exc_info=True)
        from .history_residency import retire
        try:
            retire(self)
        except (OSError, ValueError, sqlite3.Error):
            logging.getLogger(__name__).warning('History owner retirement deferred; saved and resident state retained.', exc_info=True)

    def _publish_progress(self, *, session_ids=None, detail_only=False, record_only=False, global_keys=(), stream=False):
        """Batch stream/progress updates; final responses and approvals flush now."""
        if getattr(self, 'event_log_view', None) is not None:
            self.event_log_view.invalidate(session_ids, notify=False)
        delay = .05 if stream and self._stream_is_observed(session_ids) else .25
        due = asyncio.get_running_loop().time() + delay
        due_map = getattr(self, '_progress_due_by_session', None)
        if due_map is None:
            due_map = {}
            self._progress_due_by_session = due_map
        if not getattr(self, '_progress_dirty', False):
            self._progress_session_ids = set(session_ids) if session_ids is not None else None
            self._progress_detail_only = detail_only
            self._progress_record_only = record_only
            self._progress_stream_only = bool(stream and detail_only and record_only and session_ids and not global_keys)
            self._progress_global_keys = set(global_keys)
            due_map.clear()
        else:
            pending = (getattr(self, '_progress_session_ids', None)
                       if getattr(self, '_progress_scope_known', False) else None)
            self._progress_session_ids = (pending | set(session_ids)
                                         if pending is not None and session_ids is not None else None)
            self._progress_detail_only = getattr(self, '_progress_detail_only', False) and detail_only
            self._progress_record_only = getattr(self, '_progress_record_only', False) and record_only
            self._progress_stream_only = (getattr(self, '_progress_stream_only', False)
                                          and bool(stream and detail_only and record_only and session_ids and not global_keys))
            self._progress_global_keys = getattr(self, '_progress_global_keys', set()) | set(global_keys)
        if session_ids is not None and self._progress_session_ids is not None:
            for sid in session_ids:
                prev_due = due_map.get(sid)
                if prev_due is None or due < prev_due:
                    due_map[sid] = due
        else:
            due_map.clear()
        self._progress_dirty = True
        self._progress_scope_known = True
        # Only a live subscriber viewing this text needs the shorter batch.
        # Retained/offline clients and hidden workers keep the background window.
        earliest = min(due_map.values()) if due_map else due
        if getattr(self, '_progress_publish_task', None) is None:
            self._progress_publish_due = earliest
            self._progress_publish_wake = asyncio.Event()
            self._progress_publish_task = self._task(self._flush_progress())
        elif earliest < getattr(self, '_progress_publish_due', float('inf')):
            self._progress_publish_due = earliest
            wake = getattr(self, '_progress_publish_wake', None)
            if wake is not None:
                wake.set()

    def _stream_is_observed(self, session_ids):
        if not session_ids or not self.queues:
            return False
        affected = self._affected_detail(session_ids)
        for queue in self.queues:
            session = self.queue_sessions.get(queue)
            if session is not None:
                if session in affected:
                    return True
                continue
            client = self.queue_clients.get(queue)
            record = self.clients.records.get(client, {}) if client is not None else self._state
            if interests(self, record, voice=True, subagent=True).intersection(affected):
                return True
        return False

    def _publish_smart_tool_update(self, *, defer_publish=False):
        """Commit tool receipts before effects/results, batching only the UI snapshot."""
        if defer_publish:
            self.db.commit()
            self._publish_progress(session_ids=set(), record_only=True, global_keys={'smartTools','canvas','canvasArtifacts','view','events','deviceCommands'})
        else:
            self._publish_changes(globals={'smartTools','canvas','canvasArtifacts','view','events','deviceCommands'})

    def _has_pending_deletions(self):
        """True only when unpersisted deletions or forgotten sessions remain."""
        if getattr(self, '_forgotten_session_ids', None):
            return True
        refs = getattr(self, '_session_projection_refs', None)
        if not refs:
            return False
        return any(sid in refs for sid in getattr(self, '_deleted_session_ids', ()))

    async def _flush_progress(self):
        try:
            # A newly observed stream may shorten its own wait without forcing
            # unrelated background sessions to serialize early.
            iterations = 0
            while True:
                while True:
                    remaining = self._progress_publish_due - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        if iterations > 0:
                            await asyncio.sleep(0)
                        break
                    try:
                        await asyncio.wait_for(self._progress_publish_wake.wait(), remaining)
                        self._progress_publish_wake.clear()
                    except asyncio.TimeoutError:
                        break
                iterations += 1
                async with self.lock:
                    if not self._progress_dirty or self.closed:
                        break
                    try:
                        self._commit_due_progress()
                    except Exception as exc:
                        # Retain dirty data for the next transition or shutdown.
                        self._progress_publish_error = str(exc)
                        break
                    if not self._progress_dirty:
                        break
        finally:
            if self._progress_publish_task is asyncio.current_task():
                self._progress_publish_task = None

    def _commit_due_progress(self):
        due_map = getattr(self, '_progress_due_by_session', None)
        scope = getattr(self, '_progress_session_ids', None)
        if not due_map or scope is None or getattr(self, '_progress_global_keys', set()):
            self._commit_pending_progress()
            return
        # Any pending session in scope without an explicit deadline (for example
        # after a prior failed scoped publish) must be flushed immediately rather
        # than dropped when reconstructing remaining work from due_map.
        unscheduled = scope - due_map.keys()
        if unscheduled:
            self._commit_pending_progress()
            return
        now = asyncio.get_running_loop().time()
        due_now = {sid for sid, deadline in due_map.items() if deadline <= now + 0.005}
        if not due_now:
            due_now = set(scope)
        # Pure stream-only ticks between 2.0 s crash-recovery checkpoints emit
        # ephemeral live updates into subscribers' latest-only 'stream' slot
        # with ZERO SQLite writes, ZERO fsyncs, and ZERO view.json rewrites.
        # _progress_dirty stays True with a strictly future checkpoint deadline
        # so any CAS command, get_state, SSE connect, or close() flushes now.
        if (getattr(self, '_progress_stream_only', False)
                and not self.clients.has_unsaved_changes()
                and not self._has_pending_deletions()
                and not getattr(getattr(self, 'handoffs', None), 'changed_sources', ())
                and all(sid in self._session_projection_refs for sid in due_now)):
            mono_now = time.monotonic()
            need_cp = {sid for sid in due_now if self.stream_buffers.needs_checkpoint(sid, now=mono_now)}
            already_cp = {sid for sid in due_now if sid not in need_cp and not self.stream_buffers.is_dirty(sid)}
            ephemeral_only = due_now - need_cp - already_cp
            if ephemeral_only and not need_cp and not already_cp:
                self._emit_ephemeral_stream(ephemeral_only)
                for sid in ephemeral_only:
                    due_map[sid] = max(
                        now + 0.05,
                        self.stream_buffers.next_checkpoint_due(sid, loop_now=now, mono_now=mono_now),
                    )
                self._progress_publish_due = min(due_map.values())
                return
        if due_now >= scope:
            self._commit_pending_progress()
            return
        # Publish only the sessions whose deadline has arrived, leaving slower
        # background sessions coalesced for their own window.
        saved_pending = {sid: deadline for sid, deadline in due_map.items() if sid not in due_now}
        saved_detail = getattr(self, '_progress_detail_only', False)
        saved_record = getattr(self, '_progress_record_only', False)
        saved_stream = getattr(self, '_progress_stream_only', False)
        self._progress_dirty = False
        self._progress_session_ids = set()
        self._progress_due_by_session = saved_pending
        try:
            self._publish(session_ids=due_now, detail_only=saved_detail, record_only=saved_record,
                          stream_only=saved_stream)
        except Exception:
            for sid in due_now:
                saved_pending[sid] = now
            self._progress_due_by_session = saved_pending
            self._progress_session_ids = set(saved_pending) | (scope - due_map.keys())
            self._progress_dirty = True
            self._progress_scope_known = True
            self._progress_detail_only = saved_detail
            self._progress_record_only = saved_record
            self._progress_stream_only = saved_stream
            self._progress_publish_due = min(saved_pending.values())
            raise

    def _emit_ephemeral_stream(self, session_ids):
        """Deliver latest live streaming text to observed subscribers with zero disk writes."""
        if not session_ids:
            return
        self._stream_seq += 1
        stream_seq = self._stream_seq
        affected_detail = self._affected_detail(session_ids)
        index = self.projections.sessions(self.state)
        affected_detail.update(index.by_id[key].get('parentId') for key in session_ids if key in index.by_id)
        affected_detail.discard(None)
        self._browser_snapshot = None
        for client in list(self._client_snapshots):
            record = self.clients.records.get(client, {})
            if interests(self, record, voice=True, subagent=True).intersection(affected_detail):
                self._client_snapshots.pop(client, None)
                self._client_snapshot_preferences.pop(client, None)
        if not self.queues:
            return
        published = {}
        failed = set()

        def deliver():
            for queue in self.queues:
                key = (self.queue_clients.get(queue), self.queue_sessions.get(queue))
                if key in failed:
                    continue
                if key[1] is not None and key[1] not in session_ids:
                    continue
                if key[1] is None and key[0] is not None:
                    record = self.clients.records.get(key[0], {})
                    if not interests(self, record, voice=True, subagent=True).intersection(affected_detail):
                        continue
                if key not in published:
                    try:
                        with self.clients.bind(key[0]):
                            base = (self.session_state(key[1]) if key[1] is not None
                                    else self.browser_state(respect_http_context=False))
                        published[key] = {**base, '_ephemeralStream': True, '_streamSeq': stream_seq}
                    except AssertionError:
                        raise
                    except Exception as exc:
                        failed.add(key)
                        logging.getLogger(__name__).warning(
                            'Failed to project ephemeral stream for client %s (session %s, %s).',
                            key[0], key[1], type(exc).__name__,
                        )
                        continue
                snapshot = self.queue_snapshot(queue, published[key])
                if hasattr(queue, 'put_kind'):
                    queue.put_kind('stream', snapshot)
                else:
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(snapshot)

        if all(self.queue_sessions.get(queue) is None
               and self.clients.records.get(self.queue_clients.get(queue), {}).get('kind') == 'web'
               for queue in self.queues):
            self.directory.read_frame(deliver)
        else:
            deliver()

    async def _flush_pending_progress(self):
        """Publish pending runtime mutations before revision-sensitive access.

        A coalesced update already changed internal state. Externally observed
        reads and compare-and-set commands must first give it a durable revision.
        Internal synchronous readers remain available to code owning the state.
        """
        task = getattr(self, '_progress_publish_task', None)
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._progress_publish_task is task:
                self._progress_publish_task = None
        async with self.lock:
            if getattr(self, '_progress_dirty', False):
                self._commit_pending_progress()
                return True
        return False

    def _commit_pending_progress(self):
        scope = getattr(self, '_progress_session_ids', None)
        if scope is None:
            # Existing host observers wrap the public no-argument boundary.
            # Unknown/global writers retain that exact boundary and full scope.
            self._publish()
        else:
            self._publish(session_ids=scope,
                          detail_only=getattr(self, '_progress_detail_only', False),
                          record_only=getattr(self, '_progress_record_only', False),
                          global_keys=getattr(self, '_progress_global_keys', set()),
                          stream_only=getattr(self, '_progress_stream_only', False))

    def queue_snapshot(self, queue, snapshot):
        """Apply per-connection gating before delivering a snapshot to a subscriber queue."""
        if (isinstance(snapshot, dict)
                and self.queue_browser_reportable.get(queue) is False
                and snapshot.get('clientPreferences') is not None):
            return {**snapshot, 'clientPreferences': None}
        return snapshot

    def subscribe(self, session_id=None):
        from .live_clients import HTTP_BROWSER_REPORTABLE
        from .subscriber_slots import SubscriberSlot
        queue = SubscriberSlot()
        self.queues.add(queue)
        self.queue_tokens[queue] = uuid.uuid4().hex
        client_id = self.clients.current.get()
        self.queue_clients[queue] = client_id
        self.queue_sessions[queue] = session_id
        record = self.clients.records.get(client_id) if client_id else None
        self.queue_browser_reportable[queue] = not (
            (record is not None and record.get('deviceOwner') is not None)
            or HTTP_BROWSER_REPORTABLE.get() is False
        )
        return queue

    def unsubscribe(self, queue):
        self.queues.discard(queue)
        self.queue_tokens.pop(queue, None)
        client_id = self.queue_clients.pop(queue, None)
        self.queue_browser_reportable.pop(queue, None)
        if client_id and client_id not in self.queue_clients.values():
            self.computer_visual.reconcile(client_id, disconnect=True)
            self.ink_overlay.disconnect_if_idle(client_id)
        self.queue_sessions.pop(queue, None)

    def _admit_session(self, metadata):
        """Admit one exact owner; summaries and paging never call this method."""
        identity = metadata['id']
        existing = next((row for row in self._state['sessions'] if row['id'] == identity), None)
        if existing is not None:
            return existing
        from .state_records import load_owner
        saved, control = load_owner(self.db, identity)
        compacted = False
        native_paused = False
        try:
            if saved is not None:
                from .session_projection import hydrate
                context = {'sessions': [copy.deepcopy(saved)], 'runtimeControl': {identity: control} if control is not None else {}}
                hydrate(self.data_dir, context, self.db)
                from .cold_display import compact_execution_references
                reference = dict.get(context['sessions'][0], '_coldFields', {}).get('execution', {})
                # Optional legacy compaction cannot commit a caller's in-flight
                # command. When this admission owns the transaction, its new blob
                # and exact owner pointer commit together before returning.
                compacted = bool(reference and reference.get('executionProjection') not in {1, 2, 3}
                                 and not self.db.in_transaction)
                if compacted:
                    compact_execution_references(context, self.db)
                session = context['sessions'][0]
                # Hydration owns whether a body is actually present. Directory
                # metadata cannot turn an unloaded native view into a loaded one.
                session.update({key: value for key, value in metadata.items()
                                if key not in {'historyLoaded', 'historyLoading'}
                                # The directory keeps only a bounded side link.
                                and not (key == 'sideChat' and 'sideChat' in session)})
                if control is not None:
                    self._state.setdefault('runtimeControl', {})[identity] = context['runtimeControl'][identity]
                self._session_projection_refs[identity] = saved
                # Lifecycle recovery belongs to keyed admission as well as startup.
                # A dormant owner must not retain a pre-restart executing state or
                # gain permission to replay a command when it is first selected.
                from .session_ownership import restore
                from .capacity import restore_observation
                session['executionSuspensionSupported'] = False
                restore_observation(session)
                restore(session)
                self.adapter_for(session).restore(session)
                settle_stream(session)
                restore_voice_usage(session)
                from .conversation_participants import is_mixed_conversation
                from .execution import restore_suspension
                native_paused = restore_suspension(session, self.data_dir)
                if native_paused and is_mixed_conversation(session):
                    self.external_conversations.shared._status(session)
                if not native_paused:
                    interrupt_unfinished(session)
                    from .execution import interrupt_unfinished_workers
                    interrupt_unfinished_workers(session)
                from .management import Management
                session['configurationBusy'] = Management.unresolved_configuration(session)
                if not native_paused and self._native_status(session) in {'working', 'starting', 'ready', 'stopping', 'paused', 'pausing', 'resuming'}:
                    self._set_native_status(session, 'interrupted')
                    session['activity'] = {'phase': 'interrupted', 'label': 'Previous work was interrupted; it has not been replayed.',
                                           'activeTools': [], 'updatedAt': time.time()}
                if session.get('naming', {}).get('status') == 'working':
                    session['naming'] = {'status': 'error', 'error': 'Name generation was interrupted. You can try again.'}
                if session.get('bundleChange', {}).get('phase') == 'working':
                    session['bundleChange'] = {'phase': 'error', 'error': 'The app restarted during a bundle change. Load the conversation and preview again; work was not replayed.'}
                session.pop('bundlePreview', None)
                for message in session.get('messages', []):
                    if not native_paused and (message.get('steering') or {}).get('disposition') in {'sending', 'queued'}:
                        from .conversation_steering import record as record_steering
                        record_steering(self, session, message.get('inputId'), 'unknown',
                            'The app restarted before steering application was confirmed. Nothing was resent.', preserve_pending_post=True)
                    if not native_paused and message.get('delivery', {}).get('status') == 'sending':
                        self._delivery(session, message.get('inputId'), 'unknown')
                for worker in session.get('workers', []):
                    if not native_paused and (worker.get('status') in {'working', 'running', 'starting', 'queued', 'pending', 'stopping', 'paused'} or worker.get('persistent') and worker.get('status') == 'idle'):
                        worker['status'] = 'interrupted'
            else:
                if self.db.execute('SELECT 1 FROM history_local_rows WHERE id=?', (identity,)).fetchone():
                    raise ValueError('The saved conversation record is unavailable; its directory entry was retained.')
                session = self.cold_display.record({**metadata, 'historyLoaded': False, 'historyLoading': False,
                                                    'messages': [], 'workers': [], 'approvals': []})
            from .collaboration import restore_owner
            restore_owner(session, self.instance_id, native_paused=native_paused)
            authority = getattr(self, 'configuration_authority', None)
            if authority is not None:
                compacted = authority.reconcile(session) or compacted
            self._state['sessions'].append(session)
            self.cold_display.touch(identity)
            self.projections.invalidate(state=self._state, session_ids={identity})
            # Durable stores remain authoritative when an owner was not resident at
            # startup. Reapply their fences without starting a worker or schedule.
            for name in ('questions', 'schedules', 'worktrees', 'portability'):
                owner = getattr(self, name, None)
                if owner is not None:
                    owner.sync()
            if compacted:
                self._save(session_ids={identity}, record_only=True)
            return session
        except BaseException:
            if compacted:
                self.db.rollback()
                self._state['sessions'][:] = [row for row in self._state['sessions'] if row['id'] != identity]
                self._state.get('runtimeControl', {}).pop(identity, None)
                self._session_projection_refs.pop(identity, None)
                self.projections.invalidate(state=self._state, session_ids={identity})
            raise

    def approval_request_hash(self, session, approval):
        """Bind an asynchronous human choice to the exact displayed request."""
        if approval['id'].startswith('capability:'):
            return self.configuration_authority.request_view(session, approval['id'])['requestHash']
        if approval['id'].startswith('provider-handoff:'):
            return self.provider_handoff.request_hash(approval['id'])
        if approval['id'].startswith('setup-proxy:'):
            return self.setup_proxy.request_hash(approval['id'])
        if approval['id'].startswith('remote-install:'):
            return self.remote_install.request_hash(approval['id'])
        if approval['id'].startswith('browser-handoff:'):
            return self.browser_handoff.request_hash(approval['id'])
        value = {'approval': approval, 'workspace': session['workspace'],
                 'interruptionRevision': session.get('interruptionRevision', 0),
                 'executionRevision': session.get('executionRevision', 0)}
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def _session(self, sid=None, *, hydrate=False, allow_deleting=False):
        sid = sid or self.state["selectedSessionId"]
        from .session_identity import resolve
        try:
            projections = getattr(self, '_projections', None)
            index = projections.values.get(('session-index',)) if projections is not None else None
            session = index.by_id.get(sid) if index is not None else None
            position = index.positions.get(sid) if session is not None else None
            if (position is None or position >= len(self.state['sessions'])
                    or self.state['sessions'][position] is not session):
                session = next((row for row in self.state['sessions'] if row['id'] == sid), None)
            # Exact app IDs are durable receipt identities. Alias lookup must
            # inspect the complete directory, including dormant duplicate IDs.
            if session is None:
                metadata = self.directory.resolve(sid)
                if metadata is not None:
                    session = self._admit_session(metadata)
        except ValueError as exc:
            raise AppError(str(exc), 409) from None
        if session:
            if not allow_deleting and session.get('_deleting'):
                raise AppError('This chat is being deleted. No new work was started.', 409)
            return self.cold_display.hydrate(session) if hydrate else session
        raise AppError("Select or create a conversation first.", 404)

    def _session_read_sources(self, identities, fields):
        """Read bounded metadata references without admitting dormant owners.

        Optional row labels and plans are not runtime demand. Even
        _session(hydrate=False) would grow the live overlay by a viewed page.
        """
        def collect():
            known = {row['id']: row for row in self.state['sessions']}
            missing = [identity for identity in identities if identity not in known]
            known.update((row['id'], row) for row in self.directory.summary_ids(missing))
            sources = []
            for identity in identities:
                try:
                    session = known.get(identity) or self.directory.resolve(identity)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                if session is None:
                    raise AppError('Select or create a conversation first.', 404)
                session = known.get(session['id'], session)
                if session.get('_deleting'):
                    raise AppError('This chat is being deleted. No new work was started.', 409)
                sources.append({key: session[key] for key in fields if key in session})
            return sources
        return self.directory.read_frame(collect)

    def _session_destination(self, args):
        selected = next((w for w in self.state.get('workspaces', []) if w['id'] == self.state.get('selectedWorkspaceId')), {})
        if not args.get('workspace') and selected.get('available') is False:
            raise AppError('This project folder is unavailable. Choose an existing workspace to start work.')
        return str(Path(args.get("workspace") or selected.get("path") or self.state["settings"]["workspace"]).expanduser().resolve())

    def _require_workspace_scaffold(self, workspace):
        target = next((w for w in self.state['workspaces'] if w.get('path') == workspace), {})
        if not target.get('setupId'):
            return
        from .workspace_provisioning import inspect as inspect_setup
        try:
            setup = inspect_setup(self.data_dir, target['setupId'])
        except (ValueError, OSError):
            raise AppError('Workspace setup cannot be confirmed. Inspect its readiness before starting a chat.', 409) from None
        if not setup.get('scaffolded'):
            status = setup.get('status')
            if status in {'pending', 'running'}:
                raise AppError('This workspace starter is still preparing. Wait for its readiness result before starting a chat.', 409)
            raw_error = setup.get('error')
            detail = raw_error.strip()[:300] if isinstance(raw_error, str) else ''
            suffix = f' {detail}' if detail else ''
            root_git = setup.get('rootGit')
            root_git_status = root_git.get('status') if isinstance(root_git, dict) else None
            repos = setup.get('repositories')
            has_unreconciled_repo = isinstance(repos, list) and any(
                isinstance(row, dict) and row.get('status') in {'running', 'unknown'} for row in repos
            )
            if status == 'partial' and root_git_status in {None, 'pending', 'ready', 'preserved'} and not has_unreconciled_repo:
                raise AppError(
                    f'This workspace starter has not finished setup yet.{suffix} Open Workspaces and retry unfinished setup before starting a chat.',
                    409,
                )
            if status == 'interrupted':
                raise AppError(
                    f'This workspace starter was interrupted before finishing setup.{suffix} Inspect its readiness in Workspaces before starting a chat.',
                    409,
                )
            raise AppError(
                f'This workspace starter did not finish setup.{suffix} Inspect its readiness in Workspaces before starting a chat.',
                409,
            )

    def _new_session(self, args, *, new_root=False):
        from .shared_settings import read_settings
        workspace = self._session_destination(args)
        try:
            self.worktrees.require_available_path(workspace)
        except ValueError as exc:
            raise AppError(str(exc), 409) from None
        self._require_workspace_scaffold(workspace)
        if not Path(workspace).is_dir():
            raise AppError("The workspace folder does not exist.")
        if args.get('includeLocalAgent') and not (args.get('externalAgentId') or args.get('externalAgentIds')):
            raise AppError('Choose at least one external agent to start a mixed conversation.')
        if (args.get('externalAgentId') or args.get('externalAgentIds')) and not args.get('includeLocalAgent'):
            return self.external_conversations.create(args, workspace)
        from .bundle_selection import defaults
        selected_bundle = defaults(self.data_dir, workspace, self.state["settings"].get("appBundle"))["effective"]
        from .new_chat import selection
        try:
            chosen = selection(args.get('selection', {}))
        except ValueError as exc:
            raise AppError(str(exc)) from None
        if args.get('includeLocalAgent'):
            extra = {}
            if chosen and new_root and not args.get('inheritConfiguration'):
                from .provider_catalog import configured_binding
                extra['modelConnectionKey'] = configured_binding(self.data_dir, workspace, chosen['instance'], global_only=False)
            return self.external_conversations.create_mixed(
                args,
                workspace,
                bundle=args.get('bundle') or selected_bundle,
                selection=chosen,
                execution_session_id=args.get('executionSessionId'),
                placement=extra,
            )
        now = time.time()
        # Only ordinary public creation establishes placement proof. This
        # constructor also builds historical import views under existing IDs.
        placement = ({'sessionKind': 'internal', 'sessionPurpose': args['purpose']} if args.get('purpose')
                     else {'sessionKind': 'root', 'workingDirectory': workspace,
                           'executionRevision': 0, 'interruptionRevision': 0,
                           # Delegations are tracked from the start, so none yet means none.
                           'agentRoster': []} if new_root else {})
        if chosen and new_root and not args.get('inheritConfiguration'):
            from .provider_catalog import configured_binding
            placement['modelConnectionKey'] = configured_binding(self.data_dir, workspace, chosen['instance'],
                global_only=args.get('location',{}).get('kind')=='managed')
        from .naming import PLACEHOLDERS
        explicit_title = bool(args.get("title") and args["title"] not in PLACEHOLDERS)
        exec_id = args.get('executionSessionId')
        return self.cold_display.record({**({'selection': chosen} if chosen else {}), **({'location': {'kind': 'managed'}} if args.get('location', {}).get('kind') == 'managed' else {}), **({'runtimeSessionId': exec_id} if exec_id else {}), "id": str(uuid.uuid4()), "title": args.get("title") or "New chat", "titleSource": "manual" if explicit_title else "automatic", **({"autoName": False} if explicit_title and new_root else {}), "bundle": args.get("bundle") or selected_bundle, "workspace": workspace, "status": "idle", "createdAt": now, "recentActivityAt": now, "messages": [], "workers": [], "approvals": [], '_collaborationHostInstanceId': self.instance_id, **placement})

    def _reusable_internal(self, candidate):
        """An idle internal session for the same purpose, folder and bundle."""
        if candidate['sessionPurpose'] == 'side-chat':
            return None
        offset = 0
        while True:
            rows = self.directory.select(
                "session_kind='internal' AND purpose=? AND workspace=? AND status IN ('idle','ready')",
                (candidate['sessionPurpose'], candidate['workspace']), limit=16, offset=offset, state=self.state)
            for row in rows:
                if (row.get('bundle') == candidate['bundle'] and not row.get('configurationBusy')
                        and not any(a.get('status') == 'pending' for a in row.get('approvals', []))):
                    # Reuse is an explicit request for this one mutable owner;
                    # unrelated dormant candidates remain metadata only.
                    return self._session(row['id'], hydrate=False)
            if len(rows) < 16:
                return None
            offset += len(rows)

    def _message(self, session, role, text, via="chat", *, human_post=False, **extra):
        message = {"id": str(uuid.uuid4()), "role": role, "text": text, "via": via, "createdAt": time.time(), **extra}
        session["messages"].append(message)
        # Recovery can restore an unconfirmed user edit before the optional
        # suggestion owner is initialized. Only new assistant completions can
        # supply its proof; keep its constructor/commit after recovery.
        if role == 'assistant':
            self.prompt_suggestions.observe_message(session, message)
        if getattr(self, 'workspace_work', None) and not is_side(session):
            from .workspace_work_coverage import observe
            observe(self.workspace_work, session, message)
        from .chat_navigation import touch, touch_independent_activity
        # Only ordinary send has prepared a trusted UI admission. Other inputs,
        # including UI host actions, must retain their own raw progress truth.
        (touch if human_post else touch_independent_activity)(session)
        self.diagnostics.record('conversation',{'event':'prompt:submit' if role=='user' else 'prompt:complete','data':{'id':message['id'],'role':role,'prompt' if role=='user' else 'response':text,'inputId':extra.get('inputId')}},session_id=session.get('runtimeSessionId') or session['id'],workspace=session['workspace'])
        return message

    def _activity(self, session, phase, label, *, reset=False):
        now = time.time()
        previous = session.get("activity", {})
        session["activity"] = {"phase": phase, "label": label,
            "startedAt": now if reset else previous.get("startedAt", now), "updatedAt": now,
            "activeTools": [] if reset else previous.get("activeTools", []),
            "lastEvent": None if reset else previous.get("lastEvent"),
            **({"lastModelRequestAt": previous["lastModelRequestAt"]}
               if not reset and "lastModelRequestAt" in previous else {})}
        return session["activity"]

    def _task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def bind_runtime_alias(self, setter):
        """Keep an embedding host's runtime reference aligned with this service."""
        self._runtime_alias = setter
        setter(self.runtime)

    @asynccontextmanager
    async def runtime_lifecycle(self):
        """Serialize and track a runtime-retiring operation during host shutdown."""
        if self.closed:
            raise RuntimeError("The runtime host is closing.")
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Runtime lifecycle work requires an asyncio task.")
        self._runtime_lifecycle_tasks.add(task)
        try:
            async with self.runtime_lifecycle_lock:
                # A task can begin after close() has taken its lifecycle-task
                # snapshot, or wait here while shutdown begins.  Reject it after
                # it owns the exclusion, before it can mutate state or run work.
                if self.closed:
                    raise RuntimeError("The runtime host is closing.")
                yield
        finally:
            self._runtime_lifecycle_tasks.discard(task)

    def runtime_candidate(self, *, retention=None):
        """Construct a replacement without mutating or retiring the live runtime."""
        from .runtime import RuntimeManager

        current = self.runtime
        if isinstance(current, RuntimeManager):
            return RuntimeManager(
                app_bridge=current.app_bridge,
                command=current.command,
                startup_timeout=current.startup_timeout,
                progress_interval=current.progress_interval,
                retention=retention if retention is not None else dict(current.retention.settings),
                performance_diagnostics=self.performance_diagnostics,
            )
        from .deployment import load_server_config
        config = getattr(self, "server_config", None) or load_server_config(self.data_dir)
        return RuntimeManager(app_bridge=self.app_bridge,
                              performance_diagnostics=self.performance_diagnostics,
                              retention=retention if retention is not None else config["runtime"])

    async def install_runtime(self, runtime):
        """Publish a prepared runtime consistently to the service and embedding host."""
        if self.closed:
            if runtime:
                await runtime.close()
            raise RuntimeError("The runtime host is closing.")
        self.runtime = runtime
        if runtime is not None and hasattr(runtime, "home"):
            runtime.home = self.data_dir
        from .next_message_configuration import bind
        bind(self, runtime)
        from .update_drain import bind as bind_update
        bind_update(self, runtime)
        self.worktrees.bind_runtime()
        from .conversation_models import bind_runtime
        bind_runtime(self)
        self.state["runtime"]["available"] = runtime is not None
        if hasattr(runtime, "retention"):
            self.state["runtime"]["retention"] = dict(runtime.retention.settings)
        if self._runtime_alias:
            self._runtime_alias(runtime)

    async def replace_runtime(self, candidate):
        """Switch to a preflighted runtime before terminally closing the old one."""
        if self.closed:
            await candidate.close()
            raise RuntimeError("The runtime host is closing.")
        previous = self.runtime
        await self.install_runtime(candidate)
        if previous:
            close_task = asyncio.create_task(previous.close())
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                # Shutdown cancels the lifecycle operation, but the displaced
                # runtime must finish its own cleanup before the new one closes.
                await asyncio.gather(close_task, return_exceptions=True)
                raise
        return previous

    async def discard_runtime(self, candidate):
        """Close an unused replacement candidate without retiring the live runtime."""
        if candidate is not None and candidate is not self.runtime and not getattr(candidate, "_closed", False):
            await candidate.close()

    def _first_use_over(self):
        """Tell the browser tabs that attach later that first use is over.

        A new browser tab has no view of its own and copies the shared view
        (``ClientViews.attach``). An action of an attached client changes only
        that client's view, so the shared view would keep the first setup step
        for good. The client opens Settings at the AI connections by itself
        while the step is "welcome": each new tab, and so each start of the
        app, would open that panel again on an installation that has a
        connection and chats. A view that already left "welcome" is not
        changed, and no client's own view is changed here.
        """
        view = self._state.get('view') or {}
        if view.get('setupJourney') == 'welcome':
            view['setupJourney'] = 'done'

    async def dispatch(self, action, args=None, origin="ui", command_id=None, expected_revision=None, *, include_state=True, caller_session_id=None, admission_check=None):
        # Directory preparation yields outside the service lock. Keep concurrent
        # retries on the same creation command behind its durable receipt, so a
        # conflicting retry cannot create a second folder during that interval.
        reservation = None
        exec_reservation_token = object()
        reserved_ids = []
        if action == 'session.create':
            from .managed_chats import is_managed
            if not (command_id and self.db.execute('SELECT 1 FROM commands WHERE id=?', (command_id,)).fetchone()):
                try:
                    paths = [] if is_managed(args) else [self._session_destination(args or {})]
                    from .collaboration import CREATION
                    creation = CREATION.get()
                    if creation and creation[:2] == (caller_session_id, hashlib.sha256(
                            json.dumps(args or {}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()):
                        paths.append(creation[4]['workingDirectory'])
                    if paths:
                        reservation = self.worktrees.reserve_creation(*paths)
                except (ValueError, OSError) as exc:
                    raise AppError(str(exc), 409) from None
        try:
            if action in {'session.create', 'coordination.create', 'workspace.setup.reconcile'} and command_id:
                lock = self._creation_locks.setdefault(command_id, asyncio.Lock())
                async with lock:
                    return await self._dispatch(action, args, origin, command_id, expected_revision, include_state=include_state, caller_session_id=caller_session_id, admission_check=admission_check, _exec_reservation_token=exec_reservation_token, _reserved_ids=reserved_ids)
            return await self._dispatch(action, args, origin, command_id, expected_revision, include_state=include_state, caller_session_id=caller_session_id, admission_check=admission_check, _exec_reservation_token=exec_reservation_token, _reserved_ids=reserved_ids)
        finally:
            try:
                for rid in reserved_ids:
                    if self._reserved_session_ids.get(rid) is exec_reservation_token:
                        self._reserved_session_ids.pop(rid, None)
            finally:
                self.worktrees.release_creation(reservation)

    def _reset_preference_records(self, manager, expected, command_id, operation, notification_settings, *, scope='preferences'):
        """Commit selected preference records and their outcome together.

        Caller holds the service lock and the existing reset lease. Notifications
        are a separately journaled file participant; SQLite never claims to roll
        that effect back. A late publication error cannot undo this commit.
        """
        keys = {'settings', 'notificationSettings', 'maintenance', 'management',
                'actionStatus', 'managementResults'}
        if scope == 'cleanStart':
            keys.update({'setup', 'smartTools', 'bundleDefaults'})
        before = {key: copy.deepcopy(self.state[key]) for key in keys if key in self.state}
        previous_revision = self.state['revision']
        depth = getattr(self.shell, '_transaction_depth', 0)
        if self.db.in_transaction or depth:
            raise RuntimeError('Finish the current preference transaction before Reset.')
        self.db.execute('BEGIN')
        self.shell._transaction_depth = depth + 1
        try:
            self.appearance.reset_global(expected['appearance'])
            self.state['notificationSettings'] = notification_settings
            if scope == 'cleanStart':
                self._shared_preferences_stamp = None
                self._refresh_shared_preferences()
                self.state['setup'] = {}
            manager.preference_reset_ready(command_id, operation, scope=scope)
            self._publish_changes(globals=keys)
        except BaseException:
            self.db.rollback()
            row = self.db.execute("SELECT value FROM state_records WHERE kind='global' AND id='maintenance'").fetchone()
            durable = json.loads(row[0])['value'] if row else {}
            committed = (durable.get('phase') == 'ready' and durable.get('scope') == scope
                         and durable.get('operationId') == operation)
            if not committed:
                for key in keys:
                    if key in before:
                        self.state[key] = before[key]
                    else:
                        self.state.pop(key, None)
                self.state['revision'] = previous_revision
                if scope == 'cleanStart':
                    self._shared_preferences_stamp = None
                self._browser_snapshot = None
                self._client_snapshots.clear()
                raise
            self.state['revision'] = max(previous_revision + 1, self.state['revision'])
            self._browser_snapshot = None
            self._client_snapshots.clear()
        finally:
            self.shell._transaction_depth = depth
        # This invalidates only transient suggestion work, not saved results,
        # paid claims or the person's conversations.
        try:
            self.prompt_suggestions.invalidate(clear_cache=False)
        except Exception:
            logging.getLogger(__name__).warning('Transient suggestion cleanup after preference reset failed')

    async def _dispatch(self, action, args=None, origin="ui", command_id=None, expected_revision=None, *, include_state=True, caller_session_id=None, admission_check=None, _exec_reservation_token=None, _reserved_ids=None):
        args = dict(args or {})
        if action == 'conversation.send' and 'recoveryAllowance' in args:
            from .transition_allowance import valid_request
            if (not valid_request(args['recoveryAllowance']) or origin not in {'ui', 'user'} or caller_session_id
                    or not command_id or not args.get('sessionId') or 'expectedInterruptionRevision' not in args
                    or {'expectedGenerationId', 'grantId', 'mode', 'recipientAgentId'} & args.keys()
                    or args.get('via', 'chat') != 'chat'):
                raise AppError('A recovery allowance requires a fresh ordinary Send in the original chat with its current settings.', 409)
        if action == 'session.selection':
            validate(args, ACTION_DEFINITIONS[action][1])
            from .client_navigation import read_selection
            async with self.lock:
                return {'accepted': True, 'result': read_selection(self, args['commandId'], caller_session_id)}
        if action == 'session.select' and 'clientId' in args and args['clientId'] != self.clients.current.get():
            raise AppError('Navigation clientId must match the attached client.', 409, code='ui_client_required')
        if action == 'session.select' and origin not in {'ui', 'user'} and not caller_session_id:
            raise AppError('Navigation requires the registered calling conversation.', 403)
        # Four exact passive task actions (including their public alias) use
        # directory metadata plus canonical control-state only. Keep the normal
        # validators and caller guards; never refresh history/admit an overlay.
        passive_task = action in {'task.get', 'task.history', 'task.detail', 'task.receipt'} or (
            action == 'runtime.control' and isinstance(args.get('operation'), str) and args['operation'] in
            {'task.get', 'task.history', 'task.detail', 'task.receipt'})
        passive_metadata = passive_task or action.startswith('session.suggestion.') or action in {'assignment.brief', 'coordination.list', 'conversation.configuration', 'context.maintenance.status', 'conversation.pause', 'conversation.resume', 'verification.surfaces', 'recall.status', 'recall.refresh'}
        if action in {'workspace.environments.removal.read', 'workspace.environments.removal.list'}:
            # Exact retained IDs only. General alias resolution can refresh
            # history and admit a dormant owner before the passive read runs.
            try:
                validate(args, ACTION_DEFINITIONS[action][1])
            except ValidationError as exc:
                raise AppError(exc.message) from None
            from .task_environments import dispatch as environment_dispatch
            return await environment_dispatch(self, action, args, origin, caller_session_id, None)
        for key in ("sessionId", "id") if action in SESSION_ID_ACTIONS else ("sessionId",):
            if key == "sessionId" and args.get(key) is None and action in {
                    "canvas.visibility", "view.update", "attachment.add", "attachment.remove"}:
                # These public schemas permit a client draft before a chat exists.
                # Leave Canvas open/close semantics to its scope-specific guard.
                continue
            if key in args and (not isinstance(args[key], str) or not args[key].strip()):
                raise AppError("Choose a nonempty conversation identity.", 400)
        from .session_identity import resolve
        if args.get('configurationTarget') and args.get('nativeProject'):
            raise AppError('Choose one configuration target.')
        scope = args.pop('nativeProject', None)
        if scope is not None and (not isinstance(scope, str) or not scope or len(scope) > 4000):
            raise AppError('Choose a valid native project.')
        resolved_target = None
        target_key = 'sessionId' if args.get('sessionId') else 'id' if action in SESSION_ID_ACTIONS else None
        if target_key and args.get(target_key):
            if scope is None and origin == 'ui':
                exact = next((row for row in self.state['sessions'] if row['id'] == args[target_key]), None)
                if exact:
                    from .session_identity import project as native_project
                    scope = native_project(exact)
            try:
                target = self.directory.resolve(args[target_key], scope,
                                                include_hidden_workspaces=action == 'session.select' and not {'chatReference', 'peerPreview'} & args.keys())
                if target is None and not passive_metadata:
                    await self.history.refresh()
                    target = self.directory.resolve(args[target_key], scope,
                                                    include_hidden_workspaces=action == 'session.select' and not {'chatReference', 'peerPreview'} & args.keys())
            except ValueError as exc:
                raise AppError(str(exc), 409) from None
            if scope and target is None:
                raise AppError('Session is not in the requested native project.', 404)
            if target:
                args[target_key] = target['id']
                resolved_target = target
        elif scope:
            raise AppError('Supply a session ID with nativeProject.')
        guard_side_chat(self, action, args, caller_session_id, target=resolved_target)
        if action == 'view.update' and origin == 'agent' and 'draft' in args.get('patch', {}):
            # A connected browser can retain drafts for many chats. Its visible
            # chat is checked separately, so it is not authority to overwrite
            # any other saved draft (including the pre-conversation draft).
            if not caller_session_id or args.get('sessionId', caller_session_id) != caller_session_id:
                raise AppError('Agent draft updates must target the calling conversation.', 409)
            args.setdefault('sessionId', caller_session_id)
        if origin not in {"ui", "user", "scheduler"} and caller_session_id and action in {
                "conversation.send", "conversation.stop", "worker.spawn", "worker.message", "worker.steer", "worker.stop"}:
            args.setdefault("sessionId", caller_session_id)
        # Keep older shells/agents on the same non-committing launcher.
        if action == 'view.update' and args.get('patch', {}).get('panel') == 'new-session':
            action, args = 'session.draft', {}
        client_id = self.clients.current.get()
        if client_id is not None and action in {'conversation.send', 'conversation.stop', 'worker.spawn', 'worker.stop', 'worker.steer', 'worker.message', 'approval.respond', 'attachment.add', 'attachment.remove'}:
            args.setdefault('sessionId', self.state.get('selectedSessionId'))
            if not args['sessionId'] and action not in {'attachment.add', 'attachment.remove'}:
                raise AppError('Select a chat first.', 404)
        if action == 'runtime.control' and args.get('operation', '').startswith(('kernels.', 'operations.')):
            raise AppError('Use the shared computation and operation actions; their ownership and dependency checks cannot be bypassed.', 403)
        if action in {'context.recovery.request', 'context.recovery.status'} or (
                action == 'runtime.control' and args.get('operation', '').startswith('context.recovery.')):
            if origin not in {'ui', 'user'} and (not caller_session_id or args.get('sessionId') != caller_session_id):
                raise AppError('Context recovery belongs to the calling conversation.', 409)
            from .collaboration import PRINCIPAL
            if origin not in {'ui', 'user'} and PRINCIPAL.get() not in {None, caller_session_id}:
                raise AppError('A child cannot borrow its parent context recovery authority.', 403)
        if action == 'runtime.control' and args.get('operation') == 'tool.invoke':
            if origin == 'agent' and (not caller_session_id or args.get('sessionId') != caller_session_id):
                raise AppError('Tool invocation must target the calling conversation.', 409)
            from .tool_authority import require_generic_tool
            invocation = dict(args.get('args') or {})
            try:
                require_generic_tool(invocation.get('name'), invocation.get('arguments', {}))
            except ValueError as exc:
                raise AppError(str(exc), 403) from None
            # Actor is host provenance, never a claim from the request body.
            args['args'] = {**invocation, 'actor': origin}
        if action == 'runtime.control' and args.get('operation', '').startswith(('schedule.', 'observation.', 'coordination.')):
            raise AppError('Use the shared schedule actions; direct scheduled input admission is internal.', 403)
        if action == 'runtime.control' and args.get('operation', '').startswith(('configuration.operation.', 'configuration.effect.')):
            raise AppError('Use the operation-bound configuration recovery actions.', 403)
        if action == 'runtime.control' and args.get('operation', '').startswith('memory.'):
            raise AppError('Use the shared memory controls; model consolidation is internal.', 403)
        if action == 'runtime.control' and args.get('operation', '').startswith('execution.'):
            raise AppError('Use Pause or Resume for this conversation; native execution controls are private.', 403)
        if action == 'runtime.control' and args.get('operation', '').startswith(('task.', 'capacity.')):
            action, args = args['operation'], {**args.get('args', {}), 'sessionId': args.get('sessionId')}
        defer_publish = action == 'smartTools.appCall' and not include_state
        if action.startswith(("smartTools.","providers.")) or action in {'updates.featureInstall', 'updates.safeResume', 'updates.forceRestart', 'updates.reconcileManualHandoff', 'updates.waitForIdle', 'updates.cancelWait', 'context.recovery.request', 'context.recovery.status', 'notifications.test'} or (action == 'runtime.control' and args.get('operation') in {'context.recovery.request', 'context.recovery.status'}) or action.startswith('permissions.') and args.get('scope') == 'session':
            command_id = command_id or str(uuid.uuid4())
        if action not in ACTION_DEFINITIONS:
            raise AppError("Unknown action: " + action, 404)
        if action.startswith("notifications.") and origin not in {"ui", "user"}:
            from .notifications import (
                HUMAN_ONLY_NOTIFICATION_ACTIONS,
                contains_routing_fields,
                contains_secret_fields,
            )
            if action in HUMAN_ONLY_NOTIFICATION_ACTIONS:
                raise AppError(
                    "Telegram pairing and authorization actions require a human UI session.",
                    403,
                )
            if action in {"notifications.save", "notifications.configure"}:
                if contains_secret_fields(args):
                    raise AppError(
                        "Notification credentials (botToken, token, topic) cannot be set by an agent. "
                        "Update them in Amplifier notification settings.",
                        403,
                    )
                if contains_routing_fields(args):
                    raise AppError(
                        "Notification routing targets (ntfy server, Telegram chatId, two-way settings) "
                        "require a human UI session.",
                        403,
                    )
        try:
            validate(args, ACTION_DEFINITIONS[action][1])
            if action == "canvas.view":
                from .workspace_canvas import validate_canvas_view_patch
                validate_canvas_view_patch(args["patch"])
            if action.startswith(CONFIGURATION_PREFIXES) and args.get("configurationTarget"):
                from .configuration_target import resolve as configuration_target
                resolved = configuration_target(self, args)
                args["scope"] = resolved["scope"]
        except ValidationError as exc:
            if action == 'question.attachment.add':
                raise AppError('Invalid question upload request. Nothing was sent.') from None
            if action == 'question.answer' and list(exc.path)[:1] == ['values']:
                raise AppError('Invalid structured question values. Nothing was sent.') from None
            if action.startswith('feedback.excerpt.'):
                message = 'Choose a smaller excerpt, up to 64 KB. Nothing was sent.' if list(exc.path) == ['text'] else 'Invalid feedback excerpt request. Nothing was sent.'
                raise AppError(message) from None
            raise AppError(exc.message) from exc
        except ValueError as exc:
            raise AppError(str(exc)) from None
        from .workspace_work_effects import guard as work_effect_guard
        work_effect_guard(self, action, args, origin, caller_session_id)
        if action == 'workspace.previewFile':
            # Passive content read: keep normal validation and admission, but
            # never select a chat, create a command receipt or save app state.
            if admission_check is not None:
                admission_check()
            from .workspace_canvas import preview_workspace_file
            try:
                result = preview_workspace_file(self.state, args['workspace'], args['path'])
            except (OSError, ValueError, RuntimeError) as exc:
                raise AppError(str(exc)) from None
            return {'accepted': True, 'result': result}
        from .update_drain import wait_admission
        from .safe_update import idle_wait
        if idle_wait(self.state.get('updates', {})) and not action.startswith('session.handoff.') and not (
                command_id and self.db.execute('SELECT 1 FROM commands WHERE id=?', (command_id,)).fetchone()):
            wait_admission(self, action, args, origin, caller_session_id, command_id)
        if action.startswith('question.attachment.'):
            # Guard before receipt replay too. An old upload command cannot
            # reveal private metadata after closure or to another caller.
            self.questions.attachment_scope(args, origin)
            if action == 'question.attachment.add':
                if command_id is not None and command_id != args['uploadId']:
                    raise AppError('Use uploadId as the stable command ID.', 409)
                command_id = args['uploadId']
        recovery_operator = None
        if (action in {'configuration.operation.read', 'configuration.operation.reconcile', 'configuration.operation.resume', 'configuration.operation.cancel'}
                and origin not in {'ui', 'user'}
                and (args.get('sessionId') != caller_session_id or action.endswith('.cancel'))):
            from .configuration_recovery import caller_authority
            # Capture the actual caller before routing/lock waits. A later Full
            # off/on or placement/task change cannot renew this invocation.
            try:
                recovery_operator = caller_authority(self.management, args, origin, caller_session_id, active=True,
                    cancellation=action.endswith(('.cancel', '.read')))
            except (ValueError, OSError, KeyError, TypeError):
                raise AppError('Targeted recovery requires a current authenticated Full root, exact operation and same workspace. Nothing was retried.', 403) from None
        if action == 'canvas.openGif' and (origin != 'ui' or client_id is None
                or args.get('clientId', client_id) != client_id
                or self.clients.record().get('kind') != 'web'):
            raise AppError('Open in Canvas requires an explicit click in the originating browser client.', 403)
        if action == 'session.select' and {'chatReference', 'peerPreview'} & args.keys() and (
                origin != 'ui' or client_id is None or self.clients.record().get('kind') != 'web'):
            raise AppError('A chat reference opens only from its originating browser.', 403)
        if action == "approval.respond" and args["id"].startswith("capability:"):
            return await self.configuration_authority.decide(args, origin, command_id,
                                                            admission_check=admission_check)
        if action == 'approval.respond' and args['id'].startswith('provider-handoff:'):
            return await self.provider_handoff.decide(args, origin, command_id,
                                                      admission_check=admission_check)
        if action == 'approval.respond' and args['id'].startswith('setup-proxy:'):
            return await self.setup_proxy.decide(args, origin, command_id,
                                                 admission_check=admission_check)
        if action == 'approval.respond' and args['id'].startswith('remote-install:'):
            from .remote_install import decide as remote_install_decide
            return await remote_install_decide(self, args, origin, admission_check=admission_check,
                                               include_state=include_state)
        if action == 'approval.respond' and args['id'].startswith('browser-handoff:'):
            raise AppError('Use computers.handoff.continue, complete, or cancel for browser handoffs.', 409)
        guard_history_action(self, action, args, origin, caller_session_id)
        if action.startswith('sideChat.'):
            if admission_check is not None:
                admission_check()
            from .side_chat import dispatch as side_chat_dispatch
            return await side_chat_dispatch(self, action, args, origin, command_id, caller_session_id,
                                            include_state=include_state)
        if action.startswith('session.suggestion.'):
            return {'accepted': True, 'result': await self.prompt_suggestions.dispatch(
                action, args, origin, admission_check)}
        if passive_task and origin not in {'ui', 'user'}:
            if not caller_session_id:
                raise AppError('Task reads require a registered calling conversation.', 403)
            from .owned_history import require
            require(self, caller_session_id, args['sessionId'])
        if action == 'peer.preview':
            async with self.lock:
                return self.peer_preview.open(args, origin)
        if action == 'session.select' and 'peerPreview' in args:
            if 'chatReference' in args:
                raise AppError('Choose one source-chat reference.', 400)
            self.peer_preview.select(args, origin)
        if resolved_target is not None and not passive_metadata and action != 'session.titlePreview' and not (action == 'session.select' and {'chatReference', 'peerPreview'} & args.keys()):
            self._admit_session(resolved_target)
        if (origin not in {'ui', 'user'} or 'scope' in args) and action in {'history.list', 'history.shared.list', 'history.shared.view'}:
            reader = caller_session_id or (self.state.get('selectedSessionId') if origin in {'ui','user'} else None)
            if not reader:
                raise AppError('History reads require a registered calling conversation.', 403)
            from .history_query import query_history
            values = {'action':'read' if action.endswith('.view') else 'list',
                'scope':args.get('scope','workspace'), 'offset':args.get('offset',0), 'limit':min(50,args.get('limit',20))}
            if 'include_discovery_issues' in args:
                values['include_discovery_issues'] = args['include_discovery_issues']
            if args.get('workspace'):
                values['workspace'] = args['workspace']
            if action.endswith('.view'):
                values['session_id'] = args['id']
            return {'accepted':True, 'result':await query_history(self,values,reader)}
        if action == 'conversation.participantConfigure':
            return await self.external_conversations.configure_participant(args, origin, admission_check)
        if action == 'conversation.participants.add':
            from .participant_membership import add_participant
            return await add_participant(self, args, origin, admission_check, include_state=include_state)
        if action == 'conversation.participants.remove':
            from .participant_membership import remove_participant
            return await remove_participant(self, args, origin, admission_check, include_state=include_state)
        if action == "approval.respond" and args["id"].startswith("collaboration:"):
            return await self.collaboration.decide(args, origin)
        if action == 'approval.respond' and args['id'].startswith('external:'):
            return await self.external_conversations.approvals.decide(
                args, origin, command_id, admission_check=admission_check, expected_revision=expected_revision)
        routed = await self.collaboration.route(action, args, origin, command_id, caller_session_id)
        if routed is not None:
            return routed
        if action in {'conversation.pause', 'conversation.resume'}:
            from .conversation_execution import dispatch as execution_dispatch
            return await execution_dispatch(self, action, args, origin, command_id, caller_session_id,
                include_state=include_state, admission_check=admission_check)
        if action == 'conversation.delivery':
            # A check is not another send command. Skip ordinary history refresh and
            # per-check receipt/publication; exact new acceptance still reconciles
            # through the existing delivery owner below.
            if admission_check is not None:
                admission_check()
            return {'accepted': True, 'hostInstanceId': self.instance_id,
                    'result': await self._check_delivery(args['sessionId'], args['inputId'])}
        if action == 'conversation.configuration':
            from .conversation_configuration import read
            async with self.lock:
                return {'accepted': True, 'result': read(self, args)}
        if action == 'configuration.patchPlacement.read':
            from .patch_placement import read
            try:
                return {'accepted': True, 'result': await read(self.management, args, origin, caller_session_id)}
            except (ValueError, OSError, KeyError, TypeError):
                raise AppError('Patch placement cannot be verified for this calling root. No worker was started.', 409) from None
        if action == 'configuration.operation.read':
            from .configuration_recovery import command as recovery_command
            async with self.lock:
                try:
                    result = recovery_command(self.management, action, args, origin, caller_session_id,
                        **({'operator': recovery_operator} if recovery_operator is not None else {}))
                except (ValueError, OSError, KeyError, TypeError):
                    raise AppError('The retained configuration operation cannot be verified. Nothing was retried.', 409) from None
            return {'accepted': True, 'result': result}
        if action == 'configuration.operation.cancel' and args.get('stopIdleWorker') is True:
            from .configuration_recovery import stop_and_cancel
            fingerprint = command_fingerprint(action, args, origin, client_id, caller_session_id=caller_session_id)
            return await stop_and_cancel(
                self, args, origin, caller_session_id, command_id, fingerprint,
                admission_check=admission_check, expected_revision=expected_revision, include_state=include_state)
        if action.startswith("session.handoff."):
            return await self.handoffs.dispatch(action, args, origin, caller_session_id,
                include_state=include_state, admission_check=admission_check)
        if action.startswith("access."):
            return await self.access_mode.dispatch(action, args, origin, command_id, caller_session_id,
                admission_check=admission_check, expected_revision=expected_revision)
        if action.startswith("capability."):
            return await self.configuration_authority.dispatch(action, args, origin, command_id, caller_session_id)
        if action.startswith("workspace.work."):
            return await self.workspace_work.dispatch(action, args, origin, command_id, caller_session_id)
        if action == 'configuration.patchPlacement.bind' and command_id:
            from .patch_placement import retained_receipt
            async with self.lock:
                if admission_check is not None:
                    admission_check()
                try:
                    retained = retained_receipt(self.management, args, origin, caller_session_id,
                        command_id, command_fingerprint(action, args, origin, client_id))
                except (ValueError, OSError, KeyError, TypeError):
                    raise AppError('The retained patch binding cannot be verified for this root. No effect was admitted.', 409) from None
            if retained is not None:
                return retained
        configuration_authority = self.configuration_authority.capture(action, args, origin, caller_session_id)
        if action in {'providers.chatHelpers', 'providers.configureChatHelpers'}:
            async with self.lock:
                if admission_check:
                    admission_check()
                self.configuration_authority.check(configuration_authority)
                if args.get('configurationTarget', {'kind': 'global'}) != {'kind': 'global'}:
                    raise AppError('Chat helpers use app-global Settings.', 409)
                try:
                    result = await self.prompt_suggestions.manager.perform(action, {
                        **args, 'workspace': str(self.data_dir), 'scope': 'global'})
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                if action == 'providers.configureChatHelpers':
                    self.prompt_suggestions.invalidate()
                    self.state['settings']['chatHelpers'] = result['chatHelpers']
                    self.state['configurationRevision'] = self.state.get('configurationRevision', 0) + 1
                    self._publish_changes(sessions=set(), globals={'settings', 'configurationRevision'})
                    result['configurationRevision'] = self.state['configurationRevision']
                return {'accepted': True, 'result': result, 'effects': []}
        if action == 'instanceBranding.get':
            return {'accepted': True, 'result': self.instance_branding.snapshot(), 'effects': []}
        if action == 'externalAgents.discoverInstance':
            from .external_agent_settings import discover_instance
            return await discover_instance(self, args, origin, configuration_authority, admission_check)
        if action in {'externalAgents.list', 'externalAgents.get'}:
            from .external_agent_settings import catalog, read
            async with self.lock:
                if admission_check is not None:
                    admission_check()
                self.configuration_authority.check(configuration_authority)
                result = catalog(self) if action.endswith('.list') else read(self, args['id'])
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result}
        if action in TEST_RUNNER_ACTIONS:
            from .registered_test_runners import dispatch as test_runner_dispatch
            return await test_runner_dispatch(self, action, args, configuration_authority)
        if action in TEST_CAPACITY_ACTIONS:
            if action.startswith('testing.sandbox.'):
                from .test_environment_setup import sandbox_dispatch
                return await sandbox_dispatch(self, action, args, configuration_authority)
            from .test_capacity_settings import dispatch as test_capacity_dispatch
            return await test_capacity_dispatch(self, action, args, configuration_authority)
        if action in TEST_EXECUTION_ACTIONS:
            from .test_execution_settings import dispatch as test_execution_dispatch
            return await test_execution_dispatch(self, action, args, configuration_authority)
        if action in TEST_QUEUE_ACTIONS:
            return await self.test_queue.dispatch(action, args, origin, caller_session_id, configuration_authority)
        if action in ENVIRONMENT_ACTIONS:
            from .task_environments import dispatch as environment_dispatch
            return await environment_dispatch(self, action, args, origin, caller_session_id, configuration_authority)
        if action in WORKSPACE_RESOURCE_ACTIONS:
            from .workspace_resources import dispatch
            return await dispatch(self, action, args, origin, command_id, caller_session_id)
        if action.startswith("profiling."):
            host = getattr(self, "profiling_host", None)
            if host is None:
                raise AppError("Profiling requires the running host adapter.", 503)
            return await host.dispatch(action, args, command_id)
        transfer_sid = None
        if action in {'outputs.attach', 'outputs.attachMedia', 'outputs.attachChatReference', 'outputs.write', 'outputs.review', 'outputs.unlink', 'outputs.relink', 'outputs.comment',
                      'session.rename', 'session.naming', 'session.delete', 'message.edit', 'conversation.send', 'conversation.retry',
                      'worker.spawn', 'worker.message', 'worker.steer', 'question.answer', 'operations.submit', 'operations.write'}:
            transfer_sid = args.get('sessionId') or (args.get('id') if action.startswith('session.') else None) or self.state.get('selectedSessionId')
            if transfer_sid:
                # Snapshot without yielding; final admission below checks it
                # under the mutation lock without changing its queue ordering.
                try: transfer_context = self.portability.write_context(transfer_sid)
                except ValueError as exc: raise AppError(str(exc), 409) from exc
        if action == 'settings.connection.services':
            from .settings_actions import services
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [],
                    'result': {'services': services(), 'kind': 'supported-services', 'savedConnections': False}}
        if action in {'voice.configuration','voice.configure','voice.preview'}:
            from .voice_settings import dispatch as voice_settings_dispatch
            from .voice import VoiceError
            try:
                result = await voice_settings_dispatch(self, action, args)
            except VoiceError as exc:
                raise AppError(str(exc), exc.status) from None
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result,
                    **({'state': self.browser_state()} if include_state else {})}
        if action == 'feedback.excerpt.review':
            try:
                result = await self.feedback.excerpts.review(args)
            except ValueError as exc:
                raise AppError(str(exc), 409) from None
            except Exception:
                raise AppError('The excerpt destination could not be checked. Nothing was sent.', 409) from None
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result}
        if action in {'feedback.readiness', 'feedback.submission'}:
            if admission_check is not None:
                admission_check()
            if action == 'feedback.readiness':
                from .feedback import github_readiness
                result = await github_readiness()
            else:
                result = self.feedback.submission(args['requestId'], origin, caller_session_id)
            if admission_check is not None:
                admission_check()
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result}
        if action == 'feedback.destination':
            from . import feedback as feedback_module
            from . import feedback_context
            from .attachments import file_path as feedback_file_path
            full_owner = caller_session_id if feedback_context.enabled(self, origin, caller_session_id) else None
            try:
                repo = await feedback_module.github_api('repos/' + feedback_module.REPOSITORY, None)
                if repo.get('full_name') != feedback_module.REPOSITORY or type(repo.get('id')) is not int or type(repo.get('private')) is not bool:
                    raise ValueError('Invalid destination')
            except Exception:
                raise AppError('The feedback destination could not be verified. Nothing was uploaded.', 409) from None
            # Re-read exact staged bytes, including drafts saved before hashes
            # were exposed in the UI. This is a review, never upload consent.
            async with self.lock:
                reviewed_files = []
                staged = feedback_context.rows(self, full_owner) if full_owner else self.state.get('view', {}).get('feedbackDraft', {}).get('attachments', [])
                for row in staged:
                    if row.get('excerpt'):
                        continue
                    try:
                        path, _ = feedback_file_path(self.data_dir, row['id'])
                        digest = await asyncio.to_thread(lambda p=path: hashlib.sha256(p.read_bytes()).hexdigest())
                    except (OSError, ValueError):
                        raise AppError('A staged file is unavailable. Remove it or attach it again before review.', 409) from None
                    reviewed_files.append({'id': row['id'], 'sha256': digest})
            return {'accepted': True, 'result': {'repository': repo['full_name'], 'repositoryId': repo['id'],
                    'visibility': 'private' if repo['private'] else 'public'}, 'files': reviewed_files, 'effects': []}
        if action in {'feedback.diagnostics', 'feedback.report'}:
            async with self.lock:
                try:
                    result = self.feedback.report(args) if action == 'feedback.report' else self.feedback.diagnostics(args)
                except ValueError as exc:
                    raise AppError(str(exc), 400 if action == 'feedback.report' else 404) from None
                effects = ([{'type': 'download', 'filename': result['filename'], 'mime': result['mime'],
                             'content': result['content']}]
                           if action == 'feedback.report' and args.get('destination') == 'download' else [])
                return {'accepted': True, 'revision': self.state['revision'], 'effects': effects, 'result': result}
        if action == 'updates.diagnostics':
            if not self.update_manager:
                raise AppError('Update service is unavailable.')
            from .update_report import collect
            result = await collect(self.update_manager)
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result}
        if (action == "runtime.control" and str(args.get("operation", "")).startswith("mcp.skills.")):
            raise AppError("Use the conversation's Skills controls, not raw runtime controls.", 403)
        if action in {"smartTools.skillsInspect", "smartTools.skillsSource", "smartTools.skillsDiscover", "smartTools.skillsGrant"}:
            from .prompt_suggestions import BROWSER
            browser = BROWSER.get()
            if origin not in {"ui", "user"} or not browser or not browser["valid"]():
                raise AppError("Use the signed-in browser's Skills controls.", 403)
        if origin == "agent" and action in {"smartTools.eventsSubscribe", "smartTools.subscribe", "smartTools.readResource"}:
            if not caller_session_id or args.get("sessionId", caller_session_id) != caller_session_id:
                raise AppError("This observation must belong to the calling conversation.", 403)
            args = {**args, "sessionId": caller_session_id}
        if action in {'smartTools.resume', 'smartTools.taskGet', 'smartTools.taskResult',
                      'smartTools.taskCancel', 'smartTools.taskUpdate', 'smartTools.taskRecover', 'smartTools.taskSubscribe'}:
            if not self.smart_tools:
                raise AppError('Smart Tools service is unavailable.')
            operation = self.smart_tools.operation(args['operationId'])
            target_session = (operation or {}).get('target', {}).get('sessionId')
            if operation is None or (
                    origin == 'agent' and (not caller_session_id or target_session != caller_session_id)):
                raise AppError('This operation does not belong to the calling conversation.', 403)
            if origin in {'ui', 'user'}:
                scope = self.smart_tools.interactions.active.get(args['operationId'])
                client_id = self.clients.current.get()
                if (not client_id or target_session and self.state.get('selectedSessionId') != target_session
                        or scope and scope.client not in (None, client_id)):
                    raise AppError('Open this operation in its originating browser.', 403)
            elif origin != 'agent':
                raise AppError('This operation requires its original caller.', 403)
        if action in {'smartTools.eventsCancel', 'smartTools.eventsReconnect'}:
            subscription = next((row for row in self.smart_tools.state["subscriptions"]
                                 if row["id"] == args["subscriptionId"]), None)
            if subscription is None:
                raise AppError("This observation is unavailable.", 404)
            sid = subscription.get("sessionId")
            if (origin == "agent" and (not caller_session_id or sid != caller_session_id)
                    or origin in {"ui", "user"} and sid != self.state.get("selectedSessionId")):
                raise AppError("This observation belongs to another conversation.", 403)
        if action == 'smartTools.readResult':
            if not self.smart_tools:
                raise AppError('Smart Tools service is unavailable.')
            async with self.lock:
                if expected_revision is not None and expected_revision != self.state['revision']:
                    raise AppError('The app changed. Refresh its state and retry.', 409)
                try:
                    value = self.smart_tools.read_operation(args)
                except ValueError as exc:
                    raise AppError(str(exc)) from None
                return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': value}
        if action == 'session.titlePreview':
            from .chat_title_preview import read as read_title
            # Copy only catalog identity/name fields. Reading a cold message
            # property here would hydrate a whole chat just to label a row.
            async with self.lock:
                source = self._session_read_sources([args['sessionId']],
                    ('id', 'runtimeSessionId', 'nativeIdentity', 'nativeProject', 'workspace',
                     'title', 'titleSource', 'nativeNameSource'))[0]
            result = await asyncio.to_thread(read_title, self.data_dir, source)
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result}
        if action in {'theme.list', 'theme.read'}:
            from . import theme_library
            value = await asyncio.to_thread(theme_library.listing, self) if action == 'theme.list' else await asyncio.to_thread(theme_library.read, self, args['id'])
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': value}
        if action == 'canvas.views.reveal':
            from .canvas_reveal import reveal
            async with self.lock:
                row, preference = self.canvas_views.target(args)
                try:
                    result = await reveal(row.get('path'), self.instance_id, args)
                except (ValueError, OSError) as error:
                    raise AppError(str(error), 409) from None
            return {'accepted':True,'result':result,'effects':[]}
        if action in STORAGE_CLEANUP_ACTIONS:
            from .storage_cleanup import dispatch as cleanup_dispatch
            return await cleanup_dispatch(self, action, args, origin, command_id, caller_session_id)
        if action in {'storage.historyDeletePreview', 'storage.historyDelete'}:
            from .managed_deletion import dispatch as delete_history
            selection = {key: args[key] for key in ('project', 'nativeId') if args.get(key)}
            identity = 'history-' + uuid.uuid4().hex
            if action == 'storage.historyDelete':
                saved = self.db.execute('SELECT id,value FROM managed_deletions WHERE token=?', (args['confirmationToken'],)).fetchone()
                if not saved or json.loads(saved[1]).get('historySelection') != selection:
                    raise AppError('Review this session history before confirming deletion.', 409)
                identity = saved[0]
            return await delete_history(self, 'session.deletePreview' if action.endswith('Preview') else 'session.delete', {**args, 'id':identity}, origin, include_state, history=selection)
        if action in {'storage.backupDeletePreview', 'storage.backupDelete'}:
            from .storage_backup_cleanup import dispatch as backup_cleanup
            return await backup_cleanup(self, action, args)
        if action in {'storage.inspect','workspace.deleteFilesPreview','workspace.deleteFiles'}:
            from .storage_usage import dispatch as storage_dispatch
            return await storage_dispatch(self, action, args, include_state)
        if action == 'session.promoteToWorkspace':
            from .managed_chats import promote_to_workspace
            async with self.lock:
                try:
                    result = promote_to_workspace(self, args['id'], name=args.get('name'))
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                return {'accepted': True, 'result': result, **({'state': self.browser_state()} if include_state else {})}
        if action in {'session.deletePreview', 'session.delete'}:
            from .managed_deletion import dispatch as delete_managed_chat
            out = await delete_managed_chat(self, action, args, origin, include_state)
            if action == 'session.delete':
                async with self.lock:
                    self.setup_proxy.end_for_session(args['id'])
                    self.browser_handoff.end_for_session(args['id'])
                    self.private_secrets.end_for_session(args['id'])
                    self.remote_install.drop_session(args['id'])
            return out
        if action == 'smartTools.call' and self.computers.recognized(args.get('id'), args.get('name')):
            # Reuse the durable generic operation owner but return its actual
            # image content. A Reach task has no arbitrary host task deadline.
            return await self.computers.dispatch('computers.call', {
                'deviceId': args['id'], 'sessionId': args.get('sessionId') or caller_session_id,
                'name': args['name'], 'arguments': args.get('arguments', {})},
                origin, caller_session_id, command_id)
        if action in BROWSER_HANDOFF_ACTIONS:
            if callable(admission_check):
                admission_check()
            return await self.browser_handoff.dispatch(action, args, origin, caller_session_id, command_id)
        if action in PRIVATE_SECRETS_ACTIONS:
            if callable(admission_check):
                admission_check()
            return await self.private_secrets.dispatch(
                action, args, origin, command_id, caller_session_id,
                include_state=include_state,
            )
        if action.startswith('computers.'):
            return await self.computers.dispatch(action, args, origin, caller_session_id, command_id)
        if action in REMOTE_INSTALL_ACTIONS:
            from .remote_install import dispatch as remote_install_dispatch
            return await remote_install_dispatch(self, action, args, origin, caller_session_id,
                                                 admission_check=admission_check)
        if action in VERIFICATION_ACTIONS:
            from .deliverable_verification import dispatch as verification_dispatch
            return await verification_dispatch(self, action, args, origin, caller_session_id, admission_check=admission_check)
        if action in PROVIDER_HANDOFF_ACTIONS:
            return await self.provider_handoff.dispatch(
                action, args, origin, command_id, caller_session_id,
                admission_check=admission_check,
            )
        if action in SETUP_PROXY_ACTIONS:
            return await self.setup_proxy.dispatch(
                action, args, origin, command_id, caller_session_id,
                admission_check=admission_check,
            )
        if action.startswith('ink.'):
            if origin == 'agent' and (not caller_session_id or args.get('sessionId') != caller_session_id):
                raise AppError('Ink operations belong to the calling conversation.', 403)
            return await self.ink_overlay.dispatch(action, args)
        if action in INTEGRATION_EVIDENCE_ACTIONS:
            from .integration_evidence import dispatch as integration_dispatch
            return await integration_dispatch(self, action, args, origin, command_id, caller_session_id)
        if action == 'runtime.dependencies':
            from .artifact_runtime import discover
            async with self.lock:
                if expected_revision is not None and expected_revision != self.state['revision']:
                    raise AppError('The app changed. Refresh its state and retry.', 409)
                sid = args.get('sessionId') or self.state.get('selectedSessionId')
                if sid:
                    self._session(sid, hydrate=False)
            verify = args.get('verifyImports') is True
            host = await discover('host', **({'verify': True} if verify else {}))
            worker = {'status': 'unavailable', 'reason': 'No running session runtime.', 'sessionId': sid}
            if sid and self.runtime and hasattr(self.runtime, 'dependencies'):
                worker = await self.runtime.dependencies(sid, **({'verify': True} if verify else {}))
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [],
                'result': {'host': host, 'worker': worker},
                **({'state': self.browser_state()} if include_state else {})}
        if action.startswith('observation.'):
            try:
                result = await self.observations.dispatch(action, args, origin, command_id)
            except ValueError as exc:
                raise AppError(str(exc), 409) from None
            return {'accepted': True, 'result': result}
        if action.startswith('schedule.'):
            try:
                result = await self.schedules.dispatch(action, args, origin, command_id, caller_session_id)
            except ValueError as exc:
                raise AppError(str(exc), 409) from None
            return {'accepted': True, 'result': result, **({'state': self.browser_state()} if include_state else {})}
        if action.startswith('assignment.'):
            return await self.assignments.dispatch(action, args, origin, command_id, caller_session_id)
        if action.startswith("modelCapacity."):
            from .model_capacity_settings import dispatch as model_capacity_dispatch
            return await model_capacity_dispatch(self, action, args, origin, command_id, caller_session_id)
        if action.startswith("capacity."):
            from .capacity import dispatch as capacity_dispatch
            return await capacity_dispatch(self, action, args, origin, command_id, include_state)
        if action == 'context.inspect':
            if origin not in {'ui', 'user'} and args['sessionId'] != caller_session_id:
                raise AppError('Context inspection must target the calling conversation.', 403)
            from .context_inspection_read import read
            return {'accepted': True, 'result': await read(self, args)}
        if action == 'context.maintenance.status':
            if origin not in {'ui', 'user'} and args['sessionId'] != caller_session_id:
                raise AppError('Context maintenance inspection must target the calling conversation.', 403)
            from .context_maintenance import read
            return {'accepted': True, 'result': await read(self, args)}
        if action.startswith('task.'):
            if action == 'task.waitForUpdate' and origin not in {'ui', 'user'} and args['sessionId'] != caller_session_id:
                raise AppError('Update waits must target the calling conversation.', 403)
            from .task_continuity import dispatch as task_dispatch
            return await task_dispatch(self, action, args, origin, command_id, include_state, guard=admission_check)
        if action in {'question.list', 'question.read'}:
            async with self.lock:
                return {'accepted': True, 'result': self.questions.read(action, args),
                        **({'state': self.browser_state()} if include_state else {})}
        if action == 'requestedReturn.list':
            async with self.lock:
                if admission_check is not None:
                    admission_check()
                return {'accepted': True, 'result': self.external_returns.list_for_host(args['sessionId']),
                        **({'state': self.browser_state()} if include_state else {})}
        if action in {'question.attachment.list', 'question.attachment.status'}:
            async with self.lock:
                return {'accepted': True, 'result': self.questions.attachment_command(action, args, origin)}
        if action.startswith("coordination."):
            try:
                return await self.coordination.dispatch(action, args, origin, command_id, include_state, caller_session_id,
                                                        admission_check=admission_check)
            except ValueError as exc:
                raise AppError(str(exc)) from None
        if action == 'chats.search':
            from .chat_search import search as search_chats
            result = await search_chats(self, args, origin=origin, caller_session_id=caller_session_id)
            return {'accepted': True, 'revision': self.state['revision'], 'effects': [], 'result': result}
        if action.startswith(('recall.', 'memory.')):
            return await self.recall.dispatch(action,args,origin,command_id,caller_session_id)
        if action in MESSAGE_INTERACTIONS and origin == 'agent' and (not caller_session_id or args['sessionId'] != caller_session_id):
            raise AppError('Message actions must target the calling conversation.', 403)
        reveal_message = None
        if action == "message.reveal":
            session = self._session(args["sessionId"])
            if not args.get('loadedOnly') and session.get("nativeProject") and not any(row["id"] == args["messageId"] for row in session.get("messages", [])):
                # Presentation needs saved bytes/identity, not generation
                # authority. Native indexes are not visible paging ordinals.
                from .automatic_history import read_transcript
                window = await asyncio.to_thread(read_transcript, copy.deepcopy(session), limit=None)
                reveal_message = next((row for row in window["messages"] if row["id"] == args["messageId"]), None)
        if (action.startswith(('canvas.views.', 'canvas.apps.', 'canvas.versions.')) or action in {'theme.preview', 'theme.revert', 'canvas.visibility', 'canvas.show', 'canvas.select', 'canvas.reference', 'smartTools.viewStatus', 'smartTools.reconnectView', 'smartTools.reviewView', 'smartTools.updateView', 'message.reply', 'message.replyClear', 'message.reveal'}) and 'clientId' in args and not (action == 'smartTools.viewStatus' and origin == 'agent'):
            if client_id is None:
                with self.clients.bind(args['clientId']):
                    return await self.dispatch(action, args, origin, command_id, expected_revision, include_state=include_state, caller_session_id=caller_session_id)
            if args['clientId'] != client_id:
                raise AppError('The canvas view command targets a different client.')
        if action in {'smartTools.reconnectView', 'smartTools.reviewView'} and origin == 'agent' and (
                not caller_session_id or self.state.get('selectedSessionId') != caller_session_id):
            raise AppError('Choose a client displaying the calling conversation before recovering its tool view.', 409)
        if action == 'smartTools.updateView' and origin not in {'ui', 'user'}:
            raise AppError('A person must review and approve changed tool contracts in their own view.', 403)
        if action == 'smartTools.viewStatus':
            from .mcp_view_recovery import inspect, inspect_for_session
            if not self.smart_tools:
                raise AppError('Smart Tools service is unavailable.')
            async with self.lock:
                result = (inspect_for_session(self, args['canvasId'], caller_session_id, args.get('clientId'))
                          if origin == 'agent' else inspect(self, args['canvasId']))
                return {'accepted': True, 'result': result, 'effects': []}
        if action.startswith("kernels."):
            from .computation import dispatch
            wait_admission(self, action, args, origin, caller_session_id, command_id)
            return await dispatch(self, action, args, origin)
        if action.startswith("operations."):
            wait_admission(self, action, args, origin, caller_session_id, command_id)
            return await self.operations.dispatch(action, args, origin, command_id)
        if action.startswith("computer.visual."):
            return await self.computer_visual.dispatch(action, args, command_id, origin)
        if action.startswith("voice.visual."):
            return await self.voice_visual.dispatch(action, args, command_id, origin)
        if action.startswith("outputs."):
            return await self.outputs.dispatch(action,args,origin,command_id)
        if action.startswith('publishing.'):
            if origin == 'agent' and (not caller_session_id or args['sessionId'] != caller_session_id):
                raise AppError('Publishing actions must target the calling conversation.', 409)
            try:
                result = await self.publishing.dispatch(action, args, origin, command_id)
            except ValueError as exc:
                code = getattr(exc, 'code', None)
                raise AppError(str(exc), 503 if code == 'unknown_outcome' else 409, code=code, receipt=getattr(exc, 'receipt', None)) from None
            return {'accepted': True, 'result': result, **({'state': self.browser_state()} if include_state else {})}
        if action.startswith("shell."):
            return await self.shell.dispatch(action, args, origin, command_id)
        if action.startswith("appearance."):
            return await self.appearance.dispatch(action, args, origin, command_id)
        if action in CLIENT_PREFERENCE_ACTIONS:
            return await self.client_preferences.dispatch(action, args, origin, command_id)
        if action.startswith('terminal.'):
            manager = getattr(self, 'terminal_setup', None)
            if manager is None:
                raise AppError('Terminal setup is available through the running Amplifier service.', 503)
            try:
                return await manager.perform(action, args, command_id)
            except (ValueError, OSError, TimeoutError) as exc:
                raise AppError(str(exc) if isinstance(exc, ValueError) else 'Terminal setup could not finish. Check server release access and retry.', 409) from None
        if action == 'runtime.control' and args.get('operation') in {'history.edit','history.rewind'}:
            raise AppError('Use message.edit to revise conversation history.')
        checked_session = None
        implicit_session = False
        if action.startswith('portability.'):
            try:
                result = await self.portability.dispatch(action, args, origin, command_id)
            except (ValueError, OSError, KeyError) as exc:
                raise AppError(str(exc), 409) from None
            return {'accepted': True, 'result': result, **({'state': self.browser_state()} if include_state else {})}
        if action.startswith('worktree.'):
            try:
                result = await self.worktrees.dispatch(action, args, origin, command_id, caller_session_id)
            except (ValueError, OSError) as exc:
                raise AppError(str(exc), 409) from None
            return {'accepted': True, 'result': result, **({'state': self.browser_state()} if include_state else {})}
        passive_configuration = action == 'bundle.preview' or (
            action == 'runtime.control' and args.get('operation') in {'configuration.catalog', 'provider.queueSelection'})
        # Top-level recovery actions share every runtime.control pre-admission fence.
        recovery_operation = action if action in {'context.recovery.request', 'context.recovery.status'} else (
            args.get('operation') if action == 'runtime.control'
            and args.get('operation') in {'context.recovery.request', 'context.recovery.status'} else None)
        # A person's runtime.control status read still prepares a cold or stale
        # chat: the shipped "Continue preparing this chat" panel needs its offer.
        # The top-level action and every other origin stay passive.
        preparing_status = (action == 'runtime.control' and origin in {'ui', 'user'}
                            and recovery_operation == 'context.recovery.status')
        if not passive_configuration and action in {'question.answer', 'conversation.send', 'conversation.queue.sendNow', 'conversation.retry', 'conversation.delivery', 'worker.spawn', 'worker.message', 'worker.steer', 'worker.stop', 'call.start', 'message.edit', 'session.fork', 'session.recover', 'session.takeover', 'session.naming', 'runtime.control', 'context.recovery.request', 'context.recovery.status', 'configuration.inspect', 'configuration.apply', 'bundle.save', 'bundle.export', 'bundle.preview', 'bundle.switch', 'bundle.fork'}:
            sid = args.get('sessionId') or (args.get('id') if action in {'session.fork', 'session.recover', 'session.takeover', 'session.naming', 'configuration.inspect', 'configuration.apply'} else None) or self.state.get('selectedSessionId')
            if sid:
                checked_session = sid
                implicit_session = not (args.get('sessionId') or (args.get('id') if action in {'session.fork', 'session.recover', 'session.takeover', 'session.naming', 'configuration.inspect', 'configuration.apply'} else None))
                eager_hydrate = action == 'worker.spawn' or (action == 'message.edit' and args.get('mode', 'fork') == 'current')
                try:
                    with measure(self, 'input.history', session_id=sid) if action in {'conversation.send', 'conversation.retry', 'conversation.queue.sendNow'} else nullcontext():
                        if action in {'conversation.send', 'conversation.retry', 'conversation.queue.sendNow'}:
                            await self.history.ensure_loaded(sid, hydrate=False)
                        elif eager_hydrate:
                            await self.history.ensure_loaded(sid, hydrate=True)
                        else:
                            await self.history.ensure_loaded(sid)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                except OSError:
                    if eager_hydrate:
                        raise AppError('The saved conversation data could not be read. Its files were preserved.', 409) from None
                    raise
                from .queued_delivery import steering_now
                deferred_or_steering = (action == 'conversation.send' and (args.get('deliveryMode') == 'after_turn'
                    or steering_now(self._session(sid, hydrate=False), args)))
                if not deferred_or_steering and action in {'conversation.send','conversation.retry','worker.spawn','call.start','runtime.control','context.recovery.request','context.recovery.status','configuration.inspect','configuration.apply','bundle.save','bundle.export','bundle.preview','bundle.switch','bundle.fork'}:
                    with measure(self, 'input.configuration', session_id=sid) if action in {'conversation.send', 'conversation.retry'} else nullcontext():
                        if action == 'worker.spawn':
                            await self.refresh_configuration(sid, hydrate=True)
                        elif recovery_operation != 'context.recovery.status' or preparing_status:
                            # A passive status read never retires a stale worker. A
                            # saved refresh failure still refuses it below.
                            await self.refresh_configuration(sid)
                    current=self._session(sid, hydrate=False)
                    if current.get('configurationPending') and current.get('configurationRefresh',{}).get('phase')=='error':
                        raise AppError(current['configurationRefresh']['error'],409)
        receipt_client = (self.clients.record().get('questionAttachmentClientId', client_id)
                          if action.startswith('question.attachment.') else client_id)
        fingerprint = command_fingerprint(action, args, origin, receipt_client, caller_session_id=caller_session_id)
        prepared_workspace = None
        prepared_identity = None
        prepared_draft_id = None
        from .managed_chats import is_managed, allocate, creation_identity
        managed_creation = action == 'session.create' and is_managed(args)
        if action == 'session.create' and args.get('includeLocalAgent') and not (args.get('externalAgentId') or args.get('externalAgentIds')) and not (
                command_id and self.db.execute('SELECT 1 FROM commands WHERE id=?', (command_id,)).fetchone()):
            raise AppError('Choose at least one external agent to start a mixed conversation.')
        if action == 'session.create' and (args.get('externalAgentId') or args.get('externalAgentIds')) and not (
                command_id and self.db.execute('SELECT 1 FROM commands WHERE id=?', (command_id,)).fetchone()):
            # External and mixed chats use an explicitly chosen existing workspace. Check
            # before native creation can allocate a managed or new directory.
            workspace = args.get('workspace', '').strip()
            if managed_creation or not workspace or not Path(workspace).expanduser().is_dir():
                raise AppError('Choose an existing workspace folder for this external chat.')
        if action == 'session.create' and not managed_creation and not (command_id and self.db.execute('SELECT 1 FROM commands WHERE id=?', (command_id,)).fetchone()):
            try:
                target_path = self._session_destination(args)
            except (ValueError, OSError):
                raise AppError('Choose a valid workspace folder.', 409) from None
            self._require_workspace_scaffold(target_path)
        if managed_creation and args.get('workspace', '').strip():
            raise AppError('A chat without a workspace cannot also choose a workspace folder.')
        if action == 'session.create' and (managed_creation or args.get('workspace', '').strip()):
            from .new_chat import selection
            from .session_creation import prepare
            from .workspace_selection import _create_workspace_folder, _existing_workspace_folder
            async with self.lock:
                if expected_revision is not None and getattr(self, '_progress_dirty', False):
                    self._commit_pending_progress()
                previous = self.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (command_id,)).fetchone() if command_id else None
                if previous:
                    if previous[0] != fingerprint:
                        raise AppError('This command ID was already used with different contents.', 409)
                    if include_state and getattr(self, '_progress_dirty', False):
                        self._commit_pending_progress()
                    return {**json.loads(previous[1]), **({'state': self.browser_state()} if include_state else {}), 'duplicate': True}
                if admission_check is not None:
                    admission_check()
                if expected_revision is not None and expected_revision != self.state['revision']:
                    raise AppError('The app changed. Refresh its state and retry.', 409)
                try:
                    selection(args.get('selection', {}))
                    if managed_creation:
                        prepared_identity = creation_identity(self.data_dir, args, command_id)
                    prepare(self, args, origin, caller_session_id, prepared_identity=prepared_identity, reserved_token=_exec_reservation_token)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                if args.get('select', True):
                    self.canvas_views.guard_transition(action, args)
                    if client_id is not None and (args.get('fromDraft') or self.state.get('selectedSessionId') is None):
                        prepared_draft_id = self.clients.attachment_draft_id()
                        if args.get('expectedDraftId', prepared_draft_id) != prepared_draft_id:
                            raise AppError('The original new-chat draft changed. Nothing was sent.', 409)
                if _exec_reservation_token is not None and _reserved_ids is not None:
                    for candidate in dict.fromkeys((args.get('id') or prepared_identity, args.get('executionSessionId'))):
                        if isinstance(candidate, str) and candidate:
                            self._reserved_session_ids[candidate] = _exec_reservation_token
                            _reserved_ids.append(candidate)
            # Opening/editing a draft never creates directories. First submit
            # creates only its explicit path, away from the event loop and lock.
            if managed_creation:
                try:
                    prepared_workspace = await asyncio.to_thread(allocate, self.data_dir, prepared_identity, command_id or prepared_identity)
                except (ValueError, OSError) as exc:
                    raise AppError(str(exc), 409) from None
            elif args.get('scheduledRun'):
                prepared_workspace = str(await self.worktrees.finish_thread(_existing_workspace_folder, args['workspace']))
            else:
                prepared_workspace = str(await self.worktrees.finish_thread(_create_workspace_folder, args['workspace']))
        prepared_health = None
        if action == 'session.inspect':
            from .session_health import inspect_session, causal_timeline
            async with self.lock:
                snapshot = copy.deepcopy(self._session(args['id'], hydrate=False))
                captured_at = time.time()
            prepared_health = await asyncio.to_thread(inspect_session, self.data_dir, snapshot)
            bridge_events = await asyncio.to_thread(self.diagnostics.bridge_events, snapshot)
            prepared_health['timeline'] = causal_timeline({
                **snapshot, 'runtimeEvents': [*snapshot.get('runtimeEvents', []), *bridge_events]})
            prepared_health['capturedAt'] = captured_at
            prepared_health['host'] = {**getattr(self.update_manager, 'running_identity', {}), 'hostInstanceId': self.instance_id}
        if action == 'session.plans':
            if args.get('includeItems') and len(args['ids']) != 1:
                raise AppError('Inspect one chat at a time for plan details.')
            sources = self._session_read_sources(args['ids'],
                ('id', 'nativeIdentity', 'runtimeSessionId', 'workspace', 'nativeProject'))
            rows = []
            for source in sources:
                rows.append(await asyncio.to_thread(self.event_log_view.read_plan, source,
                    include_items=args.get('includeItems', False)))
            # The result is this read's complete receipt. It does not publish
            # app state, and cannot require a later unrelated stream revision.
            return {'accepted': True, 'result': {'items': rows}, 'effects': [],
                    '_stateIndependent': True}
        prepared_export = None
        prepared_share = None
        prepared_branding = None
        if action == 'instanceBranding.update':
            try:
                prepared_branding = await asyncio.to_thread(self.instance_branding.prepare, args['patch'])
            except ValueError as exc:
                raise AppError(str(exc)) from None
        if action == 'session.sharePreview':
            from .conversation_export import messages, snapshot
            async with self.lock:
                self.conversation_library.guard(action, args, origin, caller_session_id)
                previous = self.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (command_id,)).fetchone() if command_id else None
                if previous:
                    if previous[0] != fingerprint:
                        raise AppError('This command ID was already used with different contents.', 409)
                    return {**json.loads(previous[1]), **({'state': self.browser_state()} if include_state else {}), 'duplicate': True}
                source = copy.deepcopy(self._session(args['sessionId']))
                artifacts = copy.deepcopy(self.state.get('canvasArtifacts', []))
            try:
                chat_references = await self.outputs.chat_references.export_references(source['id'])
                rows = await asyncio.to_thread(messages, self.data_dir, source)
                prepared_share = (source, snapshot(self.data_dir, source, artifacts,
                    resolver=self.peer_attribution.resolve, message_rows=rows,
                    chat_references=chat_references)[0])
            except (ValueError, OSError) as exc:
                raise AppError(str(exc), 409) from exc
        if action == 'session.export' and args.get('format', 'json') != 'markdown' and any(key in args for key in ('scope', 'fromMessageId', 'throughMessageId', 'minimal', 'includeExecution', 'includeConversationId', 'includeTimestamps', 'includeReferenceIds')):
            raise AppError('Choose Markdown to export a message range.')
        if action == 'session.export' and args.get('format') == 'markdown':
            from .conversation_export import messages, snapshot
            async with self.lock:
                # Retried receipts refer to the original bytes even if their
                # source is now missing. Do not read native history again.
                previous = self.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (command_id,)).fetchone() if command_id else None
                if previous:
                    if previous[0] != fingerprint:
                        raise AppError('This command ID was already used with different contents.', 409)
                    if include_state and getattr(self, '_progress_dirty', False):
                        self._commit_pending_progress()
                    return {**json.loads(previous[1]), **({'state': self.browser_state()} if include_state else {}), 'duplicate': True}
                source = copy.deepcopy(self._session(args['id']))
                artifacts = copy.deepcopy(self.state.get('canvasArtifacts', []))
            # Native storage may be slow. Freeze the host-owned portion first,
            # then let navigation and runtime events continue during the read.
            try:
                chat_references = await self.outputs.chat_references.export_references(source['id'])
                rows = await asyncio.to_thread(messages, self.data_dir, source)
                prepared_export = (source, snapshot(self.data_dir, source, artifacts, args,
                    resolver=self.peer_attribution.resolve, message_rows=rows,
                    chat_references=chat_references))
            except (ValueError, OSError) as exc:
                raise AppError(str(exc), 409) from exc
        retained_file = None
        if action == 'canvas.openFile' and args.get('referenceRequestId'):
            from .result_artifacts import load as load_retained_file
            async with self.lock:
                previous = self.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (command_id,)).fetchone() if command_id else None
                if previous:
                    if previous[0] != fingerprint:
                        raise AppError('This command ID was already used with different contents.', 409)
                    return {**json.loads(previous[1]), **({'state': self.browser_state()} if include_state else {}), 'duplicate': True}
                response = self.collaboration.receipt(args['referenceRequestId']).get('response') or {}
                has_retained_version = 'artifacts' in response or args.get('referenceResponseRevision') is not None
            if has_retained_version:
                retained_file = await load_retained_file(self.collaboration, args['sessionId'], args['referenceRequestId'],
                    args['path'] + '@sha256:' + args.get('expectedSha256', ''), args.get('referenceResponseRevision'))
        gif_proof = gif_record = None
        if action == 'canvas.openGif':
            media = self.outputs.media
            try:
                # Canonical identity work owns its own lock and worker. Never
                # call identity/guarded inside the action mutation lock.
                proof = await media.identity(args['sessionId'], args['messageId'], scoped=True)
                async with self.lock:
                    gif_record = copy.deepcopy(media.guard(args, proof=proof))
                    if gif_record.get('media', {}).get('mimeType') != 'image/gif':
                        raise ValueError('Open in Canvas is available only for retained GIFs.')
                    self.canvas_views.guard_transition(action, args)
                # Validate the same existing retained body before any library
                # mutation, including when the source file has disappeared.
                # bytes() uses the existing bounded workers/cache/hash guards;
                # none of these bytes enter Canvas state or action receipts.
                await media.bytes(args)
                gif_proof = await media.identity(args['sessionId'], args['messageId'], scoped=True)
                if gif_proof != proof:
                    raise ValueError('The saved assistant identity changed while opening Canvas.')
            except (ValueError, OSError) as exc:
                raise AppError(str(exc), 409) from None
        chat_reference_proof = None
        if action == 'session.select' and 'chatReference' in args:
            try:
                chat_reference_proof = await self.outputs.chat_references.preflight(args, origin)
            except (ValueError, OSError) as exc:
                raise AppError(str(exc), 409) from None
        copy_references = []
        if action == 'message.copy':
            try:
                copy_references = await self.outputs.chat_references.export_references(
                    args['sessionId'], args['messageId'])
            except (ValueError, OSError) as exc:
                raise AppError(str(exc), 409) from None
        pending = []
        async with self.shell.action_lock(self.lock, action, args, command_id), AsyncExitStack() as recovery_boundary:
            self.conversation_library.guard(action, args, origin, caller_session_id)
            if action.startswith('question.attachment.'):
                self.questions.attachment_scope(args, origin)
            if action == 'session.select' and 'peerPreview' in args:
                self.peer_preview.select(args, origin)
                self.canvas_views.guard_transition(action, args)
                if resolved_target is not None:
                    self._admit_session(resolved_target)
            if chat_reference_proof is not None:
                try:
                    self.outputs.chat_references.guard(args, origin, chat_reference_proof)
                except (ValueError, KeyError) as exc:
                    raise AppError(str(exc), 409) from None
                # Call the same sidebar guard even for a same-ID click/replay.
                # Its own same-scope preservation rules remain authoritative.
                self.canvas_views.guard_transition(action, args)
                if resolved_target is not None:
                    self._admit_session(resolved_target)
            if action == 'canvas.openGif':
                try:
                    current = self.outputs.media.guard(args, proof=gif_proof)
                    if current != gif_record:
                        raise ValueError('The retained GIF changed while opening Canvas.')
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                # Re-check dirty state after every await, even before a replay
                # receipt. No remember/save/select has happened yet.
                self.canvas_views.guard_transition(action, args)
            if action in {'canvas.versions.revise', 'canvas.versions.restore'}:
                row = next((r for r in self.state.get('canvasArtifacts', [])
                            if r['id'] == args['id']), {})
                if row.get('kind') == 'gif':
                    raise AppError('Retained GIF references are immutable. Open the original GIF instead.', 409)
            if transfer_sid:
                try:
                    current_sid = args.get('sessionId') or (args.get('id') if action.startswith('session.') else None) or self.state.get('selectedSessionId')
                    if current_sid != transfer_sid:
                        raise ValueError('The selected chat changed. Retry in the intended chat.')
                    if self.portability.write_context(transfer_sid) != transfer_context:
                        raise ValueError('The task moved while this request was waiting; inspect and retry.')
                except ValueError as exc:
                    raise AppError(str(exc), 409) from exc
            # Flush and compare under the same lock: a queued runtime event
            # must not mutate progress between a read barrier and CAS admission.
            if expected_revision is not None and getattr(self, '_progress_dirty', False):
                self._commit_pending_progress()
            if command_id:
                previous = self.db.execute("SELECT fingerprint,receipt FROM commands WHERE id=?", (command_id,)).fetchone()
                if previous:
                    if previous[0] != fingerprint:
                        raise AppError("This command ID was already used with different contents.", 409)
                    if include_state and getattr(self, '_progress_dirty', False):
                        self._commit_pending_progress()
                    saved_receipt = json.loads(previous[1])
                    if action in {'question.answer', 'question.dismiss'}:
                        saved_receipt['result'] = self.questions.read('question.read', args)
                    return {**saved_receipt, **({'state': self.browser_state()} if include_state else {}), "duplicate": True}
            # A shielded task may have waited on history, configuration, creation
            # or this lock after HTTP revocation. Recheck before new acceptance;
            # existing receipt replay above and already accepted work stay intact.
            if admission_check is not None:
                admission_check()
            self.configuration_authority.check(configuration_authority)
            guard_history_action(self, action, args, origin, caller_session_id)
            if checked_session:
                if implicit_session and self.state.get('selectedSessionId') != checked_session:
                    raise AppError('The selected chat changed. Retry in the intended chat.', 409)
                checked = self._session(checked_session, hydrate=False)
                if action not in {'conversation.delivery', 'session.takeover', 'session.fork', 'session.recover', 'session.inspect', 'message.edit', 'bundle.export'} and checked.get('ownership', {}).get('status') in {'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'}:
                    raise AppError('This session is read-only here. Choose Continue here to request ownership.', 409, code='session_busy')
                if checked.get('nativeProject') and action != 'session.inspect':
                    reason = checked.get('historyReadOnlyReason') or checked.get('historyError')
                    if reason:
                        raise AppError(reason, 409)
                    if not checked.get('workspace') or not Path(checked['workspace']).is_dir():
                        raise AppError('Restore this project folder before continuing its chat.', 409)
            if expected_revision is not None and expected_revision != self.state["revision"]:
                raise AppError("The app changed. Refresh its state and retry.", 409)
            from .participant_capabilities import (
                capabilities_for,
                is_external_guarded_action,
                unsupported_action_error,
            )
            if is_external_guarded_action(action):
                external_target = checked_session or args.get('sessionId') or (args.get('id') if action.startswith('session.') else None) or self.state.get('selectedSessionId')
                if external_target:
                    guarded_row = self._session(external_target, hydrate=False)
                    target_caps = capabilities_for(guarded_row)
                    if not target_caps.native_runtime:
                        self.external_conversations.guard(self._session(external_target), action, args)
                    else:
                        reason = unsupported_action_error(guarded_row, action, args, capabilities=target_caps)
                        if reason is not None:
                            raise AppError(reason, 409)
            if recovery_operation == 'context.recovery.request':
                # Fail closed now. A queued request could otherwise become
                # eligible after the active work ends. No receipt is retained,
                # so the command identity stays unused.
                if not self.management:
                    raise AppError('Management service is unavailable.')
                if not self.management.configuration_idle(self._session(args['sessionId'], hydrate=False)):
                    raise AppError('Finish active work before requesting context recovery. Nothing was armed.', 409)
            from .update_drain import held as update_held, new_work as update_new_work
            wait_admission(self, action, args, origin, caller_session_id, command_id)
            update_message = action == 'conversation.send' and update_held(self) and not args.get('expectedGenerationId')
            if work_paused(self.state) and not update_message and update_new_work(action, args):
                raise AppError("An ecosystem update is activating. Please retry in a moment.", 409)
            if update_held(self) and update_new_work(action, args) and action not in {'question.answer', 'conversation.send', 'worker.steer'}:
                raise AppError('The app is finishing existing work for an update. Start new work after it finishes.', 409)
            if action in {"question.answer","conversation.send","conversation.retry","worker.spawn","worker.steer","worker.message","call.start"}:
                current=next((s for s in self.state['sessions'] if s['id']==args.get('sessionId',self.state['selectedSessionId'])),{})
                if action != 'question.answer' and current and self.assignments.blocked(current):
                    raise AppError('This assignment is stopped.', 409, code='assignment_stopped')
                from .queued_delivery import steering_now
                input_without_new_settings = (action == 'conversation.send' and (
                    args.get('deliveryMode') == 'after_turn' or steering_now(current, args)))
                if (current.get('configurationBusy') or self.management and self.management.unresolved_configuration(current)) and action != 'question.answer' and not input_without_new_settings:
                    raise AppError(self._configuration_busy_message(current), 409)
                if action != 'question.answer' and current.get('fileAccessPending'):
                    # Existing work retains its mounted policy until it settles.
                    # Only the native owner may decide whether this input can
                    # guide active work; idle application still refuses below.
                    steering_existing = (
                        origin == 'ui' and action == 'conversation.send'
                        and (args.get('expectedGenerationId') is None or (
                            current.get('status') in {'working', 'starting', 'running'}
                            and (current.get('collaborationGeneration') or {}).get('id')
                            and not (current.get('collaborationGeneration') or {}).get('terminal')))
                    )
                    if not steering_existing:
                        from .chat_permissions import PENDING_DETAIL
                        raise AppError(PENDING_DETAIL, 409)
            if action == 'session.pin':
                work_effect_guard(self, action, args, origin, caller_session_id, final=True)
                from .pinned_chats import update
                return update(self, args, command_id, fingerprint, origin, include_state=include_state)
            if action in {'workspace.pin', 'workspace.pinOrder', 'navigation.pinOrder'}:
                from .workspace_navigation import update_pins
                return update_pins(self, action, args, command_id, fingerprint, origin, include_state=include_state)
            if (action in {'view.update', 'session.select'} or action in SETTINGS_NAVIGATION) and origin == 'agent' and caller_session_id:
                if action == 'session.select' and client_id is None:
                    raise AppError('Choose an explicit connected navigation client.', 409, code='ui_client_required')
                from .agent_canvas import target
                target(self, caller_session_id, client_id, required=True, connected_only=True)
            if action == 'view.update' and client_id is not None:
                if 'sessionId' in args and any(key.startswith('canvas') for key in args['patch']) and args['sessionId'] != self.state.get('selectedSessionId'):
                    raise AppError('The chat changed. Adjust Canvas in the intended chat.', 409)
                from .client_layout import accepts, update
                if accepts(args['patch']):
                    return update(self, args['patch'], command_id, fingerprint, include_state=include_state)
            if action == 'canvas.visibility':
                from .canvas_visibility import update
                return update(self, args, command_id, fingerprint, include_state=include_state)
            if action in {'canvas.views.status', 'canvas.views.observe'} and client_id is not None:
                from .client_observation import update
                return update(self, action, args, command_id, fingerprint, include_state=include_state)
            opens_selected_canvas = action in {'canvas.select', 'canvas.reopen', 'canvas.tabClose'} or (action == 'canvas.show' and not args.get('sessionId'))
            if action == 'canvas.select' and args.get('sessionId', self.state.get('selectedSessionId')) != self.state.get('selectedSessionId'):
                raise AppError('The chat changed. Open this saved artifact from its original chat.', 409)
            if action == 'canvas.select' and origin == 'agent' and caller_session_id and self.state.get('selectedSessionId') != caller_session_id:
                raise AppError('The client changed chats. Choose a client displaying the calling conversation.', 409)
            if opens_selected_canvas and self.state.get('selectedSessionId') is None:
                raise AppError('Start a chat before opening Canvas.', 409, code='canvas_requires_session')
            from .canvas_library import remember, fork_artifacts
            if action != "session.create" or args.get("select", True):
                self.canvas_views.guard_transition(action, args)
            if action == 'canvas.close':
                self.setup_proxy.end_for_canvas_close(self.state.get('canvas'))
            if action == 'canvas.close' and client_id is not None:
                views = self.canvas_views.record()
                views.pop('retained', None)
                views['closedPrimary'] = views.pop('primaryBinding', None)
            if action == 'session.select' and client_id is not None:
                from .client_navigation import accepts, select
                target = self.projections.sessions(self.state).by_id.get(args['id'])
                if target is not None and accepts(self, target):
                    return select(self, target, command_id, fingerprint, include_state=include_state,
                                  caller_session_id=caller_session_id)
            if action in {'canvas.copy', 'canvas.download'}:
                canvas = self.state['canvas']
                if args['id'] == canvas.get('id') and canvas.get('kind') == 'gif':
                    raise AppError('Use Download original on the retained GIF.', 409)
            remember(self.state,self.db)
            previous_scope=(self.state.get('selectedSessionId'),self.state.get('selectedWorkspaceId'))
            previous_draft=self.state['view'].get('draft','')
            self.clients.remember_canvas()
            effects = []
            diagnostic_result = None
            if action in SETTINGS_ACTIONS:
                from .settings_actions import command as settings_command
                diagnostic_result = settings_command(self, action, args, pending, command_id)
            elif action in INSTANCE_BRANDING_ACTIONS:
                try:
                    diagnostic_result = self.instance_branding.update(
                        prepared_branding, reset=action == 'instanceBranding.reset')
                except ValueError as exc:
                    raise AppError(str(exc)) from None
                except OSError:
                    raise AppError('Could not confirm this server’s app name and icon were saved. Check the server’s configuration before retrying.', 409) from None
                self.state['instanceBranding'] = diagnostic_result
            elif action in LIBRARY_ACTIONS:
                try:
                    diagnostic_result = self.conversation_library.perform(
                        action, args, prepared_share, origin=origin, caller=caller_session_id)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from exc
            elif action == 'diagnostics.export':
                page=self.state.get('diagnostics',{}).get('lastResult',{})
                if page.get('action')!='diagnostics.records':raise AppError('Inspect the records to export first.')
                lines=[json.dumps({'event':r['event'],'workspace':r['workspace'],'timestamp':r['data']['timestamp'],'data':r['data']}) for r in reversed(page.get('items',[]))]
                effects.append({'type':'download','filename':'amplifier-diagnostics.jsonl','mime':'application/x-ndjson','content':'\n'.join(lines)+'\n'})
            elif action=='diagnostics.test':
                if not any(row['id']==args['id'] for row in self.diagnostics.config['destinations']):
                    raise AppError('Save this destination before testing it.')
                if self.diagnostics.results.get(args['id'],{}).get('phase')=='working':
                    raise AppError('A connection test is already running for this destination.',409)
                self.diagnostics.results[args['id']]={'phase':'working','message':'Checking authentication and event ingestion…'}
                self.state['diagnostics']['results']=copy.deepcopy(self.diagnostics.results)
                pending.append((self._diagnostics_test,(args['id'],self.diagnostics.policy_generation)))
            elif action.startswith('diagnostics.'):
                try:diagnostic_result=await self.diagnostics.command(action,args)
                except ValueError as exc:raise AppError(str(exc)) from None
            elif action == 'history.refresh':
                self.state['sharedHistory'].update(loading=True, error=None)
                pending.append((self.history.refresh, ()))
            elif action == 'session.history':
                session = self._session(args['id'])
                if session.get('nativeProject'):
                    pending.append((self.history_page, (session['id'], args.get('before'), args.get('limit', 100))))
            elif action.startswith('workspace.starters.'):
                from .workspace_starters import configured_catalog
                try:
                    catalog = configured_catalog(self)
                    diagnostic_result = catalog.command(action, args, command_id)
                    self.state['workspaceStarters'] = catalog.listing()
                except (ValueError, OSError) as exc:
                    raise AppError(str(exc), 409) from None
            elif action == 'workspace.bundleDefault.inspect':
                from .bundle_selection import defaults
                workspace = next((row for row in self.state['workspaces'] if row['id'] == args['workspaceId']), None)
                if not workspace:
                    raise AppError('Choose a registered workspace.')
                diagnostic_result = defaults(self.data_dir, workspace['path'], self.state['settings'].get('appBundle'))
            elif action.startswith(('workspace.setup.', 'workspace.resources.')):
                from . import workspace_provisioning, workspace_resources
                workspace = next((w for w in self.state['workspaces'] if w['id'] == args['workspaceId']), None)
                if workspace is None:
                    raise AppError('This workspace is no longer registered.', 409)
                try:
                    if action.startswith('workspace.resources.'):
                        diagnostic_result = workspace_resources.command(self.data_dir, workspace['id'], action, args, command_id)
                        workspace['resources'] = workspace_resources.command(self.data_dir, workspace['id'], 'workspace.resources.list', {})
                    else:
                        identity = workspace.get('setupId')
                        if not identity:
                            raise ValueError('This workspace was not created with a starter.')
                        diagnostic_result = (workspace_provisioning.retry(self.data_dir, identity, args['expectedRevision'])
                                             if action == 'workspace.setup.retry' else workspace_provisioning.inspect(self.data_dir, identity))
                        workspace['setup'] = diagnostic_result
                        if action == 'workspace.setup.retry' and diagnostic_result['status'] == 'pending':
                            pending.append((self._provision_workspace, (identity,)))
                        if action == 'workspace.setup.reconcile':
                            # Admission is durable before yielding, but is not a
                            # completed inspection or a usable retry revision.
                            diagnostic_result = {**diagnostic_result, 'inspectionStatus': 'pending'}
                            pending.append((self._provision_workspace, (identity, True)))
                except (ValueError, OSError) as exc:
                    raise AppError(str(exc), 409) from None
            elif action.startswith("workspace."):
                from .workspace_selection import workspace_command
                if action == 'workspace.remove':
                    removed = next((w for w in self.state['workspaces'] if w['id'] == args['id']), None)
                    if removed and len(self.state['workspaces']) > 1:
                        self.history.hide_workspace(removed)
                from .workspace_placement import prepare as prepare_workspace, create as create_workspace
                was_existing = bool(args.get('path') and Path(args['path']).expanduser().is_dir())
                placement_args = dict(args)
                placement_result = None
                try:
                    if action == 'workspace.list':
                        from amplifier_workspace_metadata import listing
                        diagnostic_result = listing(self.state['workspaces'], args)
                    elif action == 'workspace.prepare':
                        diagnostic_result = prepare_workspace(self, args)
                    elif action == 'workspace.create' and args.get('planId'):
                        if args.get('path') or args.get('name'):
                            raise ValueError('Use the reviewed plan without changing its name or path.')
                        placement_result = create_workspace(self, args['planId'], command_id)
                        placement_args.update(path=placement_result['path'], name=placement_result['name'])
                        if any(w.get('path') == placement_result['path'] for w in self.state['workspaces']):
                            placement_args.pop('name', None)  # A retry cannot undo a later display rename.
                        workspace_command(self.state, 'workspace.add', placement_args)
                        if placement_result.get('starter'):
                            from .workspace_provisioning import initialize
                            setup = initialize(self.data_dir, placement_result)
                            workspace = next(w for w in self.state['workspaces'] if w['id'] == self.state['selectedWorkspaceId'])
                            workspace.update(setupId=setup['id'], setup=setup, resourceTracking=setup['starter']['trackResources'])
                            if workspace['resourceTracking']:
                                from .workspace_resources import command as resource_command
                                workspace['resources'] = resource_command(self.data_dir, workspace['id'], 'workspace.resources.list', {})
                            if setup['status'] == 'pending':
                                pending.append((self._provision_workspace, (setup['id'],)))
                    elif action == 'workspace.create' and not args.get('path'):
                        raise ValueError('Prepare a workspace name before creating it.')
                    else:
                        workspace_command(self.state, action, args)
                except (ValueError, OSError) as exc:
                    raise AppError(str(exc), 409) from None
                if action in {'workspace.add', 'workspace.create'}:
                    hidden = self.state.get('hiddenNativeWorkspaces', [])
                    from .session_files import project_slug
                    restored = {self.state['selectedWorkspaceId'], uuid.uuid5(uuid.NAMESPACE_URL, 'amplifier-project:' + project_slug(placement_args['path'])).hex}
                    hidden[:] = [identity for identity in hidden if identity not in restored]
                    if action == 'workspace.add' or was_existing:
                        pending.append((self.history.refresh, ()))
                    diagnostic_result = {'workspaceId': self.state['selectedWorkspaceId'], 'path': next(w['path'] for w in self.state['workspaces'] if w['id'] == self.state['selectedWorkspaceId']),
                                         'receiptId': (placement_result or {}).get('receiptId', command_id),
                                         'outcome': (placement_result or {}).get('outcome', 'attached')}
                    if placement_result and placement_result.get('starter'):
                        diagnostic_result['setupId'] = placement_result['planId']
                if action in {'workspace.select', 'workspace.add', 'workspace.create', 'workspace.remove'}:
                    from .session_navigation import is_top_level
                    workspace = next(w for w in self.state['workspaces'] if w['id'] == self.state['selectedWorkspaceId'])
                    matches = self.directory.select(
                        "session_kind='root' AND (workspace_id=? OR workspace=?)",
                        (workspace['id'], workspace.get('path')), limit=1,
                        order='(id=' + "'" + str(self.state.get('selectedSessionId', '')).replace("'", "''") + "') DESC,ordinal")
                    selected = self._admit_session(matches[0]) if matches else None
                    if args.get('fromDraft'):
                        # Attaching a location is a property of this client's
                        # unsent chat. Keep text, attachments, model and bundle.
                        from .new_chat import open_draft
                        open_draft(self, {'workspace': workspace['path']})
                        selected = None
                    else:
                        self.state['selectedSessionId'] = selected['id'] if selected else None
                    if action == 'workspace.create' and selected is None and not args.get('fromDraft'):
                        from .new_chat import open_draft
                        open_draft(self, {'workspace': workspace['path']})
                    if selected and (selected.get('nativeProject') or
                            client_id is not None and self.clients.records.get(client_id, {}).get('kind') == 'web'):
                        pending.append((self.history.load, (selected['id'],)))
            elif action.startswith("canvas."):
                from .workspace_canvas import canvas_command
                if action == 'canvas.openFile':
                    from .canvas_files import open_file
                    diagnostic_result = open_file(self, args, origin, retained_file=retained_file)
                elif action == 'canvas.openGif':
                    from .canvas_library import open_gif
                    diagnostic_result = open_gif(self, args, gif_proof)
                elif action == 'canvas.openAttachment':
                    from .canvas_files import open_attachment
                    diagnostic_result = open_attachment(self, args, origin)
                elif action == 'canvas.reference':
                    from .canvas_reference import command
                    diagnostic_result = command(self, args)
                elif action.startswith('canvas.versions.'):
                    from .canvas_versions import command
                    diagnostic_result = command(self, action, args, origin)
                elif action.startswith('canvas.apps.'):
                    from .canvas_apps import command
                    diagnostic_result = command(self, action, args, origin)
                elif action.startswith('canvas.views.'):
                    diagnostic_result, view_effects = self.canvas_views.command(action, args, origin)
                    effects.extend(view_effects)
                elif action in {'canvas.select','canvas.reopen','canvas.tabClose'}:
                    from .canvas_library import command
                    if action == 'canvas.select':
                        diagnostic_result = self.canvas_views.select_presentation(args, origin)
                    elif action == 'canvas.reopen' and self.state.get('canvas', {}).get('_presentationDisposed'):
                        current = self.state['canvas']
                        self.canvas_views.select_presentation({'id': current['id'],
                            'version': current.get('selectedVersion') or current.get('revision', 1)}, origin)
                    if action != 'canvas.select' or args.get('presentation', 'canvas') == 'canvas':
                        command(self.state,self.db,action,args)
                    if action == 'canvas.tabClose':
                        self.canvas_views.reset_mount('primary', args['id'])
                        if self.state.get('canvas', {}).get('placeholder') and client_id is not None:
                            views = self.canvas_views.record()
                            views.pop('retained', None)
                            views.pop('primaryBinding', None)
                    if action=='canvas.select' and args.get('presentation', 'canvas') == 'canvas':
                        self.state['view']['settingsCanvas'] = False
                        self.state['view'].setdefault('canvasDraft',{}).update(library=False,open=False,browser=False,overview=False)
                elif action=='canvas.openExternal':
                    canvas=self.state['canvas']
                    if canvas.get('id')!=args['id'] or canvas.get('kind')!='browser':raise AppError('Select a browser artifact first.')
                    effects.append({'type':'browser.open','url':canvas['url']})
                elif action == 'canvas.copyPath':
                    from .canvas_paths import copy_path
                    diagnostic_result, path_effects = copy_path(self.state, args)
                    effects.extend(path_effects)
                elif action in {'canvas.copy', 'canvas.download'}:
                    canvas = self.state['canvas']
                    if args['id'] != canvas.get('id'):
                        raise AppError('This canvas has been replaced.')
                    content = canvas.get('url') if canvas.get('kind')=='browser' else canvas.get('content', json.dumps(canvas.get('surface', {}), indent=2))
                    from .canvas_downloads import filename
                    if action == "canvas.copy" and canvas.get("kind") == "pdf":
                        raise AppError("Select text in the PDF to copy it, or download the original file.")
                    download_name = filename(canvas)
                    version_query = '?version=' + str(canvas.get('selectedVersion') or canvas.get('app', {}).get('revision', canvas.get('revision', 1)))
                    if action=='canvas.copy' and canvas.get('contentResource'):
                        effects.append({'type':'clipboard.url','url':'/api/canvas/'+canvas['id']+'/source'+version_query,'canvasId':canvas['id']})
                    elif action=='canvas.download' and (canvas.get('kind') in {'babylon', 'image'} or canvas.get('contentResource')):
                        effects.append({'type':'download.url','url':'/api/canvas/'+canvas['id']+'/download'+version_query,'filename':download_name})
                    else:
                        effects.append({'type':'clipboard.write' if action == 'canvas.copy' else 'download',
                        'content':content,'filename':download_name,'mime':'text/plain','canvasId':args['id']})
                elif action=='canvas.show':
                    sid=args.get('sessionId',self.state.get('selectedSessionId'))
                    destination = args.get('presentation', 'canvas')
                    live_view = args.get('kind') in {'settings', 'context-inspector', 'side-chat'}
                    label = {'settings': 'Settings', 'side-chat': 'Side chat'}.get(args.get('kind'), 'Context inspector')
                    if args.get('kind') == 'side-chat' and sid:
                        from .side_chat import authorize as authorize_side_chat
                        sid = authorize_side_chat(self, sid, origin, caller_session_id)['id']
                    if live_view and destination != 'canvas':
                        raise AppError(f'{label} opens in Canvas.', 409)
                    from .agent_canvas import scope
                    workspace_id=scope(self,sid)[1] if sid else self.state['selectedWorkspaceId']
                    scoped={**self.state,'selectedSessionId':sid,'selectedWorkspaceId':workspace_id}
                    if live_view:
                        if any(key in args for key in ('content', 'path', 'url', 'surface')):
                            raise AppError(f'{label} is a live app view; do not supply content or credentials.')
                        if not sid:
                            raise AppError(f'Create or select a chat before opening {label} in Canvas.')
                        from .settings_navigation import open_canvas
                        open_canvas(scoped, self.db, kind=args['kind'])
                    else:
                        owner = self._session(sid) if sid else None
                        file_root = (owner.get('workingDirectory') or owner.get('workspace')) if owner else None
                        canvas_command(scoped,action,args,origin,file_root=file_root)
                    from .canvas_versions import assert_clean, reference, message_id, ordinary_preview
                    publication_message = message_id(scoped, sid)
                    if destination == 'inline':
                        from .canvas_views import INLINE_KINDS
                        if scoped['canvas']['kind'] not in INLINE_KINDS:
                            raise AppError('This artifact opens in Canvas.', 409)
                        if (not publication_message or self.clients.record() is None
                                or sid != self.state.get('selectedSessionId')):
                            raise AppError('Inline presentation needs an originating turn in the attached chat.', 409)
                    assert_clean(self, scoped['canvas']['id'])
                    # Stage the publication before its presentation guard. A
                    # refusal must not add a version/publication or change tabs.
                    scoped['canvasArtifacts'] = [copy.deepcopy(row) if row['id'] == scoped['canvas']['id'] else row
                                                 for row in scoped.get('canvasArtifacts', [])]
                    if 'canvasTabs' in scoped:
                        scoped['canvasTabs'] = copy.deepcopy(scoped['canvasTabs'])
                    remember(scoped,self.db)
                    diagnostic_result = {'id': scoped['canvas']['id'], 'revision': scoped['canvas'].get('revision', 1), 'reference': reference(scoped['canvas'])}
                    if sid==self.state.get('selectedSessionId') and scoped['selectedWorkspaceId']==self.state['selectedWorkspaceId']:
                        current = self.state.get('canvas', {})
                        retain_preview = (destination == 'canvas' and current.get('id') == scoped['canvas']['id']
                                          and ordinary_preview(current) and not current.get('_presentationDisposed')
                                          and (current.get('open') or (self.clients.record() or {}).get('canvasViews', {}).get('retained')))
                        if not retain_preview:
                            self.canvas_views.choose(scoped['canvas'], diagnostic_result['revision'], destination,
                                                     message_id=publication_message, origin=origin)
                        if destination == 'canvas':
                            if not retain_preview:
                                self.state['canvas']=scoped['canvas']
                            elif current['id'] in scoped.get('canvasTabs', {}):
                                scoped['canvasTabs'][current['id']]['view'] = copy.deepcopy(current.get('view', {}))
                            if live_view:
                                self.state['view']['panel'] = None
                            self.state['view'].setdefault('canvasDraft',{}).update(library=False,open=False,browser=False,overview=False)
                    self.state['canvasArtifacts'] = scoped['canvasArtifacts']
                    if 'canvasTabs' in scoped:
                        self.state['canvasTabs'] = scoped['canvasTabs']
                    diagnostic_result['presentation'] = destination
                    from .canvas_feedback import saved
                    diagnostic_result.update(saved(self, scoped['canvas'], diagnostic_result['revision']))
                else:
                    canvas_command(self.state, action, args, origin)
            elif action == 'session.draft':
                if 'workspaceId' in args:
                    from .workspace_navigation import _path
                    workspace = next((row for row in self.state['workspaces'] if row['id'] == args['workspaceId']), None)
                    if (not workspace or workspace.get('available') is not True
                            or _path(workspace.get('path')) is None or args.get('workspace') != workspace['path']
                            or args.get('location', {}).get('kind', 'workspace') != 'workspace'
                            or not Path(workspace['path']).is_dir()):
                        raise AppError('This workspace folder is unavailable. Refresh workspaces before starting a chat.', 409)
                from .new_chat import open_draft
                open_draft(self, args)
                self.state['view']['workSurface'] = 'chat'
                if 'workspaceId' in args:
                    self.state['view']['navExpanded'] = False
            elif action == "session.create":
                if prepared_draft_id is not None and prepared_draft_id != self.clients.attachment_draft_id():
                    raise AppError('The original new-chat draft changed. Nothing was sent.', 409)
                if args.get('fromDraft') and not managed_creation and not args.get('workspace', '').strip():
                    raise AppError('Choose a workspace folder before starting this chat.')
                from .session_creation import prepare, apply
                try:
                    inherited = prepare(self, args, origin, caller_session_id, prepared_identity=prepared_identity, reserved_token=_exec_reservation_token)
                    session = self._new_session({**args, 'workspace': prepared_workspace} if prepared_workspace else args,
                                                new_root=True)
                    if args.get('id') or prepared_identity: session['id'] = args.get('id') or prepared_identity
                    # A folder whose path Windows cannot hold in the chat's saved files. Answer here, before
                    # anything is made: the session store could not even create its folder for this chat.
                    from .session_files import chat_files_identity, chat_folder_too_long
                    session_caps = capabilities_for(session)
                    too_long = (chat_folder_too_long(session.get('workspace'), chat_files_identity(session))
                                if session_caps.native_history_io else None)
                    if too_long:
                        raise ValueError(too_long + ' No chat was started.')
                    handoff_creation = self.handoffs.execution(
                        action, args, origin, command_id, caller_session_id, including_review=True)
                    handoff = handoff_creation if handoff_creation and handoff_creation.get('authority') else None
                    if handoff is not None and handoff.get('mode') == 'full':
                        # Input attribution applies to every direct handoff;
                        # standing-access inheritance belongs only to Full.
                        session['handoffOrigin'] = self.handoffs.lineage(handoff)
                    if handoff_creation is not None:
                        provenance = self.handoffs.provenance(handoff_creation)
                        if provenance is not None:
                            session['handoffProvenance'] = provenance
                    if origin == 'scheduler' and args.get('scheduledRun'):
                        source = self._session(args['scheduledRun']['sessionId'])
                        run = self.schedules.store.run(source['id'], args['scheduledRun']['runId'])
                        # prepare qualified this exact source/run/destination under
                        # the app lock. Persist its lineage before the first mount.
                        session['scheduledOrigin'] = {'sessionId': source['id'], 'scheduleId': run['scheduleId'], 'runId': run['id']}
                        if session.get('sessionKind', 'root') == 'root':
                            session['agentCreated'] = True
                        if self.assignments.current(source):
                            session['assignmentId'] = self.assignments.reserve_member(source, session['id'], command_id)
                            assignment = self.assignments.load(session['assignmentId'])
                            assignment['members'][session['id']]['status'] = 'bound'
                            self.assignments.save(assignment)
                    reused = (self._reusable_internal(session) if args.get('purpose') and not args.get('id')
                              and not args.get('executionSessionId')
                              and not prepared_identity and not args.get('inheritConfiguration') and not args.get('selection') else None)
                    if reused is None:
                        apply(self, session, inherited)
                        from .collaboration import CREATION
                        creation = CREATION.get()
                        if creation and creation[:2] == (caller_session_id, hashlib.sha256(
                                json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()):
                            apply(self, session, creation[3])
                            session["collaboration"] = copy.deepcopy(creation[4])
                            session['workingDirectory'] = creation[4]['workingDirectory']
                            # Commissioning shares the captured workspace, not a
                            # fresh managed allocation. Classify it before the
                            # initial request freezes participant descriptors.
                            if is_managed(creation[3]):
                                session['location'] = {'kind': 'managed'}
                        self.worktrees.require_available_path(session.get('workingDirectory') or session['workspace'])
                        from .new_chat import (
                            initial_model,
                            initial_model_for_selection,
                            normalize_inherited_selection,
                            resolve_new_chat_default,
                            validate_new_chat_default,
                        )
                        if (session_caps.bundle_config and not session.get('selection')
                                and session.get('sessionKind', 'root') == 'root'
                                and not args.get('inheritConfiguration') and not args.get('purpose')):
                            managed_chat = is_managed(session)
                            resolved_default = resolve_new_chat_default(
                                self.data_dir, session['workspace'], global_only=managed_chat)
                            if resolved_default.get('effective'):
                                clean_sel, conn_key = validate_new_chat_default(
                                    self.data_dir, session['workspace'], resolved_default['effective'],
                                    global_only=managed_chat,
                                    expected_connection_key=resolved_default.get('connectionKey'))
                                session['selection'] = clean_sel
                                if conn_key:
                                    session['modelConnectionKey'] = conn_key
                                initial = initial_model_for_selection(
                                    self.state, args, session['workspace'], session['bundle'], clean_sel,
                                    home=self.data_dir, global_only=managed_chat)
                            else:
                                initial = initial_model(self.state, args, session['workspace'], session['bundle'])
                                if initial:
                                    established = normalize_inherited_selection(initial)
                                    if established and established.get('model'):
                                        session['inheritedSelection'] = established
                        else:
                            initial = (initial_model(self.state, args, session['workspace'], session['bundle'])
                                       if session_caps.bundle_config else None)
                        if initial:
                            session['initialModel'] = initial
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                if reused is not None:
                    session = reused
                else:
                    if args.get('agentCreated') is True and session.get('sessionKind', 'root') == 'root':
                        session['agentCreated'] = True
                    from .attachments import compact_images_for_new_chat
                    from .conversation_participants import native_execution_id
                    if (session.get('sessionKind') == 'root' and session_caps.native_history_io
                            and origin in {'ui', 'user'} and not args.get('inheritConfiguration')
                            and not caller_session_id and compact_images_for_new_chat(
                                self.data_dir, session['workspace'],
                                native_execution_id(session, include_native_identity=False) or session['id'])):
                        session['composerImageReferences'] = True
                    if args.get('fromDraft') and command_id:
                        session['creationCommandId'] = command_id
                    from .naming import persist
                    persist(self.data_dir,session,shared_rename=True)
                    self.state["sessions"].insert(0, session)
                diagnostic_result = {"sessionId": session['id']}
                # Internal work is never an ordinary chat and never changes
                # the shared selection.
                if args.get('select', True) and not args.get('purpose'):
                    if self.state['view'].get('setupJourney') == 'welcome':
                        self.state['view']['setupJourney'] = 'done'
                    self._first_use_over()
                    from .workspace_selection import select_session_workspace
                    select_session_workspace(self.state, session)
                    self.state["selectedSessionId"] = session["id"]
                    self.state['view']['workSurface'] = 'chat'
                    self.state["view"]["draft"] = ""
                    if client_id is not None and (previous_scope[0] is None or args.get('fromDraft')):
                        drafts = self.clients.record().setdefault("drafts", {})
                        documents = self.clients.record().setdefault("draftDocuments", {})
                        self.clients.draft(session["id"], drafts.pop("", ""), documents.pop("", None))
                        attachments = self.clients.record().setdefault('attachments', {})
                        attachments[session['id']] = attachments.pop('', [])
                        self.clients.bind_attachment_draft(session['id'])
                    self.state['view'].pop('newSessionDraft', None)
            elif action == "session.select":
                bundled = client_id is not None and self.clients.records.get(client_id, {}).get('kind') == 'web'
                session = self._session(args["id"], hydrate=not bundled)
                from .workspace_selection import select_session_workspace
                select_session_workspace(self.state, session)
                previous = next((row for row in self.state['sessions'] if row['id'] == self.state.get('selectedSessionId')), None)
                if client_id is None and previous is not None and (self.state['view'].get('draft') or 'draft' in previous):
                    previous['draft'] = self.state['view'].get('draft', '')
                self.state["selectedSessionId"] = session["id"]
                self.state["view"]["workSurface"] = "chat"
                self.state["view"]["unreadVisit"] = session.get("manualUnread")
                self.state["view"]["draft"] = session.get('draft', '')
                session_caps = capabilities_for(session)
                if session_caps.native_history_io and (session.get('nativeProject') or bundled):
                    pending.append((self.history.refresh_session, (session['id'],)))
                if session_caps.bundle_config and getattr(self, 'management', None) is not None:
                    from .conversation_models import request_browse
                    pending.append((request_browse, (self.management, session)))
            elif action == "session.warm":
                session = self._session(args['id'], hydrate=False)
                if capabilities_for(session).native_runtime:
                    pending.append((self.warmup.schedule, (session['id'],)))
            elif action == 'runtime.retention.update':
                if not callable(getattr(self.runtime, 'configure_retention', None)):
                    raise AppError('This host does not support worker retention settings.')
                from .deployment import load_server_config, save_server_config
                config = load_server_config(self.data_dir)
                config['runtime'].update(args['patch'])
                # Validate and durably save before applying the running policy.
                from .runtime_retention import validate_retention
                policy = validate_retention(config['runtime'])
                policy['max_background_starts'] = self.runtime.retention.settings['max_background_starts']
                saved = save_server_config(self.data_dir, {**config, 'runtime': policy})
                self.runtime.configure_retention(policy)
                self.server_config = {**getattr(self, 'server_config', saved), 'runtime': policy}
                self.state['runtime']['retention'] = dict(policy)
            elif action in {'externalAgents.save', 'externalAgents.remove'}:
                from .external_agent_settings import mutate
                diagnostic_result = mutate(self, action, args, command_id)
            elif action == "session.naming.backfill":
                backfill = getattr(self, 'naming_backfill', None)
                if backfill is None:
                    from .naming_backfill import NamingBackfill
                    backfill = self.naming_backfill = NamingBackfill(self)
                try:
                    diagnostic_result, identities = backfill.start(args, command_id)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                if identities:
                    pending.append((backfill.run, (identities,)))
            elif action == "session.naming":
                from .naming import prepare_regeneration, set_automatic
                session = self._session(args['id'], hydrate=bool(args.get('regenerate')))
                if 'automatic' not in args and not args.get('regenerate'):
                    raise AppError('Choose automatic naming or regeneration.')
                if args.get('regenerate'):
                    if not self.runtime or not callable(getattr(self.runtime, 'control', None)):
                        raise AppError('The naming runtime is unavailable.', 503)
                    if session.get('naming', {}).get('status') == 'working':
                        raise AppError('A chat name is already being generated.', 409)
                    if session.get('configurationBusy'):
                        raise AppError('Finish changing the conversation configuration before regenerating its name.', 409)
                    if not session.get('messages'):
                        raise AppError('Send a message before generating a chat name.')
                if 'automatic' in args:
                    set_automatic(self.data_dir, session, args['automatic'])
                if args.get('regenerate'):
                    base = prepare_regeneration(self.data_dir, session)
                    session['naming'] = {'status': 'working'}
                    pending.append((self._regenerate_name, (copy.deepcopy(session), base)))
                diagnostic_result = {'automatic': session.get('autoName'), 'status': session.get('naming', {}).get('status', 'idle')}
            elif action == "session.rename":
                if not args["title"].strip():
                    raise AppError("Enter a title.")
                session = self._session(args['id'], hydrate=False)
                from .naming import rename as rename_session
                rename_session(self.data_dir, session, args['title'])
            elif action == 'session.takeover':
                session = self._session(args['id'])
                if not self.runtime:
                    raise AppError('The Amplifier runtime is unavailable.')
                if session.get('ownership', {}).get('status') in {'taking-over', 'yielding', 'yield-failed'}:
                    raise AppError('An ownership change is already in progress.', 409)
                snapshot = copy.deepcopy(session)
                session['ownership'] = {'status': 'taking-over'}
                snapshot['ownership'] = {'status': 'taking-over'}
                for field in ('error', 'failure', 'health'):
                    session.pop(field, None)
                    snapshot.pop(field, None)
                pending.append((self._takeover, (snapshot,)))
            elif action in MESSAGE_INTERACTIONS:
                if reveal_message:
                    session = self._session(args["sessionId"])
                    from .message_interactions import reconcile_native_reveal
                    reconcile_native_reveal(session, reveal_message)
                from .message_interactions import command
                try:
                    diagnostic_result = command(self, action, args, origin=origin)
                except AppError as exc:
                    # This synchronous reaction boundary rejects before changing
                    # annotations. Retain that exact evidence for a lost reply;
                    # absence of a receipt still never means rejection.
                    if action == 'message.reaction' and command_id and 400 <= exc.status < 500:
                        rejected = {'accepted': False, 'status': exc.status, 'error': str(exc),
                                    'effects': [], 'result': {'sessionId': args['sessionId'],
                                    'messageId': args['messageId'], 'reactionActor': 'assistant' if origin == 'agent' else 'user',
                                    'sent': False}}
                        self.db.execute('INSERT INTO commands VALUES (?,?,?)',
                                        (command_id, fingerprint, json.dumps(rejected)))
                        self.db.commit()
                    raise
            elif action == 'message.copy':
                source = self._session(args['sessionId'])
                message = next((m for m in source['messages'] if m['id']==args['messageId']), None)
                if not message:
                    raise AppError('This message is no longer available.',404)
                identity = str(uuid.uuid4())
                self.state['view']['messageCopy'] = {**args,'requestId':identity,'status':'pending'}
                from .conversation_export import chat_reference_lines
                fallback = '\n\n'.join(chat_reference_lines(copy_references, message))
                effects.append({'type':'message.copy',**args,'requestId':identity,
                                **({'chatReferenceText':fallback} if fallback else {})})
            elif action == 'message.copyResult':
                result = self.state['view'].get('messageCopy',{})
                if result.get('requestId') == args['requestId']:
                    result.update(status=args['status'],message=args.get('message',''))
            elif action == 'message.edit':
                try:
                    source = self._session(args['sessionId'], hydrate=args.get('mode', 'fork') == 'current')
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                except OSError:
                    raise AppError('The saved conversation data could not be read. Its files were preserved.', 409) from None
                original = next((m for m in source['messages'] if m['id']==args['messageId'] and m['role']=='user'),None)
                if (not original or original.get('inputOrigin') in {'agent', 'peer', 'scheduler'}
                        or original.get('via') in {'peer', 'schedule'}
                        or self.peer_attribution.resolve(source, [original])[0].get('attribution')):
                    raise AppError('Choose one of your own messages to edit.')
                if (original.get('replyTo') or {}).get('version') == 2:
                    raise AppError('This message contains immutable quotes. Send a reply with your correction; its saved quotations were kept.', 409)
                text = args['text'].strip()
                if not text:
                    raise AppError('Enter a message before regenerating.')
                if source.get('configurationBusy') or source.get('fileAccessPending'):
                    raise AppError('Wait for configuration changes to finish.',409)
                if not self.runtime:
                    raise AppError('The Amplifier runtime is unavailable.')
                if new_work_paused(self.state):
                    raise AppError('An update is in progress. Edit this message after the update.',409)
                if args.get('mode', 'fork') == 'current':
                    if source['status'] in {'working','running','starting','stopping','busy'} or any(
                            row.get('status') in {'working','running','starting','stopping','queued','pending'} or row.get('persistent') and row.get('status')=='idle'
                            for row in source.get('workers', [])) or any(row.get('status', 'pending')=='pending' for row in source.get('approvals', [])):
                        raise AppError('Finish active work and pending interactions before editing history.',409)
                    if source.get('ownership', {}).get('status') in {'blocked','yielding','yielded','yield-failed','taking-over'}:
                        raise AppError('Choose Continue here before editing this conversation.',409,code='session_busy')
                    session = source
                    session['historyManaged'] = False
                    session['configurationBusy'] = True
                    session['historyEdit'] = {'operationId':command_id or str(uuid.uuid4()),'messageId':original['id'],
                        'text':text,'via':'text' if original.get('via')=='text' else 'chat','inputOrigin':origin,
                        'attachments':copy.deepcopy(original.get('attachments',[])), 'replyTo':copy.deepcopy(original.get('replyTo')), 'phase':'working'}
                    from .history_revision import edit_source
                    pending.append((self._edit_current,({
                        **edit_source(session), 'historyEdit': copy.deepcopy(session['historyEdit'])},)))
                else:
                    session = self._new_session({'title':source['title']+' · edited','workspace':source['workspace'],'bundle':source['bundle']})
                    from .session_store import fork_session
                    # Legacy UI-only sources keep their existing ID membership;
                    # canonical sources require exact pre-alignment provenance.
                    media_origins = {} if source.get('nativeProject') else None
                    try:
                        session.update(fork_session(self.data_dir,source,session['id'],before_message_id=original['id'],
                                                    media_origins=media_origins))
                    except ValueError as exc:
                        raise AppError(str(exc),409) from exc
                    session['editOrigin'] = {'sessionId':source['id'],'messageId':original['id']}
                    input_id = command_id or str(uuid.uuid4())
                    self._message(session,'user',text,'text' if original.get('via')=='text' else 'chat',inputId=input_id,inputOrigin=origin,attachments=copy.deepcopy(original.get('attachments',[])),**({'replyTo':copy.deepcopy(original['replyTo'])} if original.get('replyTo') else {}),delivery={'status':'sending'})
                    self._activity(session,'queued','Generating from your edited message.',reset=True)
                    session['status']='working'
                    ensure_turn(session,input_id,text)
                    from .naming import persist
                    persist(self.data_dir,session,shared_rename=True)
                    self.state['sessions'].insert(0,session)
                    self.state['selectedSessionId']=session['id']
                    self.state['view']['messageEdit']=None
                    from .workspace_selection import select_session_workspace
                    select_session_workspace(self.state,session)
                    from .cold_display import cold_snapshot
                    pending.append((self._send,(cold_snapshot(session),text,input_id)))
            elif action == 'session.inspect':
                diagnostic_result = prepared_health
                from .session_health import inspection_stamp
                target_session = self._session(args['id'], hydrate=False)
                if inspection_stamp(target_session) == inspection_stamp(snapshot):
                    target_session['health'] = diagnostic_result
                else:
                    # A lifecycle/failure can change while the bounded disk
                    # inspection runs. Never cache that older view as current.
                    diagnostic_result = {**diagnostic_result, 'stale': True}
            elif action in {"session.fork", "session.recover"}:
                source = self._session(args["id"])
                if source.get("configurationBusy") or source.get('fileAccessPending'):
                    raise AppError("Wait for configuration changes to finish before forking.",409)
                session = self._new_session({"title": source["title"] + (" · recovery" if action == "session.recover" else " · fork"), "workspace": source["workspace"], "bundle": source["bundle"]})
                # loop-live checkpoints before publishing idle. Fork that full
                # context (including tool receipts), never reconstruct a running
                # session from the visible assistant bubbles alone.
                from .session_store import fork_session
                media_origins = {} if source.get('nativeProject') else None
                try:
                    session.update(fork_session(self.data_dir,source,session["id"],turn=args.get("turn"),after_message_id=args.get('afterMessageId'),
                                                recovery=action == "session.recover", media_origins=media_origins))
                except ValueError as exc:
                    raise AppError(str(exc),409) from exc
                from .naming import persist
                persist(self.data_dir,session,shared_rename=True)
                self.state["sessions"].insert(0, session)
                self.state["selectedSessionId"] = session["id"]
                self.state['view']['messageEdit']=None
                if action == 'session.recover':
                    from .session_health import context_recovery_metadata
                    source_failure = source.get('failure') if isinstance(source.get('failure'), dict) else {}
                    source_recovery = context_recovery_metadata(
                        source_failure.get('category'),
                        code=source_failure.get('code'),
                        session_id=session['id'],
                        idle=True,
                    )
                    diagnostic_result = {'sessionId': session['id'], 'sourceSessionId': source['id'], 'workReplayed': False, 'status': 'idle',
                                         **({'contextRecovery': source_recovery} if source_recovery else {}),
                                         **({'configurationFallback': session['configurationFallback']} if session.get('configurationFallback') else {})}
                from .workspace_selection import select_session_workspace
                select_session_workspace(self.state,session)
            elif action == 'session.export' and args.get('format') == 'markdown':
                from .resource_files import put
                source, (content, summary) = prepared_export
                reference = put(self.db, content)
                from datetime import datetime, timezone
                import re
                identity = hashlib.sha256(json.dumps([source['id'], reference, summary], sort_keys=True).encode()).hexdigest()
                captured = datetime.now(timezone.utc).isoformat()
                title = re.sub(r'[^A-Za-z0-9_-]+', '-', source.get('title') or 'conversation').strip('-')[:64] or 'conversation'
                filename = title + '-' + captured[:10] + '-' + identity[:8] + '.md'
                diagnostic_result = {'snapshotId': identity, 'sessionId': source['id'], 'filename': filename,
                    'mimeType': 'text/markdown', 'content': reference, 'summary': summary, 'capturedAt': captured,
                    'statePath': '/conversationExports/' + identity + '/content',
                    'url': '/api/conversation/exports/' + identity}
                exports = self.state.setdefault('conversationExports', {})
                diagnostic_result = copy.deepcopy(exports.setdefault(identity, diagnostic_result))
                destination = args.get('destination', 'download')
                if destination != 'none':
                    request_id = str(uuid.uuid4())
                    self.state['view']['conversationExport'] = {'sessionId': source['id'], 'requestId': request_id, 'status': 'pending'}
                    effects.append({'type': 'conversation.export', 'requestId': request_id,
                                    'destination': destination, 'url': diagnostic_result['url']})
            elif action == 'session.exportDeliver':
                snapshot = self.state.get('conversationExports', {}).get(args['snapshotId'])
                if not snapshot or snapshot['sessionId'] != args['id']:
                    raise AppError('This reviewed export is unavailable for the selected conversation.', 404)
                diagnostic_result = copy.deepcopy(snapshot)
                request_id = str(uuid.uuid4())
                self.state['view']['conversationExport'] = {'sessionId': args['id'], 'requestId': request_id, 'status': 'pending'}
                effects.append({'type': 'conversation.export', 'requestId': request_id,
                                'destination': args['destination'], 'url': snapshot['url']})
            elif action == 'session.exportResult':
                result = self.state['view'].get('conversationExport', {})
                if result.get('requestId') == args['requestId']:
                    result.update(status=args['status'], message=args.get('message', ''))
            elif action in {"state.export", "session.export", "theme.export"}:
                if action == 'session.export' and args.get('destination', 'download') != 'download':
                    raise AppError('Choose Markdown to copy a conversation or create a readable snapshot.')
                if action == 'theme.export':
                    from .theme_library import export
                    diagnostic_result = export(self, args['id'])
                    content = {'base64': diagnostic_result['base64']}
                    mime = 'application/zip'
                    filename = diagnostic_result['filename']
                else:
                    if action == 'session.export':
                        from .work_diagnostics import export_session
                        source = self._session(args['id'], hydrate=False)
                        content = json.dumps(export_session(self, source), indent=2)
                    else:
                        content = json.dumps(self.state, indent=2)
                    mime, filename = 'application/json', 'amplifier-export.json'
                effects.append({"type": "download", "filename": filename, "mime": mime, "mimeType": mime, "content": content})
            elif action == "attachment.add":
                from .attachments import save,MAX_FILES
                target = args.get('sessionId', self.state.get('selectedSessionId'))
                target = self.clients.attachment_target(target, args.get('expectedDraftId'))
                session = self._session(target) if target is not None else None
                draft=self.clients.attachments(session)
                if len(draft)>=MAX_FILES:raise AppError('Attach up to 8 files per message.')
                draft.append(save(self.data_dir,args['name'],args['base64'],source=args.get('source')))
            elif action == "attachment.remove":
                target = args.get('sessionId', self.state.get('selectedSessionId'))
                session = self._session(target) if target is not None else None
                draft=self.clients.attachments(session)
                draft[:]=[row for row in draft if row['id']!=args['id']]
            elif action.startswith('question.'):
                diagnostic_result = self.questions.dispatch(action, args, origin, client_id, pending)
                if (
                    action == 'question.create'
                    and isinstance(diagnostic_result, dict)
                    and diagnostic_result.get('required') is True
                    and self.management is not None
                ):
                    q_session = self._session(diagnostic_result['sessionId'], hydrate=False)
                    if q_session.get('sessionKind', 'root') not in {'internal', 'worker'} and not q_session.get('parentSessionId'):
                        from .notifications import NotificationEvent
                        pending.append((
                            self._notify_event,
                            (NotificationEvent(
                                kind='needs_input',
                                event_id=f"question:{diagnostic_result['id']}",
                                session_id=q_session['id'],
                                title=q_session.get('title') or 'Amplifier',
                                urgent=True,
                            ),),
                        ))
            elif action == 'requestedReturn.cancel':
                cancelled_by = 'human' if origin in {'ui', 'user'} else 'agent'
                diagnostic_result = self.external_returns.cancel_by_host(
                    args['sessionId'],
                    args['id'],
                    expected_revision=args.get('expectedRevision'),
                    cancelled_by=cancelled_by,
                    publish=False,
                )
            elif action == 'conversation.configure':
                from .next_message_configuration import save
                diagnostic_result = save(self, args, configuration_authority)
            elif action.startswith('conversation.queue.'):
                from .message_queue import dispatch as queue_dispatch
                from .queued_delivery import materialize, deliver, drain
                if origin not in {'ui', 'user'}:
                    raise AppError('Only a user can manage submitted waiting messages.', 403)
                session = self._session(args['sessionId'], hydrate=False)
                if action == 'conversation.queue.sendNow':
                    from .queued_delivery import check_send_now
                    check_send_now(self, session)
                diagnostic_result = queue_dispatch(self, session, action, args)
                if action == 'conversation.queue.sendNow':
                    item, captured = diagnostic_result['item'], diagnostic_result['snapshot']
                    dispatch_session, previous = materialize(self, session, item, captured, manual=True)
                    diagnostic_result = {'inputId': item['id'], 'queuedMessages': copy.deepcopy(session['queuedMessages'])}
                    pending.append((deliver, (self, dispatch_session, item, captured, previous)))
                elif action == 'conversation.queue.resume':
                    pending.append((drain, (self, session['id'], True)))
            elif action == 'conversation.send' and (args.get('deliveryMode') == 'after_turn'
                    or queue_external_send(self, self._session(args.get('sessionId'), hydrate=False), args)):
                from .message_queue import enqueue
                from .queued_delivery import drain
                if origin not in {'ui', 'user'}:
                    raise AppError('Only a user can submit waiting messages.', 403)
                session = self._session(args.get('sessionId'), hydrate=False)
                input_id = command_id or str(uuid.uuid4())
                item = enqueue(self, session, args, input_id, origin)
                message = {'delivery': {'status': 'queued'}}
                stopped_generation = None
                handoff = None
                diagnostic_result = {'queuedMessages': copy.deepcopy(session['queuedMessages']), 'revision': session['queuedMessages']['revision']}
                pending.append((drain, (self, session['id'])))
            elif action == "conversation.send":
                session = self._session(args.get("sessionId"), hydrate=False)
                if ('expectedInterruptionRevision' in args
                        and args['expectedInterruptionRevision'] != session.get('interruptionRevision', 0)):
                    raise AppError('This message was prepared before Stop. Nothing was sent. Send a new message to continue.',
                                   409, code='input_stopped')
                # Receipt replay and fresh admission have already been checked
                # under this same action lock, after all pre-admission waits.
                # Missing browser rows are not authority to retarget fresh input.
                send_caps = capabilities_for(session)
                if 'expectedSource' in args:
                    source = {'workspace': session.get('workspace'),
                              'nativeIdentity': session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id']}
                    if not send_caps.native_runtime or args['expectedSource'] != source:
                        raise AppError('The conversation source changed. Nothing was sent. The original submission remains saved.',
                                       409, code='source_changed')
                from .queued_delivery import steering_now
                if ('expectedConfigurationRevision' in args and not steering_now(session, args)
                        and args['expectedConfigurationRevision'] != session.get('nextMessageRevision', 0)):
                    raise AppError('Next message settings changed. Review them before sending.', 409)
                allowance = args.get('recoveryAllowance')
                if allowance is not None:
                    if (args['sessionId'] != session['id'] or not send_caps.native_runtime or update_message
                            or session.get('pendingModelSelection') or session.get('pendingBundleSelection')):
                        raise AppError('A recovery allowance requires a fresh ordinary Send in the original chat with its current settings.', 409)
                from .conversation_steering import target as steering_target, recover_failed_generation
                # Whitespace can carry Markdown meaning; validate blank input
                # separately without changing the saved or delivered message.
                text = args["text"]
                from .message_interactions import resolve_quote, resolve_document, document_text
                quote = resolve_quote(session, args.get("replyId"))
                if args.get('document') is not None:
                    if quote:
                        raise AppError('Choose one quoted document, not a second reply context.')
                    document = resolve_document(session, args['document'])
                    quote = {'version': 2, 'segments': document['segments']}
                    text = document_text(document)
                requested=args.get('attachmentIds',[])
                available={row['id']:row for row in self.clients.attachments(session)}
                if any(identity not in available for identity in requested):raise AppError('An attachment is no longer in this draft. Refresh and retry.')
                attachments=[available[identity] for identity in requested]
                if not text.strip():
                    if not attachments:
                        raise AppError("Enter a message or attach a file.")
                    text = 'Please review the attached files.'
                adapter = self.adapter_for(session)
                adapter.check_send_ready(session, args)
                stopped_generation = (recover_failed_generation(self, session, recovery_boundary)
                    if adapter.capabilities.native_runtime and origin == 'ui' and not update_message and args.get('expectedGenerationId') is None else None)
                # Ordinary input is conversation-addressed. Only explicit
                # anchored callers consult the host's observed generation.
                target_generation = (steering_target(session, args.get('expectedGenerationId'))
                    if adapter.capabilities.native_runtime and args.get('expectedGenerationId') is not None else None)
                shared_room = adapter.shared
                input_id = command_id or str(uuid.uuid4())
                from .chat_navigation import recent_activity, prepare_human_post, promote_human_post
                # Origin is chosen by the host adapter, never role/via/action args.
                post_previous = prepare_human_post(session) if origin == 'ui' else None
                previous_activity = recent_activity(session)
                session['historyManaged'] = False
                session.setdefault('surfaceInputs', {})[input_id] = self.surface_context.bind_input(session['id'])
                self.computer_visual.bind_input(session['id'], input_id)
                session['surfaceInputs'] = dict(list(session['surfaceInputs'].items())[-16:])
                message = self._message(session, "user", text, args.get("via", self.state["view"]["mode"]), human_post=post_previous is not None,inputId=input_id,inputOrigin=origin,attachments=attachments,**({'steering': {'generationId': target_generation, 'disposition': 'sending'}} if target_generation else {}),**({"replyTo":quote} if quote else {}),delivery={'status':'sending'})
                message['interruptionRevision'] = session.get('interruptionRevision', 0)
                if allowance is not None:
                    message['recoveryAllowance'] = copy.deepcopy(allowance)
                adapter.prepare_send(session, message, args)
                handoff = self.handoffs.execution(action, args, origin, command_id, caller_session_id)
                if handoff is not None:
                    message['handoffOrigin'] = self.handoffs.lineage(handoff)
                    message['inputActor'] = self.handoffs.actor(handoff)
                if post_previous is not None:
                    promote_human_post(session, message, post_previous)
                from .naming import apply_fallback_title, persist
                apply_fallback_title(session, text)
                persist(self.data_dir, session)
                if update_message:
                    from .update_drain import hold_message
                    hold_message(self, session, message)
                    self._clear_sent_draft(session, message, text, args.get("preserveDraft", False))
                elif not target_generation:
                    if not shared_room:
                        preparing = session.get('preparation', {}).get('status') == 'preparing'
                        self._activity(session, "runtime-setup" if preparing else "queued",
                            (session['preparation'].get('detail') or 'Preparing this chat…') if preparing else "Your message is queued for Amplifier.",
                            reset=session["status"] not in {"working", "starting"})
                        session["status"] = "working"
                        # Retained failure and its attention fingerprint have one
                        # lifetime. Preparation is not new-generation admission.
                        if not session.get('failure'):
                            session.pop("error", None)
                    adapter.admit_send(session, message, text, input_id)
                if not update_message:
                    dispatch_session = adapter.dispatch_snapshot(session)
                    pending.append((self._send, (dispatch_session, text, input_id, previous_activity, args.get('preserveDraft', False))))
            elif action == "conversation.retry":
                from .message_delivery import find_message, latest_user_input
                session = self._session(args['sessionId'], hydrate=False)
                adapter = self.adapter_for(session)
                message = find_message(session, args['inputId'])
                if message is None:
                    raise AppError('This message is not saved in this conversation.', 404)
                if message.get('steering'):
                    raise AppError('A steering message belongs to its original run and cannot be resent as a new turn. Check delivery, or write a new message explicitly.', 409)
                if message.get('delivery', {}).get('status') == 'accepted':
                    diagnostic_result = {'delivery': 'accepted', 'resent': False}
                else:
                    if message.get('delivery', {}).get('status') not in {'unknown', 'failed', 'sending'}:
                        raise AppError('This message is not awaiting delivery recovery.', 409)
                    # A positively unaccepted input can be deliberately sent
                    # now without changing later history. Uncertain delivery
                    # still keeps its ordering/confirmation boundary.
                    if message['delivery']['status'] != 'failed' and message is not latest_user_input(session):
                        raise AppError('Only the latest unconfirmed message can be resent. Review later messages first.', 409)
                    if session['status'] in {'working', 'starting', 'running', 'stopping'} or message.get('delivery', {}).get('status') == 'sending':
                        raise AppError('Wait for the current delivery or work to settle before resending.', 409)
                    if message.get('delivery', {}).get('status') != 'failed' and not args.get('confirmUncertain'):
                        raise AppError('Delivery is uncertain. Confirm that sending again may repeat earlier work.', 409, code='delivery_uncertain')
                    adapter.check_retry_ready(session)
                    before = {'status': session['status'], 'error': session.get('error'),
                              'delivery': message['delivery']['status'], 'currentTurnId': current_execution(session).get('currentTurnId'),
                              'turn': copy.deepcopy(execution_record(session, 'turns', {'id': args['inputId']})),
                              'turnDurationHint': session.get('turnDurationHint')}
                    self._delivery(session, args['inputId'], 'sending')
                    self._activity(session, 'queued', 'Sending your saved message again.', reset=True)
                    session['status'] = 'working'
                    if not session.get('failure'):
                        session.pop('error', None)
                    tree = ensure_turn(session, args['inputId'], message['text'])
                    turn = next(t for t in tree['turns'] if t['id'] == args['inputId'])
                    turn['phase'] = 'running'
                    turn['retriedAt'] = time.time()
                    turn.pop('endedAt', None)
                    turn.pop('runtimeOwnerId', None)
                    turn.pop('generationId', None)
                    adapter.admit_retry(session, message)
                    from .cold_display import cold_snapshot
                    pending.append((self._retry_message, (cold_snapshot(session), message['text'], args['inputId'], before)))
            elif action == "conversation.stop":
                from .conversation_participants import LOCAL_PARTICIPANT_ID, is_mixed_conversation
                from .message_delivery import execution_boundary
                session = self._session(args.get("sessionId"), hydrate=False)
                boundary = execution_boundary(session)
                if "expectedExecution" in args and args["expectedExecution"] != boundary:
                    raise AppError('New input or another interruption superseded this Stop intent. Nothing was stopped.', 409)
                if args.get("participantId") == LOCAL_PARTICIPANT_ID and not capabilities_for(session).native_runtime:
                    raise AppError('This conversation has no local Amplifier participant to stop.', 409)
                if args.get("participantId") == LOCAL_PARTICIPANT_ID and is_mixed_conversation(session):
                    # Local-participant cancel in a mixed room stops ONLY native Amplifier
                    # without advancing room-wide interruptionRevision or cancelling concurrent
                    # external peers. Clear any saved pause marker at admission so a failed
                    # Stop or restart cannot resume the cancelled native run.
                    session["lastInterruption"] = {"commandId": command_id, "at": time.time(), "origin": origin}
                    session.pop("executionSuspension", None)
                    session["executionSuspensionSupported"] = False
                    self._set_native_status(session, "stopping")
                    from .input_status import interrupt as interrupt_input_status
                    interrupt_input_status(session)
                    pending.append((self._stop_local, (session["id"], boundary,
                                                       self._capture_stop_guard(session, boundary))))
                else:
                    session["interruptionRevision"] = session.get("interruptionRevision", 0) + 1
                    boundary['interruptionRevision'] = session['interruptionRevision']
                    session["lastInterruption"] = {"commandId": command_id, "at": time.time(), "origin": origin}
                    from .message_queue import hold as hold_message_queue
                    hold_message_queue(session)
                    self.adapter_for(session).prepare_stop(session)
                    from .input_status import interrupt as interrupt_input_status
                    interrupt_input_status(session)
                    pending.append((self._stop, (session["id"], boundary,
                                                 self._capture_stop_guard(session, boundary))))
            elif action == "worker.spawn":
                try:
                    session = self._session(args.get("sessionId"), hydrate=True)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                except OSError:
                    raise AppError('The saved conversation data could not be read. Its files were preserved.', 409) from None
                text = args["instruction"].strip()
                if not text:
                    raise AppError("Describe the worker's task.")
                if not self.runtime:
                    raise AppError('The Amplifier runtime is unavailable.')
                session['historyManaged'] = False
                instruction = "Delegate the following task to a background worker lane using your delegation tool. Keep the main conversation available. Task: " + text
                if args.get("bundle"):
                    instruction += "\nRequested worker bundle: " + args["bundle"]
                input_id = command_id or str(uuid.uuid4())
                self._message(session, "user", text, "worker request", inputId=input_id)
                self._set_native_status(session, "working")
                ensure_turn(session,input_id,text)
                from .cold_display import cold_snapshot
                pending.append((self._send, (cold_snapshot(session), instruction, input_id)))
            elif action in {"worker.stop", "worker.steer", "worker.message"}:
                session = self._session(args.get("sessionId"), hydrate=False)
                if not self.runtime:
                    raise AppError("The execution runtime is unavailable.")
                worker = next((row for row in session["workers"] if row["id"] == args["id"]), None)
                if not worker:
                    raise AppError("Worker not found in this conversation.", 404)
                if action == "worker.message" and (not worker.get("persistent") or worker.get("status") not in {"idle", "running"}):
                    raise AppError("This worker cannot receive a follow-up.", 409)
                if action == "worker.stop":
                    worker["interruptionRevision"] = worker.get("interruptionRevision", 0) + 1
                    worker["lastInterruption"] = {"commandId": command_id, "at": time.time(), "origin": origin}
                method = self.runtime.stop_worker if action == "worker.stop" else self.runtime.message_worker if action == "worker.message" else self.runtime.steer_worker
                call_args = (session["id"], args["id"]) + ((args["text"], command_id) if action == "worker.message" else (args["text"],) if action == "worker.steer" else ())
                pending.append((method, call_args))
            elif action == "approval.respond":
                session = self._session(args.get("sessionId"), hydrate=False)
                if 'optionId' in args:
                    raise AppError('This request does not offer external agent choices.', 409)
                approval = next((a for a in session["approvals"] if a["id"] == args["id"]), None)
                if approval and approval.get('resolutionReason') == 'host_restarted':
                    raise AppError('This permission request expired when the app restarted. Review the saved work and ask again if needed; nothing was replayed.', 409)
                if not approval or approval.get("status") != "pending":
                    raise AppError("This permission request is no longer pending.", 409)
                if origin not in {"ui", "user"}:
                    raise AppError("This tool requested user approval. It must be answered by the user.", 403)
                if (args.get('expectedRequestHash')
                        and args['expectedRequestHash'] != self.approval_request_hash(session, approval)):
                    raise AppError('The request changed. Review it before deciding.', 409)
                if expected_scope := args.get('expectedApprovalScope'):
                    from .approval_policy import descriptor
                    current_scope = descriptor(self, session, approval)
                    if current_scope is None or current_scope['key'] != expected_scope:
                        raise AppError('The exact approval target changed. Review it before deciding.', 409)
                decision = "allow" if args["decision"] in {"allow", "approve"} else "deny"
                offered = approval.get("options") or ["allow", "deny"]
                selected = next((value for value in offered
                    if isinstance(value, str) and value.casefold() == decision), None)
                if selected is None:
                    raise AppError("This permission request does not offer that decision.", 409)
                approval["status"] = decision
                self.ink_overlay.notify_approval(session["id"])
                comment = args.get('comment', '').strip()
                if comment:
                    approval['comment'] = comment
                    self._message(session, 'user', f'Permission {decision}:\n\n{comment}', 'permission',
                                  approvalId=args['id'], inputOrigin='approval')
                if self.runtime:
                    values = (session["id"], args["id"], selected) + ((comment,) if comment else ())
                    if args.get('expectedApprovalScope'):
                        values = (session["id"], args["id"], selected, comment or None,
                                  args['expectedApprovalScope'])
                    pending.append((self.runtime.approval, values))
            elif action == "presentation.dismiss":
                from .client_presentation import dismiss
                dismiss(self, args["items"])
            elif action == "attention.read":
                from .attention import snapshot
                # Acknowledge current owner facts, including globals changed
                # since the last published projection. Only indexed notice
                # owners supply session metadata; idle history stays dormant.
                current = {item['id']:item for item in snapshot({
                    **self.state, 'sessions': self.directory.attention_rows(self.state)})['items']}
                if any(identity not in current for identity in args['ids']):
                    raise AppError('Attention items changed; refresh before marking them read.')
                receipts = self.state.setdefault('attentionRead', {})
                for identity in args['ids']:
                    if 'fingerprints' not in args or args['fingerprints'].get(identity)==current[identity]['fingerprint']:
                        receipts[identity] = current[identity]['fingerprint']
                self.state['attentionRead'] = {key:value for key,value in receipts.items() if key in current}
            elif action == "view.update":
                patch = dict(args["patch"])
                from .settings_navigation import route_legacy
                patch = route_legacy(self.state, patch)
                allowed = {"mode", "panel", "draft", "scheme", "layout", "selectedWorkerId", "contextVisible", "commandsVisible", "notificationPermission", "themeDraft", "themeDraftName", "themePreview", "newSessionDraft", "sessionSetup", "workerDraft", "notice", "agentAction", "agentArgs", "bundleManager", "moduleEditor", "settingsSection", "maintenanceDraft", "providerEditor", "aiConnectionEditor", "routingEditor","registryDraft", "historyFilter", "runtimeDraft", "expandedExecutions", "executionExpanded", "executionDetails", "settingsExpanded", "settingsRootVisit", "settingsFilters", "locationPicker", "composerModel", "composerBundle", "bundleDefaultsDraft", "bundleSources", "canvasWidth", "canvasOverviewWidth", "navWidth", "canvasFocused", "canvasControlsPinned", "canvasControlsExpanded", "toolbarMenuOpen", "navPinned", "navExpanded", "navSectionsCollapsed", "navRecentView", "navPinnedPage", "navFilter", "navAgentFilter", "navChatPage", "navChatScope", "navLocationFilter", "navWorkspacePath", "navWorkspaceFilter", "navWorkspacePage", "navWorkspaceAncestorsOpen", "subagentHistory", "workspaceDraft", "canvasDraft", "messageEdit", "smartToolsEditor", "feedbackDraft", "feedbackFollowupDraft", "feedbackCorrectionDraft", "feedbackLifecycleDraft", "diagnosticsDraft"}
                allowed.update({'navWorkspaceArchive', 'projectPermissionsDraft', 'planExpanded', 'settingsCanvas', 'setupJourney', 'navArchive', 'navCollection', 'navSort', 'navShowAgentCreated', 'navHidePinned', 'navRecentLimit', 'workSurface', 'workWorkspaceId', 'workWorkspaceTab', 'workspaceStarterEditor', 'configurationDrafts', 'workWorkspaceSettings'})
                allowed.update({'workHomeView', 'workHomeFilter', 'workHomeScope', 'workHomeQuery', 'workHomePages', 'workHomeFilters'})
                allowed.add('workWorkspaceChats')
                allowed.update({'navMode', 'navStatusCollapsed', 'navStatusExpanded', 'navStatusPages'})
                allowed.update({'navAge', 'navPinnedWorkspaceLocation', 'navWorkspaceFilters'})
                allowed.add('draftDocument')
                if 'draftDocument' in patch and 'draft' not in patch:
                    raise AppError('Save quoted content with its draft text.')
                if 'planExpanded' in patch:
                    choices = patch['planExpanded']
                    if not isinstance(choices, dict) or len(choices) > 500 or any(not isinstance(k, str) or len(k) > 200 or type(v) is not bool for k, v in choices.items()):
                        raise AppError('Plan expansion choices must map chat IDs to booleans (up to 500).')
                if 'setupJourney' in patch and patch['setupJourney'] not in {'welcome','connect','assisted','done'}:
                    raise AppError('Invalid setup step.')
                if 'settingsCanvas' in patch and type(patch['settingsCanvas']) is not bool:
                    raise AppError('Settings canvas visibility must be true or false.')
                if 'workspaceStarterEditor' in patch:
                    editor = patch['workspaceStarterEditor']
                    if (not isinstance(editor, dict) or set(editor) - {'id', 'detailOpen'}
                            or ('id' in editor and editor['id'] is not None and not isinstance(editor['id'], str))
                            or ('detailOpen' in editor and type(editor['detailOpen']) is not bool)):
                        raise AppError('Starter navigation accepts only an ID and detail visibility.')
                if set(patch) - allowed:
                    raise AppError("Unknown view setting.")
                for key, options in {"mode": {"call", "text", "chat"}, "scheme": {"light", "dark", "system"}, "layout": {"balanced", "conversation", "work"}}.items():
                    if key in patch and patch[key] not in options:
                        raise AppError("Invalid " + key)
                for key, minimum in (("canvasWidth", 300), ("canvasOverviewWidth", 300), ("navWidth", 216)):
                    if key in patch and (type(patch[key]) not in {int, float} or not minimum <= patch[key] <= 16384):
                        raise AppError(f"{key} must be between {minimum} and 16384 pixels.")
                for key in ("navPinned", "navExpanded", "navWorkspaceAncestorsOpen", "canvasFocused", "canvasControlsPinned", "canvasControlsExpanded", "toolbarMenuOpen"):
                    if key in patch and type(patch[key]) is not bool:
                        raise AppError("Layout switches must be true or false.")
                if patch.get('settingsCanvas'):
                    if not self.state.get('selectedSessionId'):
                        raise AppError('Create or select a chat before opening Settings in Canvas.')
                    patch['panel'] = None
                elif patch.get('panel') in {'settings','appearance'}:
                    patch['settingsCanvas'] = False
                from .workspace_navigation import view_patch
                from .chat_navigation import view_patch as chat_view_patch
                try:
                    patch = view_patch(self.state, chat_view_patch(patch))
                    if patch.get("workWorkspaceId") and not any(row["id"] == patch["workWorkspaceId"] for row in self.state["workspaces"]):
                        raise ValueError("This workspace is no longer registered.")
                except ValueError as exc:
                    raise AppError(str(exc)) from None
                from .runtime_navigation import update as runtime_view_patch
                patch = runtime_view_patch(self.state["view"], copy.deepcopy(patch))
                if 'newSessionDraft' in patch:
                    from .new_chat import validate_setup
                    try:
                        patch['newSessionDraft'] = validate_setup(patch['newSessionDraft'])
                    except ValidationError as exc:
                        raise AppError(exc.message) from None
                if patch.get('panel'):
                    patch['toolbarMenuOpen'] = False
                if 'canvasDraft' in patch and not isinstance(patch['canvasDraft'], dict):
                    raise AppError('Canvas settings must be an object.')
                try:
                    opens_delivery = patch.get('canvasDraft', {}).get('delivery') in {'outputs','publishing','permissions'}
                except TypeError:
                    raise AppError('Canvas delivery must name a destination.') from None
                # Keep mixed-view validation independent of the retired profile
                # protocol: invalid input must not partially mutate an editor.
                if 'draft' in patch:
                    if not isinstance(patch['draft'], str):
                        raise AppError('Draft must be text.')
                    if client_id is None and patch.get('draftDocument') is not None:
                        raise AppError('Attach a client to save an editor checkpoint.')
                    target = args.get('sessionId', self.state.get('selectedSessionId'))
                    if client_id is not None:
                        if target is not None:
                            self._session(target, hydrate=False)
                        from .message_interactions import resolve_document
                        rich = patch.pop('draftDocument', ...)
                        if rich is not None and rich is not ...:
                            rich = resolve_document(self._session(target) if target is not None else None,
                                                    rich, draft=True)
                        rich = self.clients.prepare_draft(target, patch['draft'], rich)
                    elif target:
                        self._session(target, hydrate=False)
                    elif self.state.get('selectedSessionId') is not None:
                        raise AppError('Attach a client to save a draft without a conversation.')
                presentation = {key: patch.pop(key) for key in ('scheme', 'layout') if key in patch}
                if presentation:
                    routed = self.shell.presentation_patch(client_id, presentation, origin)
                    if not routed['accepted']:
                        raise AppError(routed['error'], 409)
                    diagnostic_result = routed['result']
                if 'draft' in patch:
                    if client_id is not None:
                        self.clients.draft(target, patch.pop('draft'), rich)
                    elif target:
                        self._session(target, hydrate=False)['draft'] = patch['draft']
                        if target != self.state.get('selectedSessionId'):
                            patch.pop('draft')
                    elif self.state.get('selectedSessionId') is not None:
                        raise AppError('Attach a client to save a draft without a conversation.')
                    else:
                        self.state['view']['newChatText'] = patch['draft']
                if patch.get('settingsCanvas'):
                    # Compatibility for earlier agents and saved setup flows.
                    from .settings_navigation import open_canvas
                    open_canvas(self.state, self.db)
                    patch['canvasDraft'] = {**patch.get('canvasDraft', self.state['view'].get('canvasDraft', {})), 'library': False}
                elif patch.get('settingsCanvas') is False and self.state.get('canvas', {}).get('kind') == 'settings':
                    patch['canvasDraft'] = {**patch.get('canvasDraft', self.state['view'].get('canvasDraft', {})), 'library': True}
                if opens_delivery:
                    self.state.setdefault('canvas', {})['open'] = True
                self.state["view"].update(patch)
                if patch.get('setupJourney') == 'done':
                    self._first_use_over()
            elif action == 'feedback.excerpt.stage':
                diagnostic_result = self.feedback.excerpts.stage(args, origin, caller_session_id)
            elif action in {"feedback.attachment.add","feedback.attachment.remove"}:
                diagnostic_result = self.feedback.attachment_command(action, args, origin, caller_session_id)
            elif action == "feedback.submit":
                if self.feedback.accept(args, origin, caller_session_id):
                    pending.append((self.feedback.send, (args['requestId'],)))
                # Close only the submitting draft, atomically with durable acceptance.
                view=self.state['view']
                accepted_payload = json.loads(self.db.execute('SELECT payload FROM feedback_requests WHERE id=?', (args['requestId'],)).fetchone()[0])
                if not accepted_payload.get('_authority') and view.get('panel')=='feedback' and view.get('feedbackDraft',{}).get('pending',{}).get('requestId')==args['requestId']:
                    view['panel']=None
            elif action in {"feedback.edits.review", "feedback.get", "feedback.comment", "feedback.reconcile", "feedback.update", "feedback.close", "feedback.reopen",
                            "feedback.attachments.review", "feedback.attachments.add", "feedback.attachments.reconcile"}:
                if self.feedback.followups.accept(action, args, origin, caller_session_id):
                    pending.append((self.feedback.followups.run, (args['requestId'],)))
                if action.startswith('feedback.attachments.') and origin in {'agent', 'system'}:
                    diagnostic_result = self.feedback.additions.result(args['requestId'], caller_session_id)
            elif action.startswith("smartTools."):
                if action == 'smartTools.context':
                    if not self.smart_canvas: raise AppError("Smart Canvas service is unavailable.")
                    self.smart_canvas.context(args, write_id=command_id)
                else:
                    if not self.smart_tools: raise AppError("Smart Tools service is unavailable.")
                    scoped_args = copy.deepcopy(args)
                    if action == "smartTools.readResource" and origin == "agent":
                        from .collaboration import BINDING
                        binding = BINDING.get() or {}
                        captured = copy.deepcopy(binding.get("_mcpSkillAuthority"))
                        if captured is not None:
                            scoped_args["_skillGuard"] = self.smart_tools.skills_bridge.resource_guard(
                                captured, binding.get("_runtimeOwnerId"), caller_session_id)
                    if action in {'smartTools.call','smartTools.open','smartTools.eventsSubscribe','smartTools.subscribe'}:
                        scoped_args.setdefault('sessionId',self.state.get('selectedSessionId'))
                    if action == 'smartTools.appCall':
                        self.smart_canvas.admit_call(args)
                    if action in {'smartTools.reviewView', 'smartTools.updateView'}:
                        from .mcp_contract_review import _guard
                        _guard(self, args)
                    if action == 'smartTools.reconnectView':
                        from .mcp_view_recovery import admit
                        admit(self, args)
                    pending.append((self.smart_canvas.command,(action,scoped_args,command_id,origin)))
            elif action == 'bundle.default':
                from .preferences import SettingsStore
                bundle = args['bundle'].strip() if isinstance(args['bundle'], str) else None
                if bundle == '': raise AppError('Choose a bundle or clear the override.')
                workspace = str(Path(args.get('workspace') or self.state['settings']['workspace']).expanduser().resolve())
                if not Path(workspace).is_dir(): raise AppError('Choose an existing workspace.')
                if args['scope'] == 'app':
                    self.state['settings']['appBundle'] = bundle
                else:
                    def update_default(value):
                        self.configuration_authority.check(configuration_authority, workspace=workspace,
                            scope='local' if args['scope'] == 'workspace' else 'global')
                        if bundle: value.setdefault('bundle', {})['active'] = bundle
                        else: value.get('bundle', {}).pop('active', None)
                    SettingsStore(self.data_dir).update(workspace, 'local' if args['scope']=='workspace' else 'global', update_default)
                self._shared_preferences_stamp = None
                self._refresh_shared_preferences()
            elif action in {'newChat.default.get', 'newChat.default.set'}:
                from .managed_chats import is_managed
                from .new_chat import public_new_chat_defaults, save_new_chat_default
                # An omitted workspace means the caller's own, never whatever
                # the UI currently has selected.
                caller = (self._session(caller_session_id, hydrate=False)
                          if origin not in {'ui', 'user'} and caller_session_id else None)
                managed_caller = caller is not None and is_managed(caller)
                own_workspace = caller['workspace'] if caller else self.state['settings']['workspace']
                requested = args.get('workspace')
                if action == 'newChat.default.get':
                    managed_scope = is_managed(args) or (managed_caller and not requested)
                    workspace = None if managed_scope else (requested or own_workspace)
                    if workspace and not Path(workspace).expanduser().is_dir():
                        raise AppError('Choose an existing workspace.')
                    try:
                        diagnostic_result = public_new_chat_defaults(
                            self.data_dir, workspace, global_only=managed_scope)
                    except ValueError as exc:
                        raise AppError(str(exc), 409) from None
                else:
                    scope = args['scope']
                    if scope == 'workspace' and managed_caller and not requested:
                        raise AppError('This chat has no workspace. Name a workspace or set the app default.')
                    workspace = requested or own_workspace
                    if scope == 'workspace' and not Path(workspace).expanduser().is_dir():
                        raise AppError('Choose an existing workspace.')
                    self.configuration_authority.check(
                        configuration_authority, workspace=workspace,
                        scope='local' if scope == 'workspace' else 'global')
                    try:
                        diagnostic_result = save_new_chat_default(
                            self.data_dir, scope, args['selection'],
                            workspace=str(Path(workspace).expanduser().resolve()))
                    except ValueError as exc:
                        raise AppError(str(exc), 409) from None
                    if self.management is not None:
                        self.management.invalidate_draft_defaults()
                    else:
                        self.state['draftDefaults'] = {}
                    self._shared_preferences_stamp = None
                    self._refresh_shared_preferences()
            elif action == 'configuration.patchPlacement.bind':
                from .patch_placement import admit
                try:
                    diagnostic_result = admit(self.management, args, origin, caller_session_id,
                        command_id, configuration_authority)
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                except (OSError, KeyError, TypeError):
                    raise AppError('Patch configuration cannot be verified; no binding was admitted.', 409) from None
            elif action in {'configuration.operation.reconcile', 'configuration.operation.resume', 'configuration.operation.cancel'}:
                from .configuration_recovery import command as recovery_command, caller_authority
                # Authenticate before retaining a target-bound rejection. A
                # claimed target or command ID alone grants no receipt access.
                caller_authority(self.management, args, origin, caller_session_id, active=True,
                    cancellation=action.endswith('.cancel'))
                try:
                    diagnostic_result = recovery_command(self.management, action, args, origin, caller_session_id,
                        **({'operator': recovery_operator} if recovery_operator is not None else {}))
                except (ValueError, OSError, KeyError, TypeError, AppError) as exc:
                    message = ('Configuration recovery refused: ' + str(exc) if isinstance(exc, (ValueError, AppError))
                        else 'Configuration recovery could not verify authority or retained evidence. Nothing was retried.')
                    status = exc.status if isinstance(exc, AppError) else 409
                    if command_id:
                        rejected = {'accepted': False, 'status': status, 'error': message,
                            'configurationRecovery': {'action': action, 'sessionId': args['sessionId'],
                                'operationId': args['operationId'], 'expectedRevision': args['expectedRevision'],
                                'errorCategory': 'recovery_refused'}}
                        self.db.execute('INSERT INTO commands VALUES(?,?,?)', (command_id, fingerprint, json.dumps(rejected)))
                        self.db.commit()
                    raise AppError(message, status) from None
            elif action.startswith(("bundle.","bundles.","configuration.","runtime.","permissions.","history.","maintenance.","notifications.","providers.","routing.","modules.","sources.","locations.")) or action in {'context.recovery.request', 'context.recovery.status'}:
                if not self.management: raise AppError("Management service is unavailable.")
                if action.startswith('notifications.') and origin not in {'ui', 'user'}:
                    from .notifications import (
                        HUMAN_ONLY_NOTIFICATION_ACTIONS,
                        contains_routing_fields,
                        contains_secret_fields,
                    )
                    if action in HUMAN_ONLY_NOTIFICATION_ACTIONS:
                        raise AppError(
                            "Telegram pairing and authorization actions require a human UI session.",
                            403,
                        )
                    if action in {'notifications.save', 'notifications.configure'}:
                        if contains_secret_fields(args):
                            raise AppError(
                                "Notification credentials (botToken, token, topic) cannot be set by an agent. "
                                "Update them in Amplifier notification settings.",
                                403,
                            )
                        if contains_routing_fields(args):
                            raise AppError(
                                "Notification routing targets (ntfy server, Telegram chatId, two-way settings) "
                                "require a human UI session.",
                                403,
                            )
                if action in {'context.recovery.request', 'context.recovery.status'}:
                    managed_action = 'runtime.control'
                    managed_args = {'sessionId': args['sessionId'], 'operation': action,
                        'args': {key: copy.deepcopy(value) for key, value in args.items() if key != 'sessionId'}}
                else:
                    managed_action = action
                    managed_args = copy.deepcopy(args)
                values = (managed_action, managed_args, command_id, configuration_authority)
                if managed_action == 'configuration.apply' or managed_action == 'runtime.control' and managed_args.get('operation') == 'configuration.apply':
                    target = self._session(managed_args.get('id') or managed_args.get('sessionId'))
                    from .configuration_continuation import capture
                    # Host-only provenance, captured before the background wait;
                    # never accept origin or caller identity from model arguments.
                    values += ({'origin': origin, 'callerSessionId': caller_session_id,
                        'generation': copy.deepcopy(target.get('collaborationGeneration')),
                        'continuation': capture(self, target, caller_session_id, origin),
                        'target': self.management.configuration_target_binding(target)},)
                elif managed_action == 'runtime.control' and managed_args.get('operation') == 'context.recovery.request':
                    # Capture before the queue. A Stop or configuration change
                    # cannot lend new authority to this older command.
                    target = self._session(managed_args['sessionId'])
                    values += ({'recovery': self.management.recovery_admission_binding(target)},)
                elif preparing_status:
                    # Host-only provenance; never accept it from request arguments.
                    values += ({'prepareRecoveryStatus': True},)
                elif managed_action == 'history.cleanup' or managed_action.startswith('notifications.'):
                    values += ({'origin': origin, 'callerSessionId': caller_session_id},)
                elif managed_action == 'maintenance.reset' and set(managed_args.get('parts', [])) & {'preferences', 'cleanStart'}:
                    values += ({'origin': origin, 'callerSessionId': caller_session_id,
                                'clientId': self.clients.current.get()},)
                pending.append((self.management.command, values))
            elif action in {'updates.waitForIdle', 'updates.cancelWait'}:
                if not self.update_manager:
                    raise AppError("Update service is unavailable.")
                from .safe_update import wait_for_idle, cancel_wait
                if action == 'updates.waitForIdle':
                    wait_for_idle(self.update_manager, args, origin, command_id)
                else:
                    cancel_wait(self.update_manager, args, origin)
            elif action == 'updates.safeResume':
                if not self.update_manager:
                    raise AppError("Update service is unavailable.")
                from .safe_update import start
                start(self.update_manager, args, origin)
            elif action.startswith("updates."):
                if not self.update_manager: raise AppError("Update service is unavailable.")
                drain = self.state['updates'].get('drain') or {}
                if drain.get('safeUpdate') and drain.get('phase') != 'released' and action not in {
                        'updates.check', 'updates.install', 'updates.diagnostics', 'updates.reconcileManualHandoff'}:
                    raise AppError('A safe update is in progress. Its selected release must settle first.', 409)
                safe_retry = None
                if (drain.get('safeUpdate') and drain.get('phase') in {'waiting', 'replacing'}
                        and self.state['updates'].get('pendingApp') and action == 'updates.install'):
                    from .safe_update import retry_proof
                    safe_retry = retry_proof(self.update_manager)
                    if safe_retry is None:
                        raise AppError('The safe update already owns this prepared release.', 409)
                if getattr(self.update_manager, '_manual_handoff_commit_unknown', False):
                    raise AppError('The update commit is unknown. Reload the host before changing update state.', 409)
                if action == 'updates.reconcileManualHandoff':
                    from .manual_app_handoff import require_target
                    try:
                        require_target(self.update_manager, args)
                    except ValueError as error:
                        raise AppError(str(error), 409) from None
                    self.state['updates'].setdefault('manualHandoffResults', {})[command_id] = {
                        'requestId': command_id, 'status': 'queued'}
                if action == 'updates.forceRestart':
                    if origin not in {'ui', 'user'}:
                        raise AppError('Force restart requires explicit user confirmation in Updates.', 403)
                    from .update_restart import require
                    try:
                        require(self.update_manager, args)
                    except ValueError as error:
                        raise AppError(str(error), 409) from None
                    self.state['updates']['forceRestartResult'] = {'requestId': command_id, 'status': 'queued'}
                if action == 'updates.featureInstall':
                    rows = self.state['updates'].setdefault('featureResults', {})
                    rows[command_id] = {'requestId':command_id, 'feature':args['feature'], 'phase':'queued',
                        'updatedAt':time.time(), 'detail':'Feature installation requested; awaiting qualification.'}
                    while len(rows) > 20:
                        rows.pop(next(iter(rows)))
                self.state['updates']['intentRevision'] = self.state['updates'].get('intentRevision', 0) + 1
                update_command = (action.split(".")[1], copy.deepcopy(args), command_id)
                pending.append((self.update_manager.command, update_command + ((safe_retry,) if safe_retry else ())))
            elif action == "settings.update":
                patch = dict(args["patch"])
                if set(patch) - {"preferredVoice", "fallbackVoice", "voiceName", "fallbackVoiceName", "voiceInterruptions", "voiceLanguage", "bundle", "workspace", "notifications", "updates", "workspaces"}:
                    raise AppError("Unknown setting.")
                if 'workspaces' in patch:
                    from .workspace_placement import validate_settings
                    try:
                        options = validate_settings(patch['workspaces'])
                    except ValueError as exc:
                        raise AppError(str(exc)) from None
                    patch = {**patch, 'workspaces': {**self.state['settings'].get('workspaces', {}), **options}}
                for key in ("preferredVoice", "fallbackVoice"):
                    if key in patch and patch[key] not in ({"gpt-live-1", "gpt-realtime-2.1", ""} if key == "fallbackVoice" else {"gpt-live-1", "gpt-realtime-2.1"}):
                        raise AppError("Select a supported voice model.")
                if {'preferredVoice','voiceName'}.intersection(patch):
                    from .voice_options import voices_for,selected_voice
                    model=patch.get('preferredVoice',self.state['settings'].get('preferredVoice','gpt-live-1'))
                    if 'voiceName' in patch and (not isinstance(patch['voiceName'],str) or patch['voiceName'] not in voices_for(model)):
                        raise AppError('Choose a voice available for the selected model.')
                    patch={**patch,'voiceName':patch.get('voiceName',selected_voice(model,self.state['settings'].get('voiceName','marin')))}
                if {'fallbackVoice','fallbackVoiceName'}.intersection(patch):
                    from .voice_options import voices_for
                    model=patch.get('fallbackVoice',self.state['settings'].get('fallbackVoice','gpt-realtime-2.1'))
                    name=patch.get('fallbackVoiceName',self.state['settings'].get('fallbackVoiceName',''))
                    if 'fallbackVoiceName' in patch and (not isinstance(name,str) or name and name not in voices_for(model)):
                        raise AppError('Choose a voice available for the fallback model, or automatic.')
                    if name and name not in voices_for(model):
                        patch={**patch,'fallbackVoiceName':''}
                if 'voiceInterruptions' in patch and type(patch['voiceInterruptions']) is not bool:
                    raise AppError('Voice interruptions must be on or off.')
                if 'voiceLanguage' in patch:
                    from .voice_settings import validate_language
                    validated_lang = validate_language(patch['voiceLanguage'])
                    if validated_lang is None:
                        raise AppError("Choose a valid voice transcription language (for example 'en') or 'auto'.")
                    patch = {**patch, 'voiceLanguage': validated_lang}
                if "bundle" in patch and (not isinstance(patch["bundle"],str) or not patch["bundle"].strip()):
                    raise AppError("Enter a default bundle.")
                channel_changed = False
                if "updates" in patch:
                    options = patch["updates"]
                    if not isinstance(options,dict) or set(options)-{"autoCheck","autoInstall","intervalHours","channel"}:
                        raise AppError("Invalid update settings.")
                    if "channel" in options:
                        from .release_channels import channel
                        try:
                            channel(options["channel"])
                        except ValueError as error:
                            raise AppError(str(error)) from error
                        updates = self.state.get("updates", {})
                        current_channel = self.state["settings"].get("updates", {}).get("channel", "recommended")
                        if options["channel"] != current_channel:
                            from .safe_update import idle_wait, waiting as safe_update_waiting
                            manager = self.update_manager
                            if (any(updates.get(key) for key in ("pendingRestart", "pendingReplacement"))
                                    or updates.get("phase") in {"checking", "staging", "validating", "activating"}
                                    or bool((updates.get("pendingApp") or {}).get("featureSelection"))
                                    or safe_update_waiting(updates)
                                    or (manager is not None and (
                                        manager.lock.locked() or manager.awaiting_restart()
                                        or getattr(manager, "_manual_handoff_commit_unknown", False)))):
                                raise AppError("Let the current update finish before changing channels.")
                            if origin not in {"ui", "user"} and (updates.get("pendingApp") or idle_wait(updates)):
                                raise AppError("Change channels while an update is staged or waiting from Updates.", 403)
                            channel_changed = True
                    for key in ("autoCheck","autoInstall"):
                        if key in options and type(options[key]) is not bool: raise AppError("Update switches must be true or false.")
                    if "intervalHours" in options and (type(options["intervalHours"]) is not int or options["intervalHours"] not in CHECK_INTERVAL_HOURS):
                        raise AppError("Choose an update check interval of 1, 4 or 8 hours, or daily (24 hours).")
                    if options.get("autoCheck") is False and "autoInstall" not in options:
                        options = {**options, "autoInstall": False}
                    patch = {**patch, "updates": {**self.state["settings"].get("updates",{}), **options}}
                    if patch["updates"].get("autoInstall") and not patch["updates"].get("autoCheck"):
                        raise AppError("Enable automatic checking before automatic installation.")
                if {"preferredVoice", "fallbackVoice", "voiceName", "fallbackVoiceName", "voiceInterruptions", "voiceLanguage", "bundle"}.intersection(patch):
                    from .preferences import SettingsStore
                    def save_shared(settings):
                        for old, key in (("preferredVoice", "preferred_model"), ("fallbackVoice", "fallback_model"), ("voiceName", "voice"), ("fallbackVoiceName", "fallback_voice"), ("voiceInterruptions", "interruptions"), ("voiceLanguage", "language")):
                            if old in patch:
                                settings.setdefault("voice", {})[key] = patch[old]
                        if "bundle" in patch:
                            settings.setdefault("bundle", {})["active"] = patch["bundle"]
                    SettingsStore(self.data_dir).update(self.state["settings"]["workspace"], "global", save_shared)
                self.state["settings"].update(copy.deepcopy(patch))
                if channel_changed:
                    updates = self.state.get("updates", {})
                    new_channel = self.state["settings"]["updates"]["channel"]
                    from .app_updates import application_state
                    from .safe_update import release_idle_wait
                    release_idle_wait(updates, result="channel-changed")
                    updates["pendingApp"] = None
                    updates["appAvailable"] = False
                    updates["applicationCheckWarning"] = None
                    updates["pendingAppCheckAt"] = None
                    updates["lastCheck"] = None
                    updates["lastAttempt"] = None
                    updates["checkRetry"] = None
                    if updates.get("phase") == "app-staged":
                        updates["phase"] = "idle"
                        updates["detail"] = None
                    if not updates.get("pendingRelease") and not updates.get("pendingSmartTools"):
                        updates["error"] = None
                        if updates.get("phase") in {"available", "checked", "error", "interrupted"}:
                            updates["phase"] = "idle"
                            updates["detail"] = None
                    old_app = updates.get("application") if isinstance(updates.get("application"), dict) else {}
                    fresh_app = application_state()
                    if fresh_app.get("status") != "unsupported":
                        fresh_app["channel"] = new_channel
                        if "runningRevision" in old_app:
                            fresh_app["runningRevision"] = old_app["runningRevision"]
                    updates["application"] = fresh_app
                    updates["items"] = [
                        fresh_app if row.get("id") == "application" else row
                        for row in updates.get("items", [])
                    ]
                    updates["available"] = sum(row.get("status") == "update" for row in updates["items"])
                    if self.update_manager:
                        self.update_manager._derive_state()
                        if self.state["settings"]["updates"].get("autoCheck", True):
                            self.update_manager.wakeup.set()
                from .workspace_placement import defaults as workspace_root
                self.state['workspaceDefaults'] = {'root': workspace_root(self), 'hostLabel': socket.gethostname()}
                self._refresh_shared_preferences()
            elif action in {'theme.save', 'theme.import', 'theme.update', 'theme.delete'}:
                from . import theme_library
                if action == 'theme.import':
                    diagnostic_result = theme_library.import_appearance(self, args)
                elif action == 'theme.save':
                    diagnostic_result = theme_library.save(self, args)
                else:
                    diagnostic_result = theme_library.mutate(self, args, deleting=action == 'theme.delete')
            elif action == "notification.request":
                effects.append({"type": "notification.request"})
            elif action in {"call.start", "call.mute", "call.replyMode", "call.end", "call.keepAwake", "call.resumeAudio"}:
                call_args = dict(args)
                current_call = getattr(self.voice_service, 'call', None)
                scoped = bool(args.get('callId') or args.get('attemptId'))
                if (current_call and current_call.closed and args.get('attemptId')
                        and not args.get('callId') and args['attemptId'] != getattr(current_call, 'attempt_id', None)):
                    current_call = None  # A new local microphone setup owns no host call yet.
                if action in {'call.mute', 'call.replyMode', 'call.end'} and scoped and current_call:
                    if (args.get('callId') and args['callId'] != current_call.id
                            or args.get('attemptId') and args['attemptId'] != getattr(current_call, 'attempt_id', None)):
                        raise AppError("This call is no longer active.", 409, code='stale_call')
                if action == "call.start":
                    if self.state.get("voicePreviewBusy"):
                        raise AppError("Wait for the voice preview to finish before starting a call.", 409)
                    if current_call and not current_call.closed:
                        raise AppError("A call is already active. End it before starting another.", 409, code='call_active')
                    session = self._session(args.get("sessionId"))
                    if origin == "agent":
                        from .agent_canvas import target
                        eligible = target(self, session["id"], client_id, required=True, connected_only=True)[0]
                        if client_id != eligible:
                            raise AppError("Choose a connected browser displaying the calling conversation before starting a call.", 409)
                    try: self.portability.write_context(session['id'])
                    except ValueError as exc: raise AppError(str(exc), 409) from exc
                    if self.voice_service and not self.voice_service.api_key:
                        raise AppError("Add an OpenAI API key in Voice settings to enable calls.")
                    session["historyManaged"] = False
                    # The browser owns microphone permission/setup. /connect
                    # claims shared connecting state only after it owns a call.
                    call_args["sessionId"] = session["id"]
                elif action == "call.mute":
                    if current_call or not scoped:
                        self.state["voice"]["muted"] = args["muted"]
                elif action == "call.replyMode":
                    # Projected replyMode updates only when POST /api/voice/reply-mode confirms it.
                    pass
                elif action == "call.keepAwake":
                    self.state["voice"]["keepAwake"] = args["enabled"]
                elif action == "call.end" and current_call:
                    # Capture the owner now. Delayed reconciliation must never
                    # close a replacement call, including explicit agent ends.
                    pending.append((self._end_call, (current_call, origin, caller_session_id)))
                if action in {'call.end', 'call.mute', 'call.replyMode'} and not scoped and current_call:
                    call_args.update({key: value for key, value in {
                        'callId': current_call.id, 'attemptId': getattr(current_call, 'attempt_id', None)
                    }.items() if value})
                self.state["voice"]["command"] = {"id": command_id or str(uuid.uuid4()), "type": action, "args": call_args}
                effects.append({"type": action, "args": call_args, **call_args})
            if action in {'session.create','session.fork','session.recover','message.edit'}:
                from .naming import persist
                persist(self.data_dir,session)
            if action in {'session.fork','session.recover'} or action == 'message.edit' and args.get('mode','fork')=='fork':
                canvas_mapping = fork_artifacts(self.state,source['id'],session,self.db)
                self.outputs.fork(source['id'],session,canvas_mapping,media_origins=media_origins)
            if client_id is None and previous_scope[0] != self.state.get('selectedSessionId'):
                previous=next((row for row in self.state['sessions'] if row['id']==previous_scope[0]),None)
                if previous is not None and (previous_draft or 'draft' in previous):previous['draft']=previous_draft
                selected=next((row for row in self.state['sessions'] if row['id']==self.state.get('selectedSessionId')),None)
                self.state['view']['draft']=selected.get('draft','') if selected else self.state['view'].get('newChatText','')
            if previous_scope != (self.state.get('selectedSessionId'),self.state.get('selectedWorkspaceId')):
                self.clients.restore_canvas()
            if client_id is not None and previous_scope[0] != self.state.get('selectedSessionId'):
                self.computer_visual.reconcile(client_id)
                self.clients.reconcile(client_id)
            if previous_scope[1] != self.state.get('selectedWorkspaceId') or action in {'workspace.select', 'workspace.add', 'workspace.create', 'session.select'}:
                # An explicit selection reveals its folder, including returning
                # to a workspace whose old browse scope otherwise still matches.
                from .workspace_navigation import NAV_KEYS
                for key in NAV_KEYS | {'navWorkspaceBrowseFor', 'navWorkspaceAncestorsOpen'}:
                    self.state['view'].pop(key, None)
            view_action = args.get('action') if action == 'canvas.views.command' else action
            if action not in {'session.pin', 'canvas.views.inspect', 'canvas.views.status'} and view_action != 'canvas.snapshot' and not action.startswith(('diagnostics.','view.','attention.','canvas.snapshot')):
                artifact_id = self.state.get('canvas', {}).get('id')
                if action.startswith('canvas.views.'):
                    artifact_id = args.get('resourceId')
                elif action.startswith(('canvas.apps.', 'canvas.versions.')):
                    artifact_id = args.get('id', (diagnostic_result or {}).get('id'))
                owner_id = args.get('sessionId',self.state.get('selectedSessionId'))
                if action.startswith('canvas.views.'):
                    artifact = next((row for row in self.state.get('canvasArtifacts', []) if row['id'] == artifact_id), {})
                    owner_id = artifact.get('sessionId')
                owner=next((s for s in self.state['sessions'] if s['id']==owner_id),{})
                if owner.get('historyManaged'):
                    owner = {}  # Browsing must not append to the observed CLI capture.
                stream='canvas' if action.startswith('canvas.') else 'smartTools' if action.startswith('smartTools.') else 'sessions' if action.startswith('session.') else 'workers' if action.startswith('worker.') else 'app'
                self.diagnostics.record(stream,{'event':'app:action','data':{'action':action,'origin':origin,'commandId':command_id,'sessionId':owner.get('id'),'runtimeSessionId':owner.get('runtimeSessionId'),'artifactId':artifact_id if stream=='canvas' else None}},session_id=owner.get('runtimeSessionId') or owner.get('id'),workspace=owner.get('workspace'))
            self.state["events"].append({"id": command_id, "action": action, "origin": origin, "at": time.time()})
            self.state["events"] = self.state["events"][-200:]
            for effect in effects:
                effect.update({"id": str(uuid.uuid4()), "createdAt": time.time(), "origin": origin, **({"clientId": client_id} if client_id else {})})
            self.state.setdefault("deviceCommands", []).extend(copy.deepcopy([effect for effect in effects if effect["type"] != "download" or view_action == "canvas.download"]))
            self.state["deviceCommands"] = self.state["deviceCommands"][-20:]
            receipt = {"accepted": True, "revision": self.state["revision"] + 1, "effects": effects}
            if action == 'session.select' and client_id is not None:
                from .client_navigation import selection_result
                receipt['commandAction'] = 'session.select'
                receipt['result'] = selection_result(self, caller_session_id)
            if action in {"worker.message", "worker.stop", "worker.steer"}:
                receipt.update(delivery="requested", commandAction=action, target={"sessionId": args["sessionId"], "workerId": args["id"]}, completed=False, effectsState="not_rolled_back")
            if action == 'session.create':receipt['sessionId']=session['id']
            if action in {'session.create', 'conversation.send'} and handoff is not None:
                receipt['handoffOrigin'] = self.handoffs.lineage(handoff)
                receipt['actor'] = self.handoffs.actor(handoff)
            if action == 'conversation.send':
                # The host saves the submission here, together with the step.
                # What the send path does with the message afterwards does not
                # bring first use back: a chat exists and a message was
                # submitted to it. An earlier version left the shared setup
                # step at its first value on an installation that already has
                # chats.
                if origin in {'ui', 'user'} and session.get('sessionKind') != 'internal':
                    self._first_use_over()
                receipt.update(delivery=message['delivery']['status'], sessionId=session['id'], inputId=input_id)
                if stopped_generation is not None:
                    receipt['stoppedGenerationRecovery'] = stopped_generation
                if message.get('navigationPost'):
                    receipt['navigationPost'] = copy.deepcopy(message['navigationPost'])
            if action == 'conversation.retry':receipt['result']={'delivery':'sending', 'message':'The saved message is being checked and sent. No additional resend was started.'}
            if diagnostic_result is not None:receipt['result']=diagnostic_result
            if action == 'question.attachment.add':
                receipt['questionUpload'] = {**{key: args[key] for key in ('sessionId', 'questionId', 'contentRevision')},
                                             'clientId': receipt_client}
            if action in {'configuration.operation.reconcile', 'configuration.operation.resume', 'configuration.operation.cancel'}:
                receipt['configurationRecovery'] = {'action': action, 'sessionId': args['sessionId'],
                    'operationId': args['operationId'], 'expectedRevision': args['expectedRevision']}
            if action in {"locations.create", "notifications.save", "notifications.test", "history.cleanup", "maintenance.reset", "context.recovery.request", "context.recovery.status"} or (action == "runtime.control" and args.get("operation") in {"context.recovery.request", "context.recovery.status"}) or action.startswith("providers.") or action.startswith("smartTools.") and action != "smartTools.context" or action.startswith('permissions.') and args.get('scope') == 'session':
                receipt["operationId"] = command_id
            if action in {"feedback.submit", "feedback.get", "feedback.comment", "feedback.reconcile", "feedback.update", "feedback.close", "feedback.reopen",
                          "feedback.attachments.review", "feedback.attachments.add", "feedback.attachments.reconcile"}:
                receipt["requestId"] = args['requestId']
            if action in {'updates.featureInstall', 'updates.safeResume', 'updates.forceRestart', 'updates.reconcileManualHandoff', 'updates.waitForIdle', 'updates.cancelWait'}:
                receipt['requestId'] = command_id
            self.shell.stage_action_receipt()
            if command_id:
                self.db.execute("INSERT INTO commands VALUES (?,?,?)", (command_id, fingerprint, json.dumps(receipt)))
            if defer_publish:
                # Admission and the queued receipt commit together. If the host
                # exits before starting the task, restart can mark it interrupted.
                queued = {'id': command_id, 'action': action, 'origin': 'app',
                          'target': {'canvasId': args['canvasId'], 'name': args['name']},
                          'status': 'queued', 'createdAt': time.time(), 'updatedAt': time.time()}
                self.state['smartTools']['operations'].append(queued)
                self.smart_tools.persist_operation(queued)
            from .action_save_scope import scope as action_scope
            write_scope = action_scope(self, action, args, previous_session=previous_scope[0])
            if write_scope is None:
                self._publish_full(reason='Command reconciliation: ' + action)
            elif defer_publish:
                self._publish_smart_tool_update(defer_publish=True)
            else:
                session_ids, global_keys = write_scope
                if action == 'conversation.send' and update_message:
                    global_keys = set(global_keys) | {'updates'}
                self._publish_changes(sessions=session_ids, globals=global_keys)
            result = {**receipt, **({'state': self.browser_state()} if include_state else {})}
        for fn, values in pending:
            if action == 'workspace.setup.reconcile':
                # Local Git inspection runs off-loop and outside self.lock.
                # Return its final revision; queuing alone lets Retry race the
                # later subscription projection and submit the obsolete one.
                inspection_error = None
                try:
                    setup = await fn(*values)
                    receipt['result'] = {**setup, 'inspectionStatus': 'complete'}
                except Exception as exc:
                    inspection_error = str(exc) or 'Retained workspace inspection failed.'
                    receipt.update(accepted=False, error=inspection_error, status=409)
                    receipt['result'] = {**diagnostic_result, 'inspectionStatus': 'failed'}
                async with self.lock:
                    receipt['revision'] = self.state['revision']
                    if command_id:
                        self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), command_id))
                        self.db.commit()
                    result = {**receipt, **({'state': self.browser_state()} if include_state else {})}
                if inspection_error:
                    raise AppError(inspection_error, 409)
            elif action == 'conversation.queue.sendNow' or action == "conversation.send" and fn == self._send or action == "message.edit" and fn == self._edit_current or action in {"question.answer", "worker.message", "conversation.delivery", "conversation.retry"}:
                # Runtime progress callbacks acquire self.lock. Admission must
                # run outside it, and the HTTP receipt waits for the actual ack.
                try:
                    acknowledged = await fn(*values)
                except Exception as exc:
                    if action == 'conversation.queue.sendNow' and command_id:
                        async with self.lock:
                            original = self.db.execute('SELECT receipt FROM commands WHERE id=?',
                                (diagnostic_result['inputId'],)).fetchone()
                            delivery = json.loads(original[0]).get('delivery', 'unknown') if original else 'unknown'
                            receipt['delivery'] = delivery
                            self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), command_id))
                            self.db.commit()
                    if action == "worker.message" and command_id:
                        async with self.lock:
                            result["delivery"] = "unknown"
                            saved = {key: value for key, value in result.items() if key != "state"}
                            self.db.execute("UPDATE commands SET receipt=? WHERE id=?", (json.dumps(saved), command_id))
                            self.db.commit()
                    if action == 'conversation.retry' and command_id:
                        async with self.lock:
                            receipt['result'] = {'delivery': 'unknown', 'message': 'Delivery could not be confirmed. Check delivery before trying again.'}
                            if isinstance(exc, AppError) and exc.code in {'worker_startup_failed', 'retry_waiting_for_update', 'external_retry_rejected'}:
                                receipt.update(accepted=False, status=exc.status, code=exc.code,
                                               error=str(exc), receipt=exc.receipt)
                                receipt['result'] = {'delivery': exc.receipt['delivery'], 'message': str(exc)}
                            self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), command_id))
                            self.db.commit()
                    raise
                if action in {'conversation.send', 'conversation.queue.sendNow'} and isinstance(acknowledged, dict):
                    result.update(acknowledged)
                    if action == 'conversation.queue.sendNow' and command_id:
                        async with self.lock:
                            receipt.update(acknowledged)
                            self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), command_id))
                            self.db.commit()
                if action in {'conversation.delivery', 'conversation.retry'}:
                    result['result'] = acknowledged
                    async with self.lock:
                        if command_id:
                            receipt['result'] = acknowledged
                            self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), command_id))
                            self.db.commit()
                if action == "worker.message":
                    result["result"] = acknowledged
                    result["delivery"] = "accepted"
                    if command_id:
                        async with self.lock:
                            saved = {key: value for key, value in result.items() if key != "state"}
                            self.db.execute("UPDATE commands SET receipt=? WHERE id=?", (json.dumps(saved), command_id))
                            self.db.commit()
            elif self.management is not None and fn == getattr(self.management, 'command', None) and action in {
                'notifications.status',
                'notifications.configure',
                'notifications.test',
                'notifications.telegram.pairStart',
                'notifications.telegram.pairPoll',
                'notifications.telegram.pairCancel',
                'notifications.telegram.approvePairing',
            }:
                try:
                    performed = await self.management.perform(
                        values[0],
                        values[1],
                        command_id=values[2],
                        source=values[4] if len(values) > 4 else None,
                    )
                except AppError as exc:
                    if action == 'notifications.test' and command_id:
                        async with self.lock:
                            self.management._record_completion(command_id, 'error', str(exc))
                            self._publish_changes(globals={'managementResults'})
                    raise
                except ValueError as exc:
                    if action == 'notifications.test' and command_id:
                        async with self.lock:
                            self.management._record_completion(command_id, 'error', str(exc))
                            self._publish_changes(globals={'managementResults'})
                    raise AppError(str(exc), 400) from None
                result['result'] = performed
                async with self.lock:
                    if action == 'notifications.test' and command_id:
                        self.management._record_completion(command_id, 'ready', None, result=performed)
                        self._publish_changes(globals={'managementResults'})
                    receipt['result'] = performed
                    receipt['revision'] = self.state['revision']
                    if command_id:
                        self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), command_id))
                        self.db.commit()
            elif self.management is not None and fn == getattr(self.management, 'command', None) and len(values) > 4 and (values[4] or {}).get('continuation'):
                # The own-task boundary must be installed before its tool reply
                # can permit another native goal turn. No work is retired here.
                await fn(*values)
            else:
                kwargs = {'defer_publish': True} if defer_publish else {}
                task = self._task(self._guard(fn, values, kwargs))
                if fn == self._provision_workspace:
                    self.workspace_setup_tasks.add(task)
                    task.add_done_callback(self.workspace_setup_tasks.discard)
                if action.startswith("smartTools."):
                    self.smart_tool_tasks.add(task)
                    task.add_done_callback(self.smart_tool_tasks.discard)
                    self.smart_tool_requests[command_id] = task
                    task.add_done_callback(lambda finished, identity=command_id: self.smart_tool_requests.pop(identity, None))
        if action == 'conversation.send':
            if result.get('delivery') == 'accepted':
                saved = self.db.execute('SELECT receipt FROM commands WHERE id=?', (result['inputId'],)).fetchone()
                # Capture before returning to the HTTP task. Its later resumption
                # may follow a publication that this client never subscribed to.
                result['_deliveryStateRevision'] = (json.loads(saved[0]).get('_deliveryStateRevision') if saved else None) or self._state['revision']
        if action in {'question.answer', 'question.dismiss'}:result['result'] = self.questions.read('question.read', args)
        return {**result, **({'state': self.browser_state()} if include_state else {})}

    async def _provision_workspace(self, identity, reconcile=False):
        """Provisioning or awaited inspection updates facts, never selection/drafts."""
        from . import workspace_provisioning
        try:
            if reconcile:
                setup = await asyncio.to_thread(workspace_provisioning.reconcile, self.data_dir, identity)
            else:
                loop = asyncio.get_running_loop()
                def progress(value):
                    if self.closed:
                        return False
                    future = asyncio.run_coroutine_threadsafe(self._setup_progress(value), loop)
                    try:
                        future.result(timeout=30)
                    except TimeoutError:
                        future.cancel()
                        return False
                    return not self.closed
                setup = await asyncio.to_thread(workspace_provisioning.run, self.data_dir, identity, progress)
        except Exception:
            if reconcile:
                raise  # An acknowledged inspection must report its actual outcome.
            setup = workspace_provisioning.recover(self.data_dir, identity)
        await self._setup_progress(setup)
        return setup

    async def _setup_progress(self, setup):
        async with self.lock:
            scaffold_changed = False
            for workspace in self.state['workspaces']:
                if workspace.get('setupId') == setup['id']:
                    scaffold_changed = scaffold_changed or (setup.get('scaffolded') and not workspace.get('setup', {}).get('scaffolded'))
                    workspace['setup'] = setup
            if scaffold_changed:
                self.state['configurationRevision'] = self.state.get('configurationRevision', 0) + 1
                for key in list(self.state.get('draftDefaults', {})):
                    if json.loads(key)[0] == setup['path']:
                        self.state['draftDefaults'].pop(key, None)
            self._publish_changes(globals={'workspaces', 'configurationRevision', 'draftDefaults'})

    async def wait_smart_tool(self, identity, timeout=300):
        """Wait for the original admitted operation; disconnect never replays it."""
        task = self.smart_tool_requests.get(identity)
        if task:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except TimeoutError:
                pass
        return self.smart_tools.operation(identity) or {'id': identity, 'status': 'pending'}

    async def _regenerate_name(self, source, base):
        from .naming import commit_generated
        identity = source['id']
        active = True
        async def emit(kind, payload):
            # Naming preparation cannot turn a saved error into a new failed or
            # active conversation. Actual naming telemetry remains observable.
            if active and kind in {'runtime.status', 'runtime.error', 'session.naming'}:
                return
            await self.on_runtime_event(kind, payload)
        try:
            await self.runtime.start(source, emit, preserve_emit=True)
            candidate = await self.runtime.control(identity, 'session.naming', {})
            async with self.lock:
                session = self._session(identity, hydrate=False)
                # Preparation can be slow. Protect edits made after the click,
                # including edits before the naming model took its snapshot.
                accepted = commit_generated(self.data_dir, session, candidate, base=base, explicit=True)
                session['naming'] = {'status': 'ready' if accepted else 'conflict',
                    **({} if accepted else {'error': 'The name or Auto preference changed. Your newer choice was kept.'})}
                self._publish_changes(sessions={identity})
        except Exception as exc:
            async with self.lock:
                self._session(identity, hydrate=False)['naming'] = {'status': 'error', 'error': str(exc)}
                self._publish_changes(sessions={identity})
        finally:
            active = False

    async def _guard(self, fn, args, kwargs=None):
        try:
            await fn(*args, **(kwargs or {}))
        except Exception as exc:
            from .runtime import RuntimeOperationPending, RuntimeHostClosingError, RuntimePreparationStopped
            if isinstance(exc, RuntimeOperationPending) and exc.operation == 'send' and fn == self._send:
                # _send already published this input's uncertain delivery. A
                # missing acknowledgement does not terminate its live turn.
                return
            if isinstance(exc, RuntimePreparationStopped) or (
                    isinstance(exc, AppError) and isinstance(exc.__cause__, RuntimePreparationStopped)):
                return  # Deliberate user Stop is not an application failure.
            if (kwargs or {}).get('defer_publish'):
                # A failure outside the manager's effect/result handler must not
                # leave an accepted interactive call polling a queued receipt.
                async with self.lock:
                    operation = self.smart_tools.operation(args[2])
                    if operation and operation.get('status') in {'queued', 'running'}:
                        operation.update(status='interrupted', updatedAt=time.time(),
                                         error='No verified tool outcome was recorded. Work was not replayed.')
                        self.smart_tools.persist_operation(operation)
                        self._publish_smart_tool_update(defer_publish=True)
            if isinstance(exc, RuntimeHostClosingError):
                return  # Expected host retirement is not a failed conversation.
            sid = args[0].get("id") if args and isinstance(args[0], dict) else args[0] if args else None
            if fn in {self._stop, self._stop_local}:
                from .worker_diagnostics import diagnostic_reference
                await self._observe_stop('runtime.error', {'sessionId': sid, 'event': 'stop.failed',
                    'stopBoundary': args[1], 'errorType': type(exc).__name__, 'error': str(exc),
                    **diagnostic_reference(exc)}, args[2] if len(args) > 2 else None)
                return
            if isinstance(exc, AppError) and exc.code == 'session_busy':
                return  # The rejected admission already published its ownership state.
            from .runtime import SessionInUseError
            if isinstance(exc, SessionInUseError):
                await self.on_runtime_event('runtime.ownership', {'sessionId': sid, 'status': 'blocked', 'owner': exc.owner})
                return
            from .worker_diagnostics import diagnostic_reference
            await self.on_runtime_event("runtime.error", {"sessionId": sid, "error": str(exc), **diagnostic_reference(exc)})

    def adapter_for(self, session):
        from .participant_adapter import adapter_for
        return adapter_for(self, session)

    async def history_page(self, session_id, before, limit):
        await self.adapter_for(self._session(session_id, hydrate=False)).load_history_page(session_id, before, limit)

    async def _edit_current(self, source):
        edit = source['historyEdit']
        from .history_revision import apply_revision, receipt_path
        from .runtime import SessionInUseError
        try:
            from .session_store import capture_edit_context
            source['historyEditContextDigest'] = await asyncio.to_thread(capture_edit_context, self.data_dir, source)
            await self.runtime.start(source, self.on_runtime_event)
            from .history_revision import edit_source
            result = await self.runtime.control(source['id'], 'history.edit', {
                'source':edit_source(source),'messageId':edit['messageId'],'operationId':edit['operationId'],
                'text':edit['text'],'reply_context':edit.get('replyTo'),'attachments':edit['attachments'],
                'inputOrigin':edit.get('inputOrigin')})
            async with self.lock:
                current = self._session(source['id'])
                apply_revision(self, current, result)
                current['configurationBusy'] = False
                if (self.state['view'].get('messageEdit') or {}).get('messageId') == edit['messageId']:
                    self.state['view']['messageEdit'] = None
                self._publish_changes(sessions={source['id']}, globals={'view', 'canvasArtifacts', 'canvas'})
        except Exception as exc:
            async with self.lock:
                current = self._session(source['id'])
                path = receipt_path(self.data_dir, source.get('runtimeSessionId') or source['id'], edit['operationId'])
                try:
                    if path.exists():
                        saved = json.loads(path.read_text())
                        if saved.get('phase') == 'committed':
                            apply_revision(self, current, saved['result'], interrupted=True)
                except (OSError, ValueError, KeyError, TypeError):
                    pass  # Keep interrupted evidence; never guess or replay.
                current['configurationBusy'] = False
                current['historyEdit'].update(phase='error', error=str(exc))
                if isinstance(exc, SessionInUseError):
                    from .session_ownership import blocked
                    blocked(current, exc.owner)
                elif current['historyEdit'].get('applied'):
                    current['status'] = 'error'
                    current['error'] = 'The edit was saved but its response was not confirmed. No work was automatically replayed.'
                receipt = {'accepted':False,'error':str(exc),'status':409,'code':'session_busy' if isinstance(exc,SessionInUseError) else 'edit_failed'}
                self.db.execute('UPDATE commands SET receipt=? WHERE id=?',(json.dumps(receipt),edit['operationId']))
                self._publish_changes(sessions={source['id']}, globals={'view', 'canvasArtifacts', 'canvas'})
            raise AppError(str(exc),409,code=receipt['code']) from exc

    async def _check_delivery(self, sid, input_id):
        return await self.adapter_for(self._session(sid, hydrate=False)).check_delivery(sid, input_id)

    async def _check_native_delivery(self, sid, input_id):
        from .conversation_participants import native_execution_id
        from .message_delivery import find_message, receipt_delivery, receipt_mapping
        from .session_files import validate_id

        def native_identity_for(session):
            return native_execution_id(session) or session['id']

        def source_anchor(session):
            workspace = session.get('workspace')
            if not isinstance(workspace, str) or not workspace or not Path(workspace).is_absolute():
                return None  # Never infer a native source from the process directory.
            try:
                exec_id = native_identity_for(session)
                validate_id(exec_id)
            except (KeyError, ValueError):
                return None
            return (session.get('id'), workspace, exec_id)

        def saved_evidence(session):
            question = self.questions.for_input(sid, input_id)
            row = self.db.execute('SELECT receipt FROM commands WHERE id=?', (input_id,)).fetchone()
            receipt = receipt_mapping(row[0]) if row else None
            receipt_status = receipt_delivery(row[0], sid, input_id) if row else None
            conflict = receipt is not None and any(
                key in receipt and receipt[key] != value for key, value in (
                    ('sessionId', sid), ('inputId', input_id),
                    ('action', 'conversation.send'), ('commandAction', 'conversation.send')))
            message = find_message(session, input_id)
            if message is None and question is not None:
                message = {'delivery': question['delivery']}
            if message is None and receipt_status is not None:
                message = {'delivery': {'status': receipt_status}}
            if receipt_status is not None and not (message.get('steering') or
                    message.get('delivery', {}).get('status') in {'queued_for_update', 'held'}):
                steering = receipt.get('steering')
                if isinstance(steering, dict) and isinstance(steering.get('disposition'), str):
                    message = {'delivery': {'status': receipt_status}, 'steering': steering}
                elif steering:
                    conflict = True
                elif receipt_status in {'queued_for_update', 'held'}:
                    message = {'delivery': {'status': receipt_status}}
            status = message.get('delivery', {}).get('status', 'unknown') if message else (
                'unknown' if row else 'not_saved')
            protected = bool(message and message.get('steering')) or status in {'queued_for_update', 'held'}
            if not protected and (receipt_status == 'accepted' or
                    question is not None and question['delivery']['status'] == 'accepted'):
                status = 'accepted'
            # _delivery can reconcile a message with unreadable receipt bytes,
            # but must not rewrite a contradictory/incomplete receipt mapping.
            writable = row is None or receipt is None or receipt_status is not None
            return message, status, protected, conflict, writable

        def result(status, session, message=None):
            value = {'sessionId': sid, 'inputId': input_id, 'delivery': status,
                     'source': {'workspace': session.get('workspace') or None,
                                'nativeIdentity': native_identity_for(session)}}
            if message and message.get('steering'):
                return {**value, 'steering': copy.deepcopy(message['steering']),
                        'message': 'Steering status: ' + message['steering']['disposition'] + '. This correction is bound to its original run and was not sent again.'}
            if status in {'queued_for_update', 'held'}:
                return {**value, 'message': message['delivery'].get('reason') or 'Saved for delivery after the app update. Nothing has been sent yet.'}
            return {**value, 'message': {
                'accepted': 'Amplifier received this message. It was not sent again.',
                'sending': 'The original send is still in progress. Nothing was sent again.',
                'failed': 'The worker failed to start before this message was sent. Your saved message is available to retry.',
                'not_saved': 'Delivery could not be confirmed from saved evidence. This does not prove non-delivery. Checking does not resend it.',
            }.get(status, 'Delivery is still uncertain. Checking does not resend it. Sending again may repeat work if the earlier attempt ran.')}

        async with self.lock:
            from .cold_display import detached
            view = detached(self._session(sid, hydrate=False))
            # The native receipt probe needs identity, not a copy of the entire
            # transcript, execution tree and accumulated tool output.
            session = {key: view.get(key) for key in ('id', 'workspace', 'runtimeSessionId', 'nativeIdentity')}
            if view.get('participants') is not None:
                session['participants'] = copy.deepcopy(view['participants'])
            message, status, protected, conflict, _ = saved_evidence(view)
            message = copy.deepcopy(message)
        if protected:
            return result(status, session, message)
        if conflict:
            return result('unknown', session)
        anchor = source_anchor(session)
        runtime = self.runtime
        evidence = None
        # The canonical source, not a resident bubble or receipt, anchors this
        # read. Missing host evidence must not hide positive native evidence.
        if status != 'accepted' and anchor is not None and runtime and hasattr(runtime, 'delivery'):
            try:
                evidence = await runtime.delivery(session, input_id)
            except Exception:
                pass  # A failed probe cannot prove that the input was not delivered.
        async with self.lock:
            current = self._session(sid, hydrate=False)
            message, status, protected, conflict, writable = saved_evidence(current)
            if protected:
                return result(status, current, message)
            if conflict:
                return result('unknown', current)
            if (evidence == 'accepted' and anchor is not None
                    and source_anchor(current) == anchor and self.runtime is runtime):
                status = 'accepted'
            # Current positive evidence wins a late unknown probe. A source
            # change invalidates only the old probe, not a new exact receipt.
            # A native-only confirmation returns evidence; it invents no host
            # message, command receipt or delivery metadata.
            if status == 'accepted' and message is not None and writable:
                self._delivery(current, input_id, status)
                self._publish_changes(sessions={sid})
            return result(status, current, message)

    def _restore_unstarted_retry(self, current, session, input_id, before, detail):
        tree = current_execution(current)
        turn = execution_record(current, 'turns', {'id': input_id})
        if (current['status'] in {'working', 'starting', 'ready'} and tree.get('currentTurnId') == input_id
                and turn and not turn.get('generationId') and turn.get('phase') == 'running'
                and current.get('interruptionRevision') == session.get('interruptionRevision')
                and (current.get('collaborationGeneration') or {}).get('id') ==
                    (session.get('collaborationGeneration') or {}).get('id')):
            current['status'] = before['status']
            if before['error']:
                current['error'] = before['error']
            self._activity(current, before['status'], detail)
            if before['turn'] is None:
                tree['turns'].remove(turn)
                current['turnDurationHint'] = before['turnDurationHint']
            else:
                for key in ('phase', 'endedAt', 'retriedAt', 'runtimeOwnerId', 'generationId'):
                    if key in before['turn']:
                        turn[key] = before['turn'][key]
                    else:
                        turn.pop(key, None)
            tree['currentTurnId'] = before['currentTurnId']

    async def _retry_message(self, session, text, input_id, before):
        from .message_delivery import find_message, receipt_delivery
        from .update_drain import UpdateDeferred
        adapter = self.adapter_for(session)
        try:
            result = await self._send(session, text, input_id, preserve_draft=True, retry=True,
                                      known_undelivered=before['delivery'] == 'failed')
        except UpdateDeferred:
            # This retry never reached the transport. Its original admission may still be uncertain.
            waiting = True
        except AppError as exc:
            await adapter.on_retry_error(session, input_id, before, exc)
        else:
            retry_result = adapter.interpret_retry_result(result)
            if retry_result is not None:
                return retry_result
            waiting = False
        async with self.lock:
            current = self._session(session['id'], hydrate=False)
            if waiting:
                saved = self.db.execute('SELECT receipt FROM commands WHERE id=?', (input_id,)).fetchone()
                status = (find_message(current, input_id) or {}).get('delivery', {}).get('status')
                confirmed = status == 'accepted' or (saved and receipt_delivery(saved[0], current['id'], input_id) == 'accepted')
                delivery = 'accepted' if confirmed else before['delivery']
                self._delivery(current, input_id, delivery)
                waiting = not confirmed
            self._restore_unstarted_retry(current, session, input_id, before,
                'Retry after the app update finishes.' if waiting
                else 'Delivery confirmed. Amplifier already received this message.')
            self._publish_changes(sessions={session['id']})
        if waiting:
            raise AppError('The app is updating. Retry your saved message after the update finishes.', 409,
                           code='retry_waiting_for_update',
                           receipt={'delivery': delivery, 'inputId': input_id, 'sessionId': session['id']})
        return {'delivery': 'accepted', 'resent': False}

    def _delivery(self, session, input_id, status):
        from .message_delivery import receipt_mapping
        # Question command IDs differ from their immutable answer input IDs.
        # Reconcile their canonical record even after its message left the view.
        if status == 'accepted' and (questions := getattr(self, 'questions', None)):
            questions.accept_delivery(session['id'], input_id)
        else:
            self.adapter_for(session).on_delivery_status(session, input_id, status)
        message = next((row for row in session['messages'] if row.get('inputId') == input_id and row.get('role') == 'user'), None)
        row = self.db.execute('SELECT receipt FROM commands WHERE id=?', (input_id,)).fetchone()
        parsed_receipt = receipt_mapping(row[0]) if row else None
        receipt = parsed_receipt if parsed_receipt is not None else {}
        message_bound = message is not None and 'delivery' in message
        # Voice delegation has no separate user bubble. Only its saved exact
        # input/session binding permits a receipt update without that message.
        receipt_bound = receipt.get('inputId') == input_id and receipt.get('sessionId') == session['id']
        if not message_bound and not receipt_bound:
            return
        if status in {'unknown', 'failed'} and (receipt.get('delivery') == 'accepted' or
                message_bound and message['delivery'].get('status') == 'accepted'):
            return
        if status == 'unknown' and (receipt.get('delivery') == 'failed' or
                message_bound and message['delivery'].get('status') == 'failed'):
            return  # A racing timeout cannot erase an explicit pre-input rejection.
        if message_bound:
            if status == 'accepted':
                # Publish acceptance and consumption together: the browser may
                # retire its outbox before the awaited send RPC returns.
                self.clients.consume_attachments(session, message.get('attachments', []))
            message['delivery'] = {'status':status}
            if status == 'accepted' and isinstance(message.get('nativeDelivery'), dict):
                message['nativeDelivery'] = {'status': 'accepted'}
            if status in {'accepted', 'failed', 'unknown'}:
                self._post_disposition(session, message, 'accepted' if status == 'accepted' else 'retained')
                if message.get('navigationPost'):
                    receipt['navigationPost'] = copy.deepcopy(message['navigationPost'])
        # Exact runtime evidence can reconcile the bound message, but does not
        # authorize replacing malformed command evidence with an invented receipt.
        if row and parsed_receipt is not None and parsed_receipt.get('commandAction') != 'coordination.send':
            if status == 'accepted' and message_bound:
                # Acceptance/consumption and this receipt commit in the next
                # synchronous owned publication under the service lock. Keep
                # that exact observation for a lost-response replay, including
                # early acceptance while the send RPC is still outstanding.
                receipt.setdefault('_deliveryStateRevision', self._state['revision'] + 1)
            if status == 'accepted' and isinstance(receipt.get('nativeDelivery'), dict):
                receipt['nativeDelivery'] = {'status': 'accepted'}
            if status == 'accepted' and receipt.get('code') == 'worker_startup_failed':
                receipt['accepted'] = True
                for key in ('error', 'status', 'code', 'receipt'):
                    receipt.pop(key, None)
            self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps({**receipt, 'delivery':status}), input_id))
            if handoffs := getattr(self, "handoffs", None):
                handoffs.observe_delivery(input_id)

    def _post_disposition(self, session, message, disposition):
        from .chat_navigation import finish_human_post
        from .message_delivery import receipt_mapping
        finish_human_post(session, message, disposition)
        if not message or not message.get('navigationPost'):
            return
        row = self.db.execute('SELECT receipt FROM commands WHERE id=?', (message['inputId'],)).fetchone()
        if row:
            receipt = receipt_mapping(row[0])
            if receipt is None:
                return
            receipt['navigationPost'] = copy.deepcopy(message['navigationPost'])
            self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), message['inputId']))

    def _native_status(self, session):
        from .conversation_participants import native_participant_status
        return native_participant_status(session)

    def _set_native_status(self, session, status):
        from .conversation_participants import is_mixed_conversation, set_native_participant_status
        if is_mixed_conversation(session):
            set_native_participant_status(session, status)
            self.external_conversations.shared._status(session)
        else:
            session['status'] = status

    async def _send(self, session, text, input_id, previous_activity=None, preserve_draft=False, retry=False, known_undelivered=False):
        return await self.adapter_for(session).send(
            session, text, input_id, previous_activity=previous_activity,
            preserve_draft=preserve_draft, retry=retry, known_undelivered=known_undelivered,
        )

    async def _send_native(self, session, text, input_id, previous_activity=None, preserve_draft=False, retry=False, known_undelivered=False, *, runtime_text=None):
        if not self.runtime:
            raise AppError("The Amplifier runtime is unavailable.")
        from .message_delivery import find_message, receipt_delivery
        from .update_drain import UpdateDeferred, held, defer_send
        original = find_message(session, input_id) or {}
        if not retry and held(self) and not original.get('steering'):
            from .update_drain import input_gate
            try:
                input_gate(self, session['id'], input_id)
            except UpdateDeferred:
                return await defer_send(self, session['id'], input_id, preserve_draft)
        if original.get('steering'):
            from .conversation_steering import send
            return await send(self, session, text, input_id, preserve_draft)
        previous_error_at = session.get('errorAt')
        from .runtime import RuntimeManager, RuntimeOperationPending, RuntimePreparationStopped, RuntimeStartupError, SessionInUseError, RuntimeHostClosingError
        from .message_delivery import execution_boundary
        # Dispatch passes a snapshot; retain the existing resident delivery
        # object as this attempt's token. A retry replaces it, even when its
        # input ID and public status remain identical.
        sid, runtime = session['id'], self.runtime
        resident = self._session(sid, hydrate=False)
        pending_message = find_message(resident, input_id)
        delivery_attempt = pending_message.get('delivery') if pending_message else None
        boundary = execution_boundary(session)
        source_keys = ('workspace', 'workingDirectory', 'executionRevision', 'runtimeSessionId', 'nativeIdentity')
        source = tuple(session.get(key) for key in source_keys)
        prior_generation = (session.get('collaborationGeneration') or {}).get('id')
        captured_current = (execution_boundary(resident) == boundary
                            and (resident.get('collaborationGeneration') or {}).get('id') == prior_generation
                            and (pending_message or {}).get('delivery') == original.get('delivery'))
        prior_turn = execution_record(resident, 'turns', {'id': input_id})
        retry_marker = (prior_turn or {}).get('retriedAt')
        owner = preparation = None
        owner_id = preparation_id = None
        replaced_owner = False

        def observe_send_owner():
            nonlocal owner, preparation, owner_id, preparation_id, replaced_owner
            row = getattr(runtime, 'workers', {}).get(sid)
            preparing = getattr(runtime, '_preparations', {}).get(sid)
            if row is not None:
                if owner is None:
                    owner, owner_id = row, row.get('runtimeOwnerId')
                elif row is not owner or row.get('runtimeOwnerId') != owner_id:
                    retirement = owner.get('retirement_task')
                    # This invocation can retire an idle process before creating
                    # its worker. Only the confirmed retirement and the new
                    # registration-before-readiness boundary allow that move.
                    if (row is not owner and retirement is not None and retirement.done()
                            and not retirement.cancelled() and retirement.exception() is None
                            and retirement.result() is True and owner.get('executionEnded')
                            and owner.get('process') is not None
                            and owner['process'].returncode is not None
                            and row.get('ready') is not None and not row['ready'].done()):
                        owner, owner_id = row, row.get('runtimeOwnerId')
                    else:
                        replaced_owner = True
            if preparing is not None:
                if preparation is None:
                    preparation, preparation_id = preparing, preparing.get('runtimeOwnerId')
                elif preparing is not preparation or preparing.get('runtimeOwnerId') != preparation_id:
                    replaced_owner = True

        observe_send_owner()

        async def reconcile_shutdown():
            async with self.lock:
                current = self._session(sid, hydrate=False)
                message = find_message(current, input_id)
                row = getattr(runtime, 'workers', {}).get(sid)
                preparing = getattr(runtime, '_preparations', {}).get(sid)
                turn = execution_record(current, 'turns', {'id': input_id})
                generation = (current.get('collaborationGeneration') or {}).get('id')
                if (not self.closed or not captured_current or self.runtime is not runtime or replaced_owner
                        or pending_message is None or message is not pending_message
                        or not isinstance(delivery_attempt, dict)
                        or delivery_attempt.get('status') != 'sending'
                        or message.get('delivery') is not delivery_attempt
                        or message.get('id') != original.get('id')
                        or execution_boundary(current) != boundary
                        or tuple(current.get(key) for key in source_keys) != source
                        or (turn or {}).get('retriedAt') != retry_marker
                        or row is not None and (row is not owner or row.get('runtimeOwnerId') != owner_id)
                        or preparing is not None and (preparing is not preparation
                                                     or preparing.get('runtimeOwnerId') != preparation_id)):
                    return
                # A generation may begin during this send. It belongs here only
                # with exact input/owner attribution. Its execution and partial
                # response still settle through the native owner's exit event.
                if generation != prior_generation and not (
                        turn and turn.get('generationId') == generation
                        and owner_id and turn.get('runtimeOwnerId') == owner_id):
                    return
                self._delivery(current, input_id, 'unknown')
                # Retry admission reopens an app turn before native execution.
                # Settle only that exact unbound turn, not a native generation
                # or any other work. Reload must not be its first reconciliation.
                if (retry and turn is prior_turn and turn is not None
                        and current_execution(current).get('currentTurnId') == input_id
                        and not turn.get('generationId') and not turn.get('runtimeOwnerId')
                        and turn.get('phase') == 'running'):
                    turn.update(phase='interrupted', endedAt=time.time())
                # A previously dismissed failure belongs to the earlier input.
                # Only the confirmed shutdown of this new attempt can replace it.
                prior_failure = session.get('failure') or {}
                if (not (turn or {}).get('generationId') and prior_failure
                        and current.get('status') in {'working', 'starting', 'ready'}
                        and current.get('interruptionRevision', 0) == session.get('interruptionRevision', 0)
                        and current.get('errorAt') == previous_error_at and current.get('failure') == prior_failure
                        and prior_failure.get('category') not in {'computer_capture_stop', 'content_filter'}):
                    summary = 'The app closed before message delivery could be confirmed.'
                    current.update(status='interrupted', error=summary, errorAt=time.time())
                    current['failure'] = {'category': 'execution_interrupted', 'summary': summary,
                        'errorType': 'ExecutionInterrupted', 'recordedAt': current['errorAt'],
                        'guidance': 'Check the saved message before sending it again.'}
                if (not (turn or {}).get('generationId') and not current.get('error')
                        and not current.get('failure')
                        and current['status'] in {'working', 'starting', 'ready'}):
                    current['status'] = 'interrupted'
                    self._activity(current, 'interrupted',
                                   'The app closed before message delivery could be confirmed. Nothing was sent again.')
                self._publish_changes(sessions={sid}, globals={'view'})

        try:
            session.setdefault('surfaceInputs', {}).setdefault(input_id, self.surface_context.bind_input(session['id']))
            sender = self.runtime.retry if retry else self.runtime.send
            # The native manager invokes this existing host-only callback after
            # registering a newly created owner as well as before submission.
            question_guard = None
            if original.get('questionId') and not retry and not session.get('fileAccessPending'):
                from .next_message_configuration import guard_for
                question_guard = guard_for(self, session, frozen=True)
            def admission_check():
                observe_send_owner()
                if question_guard:
                    question_guard()
                if original.get('handoffOrigin'):
                    self.handoffs.input_guard(sid, input_id)
            admission = ({'admission_check': admission_check}
                         if isinstance(runtime, RuntimeManager) or original.get('handoffOrigin') else {})
            prompt_text = runtime_text if runtime_text is not None else text
            send_result = await sender(session, prompt_text, input_id, self.on_runtime_event, **admission)
        except UpdateDeferred:
            if retry:
                raise
            return await defer_send(self, session['id'], input_id, preserve_draft)
        except RuntimeHostClosingError:
            await reconcile_shutdown()
            raise
        except asyncio.CancelledError as cancellation:
            if self.closed:
                try:
                    await reconcile_shutdown()
                except (Exception, asyncio.CancelledError) as reconciliation_error:
                    cancellation.add_note('Shutdown input reconciliation was not confirmed; inspect the retained error.')
                    logging.getLogger(__name__).warning(
                        'Shutdown input reconciliation failed; preserving caller cancellation.', exc_info=True)
                    raise cancellation from reconciliation_error
            raise
        except RuntimeOperationPending:
            async with self.lock:
                self._delivery(self._session(session['id'], hydrate=False), input_id, 'unknown')
                self._publish_changes(sessions={session['id']}, globals={'view'})
            # A missing acknowledgement is not a failed turn. Keep the saved
            # input and live work; the exact late receipt can reconcile delivery.
            raise
        except RuntimeStartupError as exc:
            # A failed retry says nothing about whether an earlier attempt ran.
            # Preserve proven non-delivery, but never erase prior uncertainty.
            delivery = 'unknown' if retry and not known_undelivered else 'failed'
            startup_message = str(exc)
            message = startup_message + (' Earlier delivery is still uncertain; checking does not resend it.' if delivery == 'unknown' else ' Your message has been saved.')
            receipt = {'delivery': delivery, 'inputId': input_id, 'sessionId': session['id']}
            async with self.lock:
                current = self._session(session['id'], hydrate=False)
                # The worker may already have published a specific startup
                # error or the location of its private stderr log. Preserve
                # that public detail, but never reuse an earlier attempt's
                # error or expose the exception chain / stderr itself.
                if (current.get('error') and current.get('errorAt') != previous_error_at
                        and current['error'] != startup_message):
                    message += '\n\n' + current['error']
                self._delivery(current, input_id, delivery)
                if not retry:
                    post = (find_message(current, input_id) or {}).get('navigationPost')
                    saved = {'accepted': False, 'status': 503, 'code': 'worker_startup_failed',
                             'error': message, 'receipt': receipt, **receipt,
                             **({'navigationPost': copy.deepcopy(post)} if post else {})}
                    if original.get('handoffOrigin'):
                        saved.update(handoffOrigin=original['handoffOrigin'], actor=original['inputActor'])
                    self.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(saved), input_id))
                self._publish_changes(sessions={session['id']}, globals={'view'})
            if not isinstance(exc, RuntimePreparationStopped):
                from .worker_diagnostics import diagnostic_reference
                from .session_health import startup_failure_details
                await self.on_runtime_event('runtime.error', {
                    'sessionId': session['id'], 'error': message, 'errorType': 'RuntimeStartupError',
                    'phase': 'worker_startup', 'inputId': input_id,
                    **startup_failure_details(vars(exc)),
                    **({'moduleFailures': exc.failures} if getattr(exc, 'failures', None) else {}),
                    **diagnostic_reference(exc),
                })
            raise AppError(message, 503, code='worker_startup_failed', receipt=receipt) from exc
        except SessionInUseError as exc:
            if retry:
                async with self.lock:
                    current = self._session(session['id'], hydrate=False)
                    self._delivery(current, input_id, 'unknown')
                    from .session_ownership import blocked
                    from .execution import finish
                    blocked(current, exc.owner)
                    finish(current, 'stopped')
                    self._activity(current, 'stopped', 'Resend was not admitted. This conversation is owned elsewhere.')
                    self._publish_changes(sessions={session['id']}, globals={'view'})
                raise AppError('This conversation is owned elsewhere. Continue here before resending.', 409, code='session_busy') from exc
            async with self.lock:
                current = self._session(session["id"], hydrate=False)
                rejected = find_message(current, input_id)
                if (rejected and rejected.get('navigationPost') and
                        rejected.get('delivery', {}).get('status') == 'accepted'):
                    # Exact positive input evidence wins a contradictory late
                    # transport refusal; it cannot erase an admitted human post.
                    self._clear_sent_draft(current, rejected, text, preserve_draft)
                    self._publish_changes(sessions={session['id']}, globals={'view'})
                    return {'accepted': True, 'delivery': 'accepted', 'duplicate': True}
                from .conversation_participants import is_mixed_conversation
                mixed_broadcast = (
                    is_mixed_conversation(current)
                    and rejected is not None
                    and 'roomSequence' in rejected
                    and rejected.get('recipientAgentId') is None
                )
                if mixed_broadcast:
                    self._delivery(current, input_id, 'failed')
                else:
                    self._post_disposition(current, rejected, 'rejected')
                    current["messages"] = [
                        row for row in current["messages"] if row.get("inputId") != input_id
                    ]
                    if not (rejected or {}).get('navigationPost') and previous_activity is not None and current.get('recentActivityAt') == session.get('recentActivityAt'):
                        current['recentActivityAt'] = previous_activity
                        current.pop('navigationActivityPending', None)
                execution = current.get("execution", {})
                execution["turns"] = [
                    row for row in execution.get("turns", []) if row.get("id") != input_id
                ]
                if execution.get("currentTurnId") == input_id:
                    execution["currentTurnId"] = (
                        execution["turns"][-1]["id"] if execution["turns"] else None
                    )
                from .session_ownership import blocked
                blocked(current, exc.owner)
                if is_mixed_conversation(current):
                    self._set_native_status(current, 'idle')
                self.db.execute("UPDATE commands SET receipt=? WHERE id=?", (
                    json.dumps({"accepted": False, "error": str(exc), "status": 409, "code": "session_busy",
                                'sessionId': current['id'], 'inputId': input_id,
                                **({'navigationPost': copy.deepcopy(rejected['navigationPost'])}
                                   if rejected and rejected.get('navigationPost') else {})}), input_id))
                self._publish_changes(sessions={session['id']}, globals={'view'})
            raise AppError(str(exc), 409, code="session_busy") from exc
        except Exception:
            async with self.lock:
                current = self._session(session['id'], hydrate=False)
                self._delivery(current, input_id, 'unknown')
                needs_error = self._native_status(current) != 'error'
                self._publish_changes(sessions={session['id']}, globals={'view'})
            if needs_error:
                await self.on_runtime_event('runtime.error', {
                    'sessionId': session['id'],
                    'error': 'Message delivery could not be confirmed. The conversation worker is unavailable. Work was not automatically replayed.',
                })
            raise
        with measure(self, 'input.delivery.publish', session_id=session['id']):
            async with self.lock:
                current = self._session(session["id"], hydrate=False)
                observed = find_message(current, input_id) or {}
                if observed.get('steering'):
                    # Inbox admission cannot erase an earlier native
                    # pending/applied/held/unknown observation.
                    send_result = {**(send_result if isinstance(send_result, dict) else {}), 'delivery': observed['delivery']['status'],
                                   'steering': copy.deepcopy(observed['steering'])}
                else:
                    delivery = ('failed' if isinstance(send_result, dict) and send_result.get('accepted') is False
                                and send_result.get('effect') == 'none' else 'accepted')
                    self._delivery(current, input_id, delivery)
                    message = find_message(current, input_id) or {}
                    if 'delivery' in message:
                        delivery = message['delivery']['status']
                    else:
                        # A voice delegation or a worker spawn has no bubble with a
                        # delivery. _delivery saved the status in the exact command
                        # receipt; read it from there.
                        row = self.db.execute('SELECT receipt FROM commands WHERE id=?', (input_id,)).fetchone()
                        delivery = (receipt_delivery(row[0], current['id'], input_id) if row else None) or delivery
                    send_result = {**(send_result if isinstance(send_result, dict) else {}), 'delivery': delivery}
                sent = next((row for row in session["messages"] if row.get("inputId") == input_id), {})
                self._clear_sent_draft(current, sent, text, preserve_draft)
                current.pop("lockOwner", None)
                # A bound client's draft/reply/attachments are saved by clients.save,
                # not the shared legacy view. Delivery changes only this owner unless
                # the existing save guard finds changed status/navigation/attention.
                self._publish_changes(sessions={session['id']}, detail_only=True,
                                      globals={'view'} if self.clients.record() is None else ())
                self._maybe_refresh_settled_configuration(current, input_id)
        return send_result

    def _maybe_refresh_settled_configuration(self, session, input_id):
        """Trigger a deferred configuration refresh if this exact input's generation already finished idle."""
        gen = session.get('collaborationGeneration') or {}
        if (session.get('configurationPending') and session.get('status') == 'idle'
                and gen.get('terminal') and input_id in gen.get('inputIds', ())):
            self._task(self.refresh_configuration(session['id']))

    def _clear_sent_draft(self, current, sent, text, preserve_draft):
        attached = {row['id'] for row in sent.get('attachments', [])}
        draft_attachments = self.clients.attachments(current)
        draft_attachments[:] = [row for row in draft_attachments if row['id'] not in attached]
        client = self.clients.record()
        if client is not None:
            quote = sent.get('replyTo')
            if quote and quote.get('id') and client.get('messageReplies', {}).get(current['id'], {}).get('id') == quote['id']:
                client['messageReplies'].pop(current['id'], None)
                if client.get('selectedSessionId') == current['id']:
                    client['view']['messageReply'] = None
            if not preserve_draft and client.get('drafts', {}).get(current['id'], '').strip() == text.strip():
                self.clients.draft(current['id'], '')
        elif (not preserve_draft and self.state['selectedSessionId'] == current['id']
                and self.state['view'].get('draft', '').strip() == text.strip()):
            self.state['view']['draft'] = ''
        if not preserve_draft and current.get('draft', '').strip() == text.strip():
            current['draft'] = ''

    async def _end_call(self, call, origin="ui", caller=None):
        if getattr(self.voice_service, 'call', None) is not call:
            return
        # Never pause the agent's own call.end turn on the same session; preserve caller authority otherwise.
        pause_active_work = not (origin not in {"ui", "user"} and caller == getattr(call, "session_id", None))
        try:
            await self.voice_service.end(
                call.id,
                attempt_id=getattr(call, 'attempt_id', None),
                expected_call=call,
                pause_active_work=pause_active_work,
                pause_origin=origin,
                pause_caller=caller,
            )
        except Exception as exc:
            if getattr(self.voice_service, 'call', None) is call:
                await self.set_voice_status({"status": "error", "id": call.id, "error": str(exc)})

    def _capture_stop_guard(self, session, boundary):
        """This admitted Stop may outlive saved, but never admitted, peer input."""
        from .collaboration import PROTOCOL
        runtime, sid = self.runtime, session['id']
        interruption = copy.deepcopy(session['lastInterruption'])
        generation = session.get('collaborationGeneration') or {}
        generation_key = (generation.get('id'), generation.get('interruptionRevision'))
        generation_inputs = tuple(generation.get('inputIds', ()))
        worker = getattr(runtime, 'workers', {}).get(sid)
        worker_key = ((worker or {}).get('runtimeOwnerId'), (worker or {}).get('inputId'))
        preparation = getattr(runtime, '_preparations', {}).get(sid)
        preparation_owner = (preparation or {}).get('runtimeOwnerId')
        from .conversation_participants import LOCAL_PARTICIPANT_ID, is_mixed_conversation
        mixed = is_mixed_conversation(session)

        def _is_native_user_message(row):
            if row.get('role') != 'user':
                return False
            if mixed and row.get('recipientAgentId') not in {None, LOCAL_PARTICIPANT_ID}:
                return False
            return True

        # Reader delivery can lag submission. Input already saved when this
        # Stop was admitted still belongs to its original owner; observing that
        # delivery later must not cancel the interruption of that same work.
        saved_inputs = frozenset(message['inputId'] for message in session.get('messages', ())
                                 if _is_native_user_message(message)
                                 and isinstance(message.get('inputId'), str))
        delivery_inputs = saved_inputs if worker_key[0] or preparation_owner else frozenset()
        last_input = next((row for row in reversed(session.get('messages', ()))
                           if _is_native_user_message(row)), None)
        last_message_id = (last_input or {}).get('id')
        last_input_id = (last_input or {}).get('inputId')

        def saved_delivery(identity):
            return isinstance(identity, str) and identity in delivery_inputs

        def current():
            target = self._session(sid, hydrate=False)
            active = target.get('collaborationGeneration') or {}
            active_inputs = tuple(active.get('inputIds', ()))
            row = getattr(runtime, 'workers', {}).get(sid)
            preparing = getattr(runtime, '_preparations', {}).get(sid)
            if (self.runtime is not runtime
                    or target.get('interruptionRevision', 0) != boundary['interruptionRevision']
                    or any((target.get('lastInterruption') or {}).get(key) != interruption.get(key)
                           for key in ('commandId', 'at'))
                    or (active.get('id'), active.get('interruptionRevision')) != generation_key
                    or active_inputs[:len(generation_inputs)] != generation_inputs
                    or any(not saved_delivery(identity) for identity in active_inputs[len(generation_inputs):])
                    or preparing is not None and preparing is not preparation
                    or preparing is not None and preparing.get('runtimeOwnerId') != preparation_owner
                    or row is worker and row is not None
                    and (row.get('runtimeOwnerId') != worker_key[0]
                         or row.get('inputId') != worker_key[1] and not saved_delivery(row.get('inputId')))
                    or row is not None and row is not worker
                    and not (worker is None and preparation_owner
                             and row.get('runtimeOwnerId') == preparation_owner
                             and (row.get('inputId') is None or saved_delivery(row.get('inputId'))))):
                return False
            # Inspect every intervening user input. A newer human input followed
            # by a queued peer must not conceal the human's execution boundary.
            for message in reversed(target.get('messages', ())):
                if not _is_native_user_message(message):
                    continue
                if last_input is not None and (
                        message.get('id') == last_message_id if last_message_id
                        else message is last_input):
                    return message.get('inputId') == last_input_id
                identity = message.get('inputId')
                if message.get('inputOrigin') != 'peer' or not identity:
                    return False
                try:
                    receipt = self.collaboration.receipt(identity)
                except (AppError, ValueError, KeyError, AttributeError):
                    return False
                if (not isinstance(receipt, dict)
                        or receipt.get('commandAction') != 'coordination.send'
                        or receipt.get('protocol') != PROTOCOL
                        or receipt.get('inputId') != identity or receipt.get('requestId') != identity
                        or receipt.get('messageId') != message.get('id')
                        or not isinstance(receipt.get('target'), dict)
                        or receipt.get('target', {}).get('sessionId') != sid
                        or receipt.get('interruptionRevision') != boundary['interruptionRevision']
                        or receipt.get('mode') != 'queue'
                        or not isinstance(receipt.get('delivery'), str)
                        or receipt.get('delivery') not in {'queued', 'suppressed', 'expired'}
                        or any(key in receipt for key in
                               ('admittedAt', 'admissionOrder', 'admission', 'steering',
                                'targetGenerationId', 'humanResume', 'resumeHandoff'))):
                    return False
            return last_input is None
        return current

    async def _observe_stop(self, kind, payload, current):
        # Preserve the two-argument event sink and execution-observer chain.
        # This task-local binding is not serializable worker/event authority.
        token = _STOP_OBSERVATION.set((self, asyncio.current_task(), kind, payload, current))
        try:
            await self.on_runtime_event(kind, payload)
        finally:
            _STOP_OBSERVATION.reset(token)

    async def _stop(self, sid, boundary=None, current=None):
        if current is not None and not current():
            try:
                session = self._session(sid, hydrate=False)
            except AppError:
                return
            if self.adapter_for(session).shared:
                rev = boundary.get('interruptionRevision') if isinstance(boundary, dict) else None
                await self.external_conversations.stop(sid, interruption_revision=rev)
            return
        return await self.adapter_for(self._session(sid, hydrate=False)).stop(sid, boundary=boundary, current=current)

    async def _stop_local(self, sid, boundary=None, current=None):
        if current is not None and not current():
            return
        return await self._stop_native(sid, boundary=boundary, current=current)

    async def _stop_native(self, sid, boundary=None, current=None):
        # The Stop revision is already durable. Release invalidated inbox slots
        # even while the actual worker interruption is slow or unavailable.
        await self.collaboration.drain(sid)
        if current is not None and not current():
            return
        if self.runtime:
            await asyncio.gather(self.computers.interrupt(sid), self.runtime.stop(sid))
            cancel_suspended = getattr(self.runtime, 'cancel_suspended', None)
            if callable(cancel_suspended) and (current is None or current()):
                await cancel_suspended(self._session(sid, hydrate=False), current=current)
        else:
            await self.computers.interrupt(sid)
        await self._observe_stop("runtime.status", {"sessionId": sid, "status": "stopped",
            **({'stopBoundary': boundary} if boundary is not None else {})}, current)
        # Once the exact Stop has settled, ordinary queued input can be examined
        # by the existing stopped-recipient guard, never admitted to unstick it.
        if (current is None or current()) and self._native_status(self._session(sid, hydrate=False)) == 'stopped':
            await self.collaboration.drain(sid)

    async def record_voice_usage(self,session_id,call_id,response_id,model,usage,phase='completed', *, transfer_id=None):
        from .voice_usage import normalize_voice_usage
        async with self.lock:
            try:session=self._session(session_id, hydrate=False)
            except AppError:return
            self._check_voice_owner(session['id'], transfer_id)
            identity='voice:'+call_id+':'+response_id
            tree=current_execution(session)
            existing=execution_record(session, 'nodes', {'id': identity})
            # Live duration updates replace one session receipt. Completion is
            # authoritative; a delayed running update cannot reopen it.
            if existing and existing.get('phase') == 'completed' and phase != 'completed':
                return
            normalized=normalize_voice_usage(usage)
            if response_id != 'session' and phase == 'incomplete' and existing:
                # A lost response.done can still leave observed token/cost
                # evidence. Missing fields are not a report of zero usage.
                previous_usage=existing.get('usage', {})
                supplied={key:value for key,value in normalized.items()
                          if key != 'costType' or 'costUsd' in normalized}
                normalized={**previous_usage,**supplied}
                normalized.setdefault('costType','unavailable')
            if response_id == 'session':
                final_duration_reported=phase == 'completed' and 'voiceSeconds' in normalized
                previous_usage=(existing or {}).get('usage', {})
                if 'voiceSeconds' not in normalized and 'voiceSeconds' in previous_usage:
                    normalized['voiceSeconds']=previous_usage['voiceSeconds']
                if phase != 'completed' and 'voiceSeconds' in previous_usage and 'voiceSeconds' in normalized:
                    normalized['voiceSeconds']=max(previous_usage['voiceSeconds'], normalized['voiceSeconds'])
                normalized['usageFinalized']=final_duration_reported
                normalized['usageStatus']='final' if final_duration_reported else 'running' if phase == 'running' else 'incomplete'
            if response_id != 'session' and (existing is None or existing.get('phase') != phase):
                from .chat_navigation import touch_independent_activity
                touch_independent_activity(session)
            turn_id=('voice:'+call_id) if response_id=='session' else existing.get('turnId') if existing else tree.get('currentTurnId')
            if not turn_id:turn_id='voice:'+call_id
            if execution_record(session, 'turns', {'id': turn_id}) is None:
                previous=tree.get('currentTurnId')
                ensure_turn(session,turn_id,'Voice call · session usage' if response_id=='session' else 'Voice call')
                current_execution(session)['currentTurnId']=previous
            if turn_id == 'voice:'+call_id:
                for turn in current_execution(session)['turns']:
                    if turn['id'] == turn_id:
                        turn['lifecycle'] = 'voice'
            ingest_execution(session,{'id':identity,'turnId':turn_id,'sessionId':session_id,'rootSessionId':session_id,
                'kind':'llm','phase':phase,'label':model+' · voice','provider':'OpenAI voice','model':model,'lifecycle':'voice',
                'startedAt':existing.get('startedAt',time.time()) if existing else time.time(),
                'usage':normalized,
                **({'endedAt':time.time()} if phase in {'completed','incomplete'} else {})})
            if phase in {'completed','incomplete'} and session.get('status') not in {'working', 'starting', 'running', 'stopping'}:
                from .chat_navigation import settle_activity
                settle_activity(session)
            if phase in {'completed','incomplete'} and turn_id == 'voice:'+call_id:
                for turn in current_execution(session)['turns']:
                    if turn['id']==turn_id:turn.update(phase=phase,endedAt=time.time())
            self._publish_changes(sessions={session['id']})

    async def _takeover(self, session):
        from .runtime import SessionInUseError
        try:
            await self.runtime.takeover(session, self.on_runtime_event, session.get('lockOwner'))
            await self.history.load(session['id'], canonical=True)
            async with self.lock:
                current = self._session(session['id'])
                current.pop('lockOwner', None)
                current.pop('error', None)
                current['ownership'] = {'status': 'available'}
                current['status'] = 'ready'
                self._publish_changes(sessions={session['id']})
        except Exception as exc:
            async with self.lock:
                current = self._session(session['id'])
                if isinstance(exc, SessionInUseError):
                    from .session_ownership import blocked
                    blocked(current, exc.owner, detail=str(exc))
                else:
                    # Failure does not establish ownership. Keep the shared
                    # read-only gate until an explicit retry succeeds.
                    current['ownership'] = {'status': 'blocked', 'reason': 'takeover-failed', 'detail': str(exc)}
                    current.update(status='error', error=str(exc))
                self._publish_changes(sessions={session['id']})

    def _refresh_receipts(self, session):
        """Read only hot decision fields; cold transcripts are never hydrated."""
        approvals = dict.get(session, 'approvals') or ()
        if not (approvals or dict.get(session, 'questions') or dict.get(session, '_receiptWatch')):
            return
        automatic = [row['id'] for row in approvals if self._settles_automatically(session, row)]
        if automatic:
            session['_autoSettling'] = automatic
        else:
            session.pop('_autoSettling', None)
        from .input_status import refresh
        if refresh(session):
            # Open historical windows re-read their rows on this revision.
            session['messageAnnotationRevision'] = session.get('messageAnnotationRevision', 0) + 1

    def _settles_automatically(self, session, approval):
        """Whether Full access, not a person, resolves this pending approval."""
        access = getattr(self, 'access_mode', None)
        if (access is None or approval.get('status') not in (None, 'pending')
                or approval.get('requiresHuman') or approval.get('deliveryError')):
            return False
        if access.full(session):
            return True
        if approval.get('source') != 'external':
            return False
        waiter = self.external_conversations.approvals.pending.get(approval.get('id'))
        return bool(waiter and access.external_approval_full(
            session, human_origin=bool(getattr(waiter[2], 'human_origin', False))))

    def _mark_quiet_replies(self, session, generation_id, ack):
        """Let a client show the saved emoji reply as the reaction it became."""
        from .attention import quiet_ack_emoji
        for row in session['messages']:
            if (row.get('role') == 'assistant' and row.get('generationId') == generation_id
                    and quiet_ack_emoji(row.get('text')) == ack['emoji']):
                row['quietAck'] = {'emoji': ack['emoji'], 'targetMessageId': ack['messageId']}

    def _settle_completion(self, session, payload, event, scheduled):
        """One classification drives unread, push, receipts and quiet reactions."""
        from .attention import classify_completion_outcome, completed
        from . import input_status
        replayed = bool(payload.get('replay') or payload.get('historical'))
        goal = self.coordination.task(session['id']).get('status') == 'active'
        outcome = classify_completion_outcome(
            session, {**event, 'goal_run': bool(goal or event.get('goal_run'))},
            quiet_allowed=not (scheduled or replayed))
        generation_id, input_ids = payload.get('generation_id'), payload.get('input_ids', [])
        if outcome['kind'] == 'quiet_reaction':
            from .message_interactions import set_reaction
            set_reaction(session, outcome['target'], 'assistant', outcome['emoji'], True)
            ack = {'emoji': outcome['emoji'], 'messageId': outcome['target']['id']}
            input_status.ending(session, input_ids, generation_id, quiet_ack=ack)
            self._mark_quiet_replies(session, generation_id, ack)
        elif outcome['kind'] == 'empty' and not (scheduled or replayed):
            input_status.ending(session, input_ids, generation_id, empty=True)
        if not scheduled:
            completed(session, event, outcome)
        if (
            outcome['kind'] == 'reply'
            and self.management
            and not scheduled
            and not replayed
            and session.get('sessionKind', 'root') not in {'internal', 'worker'}
            and not session.get('parentSessionId')
        ):
            from .cold_display import cold_snapshot
            self._task(self._notify_completion(cold_snapshot(session), copy.deepcopy(payload)))
        pending = payload.get('active_job_ids', [])
        ended = {'quiet_reaction': 'Finished quietly', 'empty': 'Finished without a reply'}
        self._activity(session, 'waiting-workers' if pending else 'processing',
            f'Waiting for {len(pending)} delegated tasks' if pending
            else ended.get(outcome['kind'], 'Response ready'))

    def _ingest_runtime_execution(self, session, payload):
        if 'reportedPlan' in payload:
            worker = getattr(self.runtime, 'workers', {}).get(session['id'])
            if worker is not None and worker.get('runtimeOwnerId') != payload.get('runtimeOwnerId'):
                # Late evidence still belongs in execution history, but a
                # superseded runtime cannot replace the current chat report.
                payload = {key: value for key, value in payload.items() if key != 'reportedPlan'}
        with self.performance_diagnostics.measure('execution.ingest', synchronous=True, session_id=session['id']):
            ingest_status = ingest_execution(session,payload)
            from .turn_model_settings import record as record_model_settings
            record_model_settings(session, payload, self.state.get('configurationRevision', 0))
        foreground_model = (payload.get('kind') == 'llm' and not payload.get('purpose')
                            and payload.get('lifecycle') != 'background'
                            and payload.get('sessionId') == payload.get('rootSessionId') == session['id'])
        activity = session.get('activity')
        if foreground_model and activity and payload.get('phase') in {'running', 'completed'}:
            from .input_status import timestamp
            started = timestamp(payload.get('startedAt'))
            if started and started >= max(activity.get('startedAt') or 0, activity.get('lastModelRequestAt') or 0):
                activity['lastModelRequestAt'] = started
        if foreground_model and payload.get('phase') == 'completed':
            from .next_message_impact import impact, observation, context_summary
            previous = session.get('_lastPromptUsage') or {}
            started = payload.get('startedAt', 0)
            if isinstance(started, (int, float)) and started >= previous.get('startedAt', 0):
                usage = observation(payload)
                session['_lastPromptUsage'] = {**usage, 'startedAt': started}
                session['lastRequestContext'] = context_summary(usage)
                choices = (session.get('runtimeReport') or {}).get('provider_choices', ())
                session['nextMessageImpact'] = impact(usage, choices)
        elif foreground_model and payload.get('phase') == 'error':
            failure_info = payload.get('failure') if isinstance(payload.get('failure'), dict) else {}
            if (failure_info.get('category') == 'context_limit'
                    or payload.get('errorCode') == 'context_limit'
                    or payload.get('errorType') == 'ContextLengthError'):
                from .next_message_impact import context_limit_summary
                previous = session.get('_lastPromptUsage') or {}
                started = payload.get('startedAt', 0)
                if isinstance(started, (int, float)) and started >= previous.get('startedAt', 0):
                    # Never leave an earlier smaller call's percentage badge (e.g. 9%)
                    # displayed right beneath a context_limit failure.
                    session['_lastPromptUsage'] = {'startedAt': started}
                    session['lastRequestContext'] = context_limit_summary(payload)
                    session.pop('nextMessageImpact', None)
        turn_id = payload.get('admissionInputId')
        call_id = payload.get('id')
        last_dispatch = session.get('_lastForegroundDispatch') or {}
        if (ingest_status and foreground_model and payload.get('phase') == 'running'
                and payload.get('usage') is None and turn_id and call_id
                and not (last_dispatch.get('turnId') == turn_id and last_dispatch.get('callId') == call_id)):
            from .execution import turns_for_inputs
            active = session.get('collaborationGeneration') or {}
            owner, generation = payload.get('runtimeOwnerId'), payload.get('generationId')
            if (owner and generation and generation == active.get('id')
                    and not active.get('terminal')
                    and active.get('interruptionRevision') == session.get('interruptionRevision', 0)
                    and session.get('status') not in {'stopping', 'stopped'}
                    and any(turn['id'] == turn_id and turn.get('runtimeOwnerId') == owner
                            and turn.get('generationId') == generation
                            for turn in turns_for_inputs(session, {turn_id}))):
                call_started = payload.get('startedAt')
                started_num = call_started if isinstance(call_started, (int, float)) else None
                same_turn_prev = last_dispatch if last_dispatch.get('turnId') == turn_id else None
                prev_started = same_turn_prev.get('startedAt') if same_turn_prev else None
                is_stale_dispatch = bool(
                    same_turn_prev and isinstance(prev_started, (int, float))
                    and (started_num is None or started_num < prev_started)
                )
                if not is_stale_dispatch:
                    session['_lastForegroundDispatch'] = {
                        'turnId': turn_id,
                        'callId': call_id,
                        'startedAt': started_num,
                    }
                    if payload.get('incompleteHistoryDispatched') is True:
                        if session.get('contextDegradation') != {'turnId': turn_id}:
                            session['contextDegradation'] = {'turnId': turn_id}
                    elif (session.get('contextDegradation') or {}).get('turnId') == turn_id:
                        session.pop('contextDegradation', None)
        if getattr(self, 'status_emitter', None):
            self.status_emitter.execution(session, payload)
        # Call failures remain on the operation that failed. Only terminal
        # request evidence (or an actual runtime loss) can fail the request.
        session.pop('health', None)

    def _apply_runtime_receipt(self, session, kind, payload):
        """Shared synchronous reducer for eligible single and batched receipts."""
        if kind == 'runtime.timing':
            self.performance_diagnostics.record_runtime_timing(payload.get('sessionId'), payload.get('timing'))
            return set()
        if kind == 'runtime.bridge':
            # Observation, not conversation state. Its existing diagnostic
            # owner retains the facts without a session save or publication.
            self.diagnostics.runtime_event(kind, payload, session)
            return set()
        self.event_log_view.invalidate({session['id']}, notify=False)
        self.diagnostics.runtime_event(kind, payload, session)
        from .chat_navigation import runtime_activity
        runtime_activity(session, kind, payload)
        if kind == 'execution.event':
            self._ingest_runtime_execution(session, payload)
        elif kind == 'runtime.status':
            # Eligibility requires the exact normalized runtime.activity shape:
            # no report, delivery, lifecycle, runtime identity or settings data.
            if session.get('status') not in {'working', 'starting'}:
                return None
            session['status'] = 'working'
            activity = self._activity(session, payload['phase'], payload.get('detail') or 'Waiting for the model response…')
            if activity['activeTools'] and not payload.get('detail'):
                activity.update({'phase': 'tools', 'label': 'Running tools'})
            session['progress'] = {key: payload[key] for key in ('phase', 'detail', 'elapsedSeconds') if key in payload}
        changed = self.collaboration.observe(session, kind, payload)
        from .conversation_steering import observe as observe_steering
        observe_steering(self, session, kind, payload)
        return {session['id']} | changed

    async def on_runtime_events(self, events):
        """Apply ordered receipts/observations, then durably publish their union."""
        from .runtime_event_batches import MAX_EVENTS, receipt, terminal
        if (not events or len(events) > MAX_EVENTS or not terminal(*events[0])
                or not all(receipt(*event) for event in events)):
            raise ValueError('Invalid terminal event batch')
        roots = {payload.get('rootSessionId') or payload.get('sessionId') for _, payload in events}
        if len(roots) != 1 or not next(iter(roots)):
            raise ValueError('Terminal event batch must belong to one root')
        async with self.lock:
            try:
                session = self._session(next(iter(roots)), hydrate=False)
            except AppError:
                return
            changed = {session['id']}
            detail_only = True
            try:
                for kind, payload in events:
                    observed = self._apply_runtime_receipt(session, kind, payload)
                    if observed is not None:
                        changed.update(observed)
                        detail_only &= kind in {'execution.event', 'runtime.timing', 'runtime.bridge'}
            except Exception:
                # Preserve the applied prefix and unknown partial observer
                # effects before stopping. Neither prefix nor tail is replayed.
                self._publish_full(reason='Terminal receipt observer failed; preserve unknown partial effects')
                raise
            self._publish(session_ids=changed, record_only=True, detail_only=detail_only)

    async def on_runtime_event(self, kind, payload):
        if kind == 'runtime.timing':
            # Disposable diagnostics must not hydrate a session, acquire its
            # state lock, dirty progress or trigger another durable publication.
            self.performance_diagnostics.record_runtime_timing(payload.get('sessionId'), payload.get('timing'))
            return
        if kind == 'runtime.bridge':
            try:
                session = self._session(payload.get('rootSessionId') or payload.get('sessionId'), hydrate=False)
            except AppError:
                return
            self.diagnostics.runtime_event(kind, payload, session)
            return
        if kind == 'image.generated':
            from .image_results import attach_completed
            await attach_completed(self, payload)
            return
        async with self.lock:
            # A host closure from the admitted Stop, never a worker payload.
            # Recheck after all runtime awaits and while publication is locked.
            observation = _STOP_OBSERVATION.get()
            stop_guard = (observation[4] if observation is not None
                          and observation[0] is self and observation[1] is asyncio.current_task()
                          and observation[2] == kind and observation[3] is payload else None)
            if stop_guard is not None and not stop_guard():
                return
            try:
                session = self._session(payload.get("rootSessionId") or payload.get("sessionId"), hydrate=False)
            except AppError:
                return
            from .runtime_event_batches import receipt, terminal
            settled_stream_switch = False
            if receipt(kind, payload):
                changed = self._apply_runtime_receipt(session, kind, payload)
                if changed is not None:
                    if terminal(kind, payload):
                        self._publish(session_ids=changed, record_only=True, detail_only=True)
                    else:
                        self._publish_progress(session_ids=changed, record_only=True)
                return
            if kind == 'worker.updated' and payload.get('activityOnly'):
                worker = next((w for w in session.get('workers', []) if w['id'] == payload.get('id')), None)
                # Progress is not lifecycle authority. Delayed hooks cannot
                # create workers, reopen settled/unknown work, or change runs.
                if not worker or worker.get('status') not in {'starting', 'running', 'working', 'stopping'}:
                    return
                if not payload.get('runId') or payload['runId'] != worker.get('runId'):
                    return
                payload = {**{key: payload[key] for key in (
                    'sessionId', 'id', 'phase', 'detail', 'updatedAt', 'retryAttempt', 'retryMax') if key in payload},
                    'status': worker['status'], 'activityOnly': True}
            self.event_log_view.invalidate({session['id']}, notify=False)
            self.diagnostics.runtime_event(kind,payload,session)
            from .chat_navigation import runtime_activity
            runtime_activity(session, kind, payload)
            if kind == 'history.revised':
                from .history_revision import apply_revision
                apply_revision(self, session, payload)
            elif kind == 'session.naming':
                from .naming import apply_runtime_name
                apply_runtime_name(self.data_dir, session, payload)
            elif kind == 'session.naming.progress':
                from .naming import legacy
                from .host.storage import SessionStore
                directory=SessionStore.for_app(self.data_dir,session['workspace']).directory(session.get('runtimeSessionId') or session['id'])
                directory.mkdir(parents=True,exist_ok=True,mode=0o700)
                data=legacy(directory);data['naming_completed_inputs']=payload.get('completedInputs',[])
                from .presentation_files import atomic_write
                atomic_write(directory/'naming.json',json.dumps(data))
            elif kind == "execution.event":
                self._ingest_runtime_execution(session, payload)
            elif kind == 'runtime.delivery' and 'peerAdmission' not in payload:
                self._delivery(session, payload['inputId'], 'failed' if payload.get('delivery') == 'failed' else 'accepted')
            elif kind == 'runtime.suspension':
                from .conversation_participants import is_mixed_conversation
                from .execution import suspension_event
                current = getattr(self.runtime, 'workers', {}).get(session['id'], {})
                if suspension_event(session, payload, current_owner=current.get('runtimeOwnerId')) and is_mixed_conversation(session):
                    self.external_conversations.shared._status(session)
            elif kind == 'runtime.ended' and payload.get('status') == 'paused':
                # This is a confirmed saved native release, not loss of a turn.
                # Keep accepted inputs, steering, children and their attribution.
                ended_foreground = False
                from .conversation_participants import is_mixed_conversation
                from .execution import suspension_event
                if suspension_event(session, {**payload, 'event': 'session.suspended'}) and is_mixed_conversation(session):
                    self.external_conversations.shared._status(session)
            elif kind == "runtime.ended":
                # A turn may finish before naming does; only the runtime host
                # can confirm that no independent call can still be running.
                # Keep the exact listed background outcome before generic
                # owner-loss settlement makes its live nodes interrupted.
                finish_background(session,payload.get("backgroundCallIds",[]),payload.get("status","interrupted"))
                ended_foreground = False
                if (payload.get("sessionId") in {session["id"], session.get("runtimeSessionId")}
                        and payload.get('rootSessionId', session['id']) == session['id']
                        and not payload.get("backgroundOnly")):
                    from .execution import interrupt_owned_workers, interrupt_runtime_execution
                    ended_foreground = interrupt_runtime_execution(session, payload.get('runtimeOwnerId'))
                    if ended_foreground:
                        settle_stream(session)
                    current_process = getattr(self.runtime, 'workers', {}).get(session['id'], {})
                    if (not current_process or not payload.get('runtimeOwnerId')
                            or current_process.get('runtimeOwnerId') == payload['runtimeOwnerId']):
                        session.pop('_workObservationLineage', None)
                    if (ended_foreground and not current_process or payload.get('runtimeOwnerId') and
                            current_process.get('runtimeOwnerId') == payload['runtimeOwnerId']):
                        # Controls and accepted schedules can precede the first
                        # conversation generation. Confirm their current process,
                        # not an unbound next input or an old process's late exit.
                        self.operations.interrupted(session["id"],
                            runtime_owner_id=payload.get('runtimeOwnerId'),
                            owned_operations_released=payload.get('ownedOperationsReleased') is True)
                        self.schedules.runtime_ended(session)
                    interrupt_owned_workers(session, payload.get('runtimeOwnerId'))
            elif kind == 'runtime.ownership':
                if payload.get('status') == 'blocked':
                    from .session_ownership import blocked
                    blocked(session, payload.get('owner') or {}, keep_pending=True)
                else:
                    session['ownership'] = {key: payload[key] for key in ('status', 'source', 'detail') if key in payload}
                    session['status'] = 'read-only'
                    session.pop('lockOwner', None)
                if payload.get('status') == 'yielded':
                    settle_stream(session)
                    finish_execution(session, 'interrupted')
            elif kind == "runtime.warmth":
                session['preparation'] = {'status': payload['status']}
            elif kind == "runtime.status":
                if type(payload.get('executionSuspensionSupported')) is bool:
                    current = getattr(self.runtime, 'workers', {}).get(session['id'], {})
                    if (payload.get('runtimeOwnerId') and
                            current.get('runtimeOwnerId') == payload['runtimeOwnerId']):
                        session['executionSuspensionSupported'] = payload['executionSuspensionSupported']
                        current['executionSuspensionSupported'] = payload['executionSuspensionSupported']
                if 'stopBoundary' in payload:
                    from .message_delivery import execution_boundary
                    if stop_guard is None and payload['stopBoundary'] != execution_boundary(session):
                        return
                if payload.get('event') == 'input.delivered' and payload.get('inputId'):
                    self._delivery(session, payload['inputId'], 'accepted')
                # Provider requests/retries describe current work; only lifecycle
                # events or accepted input can start work. Late/background notices
                # must not lock a finished conversation's fork/edit controls.
                if payload.get('activityOnly') and session.get('status') not in {'working','starting'}:
                    return
                status = payload.get("status", "idle")
                if ((status == 'starting' and payload.get('phase') == 'runtime-setup')
                        or payload.get('phase') == 'worker_startup'):
                    from .session_health import has_open_generation
                    if has_open_generation(session):
                        # Preparation and cleanup of an unadmitted worker belong to its attempt.
                        return
                if (payload.get('event') in {'session.ready', 'session.idle'}
                        and self._native_status(session) in {'stopped', 'interrupted', 'error', 'paused', 'pausing', 'resuming'}):
                    # A new worker emits both events when it boots an old session.
                    # Only an admitted input or generation can start another turn.
                    return
                # A worker can report its settled lifecycle after the manager has
                # recorded a terminal error. That report is not evidence that the
                # failed turn recovered, and must not relabel its execution as
                # completed.
                if status in {"idle", "stopped"} and self._native_status(session) == "error" and session.get("error"):
                    return
                self._set_native_status(session, status)
                if status in {"starting", "ready"}:
                    session.pop("diagnosticReceipt", None)
                    if isinstance(session.get("health"), dict):
                        session["health"].pop("diagnosticReceipt", None)
                if status == "idle":
                    self.schedules.idle(session)
                    self.recall.personalization.idle(session)
                    self._task(self.collaboration.drain(session["id"]))
                # A successfully initialized session supersedes its old startup
                # failure. Idle/stopped alone do not prove recovery (providers
                # may report an error immediately before becoming idle).
                if status == "ready":
                    from .session_health import current_terminal_failure
                    retained_failure = current_terminal_failure(session)
                    startup_recovered = (session.get('failure', {}).get('category') == 'worker_startup'
                                         or session.get('failure', {}).get('startupAttemptId'))
                    if startup_recovered and not retained_failure:
                        session.pop("error", None)
                        session.pop("failure", None)
                    if startup_recovered and not retained_failure:
                        session.pop("errorType", None)
                        session.pop("turnErrorType", None)
                    session.pop("moduleFailures", None)
                    if isinstance(session.get("health"), dict):
                        session["health"].pop("moduleFailures", None)
                    session['preparation'] = {'status': 'ready'}
                    # Boot idle may arrive before readiness. Reconsider only
                    # retained guarded input; readiness never manufactures work.
                    self._task(self.collaboration.drain(session["id"]))
                labels = {"starting": "Preparing your Amplifier session…", "working": "Waiting for the model response…", "ready": "Ready to work", "idle": "Ready", "stopped": "Stopped", "stopping": "Stopping work…"}
                activity = self._activity(session, payload.get("phase", status), payload.get("detail") or labels.get(status, status))
                if status in {"idle", "stopped"}:
                    settle_stream(session)
                    activity["activeTools"] = []
                    finish_execution(session, "completed" if status == "idle" else "stopped")
                    if session.get("configurationPending") and status == "idle":
                        self._task(self.refresh_configuration(session["id"]))
                elif activity["activeTools"] and not payload.get("detail"):
                    activity.update({"phase": "tools", "label": "Running tools"})
                if payload.get("phase") or payload.get("detail"):
                    session["progress"] = {key: payload[key] for key in ("phase", "detail", "elapsedSeconds") if key in payload}
                elif status != "starting":
                    session.pop("progress", None)
                if payload.get("report"):
                    from .conversation_models import accept_report
                    accept_report(self, session, payload)
                if payload.get("runtimeSessionId"):
                    session["runtimeSessionId"] = payload["runtimeSessionId"]
            elif kind == "runtime.error":
                from .session_health import runtime_fault_is_current, startup_fault
                from .support_diagnostics import event_detail, public_execution_failure
                startup = startup_fault(payload)
                capture = public_execution_failure(payload.get('executionFailure'))
                native = session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id']
                if capture and capture['runtimeSessionId'] != native:
                    capture = None
                event = {**event_detail(payload), 'type': kind, 'at': time.time(),
                         'generationId': payload.get('generationId') or (capture or {}).get('generationId') or
                             (None if startup else (session.get('collaborationGeneration') or {}).get('id')),
                         **({'exceptionChain': capture['exceptionChain']} if capture else {})}
                from .session_projection import compact_persisted_runtime_events
                session.setdefault('runtimeEvents', []).append(event)
                session['runtimeEvents'] = compact_persisted_runtime_events(session['runtimeEvents'])
                if payload.get('event') == 'stop.failed':
                    # This is the outcome of an admitted interruption. A worker
                    # may still return the original reply; keep its input and
                    # generation records independent of the Stop failure.
                    event['scope'] = 'runtime'
                    from .message_delivery import execution_boundary
                    if (self._native_status(session) == 'stopping' or session.get('status') == 'stopping') and session.get('lastInterruption') and (
                            stop_guard is not None or payload.get('stopBoundary') == execution_boundary(session)):
                        session['lastInterruption']['outcome'] = 'unconfirmed'
                        self._set_native_status(session, 'error')
                        session['error'] = 'Stop could not be confirmed. Inspect the runtime details before continuing.'
                        session.pop('health', None)
                        self._activity(session, 'error', session['error'])
                    self._publish(session_ids={session['id']}, record_only=True)
                    return
                if not runtime_fault_is_current(session, payload):
                    event['scope'] = 'runtime'
                    from .session_health import latest_root_event
                    latest = latest_root_event(session)
                    if (self._native_status(session) not in {'stopped', 'stopping'}
                            and latest.get('event') == 'generation.finished'
                            and event.get('generationId') == latest.get('generation_id')):
                        self._set_native_status(session, 'idle')
                        self._activity(session, 'idle', 'Response saved; runtime details are available.')
                    session.pop('health', None)
                    self._publish(session_ids={session['id']}, record_only=True)
                    return
                if 'terminalFailure' in payload:
                    from .session_health import terminal_exception_failure
                    enriched = terminal_exception_failure(session, payload['terminalFailure'])
                    if enriched is None:
                        return
                    session['failure'] = enriched
                settle_stream(session)
                self._set_native_status(session, 'error')
                finish_execution(session,"error")
                session["errorAt"] = time.time()
                from .worker_diagnostics import receipt_path
                diagnostic = receipt_path(payload.get("diagnosticReceipt"), home=self.data_dir)
                if diagnostic:
                    session["diagnosticReceipt"] = diagnostic.name
                detail = str(payload.get("error") or payload.get("message") or "Runtime failed")
                if payload.get('moduleFailures'):
                    from .module_failures import ConfiguredModuleError
                    failure=ConfiguredModuleError(payload['moduleFailures'])
                    session['moduleFailures']=failure.failures
                    detail=str(failure)
                error_type = payload.get('errorType') or (None if startup else session.get('turnErrorType'))
                from .session_health import current_terminal_failure, failure_details, startup_failure_details
                projected = failure_details(detail, error_type)
                if payload.get('event') == 'persistence.failed':
                    projected = {**projected, 'category': 'persistence', 'stage': 'persistence',
                        'summary': 'Conversation progress could not be saved.',
                        'guidance': 'Inspect saved results and restore storage before continuing. The completed response is not proof that later progress was saved; no work was replayed.'}
                if startup:
                    projected.update(startup_failure_details(payload))
                existing = session.get('failure')
                if startup and projected['category'] == 'unknown':
                    error_type = 'RuntimeStartupError'
                    projected = failure_details(detail, error_type)
                current_input = current_execution(session).get('currentTurnId')
                failure_inputs = (existing.get('inputIds') or [existing.get('inputId')]) if isinstance(existing, dict) else []
                same_input = (current_terminal_failure(session) or not current_input
                    or not any(failure_inputs) or current_input in failure_inputs)
                if (not startup and payload.get('event') != 'persistence.failed'
                        and same_input and isinstance(existing, dict)
                        and (existing.get('stage') or projected['category'] == 'unknown'
                             and existing.get('category') != 'unknown')):
                    # A later generic process-exit error must not replace the
                    # structured cause published at the manager boundary.
                    projected = existing
                    error_type = projected.get('errorType', error_type)
                    detail = projected['summary'] + ' ' + projected['guidance']
                    session['errorAt'] = existing.get('recordedAt', session['errorAt'])
                session['errorType'] = error_type
                session['error'] = ('This turn exceeded the model context limit. Your conversation and saved surfaces are kept. '
                    'Inspect the current state and continue with a smaller, focused request; completed actions were not replayed.'
                    if projected['category'] == 'context_limit' and not projected.get('stage') else detail)
                if payload.get('event') == 'persistence.failed':
                    session['error'] = projected['summary'] + ' ' + projected['guidance']
                from .session_health import refresh_context_recovery
                session['failure'] = refresh_context_recovery({**projected, 'recordedAt': session['errorAt']})
                if (capture and not session['failure'].get('exceptionChain')
                        and (not session['failure'].get('generationId') or (
                            capture.get('generationId') == session['failure']['generationId']
                            and set(capture.get('inputIds') or []) == set(session['failure'].get('inputIds') or [])
                            and session['failure'].get('errorType') in
                                {row['errorType'] for row in capture['exceptionChain']}))):
                    session['failure']['exceptionChain'] = capture['exceptionChain']
                from .input_status import record_failure
                record_failure(session, session['failure'])
                if projected['category']=='authentication' and self.management is not None:
                    # Recheck current connections outside the event lock. A late
                    # failure from an old worker must not label a newly signed-in account.
                    self.management.background(self.management.refresh_connections(session['id']))
                session.pop('health', None)
                self._activity(session, "error", session["error"])["activeTools"] = []
            elif kind == "runtime.generation":
                from .session_projection import compact_resident_generations
                scheduled_generation = self.schedules.generation(session, payload)
                event = {**payload, "at": time.time()}
                generations = session.setdefault("generations", [])
                generations.append(event)
                if len(generations) > 200:
                    generations = generations[-200:]
                session["generations"] = compact_resident_generations(generations, session_id=session["id"])
                active_before = session.get('collaborationGeneration') or {}
                before_generation = (active_before.get('id'), active_before.get('terminal'))
                current_generation = (not active_before.get('id') or
                    active_before.get('id') == payload.get('generation_id') and not active_before.get('terminal'))
                root_generation = (payload.get('sessionId', session['id']) == session['id']
                    and payload.get('rootSessionId', session['id']) == session['id'])
                if root_generation and current_generation and payload.get('event') == 'generation.failed':
                    from .execution import fail_generation
                    fail_generation(session, payload.get('input_ids', []))
                    session['turnErrorType'] = payload.get('error_type')
                    from .session_health import generation_failure
                    from .model_admission import failure as admission_failure
                    failure = admission_failure(session, payload) or generation_failure(payload)
                    from .session_health import request_call_failure
                    existing = request_call_failure(session, payload.get('input_ids', []),
                                                    payload.get('generation_id'), payload.get('error_type'))
                    safety_categories = {'content_filter', 'computer_capture_stop'}
                    invalid_request_refinement = (
                        failure and failure.get('category') == 'invalid_request'
                        and failure.get('stage') == 'provider_request'
                        and isinstance(existing, dict)
                        and existing.get('category') in {'invalid_image', 'tool_configuration'}
                        and existing.get('stage', 'provider_request') == 'provider_request'
                    )
                    explicit_change = (failure and failure.get('category') != 'unknown'
                        and isinstance(existing, dict) and not invalid_request_refinement and (
                            failure['category'] != existing.get('category')
                            or failure.get('stage') != existing.get('stage', 'provider_request')))
                    # A terminal's explicit cause supersedes an earlier transient
                    # provider error. Never turn a terminal safety stop into a
                    # resumable rate-limit failure by binding the earlier cause.
                    # Conversely, a later non-safety wrapper cannot erase an
                    # already observed safety halt; retain its separate cause.
                    if explicit_change and existing.get('category') in safety_categories and failure['category'] not in safety_categories:
                        existing['terminalFailure'] = copy.deepcopy(failure)
                    if failure and (not isinstance(existing, dict) or existing.get('category') == 'unknown'
                            or explicit_change and (existing.get('category') not in safety_categories
                                                    or failure['category'] in safety_categories)):
                        session['failure'] = {**failure, 'recordedAt': event['at'],
                            'generationId': payload.get('generation_id'), 'inputIds': payload.get('input_ids', [])}
                    elif isinstance(existing, dict):
                        session['failure'] = {**existing, 'generationId': payload.get('generation_id'),
                            'inputIds': payload.get('input_ids', []),
                            'stage': (failure or {}).get('stage', 'manager_turn')}
                        if (failure and failure.get('code') and failure['category'] == 'context_limit'
                                and existing.get('category') == 'context_limit'):
                            # An earlier call carries no code. The terminal's explicit
                            # code still decides whether recovery is offered.
                            from .session_health import refresh_context_recovery
                            session['failure'] = refresh_context_recovery(
                                {**session['failure'], 'code': failure['code']})
                    from .input_status import record_failure
                    record_failure(session, session.get('failure') or {})
                    recorded_failure = session.get('failure') or {}
                    if (recorded_failure.get('category') == 'context_limit'
                            and recorded_failure.get('stage') == 'context_preparation'):
                        previous = session.get('_lastPromptUsage') or {}
                        failed_at = event['at']
                        if isinstance(failed_at, (int, float)) and failed_at >= previous.get('startedAt', 0):
                            session['_lastPromptUsage'] = {'startedAt': failed_at}
                            session['lastRequestContext'] = None
                            session.pop('nextMessageImpact', None)
                    if (
                        self.management
                        and not scheduled_generation
                        and not payload.get('replay')
                        and not payload.get('historical')
                        and session.get('sessionKind', 'root') not in {'internal', 'worker'}
                        and not session.get('parentSessionId')
                    ):
                        from .notifications import NotificationEvent
                        fail_id = payload.get('generation_id') or str(event.get('at') or '')
                        if fail_id:
                            self._task(self._notify_event(NotificationEvent(
                                kind='failed',
                                event_id=f"failed:{fail_id}",
                                session_id=session['id'],
                                title=session.get('title') or 'Amplifier',
                                urgent=True,
                            )))
                if root_generation and current_generation and payload.get("event") == "generation.finished":
                    suspended = session.get('executionSuspension') or {}
                    if (not payload.get('active_job_ids') and suspended.get('generationId') == payload.get('generation_id')
                            and suspended.get('runtimeOwnerId') == payload.get('runtimeOwnerId')
                            and suspended.get('interruptionRevision') == session.get('interruptionRevision', 0)):
                        session.pop('executionSuspension', None)
                    if not payload.get('active_job_ids'):
                        for turn in turns_for_inputs(session, set(payload.get('input_ids', []))):
                            if (turn.get('inputId', turn['id']) in payload.get('input_ids', [])
                                    and turn.get('generationId') in {None, payload.get('generation_id')}):
                                turn.update(phase='completed', endedAt=event['at'])
            elif kind == "assistant.message":
                from .assistant_messages import duplicate
                original = next((m for m in reversed(session["messages"]) if m.get("inputId") == payload.get("inputId") and m["role"] == "user"), {})
                generation_id = payload.get("generationId")
                matching_stream = not session.get('streamingInputId') or session['streamingInputId'] == payload.get('inputId')
                repeated = duplicate(session["messages"], payload)
                if not repeated:
                    from .conversation_participants import (
                        LOCAL_PARTICIPANT_ID,
                        is_mixed_conversation,
                        native_participant,
                    )
                    mixed_author = {}
                    is_mixed = is_mixed_conversation(session)
                    if is_mixed:
                        np = native_participant(session)
                        mixed_author = {
                            'agentId': LOCAL_PARTICIPANT_ID,
                            'agentLabel': (np['label'] if np is not None else 'Amplifier'),
                        }
                    added = self._message(session, "assistant", payload.get("text", ""), "observation" if payload.get("observation_id") else "schedule" if payload.get("scheduled_monitor_only") else original.get("via", "call" if str(payload.get("inputId", "")).startswith("voice:") else "chat"), inputId=payload.get("inputId"), generationId=generation_id, source="amplifier", **({"streamId": session["streamingId"]} if matching_stream and session.get("streamingId") else {}), **mixed_author, **{key: payload[key] for key in ("runtimeMessage", "createdAt", "timestampKnown", "observation_id") if key in payload})
                    if is_mixed:
                        self.external_conversations.shared.capture(session, added, skip_external=True)
                    from .input_status import quiet_ack
                    if ack := quiet_ack(session, added.get('inputId'), generation_id):
                        self._mark_quiet_replies(session, generation_id, ack)
                if matching_stream and (not repeated or session.get("streaming") == payload.get("text")):
                    session.pop("streaming", None)
                    session.pop("streamingId", None)
                    session.pop("streamingInputId", None)
                    self.stream_buffers.clear(session["id"])
                # Transport may deliver completion before its saved message.
                terminal = next((event for event in session.get("generations", [])
                                 if event.get("generation_id") == generation_id
                                 and event.get("sessionId", session['id']) == session['id']
                                 and event.get("rootSessionId", session['id']) == session['id']
                                 and event.get("event") in {"generation.finished", "generation.failed", "generation.detached"}), None)
                if terminal:
                    from .response_completion import apply as apply_response_completion
                    apply_response_completion(session, terminal)
            elif kind == "assistant.delta":
                input_id = payload.get("inputId")
                if session.get("streamingInputId") and input_id and session["streamingInputId"] != input_id:
                    settle_stream(session)
                    self.stream_buffers.clear(session["id"])
                    settled_stream_switch = True
                chunk = payload.get("text", payload.get("delta", ""))
                self.stream_buffers.append(session, chunk, input_id=input_id)
            elif kind == "worker.updated":
                self.schedules.worker(session, payload)
                worker = next((w for w in session["workers"] if w["id"] == payload.get("id")), None)
                if worker:
                    worker.update({key: value for key, value in payload.items() if key != 'activityOnly'})
                else:
                    worker = copy.deepcopy(payload)
                    task = self.coordination.task(session["id"])
                    worker["taskId"] = task.get("id")
                    session["workers"].append(worker)
                from .coordination import observe_worker
                observe_worker(worker, payload)
                from .chat_agents import roster
                if not payload.get('activityOnly') and (runs := roster(session['workers'], session.get('agentRoster'))):
                    session['agentRoster'] = runs  # Outlives cold worker bodies for list queries.
                self.operations.notify()
                retrying = payload.get("phase") == "retrying"
                activity = self._activity(session, "retrying" if retrying else "workers", "A worker is retrying a model request" if retrying else "Delegated work is reporting progress")
                activity["lastEvent"] = {"worker": payload.get("name", "Worker"), "status": payload.get("status"), "at": time.time()}
            elif kind == "approval.requested":
                identity = payload.get('id', '')
                if identity.startswith('capability:'):
                    # The host already owns this card and its scope. A worker
                    # notification cannot replace it or mint another grant.
                    self.configuration_authority.reconcile(session)
                    approval = next((a for a in session['approvals'] if a['id'] == identity), None)
                    if not approval or approval.get('status') != 'pending':
                        return
                    from .attention import decision_provenance
                    approval.update(decision_provenance(
                        session, payload.get('inputIds'), payload.get('generationId')))
                elif (identity.startswith(('provider-handoff:', 'setup-proxy:', 'browser-handoff:', 'remote-install:'))
                      or payload.get('kind') in {'provider-handoff', 'setup-proxy', 'browser-handoff', 'remote-install'}):
                    # The host owns provider-handoff, setup-proxy, browser-handoff and remote-install cards; a worker
                    # cannot forge or replace one via approval.requested.
                    return
                else:
                    approval = next((a for a in session['approvals'] if a['id'] == identity), None)
                    if approval is not None:
                        return
                    from .attention import decision_provenance
                    approval = {key: value for key, value in payload.items()
                                if key not in {'inputId', 'inputIds', 'generationId'}}
                    approval.update(decision_provenance(
                        session, payload.get('inputIds'), payload.get('generationId')), status="pending")
                    session["approvals"].append(approval)
                self._activity(session, "approval", "Waiting for your approval")
                requires_human = (
                    not self.access_mode.full(session)
                    or bool(approval.get('requiresHuman'))
                    or bool(approval.get('deliveryError'))
                )
                if self.access_mode.full(session):
                    if approval.get('requiresHuman') or approval.get('deliveryError'):
                        self.ink_overlay.notify_approval(session["id"])
                    self._task(self.access_mode.settle(session["id"]))
                else:
                    self.ink_overlay.notify_approval(session["id"])
                if (
                    requires_human
                    and self.management
                    and not payload.get('replay')
                    and not payload.get('historical')
                    and payload.get('sessionId', session['id']) == session['id']
                    and session.get('sessionKind', 'root') not in {'internal', 'worker'}
                    and not session.get('parentSessionId')
                ):
                    from .notifications import NotificationEvent
                    self._task(self._notify_event(NotificationEvent(
                        kind='needs_input',
                        event_id=f"approval:{approval['id']}",
                        session_id=session['id'],
                        title=session.get('title') or 'Amplifier',
                        urgent=True,
                    )))
            elif kind == "approval.resolved":
                resolved_id = payload.get("id")
                if isinstance(resolved_id, str) and resolved_id.startswith(("provider-handoff:", "setup-proxy:", "browser-handoff:", "remote-install:")):
                    return
                for approval in session["approvals"]:
                    if approval["id"] == resolved_id:
                        approval["status"] = payload.get("decision", "expired")
                self.ink_overlay.notify_approval(session["id"])
            else:
                event = {"type": kind, **payload, "at": time.time()}
                if kind == "runtime.tool":
                    activity = self._activity(session, "tools", "Running tools")
                    tools = activity["activeTools"]
                    identity = payload.get("callId") or payload.get("tool")
                    if payload.get("phase") == "pre":
                        if not any((t.get("callId") or t.get("tool")) == identity for t in tools):
                            tools.append({"callId": payload.get("callId"), "tool": payload.get("tool", "tool"), "startedAt": event["at"]})
                        activity["label"] = "Delegating work" if payload.get("tool") == "delegate" else "Using " + str(payload.get("tool") or "a tool")
                    elif payload.get("phase") in {"post", "error"}:
                        activity["activeTools"] = [t for t in tools if (t.get("callId") or t.get("tool")) != identity]
                        if not activity["activeTools"]:
                            activity.update({"phase": "model", "label": "Waiting for the model response…"})
                    activity["lastEvent"] = {"tool": payload.get("tool"), "phase": payload.get("phase"), "at": event["at"]}
                from .session_projection import compact_persisted_runtime_events, is_persisted_runtime_event
                if is_persisted_runtime_event(event):
                    session.setdefault("runtimeEvents", []).append(event)
                    session["runtimeEvents"] = compact_persisted_runtime_events(session["runtimeEvents"])
            if kind == 'runtime.nextMessageApplied':
                from .next_message_configuration import applied
                applied(session, payload)
            if kind == 'runtime.modelSelectionApplied' and session.get('pendingModelSelection') == payload.get('selection'):
                session.pop('pendingModelSelection', None)
            if (kind == 'approval.requested' or kind == 'runtime.error' or
                    kind == 'runtime.status' and not payload.get('activityOnly') and
                    session.get('status') in {'idle', 'stopped', 'interrupted'}):
                from .chat_navigation import settle_activity
                settle_activity(session)
            progress = kind in {'assistant.delta', 'runtime.tool'} or (
                kind == 'worker.updated' and payload.get('activityOnly')) or (
                kind == 'runtime.status' and (payload.get('activityOnly') or
                    payload.get('preparationProgress') and payload.get('status') == 'starting')) or (
                kind == 'execution.event' and payload.get('phase') in {'running', 'working', 'streaming'})
            collaboration_changed = (set() if kind == 'runtime.ended' and not ended_foreground
                                     else self.collaboration.observe(session, kind, payload))
            if kind == 'runtime.generation':
                admitted_start = (payload.get('event') == 'generation.started'
                    and (session.get('collaborationGeneration') or {}).get('id') == payload.get('generation_id')
                    and before_generation[0] != payload.get('generation_id'))
                if current_generation or admitted_start:
                    if admitted_start:
                        initial = payload.get('initial_input_id')
                        message = next((m for m in session['messages'] if m.get('inputId') == initial), {})
                        # The native start precedes transport. Timestamp newly discovered
                        # turns at that start so their exact process owner can bind.
                        ensure_turn(session, initial, message.get('text', ''), started_at=payload.get('observedAt'))
                    from .input_status import generation as observe_input_generation, PREFIX, record_failure
                    input_annotation = PREFIX + str(payload.get('initial_input_id', ''))
                    before_input = session.get('messageAnnotations', {}).get(input_annotation)
                    observe_input_generation(session, payload)
                    if admitted_start and session.get('messageAnnotations', {}).get(input_annotation) is not before_input:
                        from .execution import bind_runtime_turn
                        bind_runtime_turn(session, payload)
                        if message.get('role') == 'user' and initial != (session.get('contextDegradation') or {}).get('turnId'):
                            session.pop('contextDegradation', None)
                            session.pop('_lastForegroundDispatch', None)
                    from .response_completion import apply as apply_response_completion
                    apply_response_completion(session, payload)
                    if payload.get('event') == 'generation.failed':
                        record_failure(session, session.get('failure') or {})
                # After the input receipts above have their terminal phase.
                if root_generation and current_generation and payload.get('event') == 'generation.finished':
                    self._settle_completion(session, payload, event, scheduled_generation)
            if (kind == 'runtime.generation' and root_generation and payload.get('event') == 'generation.started'
                    and (session.get('collaborationGeneration') or {}).get('id') == payload.get('generation_id')
                    and before_generation[0] != payload.get('generation_id')):
                # Clear only on admission accepted by the canonical reducer.
                for key in ('modelAdmission', 'diagnosticReceipt', 'turnErrorType', 'errorType',
                            'error', 'failure', 'health', 'errorAt'):
                    session.pop(key, None)
            if (kind == 'runtime.generation' and root_generation and current_generation
                    and payload.get('event') == 'generation.failed'
                    and self._native_status(session) not in {'stopped', 'stopping'}):
                from .session_health import current_terminal_failure
                if current_terminal_failure(session):
                    # A confirmed failed root stays failed when its worker
                    # closes. Closure cannot erase the bound cause or make a
                    # later diagnostic supplement look like a user Stop.
                    failure = session['failure']
                    session.update(errorType=failure.get('errorType'),
                                   errorAt=failure['recordedAt'],
                                   error=failure['summary'] + ' ' + failure['guidance'])
                    self._set_native_status(session, 'error')
            from .conversation_steering import observe as observe_steering
            if kind != 'runtime.ended' or ended_foreground:
                observe_steering(self, session, kind, payload)
            if progress:
                self._publish_progress(session_ids={session['id']},
                                       detail_only=kind in {'assistant.delta', 'execution.event'}, record_only=True,
                                       stream=kind == 'assistant.delta' and not settled_stream_switch)
            elif kind == 'execution.event':
                # Terminal call evidence must commit immediately, but changes
                # only this session. Reuse the catalog when the save guard
                # proves navigation/attention unchanged; widen when it changes.
                self._publish(session_ids={session['id']}, record_only=True, detail_only=True)
            else:
                # Lifecycle may update an originating schedule or a peer's
                # saved receipt reference on another chat.
                changed = self.schedules.sync()
                # Repeated working reports and generation-start details often
                # leave navigation/attention unchanged. The save guard proves
                # that before reusing shared projections. Terminal generation
                # and schedule/collaboration changes retain broad publication.
                detail_only = (kind == 'runtime.delivery' or
                               kind == 'runtime.status' and payload.get('status') == 'working' or
                               kind == 'runtime.generation' and payload.get('event') == 'generation.started')
                self._publish_changes(sessions={session['id']} | changed | collaboration_changed,
                                      detail_only=detail_only and not changed and not collaboration_changed)
            if (kind == 'runtime.generation' and payload.get('event') == 'generation.finished'
                    and payload.get('disposition') == 'manager_turn_finished' and not payload.get('active_job_ids')
                    and payload.get('rootSessionId', session['id']) == session['id']
                    and payload.get('sessionId', session['id']) == session['id']):
                from .queued_delivery import drain as drain_queued_messages
                self._task(drain_queued_messages(self, session['id']))
            if (self.update_manager and (kind == 'runtime.warmth' and payload.get('status') in {'warm', 'cold'}
                    or kind == 'runtime.status' and payload.get('status') == 'stopped' and not payload.get('activityOnly'))):
                self.update_manager.notify_idle(settled_session_id=session['id'])


    def _unmounted_held_refresh(self, session):
        """Prove only that passive freshness has no owned mount to retire.

        The settings operation remains unresolved and fenced. Never send
        this case through runtime retirement, whose completion releases busy.
        Called synchronously under the service lock; unavailable evidence holds.
        """
        pending = session.get('pendingConfiguration', {})
        ownership = session.get('ownership', {})
        if not isinstance(ownership, dict) or ownership.get('status') not in {None, 'available'}:
            return False
        operation = pending.get('operationId')
        if pending.get('phase') != 'error':
            return False
        if operation:
            # This is freshness of an absent mount, not operation recovery.
            # Keep the original payload, evidence and input fence even when its
            # native outcome is unknown; no effect is authorized by this proof.
            if (not pending.get('requestHash')
                    or session.get('configurationOperationFence') != operation):
                return False
            preparations = getattr(self.runtime, '_preparations', None)
            if not isinstance(preparations, dict) or preparations:
                return False
        elif pending.get('recoveryRequired') is not True or session.get('configurationOperationFence'):
            return False
        if session.get('configurationRefresh', {}).get('phase') not in {None, 'pending'}:
            return False
        if any(row.get('phase') in {'pending', 'unknown'} for row in session.get('worktreeHandoffs', [])):
            return False
        from .execution_working_set import has_running_turn
        if has_running_turn(session):
            return False
        if any(worker.get('status') in {'queued', 'starting', 'running', 'working', 'stopping'}
                or worker.get('persistent') and worker.get('status') == 'idle'
                for worker in session.get('workers', [])):
            return False
        workers = getattr(self.runtime, 'workers', None)
        if not isinstance(workers, dict) or session['id'] in workers:
            return False
        tasks = getattr(self.management, 'pending_config_tasks', None)
        lock = getattr(self.management, 'lock', None)
        observe = getattr(self.runtime, 'has_pending_operations', None)
        if not isinstance(tasks, dict) or not callable(getattr(lock, 'locked', None)) or not callable(observe):
            return False
        try:
            task = tasks.get(session['id'])
            return (not lock.locked() and (task is None or task.done() is True)
                    and observe() is False)
        except Exception:
            return False

    @staticmethod
    def _configuration_busy_message(session):
        pending = (session or {}).get('pendingConfiguration') or {}
        phase, stage = pending.get('phase'), pending.get('stage')
        if phase == 'error':
            return 'Conversation settings failed to apply and remain unresolved; recover or cancel the pending settings change before sending new input.'
        if phase == 'applying' and stage == 'interrupted':
            return 'Conversation settings were interrupted and remain unresolved; check the saved outcome or cancel the pending settings change before sending new input.'
        return 'Applying or reconciling conversation settings; new input must wait.'

    def _claim_configuration_refresh(self,session):
        """Reserve an idle runtime under the service lock before deferring it."""
        if (session.get('historyManaged') and not session.get('fileAccessPending')) or not session.get('configurationPending') or session['status'] not in {'idle','stopped','interrupted','error'}:return
        has_input_admission = getattr(self.runtime, 'has_input_admission', None)
        if callable(has_input_admission) and has_input_admission(session['id']):return
        if session.get('configurationBusy') and not self._unmounted_held_refresh(session):return
        if (session.get('ownership') or {}).get('status') == 'blocked':
            from .update_blockers import (
                _configuration_activity,
                blocked_configuration_refresh,
            )
            workers = getattr(self.runtime, 'workers', None)
            if (not blocked_configuration_refresh(session) or not isinstance(workers, dict)
                    or session['id'] in workers or not callable(has_input_admission)):
                return
            # A settings invalidation can queue freshness while CLI ownership
            # is blocked. Nothing was mounted or applied; never attempt takeover
            # or read/repair history to retire this obsolete mount marker.
            try:
                if self.runtime.has_pending_operations() is not False or _configuration_activity(self, 'clear'):
                    return
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                return  # Missing task/runtime evidence cannot settle freshness.
            session['configurationPending'] = False
            session.pop('fileAccessPending', None)
            session.pop('configurationRefresh', None)
            return
        if session.get('ownership', {}).get('status') in {'yielding', 'yielded', 'yield-failed', 'taking-over'}:return
        workers=getattr(self.runtime,'workers',None)
        if session.get('executionSuspension', {}).get('state') in {'pausing', 'paused', 'resuming'}:
            inspect_suspension = getattr(self.runtime, 'execution_status', None)
            try:
                disposition = inspect_suspension(session) if callable(inspect_suspension) else None
            except Exception:
                return  # Unreadable private state cannot authorize configuration replacement.
            if not isinstance(disposition, dict) or disposition.get('state') not in {'completed', 'cancelled'}:
                return  # Keep the new configuration intent for the next ordinary turn.
        if self.runtime is None or isinstance(workers,dict) and session['id'] not in workers:
            # There is no mounted configuration to retire. The next start reads
            # the committed settings; no busy cycle or per-chat save is needed.
            session['configurationPending']=False
            session.pop('fileAccessPending', None)
            session.pop('configurationRefresh',None)
            return
        from .update_drain import retains_worker
        # Passive freshness must not retire the enrolled owner before the update
        # settles. New settings, Stop and task changes still supersede that wait.
        if retains_worker(self, self.runtime, session['id']):return
        if any(w.get('persistent') and w.get('status') in {'idle','running','starting'} for w in session.get('workers',[])):return
        session['configurationBusy']=True
        revision=session.get('configurationPendingRevision',0)
        session['configurationRefresh']={'phase':'applying','revision':revision}
        return session['id'],revision

    async def _refresh_claimed_configuration(self,identity,revision):
        succeeded=False
        try:
            if self.runtime:await self.runtime.stop(identity, reason='configuration')
            succeeded=True
        except asyncio.CancelledError:
            raise
        except Exception:
            async with self.lock:
                session=self._session(identity, hydrate=False)
                session['configurationRefresh']={'phase':'error','revision':revision,
                    'error':'Saved settings could not be applied to this idle conversation. Retry its configuration refresh.'}
        finally:
            async with self.lock:
                try:session=self._session(identity, hydrate=False)
                except AppError:return
                session['configurationBusy']=False
                if succeeded and session.get('configurationPendingRevision',0)==revision:
                    session['configurationPending']=False
                    session.pop('fileAccessPending', None)
                    session.pop('configurationRefresh',None)
                elif session.get('configurationRefresh',{}).get('phase')!='error':
                    session['configurationRefresh']={'phase':'pending','revision':session.get('configurationPendingRevision',revision)}
                self._publish_progress(session_ids={identity}, record_only=True)
                if succeeded and session.get('configurationPending'):
                    self._task(self.refresh_configuration(identity))
                elif succeeded:
                    # Peer input held by the refresh reservation may now try
                    # its existing durable guards. A real Stop still suppresses it.
                    self._task(self.collaboration.drain(identity))

    async def refresh_configuration(self,identity, *, hydrate=False):
        # Ordinary requests must keep their existing admission-lock order.
        # An extra no-op lock turn lets later maintenance overtake queued input.
        try:
            from .participant_capabilities import capabilities_for
            session = self._session(identity, hydrate=False)
            if not capabilities_for(session).bundle_config or not session.get('configurationPending'):return
        except AppError:return
        async with self.lock:
            try:session=self._session(identity, hydrate=hydrate)
            except AppError:return
            except ValueError as exc:raise AppError(str(exc), 409) from None
            except OSError:raise AppError('The saved conversation data could not be read. Its files were preserved.', 409) from None
            previous=bool(session.get('configurationPending'))
            claimed=self._claim_configuration_refresh(session)
            if claimed or previous!=bool(session.get('configurationPending')):self._publish_progress(session_ids={identity}, record_only=True)
        if claimed:await self._refresh_claimed_configuration(*claimed)

    def _cancel_telegram_pairing_expiry_task(self):
        task = self._telegram_pairing_expiry_task
        self._telegram_pairing_expiry_task = None
        self._telegram_pairing_expiry_at = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_telegram_pairing_expiry(self, expires_at):
        if self._close_started or not self.management or expires_at is None:
            self._cancel_telegram_pairing_expiry_task()
            return
        current = self._telegram_pairing_expiry_task
        if (
            current is not None
            and not current.done()
            and self._telegram_pairing_expiry_at == expires_at
        ):
            return
        self._cancel_telegram_pairing_expiry_task()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        notifications = self.management.notifications
        self._telegram_pairing_expiry_at = expires_at

        async def _wait_and_reconcile():
            try:
                while not self._close_started:
                    remaining = float(expires_at) - float(notifications._clock())
                    if remaining <= 0:
                        break
                    await asyncio.sleep(remaining)
                if not self._close_started:
                    self.reconcile_notification_poller()
            except asyncio.CancelledError:
                raise
            finally:
                if self._telegram_pairing_expiry_task is asyncio.current_task():
                    self._telegram_pairing_expiry_task = None
                    self._telegram_pairing_expiry_at = None

        self._telegram_pairing_expiry_task = asyncio.create_task(_wait_and_reconcile())

    def reconcile_notification_poller(self):
        """Start or stop the background Telegram two-way long-poll task per current config."""
        if self._close_started or not self.management:
            return
        notifications = self.management.notifications
        should_run = notifications.should_run_two_way_poller()
        current = self._telegram_poller_task
        if should_run:
            self._cancel_telegram_pairing_expiry_task()
            if current is None or current.done():
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return
                self._telegram_poller_task = asyncio.create_task(
                    notifications.run_two_way_poller(self)
                )
        else:
            if current is not None:
                if not current.done():
                    current.cancel()
                self._telegram_poller_task = None
            expires_at = notifications.setup_pairing_expires_at()
            if expires_at is not None and notifications.is_two_way_configured():
                self._schedule_telegram_pairing_expiry(expires_at)
            else:
                self._cancel_telegram_pairing_expiry_task()

    async def stop_notification_poller(self):
        """Cleanly cancel and await the Telegram two-way long-poll and pairing-expiry tasks."""
        expiry_task = self._telegram_pairing_expiry_task
        self._telegram_pairing_expiry_task = None
        self._telegram_pairing_expiry_at = None
        if (
            expiry_task is not None
            and not expiry_task.done()
            and expiry_task is not asyncio.current_task()
        ):
            expiry_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await expiry_task
        task = self._telegram_poller_task
        self._telegram_poller_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def _notify_event(self, event):
        if not self.management:
            return
        notifications = getattr(self.management, 'notifications', None)
        dispatch_fn = getattr(notifications, 'dispatch', None)
        if not callable(dispatch_fn):
            return
        try:
            results = await dispatch_fn(event)
        except Exception:
            async with self.lock:
                self.state['notificationError'] = 'Notification delivery failed. Check notification settings in Amplifier.'
                self._publish_changes(globals={'notificationError'})
            return
        if not results:
            return
        errors = [r for r in results if r.status == 'error']
        sent = [r for r in results if r.status == 'sent']
        async with self.lock:
            self.state['notificationSettings'] = notifications.public()
            changed = {'notificationSettings'}
            if errors:
                self.state['notificationError'] = errors[0].detail or 'Notification delivery failed. Check notification settings in Amplifier.'
                changed.add('notificationError')
            elif sent and self.state.get('notificationError'):
                self.state['notificationError'] = None
                changed.add('notificationError')
            self._publish_changes(globals=changed)

    async def _notify_completion(self,session,generation):
        if not self.management:
            return
        notifications = getattr(self.management, 'notifications', None)
        if not callable(getattr(notifications, 'dispatch', None)):
            try:
                await notifications.send(session, generation)
            except Exception:
                async with self.lock:
                    self.state['notificationError'] = 'Notification delivery failed. Check notification settings in Amplifier.'
                    self._publish_changes(globals={'notificationError'})
            return
        identity = generation.get('generation_id') if isinstance(generation, dict) else None
        if not identity:
            return
        from .notifications import NotificationEvent
        event = NotificationEvent(
            kind='completed',
            event_id=str(identity),
            session_id=session.get('id') if isinstance(session, dict) else None,
            title=(session.get('title') if isinstance(session, dict) else None) or 'Amplifier',
            summary=generation.get('text') if isinstance(generation, dict) else None,
        )
        await self._notify_event(event)

    def state_resource(self, identity):
        from .state_storage import resource
        return resource(self.db, identity)

    async def app_bridge(self, operation, args, session_id):
        from .collaboration import PRINCIPAL, BINDING
        token = PRINCIPAL.set(args.get('_runtimeSessionId'))
        binding_token = BINDING.set(args)
        try:
            return await self._bound_app_bridge(operation, args, session_id)
        except Exception as exc:
            if args.get('_handoffSnapshot') is not None:
                from .handoff_drain import failed_disposition
                try:
                    async with self.lock:
                        disposition = failed_disposition(self, session_id, operation, args)
                    if disposition is not None:
                        exc._handoff_disposition = disposition
                except Exception:
                    pass  # An unreadable receipt remains unknown, never absent.
            raise
        finally:
            PRINCIPAL.reset(token)
            BINDING.reset(binding_token)

    async def _bound_app_bridge(self, operation, args, session_id):
        # app_bridge retains the authenticated worker envelope in BINDING.
        # Operation schemas receive public args, not transport-only fields.
        # Remove only known fields: arbitrary extras must still be validated.
        transport = args
        args = {key: value for key, value in args.items()
                if key not in {'_generationId', '_runtimeSessionId', '_inputBindings', '_inputClients',
                               '_workOrigin', '_workDispatchGuarded', '_responseMode', '_childOrigin', '_runtimeOwnerId',
                               '_handoffSnapshot', '_mcpSkillAuthority', '_jobCallId'}
                and (operation == 'capacity.admit' or key not in {'_handoffDrain', '_nativeChild'})}
        from .workspace_work_effects import APP_EFFECT, app_request
        token = APP_EFFECT.set(app_request(operation, args, session_id))
        try:
            return await self._client_app_bridge(operation, args, session_id, transport)
        finally:
            APP_EFFECT.reset(token)

    async def _client_app_bridge(self, operation, args, session_id, transport):
        if operation == "mcp.skills":
            return await self.smart_tools.skills_bridge.call(args, session_id, transport)
        if '_inputClients' not in transport:
            return await self._app_bridge(operation, args, session_id)
        # The worker stamps this from accepted inputs, replacing any tool args.
        # Do not inherit the browser context captured when the runtime started.
        clients = transport['_inputClients']
        identity = (clients[0] if isinstance(clients, list) and clients
                    and all(isinstance(value, str) and value and value == clients[0] for value in clients) else None)
        origin = {'clientId': identity, 'status': 'client' if identity else 'unavailable'}
        with self.clients.bind(identity if identity in self.clients.records else None):
            return await self._app_bridge(operation, args, session_id, input_origin=origin)

    async def _app_bridge(self, operation, args, session_id, *, input_origin=None):
        # Never fall back to a local call when the caller supplied a target.
        if 'target' in args or (operation == 'get_state' and args.get('path') == '/linkedInstances'):
            from .linked_instances import agent_route
            self.collaboration.active_binding(self._session(session_id, hydrate=False))
            return await agent_route(self.linked_instances, operation, args)

        if operation not in {'capacity.admit', 'capacity.abandoned'} and self.side_chats.contains(session_id):
            from .side_chat import refuse as refuse_side_chat
            raise refuse_side_chat('A side chat has no app access.')
        if operation == 'context.prepare':
            from .preparation_context import OPERATIONS, SECTION_TIMEOUT
            async def read(name):
                try:
                    value = await asyncio.wait_for(self._app_bridge(
                        name, args if name == 'context.manifest' else {},
                        session_id, input_origin=input_origin), SECTION_TIMEOUT)
                    return name, {'available': True, 'value': value}
                except Exception:
                    # Partial coverage remains explicit; one unavailable source
                    # must not turn other current sections into empty context.
                    return name, {'available': False}
            return dict(await asyncio.gather(*(read(name) for name in OPERATIONS)))
        if operation == 'work.effect.check':
            from .workspace_work_effects import check
            from .performance_diagnostics import active_bridge, mark
            # Private worker transport only. This synchronous read is a Work
            # precondition, not a reusable permission or delayed-effect grant.
            timing = active_bridge()
            mark(timing, 'lock.start')
            async with self.lock:
                mark(timing, 'lock.end')
                return check(self.work_invocation, session_id, args)
        if operation == 'work.invocation.revalidate':
            if set(args) != {'version'} or not isinstance(args['version'], str) or len(args['version']) > 64:
                raise AppError('Revalidation requires only the observed invocation version.')
            from .child_execution import QUEUED_DELEGATE
            from .collaboration import BINDING, queued_delegate_generation
            binding = BINDING.get() or {}
            queued_token = None
            if '_jobCallId' in binding and '_childOrigin' not in binding:
                target = self._session(session_id, hydrate=False)
                queued = queued_delegate_generation(self, target, call_id=binding.get('_jobCallId'), tool_name='delegate')
                if queued is None:
                    raise AppError('The originating background job execution scope is no longer valid.',
                                   409, code='work_execution_scope_invalid')
                queued_token = QUEUED_DELEGATE.set((target['id'], queued))
            try:
                required, _ = self.work_invocation.required(session_id)
            finally:
                if queued_token is not None:
                    QUEUED_DELEGATE.reset(queued_token)
            return {'current': required['status'] == 'available' and required['version'] == args['version'],
                    'required': required, 'effectAuthorized': False}
        if operation == 'configuration.effect.admit':
            from .configuration_recovery import authorize
            async with self.lock:
                return authorize(self.management, session_id, args)
        if operation == "coordination.continuation_ready":
            return self.collaboration.continuation_ready(session_id, args)
        if operation == "coordination.admit":
            return self.collaboration.admission(session_id, args)
        if operation == "coordination.current":
            from .workspace_awareness import packet
            from .collaboration import PRINCIPAL
            from .coordination_guidance import assignment_orientation
            session = self._session(session_id, hydrate=False)
            reference = self._session(session_id, hydrate=False).get("coordinationReference", {
                "sessionId": session_id, "grants": [], "requests": [], "bounded": True,
                "detail": "No retained collaboration reference; discover current coordination.context."})
            return {**reference, 'awareness': packet(self, session_id, principal=PRINCIPAL.get()),
                    'assignment': assignment_orientation(session, self.assignments.summary(session), PRINCIPAL.get()),
                    'work': self.work_invocation.current(session_id)}
        def visual_origin(explicit=None):
            if input_origin is None:
                return
            identity = input_origin['clientId']
            if identity is None or explicit not in (None, identity):
                raise AppError("Screen consent requires one originating browser; another client's consent cannot be borrowed.",
                               409, code='visual_owner')
            from .agent_canvas import target
            target(self, session_id, identity, required=True, connected_only=True)

        def agent_snapshot(client_id=None, **options):
            from .agent_canvas import state
            if input_origin is not None and client_id is None:
                client_id = input_origin['clientId']
                options.update(connected_only=True, allow_detached=True, detached=client_id is None)
            snapshot = state(self, session_id, client_id, **options)
            if input_origin is not None:
                origin_id = input_origin['clientId']
                live = origin_id in snapshot['canvasContext']['connectedClientIds']
                meta = self.clients.transport_metadata(origin_id)
                snapshot['inputOrigin'] = {**input_origin, 'status': 'client' if live else 'unavailable', **meta}
                if not live or snapshot['canvasContext']['clientId'] != origin_id:
                    snapshot['computerVisual'] = {'available': False, 'captureMode': 'explicit-frame',
                                                 'reason': 'Screen consent requires the connected originating browser.'}
            return redact_side_chats(snapshot)

        if operation == 'observation.admit':
            return self.observations.authorize_admission(session_id, args)
        if operation == 'memory.context':
            return await self.recall.personalization.context(session_id, expected=args.get('expected'))
        if operation == 'message.reactions.context':
            from .message_interactions import reaction_context
            # A previous publication failure leaves progress dirty. Do not
            # describe an unsaved in-memory annotation as committed context.
            async with self.lock:
                if getattr(self, '_progress_dirty', False):
                    self._commit_pending_progress()
                return reaction_context(self._session(session_id, hydrate=False))
        if operation == "questions.admit":
            async with self.lock:
                self._session(session_id)
                values = args.get("questionIds")
                if (not isinstance(values, list) or len(values) > 32
                        or any(not isinstance(q, str) or not 1 <= len(q) <= 200 for q in values)
                        or len(set(values)) != len(values)):
                    raise AppError("Invalid required question IDs")
                for question_id in values:
                    self.questions.answer_for_dependency(session_id, question_id)
                return {"admitted": True, "questionIds": values}
        if operation == 'integration.admit':
            from .integration_validation import admit
            return await admit(self, session_id, args.get('id'), args.get('command'))
        if operation == "operations.observe":
            from .collaboration import BINDING
            return await self.operations.observe(session_id, args["runtimeSessionId"], args["event"],
                runtime_owner_id=(BINDING.get() or {}).get('_runtimeOwnerId'))
        if operation == "computer.visual.read":
            visual_origin()
            if input_origin is not None:
                visual = self.computer_visual.clients.get(input_origin['clientId'])
                if visual is None or args.get('captureId') not in visual.receipts:
                    raise AppError("This capture belongs to another originating browser.", 409, code='visual_owner')
            return self.computer_visual.read(session_id, args.get("captureId"))
        if operation == "voice.visual.read":
            return self.voice_visual.read(session_id, args.get("captureId"))
        if operation == "outputs.image.read":
            return await self.outputs.image_async(session_id, args.get('id'), args.get('sha256'), scope=args.get('scope', 'workspace'))
        if operation == "outputs.images.read":
            return await self.outputs.images_async(session_id, args.get('images'), scope=args.get('scope', 'workspace'))
        if operation in {'context.manifest', 'context.read'}:
            bindings = args.get('_contextBindings', [])
            async with self.lock:
                if operation == 'context.manifest':
                    result = self.surface_context.manifest(session_id, bindings)
                    return {**result, 'inputIds': args.get('_contextInputs', [])}
                return self.surface_context.read(session_id, args, bindings)
        if operation == "capacity.admit":
            from .model_admission import admit
            return await admit(self, session_id, args)
        if operation == 'capacity.abandoned':
            from .capacity import abandoned
            return await abandoned(self, session_id, args)
        if operation == "history":
            from .history_query import query_history
            return await query_history(self, args, session_id)
        if operation in {"get_state", "state.get"}:
            if args.get('path') == '/settings/catalog':
                from .settings_navigation import settings_catalog
                try:
                    return settings_catalog(args.get('query'))
                except ValueError as exc:
                    raise AppError(str(exc)) from None
            await self._flush_pending_progress()
            from .agent_state import read_state
            return read_state(agent_snapshot(args.get('clientId')), args, session_id=session_id, resolve=self.state_resource, directory=self.directory)
        if operation in {"list_actions", "actions.list"}:
            from .agent_actions import read_actions
            return read_actions(self.get_actions(), args)
        if operation in {"dispatch", "action.dispatch"}:
            from .agent_state import read_state
            from .collaboration import BINDING
            receipt_mode = (args.get('responseMode') == 'receipt'
                            or (BINDING.get() or {}).get('_responseMode') == 'receipt')
            action_args=copy.deepcopy(args.get('args',{}))
            if args['action'] == 'session.selection':
                return await self.dispatch(args['action'], action_args, origin='agent',
                    include_state=False, caller_session_id=session_id)
            if args['action'] == 'coordination.list':
                # Retain the compact domain-return contract, but do not run the
                # general bridge's owner admission, flush or snapshot path.
                from .agent_receipts import domain_receipt
                result = await self.dispatch(args['action'], action_args, origin='agent',
                    command_id=args.get('id'), expected_revision=args.get('expectedRevision'),
                    include_state=False, caller_session_id=session_id)
                if receipt_mode:
                    from .agent_receipts import compact_receipt
                    return compact_receipt(result, action=args['action'], session_id=session_id,
                        revision=self.state['revision'], command_id=args.get('id'))
                return domain_receipt(result, action=args['action'], session_id=session_id,
                                      revision=self.state['revision'])
            if args['action'] in {'chats.search', 'recall.status', 'recall.refresh', 'workspace.previewFile', 'workspace.environments.removal.read', 'workspace.environments.removal.list', 'assignment.brief', 'conversation.configuration', 'instanceBranding.get', 'context.maintenance.status', 'newChat.default.get'}:
                # Do not infer nativeProject, flush progress or build a snapshot:
                # even _session(hydrate=False) admits dormant owners. Each passive
                # action validates its own caller scope without runtime demand.
                return await self.dispatch(args['action'], action_args, origin='agent',
                    command_id=args.get('id'), include_state=False, caller_session_id=session_id)
            # Resolve native aliases before the existing caller-ownership checks;
            # aliases never authorize a different conversation.
            from .session_identity import resolve
            key = 'sessionId' if action_args.get('sessionId') else 'id' if args['action'] in SESSION_ID_ACTIONS else None
            if key and action_args.get(key):
                try:
                    row = self.directory.resolve(action_args[key], action_args.get('nativeProject'))
                except ValueError as exc:
                    raise AppError(str(exc), 409) from None
                if row:
                    action_args[key] = row['id']
            schedule_read = args['action'] in {'schedule.list', 'schedule.read', 'schedule.overview'}
            if schedule_read and args['action'] != 'schedule.overview':
                # The app instance is the authenticated user's library. Reads
                # may inspect another registered chat; mutations stay caller-owned.
                action_args.setdefault('sessionId', session_id)
                self._session(action_args['sessionId'], hydrate=False)
            if (args['action'].startswith(('question.', 'task.', 'schedule.', 'observation.', 'capacity.')) and not schedule_read) or (args['action'] == 'runtime.control' and action_args.get('operation', '').startswith(('task.', 'capacity.'))):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Task, question, and schedule actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] in {'task.get', 'task.history', 'task.detail', 'task.receipt'} or (
                    args['action'] == 'runtime.control' and isinstance(action_args.get('operation'), str) and action_args['operation'] in
                    {'task.get', 'task.history', 'task.detail', 'task.receipt'}):
                # Caller ownership was checked above. Avoid the later
                # _session(nativeProject), pending-progress flush and full
                # agent snapshot, which would turn this into an active read.
                return await self.dispatch(args['action'], action_args, origin='agent',
                    command_id=args.get('id'), expected_revision=args.get('expectedRevision'),
                    include_state=False, caller_session_id=session_id)
            if args['action'].startswith('worktree.'):
                # The canonical worktree owner checks commissioned-manager scope.
                action_args.setdefault('sessionId', session_id)
            if args['action'].startswith('portability.') and args['action'] not in {'portability.stage', 'portability.activate', 'portability.discard'}:
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Worktree actions must target the calling task.', 409)
                action_args['sessionId'] = session_id
            if args['action'] in {'context.recovery.request', 'context.recovery.status'} or (
                    args['action'] == 'runtime.control' and str(action_args.get('operation', '')).startswith(('native.', 'context.recovery.'))):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Context recovery belongs to the calling conversation.' if args['action'].startswith('context.recovery.') or str(action_args.get('operation', '')).startswith('context.recovery.') else 'Native provider actions belong to the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] == 'runtime.control' and action_args.get('operation') == 'tool.invoke':
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Tool invocation must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] == 'bundle.default' and action_args.get('scope') == 'workspace':
                action_args.setdefault('workspace', self._session(session_id, hydrate=False)['workspace'])
            if args['action'].startswith(('operations.', 'kernels.')):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Operation actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'].startswith(('recall.','memory.')):
                if action_args.get('sessionId',session_id) != session_id:
                    raise AppError('Recall actions must identify the calling conversation.',409)
                action_args['sessionId'] = session_id
            if args['action'].startswith(('computers.', 'ink.')):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Computer access must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'].startswith('verification.'):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Verification actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'].startswith('providerHandoff.'):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Provider handoff actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'].startswith('secrets.'):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Private secret actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'].startswith(('voice.visual.', 'computer.visual.')):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Visual capture must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] in {'canvas.openFile', 'canvas.openAttachment'}:
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('File navigation must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] in MESSAGE_INTERACTIONS or args['action'] == 'canvas.reference' or args['action'].startswith(('canvas.apps.', 'canvas.versions.')):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Surface actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'].startswith('outputs.'):
                if action_args.get('sessionId',session_id)!=session_id:
                    raise AppError('Output actions must target the calling conversation.',409)
                action_args['sessionId']=session_id
            if args['action'].startswith('publishing.'):
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Publishing actions must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] in {'session.sharePreview', 'session.shareList'}:
                if action_args.get('sessionId', session_id) != session_id:
                    raise AppError('Shares must target the calling conversation.', 409)
                action_args['sessionId'] = session_id
            if args['action'] in {'canvas.show','smartTools.call','smartTools.open','smartTools.readResource',
                                 'smartTools.eventsSubscribe','smartTools.subscribe','runtime.dependencies'}:
                action_args.setdefault('sessionId',session_id)
            if args['action'] in {'session.export', 'session.exportDeliver', 'feedback.excerpt.review', 'feedback.excerpt.stage'}:
                if action_args.get('id', session_id) != session_id:
                    raise AppError('Exports must target the calling conversation.', 409)
                action_args.setdefault('id', session_id)
            if action_args.get('sessionId') == session_id and session_id:
                from .session_identity import project as native_project
                action_args.setdefault('nativeProject', native_project(self._session(session_id, hydrate=False)))
            if args['action'] == 'canvas.views.command' and action_args.get('action') == 'canvas.reference':
                if action_args.get('args', {}).get('sessionId') != session_id:
                    raise AppError('References must target the calling conversation.', 409)
            if schedule_read:
                result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), include_state=False, caller_session_id=session_id)
                if args['action'] != 'schedule.overview':
                    result['result'] = {**result['result'], 'sessionId': action_args['sessionId'], 'readOnly': True}
                return result
            compact_smart_tool = args['action'].startswith('smartTools.')
            compact_domain_receipt = args['action'] in SETTINGS_ACTIONS or args['action'] in CLIENT_PREFERENCE_ACTIONS or args['action'].startswith(('session.handoff.', 'capability.', 'coordination.', 'worktree.', 'assignment.', 'integration.', 'workspace.', 'permissions.', 'providers.', 'configuration.', 'bundles.', 'modules.', 'sources.', 'locations.', 'outputs.', 'instanceBranding.', 'verification.', 'context.recovery.', 'secrets.', 'remoteInstall.', 'sideChat.')) or args['action'] == 'runtime.provenance' or (args['action'] == 'runtime.control' and str(action_args.get('operation', '')).startswith('context.recovery.'))
            task_action = action_args.get('operation') if args['action'] == 'runtime.control' else args['action']
            compact_task_receipt = (isinstance(task_action, str) and task_action in task_definitions(schema, string)
                                    or args['action'].startswith('assignment.task.'))
            compact_domain_receipt = compact_domain_receipt or compact_task_receipt
            if args['action'].startswith('profiling.'):
                # Profiling must not flush progress or build an unrelated
                # full-catalog agent snapshot merely to inspect host timings.
                return await self.dispatch(args['action'], action_args, origin='agent',
                                           command_id=args.get('id'), include_state=False,
                                           caller_session_id=session_id)
            canvas_client = None
            if args['action'].startswith('observation.'):
                from .collaboration import BINDING
                token = self.observations.input_bindings.set((BINDING.get() or {}).get('_inputBindings', []))
                try:
                    result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), caller_session_id=session_id, include_state=not receipt_mode)
                finally:
                    self.observations.input_bindings.reset(token)
            elif args['action'] in {'view.update', 'session.select'} or args['action'] in SETTINGS_NAVIGATION or args['action'].startswith('computer.visual.'):
                if args['action'].startswith('computer.visual.'):
                    visual_origin(action_args.get('clientId'))
                elif args['action'] != 'session.select' and input_origin is not None and not action_args.get('clientId') and input_origin['clientId'] is None:
                    raise AppError('Choose an explicit connected navigation target; the input has no single originating browser.',
                                   409, code='ui_client_required')
                from .agent_canvas import target
                requested_client = action_args.get('clientId', input_origin['clientId'] if input_origin is not None else None)
                if args['action'] == 'session.select':
                    from .client_navigation import retry_client
                    canvas_client = retry_client(self, args.get('id'), session_id, requested_client)
                    if canvas_client is None and requested_client is None and self.clients.current.get() is None:
                        raise AppError('Choose an explicit connected navigation target; the input has no single originating browser.',
                                       409, code='ui_client_required')
                if canvas_client is None:
                    canvas_client = target(self, session_id, requested_client, required=True, connected_only=True)[0]
                if args['action'] == 'session.select' and canvas_client is None:
                    raise AppError('Open the calling chat in a connected client first.', 409, code='ui_client_required')
                with self.clients.bind(canvas_client):
                    result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), expected_revision=args.get('expectedRevision'), caller_session_id=session_id, include_state=not receipt_mode and args['action'] != 'session.select')
            elif args['action'] in {'session.exportDeliver', 'feedback.excerpt.stage'}:
                from .agent_canvas import target
                from . import feedback_context
                requested = action_args.pop('clientId', input_origin['clientId'] if input_origin is not None else None)
                if args['action'] == 'feedback.excerpt.stage' and feedback_context.enabled(self, 'agent', session_id):
                    result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), caller_session_id=session_id, include_state=not receipt_mode)
                else:
                    canvas_client = target(self, session_id, requested, required=True, connected_only=True)[0]
                    if canvas_client is None:
                        raise AppError('Open the calling conversation in a connected browser before delivering an export.', 409)
                    with self.clients.bind(canvas_client):
                        result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), caller_session_id=session_id, include_state=not receipt_mode)
            elif args['action'] in {'canvas.openFile', 'canvas.openAttachment', 'canvas.reference', 'message.reply', 'message.replyClear', 'message.reveal'}:
                from .agent_canvas import target
                canvas_client = target(self, session_id, action_args.get('clientId'), required=True, connected_only=args['action'] in MESSAGE_INTERACTIONS)[0]
                with self.clients.bind(canvas_client):
                    result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), caller_session_id=session_id, include_state=not receipt_mode)
            elif args['action'] == 'smartTools.viewStatus':
                result = await self.dispatch(args['action'], action_args, origin='agent', caller_session_id=session_id, include_state=not receipt_mode)
                canvas_client = result['result'].get('clientId')
            elif args['action'] == 'canvas.show' and (action_args.get('presentation') == 'inline' or action_args.get('clientId')):
                from .agent_canvas import target
                requested_client = action_args.get('clientId', input_origin['clientId'] if input_origin is not None else None)
                canvas_client = target(self, session_id, requested_client, required=True)[0]
                with self.clients.bind(canvas_client):
                    result = await self.dispatch(args['action'], action_args, origin='agent',
                        command_id=args.get('id'), caller_session_id=session_id, include_state=not receipt_mode)
            elif args['action'] in {'canvas.select', 'smartTools.reconnectView', 'smartTools.reviewView'}:
                from .agent_canvas import selection_target
                canvas_client = selection_target(self, session_id, {**action_args, 'id': action_args.get('canvasId', action_args.get('id'))})
                if canvas_client is not None:
                    action_args['clientId'] = canvas_client
                with self.clients.bind(canvas_client):
                    result = await self.dispatch(args["action"], action_args, origin="agent", command_id=args.get("id"), expected_revision=args.get("expectedRevision"), caller_session_id=session_id, include_state=not receipt_mode)
            elif args['action'] in CLIENT_PREFERENCE_ACTIONS:
                origin_client = input_origin['clientId'] if input_origin is not None else None
                bound_client = self.clients.current.get()
                requested_client = action_args.get('clientId', origin_client if origin_client is not None else bound_client)
                if origin_client is not None and requested_client is not None and requested_client != origin_client:
                    raise AppError(
                        'Browser preference request targets a different client than the bound originating browser.',
                        409,
                        code='client_mismatch',
                    )
                if bound_client is not None and requested_client is not None and requested_client != bound_client:
                    raise AppError(
                        'Browser preference request targets a different client than the bound browser.',
                        409,
                        code='client_mismatch',
                    )
                if bound_client is None and requested_client is not None and requested_client in self.clients.records and self.clients.records[requested_client].get('kind') == 'web':
                    with self.clients.bind(requested_client):
                        result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), expected_revision=args.get('expectedRevision'), caller_session_id=session_id, include_state=False)
                else:
                    result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), expected_revision=args.get('expectedRevision'), caller_session_id=session_id, include_state=False)
            elif input_origin is not None and 'clientId' in action_args and (
                    args['action'].startswith(('canvas.views.', 'canvas.apps.', 'appearance.'))
                    or args['action'] == 'canvas.visibility'):
                # An explicit Canvas target is independent of screen consent.
                canvas_client = action_args['clientId']
                with self.clients.bind(canvas_client):
                    result = await self.dispatch(args['action'], action_args, origin='agent', command_id=args.get('id'), expected_revision=args.get('expectedRevision'), caller_session_id=session_id, include_state=not receipt_mode)
            else:
                result = await self.dispatch(args["action"], action_args, origin="agent", command_id=args.get("id"), expected_revision=args.get("expectedRevision"), caller_session_id=session_id, include_state=not (receipt_mode or compact_smart_tool or compact_domain_receipt))
            if compact_task_receipt:
                # Task dispatch already published its canonical cache or
                # reported publication unavailable with the committed receipt.
                # Unrelated progress publication must not lose that receipt.
                return result
            await self._flush_pending_progress()
            if args['action'] == 'session.select':
                # Selection deliberately leaves the caller. Do not substitute a
                # caller-scoped snapshot or expose the destination's private view.
                return {**result, 'state': {'revision': self.state['revision'], 'sessionId': session_id,
                    'clientId': canvas_client, '_stateAccess': {
                        'note': 'The receipt confirms host selection, not browser rendering. Ordinary get_state remains scoped to the calling chat.',
                        'readback': ([{'operation': 'dispatch', 'args': {'action': 'session.selection',
                            'args': {'commandId': args['id']}}}] if args.get('id') else [])}}}
            if receipt_mode:
                from .agent_receipts import compact_receipt
                return compact_receipt(result, action=args['action'], session_id=session_id,
                    revision=self.state['revision'], client_id=canvas_client, command_id=args.get('id'),
                    operation=action_args.get('operation'))
            if compact_domain_receipt:
                # The exact domain receipt already carries admission, correlation
                # and result evidence. Repeating the app overview on each tool
                # call can exhaust a single, non-compactable human turn.
                from .agent_receipts import domain_receipt
                return domain_receipt(result, action=args['action'], session_id=session_id,
                                      revision=self.state['revision'], operation=action_args.get('operation'))
            if compact_smart_tool:
                context = {'revision': self.state['revision'], 'sessionId': session_id,
                           '_stateAccess': {'note': 'Use smartTools.readResult with the receipt operationId to read status and results. Use get_state with a JSON Pointer for other app state.'}}
                if result.get('operationId'):
                    result['read'] = {'action': 'smartTools.readResult', 'args': {'operationId': result['operationId']}}
            elif args['action'].startswith(('canvas.apps.', 'canvas.versions.')):
                from .agent_state import surface_context
                context = surface_context(self.state, session_id, self.clients.records)
            else:
                context = read_state(agent_snapshot(canvas_client, allow_detached=True, connected_only=args['action'] == 'view.update' or args['action'].startswith('computer.visual.')), {}, session_id=session_id, resolve=self.state_resource, directory=self.directory)
            return {**result, 'effects':[{'id':e.get('id'),'type':e.get('type')} for e in result.get('effects',[])], 'state':context}
        raise AppError("Unknown app bridge operation.")

    async def update_device(self, payload):
        bound = self.clients.current.get()
        if bound is not None and payload.get('clientId', bound) != bound:
            raise AppError('Device report belongs to another client.')
        client_id = bound or str(payload.get("clientId") or "browser")[:100]
        self.state["devices"][client_id] = {**payload, "updatedAt": time.time()}
        # Rendered controls are live observations, reset on startup. Agents read
        # them directly; no durable command or browser projection changed.

    def _check_voice_owner(self, session_id, transfer_id):
        try:
            if self.portability.write_context(session_id) != transfer_id:
                raise ValueError('This voice call predates the task transfer; its late events cannot change the task.')
        except ValueError as exc:
            raise AppError(str(exc), 409) from exc

    async def record_voice_transcript(self, role, text, *, voice_id, item_id, append=False, session_id=None, transfer_id=None):
        async with self.lock:
            session = self._session(session_id)
            self._check_voice_owner(session['id'], transfer_id)
            existing = next((m for m in session["messages"] if m.get("voiceId") == voice_id and m.get("voiceItemId") == item_id), None)
            if existing:
                existing["text"] = existing["text"] + text if append else text
                from .chat_navigation import touch_independent_activity
                touch_independent_activity(session)
            else:
                self._message(session, role, text, "call", voiceId=voice_id, voiceItemId=item_id, inputOrigin='voice')
            self._publish_changes(sessions={session['id']})

    async def set_voice_status(self, payload):
        async with self.lock:
            call=getattr(self.voice_service, 'call', None)
            if call and (payload.get('id') and payload['id'] != getattr(call, 'id', None)
                         or payload.get('attemptId') and payload['attemptId'] != getattr(call, 'attempt_id', None)):
                return  # A late event cannot replace the currently owned call.
            self.state["voice"].update(payload)
            if self.state["voice"].get("status") != "connected":
                self.voice_visual.revoke()
            self.voice_visual.publish()

    async def voice_delegate(self, text, command_id, session_id=None, *, transfer_id=None, spoken_item_id=None):
        # Persist acceptance before scheduling, just like typed commands. A repeated
        # provider event or reconnect must never execute the same tool request twice.
        async with self.lock:
            self._check_voice_owner(self._session(session_id, hydrate=False)['id'], transfer_id)
        input_context = await self.surface_context.checkpoint(self._session(session_id, hydrate=False)['id'])
        async with self.lock:
            if work_paused(self.state):
                raise AppError("An ecosystem update is activating. Please retry in a moment.",409)
            session = self._session(session_id, hydrate=True)
            self._check_voice_owner(session['id'], transfer_id)
            if self.assignments.blocked(session):
                raise AppError('This assignment is stopped.', 409, code='assignment_stopped')
            if session.get('configurationBusy') or self.management and self.management.unresolved_configuration(session):
                raise AppError(self._configuration_busy_message(session), 409)
            if session.get('fileAccessPending'):
                from .chat_permissions import PENDING_DETAIL
                raise AppError(PENDING_DETAIL, 409)
            fingerprint = hashlib.sha256(json.dumps(["voice_delegate", session["id"], text]).encode()).hexdigest()
            previous = self.db.execute("SELECT fingerprint,receipt FROM commands WHERE id=?", (command_id,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise AppError("This voice command ID was already used with different contents.", 409)
                return {**json.loads(previous[1]), "duplicate": True}
            from .voice_continuity import active_pause_marker
            if active_pause_marker(session) is not None:
                raise AppError(
                    "Primary task is paused — say 'resume' to continue or 'cancel' to discard it before starting a new task.",
                    409,
                    code="task_paused",
                )
            from .update_drain import held
            if held(self):
                # A typed message is saved and sent after the update. A NEW voice
                # request has no saved bubble to hold, so refuse it here in plain
                # words instead of failing later inside the deferral. A repeated
                # command has returned its saved receipt above.
                raise AppError("An update is being installed. Nothing was sent; ask again in a moment.", 409)
            receipt = {"accepted": True, "inputId": command_id, "sessionId": session["id"], "delivery": "sending"}
            self.db.execute("INSERT INTO commands VALUES (?,?,?)", (command_id, fingerprint, json.dumps(receipt)))
            # The voice owner supplies the captured utterance ID. Text alone
            # cannot bind a spoken bubble to a canonical execution boundary.
            from .voice_input_projection import decode
            spoken = decode(text, command_id)
            if spoken and spoken_item_id:
                candidates = [row for row in session['messages']
                              if row.get('role') == 'user' and row.get('voiceId') == spoken['callId']
                              and row.get('voiceItemId') == spoken_item_id]
                if (len(candidates) == 1 and candidates[0].get('text', '').strip() == spoken['text']
                        and not candidates[0].get('voiceInputId')):
                    # delegate_live trims the request; normalize that same
                    # identified bubble, never find a match by text alone.
                    candidates[0]['text'] = spoken['text']
                    candidates[0]['voiceInputId'] = command_id
            session["status"] = "working"
            self._activity(session, "queued", "Sending voice request to Amplifier", reset=True)
            ensure_turn(session,command_id,text)
            self.voice_visual.bind_input(session["id"], command_id)
            self.computer_visual.bind_input(session["id"], command_id)
            session.setdefault('surfaceInputs', {})[command_id] = input_context
            session['surfaceInputs'] = dict(list(session['surfaceInputs'].items())[-16:])
            self._publish_changes(sessions={session['id']})
            snapshot = copy.deepcopy(session)
        self._task(self._guard(self._send, (snapshot, text, command_id)))
        return receipt

    async def wait_for_response(self, session_id, input_id=None, after_count=0, timeout=120):
        # Text blocks can precede tools. Only loop-live's identified completion
        # event proves the manager has finished a turn for this input.
        queue = self.subscribe()
        try:
            async with asyncio.timeout(timeout):
                while True:
                    session = self._session(session_id)
                    for event in session.get("generations", []):
                        if (event.get('sessionId') != session_id
                                or event.get('rootSessionId', session_id) != session_id):
                            continue
                        if input_id and input_id not in event.get("input_ids", []):
                            continue
                        if event["event"] == "generation.finished":
                            from .session_projection import generation_response_text
                            result = {key: event.get(key) for key in
                                ("text", "generation_id", "input_ids", "active_job_ids", "disposition", "sessionId", "rootSessionId")}
                            result["text"] = generation_response_text(session, event)
                            return result
                        if event["event"] in {"generation.failed", "generation.detached"}:
                            raise AppError("The Amplifier turn ended without a completed response.")
                    if session["status"] == "read-only":
                        raise AppError("This conversation is in use elsewhere. Choose Continue here to resume.", 409, code="session_busy")
                    if self._native_status(session) in {"error", "stopped", "interrupted"}:
                        raise AppError(session.get("error", "Execution ended before the response completed."))
                    await queue.get()
        finally:
            self.unsubscribe(queue)

    async def _diagnostics_test(self, identity, generation):
        try:result=await self.diagnostics.test(identity,generation)
        except ValueError:result={'phase':'error','message':'Save this destination before testing it.'}
        if result is None:return  # The destination changed while its test was running.
        async with self.lock:
            self.state['diagnostics']['results']=copy.deepcopy(self.diagnostics.results)
            self.state['diagnostics']['lastResult']={'action':'diagnostics.test',**result}
            self._publish_changes(globals={'diagnostics'})

    def begin_shutdown(self):
        """Fence lifecycle admission before the HTTP host yields during shutdown."""
        self.closed = True
        begin = getattr(self.runtime, 'begin_shutdown', None)
        if begin:
            begin()

    def authorize_deep_verification(self, session_id: str, *, authorized: bool = True) -> bool:
        """Grant or revoke host-backed deep verification spend authorization for one session."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string.")
        granted = bool(authorized)
        previous = session_id in self._deep_verification_grants
        if granted:
            self._deep_verification_grants.add(session_id)
        else:
            self._deep_verification_grants.discard(session_id)
        if previous != granted:
            self._publish_changes(sessions={session_id})
        return granted

    def is_deep_verification_authorized(self, session_id: str | None) -> bool:
        """Return True if ``session_id`` holds an active host-backed deep verification spend grant."""
        return (
            isinstance(session_id, str)
            and bool(session_id)
            and session_id in self._deep_verification_grants
            and session_id not in getattr(self, '_deleted_session_ids', ())
        )

    def pending_deletion_cleanups(self):
        from .managed_deletion import pending_cleanup_summary
        in_flight = {sid for sid, task in self.deletion_purge_tasks.items() if not task.done()}
        return pending_cleanup_summary(self.db, in_flight_ids=in_flight)

    async def close(self):
        if self._close_started:
            return
        self._close_started = True
        self._deep_verification_grants.clear()
        self.begin_shutdown()
        await self.stop_notification_poller()
        await self.prompt_suggestions.close()
        await self.external_returns.close()
        await self.external_conversations.close()
        lifecycle_tasks = [task for task in self._runtime_lifecycle_tasks
                           if task is not asyncio.current_task()]
        for task in lifecycle_tasks:
            task.cancel()
        await self.shell.resources.close()
        self.collaboration.close()
        await self.test_queue.close()
        if getattr(self, 'computers', None) is not None:
            close_guest = getattr(self.computers, 'close_guest_bridges', None)
            if callable(close_guest):
                with suppress(Exception):
                    close_guest()
        from .sandbox_guest_reach import prune_verification_exports
        for export_base in (
            (Path(self.outputs_dir) / 'verification-exports') if getattr(self, 'outputs_dir', None) else None,
            (Path(self.data_dir) / 'artifacts' / 'verification-exports') if getattr(self, 'data_dir', None) else None,
        ):
            if export_base is not None:
                with suppress(Exception):
                    prune_verification_exports(export_base)
        from .test_environment_setup import close as close_test_setup
        await close_test_setup(self)
        await self.performance_diagnostics.close()
        if getattr(self, "profiling_host", None):
            await self.profiling_host.close()
        from .storage_migration import close_maintenance
        await close_maintenance(self)
        if lifecycle_tasks:
            await asyncio.gather(*lifecycle_tasks, return_exceptions=True)
        await self.voice_visual.close()
        await self.computer_visual.close()
        if getattr(self, 'provider_handoff', None) is not None:
            self.provider_handoff.close()
        if getattr(self, 'setup_proxy', None) is not None:
            self.setup_proxy.close()
        if getattr(self, 'browser_handoff', None) is not None:
            self.browser_handoff.close()
        if getattr(self, 'private_secrets', None) is not None:
            self.private_secrets.close()
        await self.schedules.close()
        if getattr(self, '_storage_scans', None):
            await self._storage_scans.close()
        await self.observations.close()
        await self.recall.personalization.close()
        await self.worktrees.close()
        await self.publishing.close()
        await self.portability.close()
        async with self.runtime_lifecycle_lock:
            if self.runtime:
                await self.runtime.close()
        await self.warmup.close()
        from .managed_deletion import wait_pending_purges
        await wait_pending_purges(self, timeout=30.0)
        await self.history.close()
        await self.event_log_view.close()
        if self.update_manager:
            await self.update_manager.close()
        if self.management:
            for manager in (self.management.setup_manager, self.management.global_setup_manager, *self.management.workspace_setup_managers.values()):
                if manager:await manager.close()
        for task in list(self.tasks):
            if task in self.workspace_setup_tasks:
                continue  # Thread/Git completion must settle before the DB closes.
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.smart_tools:
            await self.smart_tools.close()
        if self.management:
            await self.management.provider_catalog.close()
        await self.diagnostics.close()
        if getattr(self, '_progress_dirty', False):
            self._commit_pending_progress()
        self._save_full(reason='Shutdown reconciliation of durable controller stores')
        resource_scan = getattr(self, '_resource_scan', None)
        if resource_scan is not None:
            resource_scan.close()
            self._resource_scan = None
        await self.operations.close()
        self.schedules.store.close()
        self.observations.store.close()
        await self.recall.close()
        if getattr(self, 'status_emitter', None):
            await self.status_emitter.close()
        if getattr(self, 'directory', None) is not None:
            self.directory.close()
        self.db.close()
