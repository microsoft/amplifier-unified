"""Deterministic fast desktop reflexes routed through Computers.dispatch.

Reversible, unambiguous voice commands (scroll, close an identified tab,
back/forward navigation, focus a uniquely matched window or browser profile,
clear answer ink) bypass the frontier reasoning turn while preserving host
admission, update-drain checks, Reach work/selection fencing, compact session
receipts, and monotonic timing telemetry.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .errors import AppError
from .updates import work_paused

_FILLER_PREFIX = re.compile(
    r"^(?:(?:ok(?:ay)?|alright|all right|yeah|yep|yes|hey|uh|um|well|please|now|so)[,\s]+)+",
    re.I,
)
_CORRECTION_PREFIX = re.compile(
    r"^(?:(?:actually(?:\s*,?\s*no)?|wait(?:\s*,?\s*no)?|sorry(?:\s*,?\s*no)?|never\s*mind|no)[,\s]+)+",
    re.I,
)
_POLITE_NO_PREFIX_RE = re.compile(
    r"^no(?:[,\s]+(?:thanks|thank\s+you|worries|problem|probs|big\s+deal|rush))\b",
    re.I,
)
_POLITE_PREFIX = re.compile(
    r"^(?:(?:go ahead and|go and|can you|could you|would you|please|let'?s(?:\s+just)?|just)\s+)+",
    re.I,
)
_POLITE_SUFFIX = re.compile(r"(?:[,\s]+(?:please|for me|now))+$", re.I)

_SCROLL_TOP = re.compile(
    r"^(?:(?:scroll|go|jump)(?:\s+back)?(?:\s+all\s+the\s+way)?\s+(?:to\s+(?:the\s+)?top|up\s+to\s+(?:the\s+)?top)|"
    r"scroll\s+all\s+the\s+way\s+up|back\s+to\s+(?:the\s+)?top)$",
    re.I,
)
_SCROLL_BOTTOM = re.compile(
    r"^(?:(?:scroll|go|jump)(?:\s+back)?(?:\s+all\s+the\s+way)?\s+(?:to\s+(?:the\s+)?bottom|down\s+to\s+(?:the\s+)?bottom)|"
    r"scroll\s+all\s+the\s+way\s+down|back\s+to\s+(?:the\s+)?bottom)$",
    re.I,
)
_SCROLL_DOWN = re.compile(
    r"^(?:scroll(?:\s+back)?(?:\s+the)?(?:\s+page)?\s+down(?:\s+a\s+(?:little|bit))?|page\s+down)$",
    re.I,
)
_SCROLL_UP = re.compile(
    r"^(?:scroll(?:\s+back)?(?:\s+the)?(?:\s+page)?\s+up(?:\s+a\s+(?:little|bit))?|page\s+up)$",
    re.I,
)
_SCROLL_MORE = re.compile(
    r"^(?:scroll\s+)?(?:a\s+)?(?:little|bit)\s+more$|^scroll\s+more$",
    re.I,
)
_CLOSE_TAB = re.compile(r"^close\s+(?:this|that|the|current)?\s*tab$", re.I)
_NAV_BACK = re.compile(r"^(?:go\s+back|navigate\s+back|back\s+a\s+page)$", re.I)
_NAV_FORWARD = re.compile(r"^(?:go\s+forward|navigate\s+forward|forward\s+a\s+page)$", re.I)
_CLEAR_INK = re.compile(
    r"^clear\s+(?:the\s+|all\s+)?(?:ink|screen|annotations?|drawings?|overlay)$",
    re.I,
)
# Only explicit window/profile switching verbs; never grab conversational "show me..." or "go to...".
_FOCUS = re.compile(
    r"^(?:switch(?:\s+over|\s+back)?\s+to|focus(?:\s+on)?)\s+(.+)$",
    re.I,
)
_COMPOUND_RE = re.compile(
    r"\b(?:and\s+then|then\s+|after\s+that|also\s+|because|if\s+you|find\s+and)\b",
    re.I,
)

_SCROLL_CACHE_TTL_SECONDS = 15.0
_WORK_DOMAIN_MARKERS = ("work", "corp", "enterprise", "office", "company")


class _ReflexSuperseded(Exception):
    """Internal signal raised when a stale reflex is fenced before mutating."""


@dataclass(frozen=True)
class ReflexCommand:
    kind: str  # scroll | tab_close | back | forward | clear_ink | focus
    direction: int = 0
    amount: int = 600
    query: str = ""
    edge: str = ""  # "" | "top" | "bottom"
    correction: bool = False


@dataclass
class ReflexResult:
    handled: bool
    action: str = ""
    target: str = ""
    outcome: str = ""
    summary: str = ""
    error: str = ""
    duplicate: bool = False
    correction: bool = False


@dataclass
class VoiceTurnTiming:
    """Monotonic timeline marks compatible with PerformanceDiagnostics.record_runtime_timing."""

    kind: str = "voice.copilot"
    marks: dict[str, int] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def mark(self, name: str, at_ns: int | None = None) -> None:
        self.marks[name] = time.monotonic_ns() if at_ns is None else at_ns

    def snapshot(self, outcome: str) -> dict[str, Any]:
        wire_outcome = "failed" if outcome in {"error", "reflex_error", "failed"} else "completed"
        return {
            "kind": self.kind,
            "operation": outcome,
            "outcome": wire_outcome,
            "marks": dict(self.marks),
            **self.meta,
        }


_SESSION_REFLEX_STATE: dict[str, dict[str, Any]] = {}


def reset_session_reflex_state(session_id: str | None = None) -> None:
    if session_id is None:
        _SESSION_REFLEX_STATE.clear()
    else:
        _SESSION_REFLEX_STATE.pop(session_id, None)


def _strip_correction_and_normalize(text: str) -> tuple[str, bool]:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    cleaned = re.sub(r"[.!?]+$", "", cleaned).strip()
    cleaned = re.sub(r"\b(\w+)-\1\b", r"\1", cleaned, flags=re.I)
    correction = False
    for _ in range(4):
        prev = cleaned
        cleaned = _FILLER_PREFIX.sub("", cleaned).strip()
        if not _POLITE_NO_PREFIX_RE.match(cleaned):
            corr = _CORRECTION_PREFIX.match(cleaned)
            if corr:
                remainder = cleaned[corr.end():].strip()
                if remainder:
                    correction = True
                    cleaned = remainder
        cleaned = _POLITE_PREFIX.sub("", cleaned).strip()
        cleaned = _POLITE_SUFFIX.sub("", cleaned).strip()
        if cleaned == prev:
            break
    return cleaned, correction


def is_correction_utterance(text: str) -> bool:
    """Return True when the utterance begins with a spoken mid-flight correction prefix."""
    cleaned, correction = _strip_correction_and_normalize(text)
    return bool(correction and cleaned)


def _normalize_utterance(text: str) -> str:
    cleaned, _ = _strip_correction_and_normalize(text)
    return cleaned


def match_reflex(text: str, *, session_id: str | None = None) -> ReflexCommand | None:
    """Return a bounded, reversible reflex command or None (escalate to Amplifier)."""
    cleaned, correction = _strip_correction_and_normalize(text)
    if not cleaned or len(cleaned) > 120 or _COMPOUND_RE.search(cleaned):
        return None
    if _SCROLL_TOP.match(cleaned):
        return ReflexCommand(kind="scroll", direction=-1, amount=0, edge="top", correction=correction)
    if _SCROLL_BOTTOM.match(cleaned):
        return ReflexCommand(kind="scroll", direction=1, amount=0, edge="bottom", correction=correction)
    if _SCROLL_DOWN.match(cleaned):
        amount = 300 if re.search(r"\b(?:little|bit)\b", cleaned, re.I) else 600
        return ReflexCommand(kind="scroll", direction=1, amount=amount, correction=correction)
    if _SCROLL_UP.match(cleaned):
        amount = 300 if re.search(r"\b(?:little|bit)\b", cleaned, re.I) else 600
        return ReflexCommand(kind="scroll", direction=-1, amount=amount, correction=correction)
    if _SCROLL_MORE.match(cleaned) and session_id:
        prev = _SESSION_REFLEX_STATE.get(session_id, {})
        direction = prev.get("last_scroll_direction")
        at = prev.get("last_scroll_at", 0.0)
        if direction in (-1, 1) and time.monotonic() - at < _SCROLL_CACHE_TTL_SECONDS:
            return ReflexCommand(kind="scroll", direction=direction, amount=350, correction=correction)
        return None
    if _CLOSE_TAB.match(cleaned):
        return ReflexCommand(kind="tab_close", correction=correction)
    if _NAV_BACK.match(cleaned):
        return ReflexCommand(kind="back", correction=correction)
    if _NAV_FORWARD.match(cleaned):
        return ReflexCommand(kind="forward", correction=correction)
    if _CLEAR_INK.match(cleaned):
        return ReflexCommand(kind="clear_ink", correction=correction)
    match = _FOCUS.match(cleaned)
    if match:
        target_phrase = match.group(1).strip()
        target_phrase = re.sub(r"^(?:my|the)\s+", "", target_phrase, flags=re.I).strip()
        if not target_phrase or len(target_phrase) > 64 or target_phrase.lower() in {"it", "that", "this", "there"}:
            return None
        return ReflexCommand(kind="focus", query=target_phrase, correction=correction)
    return None


def _extract_reach_payload(response: Any) -> Any:
    if not isinstance(response, dict):
        return response
    inner = response.get("result", response)
    if isinstance(inner, dict) and isinstance(inner.get("content"), list):
        for item in inner["content"]:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                try:
                    return json.loads(item["text"])
                except ValueError:
                    return item["text"]
    return inner


def _reach_error_info(response: Any) -> tuple[bool, str, str, str | None, str | None]:
    """Return (is_error, code, message, effect, work_handle) from a Reach response."""
    inner = response.get("result", response) if isinstance(response, dict) else {}
    data = _extract_reach_payload(response)
    if isinstance(inner, dict) and inner.get("isError"):
        detail = inner.get("structuredContent")
        if isinstance(detail, dict) and detail.get("code") == "reobserve_required":
            # The host gate rejects before dispatch: observing can safely
            # admit this new reflex, unlike an interrupted Reach mutation.
            return True, "reobserve_required", str(detail.get("message") or "Re-observe the screen."), "none", None
    if isinstance(data, dict):
        if isinstance(data.get("error"), dict):
            err = data["error"]
            details = err.get("details") if isinstance(err.get("details"), dict) else {}
            return (
                True,
                str(err.get("code") or ""),
                str(err.get("message") or err.get("code") or "Action failed."),
                details.get("effect", "none" if err.get("code") == "reobserve_required" else None),
                details.get("work"),
            )
        res = data.get("result")
        if isinstance(res, dict) and res.get("status") in {"not_started", "failed", "error"}:
            return (
                True,
                str(res.get("code") or ""),
                str(res.get("message") or res.get("code") or "Action did not run."),
                res.get("effect"),
                res.get("work"),
            )
    if isinstance(inner, dict) and inner.get("isError"):
        return True, "", str(data or "Action failed."), None, None
    return False, "", "", None, None


async def _reach_call(computers, session_id: str, method: str, params: dict[str, Any], *, command_id: str) -> Any:
    return await computers.dispatch(
        "computers.call",
        {
            "sessionId": session_id,
            "name": "amplifier_reach_call",
            "arguments": {"method": method, "params": params},
        },
        origin="agent",
        caller=session_id,
        command_id=command_id,
    )


def _extract_scroll_metrics(response: Any) -> tuple[float, float] | None:
    """Extract numeric (scrollY, maxScrollY) from Playwright or CDP eval responses."""
    cur = _extract_reach_payload(response)
    for _ in range(6):
        if not isinstance(cur, dict):
            return None
        sy = cur.get("scrollY")
        msy = cur.get("maxScrollY")
        if (
            not isinstance(sy, bool)
            and not isinstance(msy, bool)
            and isinstance(sy, (int, float))
            and isinstance(msy, (int, float))
            and math.isfinite(float(sy))
            and math.isfinite(float(msy))
        ):
            return float(sy), float(msy)
        if isinstance(cur.get("value"), dict):
            cur = cur["value"]
        elif isinstance(cur.get("result"), dict):
            cur = cur["result"]
        else:
            return None
    return None


async def _reach_action_fast(
    computers,
    session_id: str,
    method: str,
    params: dict[str, Any],
    *,
    command_id: str,
    observe_method: str | None = None,
    observe_params: dict[str, Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> Any:
    """Invoke a foreground Reach action with idle_seconds=0.0.

    Only retries on structured ``effect == "none"`` protocol rejections:
    - ``invalid_request`` naming ``idle_seconds`` (older Reach helper), or
    - ``reobserve_required`` / ``observation_required`` (binds a fresh ``work`` ref once).
    Never replays uncertain, interrupted, or partially completed mutations.
    """
    if cancel_check and cancel_check():
        raise _ReflexSuperseded()
    fast_params = {**params, "idle_seconds": 0.0}
    res = await _reach_call(computers, session_id, method, fast_params, command_id=command_id)
    is_err, code, msg, effect, work = _reach_error_info(res)
    if not is_err:
        return res

    # 1. Older Reach helper rejecting unknown idle_seconds with confirmed no-effect.
    if code == "invalid_request" and "idle_seconds" in msg and effect == "none":
        if cancel_check and cancel_check():
            raise _ReflexSuperseded()
        res = await _reach_call(computers, session_id, method, params, command_id=f"{command_id}:compat")
        is_err, code, msg, effect, work = _reach_error_info(res)
        if not is_err:
            return res
        fast_params = dict(params)

    # 2. Structured reobserve_required / observation_required with confirmed effect == "none".
    if code in {"reobserve_required", "observation_required"} and effect == "none":
        retry_params = dict(fast_params)
        observed = False
        if code == "reobserve_required" and work:
            retry_params["work"] = work
        elif observe_method and observe_params is not None:
            if cancel_check and cancel_check():
                raise _ReflexSuperseded()
            obs = await _reach_call(
                computers, session_id, observe_method, observe_params, command_id=f"{command_id}:obs"
            )
            if _reach_error_info(obs)[0]:
                return res
            observed = True
            obs_data = _extract_reach_payload(obs)
            if isinstance(obs_data, dict):
                if isinstance(obs_data.get("target"), dict):
                    retry_params["target"] = obs_data["target"]
                if obs_data.get("work"):
                    retry_params["work"] = obs_data["work"]
        if observed or retry_params != fast_params:
            if cancel_check and cancel_check():
                raise _ReflexSuperseded()
            return await _reach_call(computers, session_id, method, retry_params, command_id=f"{command_id}:bound")
    return res


def _is_work_like_profile(profile: dict) -> bool:
    hay = " ".join(str(profile.get(k) or "") for k in ("name", "account", "label")).lower()
    if any(marker in hay for marker in _WORK_DOMAIN_MARKERS):
        return True
    account = str(profile.get("account") or "").lower()
    if "@" in account:
        domain = account.rsplit("@", 1)[1]
        consumer = ("gmail.com", "outlook.com", "hotmail.com", "icloud.com", "me.com", "yahoo.com", "proton.me", "protonmail.com")
        if domain not in consumer and any(part in hay for part in ("work", "corp")):
            return True
    return False


def _match_profile(profiles: list[dict], query: str) -> dict | None:
    q = query.lower()
    if not profiles:
        return None
    wants_personal = "personal" in q
    wants_work = any(word in q for word in ("work", "corp", "business"))
    tokens = [
        t for t in re.split(r"[^a-z0-9@.]+", q)
        if t and t not in {"edge", "profile", "browser", "window", "personal", "work", "corp", "business", "my"}
    ]
    if tokens:
        matched = [
            p for p in profiles
            if all(tok in " ".join(str(p.get(k) or "") for k in ("name", "account", "label")).lower() for tok in tokens)
        ]
        if len(matched) == 1:
            return matched[0]
        return None
    if wants_personal:
        explicit = [p for p in profiles if "personal" in " ".join(str(p.get(k) or "") for k in ("name", "label")).lower()]
        if len(explicit) == 1:
            return explicit[0]
        non_work = [p for p in profiles if not _is_work_like_profile(p)]
        if len(non_work) == 1:
            return non_work[0]
        return None
    if wants_work:
        work = [p for p in profiles if _is_work_like_profile(p)]
        if len(work) == 1:
            return work[0]
    return None


def _match_desktop_window(targets: list[dict], query: str) -> dict | None:
    q = query.lower().strip()
    if not q:
        return None
    candidates: list[tuple[int, dict]] = []
    for entry in targets:
        target = entry.get("target") if isinstance(entry, dict) else None
        if not isinstance(target, dict) or target.get("kind") != "window":
            continue
        app = str(target.get("app") or "").lower()
        title = str(target.get("title") or "").lower()
        if not target.get("onscreen", True) and target.get("minimized"):
            continue
        score = 0
        if q == app:
            score = 100
        elif q in app:
            score = 80
        elif q in title:
            score = 60
        else:
            words = [w for w in re.split(r"\W+", q) if w and w not in {"window", "app", "this", "the"}]
            if words and all(w in app or w in title for w in words):
                score = 50
        if score:
            if q == "amplifier" and "this mac" in title:
                score += 25
            candidates.append((score, target))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    top_score = candidates[0][0]
    top = [target for score, target in candidates if score == top_score]
    if len(top) != 1:
        return None  # Ambiguous tie — escalate instead of guessing.
    return top[0]


async def _resolve_fresh_browser_tab(
    computers, session_id: str, *, command_id: str, prefer_window_id: int | None = None
) -> dict | None:
    """Query fresh active tabs from Reach; never reuse a stale cached tab for close/navigation."""
    resp = await computers.dispatch(
        "computers.targets",
        {"sessionId": session_id, "kind": "browser", "limit": 50},
        origin="agent",
        caller=session_id,
        command_id=f"{command_id}:targets",
    )
    targets = (resp.get("result") or {}).get("targets", [])
    active = [
        e["target"] for e in targets
        if isinstance(e, dict) and isinstance(e.get("target"), dict) and e["target"].get("active")
    ]
    if not active:
        return None
    if prefer_window_id is not None:
        same_win = [t for t in active if t.get("window_id") == prefer_window_id]
        if len(same_win) == 1:
            return same_win[0]
    if len(active) == 1:
        return active[0]
    active.sort(key=lambda t: float(t.get("last_accessed") or 0), reverse=True)
    # Require clear recency separation when multiple windows have active tabs.
    if float(active[0].get("last_accessed") or 0) > float(active[1].get("last_accessed") or 0):
        return active[0]
    return None


def _is_busy_or_fenced(
    service,
    computers,
    session_id: str,
    expected_epoch: int | None = None,
    *,
    allow_while_working: bool = False,
) -> bool:
    if computers is not None:
        if getattr(computers, "running", {}).get(session_id):
            return True
        if expected_epoch is not None and getattr(computers, "selection_epochs", {}).get(session_id, 0) != expected_epoch:
            return True
    if not allow_while_working:
        session = next((row for row in service.state.get("sessions", []) if row.get("id") == session_id), None)
        if session is not None and session.get("status") == "working":
            return True
    return False


async def _admit_reflex(
    service, session_id: str, command_id: str, text: str, *, transfer_id=None
) -> dict | None:
    """Admit a resolved reflex using the host's admission, update-drain, and durable command ledger."""
    async with service.lock:
        if work_paused(service.state):
            raise AppError("An ecosystem update is activating. Please retry in a moment.", 409)
        if hasattr(service, "_session"):
            session = service._session(session_id)
        else:
            session = next((row for row in service.state.get("sessions", []) if row.get("id") == session_id), None)
            if session is None:
                raise AppError("Conversation not found.", 404)
        if hasattr(service, "_check_voice_owner"):
            service._check_voice_owner(session["id"], transfer_id)
        assignments = getattr(service, "assignments", None)
        if assignments and assignments.blocked(session):
            raise AppError("This assignment is stopped.", 409, code="assignment_stopped")
        management = getattr(service, "management", None)
        if session.get("configurationBusy") or (management and management.unresolved_configuration(session)):
            raise AppError("Applying or reconciling conversation settings; new input must wait.", 409)
        if session.get("fileAccessPending"):
            raise AppError("Approve or deny the pending file access request first.", 409)
        fingerprint = hashlib.sha256(json.dumps(["voice_reflex", session["id"], text]).encode()).hexdigest()
        db = getattr(service, "db", None)
        if db is not None:
            previous = db.execute("SELECT fingerprint,receipt FROM commands WHERE id=?", (command_id,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise AppError("This voice command ID was already used with different contents.", 409)
                return {**json.loads(previous[1]), "duplicate": True}
        try:
            from .update_drain import held
            if held(service):
                raise AppError("An update is being installed. Nothing was sent; ask again in a moment.", 409)
        except ImportError:
            pass
        if db is not None:
            receipt = {"accepted": True, "inputId": command_id, "sessionId": session["id"], "delivery": "reflex", "outcome": "admitted"}
            db.execute("INSERT INTO commands VALUES (?,?,?)", (command_id, fingerprint, json.dumps(receipt)))
            if hasattr(db, "commit"):
                db.commit()
        return None


async def _update_command_receipt(service, command_id: str, outcome: str, summary: str) -> None:
    db = getattr(service, "db", None)
    if db is None:
        return
    async with service.lock:
        row = db.execute("SELECT receipt FROM commands WHERE id=?", (command_id,)).fetchone()
        if not row:
            return
        data = json.loads(row[0])
        data.update(outcome=outcome, summary=summary)
        db.execute("UPDATE commands SET receipt=? WHERE id=?", (json.dumps(data), command_id))
        if hasattr(db, "commit"):
            db.commit()


async def _record_reflex_receipt(
    service,
    session_id: str,
    command_id: str,
    *,
    voice_id: str | None,
    spoken_item_id: str | None,
    action: str,
    target: str,
    outcome: str,
    summary: str,
) -> None:
    """Persist a compact structured receipt and mark the user bubble handled so it never replays."""
    now = time.time()
    async with service.lock:
        session = next((row for row in service.state.get("sessions", []) if row.get("id") == session_id), None)
        if session is None:
            return
        if spoken_item_id:
            for row in session.get("messages", []):
                if row.get("role") == "user" and row.get("voiceItemId") == spoken_item_id:
                    row.setdefault("voiceInputId", command_id)
                    row["voiceReflexHandled"] = True
                    break
        session.setdefault("messages", []).append(
            {
                "id": f"reflex-{uuid.uuid4().hex[:12]}",
                "role": "assistant",
                "via": "call",
                "source": "voice_reflex",
                **({"voiceId": voice_id} if voice_id else {}),
                "inputId": command_id,
                "text": summary,
                "voiceReflex": {
                    "action": action,
                    "target": target,
                    "outcome": outcome,
                },
                "createdAt": now,
            }
        )
        if hasattr(service, "_publish_changes"):
            service._publish_changes(sessions={session_id})


def _window_local_center(fg_window: dict[str, Any]) -> tuple[float, float] | None:
    """Extract window-local center (width/2, height/2) from window bounds/geometry/frame."""
    for key in ("bounds", "geometry", "frame"):
        geom = fg_window.get(key)
        if isinstance(geom, dict):
            w = geom.get("width")
            h = geom.get("height")
            if (
                not isinstance(w, bool)
                and not isinstance(h, bool)
                and isinstance(w, (int, float))
                and isinstance(h, (int, float))
                and math.isfinite(float(w))
                and math.isfinite(float(h))
                and float(w) > 0
                and float(h) > 0
            ):
                return float(w) / 2.0, float(h) / 2.0
        elif isinstance(geom, (list, tuple)) and len(geom) == 4:
            if all(
                not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
                for v in geom
            ):
                w = float(geom[2]) - float(geom[0])
                h = float(geom[3]) - float(geom[1])
                if w > 0 and h > 0:
                    return w / 2.0, h / 2.0
    return None


async def _resolve_foreground_desktop_window(
    computers, session_id: str, *, command_id: str
) -> dict | None:
    """Resolve the current foreground desktop window via Reach desktop.foreground."""
    try:
        resp = await _reach_call(computers, session_id, "desktop.foreground", {}, command_id=f"{command_id}:fg")
    except Exception:
        return None
    data = _extract_reach_payload(resp)
    if not isinstance(data, dict) or data.get("available") is not True:
        return None
    target = data.get("target")
    if isinstance(target, dict) and target.get("id"):
        resolved = dict(target)
        for key in ("geometry", "bounds", "frame"):
            if key not in resolved and data.get(key) is not None:
                resolved[key] = data[key]
        return resolved
    return None


async def _resolve_plan(
    service, computers, session_id: str, cmd: ReflexCommand, *, command_id: str
) -> dict[str, Any] | None:
    """Pure read-only target resolution BEFORE admitting/reserving a command ID."""
    if cmd.kind == "clear_ink":
        if getattr(service, "ink_overlay", None) is None:
            return None
        return {"kind": "clear_ink", "target_label": "overlay"}

    if computers is None:
        return None

    if cmd.kind == "focus":
        if any(k in cmd.query.lower() for k in ("edge", "profile", "personal", "work", "@")):
            caps_resp = await _reach_call(computers, session_id, "system.capabilities", {}, command_id=f"{command_id}:caps")
            caps = _extract_reach_payload(caps_resp)
            profiles = (((caps or {}).get("browser") or {}).get("extension") or {}).get("profiles") or []
            matched = _match_profile(profiles, cmd.query)
            if matched and matched.get("windows"):
                return {"kind": "focus_profile", "profile": matched, "win_id": matched["windows"][0]["id"]}
        targets_resp = await computers.dispatch(
            "computers.targets",
            {"sessionId": session_id, "kind": "desktop", "query": cmd.query, "limit": 20},
            origin="agent",
            caller=session_id,
            command_id=f"{command_id}:dtargets",
        )
        entries = (targets_resp.get("result") or {}).get("targets", [])
        win = _match_desktop_window(entries, cmd.query)
        if win is None:
            return None
        return {"kind": "window_focus", "window": win}

    if cmd.kind == "scroll":
        cached = _SESSION_REFLEX_STATE.get(session_id, {})
        tab = cached.get("active_browser_target")
        fresh_cache = isinstance(tab, dict) and tab.get("tab_id") and (time.monotonic() - float(cached.get("active_browser_at", 0.0)) < _SCROLL_CACHE_TTL_SECONDS)
        if not fresh_cache:
            tab = await _resolve_fresh_browser_tab(
                computers, session_id, command_id=command_id, prefer_window_id=cached.get("focused_window_id")
            )
        if tab is not None:
            return {"kind": "scroll", "route": "browser", "tab": tab, "cmd": cmd}
        fg_win = await _resolve_foreground_desktop_window(computers, session_id, command_id=command_id)
        if fg_win is not None:
            if not cmd.edge:
                center = _window_local_center(fg_win)
                if center is None:
                    return None
                return {"kind": "scroll", "route": "desktop", "window": fg_win, "center": center, "cmd": cmd}
            return {"kind": "scroll", "route": "desktop", "window": fg_win, "cmd": cmd}
        return None

    if cmd.kind in {"tab_close", "back", "forward"}:
        # Always query fresh active tab — never close or navigate a stale cached tab.
        prefer_win = _SESSION_REFLEX_STATE.get(session_id, {}).get("focused_window_id")
        tab = await _resolve_fresh_browser_tab(
            computers, session_id, command_id=command_id, prefer_window_id=prefer_win
        )
        if tab is None or not tab.get("tab_id"):
            return None
        return {"kind": cmd.kind, "tab": tab}

    return None


async def _record_cancelled_reflex(
    service,
    session_id: str,
    command_id: str,
    *,
    voice_id: str | None,
    spoken_item_id: str | None,
    action: str,
    summary: str = "Cancelled by newer voice input or call end.",
) -> None:
    """Record a cancelled reflex receipt and mark its user bubble handled so it never replays."""
    try:
        await _update_command_receipt(service, command_id, "cancelled", summary)
    except Exception:
        pass
    try:
        await _record_reflex_receipt(
            service,
            session_id,
            command_id,
            voice_id=voice_id,
            spoken_item_id=spoken_item_id,
            action=action,
            target="cancelled",
            outcome="cancelled",
            summary=summary,
        )
    except Exception:
        pass


async def try_execute_reflex(
    service,
    session_id: str,
    text: str,
    *,
    command_id: str,
    voice_id: str | None = None,
    spoken_item_id: str | None = None,
    transfer_id: str | None = None,
    timing: VoiceTurnTiming | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> ReflexResult | None:
    """Attempt to execute an exact reversible reflex via Computers.dispatch / ink_overlay.

    Returns ``None`` (with zero DB reservation!) when the utterance is not an exact
    reflex, when the main session is busy/running computer work, when no computer is
    connected, or when target resolution is ambiguous/empty — allowing clean escalation
    to ``voice_delegate`` without command-ID fingerprint conflicts.
    """
    cmd = match_reflex(text, session_id=session_id)
    if cmd is None:
        return None

    plan: dict[str, Any] | None = None
    try:
        if cancel_check and cancel_check():
            raise _ReflexSuperseded()

        computers = getattr(service, "computers", None)
        if _is_busy_or_fenced(service, computers, session_id, allow_while_working=cmd.correction):
            return None
        sel_epoch = getattr(computers, "selection_epochs", {}).get(session_id, 0) if computers is not None else None

        # 1. Read-only target resolution BEFORE reserving command_id.
        try:
            plan = await _resolve_plan(service, computers, session_id, cmd, command_id=command_id)
        except AppError:
            return None  # No connected computer or transient discovery refusal -> escalate cleanly.
        if plan is None:
            return None
        if timing:
            timing.mark("target.resolved")

        # 2. Re-check cancellation and steering/selection fence after async resolution.
        if cancel_check and cancel_check():
            raise _ReflexSuperseded()
        if _is_busy_or_fenced(service, computers, session_id, expected_epoch=sel_epoch, allow_while_working=cmd.correction):
            return None

        # 3. Admit and durably record the command only once a concrete target is bound.
        dup = await _admit_reflex(service, session_id, command_id, text, transfer_id=transfer_id)
        if timing:
            timing.mark("host.admitted")
        if dup:
            return ReflexResult(
                handled=True,
                action=cmd.kind,
                target="cached",
                outcome=str(dup.get("outcome") or "admitted"),
                summary=str(dup.get("summary") or "Command already submitted."),
                duplicate=True,
                correction=cmd.correction,
            )

        # 4. Execute through Computers.dispatch / ink_overlay and always record terminal outcome.
        try:
            if cancel_check and cancel_check():
                raise _ReflexSuperseded()
            if plan["kind"] == "clear_ink":
                if timing:
                    timing.mark("reach.dispatch.start")
                await service.ink_overlay.dispatch("ink.clear", {"sessionId": session_id})
                if timing:
                    timing.mark("reach.dispatched")
                result = ReflexResult(handled=True, action="ink.clear", target="overlay", outcome="verified", summary="Cleared screen ink.", correction=cmd.correction)
            else:
                # Final fence check immediately prior to mutation.
                if _is_busy_or_fenced(service, computers, session_id, expected_epoch=sel_epoch, allow_while_working=cmd.correction):
                    result = ReflexResult(handled=True, action=plan["kind"], target="fenced", outcome="error", error="Interrupted by newer work or target change.", summary="Interrupted by newer work or target change.", correction=cmd.correction)
                else:
                    result = await _execute_plan(
                        computers, session_id, plan, command_id=command_id, timing=timing, cancel_check=cancel_check
                    )
                    result.correction = cmd.correction
        except (asyncio.CancelledError, _ReflexSuperseded):
            raise
        except Exception as exc:
            result = ReflexResult(handled=True, action=plan["kind"], target="unknown", outcome="unknown", error=str(exc), summary=str(exc), correction=cmd.correction)
    except (asyncio.CancelledError, _ReflexSuperseded):
        cancel_task = asyncio.create_task(
            _record_cancelled_reflex(
                service,
                session_id,
                command_id,
                voice_id=voice_id,
                spoken_item_id=spoken_item_id,
                action=plan["kind"] if plan else cmd.kind,
            )
        )
        while not cancel_task.done():
            try:
                await asyncio.shield(cancel_task)
            except asyncio.CancelledError:
                continue
        raise asyncio.CancelledError() from None

    async def _persist_completed() -> None:
        await _update_command_receipt(service, command_id, result.outcome, result.summary)
        if not result.handled:
            return
        await _record_reflex_receipt(
            service, session_id, command_id,
            voice_id=voice_id,
            spoken_item_id=spoken_item_id,
            action=result.action,
            target=result.target,
            outcome=result.outcome,
            summary=result.summary,
        )

    # Action already completed; shield receipt persistence so late cancellation
    # while awaiting service.lock never drops the receipt or voiceReflexHandled.
    persist_task = asyncio.create_task(_persist_completed())
    while not persist_task.done():
        try:
            await asyncio.shield(persist_task)
        except asyncio.CancelledError:
            continue
    if timing:
        timing.mark("receipt.recorded")
    return result


async def _execute_scroll_plan(
    computers,
    session_id: str,
    plan: dict[str, Any],
    *,
    command_id: str,
    timing: VoiceTurnTiming | None,
    cancel_check: Callable[[], bool] | None,
) -> ReflexResult:
    cmd = plan["cmd"]
    if plan.get("route") == "desktop":
        win = plan["window"]
        win_id = win["id"]
        label = win.get("title") or win.get("app") or str(win_id)
        if timing:
            timing.mark("reach.dispatch.start")
        if cmd.edge in {"top", "bottom"}:
            key_chord = "home" if cmd.edge == "top" else "end"
            res = await _reach_action_fast(
                computers, session_id, "desktop.action",
                {"action": "keys", "params": {"keys": key_chord}, "target": win_id},
                command_id=f"{command_id}:scroll_edge",
                observe_method="desktop.observe",
                observe_params={"target": win_id, "screenshot": False, "accessibility": False},
                cancel_check=cancel_check,
            )
            summary = "Sent scroll to top." if cmd.edge == "top" else "Sent scroll to bottom."
        else:
            cx, cy = plan["center"]
            delta = cmd.direction * cmd.amount
            res = await _reach_action_fast(
                computers, session_id, "desktop.action",
                {"action": "scroll", "params": {"x": cx, "y": cy, "delta_y": delta, "unit": "pixels"}, "target": win_id},
                command_id=f"{command_id}:scroll",
                observe_method="desktop.observe",
                observe_params={"target": win_id, "screenshot": False, "accessibility": False},
                cancel_check=cancel_check,
            )
            word = "down" if cmd.direction > 0 else "up"
            summary = f"Sent scroll {word}."
        if timing:
            timing.mark("reach.dispatched")
        is_err, _, err_msg, _, _ = _reach_error_info(res)
        if is_err:
            return ReflexResult(handled=True, action="scroll", target=label, outcome="error", error=err_msg, summary=err_msg)
        _SESSION_REFLEX_STATE.setdefault(session_id, {}).update(
            last_scroll_direction=cmd.direction,
            last_scroll_at=time.monotonic(),
        )
        return ReflexResult(handled=True, action="scroll", target=label, outcome="sent", summary=summary)

    tab = plan["tab"]
    if timing:
        timing.mark("reach.dispatch.start")
    if cmd.edge in {"top", "bottom"}:
        if cmd.edge == "top":
            expr = (
                "(() => { window.scrollTo({top: 0, behavior: 'instant'}); "
                "return {scrollY: window.scrollY, "
                "maxScrollY: Math.max(0, document.documentElement.scrollHeight - window.innerHeight)}; })()"
            )
        else:
            expr = (
                "(() => { const max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight); "
                "window.scrollTo({top: max, behavior: 'instant'}); "
                "return {scrollY: window.scrollY, "
                "maxScrollY: Math.max(0, document.documentElement.scrollHeight - window.innerHeight)}; })()"
            )
        res = await _reach_action_fast(
            computers, session_id, "browser.action",
            {"action": "eval", "params": {"expression": expr}, "target": tab},
            command_id=f"{command_id}:scroll_edge",
            observe_method="browser.observe",
            observe_params={"target": tab, "screenshot": False},
            cancel_check=cancel_check,
        )
        if timing:
            timing.mark("reach.dispatched")
        is_err, _, err_msg, _, _ = _reach_error_info(res)
        if is_err:
            return ReflexResult(handled=True, action="scroll", target=f"tab:{tab.get('tab_id')}", outcome="error", error=err_msg, summary=err_msg)
        _SESSION_REFLEX_STATE.setdefault(session_id, {}).update(
            last_scroll_direction=cmd.direction,
            last_scroll_at=time.monotonic(),
            active_browser_target=tab,
            active_browser_at=time.monotonic(),
        )
        metrics = _extract_scroll_metrics(res)
        if metrics is not None:
            scroll_y, max_scroll_y = metrics
            if max_scroll_y <= 2.0:
                return ReflexResult(
                    handled=False,
                    action="scroll",
                    target=f"tab:{tab.get('tab_id')}",
                    outcome="unverified",
                    summary="Could not confirm scroll edge on this page.",
                )
            reached = (scroll_y <= 2.0) if cmd.edge == "top" else (scroll_y >= max_scroll_y - 2.0)
        else:
            reached = False
        if reached:
            summary = "Scrolled to top." if cmd.edge == "top" else "Scrolled to bottom."
            outcome = "verified"
        else:
            summary = "Scrolled toward top." if cmd.edge == "top" else "Scrolled toward bottom."
            outcome = "unverified"
        return ReflexResult(handled=True, action="scroll", target=f"tab:{tab.get('tab_id')}", outcome=outcome, summary=summary)

    delta = cmd.direction * cmd.amount
    res = await _reach_action_fast(
        computers, session_id, "browser.action",
        {"action": "scroll", "params": {"delta_y": delta, "y": delta}, "target": tab},
        command_id=f"{command_id}:scroll",
        observe_method="browser.observe",
        observe_params={"target": tab, "screenshot": False},
        cancel_check=cancel_check,
    )
    if timing:
        timing.mark("reach.dispatched")
    is_err, _, err_msg, _, _ = _reach_error_info(res)
    if is_err:
        return ReflexResult(handled=True, action="scroll", target=f"tab:{tab.get('tab_id')}", outcome="error", error=err_msg, summary=err_msg)
    _SESSION_REFLEX_STATE.setdefault(session_id, {}).update(
        last_scroll_direction=cmd.direction,
        last_scroll_at=time.monotonic(),
        active_browser_target=tab,
        active_browser_at=time.monotonic(),
    )
    word = "down" if cmd.direction > 0 else "up"
    return ReflexResult(handled=True, action="scroll", target=f"tab:{tab.get('tab_id')}", outcome="verified", summary=f"Scrolled {word}.")


async def _execute_plan(
    computers,
    session_id: str,
    plan: dict[str, Any],
    *,
    command_id: str,
    timing: VoiceTurnTiming | None,
    cancel_check: Callable[[], bool] | None = None,
) -> ReflexResult:
    kind = plan["kind"]
    if kind == "focus_profile":
        matched = plan["profile"]
        win_id = plan["win_id"]
        prof_target = {
            "kind": "browser",
            "route": "browser_extension",
            "profile_id": matched["profile_id"],
            "connection_id": matched["connection_id"],
        }
        if timing:
            timing.mark("reach.dispatch.start")
        action_params = {"action": "window_update", "params": {"window_id": win_id, "focused": True}, "target": prof_target}
        res = await _reach_action_fast(
            computers, session_id, "browser.action",
            action_params,
            command_id=f"{command_id}:focus_prof",
            cancel_check=cancel_check,
        )
        is_err, err_code, err_msg, err_effect, _ = _reach_error_info(res)
        if is_err and err_code in {"reobserve_required", "observation_required"} and err_effect == "none":
            if cancel_check and cancel_check():
                raise _ReflexSuperseded()
            try:
                tab = await _resolve_fresh_browser_tab(
                    computers, session_id, command_id=f"{command_id}:focus_prof", prefer_window_id=win_id,
                )
            except AppError:
                tab = None
            if tab and tab.get("tab_id") is not None:
                obs = await _reach_call(
                    computers, session_id, "browser.observe",
                    {"target": tab, "screenshot": False},
                    command_id=f"{command_id}:focus_prof:obs",
                )
            else:
                obs = await _reach_call(
                    computers, session_id, "desktop.observe",
                    {"target": {"kind": "display"}, "screenshot": False},
                    command_id=f"{command_id}:focus_prof:obs",
                )
            if not _reach_error_info(obs)[0]:
                if cancel_check and cancel_check():
                    raise _ReflexSuperseded()
                # Keep retry addressed to prof_target — never rebind window_update to the observed tab or its work ref.
                res = await _reach_action_fast(
                    computers, session_id, "browser.action", action_params,
                    command_id=f"{command_id}:focus_prof:bound",
                    cancel_check=cancel_check,
                )
        if timing:
            timing.mark("reach.dispatched")
        is_err, _, err_msg, _, _ = _reach_error_info(res)
        label = matched.get("name") or matched.get("account") or "Edge"
        if is_err:
            return ReflexResult(handled=True, action="focus_profile", target=f"Edge ({label})", outcome="error", error=err_msg, summary=err_msg)
        state = _SESSION_REFLEX_STATE.setdefault(session_id, {})
        state["focused_window_id"] = win_id
        # Best-effort cache of the focused window's active tab for immediate scroll follow-up.
        try:
            tabs_resp = await _reach_call(
                computers, session_id, "browser.action",
                {"action": "tabs", "params": {"active": True, "window_id": win_id}, "target": prof_target},
                command_id=f"{command_id}:active_tab",
            )
            tabs_data = _extract_reach_payload(tabs_resp)
            tabs_list = ((tabs_data or {}).get("result") or {}).get("result") if isinstance(tabs_data, dict) else []
            active_tab = next(
                (t for t in (tabs_list or []) if isinstance(t, dict) and t.get("active") and t.get("window_id") == win_id),
                None,
            )
            if active_tab:
                state["active_browser_target"] = {
                    **prof_target,
                    "tab_id": active_tab["tab_id"],
                    "window_id": win_id,
                    **({"document_id": active_tab["document_id"]} if active_tab.get("document_id") else {}),
                }
                state["active_browser_at"] = time.monotonic()
        except Exception:
            pass
        return ReflexResult(handled=True, action="focus_profile", target=f"Edge ({label})", outcome="verified", summary=f"Switched to Edge ({label}).")

    if kind == "window_focus":
        win = plan["window"]
        if cancel_check and cancel_check():
            raise _ReflexSuperseded()
        if timing:
            timing.mark("reach.dispatch.start")
        obs = await _reach_call(
            computers, session_id, "desktop.observe",
            {"target": win["id"], "screenshot": False, "accessibility": False},
            command_id=f"{command_id}:obs",
        )
        obs_data = _extract_reach_payload(obs)
        focus_params: dict[str, Any] = {"action": "window_focus", "target": win["id"]}
        if isinstance(obs_data, dict) and obs_data.get("work"):
            focus_params["work"] = obs_data["work"]
        res = await _reach_action_fast(
            computers, session_id, "desktop.action", focus_params,
            command_id=f"{command_id}:wfocus",
            observe_method="desktop.observe",
            observe_params={"target": win["id"], "screenshot": False, "accessibility": False},
            cancel_check=cancel_check,
        )
        if timing:
            timing.mark("reach.dispatched")
        is_err, _, err_msg, _, _ = _reach_error_info(res)
        label = win.get("title") or win.get("app") or win["id"]
        if is_err:
            return ReflexResult(handled=True, action="window_focus", target=label, outcome="error", error=err_msg, summary=err_msg)
        return ReflexResult(handled=True, action="window_focus", target=label, outcome="verified", summary=f"Switched to {label}.")

    if kind == "scroll":
        return await _execute_scroll_plan(
            computers, session_id, plan, command_id=command_id, timing=timing, cancel_check=cancel_check
        )

    if kind == "tab_close":
        tab = plan["tab"]
        if timing:
            timing.mark("reach.dispatch.start")
        res = await _reach_action_fast(
            computers, session_id, "browser.action",
            {"action": "tab_close", "params": {"tab_id": tab["tab_id"]}, "target": tab},
            command_id=f"{command_id}:tclose",
            observe_method="browser.observe",
            observe_params={"target": tab, "screenshot": False},
            cancel_check=cancel_check,
        )
        if timing:
            timing.mark("reach.dispatched")
        is_err, _, err_msg, _, _ = _reach_error_info(res)
        if is_err:
            return ReflexResult(handled=True, action="tab_close", target=f"tab:{tab['tab_id']}", outcome="error", error=err_msg, summary=err_msg)
        _SESSION_REFLEX_STATE.get(session_id, {}).pop("active_browser_target", None)
        return ReflexResult(handled=True, action="tab_close", target=f"tab:{tab['tab_id']}", outcome="verified", summary="Closed tab.")

    # back / forward
    tab = plan["tab"]
    if timing:
        timing.mark("reach.dispatch.start")
    res = await _reach_action_fast(
        computers, session_id, "browser.action",
        {"action": kind, "params": {}, "target": tab},
        command_id=f"{command_id}:nav_{kind}",
        observe_method="browser.observe",
        observe_params={"target": tab, "screenshot": False},
        cancel_check=cancel_check,
    )
    if timing:
        timing.mark("reach.dispatched")
    is_err, _, err_msg, _, _ = _reach_error_info(res)
    if is_err:
        return ReflexResult(handled=True, action=kind, target=f"tab:{tab.get('tab_id')}", outcome="error", error=err_msg, summary=err_msg)
    return ReflexResult(handled=True, action=kind, target=f"tab:{tab.get('tab_id')}", outcome="verified", summary=f"Navigated {kind}.")
