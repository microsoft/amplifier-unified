"""Structured EE5 deliverable verification and host-brokered Reality Check adapter.

Provides:
- Canonical EE5 verification results with explicit states:
  ``verified_fast``, ``verified_deep``, ``failed``, ``not_checked``, ``unknown``.
- ``verify_web_deliverable_fast``: bounded deterministic browser verification over
  Amplifier's ready local Reach surface (resolved via ``execution_placement``),
  never stalling or faking a pass when no browser is ready.
- ``HostBrokeredIntelligence`` and ``run_reality_check_brokered``: in-process
  host-brokered adapter conforming to Reality Check's ``Intelligence`` /
  ``AgentRun`` protocols without copying raw provider API keys into child
  environments or requiring ``reality_check`` as a hard dependency.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import importlib
import math
from pathlib import Path
import sys
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Mapping, Sequence
from urllib.parse import urlsplit
import uuid

from .computers import payload as unwrap_computer_payload
from .errors import AppError
from .execution_placement import recommend_surface, resolve_local_surfaces

VerificationState = Literal["verified_fast", "verified_deep", "failed", "not_checked", "unknown"]

VERIFICATION_STATES: tuple[VerificationState, ...] = (
    "verified_fast",
    "verified_deep",
    "failed",
    "not_checked",
    "unknown",
)

VERIFICATION_STATE_LABELS: dict[VerificationState, str] = {
    "verified_fast": "verified (fast deterministic)",
    "verified_deep": "verified (deep autonomous)",
    "failed": "failed",
    "not_checked": "not checked",
    "unknown": "unknown/unresolved",
}

MAX_FAST_INTERACTIONS = 20
_CLEANUP_TIMEOUT_CAP_S = 3.0

_ALLOWED_FAST_ACTIONS = frozenset({
    "click", "type", "keys", "hover", "select", "check", "wait", "query", "navigate",
})

_INTERACTION_PARAM_KEYS = (
    "selector", "ref", "text", "keys", "url", "timeout_ms",
    "values", "checked", "x", "y", "button", "count", "state",
    "frame_id", "append", "modifiers",
)

_FAIL_ERROR_CODES = frozenset({
    "navigation_failed", "element_not_found", "selector_not_found",
    "target_not_found", "browser_action_failed", "invalid_arguments",
    "invalid_coordinates", "invalid_selector",
})

_INSTALL_ERROR_COLLECTOR_JS = (
    "() => {"
    " if (!Array.isArray(window.__amplifierVerifyPageErrors)) {"
    "   window.__amplifierVerifyPageErrors = [];"
    "   window.addEventListener('error', (e) => {"
    "     const msg = (e && (e.message || (e.error && e.error.message))) || 'Uncaught page error';"
    "     window.__amplifierVerifyPageErrors.push(String(msg));"
    "   });"
    "   window.addEventListener('unhandledrejection', (e) => {"
    "     const reason = e && e.reason;"
    "     const msg = (reason && reason.message) || String(reason || 'Unhandled promise rejection');"
    "     window.__amplifierVerifyPageErrors.push(String(msg));"
    "   });"
    " }"
    " return window.__amplifierVerifyPageErrors.length;"
    "}"
)

_READ_ERROR_COLLECTOR_JS = (
    "() => Array.isArray(window.__amplifierVerifyPageErrors)"
    " ? window.__amplifierVerifyPageErrors.slice(0, 100) : []"
)

FORBIDDEN_CREDENTIAL_ENV_KEYS = frozenset({
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_API_KEY",
    "GOOGLE_API_KEY", "GEMINI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN",
    "COPILOT_GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "COHERE_API_KEY", "DEEPSEEK_API_KEY",
    "XAI_API_KEY", "TOGETHER_API_KEY", "GROQ_API_KEY", "AMPLIFIER_API_KEY",
    "AMPLIFIER_PROVIDER_KEY", "AMPLIFIER_AUTH_TOKEN", "AMPLIFIER_TOKEN",
})

_FORBIDDEN_CREDENTIAL_SUFFIXES = (
    "_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN", "_SECRET_KEY",
    "_PRIVATE_KEY", "_BEARER_TOKEN", "_CLIENT_SECRET",
)


class BrokerCredentialError(AppError, ValueError):
    """Raised when raw provider API keys or auth tokens are supplied to a brokered run."""

    def __init__(self, keys: Sequence[str], *, label: str = "environment") -> None:
        listed = ", ".join(sorted(keys))
        super().__init__(
            f"Raw provider credentials must not be forwarded in {label}: {listed}. "
            "Keep model inference host-brokered.",
            status=400,
            code="credential_forwarding_forbidden",
        )
        self.forbidden_keys = tuple(sorted(keys))


def is_forbidden_credential_key(name: str) -> bool:
    """Return True if an environment variable name holds a raw provider key or auth secret."""
    if not isinstance(name, str) or not name:
        return False
    upper = name.strip().upper()
    return upper in FORBIDDEN_CREDENTIAL_ENV_KEYS or any(
        upper.endswith(suffix) for suffix in _FORBIDDEN_CREDENTIAL_SUFFIXES
    )


def find_forbidden_credential_keys(env: Mapping[str, Any] | None) -> list[str]:
    """Return sorted forbidden credential variable names found in ``env``."""
    if not env:
        return []
    return sorted(str(key) for key in env.keys() if is_forbidden_credential_key(str(key)))


def assert_no_forbidden_credentials(env: Mapping[str, Any] | None, *, label: str = "environment") -> None:
    """Fail closed if ``env`` contains any raw provider API key or auth token variable."""
    forbidden = find_forbidden_credential_keys(env)
    if forbidden:
        raise BrokerCredentialError(forbidden, label=label)


def sanitize_child_environment(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a child-safe environment dictionary with zero raw provider credentials.

    Explicitly rejects forbidden keys in ``extra_env`` (fail-closed) and strips any
    forbidden keys present in ``base_env``. Does not implicitly copy ``os.environ``.
    """
    assert_no_forbidden_credentials(extra_env, label="extra_env")
    sanitized: dict[str, str] = {}
    if base_env:
        for key, value in base_env.items():
            key_str = str(key)
            if not is_forbidden_credential_key(key_str) and value is not None:
                sanitized[key_str] = str(value)
    if extra_env:
        for key, value in extra_env.items():
            if value is not None:
                sanitized[str(key)] = str(value)
    return sanitized


@dataclass(frozen=True)
class VerificationResult:
    """Structured EE5 verification receipt."""

    state: VerificationState
    reason: str
    checks: tuple[dict[str, Any], ...] = ()
    console_errors: tuple[str, ...] = ()
    page_errors: tuple[str, ...] = ()
    surface: str | None = None
    duration_ms: int = 0

    def __post_init__(self) -> None:
        if self.state not in VERIFICATION_STATES:
            raise ValueError(f"Unsupported EE5 verification state: {self.state!r}")
        if isinstance(self.duration_ms, bool) or not isinstance(self.duration_ms, int) or self.duration_ms < 0:
            raise ValueError("duration_ms must be a non-negative integer.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "label": VERIFICATION_STATE_LABELS[self.state],
            "reason": self.reason,
            "checks": [dict(check) for check in self.checks],
            "consoleErrors": list(self.console_errors),
            "pageErrors": list(self.page_errors),
            "surface": self.surface,
            "durationMs": self.duration_ms,
        }


def make_verification_result(
    *,
    state: VerificationState,
    reason: str,
    checks: Sequence[Mapping[str, Any]] = (),
    console_errors: Sequence[str] = (),
    page_errors: Sequence[str] = (),
    surface: str | None = None,
    duration_ms: int = 0,
) -> dict[str, Any]:
    """Build and validate a canonical EE5 verification result dict."""
    return VerificationResult(
        state=state,
        reason=reason,
        checks=tuple(dict(item) for item in checks),
        console_errors=tuple(str(item) for item in console_errors),
        page_errors=tuple(str(item) for item in page_errors),
        surface=surface,
        duration_ms=max(0, int(duration_ms)),
    ).to_dict()


def _elapsed_ms(started: float) -> int:
    return max(0, int(round((time.monotonic() - started) * 1000)))


def _is_verifiable_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        return bool(parsed.hostname)
    return scheme == "file" and bool(parsed.path)


def _unwrap_reach_result(raw: Any) -> Any:
    if isinstance(raw, dict) and any(key in raw for key in ("isError", "structuredContent", "content")):
        return unwrap_computer_payload(raw)
    return raw


def _unwrap_operation_result(data: Any) -> Any:
    if (
        isinstance(data, dict)
        and isinstance(data.get("result"), dict)
        and ("request_id" in data or "device_id" in data)
    ):
        return data["result"]
    return data


def _extract_target(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    target = data.get("target")
    if isinstance(target, dict) and (target.get("id") or target.get("page_id")):
        return target
    if data.get("id") or data.get("page_id"):
        return data
    return None


def _extract_target_from_error(err: AppError) -> dict[str, Any] | None:
    receipt = getattr(err, "receipt", None)
    if not isinstance(receipt, dict):
        return None
    try:
        unwrapped = _unwrap_reach_result({**receipt, "isError": False})
    except Exception:
        unwrapped = receipt
    candidates: list[Any] = [receipt, unwrapped]
    if isinstance(unwrapped, dict):
        candidates.extend([unwrapped.get("error"), unwrapped.get("details"), unwrapped.get("result")])
    for candidate in candidates:
        target = _extract_target(candidate)
        if target is not None:
            return target
    return None


def _dedupe_strings(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _collect_error_texts(items: Any, sink: list[str]) -> None:
    if not isinstance(items, list):
        return
    for item in items:
        text = (
            str(item.get("text") or item.get("message") or "").strip()
            if isinstance(item, dict)
            else (item.strip() if isinstance(item, str) else "")
        )
        if text:
            sink.append(text)


def _harvest_embedded_errors(data: Any, console_errors: list[str], page_errors: list[str]) -> None:
    if not isinstance(data, dict):
        return
    for key in ("consoleErrors", "console_errors"):
        _collect_error_texts(data.get(key), console_errors)
    for key in ("pageErrors", "page_errors"):
        _collect_error_texts(data.get(key), page_errors)


def _harvest_console_entries(entries: Any, console_errors: list[str], page_errors: list[str]) -> None:
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("type") or entry.get("level") or "").strip().lower()
        text = str(entry.get("text") or entry.get("message") or "").strip()
        if not text:
            continue
        if kind == "pageerror":
            page_errors.append(text)
        elif kind == "error":
            console_errors.append(text)


def _query_matched(value: Any) -> bool:
    if isinstance(value, list):
        return bool(value)
    if not isinstance(value, dict):
        return False
    if isinstance(value.get("elements"), list):
        return bool(value["elements"])
    if isinstance(value.get("matches"), list):
        return bool(value["matches"])
    if isinstance(value.get("count"), int):
        return value["count"] > 0
    return value.get("matched") is True


def _build_interaction_params(step: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    raw_params = step.get("params")
    if isinstance(raw_params, Mapping):
        params.update(raw_params)
    for key in _INTERACTION_PARAM_KEYS:
        if key in step and key not in params:
            params[key] = step[key]
    return params


@dataclass
class _FastVerifySession:
    call_reach: Callable[[str, dict[str, Any]], Awaitable[Any]]
    target: dict[str, Any]
    timeout_s: float
    checks: list[dict[str, Any]] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    had_failure: bool = False
    unknown_reason: str | None = None


async def _run_one_interaction(session: _FastVerifySession, idx: int, raw_step: Any) -> bool:
    """Execute one bounded interaction step. Returns True to continue, False to stop."""
    if not isinstance(raw_step, Mapping):
        session.had_failure = True
        session.checks.append({"name": f"interaction[{idx}]", "status": "failed", "detail": "Interaction step must be an object."})
        return False

    action = str(raw_step.get("action") or ("click" if "selector" in raw_step else "")).strip()
    label = str(raw_step.get("name") or raw_step.get("label") or f"interaction[{idx}]:{action or 'invalid'}")
    if action not in _ALLOWED_FAST_ACTIONS:
        session.had_failure = True
        session.checks.append({"name": label, "status": "failed", "detail": f"Unsupported fast verification action: {action!r}."})
        return False

    action_data = await session.call_reach(
        "browser.action",
        {"target": session.target, "action": action, "params": _build_interaction_params(raw_step)},
    )
    if isinstance(action_data, dict) and action_data.get("status") == "not_started":
        session.unknown_reason = str(
            action_data.get("message") or f"Interaction {label!r} did not start ({action_data.get('code') or 'interrupted'})."
        )
        return False
    if (step_target := _extract_target(action_data)) is not None:
        session.target = step_target

    if (expect_selector := raw_step.get("expectSelector")) is not None:
        query_data = await session.call_reach(
            "browser.action",
            {"target": session.target, "action": "query", "params": {"selector": str(expect_selector)}},
        )
        query_value = query_data.get("result") if isinstance(query_data, dict) and "result" in query_data else query_data
        if not _query_matched(query_value):
            session.had_failure = True
            session.checks.append({
                "name": label,
                "status": "failed",
                "action": action,
                "detail": f"Expected selector {expect_selector!r} was not found.",
            })
            return False

    if (expect_text := raw_step.get("expectText")) is not None:
        post_obs = await session.call_reach("browser.observe", {"target": session.target, "screenshot": False})
        if (post_target := _extract_target(post_obs)) is not None:
            session.target = post_target
        _harvest_embedded_errors(post_obs, session.console_errors, session.page_errors)
        observed_text = str(post_obs.get("text") or "") if isinstance(post_obs, dict) else ""
        if str(expect_text) not in observed_text:
            session.had_failure = True
            session.checks.append({
                "name": label,
                "status": "failed",
                "action": action,
                "detail": f"Expected text {expect_text!r} was not present on the page.",
            })
            return False

    session.checks.append({"name": label, "status": "passed", "action": action})
    return True


async def _run_fast_interactions(session: _FastVerifySession, interactions: Sequence[Mapping[str, Any]]) -> None:
    collector_installed = False
    try:
        await session.call_reach(
            "browser.action",
            {
                "target": session.target,
                "action": "eval",
                "params": {"expression": _INSTALL_ERROR_COLLECTOR_JS, "timeout_seconds": min(2.0, session.timeout_s)},
            },
        )
        collector_installed = True
    except AppError as err:
        if err.code not in {"unsupported_action", "access_denied"}:
            raise

    for idx, step in enumerate(interactions):
        if not await _run_one_interaction(session, idx, step):
            break

    if collector_installed and session.unknown_reason is None:
        with contextlib.suppress(AppError):
            collected = await session.call_reach(
                "browser.action",
                {
                    "target": session.target,
                    "action": "eval",
                    "params": {"expression": _READ_ERROR_COLLECTOR_JS, "timeout_seconds": min(2.0, session.timeout_s)},
                },
            )
            collected_list = collected.get("result") if isinstance(collected, dict) and "result" in collected else collected
            _collect_error_texts(collected_list, session.page_errors)


def _finalize_fast_outcome(session: _FastVerifySession, *, surface: str, started: float) -> dict[str, Any]:
    deduped_console = _dedupe_strings(session.console_errors)
    deduped_page = _dedupe_strings(session.page_errors)
    session.checks.append({"name": "console", "status": "failed" if deduped_console else "passed", "errorCount": len(deduped_console)})
    session.checks.append({"name": "page_errors", "status": "failed" if deduped_page else "passed", "errorCount": len(deduped_page)})

    if session.had_failure or deduped_console or deduped_page:
        reasons: list[str] = []
        if deduped_console:
            reasons.append(f"{len(deduped_console)} console {'error' if len(deduped_console) == 1 else 'errors'}")
        if deduped_page:
            reasons.append(f"{len(deduped_page)} page {'error' if len(deduped_page) == 1 else 'errors'}")
        for failed in session.checks:
            if failed.get("status") == "failed" and failed.get("name") not in {"console", "page_errors"}:
                reasons.append(str(failed.get("detail") or f"{failed.get('name')} failed"))
        return make_verification_result(
            state="failed",
            reason="Verification failed: " + "; ".join(reasons) + ".",
            checks=session.checks,
            console_errors=deduped_console,
            page_errors=deduped_page,
            surface=surface,
            duration_ms=_elapsed_ms(started),
        )

    return make_verification_result(
        state="verified_fast",
        reason="Page loaded and passed deterministic browser checks with no console or page errors.",
        checks=session.checks,
        console_errors=deduped_console,
        page_errors=deduped_page,
        surface=surface,
        duration_ms=_elapsed_ms(started),
    )


def _validate_fast_inputs(interactions: Sequence[Mapping[str, Any]] | None, timeout_s: float) -> None:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s must be a positive finite number.")
    if interactions is not None:
        if isinstance(interactions, (str, bytes)) or not isinstance(interactions, Sequence):
            raise ValueError("interactions must be a sequence of interaction dicts.")
        if len(interactions) > MAX_FAST_INTERACTIONS:
            raise ValueError(f"Fast verification supports at most {MAX_FAST_INTERACTIONS} interactions.")


async def verify_web_deliverable_fast(
    app: Any,
    *,
    url: str,
    session_id: str | None = None,
    interactions: Sequence[Mapping[str, Any]] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Run a bounded deterministic browser verification over Amplifier's ready local Reach surface.

    Resolves local readiness through ``execution_placement.resolve_local_surfaces`` first.
    If no ready browser surface exists, returns ``not_checked`` immediately without
    stalling, prompting setup, or synthesizing a pass.
    """
    started = time.monotonic()
    _validate_fast_inputs(interactions, timeout_s)

    if not _is_verifiable_url(url):
        return make_verification_result(
            state="not_checked",
            reason="Deliverable URL is missing or unsupported for browser verification.",
            surface=None,
            duration_ms=_elapsed_ms(started),
        )

    inventory = resolve_local_surfaces(app, session_id=session_id)
    chosen = recommend_surface("verify_web", inventory)
    computers = getattr(app, "computers", None)
    call_fn = getattr(computers, "call", None)
    device_id = chosen.get("deviceId") if isinstance(chosen, dict) else None

    if chosen is None or not device_id or not callable(call_fn):
        return make_verification_result(
            state="not_checked",
            reason="No ready browser is available on this computer.",
            surface=None,
            duration_ms=_elapsed_ms(started),
        )

    surface = str(chosen["surface"])
    target_url = url.strip()
    opened_target: dict[str, Any] | None = None
    session: _FastVerifySession | None = None

    async def _call_reach(method: str, params: dict[str, Any]) -> Any:
        return _unwrap_operation_result(_unwrap_reach_result(await call_fn(str(device_id), method, params)))

    def _unknown(reason: str) -> dict[str, Any]:
        return make_verification_result(
            state="unknown",
            reason=reason,
            checks=session.checks if session else (),
            console_errors=_dedupe_strings(session.console_errors) if session else (),
            page_errors=_dedupe_strings(session.page_errors) if session else (),
            surface=surface,
            duration_ms=_elapsed_ms(started),
        )

    try:
        async with asyncio.timeout(timeout_s):
            open_data = await _call_reach("browser.open", {"url": target_url, "headless": True})
            opened_target = _extract_target(open_data)
            if isinstance(open_data, dict) and open_data.get("status") == "not_started":
                return _unknown(str(open_data.get("message") or f"Browser open did not start ({open_data.get('code') or 'interrupted'})."))
            if opened_target is None:
                return _unknown("Browser open did not return a valid page target.")

            session = _FastVerifySession(call_reach=_call_reach, target=opened_target, timeout_s=timeout_s)
            http_status = open_data.get("http_status") if isinstance(open_data, dict) else None
            if isinstance(http_status, int) and http_status >= 400:
                session.had_failure = True
                session.checks.append({"name": "load", "status": "failed", "url": opened_target.get("url") or target_url, "detail": f"Page returned HTTP {http_status}."})
            else:
                session.checks.append({"name": "load", "status": "passed", "url": opened_target.get("url") or target_url})

            observe_data = await _call_reach("browser.observe", {"target": session.target, "screenshot": False})
            if isinstance(observe_data, dict) and observe_data.get("status") == "not_started":
                return _unknown(str(observe_data.get("message") or f"Browser observe did not start ({observe_data.get('code') or 'interrupted'})."))
            if (refreshed := _extract_target(observe_data)) is not None:
                session.target = opened_target = refreshed
            _harvest_embedded_errors(observe_data, session.console_errors, session.page_errors)
            session.checks.append({"name": "observe", "status": "passed", "title": str(observe_data.get("title", "") if isinstance(observe_data, dict) else "")})

            if interactions and not session.had_failure:
                await _run_fast_interactions(session, interactions)
                opened_target = session.target
                if session.unknown_reason is not None:
                    return _unknown(session.unknown_reason)

            try:
                console_data = await _call_reach("browser.action", {"target": session.target, "action": "console", "params": {}})
            except AppError as err:
                if err.code == "unsupported_action":
                    return _unknown("Browser backend does not support console error inspection.")
                raise

            console_entries = console_data.get("result") if isinstance(console_data, dict) and "result" in console_data else console_data
            _harvest_console_entries(console_entries, session.console_errors, session.page_errors)
            return _finalize_fast_outcome(session, surface=surface, started=started)

    except TimeoutError:
        return _unknown(f"Verification timed out after {timeout_s:g}s.")
    except asyncio.CancelledError:
        raise
    except AppError as err:
        if opened_target is None:
            opened_target = _extract_target_from_error(err)
        if err.code in _FAIL_ERROR_CODES:
            checks = list(session.checks) if session else []
            checks.append({"name": str(err.code), "status": "failed", "detail": str(err)})
            return make_verification_result(
                state="failed",
                reason=str(err),
                checks=checks,
                console_errors=_dedupe_strings(session.console_errors) if session else (),
                page_errors=_dedupe_strings(session.page_errors) if session else (),
                surface=surface,
                duration_ms=_elapsed_ms(started),
            )
        return _unknown(str(err) or f"Browser verification interrupted ({err.code or 'unknown'}).")
    except (ConnectionError, OSError, EOFError, RuntimeError) as err:
        return _unknown(f"Browser transport interrupted during verification: {err or type(err).__name__}.")
    finally:
        if opened_target is not None:
            cleanup_budget = min(_CLEANUP_TIMEOUT_CAP_S, float(timeout_s))
            try:
                async with asyncio.timeout(cleanup_budget):
                    await call_fn(str(device_id), "browser.close", {"target": opened_target})
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Host-brokered Reality Check Intelligence adapter (zero hard RC dependency)
# ---------------------------------------------------------------------------


@dataclass
class BrokeredAgentEvent:
    """Zero-dependency equivalent of ``reality_check.intelligence.schemas.AgentEvent``."""

    kind: str
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    time: datetime = field(default_factory=lambda: datetime.now(UTC))

    def model_dump(self, *, mode: str = "python") -> dict[str, Any]:
        return {
            "time": self.time.isoformat() if mode == "json" else self.time,
            "kind": self.kind,
            "text": self.text,
            "data": dict(self.data),
        }


@dataclass
class BrokeredAgentResult:
    """Zero-dependency equivalent of ``reality_check.intelligence.schemas.AgentResult``."""

    output: dict[str, Any] | None = None
    text: str = ""
    error: str | None = None
    cancelled: bool = False
    session_id: str | None = None

    def model_dump(self, *, mode: str = "python") -> dict[str, Any]:
        return {
            "output": dict(self.output) if isinstance(self.output, dict) else self.output,
            "text": self.text,
            "error": self.error,
            "cancelled": self.cancelled,
            "session_id": self.session_id,
        }


def _make_agent_event(kind: str, text: str = "", data: dict[str, Any] | None = None) -> Any:
    payload_data = dict(data) if data is not None else {}
    mod = sys.modules.get("reality_check.intelligence.schemas")
    if mod is not None and hasattr(mod, "AgentEvent"):
        return mod.AgentEvent(kind=kind, text=text, data=payload_data)
    return BrokeredAgentEvent(kind=kind, text=text, data=payload_data)


def _make_agent_result(
    *,
    output: dict[str, Any] | None = None,
    text: str = "",
    error: str | None = None,
    cancelled: bool = False,
    session_id: str | None = None,
) -> Any:
    mod = sys.modules.get("reality_check.intelligence.schemas")
    cls = getattr(mod, "AgentResult", None) if mod is not None else None
    target_cls = cls if cls is not None else BrokeredAgentResult
    return target_cls(output=output, text=text, error=error, cancelled=cancelled, session_id=session_id)


def _raise_broker_error(code: str, message: str, remedy: str) -> None:
    schemas = sys.modules.get("reality_check.schemas")
    if schemas is not None and hasattr(schemas, "RealityCheckError"):
        raise schemas.RealityCheckError(code=code, message=message, remedy=remedy)
    raise AppError(f"{message} {remedy}".strip(), status=409, code=code)


class _BrokerEventLog:
    """Replayable event log matching ``reality_check.intelligence.events.EventLog``."""

    def __init__(self) -> None:
        self._events: list[Any] = []
        self._appended = asyncio.Event()

    def emit(self, event: Any) -> None:
        self._events.append(event)
        self._appended.set()
        self._appended = asyncio.Event()

    async def replay(self) -> AsyncIterator[Any]:
        index = 0
        while True:
            appended = self._appended
            while index < len(self._events):
                event = self._events[index]
                index += 1
                yield event
                if getattr(event, "kind", None) == "terminal":
                    return
            await appended.wait()


class BrokeredRunContext:
    """Host-side execution context passed into a ``HostBrokeredIntelligence`` runner."""

    def __init__(
        self,
        *,
        run_id: str,
        request: Any,
        environment: dict[str, str],
        owner_session_id: str | None,
        owner_id: str | None,
        cancel_event: asyncio.Event,
        emit_fn: Callable[[str, str, dict[str, Any] | None], None],
        steering_queue: list[str],
        set_session_id_fn: Callable[[str | None], None],
    ) -> None:
        self.run_id = run_id
        self.request = request
        self.environment = dict(environment)
        self.owner_session_id = owner_session_id
        self.owner_id = owner_id
        self.cancel_event = cancel_event
        self._emit_fn = emit_fn
        self._steering_queue = steering_queue
        self._set_session_id_fn = set_session_id_fn

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def emit(self, kind: str, text: str = "", data: dict[str, Any] | None = None) -> None:
        self._emit_fn(kind, text, data)

    def pop_steering(self) -> list[str]:
        if not self._steering_queue:
            return []
        drained = list(self._steering_queue)
        self._steering_queue.clear()
        return drained

    def set_session_id(self, session_id: str | None) -> None:
        self._set_session_id_fn(session_id)


def _extract_sanitized_request_environment(request: Any) -> dict[str, str]:
    raw_env = getattr(request, "environment", None)
    if raw_env is not None:
        if not isinstance(raw_env, Mapping):
            raise ValueError("request.environment must be a mapping.")
        assert_no_forbidden_credentials(raw_env, label="request.environment")
        sanitized = sanitize_child_environment(extra_env={str(k): str(v) for k, v in raw_env.items()})
    else:
        sanitized = {}

    mcp_servers = getattr(request, "mcp_servers", None)
    if isinstance(mcp_servers, Mapping):
        for server_name, server_spec in mcp_servers.items():
            server_env = server_spec.get("env") if isinstance(server_spec, Mapping) else getattr(server_spec, "env", None)
            if isinstance(server_env, Mapping):
                assert_no_forbidden_credentials(server_env, label=f"request.mcp_servers[{server_name!r}].env")

    path_dirs = getattr(request, "path_directories", None)
    if path_dirs:
        sep = ";" if sys.platform == "win32" else ":"
        joined = sep.join(str(directory) for directory in path_dirs)
        existing = sanitized.get("PATH")
        sanitized["PATH"] = f"{joined}{sep}{existing}" if existing else joined
    return sanitized


def _normalize_runner_outcome(outcome: Any, *, session_id: str | None, cancelled: bool) -> Any:
    if isinstance(outcome, str):
        return _make_agent_result(text=outcome, cancelled=cancelled, session_id=session_id)
    if isinstance(outcome, Mapping):
        return _make_agent_result(
            output=outcome.get("output"),
            text=str(outcome.get("text") or ""),
            error=str(outcome["error"]) if outcome.get("error") is not None else None,
            cancelled=bool(outcome.get("cancelled", cancelled)),
            session_id=outcome.get("session_id") if outcome.get("session_id") is not None else session_id,
        )
    if outcome is not None and all(hasattr(outcome, attr) for attr in ("text", "error", "cancelled")):
        return _make_agent_result(
            output=getattr(outcome, "output", None),
            text=str(getattr(outcome, "text", "") or ""),
            error=getattr(outcome, "error", None),
            cancelled=bool(getattr(outcome, "cancelled", cancelled)),
            session_id=getattr(outcome, "session_id", None) or session_id,
        )
    return _make_agent_result(text="", cancelled=cancelled, session_id=session_id)


class HostBrokeredAgentRun:
    """One host-brokered Reality Check run conforming to ``reality_check.intelligence.interface.AgentRun``."""

    def __init__(
        self,
        *,
        request: Any,
        environment: dict[str, str],
        runner: Callable[[BrokeredRunContext], Awaitable[Any]],
        owner_session_id: str | None = None,
        owner_id: str | None = None,
        initial_session_id: str | None = None,
        on_done: Callable[[HostBrokeredAgentRun], None] | None = None,
    ) -> None:
        self._request = request
        self._runner = runner
        self._log = _BrokerEventLog()
        self._cancel_event = asyncio.Event()
        self._steering: list[str] = []
        self._session_id: str | None = getattr(request, "resume", None) or initial_session_id
        self._finished = False
        self._cancelling = False
        self._on_done = on_done
        self._ctx = BrokeredRunContext(
            run_id=f"rc-broker-{uuid.uuid4().hex[:12]}",
            request=request,
            environment=environment,
            owner_session_id=owner_session_id,
            owner_id=owner_id,
            cancel_event=self._cancel_event,
            emit_fn=self._emit,
            steering_queue=self._steering,
            set_session_id_fn=self._set_session_id,
        )
        self._inner_task: asyncio.Task[Any] | None = None
        self._task: asyncio.Task[Any] = asyncio.create_task(self._drive())
        self._task.add_done_callback(self._notify_done)

    def _notify_done(self, _task: asyncio.Task[Any]) -> None:
        if self._on_done is not None:
            with contextlib.suppress(Exception):
                self._on_done(self)

    def _set_session_id(self, session_id: str | None) -> None:
        self._session_id = session_id

    def _emit(self, kind: str, text: str = "", data: dict[str, Any] | None = None) -> None:
        self._log.emit(_make_agent_event(kind=kind, text=text, data=data))

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def events(self) -> AsyncIterator[Any]:
        return self._log.replay()

    async def steer(self, message: str) -> None:
        if self._finished or self._cancelling or self._task.done():
            _raise_broker_error(
                "agent-run-finished",
                "The brokered agent run has ended, so the steering message was not delivered.",
                f"Start a new run with resume={self._session_id!r} and the message as its prompt.",
            )
        self._steering.append(message)

    async def cancel(self) -> None:
        self._cancelling = True
        self._cancel_event.set()
        if self._inner_task is not None and not self._inner_task.done():
            self._inner_task.cancel()
        if not self._task.done():
            await asyncio.wait([self._task])

    async def result(self) -> Any:
        return await asyncio.shield(self._task)

    async def _cancel_inner(self) -> None:
        if self._inner_task is not None and not self._inner_task.done():
            self._cancel_event.set()
            self._inner_task.cancel()
            with contextlib.suppress(BaseException):
                await self._inner_task

    async def _drive(self) -> Any:
        timeout = getattr(self._request, "timeout_seconds", None)
        try:
            if self._cancelling or self._cancel_event.is_set():
                result = _make_agent_result(cancelled=True, session_id=self._session_id)
            else:
                self._inner_task = asyncio.create_task(self._runner(self._ctx))
                if self._cancelling:
                    self._inner_task.cancel()
                if timeout is not None:
                    async with asyncio.timeout(timeout):
                        outcome = await self._inner_task
                else:
                    outcome = await self._inner_task
                result = _normalize_runner_outcome(
                    outcome,
                    session_id=self._session_id,
                    cancelled=self._cancelling or self._cancel_event.is_set(),
                )
                if result.session_id is not None:
                    self._session_id = result.session_id
        except TimeoutError:
            await self._cancel_inner()
            result = _make_agent_result(
                error=f"The brokered agent did not finish within {timeout} seconds.",
                cancelled=False,
                session_id=self._session_id,
            )
        except asyncio.CancelledError:
            await self._cancel_inner()
            result = _make_agent_result(cancelled=True, session_id=self._session_id)
        except Exception as error:
            result = _make_agent_result(
                error=f"{type(error).__name__}: {error}",
                cancelled=self._cancelling,
                session_id=self._session_id,
            )
        finally:
            self._finished = True
        self._emit("terminal", result.error or result.text, result.model_dump(mode="json"))
        return result


class HostBrokeredIntelligence:
    """Host-brokered implementation of Reality Check's ``Intelligence`` protocol.

    Executes model turns strictly through a caller-supplied host-side async ``runner``
    bound to the originating session/owner, revocable via ``revoke()`` or ``cancel()``,
    and guaranteed never to accept or copy raw provider API keys into child environments.
    """

    implementation: str = "amplifier-host-broker"
    steering: str = "queued"

    def __init__(
        self,
        runner: Callable[[BrokeredRunContext], Awaitable[Any]],
        *,
        owner_session_id: str | None = None,
        owner_id: str | None = None,
        preflight_check: Callable[[], None] | None = None,
        default_session_id: str | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
        if not callable(runner):
            raise TypeError("runner must be an async callable.")
        assert_no_forbidden_credentials(extra_env, label="extra_env")
        self._runner = runner
        self.owner_session_id = owner_session_id
        self.owner_id = owner_id
        self._preflight_check = preflight_check
        self._default_session_id = default_session_id
        self._extra_env = sanitize_child_environment(extra_env=extra_env)
        self._revoked = False
        self._active_runs: set[HostBrokeredAgentRun] = set()

    @property
    def revoked(self) -> bool:
        return self._revoked

    def preflight(self) -> None:
        if self._revoked:
            _raise_broker_error(
                "broker-revoked",
                "Host-brokered inference for this run has been revoked.",
                "Start a new verification from an active Amplifier session.",
            )
        if self._preflight_check is not None:
            self._preflight_check()

    async def start(self, request: Any) -> HostBrokeredAgentRun:
        if self._revoked:
            _raise_broker_error(
                "broker-revoked",
                "Host-brokered inference for this run has been revoked.",
                "Start a new verification from an active Amplifier session.",
            )
        sanitized_env = {**self._extra_env, **_extract_sanitized_request_environment(request)}
        run = HostBrokeredAgentRun(
            request=request,
            environment=sanitized_env,
            runner=self._runner,
            owner_session_id=self.owner_session_id,
            owner_id=self.owner_id,
            initial_session_id=self._default_session_id,
            on_done=self._active_runs.discard,
        )
        self._active_runs.add(run)
        return run

    async def revoke(self) -> None:
        """Revoke this broker and cancel all in-flight runs owned by it."""
        self._revoked = True
        active = list(self._active_runs)
        if active:
            await asyncio.gather(*(run.cancel() for run in active), return_exceptions=True)


def _import_reality_check_lib() -> Any | None:
    try:
        return importlib.import_module("reality_check.lib")
    except ImportError:
        return None


def _map_reality_check_result(
    check_result: Any,
    *,
    started: float,
    classify_report: Callable[[Any], VerificationState] | None,
) -> dict[str, Any]:
    status = str(getattr(check_result, "status", "") or "")
    report = str(getattr(check_result, "report", "") or "")
    entry = {
        "name": "reality_check",
        "status": status or "unknown",
        "checkId": getattr(check_result, "check_id", None),
        "sessionId": getattr(check_result, "session_id", None),
        "directory": str(getattr(check_result, "directory", "")) or None,
        "report": report,
    }
    if classify_report is not None:
        mapped = classify_report(check_result)
        reason = "Deep verification completed." if mapped == "verified_deep" else f"Deep verification ended with state {mapped}."
        return make_verification_result(state=mapped, reason=reason, checks=[entry], surface="reality_check", duration_ms=_elapsed_ms(started))
    if status == "done" and report.strip():
        return make_verification_result(state="verified_deep", reason="Deep autonomous verification completed.", checks=[entry], surface="reality_check", duration_ms=_elapsed_ms(started))
    if status in {"cancelled", "timed-out"}:
        return make_verification_result(state="unknown", reason=f"Deep verification ended {status}.", checks=[entry], surface="reality_check", duration_ms=_elapsed_ms(started))
    return make_verification_result(
        state="unknown",
        reason=f"Deep verification ended without a complete report (status={status or 'unknown'}).",
        checks=[entry],
        surface="reality_check",
        duration_ms=_elapsed_ms(started),
    )


async def run_reality_check_brokered(
    *,
    request: str,
    runner: Callable[[BrokeredRunContext], Awaitable[Any]],
    target: str | None = None,
    owner_session_id: str | None = None,
    owner_id: str | None = None,
    model: str | None = None,
    timeout_seconds: int | None = None,
    checks_directory: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    preflight_check: Callable[[], None] | None = None,
    ask_first: str = "when-off",
    classify_report: Callable[[Any], VerificationState] | None = None,
) -> dict[str, Any]:
    """Run Reality Check in-process with host-brokered inference and zero raw key forwarding.

    Rejects raw provider API key injection in ``extra_env`` immediately. If
    ``reality_check`` is not installed in the current runtime, returns a clean
    EE5 ``not_checked`` result rather than failing with an ``ImportError``.
    """
    started = time.monotonic()
    assert_no_forbidden_credentials(extra_env, label="extra_env")

    rc_lib = _import_reality_check_lib()
    if rc_lib is None or not callable(getattr(rc_lib, "check_software", None)):
        return make_verification_result(
            state="not_checked",
            reason="Deep verification (reality-check) is not installed in this runtime.",
            surface="reality_check",
            duration_ms=_elapsed_ms(started),
        )

    broker = HostBrokeredIntelligence(
        runner=runner,
        owner_session_id=owner_session_id,
        owner_id=owner_id,
        preflight_check=preflight_check,
        extra_env=extra_env,
    )
    kwargs: dict[str, Any] = {
        "request": request,
        "target": target,
        "ask_first": ask_first,
        "model": model,
        "timeout_seconds": timeout_seconds,
        "detach": False,
        "intelligence": broker,
    }
    if checks_directory is not None:
        kwargs["checks_directory"] = checks_directory

    try:
        check_run = await rc_lib.check_software(**kwargs)
        check_result = await check_run.result()
    except BrokerCredentialError:
        raise
    except asyncio.CancelledError:
        await broker.revoke()
        raise
    except Exception as err:
        error_code = getattr(err, "code", None)
        if error_code == "check-timeout":
            partial = getattr(err, "result", None)
            checks = [{"name": "reality_check", "status": "timed-out", "checkId": getattr(partial, "check_id", None)}] if partial is not None else []
            return make_verification_result(
                state="unknown",
                reason=str(err) or "Deep verification timed out.",
                checks=checks,
                surface="reality_check",
                duration_ms=_elapsed_ms(started),
            )
        return make_verification_result(
            state="unknown" if error_code in {"broker-revoked", "no-report"} else "failed",
            reason=str(err) or f"Deep verification failed ({type(err).__name__}).",
            checks=[{"name": "reality_check", "status": "failed", "detail": str(err)}],
            surface="reality_check",
            duration_ms=_elapsed_ms(started),
        )

    return _map_reality_check_result(check_result, started=started, classify_report=classify_report)
