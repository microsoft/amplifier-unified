"""Host-owned private non-provider secret intake with opaque handles.

Implements microsoft/amplifier-unified#3316:
- Agents request secrets by metadata only (`secrets.request`); plaintext never
  enters chat messages, tool arguments, tool outputs, Canvas/shared state, SSE
  events, diagnostics, or feedback reports.
- Only an authenticated human browser session may submit (`POST /api/secrets/submit`)
  or decline (`POST /api/secrets/cancel`) a pending request.
- `retention="session"` keeps raw values strictly in host memory (zero disk
  writes) and purges them automatically on revoke, session close/delete, or host
  shutdown/restart.
- `retention="saved"` persists the key privately into `keys.env` (`global`
  shared Amplifier home or `workspace` `<workspace>/.amplifier/keys.env`) using
  atomic writes with private permissions (`0600` on POSIX, private NTFS ACLs on
  Windows).
- Host-executed tools/services redeem opaque `secret:<id>` handles internally
  via `resolve_handle()` / `env_for_handles()` without exposing plaintext to
  model-visible surfaces.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import re
import secrets as _secrets
import shlex
import stat
import time
from typing import Any, Iterable, Mapping

from filelock import FileLock

from . import setup as _setup
from .errors import AppError
from .host.config import (
    _KEY_ENV_LOCK,
    _KEY_FILE_VALUES,
    _read_keys,
    declared_shared_home,
    validate_key_environment,
)
from .shared_settings import atomic_write

_WINDOWS = os.name == "nt"
ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
HANDLE_RE = re.compile(r"^secret:[A-Za-z0-9_-]{16,128}$")
MAX_PENDING_PER_SESSION = 10
MAX_SETTLED_REQUESTS_PER_SESSION = 16
MAX_SECRET_VALUE_LENGTH = 65_536
MAX_SUBMIT_BODY_BYTES = 131_072
_LINE_BREAK_CHARS = (
    "\n",
    "\r",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
)
_FORBIDDEN_ENV_VARS = frozenset({
    "PATH",
    "HOME",
    "USER",
    "SHELL",
    "BASH_ENV",
    "ENV",
    "IFS",
    "TMPDIR",
    "TEMP",
    "TMP",
    "PWD",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "NODE_OPTIONS",
    "NODE_PATH",
    "PIP_INDEX_URL",
    "UV_INDEX_URL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "GIT_CONFIG_GLOBAL",
    "GIT_ASKPASS",
    "SSH_AUTH_SOCK",
})
_FORBIDDEN_ENV_PREFIXES = ("AMPLIFIER_", "LD_", "DYLD_", "PYTHON")
_EXTRA_PROVIDER_ENV_VARS = frozenset({
    "AZURE_OPENAI_KEY",
    "OLLAMA_API_KEY",
    "VLLM_API_KEY",
})
_PROVIDER_ENV_VARS = (
    frozenset(name for names in _setup.PROVIDER_ENV.values() for name in names)
    | _EXTRA_PROVIDER_ENV_VARS
)
_PROVIDER_ENV_PREFIXES = (
    "OPENAI_",
    "ANTHROPIC_",
    "AZURE_OPENAI_",
    "GEMINI_",
    "COPILOT_",
    "OLLAMA_",
    "VLLM_",
)


def definitions(schema_fn: Any, string_fn: Any) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return agent-callable action definitions for AppService registration."""
    return {
        "secrets.request": (
            "Request a private non-provider secret from the human user through the host's secure input UI. "
            "Never accepts plaintext values. Returns a pending requestId; once submitted privately by the user, "
            "inspect secrets.status to obtain the opaque secret:<id> handle.",
            schema_fn(
                {
                    "sessionId": {**string_fn(200), "minLength": 1},
                    "service": {**string_fn(200), "minLength": 1},
                    "purpose": {**string_fn(1000), "minLength": 1},
                    "authorizedEffect": {**string_fn(1000), "minLength": 1},
                    "scope": {"type": "string", "enum": ["session", "workspace", "global"]},
                    "retention": {"type": "string", "enum": ["session", "saved"]},
                    "envVar": {**string_fn(64), "pattern": ENV_VAR_RE.pattern},
                },
                ["service", "purpose", "authorizedEffect", "retention"],
            ),
        ),
        "secrets.status": (
            "Inspect the non-sensitive status of a private secret request or list opaque secret handles "
            "available to this conversation. Returns metadata, opaque handle, envVar, and maskedPreview only "
            "— never plaintext values.",
            schema_fn(
                {
                    "sessionId": {**string_fn(200), "minLength": 1},
                    "requestId": {**string_fn(100), "minLength": 1},
                    "handle": {**string_fn(120), "minLength": 1},
                },
                [],
            ),
        ),
        "secrets.revoke": (
            "Revoke an ephemeral session secret handle (purging its value from host memory) "
            "or cancel a pending secret request for this conversation.",
            schema_fn(
                {
                    "sessionId": {**string_fn(200), "minLength": 1},
                    "handle": {**string_fn(120), "minLength": 1},
                    "requestId": {**string_fn(100), "minLength": 1},
                },
                [],
            ),
        ),
    }


def _mask_preview(value: str) -> str:
    # Constant opaque mask: never expose any character or length of the secret.
    return "••••"


def _has_line_break(value: str) -> bool:
    return any(ch in value for ch in _LINE_BREAK_CHARS)


def _clean_text(value: Any, *, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise AppError(f"{field} must be a non-empty string.", 400)
    cleaned = value.strip()
    if not cleaned:
        raise AppError(f"{field} must be non-empty.", 400)
    if len(cleaned) > limit:
        raise AppError(f"{field} exceeds maximum length ({limit}).", 400)
    return cleaned


def _validate_env_var(value: Any, *, required: bool) -> str | None:
    if value is None or value == "":
        if required:
            raise AppError("envVar is required when retention is 'saved'.", 400)
        return None
    if not isinstance(value, str) or not ENV_VAR_RE.fullmatch(value):
        raise AppError(
            "envVar must be an uppercase environment variable name matching ^[A-Z][A-Z0-9_]{1,63}$.",
            400,
        )
    if (
        value in _PROVIDER_ENV_VARS
        or any(value in names for names in _setup.PROVIDER_ENV.values())
        or value.startswith(_PROVIDER_ENV_PREFIXES)
    ):
        raise AppError(
            f"envVar '{value}' is reserved for built-in AI provider credentials; configure it through AI Connections (providers.credentials) instead.",
            400,
        )
    if value in _FORBIDDEN_ENV_VARS or value.startswith(_FORBIDDEN_ENV_PREFIXES):
        raise AppError(
            f"envVar '{value}' is a reserved system or runtime environment variable and cannot be used for private secrets.",
            400,
        )
    return value


def _validate_secret_value(value: Any, *, retention: str | None = None) -> str:
    if not isinstance(value, str) or not value:
        raise AppError("A non-empty secret value is required.", 400, code="secret_empty")
    if len(value) > MAX_SECRET_VALUE_LENGTH:
        raise AppError(
            "Secret value exceeds the maximum allowed length.", 400, code="secret_too_large"
        )
    if "\x00" in value:
        raise AppError(
            "Secret value must not contain NUL bytes.", 400, code="secret_invalid_characters"
        )
    if retention == "saved" and _has_line_break(value):
        raise AppError(
            "Saved keys.env secrets must be single-line values; use session retention for multi-line values.",
            400,
            code="secret_single_line_required",
        )
    return value


def _storage_target_label(scope: str, retention: str, env_var: str | None) -> str:
    if retention == "session":
        return "Session memory (never saved to disk)"
    target = "Global private keys.env" if scope == "global" else "Workspace private keys.env"
    return f"{target} ({env_var})" if env_var else target


def _public_request(record: dict[str, Any]) -> dict[str, Any]:
    """Return strictly non-sensitive request metadata."""
    return {
        "id": record["id"],
        "requestId": record["id"],
        "sessionId": record["sessionId"],
        "service": record["service"],
        "purpose": record["purpose"],
        "authorizedEffect": record["authorizedEffect"],
        "scope": record["scope"],
        "retention": record["retention"],
        "envVar": record["envVar"],
        "status": record["status"],
        "handle": record["handle"],
        "maskedPreview": record["maskedPreview"],
        "storageTarget": record["storageTarget"],
        "createdAt": record["createdAt"],
        "updatedAt": record["updatedAt"],
        **({"declineReason": record["declineReason"]} if record.get("declineReason") else {}),
    }


def _public_handle(meta: dict[str, Any]) -> dict[str, Any]:
    """Return strictly non-sensitive handle metadata."""
    return {
        "handle": meta["handle"],
        "requestId": meta["requestId"],
        "sessionId": meta["sessionId"],
        "service": meta["service"],
        "envVar": meta["envVar"],
        "scope": meta["scope"],
        "retention": meta["retention"],
        "status": meta["status"],
        "maskedPreview": meta["maskedPreview"],
        "createdAt": meta["createdAt"],
        **({"revokedAt": meta["revokedAt"]} if meta.get("revokedAt") is not None else {}),
    }


def _resolve_keys_env_path(scope: str, workspace: str | None) -> tuple[Path, Path]:
    """Return (keys_env_path, owned_root) for a saved secret scope."""
    if scope == "global":
        root = declared_shared_home()
        return root / "keys.env", root
    if scope == "workspace":
        if not workspace or not isinstance(workspace, str):
            raise AppError("Workspace scope requires a conversation with a workspace directory.", 400)
        ws_root = Path(workspace).expanduser().resolve()
        if not ws_root.is_dir():
            raise AppError("The conversation's workspace directory does not exist.", 400)
        return ws_root / ".amplifier" / "keys.env", ws_root / ".amplifier"
    raise AppError("Saved secrets require scope 'workspace' or 'global'.", 400)


def _prepare_posix_lock(lock_path: Path) -> None:
    """Ensure the lock path is a regular file without following symlinks."""
    if lock_path.is_symlink():
        raise AppError("Refusing to use a symlinked secret lock file.", 400)
    flags = os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AppError("Refusing to use a symlinked secret lock file.", 400) from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AppError("Refusing to use a non-regular secret lock file.", 400)
    finally:
        os.close(fd)


def _write_saved_key(path: Path, owned_root: Path, env_var: str, value: str, *, update_global_env: bool) -> None:
    """Atomically upsert one key in a private keys.env file (0600 / Windows private ACLs)."""
    _validate_env_var(env_var, required=True)
    _validate_secret_value(value, retention="saved")
    updates = {env_var: value}
    if _WINDOWS:
        validate_key_environment(updates)
    if path.parent.is_symlink():
        raise AppError("Refusing to write to a symlinked secret directory.", 400)
    if path.is_symlink():
        raise AppError("Refusing to write to a symlinked keys.env file.", 400)
    lock_path = Path(str(path) + ".lock")
    if lock_path.is_symlink():
        raise AppError("Refusing to use a symlinked secret lock file.", 400)

    with ExitStack() as stack:
        if _WINDOWS:
            from .windows_files import directory

            pinned = stack.enter_context(directory(path.parent, owned_root=owned_root, create=True))
            try:
                pinned.publish_private(path.name + ".lock", b"", replace=False)
            except FileExistsError:
                pass
        else:
            if not path.parent.exists():
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    os.chmod(path.parent, 0o700)
                except OSError:
                    pass
            _prepare_posix_lock(lock_path)

        stack.enter_context(FileLock(str(lock_path), timeout=10))
        if _WINDOWS:
            try:
                lines = pinned.read_private(path.name, limit=1024 * 1024).decode("utf-8").splitlines()
            except FileNotFoundError:
                lines = []
        else:
            if path.parent.is_symlink():
                raise AppError("Refusing to write to a symlinked secret directory.", 400)
            if path.is_symlink():
                raise AppError("Refusing to write to a symlinked keys.env file.", 400)
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []

        lines = [
            line
            for line in lines
            if line.removeprefix("export ").split("=", 1)[0].strip() != env_var
        ]
        lines.append(f"{env_var}={shlex.quote(value)}")
        text = "\n".join(lines) + "\n"

        with _KEY_ENV_LOCK:
            if _WINDOWS:
                pinned.publish_private(path.name, text.encode("utf-8"), replace=True)
            else:
                atomic_write(path, text, private=True)
            if update_global_env:
                previous = _KEY_FILE_VALUES.get(env_var)
                if env_var not in os.environ or (
                    previous is not None and os.environ.get(env_var) == previous
                ):
                    os.environ[env_var] = value
                    _KEY_FILE_VALUES[env_var] = value


def _read_saved_key(path: Path, env_var: str) -> str | None:
    """Read one key from a private keys.env file without following symlinks."""
    if path.is_symlink() or path.parent.is_symlink():
        raise AppError("Refusing to read a symlinked keys.env file.", 400)
    if not path.exists():
        return None
    values = _read_keys(path)
    return values.get(env_var)


class PrivateSecretStore:
    """Session-scoped private secret intake and opaque handle vault."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._requests: dict[str, dict[str, Any]] = {}
        self._handles: dict[str, dict[str, Any]] = {}
        # Strictly host-memory-only raw secret values for retention="session".
        self._values: dict[str, str] = {}
        # Internal binding for retention="saved" handles (keys.env path + envVar, never plaintext).
        self._saved_bindings: dict[str, tuple[Path, str]] = {}
        # Clear any stale secretRequests from sessions loaded across host restart.
        for row in self.app.state.get("sessions", ()):
            if isinstance(row, dict) and "secretRequests" in row:
                row["secretRequests"] = []

    def _resolve_session_id(
        self,
        args: dict[str, Any],
        origin: str,
        caller_session_id: str | None,
    ) -> str:
        if origin == "agent":
            if not caller_session_id:
                raise AppError("Agent secret actions require a calling conversation.", 403)
            requested = args.get("sessionId")
            if requested is not None and requested != caller_session_id:
                raise AppError("Private secret actions must target the calling conversation.", 409)
            return caller_session_id
        session_id = args.get("sessionId") or self.app.state.get("selectedSessionId")
        if not session_id or not isinstance(session_id, str):
            raise AppError("Select or specify a conversation first.", 400)
        return session_id

    def _resident_session(self, session_id: str) -> dict[str, Any] | None:
        state = getattr(self.app, "_state", None)
        if not isinstance(state, dict):
            state = getattr(self.app, "state", None)
        if not isinstance(state, dict):
            return None
        return next(
            (
                row
                for row in state.get("sessions", [])
                if isinstance(row, dict) and row.get("id") == session_id
            ),
            None,
        )

    def _sync_session(self, session_id: str) -> None:
        # Update only an already-resident session row. Never call app._session()
        # here: _session() re-admits rows from SQLite directory and would
        # resurrect a session removed from _state['sessions'] during
        # forget_session_records() / deletion before _save() commits.
        session = self._resident_session(session_id)
        if session is None:
            return
        session["secretRequests"] = self.public_requests_for_session(session_id)

    def _prune_settled_for_session(self, session_id: str) -> None:
        """Retain at most MAX_SETTLED_REQUESTS_PER_SESSION recent settled records per session."""
        settled = [
            rec
            for rec in self._requests.values()
            if rec["sessionId"] == session_id and rec["status"] not in {"pending", "submitting"}
        ]
        if len(settled) > MAX_SETTLED_REQUESTS_PER_SESSION:
            settled.sort(key=lambda item: (item["updatedAt"], item["createdAt"], item["id"]))
            for victim in settled[: len(settled) - MAX_SETTLED_REQUESTS_PER_SESSION]:
                self._requests.pop(victim["id"], None)
                handle = victim.get("handle")
                if handle and handle in self._handles and self._handles[handle]["status"] == "revoked":
                    self._handles.pop(handle, None)

        revoked_handles = [
            meta
            for meta in self._handles.values()
            if meta["sessionId"] == session_id and meta["status"] == "revoked"
        ]
        if len(revoked_handles) > MAX_SETTLED_REQUESTS_PER_SESSION:
            revoked_handles.sort(
                key=lambda item: (item.get("revokedAt") or item["createdAt"], item["handle"])
            )
            for victim in revoked_handles[: len(revoked_handles) - MAX_SETTLED_REQUESTS_PER_SESSION]:
                self._handles.pop(victim["handle"], None)

    def public_requests_for_session(self, session_id: str) -> list[dict[str, Any]]:
        rows = [
            _public_request(rec)
            for rec in self._requests.values()
            if rec["sessionId"] == session_id
        ]
        rows.sort(key=lambda item: (item["createdAt"], item["id"]))
        return rows

    def _public_handles_for_session(self, session_id: str) -> list[dict[str, Any]]:
        rows = [
            _public_handle(meta)
            for meta in self._handles.values()
            if meta["sessionId"] == session_id
        ]
        rows.sort(key=lambda item: (item["createdAt"], item["handle"]))
        return rows

    async def dispatch(
        self,
        action: str,
        args: dict[str, Any],
        origin: str,
        command_id: str | None = None,
        caller_session_id: str | None = None,
        *,
        include_state: bool = True,
    ) -> dict[str, Any]:
        if action == "secrets.request":
            return await self._action_request(
                args, origin, caller_session_id, include_state=include_state
            )
        if action == "secrets.status":
            return await self._action_status(args, origin, caller_session_id)
        if action == "secrets.revoke":
            return await self._action_revoke(
                args, origin, caller_session_id, include_state=include_state
            )
        raise AppError(f"Unsupported secret action: {action}", 400)

    async def _action_request(
        self,
        args: dict[str, Any],
        origin: str,
        caller_session_id: str | None,
        *,
        include_state: bool,
    ) -> dict[str, Any]:
        service = _clean_text(args.get("service"), field="service", limit=200)
        purpose = _clean_text(args.get("purpose"), field="purpose", limit=1000)
        authorized_effect = _clean_text(
            args.get("authorizedEffect"), field="authorizedEffect", limit=1000
        )
        retention = args.get("retention")
        if retention not in {"session", "saved"}:
            raise AppError("retention must be 'session' or 'saved'.", 400)

        scope = args.get("scope")
        if scope is None:
            scope = "session" if retention == "session" else "global"
        if scope not in {"session", "workspace", "global"}:
            raise AppError("scope must be 'session', 'workspace', or 'global'.", 400)
        if retention == "session" and scope != "session":
            raise AppError("Session-only secrets must use scope 'session'.", 400)
        if retention == "saved" and scope == "session":
            raise AppError("Saved secrets require scope 'workspace' or 'global'.", 400)

        env_var = _validate_env_var(args.get("envVar"), required=(retention == "saved"))

        async with self.app.lock:
            session_id = self._resolve_session_id(args, origin, caller_session_id)
            session = self.app._session(session_id, hydrate=False)
            workspace = session.get("workspace")
            if scope == "workspace":
                _resolve_keys_env_path("workspace", workspace)

            pending_count = sum(
                1
                for rec in self._requests.values()
                if rec["sessionId"] == session_id and rec["status"] == "pending"
            )
            if pending_count >= MAX_PENDING_PER_SESSION:
                raise AppError(
                    "Too many pending secret requests for this conversation.", 429
                )

            now = time.time()
            request_id = f"sreq_{_secrets.token_hex(12)}"
            record = {
                "id": request_id,
                "sessionId": session_id,
                "workspace": workspace,
                "service": service,
                "purpose": purpose,
                "authorizedEffect": authorized_effect,
                "scope": scope,
                "retention": retention,
                "envVar": env_var,
                "status": "pending",
                "handle": None,
                "maskedPreview": None,
                "storageTarget": _storage_target_label(scope, retention, env_var),
                "createdAt": now,
                "updatedAt": now,
            }
            self._requests[request_id] = record
            self._sync_session(session_id)
            self.app._publish_changes(sessions=(session_id,))
            result = _public_request(record)
            revision = self.app.state["revision"]
            return {
                "accepted": True,
                "revision": revision,
                "result": result,
                **({"state": self.app.browser_state()} if include_state else {}),
            }

    async def _action_status(
        self,
        args: dict[str, Any],
        origin: str,
        caller_session_id: str | None,
    ) -> dict[str, Any]:
        async with self.app.lock:
            session_id = self._resolve_session_id(args, origin, caller_session_id)
            self.app._session(session_id, hydrate=False)
            request_id = args.get("requestId")
            handle = args.get("handle")
            if request_id:
                rec = self._requests.get(request_id)
                if rec is None or rec["sessionId"] != session_id:
                    raise AppError("Secret request not found for this conversation.", 404)
                handle_meta = (
                    _public_handle(self._handles[rec["handle"]])
                    if rec.get("handle") and rec["handle"] in self._handles
                    else None
                )
                return {
                    "accepted": True,
                    "revision": self.app.state["revision"],
                    "result": {
                        "request": _public_request(rec),
                        "handle": handle_meta,
                    },
                    "_stateIndependent": True,
                }
            if handle:
                meta = self._handles.get(handle)
                if meta is None or meta["sessionId"] != session_id:
                    raise AppError("Secret handle not found for this conversation.", 404)
                return {
                    "accepted": True,
                    "revision": self.app.state["revision"],
                    "result": {"handle": _public_handle(meta)},
                    "_stateIndependent": True,
                }
            return {
                "accepted": True,
                "revision": self.app.state["revision"],
                "result": {
                    "sessionId": session_id,
                    "requests": self.public_requests_for_session(session_id),
                    "handles": self._public_handles_for_session(session_id),
                },
                "_stateIndependent": True,
            }

    async def _action_revoke(
        self,
        args: dict[str, Any],
        origin: str,
        caller_session_id: str | None,
        *,
        include_state: bool,
    ) -> dict[str, Any]:
        handle = args.get("handle")
        request_id = args.get("requestId")
        if bool(handle) == bool(request_id):
            raise AppError("Specify exactly one of handle or requestId to revoke.", 400)

        async with self.app.lock:
            session_id = self._resolve_session_id(args, origin, caller_session_id)
            self.app._session(session_id, hydrate=False)
            now = time.time()
            revoked_handle: str | None = None
            revoked_request_id: str | None = None

            if handle:
                meta = self._handles.get(handle)
                if meta is None or meta["sessionId"] != session_id:
                    raise AppError("Secret handle not found for this conversation.", 404)
                self._values.pop(handle, None)
                self._saved_bindings.pop(handle, None)
                meta["status"] = "revoked"
                meta["revokedAt"] = now
                revoked_handle = handle
                req = self._requests.get(meta["requestId"])
                if req is not None:
                    req["status"] = "revoked"
                    req["updatedAt"] = now
                    revoked_request_id = req["id"]
            else:
                req = self._requests.get(request_id)
                if req is None or req["sessionId"] != session_id:
                    raise AppError("Secret request not found for this conversation.", 404)
                if req.get("handle") and req["handle"] in self._handles:
                    h = req["handle"]
                    self._values.pop(h, None)
                    self._saved_bindings.pop(h, None)
                    self._handles[h]["status"] = "revoked"
                    self._handles[h]["revokedAt"] = now
                    revoked_handle = h
                req["status"] = "revoked"
                req["updatedAt"] = now
                revoked_request_id = req["id"]

            self._prune_settled_for_session(session_id)
            self._sync_session(session_id)
            self.app._publish_changes(sessions=(session_id,))
            return {
                "accepted": True,
                "revision": self.app.state["revision"],
                "result": {
                    "sessionId": session_id,
                    "status": "revoked",
                    "handle": revoked_handle,
                    "requestId": revoked_request_id,
                },
                **({"state": self.app.browser_state()} if include_state else {}),
            }

    async def submit(
        self,
        *,
        request_id: str,
        session_id: str,
        value: str,
        origin: str = "ui",
    ) -> dict[str, Any]:
        """User-only submission path. Never callable by agents."""
        if origin not in {"ui", "user"}:
            raise AppError("Only the authenticated human user can submit private secrets.", 403)
        if not isinstance(request_id, str) or not request_id.strip():
            raise AppError("requestId is required.", 400)
        if not isinstance(session_id, str) or not session_id.strip():
            raise AppError("sessionId is required.", 400)
        secret_value = _validate_secret_value(value)

        # Phase 1: validate and claim the pending request atomically under lock.
        async with self.app.lock:
            self.app._session(session_id, hydrate=False)
            record = self._requests.get(request_id)
            if record is None or record["sessionId"] != session_id:
                raise AppError("Pending secret request not found for this conversation.", 404)
            if record["status"] != "pending":
                raise AppError(
                    f"This secret request is already settled ({record['status']}).", 409
                )
            retention = record["retention"]
            _validate_secret_value(secret_value, retention=retention)
            record["status"] = "submitting"
            scope = record["scope"]
            env_var = record["envVar"]
            workspace = record.get("workspace")

        # Phase 2 & Phase 3: persist (if saved) and finalize under BaseException guard
        # so cancellation or failure never wedges a request in 'submitting'.
        saved_binding: tuple[Path, str] | None = None
        finalized = False
        try:
            if retention == "saved":
                keys_path, owned_root = _resolve_keys_env_path(scope, workspace)
                await asyncio.to_thread(
                    _write_saved_key,
                    keys_path,
                    owned_root,
                    env_var,
                    secret_value,
                    update_global_env=(scope == "global"),
                )
                saved_binding = (keys_path, env_var)

            handle = f"secret:{_secrets.token_urlsafe(18)}"
            masked = _mask_preview(secret_value)
            now = time.time()

            async with self.app.lock:
                current = self._requests.get(request_id)
                if current is not record or current.get("status") != "submitting":
                    status_label = current.get("status") if current is not None else "removed"
                    raise AppError(
                        f"This secret request is no longer pending ({status_label}).", 409
                    )
                session_alive = (
                    session_id not in getattr(self.app, "_forgotten_session_ids", ())
                    and session_id not in getattr(self.app, "_deleted_session_ids", ())
                )
                if session_alive:
                    try:
                        self.app._session(session_id, hydrate=False)
                    except AppError:
                        session_alive = False
                if not session_alive:
                    raise AppError(
                        "This secret request is no longer pending (removed).", 409
                    )

                if retention == "session":
                    self._values[handle] = secret_value
                elif saved_binding is not None:
                    self._saved_bindings[handle] = saved_binding

                meta = {
                    "handle": handle,
                    "requestId": request_id,
                    "sessionId": session_id,
                    "workspace": str(Path(workspace).expanduser().resolve()) if workspace else None,
                    "service": record["service"],
                    "envVar": env_var,
                    "scope": scope,
                    "retention": retention,
                    "status": "active",
                    "maskedPreview": masked,
                    "createdAt": now,
                    "revokedAt": None,
                }
                self._handles[handle] = meta
                record["status"] = "submitted"
                record["handle"] = handle
                record["maskedPreview"] = masked
                record["updatedAt"] = now
                finalized = True

                self._prune_settled_for_session(session_id)
                self._sync_session(session_id)
                self.app._publish_changes(sessions=(session_id,))
                return {
                    "requestId": request_id,
                    "sessionId": session_id,
                    "status": "submitted",
                    "handle": handle,
                    "service": record["service"],
                    "envVar": env_var,
                    "scope": scope,
                    "retention": retention,
                    "maskedPreview": masked,
                    "storageTarget": record["storageTarget"],
                }
        except BaseException as exc:
            if (
                not finalized
                and self._requests.get(request_id) is record
                and record.get("status") == "submitting"
            ):
                record["status"] = "pending"
                self._sync_session(session_id)
            if isinstance(exc, AppError):
                raise
            if isinstance(exc, Exception):
                raise AppError("Failed to persist the secret to keys.env.", 500) from None
            raise

    async def cancel(
        self,
        *,
        request_id: str,
        session_id: str,
        reason: str | None = None,
        origin: str = "ui",
    ) -> dict[str, Any]:
        """User-only explicit decline/cancel path."""
        if origin not in {"ui", "user"}:
            raise AppError("Only the authenticated human user can decline private secrets.", 403)
        if not isinstance(request_id, str) or not request_id.strip():
            raise AppError("requestId is required.", 400)
        if not isinstance(session_id, str) or not session_id.strip():
            raise AppError("sessionId is required.", 400)
        decline_reason = None
        if reason is not None:
            if not isinstance(reason, str) or len(reason) > 500:
                raise AppError("Invalid decline reason.", 400)
            decline_reason = reason.strip() or None

        async with self.app.lock:
            record = self._requests.get(request_id)
            if record is None or record["sessionId"] != session_id:
                raise AppError("Pending secret request not found for this conversation.", 404)
            if record["status"] != "pending":
                raise AppError(
                    f"This secret request is already settled ({record['status']}).", 409
                )
            record["status"] = "declined"
            record["updatedAt"] = time.time()
            if decline_reason:
                record["declineReason"] = decline_reason
            self._prune_settled_for_session(session_id)
            self._sync_session(session_id)
            self.app._publish_changes(sessions=(session_id,))
            return {
                "requestId": request_id,
                "sessionId": session_id,
                "status": "declined",
            }

    def resolve_handle(
        self,
        handle: str,
        *,
        session_id: str,
        workspace: str | Path | None = None,
    ) -> str:
        """Internal host-side redemption API for authorized host-executed tools/services.

        NEVER expose the returned value to app_control responses, chat messages,
        state snapshots, SSE events, or logs.
        """
        if not isinstance(handle, str) or not HANDLE_RE.fullmatch(handle):
            raise AppError("Invalid secret handle.", 400)
        meta = self._handles.get(handle)
        if meta is None or meta["status"] != "active":
            raise AppError("Secret handle is not active or does not exist.", 404)

        scope = meta["scope"]
        if scope == "session":
            if not session_id or meta["sessionId"] != session_id:
                raise AppError("Secret handle is not authorized for this conversation.", 403)
        elif scope == "workspace":
            caller_ws = workspace
            if caller_ws is None and session_id:
                try:
                    caller_ws = self.app._session(session_id, hydrate=False).get("workspace")
                except AppError:
                    caller_ws = None
            resolved_caller = (
                str(Path(caller_ws).expanduser().resolve()) if caller_ws else None
            )
            if not resolved_caller or resolved_caller != meta.get("workspace"):
                raise AppError("Secret handle is not authorized for this workspace.", 403)
        elif scope == "global":
            if not session_id:
                raise AppError("A valid conversation identity is required to redeem a secret.", 403)
        else:
            raise AppError("Unsupported secret scope.", 400)

        if meta["retention"] == "session":
            raw = self._values.get(handle)
            if raw is None:
                raise AppError("Ephemeral session secret is no longer in memory.", 404)
            return raw

        binding = self._saved_bindings.get(handle)
        if binding is None:
            raise AppError("Saved secret binding is no longer available.", 404)
        keys_path, env_var = binding
        raw = _read_saved_key(keys_path, env_var)
        if raw is None:
            raise AppError("Saved secret is no longer present in keys.env.", 404)
        return raw

    def env_for_handles(
        self,
        handles: Mapping[str, str] | Iterable[str],
        *,
        session_id: str,
        workspace: str | Path | None = None,
    ) -> dict[str, str]:
        """Materialize a dict of `{ENV_VAR: raw_value}` inside the host process."""
        env: dict[str, str] = {}
        if isinstance(handles, Mapping):
            for env_var, handle in handles.items():
                name = _validate_env_var(env_var, required=True)
                env[name] = self.resolve_handle(
                    handle, session_id=session_id, workspace=workspace
                )
            return env
        for handle in handles:
            meta = self._handles.get(handle)
            if meta is None or not meta.get("envVar"):
                raise AppError(
                    "Handle has no bound envVar; pass an explicit {envVar: handle} mapping.",
                    400,
                )
            env[meta["envVar"]] = self.resolve_handle(
                handle, session_id=session_id, workspace=workspace
            )
        return env

    def end_for_session(self, session_id: str) -> int:
        """Purge all in-memory secret bookkeeping for a session.

        Saved secrets remain persisted in keys.env on disk; only this session's
        in-memory requests, handles, ephemeral values, and handle bindings are removed.
        """
        removed = 0
        for handle, meta in list(self._handles.items()):
            if meta["sessionId"] == session_id:
                self._values.pop(handle, None)
                self._saved_bindings.pop(handle, None)
                self._handles.pop(handle, None)
                removed += 1
        for request_id, rec in list(self._requests.items()):
            if rec["sessionId"] == session_id:
                self._requests.pop(request_id, None)
        self._sync_session(session_id)
        return removed

    def close(self) -> None:
        """Purge all in-memory secret values and pending requests on host shutdown."""
        self._values.clear()
        self._saved_bindings.clear()
        self._handles.clear()
        self._requests.clear()


def install_routes(app: Any) -> None:
    """Install user-only HTTP routes for private secret submission and decline."""
    from aiohttp import web
    from .prompt_suggestions import BROWSER

    service = app["service"]

    def _require_authenticated_human(request: web.Request) -> None:
        current = BROWSER.get()
        if not current or not current["valid"]():
            raise AppError(
                "Private secrets can only be submitted or declined from a signed-in browser session.",
                403,
            )

    async def _read_bounded_json(request: web.Request) -> dict[str, Any]:
        if request.content_length is not None and request.content_length > MAX_SUBMIT_BODY_BYTES:
            raise AppError("Request payload is too large.", 413, code="secret_too_large")
        data = bytearray()
        async for chunk in request.content.iter_chunked(8192):
            data.extend(chunk)
            if len(data) > MAX_SUBMIT_BODY_BYTES:
                raise AppError("Request payload is too large.", 413, code="secret_too_large")
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeError):
            # Never echo fragments of raw request bytes (could contain a secret).
            raise AppError("Invalid secret submission payload.", 400) from None
        if not isinstance(payload, dict):
            raise AppError("Invalid secret submission payload.", 400)
        return payload

    async def submit_secret(request: web.Request) -> web.Response:
        _require_authenticated_human(request)
        payload = await _read_bounded_json(request)
        extra = set(payload) - {"requestId", "sessionId", "value"}
        if extra:
            raise AppError("Unexpected fields in secret submission.", 400)
        result = await service.private_secrets.submit(
            request_id=payload.get("requestId", ""),
            session_id=payload.get("sessionId", ""),
            value=payload.get("value", ""),
            origin="ui",
        )
        return web.json_response(
            {"accepted": True, "result": result},
            headers={"Cache-Control": "no-store"},
        )

    async def cancel_secret(request: web.Request) -> web.Response:
        _require_authenticated_human(request)
        payload = await _read_bounded_json(request)
        extra = set(payload) - {"requestId", "sessionId", "reason"}
        if extra:
            raise AppError("Unexpected fields in secret decline request.", 400)
        result = await service.private_secrets.cancel(
            request_id=payload.get("requestId", ""),
            session_id=payload.get("sessionId", ""),
            reason=payload.get("reason"),
            origin="ui",
        )
        return web.json_response(
            {"accepted": True, "result": result},
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_post("/api/secrets/submit", submit_secret)
    app.router.add_post("/api/secrets/cancel", cancel_secret)
