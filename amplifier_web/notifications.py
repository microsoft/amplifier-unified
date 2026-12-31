"""Opt-in outbound notifications (ntfy, Telegram), private keys.env credentials,
OpenClaw-style 2-stroke Telegram owner pairing, and opt-in two-way Telegram replies.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets as _secrets
import shlex
import stat
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Iterable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    import httpx

from .errors import AppError
from .host.config import (
    _KEY_ENV_LOCK,
    _KEY_FILE_VALUES,
    _read_keys,
    declared_shared_home,
    validate_key_environment,
    write_private,
)
from .shared_settings import atomic_write

_LOG = logging.getLogger(__name__)
_TELEGRAM_URL_TOKEN_RE = re.compile(r"/bot[0-9]{1,20}:[A-Za-z0-9_-]+(?=/|$|\?)")


def _token_fingerprint(token: str) -> str:
    """Return a non-secret SHA-256 hex digest of a Telegram bot token (never the token itself)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""


def _redact_telegram_url(value: Any) -> Any:
    if isinstance(value, str):
        return _TELEGRAM_URL_TOKEN_RE.sub("/bot<REDACTED>", value) if "/bot" in value else value
    for mod_name in ("httpx", "httpcore"):
        mod = sys.modules.get(mod_name)
        url_cls = getattr(mod, "URL", None) if mod is not None else None
        if url_cls is not None and isinstance(value, url_cls):
            text = str(value)
            return _TELEGRAM_URL_TOKEN_RE.sub("/bot<REDACTED>", text) if "/bot" in text else value
    return value


class _TelegramTokenLogFilter(logging.Filter):
    """Ensure httpx/httpcore request logs never emit Telegram bot tokens from URL paths."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_telegram_url(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_telegram_url(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_telegram_url(v) for k, v in record.args.items()}
        elif record.args is not None:
            record.args = _redact_telegram_url(record.args)
        return True


def _install_httpx_token_log_filter() -> None:
    for logger_name in ("httpx", "httpcore"):
        logger = logging.getLogger(logger_name)
        if not any(isinstance(flt, _TelegramTokenLogFilter) for flt in logger.filters):
            logger.addFilter(_TelegramTokenLogFilter())


_install_httpx_token_log_filter()

PRESENTATION_DEFAULTS = {
    "desktop": True,
    "preview": False,
    "completionBadge": False,
    "needsInput": False,
}
# Flat delivery defaults retained for backward compatibility with #3402/v1 files.
DELIVERY_DEFAULTS = {
    "enabled": False,
    "server": "https://ntfy.sh",
    "topic": "",
    "token": "",
    "telegramEnabled": False,
    "telegramBotToken": "",
    "telegramChatId": "",
    "quietHoursEnabled": False,
    "quietHoursStart": "22:00",
    "quietHoursEnd": "07:00",
    "quietHoursTimezone": "",
}
DEFAULTS = {
    "desktop": True,
    "preview": False,
    "completionBadge": False,
    **DELIVERY_DEFAULTS,
}
PRIVATE_KEYS = ("topic", "token", "telegramBotToken", "telegramChatId")
DEFAULT_TRIGGERS = {
    "completed": True,
    "needsInput": True,
    "failed": True,
}
DEFAULT_QUIET_HOURS = {
    "enabled": False,
    "start": "22:00",
    "end": "07:00",
    "timezone": "local",
    "allowUrgent": True,
}
DEFAULT_TWO_WAY = {
    "enabled": False,
    "dmPolicy": "allowlist",
    "allowFrom": [],
    "defaultSessionId": None,
}

KEY_TELEGRAM_BOT_TOKEN = "AMPLIFIER_NOTIFY_TELEGRAM_BOT_TOKEN"
KEY_NTFY_TOPIC = "AMPLIFIER_NOTIFY_NTFY_TOPIC"
KEY_NTFY_TOKEN = "AMPLIFIER_NOTIFY_NTFY_TOKEN"
NOTIFY_ENV_KEYS = (KEY_TELEGRAM_BOT_TOKEN, KEY_NTFY_TOPIC, KEY_NTFY_TOKEN)

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_BOT_TOKEN_RE = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{1,256}")
NTFY_TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
CHAT_ID_RE = re.compile(r"-?[0-9]{1,32}")
OUTBOUND_CHAT_ID_RE = re.compile(r"-?[0-9]{1,32}|@[A-Za-z0-9_]{5,64}")
CLOCK_HHMM_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")

PAIRING_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_CODE_LENGTH = 8
SETUP_NONCE_TTL_SECONDS = 600
DM_PAIRING_TTL_SECONDS = 3600
DM_PAIRING_MAX_PENDING = 3

DEDUP_MAX_ENTRIES = 2048
SENT_LIMIT = DEDUP_MAX_ENTRIES
OUTBOUND_MESSAGE_MAP_MAX = 1024
PREVIEW_SUMMARY_MAX_CHARS = 180
MESSAGE_LIMIT = 1000
TITLE_LIMIT = 200
GENERIC_MESSAGE = "Your Amplifier response is ready."
TEST_MESSAGE = "Test notification from Amplifier."
MAX_CREDENTIALS_BODY_BYTES = 16_384

_REDACTIONS = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=:-]{6,}"), r"\1 [redacted]"),
    (re.compile(r"(?i)bot[0-9]{1,20}:[A-Za-z0-9_-]+"), "bot[redacted]"),
    (re.compile(r"(?<![0-9])[0-9]{8,}:[A-Za-z0-9_-]{30,}"), "[redacted]"),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{6,}"), "[redacted]"),
    (re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{6,}"), "[redacted]"),
)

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

_ALLOWED_TOP_LEVEL_PATCH_KEYS = frozenset({
    "desktop",
    "needsInput",
    "completionBadge",
    "preview",
    "previewMode",
    "quietHours",
    "channels",
    # Backward-compatible v1 flat ntfy keys:
    "enabled",
    "server",
    "topic",
    "token",
    # Backward-compatible #3402 flat Telegram & quiet-hours keys:
    "telegramEnabled",
    "telegramBotToken",
    "telegramChatId",
    "quietHoursEnabled",
    "quietHoursStart",
    "quietHoursEnd",
    "quietHoursTimezone",
})
_SECRET_FIELD_NAMES = frozenset({"botToken", "token", "topic", "telegramBotToken"})
HUMAN_ONLY_NOTIFICATION_ACTIONS = frozenset({
    "notifications.telegram.pairStart",
    "notifications.telegram.pairPoll",
    "notifications.telegram.pairCancel",
    "notifications.telegram.approvePairing",
})

_SAFE_ERROR_DETAILS: dict[str, str] = {
    "unauthorized": "Authentication failed. Check your saved notification credentials in Amplifier.",
    "chat_not_found": "Destination chat was not found. Re-pair Telegram in Amplifier settings.",
    "bot_blocked": "The Telegram bot was blocked by this chat. Unblock it in Telegram or re-pair in Amplifier.",
    "rate_limited": "Notification delivery was rate-limited. Amplifier will try again on future alerts.",
    "timeout": "Notification delivery timed out. Check your network connection and notification settings.",
    "network_error": "Could not reach the notification server. Check your network connection.",
}

_KNOWN_V2_KEYS = frozenset({
    "schemaVersion",
    "desktop",
    "needsInput",
    "completionBadge",
    "preview",
    "previewMode",
    "quietHours",
    "channels",
    # Legacy v1 & #3402 flat keys (lifted into v2; never persisted as raw top-level in v2):
    "enabled",
    "server",
    "topic",
    "token",
    "telegramEnabled",
    "telegramBotToken",
    "telegramChatId",
    "quietHoursEnabled",
    "quietHoursStart",
    "quietHoursEnd",
    "quietHoursTimezone",
})


class DeliveryError(RuntimeError):
    """A delivery failure whose text is safe to show and log."""


def redact_preview(text: str, *, secrets: Iterable[Any] = ()) -> str:
    """Remove saved and recognizable credentials before text leaves this computer.

    ``secrets`` are removed verbatim whatever their length: a short saved token
    cannot be told apart from ordinary text by its shape alone.
    """
    # One pass, longest first, so one secret cannot leave part of another behind.
    known = sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True)
    if known:
        text = re.sub("|".join(map(re.escape, known)), "[redacted]", text)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


@dataclass(frozen=True)
class NotificationEvent:
    """Canonical outbound notification event emitted by Amplifier."""

    kind: str  # 'completed' | 'needs_input' | 'failed' | 'test'
    event_id: str
    session_id: str | None = None
    title: str = "Amplifier"
    summary: str | None = None
    urgent: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveryResult:
    """Sanitized per-channel delivery outcome (never contains tokens or raw URLs)."""

    channel: str
    status: str  # 'sent' | 'skipped' | 'error'
    status_code: int | None = None
    error_code: str | None = None
    detail: str = ""
    message_id: int | str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "status": self.status,
            "statusCode": self.status_code,
            "errorCode": self.error_code,
            "detail": self.detail,
        }


def _safe_detail(error_code: str) -> str:
    return _SAFE_ERROR_DETAILS.get(
        error_code,
        "Notification delivery failed. Check your notification settings in Amplifier.",
    )


def _classify_httpx_exception(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    httpx_mod = sys.modules.get("httpx")
    timeout_cls = getattr(httpx_mod, "TimeoutException", None) if httpx_mod is not None else None
    if timeout_cls is not None and isinstance(exc, timeout_cls):
        return "timeout"
    return "network_error"


def _classify_telegram_http(status_code: int, description: str = "") -> str:
    if status_code == 401:
        return "unauthorized"
    if status_code == 403:
        return "bot_blocked"
    if status_code == 400:
        return "chat_not_found"
    if status_code == 429:
        return "rate_limited"
    return "network_error"


def _classify_ntfy_http(status_code: int) -> str:
    if status_code in {401, 403}:
        return "unauthorized"
    if status_code == 429:
        return "rate_limited"
    return "network_error"


def _has_line_break(value: str) -> bool:
    return any(ch in value for ch in _LINE_BREAK_CHARS)


def contains_secret_fields(payload: Any) -> bool:
    """Return True if a notifications.configure/save payload contains credential fields."""
    if not isinstance(payload, dict):
        return False
    if _SECRET_FIELD_NAMES & set(payload):
        return True
    patch = payload.get("patch")
    if isinstance(patch, dict) and contains_secret_fields(patch):
        return True
    channels = payload.get("channels")
    if isinstance(channels, dict):
        for channel_cfg in channels.values():
            if isinstance(channel_cfg, dict) and (_SECRET_FIELD_NAMES & set(channel_cfg)):
                return True
    return False


def contains_routing_fields(payload: Any) -> bool:
    """Return True if a notifications.configure/save payload mutates routing or security fields.

    Agents are fenced from changing:
    - ntfy server URL (prevents redirecting ntfy Bearer tokens to an attacker host)
    - Telegram chatId / telegramChatId
    - Telegram twoWay settings (enabled, dmPolicy, allowFrom, defaultSessionId)
    """
    if not isinstance(payload, dict):
        return False
    if "server" in payload or "telegramChatId" in payload:
        return True
    patch = payload.get("patch")
    if isinstance(patch, dict) and contains_routing_fields(patch):
        return True
    channels = payload.get("channels")
    if isinstance(channels, dict):
        ntfy = channels.get("ntfy")
        if isinstance(ntfy, dict) and "server" in ntfy:
            return True
        telegram = channels.get("telegram")
        if isinstance(telegram, dict) and ({"chatId", "twoWay"} & set(telegram)):
            return True
    return False


def _parse_hhmm(value: Any) -> int:
    if not isinstance(value, str):
        raise ValueError("Quiet hours use 24-hour HH:MM times")
    match = CLOCK_HHMM_RE.fullmatch(value)
    if not match:
        raise ValueError("Quiet hours use 24-hour HH:MM times")
    return int(match.group(1)) * 60 + int(match.group(2))


def _resolve_timezone(tz_name: Any) -> ZoneInfo | None:
    if not isinstance(tz_name, str):
        raise ValueError("Enter an IANA time zone such as America/Los_Angeles, or leave it blank")
    if tz_name in {"", "local"}:
        return None
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        raise ValueError("Enter an IANA time zone such as America/Los_Angeles, or leave it blank") from None


def is_quiet_hours_active(quiet_hours: dict[str, Any] | None, *, now: datetime | None = None) -> bool:
    """Return True when quiet hours are enabled and the current clock falls inside the window."""
    if not isinstance(quiet_hours, dict) or not quiet_hours.get("enabled"):
        return False
    try:
        start_min = _parse_hhmm(quiet_hours.get("start", DEFAULT_QUIET_HOURS["start"]))
        end_min = _parse_hhmm(quiet_hours.get("end", DEFAULT_QUIET_HOURS["end"]))
        tz = _resolve_timezone(quiet_hours.get("timezone", "local"))
    except ValueError:
        return False
    if start_min == end_min:
        return False
    if now is None:
        local_now = datetime.now(tz)
    elif now.tzinfo is not None:
        local_now = now.astimezone(tz)
    else:
        local_now = now
    cur_min = local_now.hour * 60 + local_now.minute
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def in_quiet_hours(value: dict[str, Any], now: datetime | None = None) -> bool:
    """Whether automatic pushes are paused. The end minute is not quiet.

    Accepts either flat #3402 keys (``quietHoursEnabled`` etc.) or a nested v2
    ``quietHours`` object. A naive ``now`` is already wall time in the configured zone.
    """
    if not isinstance(value, dict):
        return False
    if isinstance(value.get("quietHours"), dict) and "quietHoursEnabled" not in value:
        qh = value["quietHours"]
        enabled = bool(qh.get("enabled"))
        start_raw = qh.get("start", DEFAULT_QUIET_HOURS["start"])
        end_raw = qh.get("end", DEFAULT_QUIET_HOURS["end"])
        tz_raw = qh.get("timezone", "")
    else:
        enabled = bool(value.get("quietHoursEnabled"))
        start_raw = value.get("quietHoursStart", DELIVERY_DEFAULTS["quietHoursStart"])
        end_raw = value.get("quietHoursEnd", DELIVERY_DEFAULTS["quietHoursEnd"])
        tz_raw = value.get("quietHoursTimezone", "")
    if not enabled:
        return False
    start = _parse_hhmm(start_raw)
    end = _parse_hhmm(end_raw)
    zone = _resolve_timezone(tz_raw)
    if now is None:
        now = datetime.now(zone)
    elif now.tzinfo is not None:
        now = now.astimezone(zone)
    current = now.hour * 60 + now.minute
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def format_notification_body(
    event: NotificationEvent,
    *,
    preview_mode: str = "minimal",
    secrets: Iterable[Any] = (),
) -> tuple[str, str]:
    """Build (title, body) enforcing strict redaction rules.

    - `minimal` (default): generic redacted copy and generic title ('Amplifier')
      so nothing from the conversation leaves this computer.
    - `summary`: up to 180-char single-line credential-redacted excerpt for
      `completed` ONLY; title is also credential-redacted before truncation.
      `needs_input` and `failed` ALWAYS stay redacted!
    """
    if event.kind == "test":
        return "Amplifier", TEST_MESSAGE
    if preview_mode != "summary":
        if event.kind == "needs_input":
            return "Amplifier", "Amplifier needs your input."
        if event.kind == "failed":
            return "Amplifier", "An Amplifier task failed and needs attention."
        return "Amplifier", GENERIC_MESSAGE

    raw_title = (event.title or "Amplifier").strip() if isinstance(event.title, str) else "Amplifier"
    # Redact before truncating so a cut cannot leave part of a credential behind.
    title = (redact_preview(raw_title or "Amplifier", secrets=secrets))[:TITLE_LIMIT] or "Amplifier"
    if event.kind == "needs_input":
        return title, "Amplifier needs your input."
    if event.kind == "failed":
        return title, "An Amplifier task failed and needs attention."
    if isinstance(event.summary, str) and event.summary.strip():
        redacted = redact_preview(event.summary, secrets=secrets)
        compact = " ".join(redacted.split())
        if len(compact) > PREVIEW_SUMMARY_MAX_CHARS:
            compact = compact[: PREVIEW_SUMMARY_MAX_CHARS - 1].rstrip() + "…"
        return title, compact
    return title, GENERIC_MESSAGE


def _generate_qr_svg(data: str) -> str:
    """Generate a tiny, self-contained inline SVG QR code using `qrcode`."""
    import qrcode

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=1,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)
    parts: list[str] = []
    for y, row in enumerate(matrix):
        x = 0
        while x < size:
            if row[x]:
                start = x
                while x < size and row[x]:
                    x += 1
                parts.append(f"M{start} {y}h{x - start}v1h-{x - start}z")
            else:
                x += 1
    path_d = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'width="220" height="220" role="img" aria-label="Telegram pairing QR code" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#000000"/>'
        f"</svg>"
    )


def _prepare_posix_lock(lock_path: Path) -> None:
    if lock_path.is_symlink():
        raise ValueError("Refusing to use a symlinked secret lock file.")
    flags = os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("Refusing to use a symlinked secret lock file.") from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Refusing to use a non-regular secret lock file.")
    finally:
        os.close(fd)


def _write_notify_keys(
    keys_path: Path,
    owned_root: Path,
    updates: dict[str, str | None],
) -> None:
    """Atomically upsert or remove AMPLIFIER_NOTIFY_* keys in private keys.env.

    Updates `_KEY_FILE_VALUES` and `os.environ` under `_KEY_ENV_LOCK` so
    `bash_environment()` scrubs every stored notification secret automatically.
    """
    if not updates:
        return
    for name, value in updates.items():
        if name not in NOTIFY_ENV_KEYS:
            raise ValueError(f"Unsupported notification credential key: {name}")
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("Notification credential must be a string.")
            if "\x00" in value or _has_line_break(value):
                raise ValueError("Notification credential must be a single-line value.")

    to_set = {k: v for k, v in updates.items() if v}
    to_remove = {k for k, v in updates.items() if not v}

    if os.name == "nt" and to_set:
        validate_key_environment(to_set)

    # If we are only removing keys and keys.env does not exist, clean memory only.
    if not to_set and not keys_path.exists():
        with _KEY_ENV_LOCK:
            for name in to_remove:
                prev = _KEY_FILE_VALUES.pop(name, None)
                if prev is not None and os.environ.get(name) == prev:
                    os.environ.pop(name, None)
        return

    if keys_path.parent.is_symlink() or keys_path.is_symlink():
        raise ValueError("Refusing to write to a symlinked keys.env path.")
    lock_path = Path(str(keys_path) + ".lock")
    if lock_path.is_symlink():
        raise ValueError("Refusing to use a symlinked secret lock file.")

    with ExitStack() as stack:
        if os.name == "nt":
            from .windows_files import directory

            pinned = stack.enter_context(directory(keys_path.parent, owned_root=owned_root, create=True))
            try:
                pinned.publish_private(keys_path.name + ".lock", b"", replace=False)
            except FileExistsError:
                pass
        else:
            if not keys_path.parent.exists():
                keys_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    os.chmod(keys_path.parent, 0o700)
                except OSError:
                    pass
            _prepare_posix_lock(lock_path)

        from filelock import FileLock

        stack.enter_context(FileLock(str(lock_path), timeout=10))
        if os.name == "nt":
            try:
                existing_raw = pinned.read_private(keys_path.name, limit=1024 * 1024).decode("utf-8")
                lines = existing_raw.splitlines()
            except FileNotFoundError:
                existing_raw = ""
                lines = []
        else:
            if keys_path.parent.is_symlink() or keys_path.is_symlink():
                raise ValueError("Refusing to write to a symlinked keys.env path.")
            existing_raw = keys_path.read_text(encoding="utf-8") if keys_path.exists() else ""
            lines = existing_raw.splitlines() if existing_raw else []

        target_names = set(updates)
        kept = [
            line
            for line in lines
            if line.removeprefix("export ").split("=", 1)[0].strip() not in target_names
        ]
        if not to_set and len(kept) == len(lines):
            # Nothing to add and none of the removed keys existed on disk.
            with _KEY_ENV_LOCK:
                for name in to_remove:
                    prev = _KEY_FILE_VALUES.pop(name, None)
                    if prev is not None and os.environ.get(name) == prev:
                        os.environ.pop(name, None)
            return

        for name, value in to_set.items():
            kept.append(f"{name}={shlex.quote(value)}")
        text = ("\n".join(kept) + "\n") if kept else ""

        with _KEY_ENV_LOCK:
            if os.name == "nt":
                pinned.publish_private(keys_path.name, text.encode("utf-8"), replace=True)
            else:
                atomic_write(keys_path, text, private=True)
            for name in to_remove:
                prev = _KEY_FILE_VALUES.pop(name, None)
                if prev is not None and os.environ.get(name) == prev:
                    os.environ.pop(name, None)
            for name, value in to_set.items():
                previous = _KEY_FILE_VALUES.get(name)
                if name not in os.environ or (
                    previous is not None and os.environ.get(name) == previous
                ):
                    os.environ[name] = value
                _KEY_FILE_VALUES[name] = value


class OutboundChannel:
    """Adapter interface for an outbound notification delivery channel."""

    channel_id: str = ""

    def is_enabled(self, config: dict[str, Any]) -> bool:
        return bool(config.get("channels", {}).get(self.channel_id, {}).get("enabled"))

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        raise NotImplementedError

    def wants_event(self, config: dict[str, Any], event: NotificationEvent) -> bool:
        if event.kind == "test":
            return True
        triggers = config.get("channels", {}).get(self.channel_id, {}).get("triggers") or DEFAULT_TRIGGERS
        if event.kind == "completed":
            return bool(triggers.get("completed", True))
        if event.kind == "needs_input":
            return bool(triggers.get("needsInput", True))
        if event.kind == "failed":
            return bool(triggers.get("failed", True))
        return False

    async def send(
        self,
        event: NotificationEvent,
        config: dict[str, Any],
        secrets: dict[str, str],
        *,
        client: httpx.AsyncClient,
        preview_mode: str,
    ) -> DeliveryResult:
        raise NotImplementedError


class NtfyChannel(OutboundChannel):
    """Outbound delivery adapter for ntfy HTTPS servers."""

    channel_id = "ntfy"

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        cfg = config.get("channels", {}).get("ntfy", {})
        return bool(cfg.get("server")) and bool(secrets.get("ntfyTopic"))

    async def send(
        self,
        event: NotificationEvent,
        config: dict[str, Any],
        secrets: dict[str, str],
        *,
        client: httpx.AsyncClient,
        preview_mode: str,
    ) -> DeliveryResult:
        cfg = config.get("channels", {}).get("ntfy", {})
        server = str(cfg.get("server") or "https://ntfy.sh").rstrip("/")
        topic = secrets.get("ntfyTopic") or ""
        token = secrets.get("ntfyToken") or ""
        if not topic:
            return DeliveryResult(
                channel=self.channel_id,
                status="error",
                error_code="unauthorized",
                detail="Set an ntfy notification topic in Amplifier settings before sending.",
            )
        saved_secrets = (secrets.get("telegramBotToken", ""), secrets.get("ntfyToken", ""))
        title, body = format_notification_body(event, preview_mode=preview_mode, secrets=saved_secrets)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        payload = {"topic": topic, "title": title, "message": body[:MESSAGE_LIMIT]}
        try:
            response = await client.post(
                server,
                headers=headers,
                json=payload,
                timeout=15.0,
                follow_redirects=False,
            )
        except Exception as exc:
            code = _classify_httpx_exception(exc)
            _LOG.warning("Amplifier ntfy delivery failed (%s)", code)
            return DeliveryResult(
                channel=self.channel_id,
                status="error",
                status_code=None,
                error_code=code,
                detail=_safe_detail(code),
            )
        if 200 <= response.status_code < 300:
            return DeliveryResult(
                channel=self.channel_id,
                status="sent",
                status_code=response.status_code,
                error_code=None,
                detail="Delivered",
            )
        code = _classify_ntfy_http(response.status_code)
        _LOG.warning("Amplifier ntfy delivery returned HTTP %s (%s)", response.status_code, code)
        return DeliveryResult(
            channel=self.channel_id,
            status="error",
            status_code=response.status_code,
            error_code=code,
            detail=_safe_detail(code),
        )


class TelegramChannel(OutboundChannel):
    """Outbound delivery adapter for Telegram Bot API."""

    channel_id = "telegram"

    def __init__(self, api_base: str = TELEGRAM_API_BASE) -> None:
        self.api_base = api_base.rstrip("/")

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        cfg = config.get("channels", {}).get("telegram", {})
        return bool(secrets.get("telegramBotToken")) and bool(cfg.get("chatId"))

    async def send(
        self,
        event: NotificationEvent,
        config: dict[str, Any],
        secrets: dict[str, str],
        *,
        client: httpx.AsyncClient,
        preview_mode: str,
    ) -> DeliveryResult:
        cfg = config.get("channels", {}).get("telegram", {})
        bot_token = secrets.get("telegramBotToken") or ""
        chat_id = cfg.get("chatId")
        if not isinstance(bot_token, str) or not TELEGRAM_BOT_TOKEN_RE.fullmatch(bot_token):
            return DeliveryResult(
                channel=self.channel_id,
                status="error",
                error_code="unauthorized",
                detail="Configure a Telegram bot token in Amplifier settings before sending.",
            )
        if not chat_id:
            return DeliveryResult(
                channel=self.channel_id,
                status="error",
                error_code="chat_not_found",
                detail="Pair a Telegram chat in Amplifier settings before sending.",
            )
        saved_secrets = (bot_token, secrets.get("ntfyToken", ""))
        title, body = format_notification_body(event, preview_mode=preview_mode, secrets=saved_secrets)
        if body == GENERIC_MESSAGE and title == "Amplifier":
            text = GENERIC_MESSAGE
        else:
            text = (f"{title}\n\n{body}" if title else body)[:MESSAGE_LIMIT]
        return await self.send_raw_text(
            bot_token=bot_token,
            chat_id=str(chat_id),
            text=text,
            client=client,
            disable_notification=bool(cfg.get("silent", False)),
        )

    async def send_raw_text(
        self,
        *,
        bot_token: str,
        chat_id: str,
        text: str,
        client: httpx.AsyncClient,
        reply_to_message_id: int | str | None = None,
        disable_notification: bool = False,
    ) -> DeliveryResult:
        if not isinstance(bot_token, str) or not TELEGRAM_BOT_TOKEN_RE.fullmatch(bot_token):
            return DeliveryResult(
                channel=self.channel_id,
                status="error",
                status_code=None,
                error_code="unauthorized",
                detail=_safe_detail("unauthorized"),
            )
        url = f"{self.api_base}/bot{bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_web_page_preview": True,
            "disable_notification": bool(disable_notification),
        }
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
        try:
            response = await client.post(url, json=payload, timeout=15.0, follow_redirects=False)
        except Exception as exc:
            # CRITICAL: Never log or include exc text or request URL (contains /bot<token>/).
            code = _classify_httpx_exception(exc)
            _LOG.warning("Amplifier Telegram delivery failed (%s)", code)
            return DeliveryResult(
                channel=self.channel_id,
                status="error",
                status_code=None,
                error_code=code,
                detail=_safe_detail(code),
            )
        data: dict[str, Any] = {}
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
        if response.status_code == 200 and data.get("ok") is True:
            result_obj = data.get("result") if isinstance(data.get("result"), dict) else {}
            message_id = result_obj.get("message_id")
            return DeliveryResult(
                channel=self.channel_id,
                status="sent",
                status_code=200,
                error_code=None,
                detail="Delivered",
                message_id=message_id,
            )
        code = _classify_telegram_http(
            response.status_code,
            str(data.get("description") or ""),
        )
        _LOG.warning("Amplifier Telegram delivery returned HTTP %s (%s)", response.status_code, code)
        return DeliveryResult(
            channel=self.channel_id,
            status="error",
            status_code=response.status_code,
            error_code=code,
            detail=_safe_detail(code),
        )


def _format_sender_label(sender: dict[str, Any]) -> str:
    username = sender.get("username")
    if isinstance(username, str) and username.strip():
        return "@" + username.strip()[:64]
    parts = [
        str(sender.get(k)).strip()
        for k in ("first_name", "last_name")
        if isinstance(sender.get(k), str) and str(sender.get(k)).strip()
    ]
    if parts:
        return " ".join(parts)[:120]
    return f"User {sender.get('id', '')}".strip()


class Notifications:
    """Owner of Amplifier outbound notification preferences, secrets, pairing, and delivery."""

    def __init__(
        self,
        home: str | Path,
        *,
        shared_home: Path | Callable[[], Path] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.home = Path(home)
        self.path = self.home / "config" / "notifications.json"
        self._message_map_path = self.home / "config" / "telegram-message-map.json"
        self._shared_home_source = shared_home
        self._http_transport = http_transport
        self._clock = clock or time.time
        self._now_fn = now_fn

        self.channels: dict[str, OutboundChannel] = {
            "ntfy": NtfyChannel(),
            "telegram": TelegramChannel(),
        }

        # Bounded LRU deduplication replacing unbounded set().
        self._dedup: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        # In-flight guard so concurrent gather() calls deduplicate while failed retries still recover.
        self._in_flight: set[tuple[str, str, str]] = set()
        # Per-channel health summary: {at, status, errorCode, detail}
        self._last_delivery: dict[str, dict[str, Any]] = {}
        # Monotonic epoch incremented on clean_start(), set_telegram_bot_token(),
        # telegram_pair_cancel(), and new telegram_pair_start() calls so stale in-flight
        # pairing probes/polls cannot overwrite concurrent changes or clean start.
        self._state_epoch: int = 0
        # Active 2-stroke Telegram owner setup pairing state (in-memory, 10m TTL).
        self._setup_pairing: dict[str, Any] | None = None
        # Pending two-way DM pairing requests keyed by 8-char code (1h TTL, max 3).
        self._dm_pairings: dict[str, dict[str, Any]] = {}
        # Bounded LRU outbound Telegram message-ID -> session routing map (cap 1024).
        self._outbound_map: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._last_alerted_session_id: str | None = None
        self._telegram_update_offset: int | None = None
        self._two_way_watermark: float | None = None
        self._backlog_synced: bool = False
        self._last_poll_state_mismatch: bool = False
        self._load_outbound_map()

    def _shared_home(self) -> Path:
        if callable(self._shared_home_source):
            return Path(self._shared_home_source())
        if self._shared_home_source is not None:
            return Path(self._shared_home_source)
        return declared_shared_home()

    def _keys_env_path(self) -> Path:
        return self._shared_home() / "keys.env"

    def _make_client(self, *, timeout: float = 15.0) -> httpx.AsyncClient:
        import httpx

        _install_httpx_token_log_filter()
        kwargs: dict[str, Any] = {"timeout": timeout}
        if self._http_transport is not None:
            kwargs["transport"] = self._http_transport
        return httpx.AsyncClient(**kwargs)

    # ------------------------------------------------------------------
    # Raw storage & non-destructive v1 -> v2 read-time migration
    # ------------------------------------------------------------------

    def _read_raw(self) -> dict[str, Any]:
        if os.name == "nt":
            from . import windows_files

            try:
                with windows_files.directory(
                    self.path.parent, owned_root=self.path.parent.parent, create=False
                ) as pinned:
                    loaded = json.loads(pinned.read_private(self.path.name, limit=1024 * 1024))
                    return loaded if isinstance(loaded, dict) else {}
            except FileNotFoundError:
                return {}
        if self.path.exists():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        return {}

    def _current_now(self) -> datetime | None:
        return self._now_fn() if callable(self._now_fn) else None

    def _read_secrets(self, raw: dict[str, Any] | None = None) -> dict[str, str]:
        raw = raw if raw is not None else self._read_raw()
        keys_path = self._keys_env_path()
        try:
            keys = _read_keys(keys_path)
        except Exception:
            keys = {}
        legacy_ntfy = (
            raw.get("channels", {}).get("ntfy", {})
            if isinstance(raw.get("channels"), dict)
            and isinstance(raw.get("channels", {}).get("ntfy"), dict)
            else {}
        )
        legacy_topic = raw.get("topic") if isinstance(raw.get("topic"), str) else legacy_ntfy.get("topic")
        legacy_token = raw.get("token") if isinstance(raw.get("token"), str) else legacy_ntfy.get("token")
        legacy_bot_token = raw.get("telegramBotToken") if isinstance(raw.get("telegramBotToken"), str) else ""
        return {
            "telegramBotToken": keys.get(KEY_TELEGRAM_BOT_TOKEN) or legacy_bot_token,
            "ntfyTopic": keys.get(KEY_NTFY_TOPIC) or (legacy_topic if isinstance(legacy_topic, str) else ""),
            "ntfyToken": keys.get(KEY_NTFY_TOKEN) or (legacy_token if isinstance(legacy_token, str) else ""),
        }

    def _normalize_v2(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Non-destructively migrate v1, #3402 flat, or partial dict into canonical v2 structure."""
        desktop = raw["desktop"] if isinstance(raw.get("desktop"), bool) else True
        completion_badge = (
            raw["completionBadge"] if isinstance(raw.get("completionBadge"), bool) else False
        )
        has_needs_input = "needsInput" in raw and isinstance(raw.get("needsInput"), bool)
        needs_input = raw["needsInput"] if has_needs_input else False

        raw_preview_mode = raw.get("previewMode")
        if raw_preview_mode in {"minimal", "summary"}:
            preview_mode = raw_preview_mode
            preview = preview_mode == "summary"
        else:
            preview = raw["preview"] if isinstance(raw.get("preview"), bool) else False
            preview_mode = "summary" if preview else "minimal"

        raw_quiet = raw.get("quietHours") if isinstance(raw.get("quietHours"), dict) else {}
        qh_tz_raw = (
            raw_quiet["timezone"]
            if isinstance(raw_quiet.get("timezone"), str)
            else (raw["quietHoursTimezone"] if isinstance(raw.get("quietHoursTimezone"), str) else DEFAULT_QUIET_HOURS["timezone"])
        )
        quiet_hours = {
            "enabled": (
                raw_quiet["enabled"]
                if isinstance(raw_quiet.get("enabled"), bool)
                else (raw["quietHoursEnabled"] if isinstance(raw.get("quietHoursEnabled"), bool) else DEFAULT_QUIET_HOURS["enabled"])
            ),
            "start": (
                raw_quiet["start"]
                if isinstance(raw_quiet.get("start"), str)
                else (raw["quietHoursStart"] if isinstance(raw.get("quietHoursStart"), str) else DEFAULT_QUIET_HOURS["start"])
            ),
            "end": (
                raw_quiet["end"]
                if isinstance(raw_quiet.get("end"), str)
                else (raw["quietHoursEnd"] if isinstance(raw.get("quietHoursEnd"), str) else DEFAULT_QUIET_HOURS["end"])
            ),
            "timezone": qh_tz_raw if qh_tz_raw != "" else "local",
            "allowUrgent": (
                raw_quiet["allowUrgent"]
                if isinstance(raw_quiet.get("allowUrgent"), bool)
                else DEFAULT_QUIET_HOURS["allowUrgent"]
            ),
        }

        raw_channels = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}
        raw_ntfy = raw_channels.get("ntfy") if isinstance(raw_channels.get("ntfy"), dict) else {}
        raw_ntfy_triggers = raw_ntfy.get("triggers") if isinstance(raw_ntfy.get("triggers"), dict) else {}
        ntfy_enabled = (
            raw_ntfy["enabled"]
            if isinstance(raw_ntfy.get("enabled"), bool)
            else (raw["enabled"] if isinstance(raw.get("enabled"), bool) else False)
        )
        ntfy_server = (
            raw_ntfy["server"]
            if "server" in raw_ntfy
            else (raw["server"] if "server" in raw else "https://ntfy.sh")
        )
        ntfy = {
            "enabled": ntfy_enabled,
            "server": ntfy_server,
            "triggers": {
                k: raw_ntfy_triggers[k] if isinstance(raw_ntfy_triggers.get(k), bool) else default
                for k, default in DEFAULT_TRIGGERS.items()
            },
        }

        raw_tg = raw_channels.get("telegram") if isinstance(raw_channels.get("telegram"), dict) else {}
        raw_tg_triggers = raw_tg.get("triggers") if isinstance(raw_tg.get("triggers"), dict) else {}
        raw_two_way = raw_tg.get("twoWay") if isinstance(raw_tg.get("twoWay"), dict) else {}
        raw_allow_from = raw_two_way.get("allowFrom")
        allow_from: list[str] = []
        if isinstance(raw_allow_from, list):
            seen: set[str] = set()
            for item in raw_allow_from:
                if isinstance(item, (str, int)) and not isinstance(item, bool):
                    s = str(item).strip()
                    if s and s not in seen:
                        seen.add(s)
                        allow_from.append(s)
        dm_policy = (
            raw_two_way["dmPolicy"]
            if raw_two_way.get("dmPolicy") in {"allowlist", "pairing"}
            else DEFAULT_TWO_WAY["dmPolicy"]
        )
        default_session_id = (
            raw_two_way["defaultSessionId"]
            if isinstance(raw_two_way.get("defaultSessionId"), str) and raw_two_way["defaultSessionId"].strip()
            else None
        )
        chat_id_raw = raw_tg["chatId"] if "chatId" in raw_tg else raw.get("telegramChatId")
        chat_id = (
            str(chat_id_raw)
            if isinstance(chat_id_raw, (str, int)) and not isinstance(chat_id_raw, bool) and str(chat_id_raw) != ""
            else None
        )
        owner_label = (
            raw_tg["ownerLabel"].strip()
            if isinstance(raw_tg.get("ownerLabel"), str) and raw_tg["ownerLabel"].strip()
            else None
        )
        bot_username = (
            raw_tg["botUsername"].strip()
            if isinstance(raw_tg.get("botUsername"), str) and raw_tg["botUsername"].strip()
            else None
        )
        tg_enabled = (
            raw_tg["enabled"]
            if isinstance(raw_tg.get("enabled"), bool)
            else (raw["telegramEnabled"] if isinstance(raw.get("telegramEnabled"), bool) else False)
        )
        telegram = {
            "enabled": tg_enabled,
            "silent": raw_tg["silent"] if isinstance(raw_tg.get("silent"), bool) else False,
            "chatId": chat_id,
            "ownerLabel": owner_label,
            "botUsername": bot_username,
            "triggers": {
                k: raw_tg_triggers[k] if isinstance(raw_tg_triggers.get(k), bool) else default
                for k, default in DEFAULT_TRIGGERS.items()
            },
            "twoWay": {
                "enabled": raw_two_way["enabled"] if isinstance(raw_two_way.get("enabled"), bool) else False,
                "dmPolicy": dm_policy,
                "allowFrom": allow_from,
                "defaultSessionId": default_session_id,
            },
        }

        result: dict[str, Any] = {
            "schemaVersion": 2,
            "desktop": desktop,
            "preview": preview,
            "previewMode": preview_mode,
            "completionBadge": completion_badge,
            "quietHours": quiet_hours,
            "channels": {
                "ntfy": ntfy,
                "telegram": telegram,
            },
        }
        if has_needs_input:
            result["needsInput"] = needs_input
        # Preserve unknown top-level keys (e.g., forward-compat keys in tests).
        for key, value in raw.items():
            if key not in _KNOWN_V2_KEYS:
                result[key] = value
        return result

    def read(self) -> dict[str, Any]:
        """Return effective normalized v2 config with hydrated backward-compat fields."""
        raw = self._read_raw()
        normalized = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        ntfy = normalized["channels"]["ntfy"]
        telegram = normalized["channels"]["telegram"]
        qh = normalized["quietHours"]
        return {
            **normalized,
            "enabled": ntfy["enabled"],
            "server": ntfy["server"],
            "topic": secrets["ntfyTopic"],
            "token": secrets["ntfyToken"],
            "telegramEnabled": telegram["enabled"],
            "telegramBotToken": secrets["telegramBotToken"],
            "telegramChatId": telegram["chatId"] or "",
            "quietHoursEnabled": qh["enabled"],
            "quietHoursStart": qh["start"],
            "quietHoursEnd": qh["end"],
            "quietHoursTimezone": "" if qh["timezone"] == "local" else qh["timezone"],
        }

    def _has_active_setup_pairing(self) -> bool:
        state = self._setup_pairing
        if not state:
            return False
        if self._clock() >= state["expiresAt"]:
            self._setup_pairing = None
            return False
        return True

    def setup_pairing_expires_at(self) -> float | None:
        """Return the active setup pairing expiresAt timestamp, or None if inactive/expired."""
        if not self._has_active_setup_pairing():
            return None
        assert self._setup_pairing is not None
        return float(self._setup_pairing["expiresAt"])

    def _prune_dm_pairings(self) -> None:
        now = self._clock()
        expired = [code for code, req in self._dm_pairings.items() if now > req["expiresAt"]]
        for code in expired:
            self._dm_pairings.pop(code, None)

    def public(self) -> dict[str, Any]:
        """Return sanitized public notification state (ZERO secrets, explicit allowlist)."""
        raw = self._read_raw()
        normalized = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        self._prune_dm_pairings()
        ntfy = normalized["channels"]["ntfy"]
        telegram = normalized["channels"]["telegram"]
        qh = normalized["quietHours"]
        quiet = {
            **qh,
            "activeNow": is_quiet_hours_active(qh, now=self._current_now()),
        }
        topic_configured = bool(secrets["ntfyTopic"])
        token_configured = bool(secrets["ntfyToken"])
        bot_token_configured = bool(secrets["telegramBotToken"])
        chat_id_configured = bool(telegram["chatId"])
        pending_pairings = [
            {
                "code": req["code"],
                "senderId": req["senderId"],
                "senderLabel": req["senderLabel"],
                "createdAt": req["createdAt"],
                "expiresAt": req["expiresAt"],
            }
            for req in sorted(self._dm_pairings.values(), key=lambda r: r["createdAt"])
        ]
        # Explicit allowlist only: never copy unknown top-level keys (e.g., a hand-edited
        # botToken) and never broadcast setup-pairing nonce/deepLink/qrSvg to public state.
        return {
            "schemaVersion": 2,
            # Top-level backward-compat fields (v1 ntfy + #3402 Telegram/quiet-hours):
            "desktop": normalized["desktop"],
            "needsInput": normalized.get("needsInput", False),
            "completionBadge": normalized["completionBadge"],
            "preview": normalized["preview"],
            "previewMode": normalized["previewMode"],
            "enabled": ntfy["enabled"],
            "server": ntfy["server"],
            "topicConfigured": topic_configured,
            "tokenConfigured": token_configured,
            "telegramEnabled": telegram["enabled"],
            "telegramBotTokenConfigured": bot_token_configured,
            "telegramChatIdConfigured": chat_id_configured,
            "quietHoursEnabled": qh["enabled"],
            "quietHoursStart": qh["start"],
            "quietHoursEnd": qh["end"],
            "quietHoursTimezone": "" if qh["timezone"] == "local" else qh["timezone"],
            "quietHours": quiet,
            "channels": {
                "ntfy": {
                    "enabled": ntfy["enabled"],
                    "server": ntfy["server"],
                    "topicConfigured": topic_configured,
                    "tokenConfigured": token_configured,
                    "triggers": dict(ntfy["triggers"]),
                    "lastDelivery": self._last_delivery.get("ntfy"),
                },
                "telegram": {
                    "enabled": telegram["enabled"],
                    "silent": telegram["silent"],
                    "botTokenConfigured": bot_token_configured,
                    "botUsername": telegram["botUsername"],
                    "chatIdConfigured": chat_id_configured,
                    "ownerLabel": telegram["ownerLabel"],
                    "paired": chat_id_configured,
                    "pairingActive": self._has_active_setup_pairing(),
                    "triggers": dict(telegram["triggers"]),
                    "twoWay": {
                        "enabled": telegram["twoWay"]["enabled"],
                        "dmPolicy": telegram["twoWay"]["dmPolicy"],
                        "allowFromCount": len(telegram["twoWay"]["allowFrom"]),
                        "defaultSessionId": telegram["twoWay"]["defaultSessionId"],
                        "pendingPairings": pending_pairings,
                    },
                    "lastDelivery": self._last_delivery.get("telegram"),
                },
            },
        }

    # ------------------------------------------------------------------
    # Validation & Persistence (migrates legacy ntfy topic/token -> keys.env)
    # ------------------------------------------------------------------

    @staticmethod
    def validate_delivery(value: dict[str, Any], *, secrets: dict[str, str] | None = None) -> None:
        channels = value.get("channels") if isinstance(value.get("channels"), dict) else {}
        ntfy = channels.get("ntfy") if isinstance(channels.get("ntfy"), dict) else {}
        server = ntfy.get("server") if "server" in ntfy else value.get("server", "https://ntfy.sh")
        enabled = ntfy.get("enabled") if "enabled" in ntfy else value.get("enabled", False)
        topic = (
            secrets.get("ntfyTopic", "")
            if secrets is not None
            else (value.get("topic") or ntfy.get("topic") or "")
        )
        if not isinstance(server, str):
            raise ValueError("Enter an HTTPS notification server URL")
        url = urlsplit(server)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Enter an HTTPS notification server URL")
        if topic and (not isinstance(topic, str) or not NTFY_TOPIC_RE.fullmatch(topic)):
            raise ValueError("Topics use letters, numbers, dashes and underscores")
        if enabled and not topic:
            raise ValueError("Set a notification topic before enabling delivery")

        # Validate quietHours (both nested v2 and any flat #3402 overrides).
        qh = value.get("quietHours") if isinstance(value.get("quietHours"), dict) else {}
        if qh:
            for key in ("enabled", "allowUrgent"):
                if key in qh and type(qh[key]) is not bool:
                    raise ValueError("Quiet hours switches must be true or false")
            q_start = _parse_hhmm(qh.get("start", DEFAULT_QUIET_HOURS["start"]))
            q_end = _parse_hhmm(qh.get("end", DEFAULT_QUIET_HOURS["end"]))
            _resolve_timezone(qh.get("timezone", "local"))
            if qh.get("enabled") and q_start == q_end:
                raise ValueError("Choose different quiet hours start and end times")
        if any(k in value for k in ("quietHoursEnabled", "quietHoursStart", "quietHoursEnd", "quietHoursTimezone")):
            if "quietHoursEnabled" in value and type(value["quietHoursEnabled"]) is not bool:
                raise ValueError("Notification switches must be true or false")
            f_start = _parse_hhmm(value.get("quietHoursStart", DELIVERY_DEFAULTS["quietHoursStart"]))
            f_end = _parse_hhmm(value.get("quietHoursEnd", DELIVERY_DEFAULTS["quietHoursEnd"]))
            _resolve_timezone(value.get("quietHoursTimezone", ""))
            if value.get("quietHoursEnabled") and f_start == f_end:
                raise ValueError("Choose different quiet hours start and end times")

        # Validate telegram channel (nested v2 and/or flat #3402 keys).
        tg = channels.get("telegram") if isinstance(channels.get("telegram"), dict) else {}
        has_flat_tg = any(k in value for k in ("telegramEnabled", "telegramBotToken", "telegramChatId"))
        if tg or has_flat_tg:
            if "enabled" in tg and type(tg["enabled"]) is not bool:
                raise ValueError("Notification switches must be true or false")
            if "telegramEnabled" in value and type(value["telegramEnabled"]) is not bool:
                raise ValueError("Notification switches must be true or false")
            if "silent" in tg and type(tg["silent"]) is not bool:
                raise ValueError("Notification switches must be true or false")

            chat_id = tg.get("chatId") if "chatId" in tg else value.get("telegramChatId")
            if "telegramChatId" in value and (not tg or value["telegramChatId"] != (tg.get("chatId") or "")):
                chat_id = value["telegramChatId"]
            if chat_id is not None and chat_id != "":
                if not isinstance(chat_id, str) or not OUTBOUND_CHAT_ID_RE.fullmatch(chat_id):
                    raise ValueError("Enter a numeric Telegram chat ID or an @channel name")

            bot_token = (
                secrets.get("telegramBotToken", "")
                if secrets is not None
                else (value.get("telegramBotToken", "") if "telegramBotToken" in value else "")
            )
            if bot_token != "":
                if not isinstance(bot_token, str) or not TELEGRAM_BOT_TOKEN_RE.fullmatch(bot_token):
                    raise ValueError(
                        "Enter a Telegram bot token as digits, a colon and the token, without spaces"
                    )

            tg_enabled = bool(value.get("telegramEnabled")) if "telegramEnabled" in value else bool(tg.get("enabled"))
            if tg and "enabled" in tg:
                tg_enabled = bool(tg["enabled"]) or bool(value.get("telegramEnabled"))
            if tg_enabled and not (bot_token and chat_id):
                raise ValueError("Set a Telegram bot token and chat ID before enabling delivery")

            two_way = tg.get("twoWay") if isinstance(tg.get("twoWay"), dict) else {}
            if "enabled" in two_way and type(two_way["enabled"]) is not bool:
                raise ValueError("Notification switches must be true or false")
            dm_policy = two_way.get("dmPolicy", "allowlist")
            if dm_policy not in {"allowlist", "pairing"}:
                raise ValueError("Telegram dmPolicy must be 'allowlist' or 'pairing'.")
            allow_from = two_way.get("allowFrom", [])
            if not isinstance(allow_from, list) or len(allow_from) > 256:
                raise ValueError("Telegram allowFrom must be a list of user IDs.")
            for entry in allow_from:
                if not isinstance(entry, str) or not CHAT_ID_RE.fullmatch(entry):
                    raise ValueError("Telegram allowFrom entries must be numeric user IDs.")
            default_sid = two_way.get("defaultSessionId")
            if default_sid is not None and (not isinstance(default_sid, str) or len(default_sid) > 200):
                raise ValueError("Invalid Telegram defaultSessionId.")

    def _validate_triggers_patch(self, triggers_patch: Any) -> dict[str, bool]:
        if not isinstance(triggers_patch, dict):
            raise ValueError("Notification triggers must be an object.")
        extra = set(triggers_patch) - set(DEFAULT_TRIGGERS)
        if extra:
            raise ValueError("Unknown notification trigger.")
        for k, v in triggers_patch.items():
            if type(v) is not bool:
                raise ValueError("Notification switches must be true or false")
        return dict(triggers_patch)

    @staticmethod
    def _default_v2() -> dict[str, Any]:
        return {
            "schemaVersion": 2,
            "desktop": PRESENTATION_DEFAULTS["desktop"],
            "preview": PRESENTATION_DEFAULTS["preview"],
            "previewMode": "minimal",
            "completionBadge": PRESENTATION_DEFAULTS["completionBadge"],
            "needsInput": PRESENTATION_DEFAULTS["needsInput"],
            "quietHours": dict(DEFAULT_QUIET_HOURS),
            "channels": {
                "ntfy": {
                    "enabled": False,
                    "server": "https://ntfy.sh",
                    "triggers": dict(DEFAULT_TRIGGERS),
                },
                "telegram": {
                    "enabled": False,
                    "silent": False,
                    "chatId": None,
                    "ownerLabel": None,
                    "botUsername": None,
                    "triggers": dict(DEFAULT_TRIGGERS),
                    "twoWay": {
                        "enabled": False,
                        "dmPolicy": "allowlist",
                        "allowFrom": [],
                        "defaultSessionId": None,
                    },
                },
            },
        }

    @staticmethod
    def _extract_legacy_ntfy_updates(
        raw: dict[str, Any],
        *,
        existing_updates: dict[str, str | None] | None = None,
    ) -> dict[str, str | None]:
        """Collect legacy inline v1/#3402 secret values (topic, token, telegramBotToken) to migrate into keys.env."""
        updates: dict[str, str | None] = dict(existing_updates or {})
        raw_channels = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}
        raw_ntfy_inline = raw_channels.get("ntfy") if isinstance(raw_channels.get("ntfy"), dict) else {}
        if KEY_NTFY_TOPIC not in updates:
            legacy_topic = (
                raw.get("topic")
                if isinstance(raw.get("topic"), str) and raw.get("topic")
                else (
                    raw_ntfy_inline.get("topic")
                    if isinstance(raw_ntfy_inline.get("topic"), str) and raw_ntfy_inline.get("topic")
                    else None
                )
            )
            if legacy_topic:
                updates[KEY_NTFY_TOPIC] = legacy_topic
        if KEY_NTFY_TOKEN not in updates:
            legacy_token = (
                raw.get("token")
                if isinstance(raw.get("token"), str) and raw.get("token")
                else (
                    raw_ntfy_inline.get("token")
                    if isinstance(raw_ntfy_inline.get("token"), str) and raw_ntfy_inline.get("token")
                    else None
                )
            )
            if legacy_token:
                updates[KEY_NTFY_TOKEN] = legacy_token
        if KEY_TELEGRAM_BOT_TOKEN not in updates:
            legacy_bot_token = (
                raw.get("telegramBotToken")
                if isinstance(raw.get("telegramBotToken"), str) and raw.get("telegramBotToken")
                else None
            )
            if legacy_bot_token:
                updates[KEY_TELEGRAM_BOT_TOKEN] = legacy_bot_token
        return updates

    def _persist_v2(
        self,
        raw: dict[str, Any],
        normalized: dict[str, Any],
        *,
        key_updates: dict[str, str | None] | None = None,
    ) -> None:
        """Single migration-aware persistence helper for all v2 notifications.json writes.

        Migrates any legacy inline v1/#3402 secrets (ntfy topic/token, telegramBotToken)
        into private keys.env BEFORE rewriting notifications.json as v2 (which never
        stores plaintext credentials).
        """
        explicit_keys = set(key_updates or {})
        merged_updates = self._extract_legacy_ntfy_updates(raw, existing_updates=key_updates)
        if merged_updates:
            try:
                existing_keys = _read_keys(self._keys_env_path())
            except Exception:
                existing_keys = {}
            for k in (KEY_NTFY_TOPIC, KEY_NTFY_TOKEN, KEY_TELEGRAM_BOT_TOKEN):
                if k not in explicit_keys and k in merged_updates and existing_keys.get(k):
                    merged_updates.pop(k, None)
        if merged_updates:
            _write_notify_keys(self._keys_env_path(), self._shared_home(), merged_updates)
        write_private(self.path, json.dumps(normalized), owned_root=self.path.parent.parent)

    def save(
        self,
        patch: dict[str, Any],
        *,
        expected: dict[str, Any] | None = None,
        allow_credentials: bool = True,
        allow_routing: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Notification preferences patch must be an object.")
        if set(patch) - _ALLOWED_TOP_LEVEL_PATCH_KEYS:
            raise ValueError("Unknown notification preference")
        if not allow_credentials and contains_secret_fields(patch):
            raise ValueError(
                "Notification credentials can only be changed through the browser credentials endpoint."
            )
        if not allow_routing and contains_routing_fields(patch):
            raise ValueError(
                "Notification routing and two-way settings can only be changed from a human UI session."
            )

        if expected is not None:
            if self.reset_snapshot() != expected:
                raise ValueError("Notification preferences changed. Preview Reset again.")
            raw = json.loads(expected["text"]) if expected["present"] else {}
        else:
            raw = self._read_raw()

        for key in (
            "desktop",
            "enabled",
            "preview",
            "completionBadge",
            "needsInput",
            "telegramEnabled",
            "quietHoursEnabled",
        ):
            if key in patch and type(patch[key]) is not bool:
                raise ValueError("Notification switches must be true or false")

        for key in (
            "telegramBotToken",
            "telegramChatId",
            "quietHoursStart",
            "quietHoursEnd",
            "quietHoursTimezone",
        ):
            if key in patch and type(patch[key]) is not str:
                raise ValueError("Notification connection and schedule settings must be text")

        if "previewMode" in patch:
            if patch["previewMode"] not in {"minimal", "summary"}:
                raise ValueError("previewMode must be 'minimal' or 'summary'")
            if "preview" in patch and patch["preview"] != (patch["previewMode"] == "summary"):
                raise ValueError("preview and previewMode cannot conflict")

        normalized = self._normalize_v2(raw)
        was_two_way_enabled = bool(normalized["channels"]["telegram"]["twoWay"]["enabled"])
        secrets = self._read_secrets(raw)
        old_bot_token = secrets["telegramBotToken"]

        # Explicit credential mutations (legacy inline topic/token/telegramBotToken are migrated by _persist_v2).
        key_updates: dict[str, str | None] = {}

        # Apply top-level presentation keys.
        for key in ("desktop", "completionBadge", "needsInput"):
            if key in patch:
                normalized[key] = patch[key]
        if "previewMode" in patch:
            normalized["previewMode"] = patch["previewMode"]
            normalized["preview"] = patch["previewMode"] == "summary"
        elif "preview" in patch:
            normalized["preview"] = patch["preview"]
            normalized["previewMode"] = "summary" if patch["preview"] else "minimal"

        # Apply flat #3402 quietHours keys first, then structured v2 quietHours if provided.
        qh = dict(normalized["quietHours"])
        if "quietHoursEnabled" in patch:
            qh["enabled"] = patch["quietHoursEnabled"]
        if "quietHoursStart" in patch:
            qh["start"] = patch["quietHoursStart"]
        if "quietHoursEnd" in patch:
            qh["end"] = patch["quietHoursEnd"]
        if "quietHoursTimezone" in patch:
            qh["timezone"] = patch["quietHoursTimezone"] or "local"
        if "quietHours" in patch:
            qh_patch = patch["quietHours"]
            if not isinstance(qh_patch, dict):
                raise ValueError("quietHours must be an object.")
            if set(qh_patch) - set(DEFAULT_QUIET_HOURS):
                raise ValueError("Unknown quiet hours preference.")
            for k in ("enabled", "allowUrgent"):
                if k in qh_patch and type(qh_patch[k]) is not bool:
                    raise ValueError("Notification switches must be true or false")
            qh = {**qh, **qh_patch}
            if qh.get("timezone") == "":
                qh["timezone"] = "local"
        normalized["quietHours"] = qh

        # Apply flat v1 ntfy keys.
        ntfy = dict(normalized["channels"]["ntfy"])
        ntfy["triggers"] = dict(ntfy["triggers"])
        if "enabled" in patch:
            ntfy["enabled"] = patch["enabled"]
        if "server" in patch:
            ntfy["server"] = patch["server"]
        if "topic" in patch:
            topic_val = patch["topic"]
            if topic_val is None:
                topic_val = ""
            if not isinstance(topic_val, str):
                raise ValueError("Topics use letters, numbers, dashes and underscores")
            secrets["ntfyTopic"] = topic_val
            key_updates[KEY_NTFY_TOPIC] = topic_val or None
        if "token" in patch:
            token_val = patch["token"]
            if token_val is None:
                token_val = ""
            if not isinstance(token_val, str):
                raise ValueError("Notification token must be a string")
            secrets["ntfyToken"] = token_val
            key_updates[KEY_NTFY_TOKEN] = token_val or None

        telegram = dict(normalized["channels"]["telegram"])
        telegram["triggers"] = dict(telegram["triggers"])
        telegram["twoWay"] = {
            **telegram["twoWay"],
            "allowFrom": list(telegram["twoWay"]["allowFrom"]),
        }

        # Apply flat #3402 Telegram keys.
        if "telegramEnabled" in patch:
            telegram["enabled"] = patch["telegramEnabled"]
        if "telegramBotToken" in patch:
            bot_tok = patch["telegramBotToken"]
            secrets["telegramBotToken"] = bot_tok
            key_updates[KEY_TELEGRAM_BOT_TOKEN] = bot_tok or None
            if not bot_tok:
                telegram["botUsername"] = None
        if "telegramChatId" in patch:
            flat_cid = patch["telegramChatId"]
            telegram["chatId"] = flat_cid if flat_cid != "" else None

        # Apply structured v2 channels patch.
        if "channels" in patch:
            ch_patch = patch["channels"]
            if not isinstance(ch_patch, dict):
                raise ValueError("channels must be an object.")
            if set(ch_patch) - {"ntfy", "telegram"}:
                raise ValueError("Unknown notification channel.")
            if "ntfy" in ch_patch:
                np = ch_patch["ntfy"]
                if not isinstance(np, dict):
                    raise ValueError("ntfy channel config must be an object.")
                if set(np) - {"enabled", "server", "triggers", "topic", "token"}:
                    raise ValueError("Unknown ntfy channel preference.")
                if "enabled" in np:
                    if type(np["enabled"]) is not bool:
                        raise ValueError("Notification switches must be true or false")
                    ntfy["enabled"] = np["enabled"]
                if "server" in np:
                    ntfy["server"] = np["server"]
                if "triggers" in np:
                    ntfy["triggers"].update(self._validate_triggers_patch(np["triggers"]))
                if "topic" in np:
                    tval = "" if np["topic"] is None else np["topic"]
                    if not isinstance(tval, str):
                        raise ValueError("Topics use letters, numbers, dashes and underscores")
                    secrets["ntfyTopic"] = tval
                    key_updates[KEY_NTFY_TOPIC] = tval or None
                if "token" in np:
                    tok = "" if np["token"] is None else np["token"]
                    if not isinstance(tok, str):
                        raise ValueError("Notification token must be a string")
                    secrets["ntfyToken"] = tok
                    key_updates[KEY_NTFY_TOKEN] = tok or None

            if "telegram" in ch_patch:
                tp = ch_patch["telegram"]
                if not isinstance(tp, dict):
                    raise ValueError("telegram channel config must be an object.")
                if set(tp) - {"enabled", "silent", "chatId", "ownerLabel", "botUsername", "triggers", "twoWay"}:
                    raise ValueError("Unknown telegram channel preference.")
                if "enabled" in tp:
                    if type(tp["enabled"]) is not bool:
                        raise ValueError("Notification switches must be true or false")
                    telegram["enabled"] = tp["enabled"]
                if "silent" in tp:
                    if type(tp["silent"]) is not bool:
                        raise ValueError("Notification switches must be true or false")
                    telegram["silent"] = tp["silent"]
                if "chatId" in tp:
                    cid = tp["chatId"]
                    if cid is None or cid == "":
                        telegram["chatId"] = None
                    elif isinstance(cid, str):
                        telegram["chatId"] = cid
                    elif isinstance(cid, int) and not isinstance(cid, bool):
                        telegram["chatId"] = str(cid)
                    else:
                        raise ValueError("Enter a numeric Telegram chat ID or an @channel name")
                if "ownerLabel" in tp:
                    ol = tp["ownerLabel"]
                    if ol is None or ol == "":
                        telegram["ownerLabel"] = None
                    elif isinstance(ol, str):
                        telegram["ownerLabel"] = ol.strip()[:120] or None
                    else:
                        raise ValueError("Invalid Telegram ownerLabel.")
                if "botUsername" in tp:
                    bu = tp["botUsername"]
                    if bu is None or bu == "":
                        telegram["botUsername"] = None
                    elif isinstance(bu, str):
                        telegram["botUsername"] = bu.strip().lstrip("@")[:64] or None
                    else:
                        raise ValueError("Invalid Telegram botUsername.")
                if "triggers" in tp:
                    telegram["triggers"].update(self._validate_triggers_patch(tp["triggers"]))
                if "twoWay" in tp:
                    tw = tp["twoWay"]
                    if not isinstance(tw, dict):
                        raise ValueError("telegram.twoWay must be an object.")
                    if set(tw) - {"enabled", "dmPolicy", "allowFrom", "defaultSessionId"}:
                        raise ValueError("Unknown telegram.twoWay preference.")
                    if "enabled" in tw:
                        if type(tw["enabled"]) is not bool:
                            raise ValueError("Notification switches must be true or false")
                        telegram["twoWay"]["enabled"] = tw["enabled"]
                    if "dmPolicy" in tw:
                        telegram["twoWay"]["dmPolicy"] = tw["dmPolicy"]
                    if "allowFrom" in tw:
                        af = tw["allowFrom"]
                        if not isinstance(af, list):
                            raise ValueError("Telegram allowFrom must be a list of user IDs.")
                        cleaned_af: list[str] = []
                        seen_af: set[str] = set()
                        for entry in af:
                            if isinstance(entry, bool) or not isinstance(entry, (str, int)):
                                raise ValueError("Telegram allowFrom entries must be numeric user IDs.")
                            s = str(entry).strip()
                            if not CHAT_ID_RE.fullmatch(s):
                                raise ValueError("Telegram allowFrom entries must be numeric user IDs.")
                            if s not in seen_af:
                                seen_af.add(s)
                                cleaned_af.append(s)
                        telegram["twoWay"]["allowFrom"] = cleaned_af
                    if "defaultSessionId" in tw:
                        ds = tw["defaultSessionId"]
                        if ds is None or ds == "":
                            telegram["twoWay"]["defaultSessionId"] = None
                        elif isinstance(ds, str):
                            telegram["twoWay"]["defaultSessionId"] = ds.strip() or None
                        else:
                            raise ValueError("Invalid Telegram defaultSessionId.")

        normalized["channels"] = {"ntfy": ntfy, "telegram": telegram}
        self.validate_delivery(normalized, secrets=secrets)

        # Persist keys.env (including any legacy v1/#3402 migration) BEFORE writing v2 JSON.
        self._persist_v2(raw, normalized, key_updates=key_updates)

        if KEY_TELEGRAM_BOT_TOKEN in key_updates and secrets["telegramBotToken"] != old_bot_token:
            self._state_epoch += 1
            self._setup_pairing = None
            self._dm_pairings.clear()
            self._clear_outbound_map()
            self._telegram_update_offset = None
            self._two_way_watermark = None
            self._backlog_synced = False

        # Update stale-backlog watermark whenever two-way opt-in toggles.
        now_two_way_enabled = bool(telegram["twoWay"]["enabled"])
        if now_two_way_enabled and not was_two_way_enabled:
            self._two_way_watermark = self._clock()
            self._backlog_synced = False
        elif not now_two_way_enabled and was_two_way_enabled:
            self._two_way_watermark = None
            self._backlog_synced = False
        return self.public()

    # ------------------------------------------------------------------
    # Write-only credential management (called from browser-only HTTP route)
    # ------------------------------------------------------------------

    def _clear_outbound_map(self) -> None:
        self._outbound_map.clear()
        self._last_alerted_session_id = None
        try:
            if self._message_map_path.exists() and not self._message_map_path.is_symlink():
                self._message_map_path.unlink()
        except OSError:
            pass

    async def set_telegram_bot_token(
        self,
        bot_token: str | None,
        *,
        skip_probe: bool = False,
    ) -> dict[str, Any]:
        """Validate, optionally probe getMe, and store/clear Telegram bot token in keys.env."""
        if bot_token is None or bot_token == "":
            self._state_epoch += 1
            self._setup_pairing = None
            self._dm_pairings.clear()
            self._clear_outbound_map()
            self._telegram_update_offset = None
            self._two_way_watermark = None
            self._backlog_synced = False
            raw = self._read_raw()
            if raw:
                normalized = self._normalize_v2(raw)
                normalized["channels"]["telegram"]["enabled"] = False
                normalized["channels"]["telegram"]["botUsername"] = None
                self._persist_v2(raw, normalized, key_updates={KEY_TELEGRAM_BOT_TOKEN: None})
            else:
                _write_notify_keys(
                    self._keys_env_path(),
                    self._shared_home(),
                    {KEY_TELEGRAM_BOT_TOKEN: None},
                )
            return {"botUsername": None, "notificationSettings": self.public()}

        if not isinstance(bot_token, str):
            raise AppError("Invalid Telegram bot token.", 400)
        cleaned = bot_token.strip()
        if not TELEGRAM_BOT_TOKEN_RE.fullmatch(cleaned):
            raise AppError("Invalid Telegram bot token format.", 400)

        bot_username: str | None = None
        if not skip_probe:
            bot_username = await self._probe_telegram_get_me(cleaned)

        raw = self._read_raw()
        normalized = self._normalize_v2(raw)
        if bot_username is not None:
            normalized["channels"]["telegram"]["botUsername"] = bot_username
        self._persist_v2(raw, normalized, key_updates={KEY_TELEGRAM_BOT_TOKEN: cleaned})
        # Reset polling cursor, pairing state, and outbound routing map whenever the bot token is set/replaced.
        self._state_epoch += 1
        self._setup_pairing = None
        self._dm_pairings.clear()
        self._clear_outbound_map()
        self._telegram_update_offset = None
        self._two_way_watermark = None
        self._backlog_synced = False
        return {"botUsername": normalized["channels"]["telegram"]["botUsername"], "notificationSettings": self.public()}

    async def set_ntfy_credentials(
        self,
        *,
        topic: Any = ...,
        token: Any = ...,
    ) -> dict[str, Any]:
        """Write/clear ntfy topic & token directly into keys.env and strip legacy JSON fields."""
        raw = self._read_raw()
        normalized = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        key_updates: dict[str, str | None] = {}

        if topic is not ...:
            if topic is None or topic == "":
                secrets["ntfyTopic"] = ""
                key_updates[KEY_NTFY_TOPIC] = None
                normalized["channels"]["ntfy"]["enabled"] = False
            elif isinstance(topic, str) and NTFY_TOPIC_RE.fullmatch(topic):
                secrets["ntfyTopic"] = topic
                key_updates[KEY_NTFY_TOPIC] = topic
            else:
                raise AppError("Topics use letters, numbers, dashes and underscores.", 400)

        if token is not ...:
            if token is None or token == "":
                secrets["ntfyToken"] = ""
                key_updates[KEY_NTFY_TOKEN] = None
            elif isinstance(token, str) and "\x00" not in token and not _has_line_break(token):
                secrets["ntfyToken"] = token
                key_updates[KEY_NTFY_TOKEN] = token
            else:
                raise AppError("Invalid ntfy token.", 400)

        try:
            self.validate_delivery(normalized, secrets=secrets)
        except ValueError as exc:
            raise AppError(str(exc), 400) from None

        # Migrate any remaining legacy inline topic/token and rewrite clean v2 JSON.
        self._persist_v2(raw, normalized, key_updates=key_updates)
        return {"notificationSettings": self.public()}

    async def _probe_telegram_get_me(self, bot_token: str) -> str:
        channel = self.channels["telegram"]
        assert isinstance(channel, TelegramChannel)
        url = f"{channel.api_base}/bot{bot_token}/getMe"
        try:
            async with self._make_client(timeout=15.0) as client:
                response = await client.get(url, timeout=15.0, follow_redirects=False)
        except Exception as exc:
            code = _classify_httpx_exception(exc)
            raise AppError(_safe_detail(code), 400, code=code) from None
        data: dict[str, Any] = {}
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
        if response.status_code != 200 or data.get("ok") is not True:
            code = _classify_telegram_http(response.status_code, str(data.get("description") or ""))
            raise AppError(_safe_detail(code), 400, code=code)
        result = data.get("result")
        username = result.get("username") if isinstance(result, dict) else None
        if not isinstance(username, str) or not username.strip():
            raise AppError("Telegram bot account has no username.", 400, code="unauthorized")
        return username.strip()

    # ------------------------------------------------------------------
    # Reset & Clean Start (CAS snapshot contract preserved)
    # ------------------------------------------------------------------

    def reset_snapshot(self) -> dict[str, Any]:
        """Read one private bounded preference file, retaining an absence witness."""
        return self._read_snapshot(validate_delivery=True)

    def _read_snapshot(self, *, validate_delivery: bool = True) -> dict[str, Any]:
        if os.name == "nt":
            from .clean_start_reset import private_snapshot

            snapshot = private_snapshot(self.path, self.path.parent.parent)
            raw = snapshot["content"]
            if raw is None:
                return {"present": False, "parent": snapshot["parents"], "text": None, "identity": None}
            self._reset_value(raw, validate_delivery=validate_delivery)
            return {
                "present": True,
                "parent": snapshot["parents"],
                "text": raw.decode("utf-8"),
                "identity": snapshot["identity"],
            }
        from .staged_sources import owned_path

        home = self.path.parent.parent
        owned_path(self.path, home)
        try:
            parent = self.path.parent.lstat()
        except FileNotFoundError:
            return {"present": False, "parent": None, "text": None, "identity": None}
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError("Notification preferences need their existing private folder.")
        stamp = {
            "device": parent.st_dev,
            "inode": parent.st_ino,
            "mode": parent.st_mode,
            "uid": parent.st_uid,
        }
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {"present": False, "parent": stamp, "text": None, "identity": None}
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > 1024 * 1024
            ):
                raise ValueError("Notification preferences are not a private bounded file.")
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) != info.st_size or len(raw) > 1024 * 1024:
            raise ValueError("Notification preferences changed while being read.")
        self._reset_value(raw, validate_delivery=validate_delivery)
        return {
            "present": True,
            "parent": stamp,
            "text": raw.decode("utf-8"),
            "identity": {
                "device": info.st_dev,
                "inode": info.st_ino,
                "mode": info.st_mode,
                "uid": info.st_uid,
                "size": info.st_size,
                "mtime": info.st_mtime_ns,
            },
        }

    def _reset_value(self, raw: bytes, *, validate_delivery: bool = True) -> None:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Notification preferences are not an object.")
        if any(key in value and type(value[key]) is not bool for key in PRESENTATION_DEFAULTS):
            raise ValueError("Notification switches must be true or false.")
        if validate_delivery and any(
            value.get(key, default) != default for key, default in PRESENTATION_DEFAULTS.items()
        ):
            normalized = self._normalize_v2(value)
            secrets = self._read_secrets(value)
            self.validate_delivery(normalized, secrets=secrets)

    def reset_needed(self, snapshot: dict[str, Any]) -> bool:
        value = json.loads(snapshot["text"]) if snapshot["present"] else {}
        return any(value.get(key, default) != default for key, default in PRESENTATION_DEFAULTS.items())

    def reset_presentation(self, expected: dict[str, Any]) -> dict[str, Any]:
        """Reset presentation flags only; keep delivery settings and keys.env intact."""
        if self.reset_snapshot() != expected:
            raise ValueError("Notification preferences changed. Preview Reset again.")
        if not self.reset_needed(expected):
            return self.public()
        result = self.save(PRESENTATION_DEFAULTS, expected=expected)
        from .reset_retention import _sync_directory

        _sync_directory(self.path.parent)
        return result

    def clean_start(self, expected: dict[str, Any]) -> dict[str, Any]:
        """Clear notifications.json AND remove all 3 AMPLIFIER_NOTIFY_* keys from keys.env.

        Order of operations:
        1. Validate `expected` against the current raw snapshot BEFORE mutating keys.env
           (without re-validating obsolete delivery credentials, which SetupManager.clean_start
           may already have wiped).
        2. Delete AMPLIFIER_NOTIFY_TELEGRAM_BOT_TOKEN, AMPLIFIER_NOTIFY_NTFY_TOPIC, and
           AMPLIFIER_NOTIFY_NTFY_TOKEN from keys.env.
        3. Reset in-memory pairing, cursor, dedup, and outbound message map state.
        4. Write fresh default v2 notifications.json directly (bypassing v1 migration and
           obsolete delivery validation).
        """
        if self._read_snapshot(validate_delivery=False) != expected:
            raise ValueError("Notification settings changed. Preview Start fresh again.")

        _write_notify_keys(
            self._keys_env_path(),
            self._shared_home(),
            {k: None for k in NOTIFY_ENV_KEYS},
        )

        self._state_epoch += 1
        self._setup_pairing = None
        self._dm_pairings.clear()
        self._clear_outbound_map()
        self._last_delivery.clear()
        self._dedup.clear()
        self._telegram_update_offset = None
        self._two_way_watermark = None
        self._backlog_synced = False

        if not expected["present"]:
            return self.public()

        write_private(
            self.path,
            json.dumps(self._default_v2()),
            owned_root=self.path.parent.parent,
        )
        from .reset_retention import _sync_directory

        _sync_directory(self.path.parent)
        return self.public()

    # ------------------------------------------------------------------
    # Deduplication, Health & Fanout Dispatch
    # ------------------------------------------------------------------

    def _is_duplicate(self, channel_id: str, kind: str, event_id: str) -> bool:
        """Return True if this (channel, kind, event_id) was already delivered."""
        if kind == "test" or not event_id:
            return False
        key = (channel_id, kind, event_id)
        if key in self._dedup:
            self._dedup.move_to_end(key)
            return True
        return False

    def _record_dedup(self, channel_id: str, kind: str, event_id: str) -> None:
        """Record a successfully delivered event in bounded LRU (cap 2048)."""
        if kind == "test" or not event_id:
            return
        key = (channel_id, kind, event_id)
        self._dedup[key] = self._clock()
        self._dedup.move_to_end(key)
        while len(self._dedup) > DEDUP_MAX_ENTRIES:
            self._dedup.popitem(last=False)

    def _dedup_check_and_record(self, channel_id: str, kind: str, event_id: str) -> bool:
        """Return True if duplicate; otherwise record in bounded LRU (cap 2048)."""
        if self._is_duplicate(channel_id, kind, event_id):
            return True
        self._record_dedup(channel_id, kind, event_id)
        return False

    def _record_health(self, result: DeliveryResult) -> None:
        if result.status == "skipped":
            return
        self._last_delivery[result.channel] = {
            "at": self._clock(),
            "status": result.status,
            "errorCode": result.error_code,
            "detail": result.detail,
        }

    def _telegram_state_matches(self, captured_epoch: int, captured_token_fp: str) -> bool:
        """Return True only if neither _state_epoch nor the Telegram bot token changed."""
        if self._state_epoch != captured_epoch or not captured_token_fp:
            return False
        current_secrets = self._read_secrets()
        return _token_fingerprint(current_secrets["telegramBotToken"]) == captured_token_fp

    def _record_outbound_message(
        self,
        chat_id: str,
        message_id: int | str,
        event: NotificationEvent,
    ) -> None:
        if not event.session_id:
            return
        key = (str(chat_id), str(message_id))
        self._outbound_map[key] = {
            "sessionId": event.session_id,
            "kind": event.kind,
            "eventId": event.event_id,
            "at": self._clock(),
        }
        self._outbound_map.move_to_end(key)
        while len(self._outbound_map) > OUTBOUND_MESSAGE_MAP_MAX:
            self._outbound_map.popitem(last=False)
        self._last_alerted_session_id = event.session_id
        self._save_outbound_map()

    def _load_outbound_map(self) -> None:
        try:
            if not self._message_map_path.exists() or self._message_map_path.is_symlink():
                return
            data = json.loads(self._message_map_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            entries = data.get("entries")
            if isinstance(entries, list):
                for row in entries[-OUTBOUND_MESSAGE_MAP_MAX:]:
                    if (
                        isinstance(row, dict)
                        and isinstance(row.get("chatId"), str)
                        and isinstance(row.get("messageId"), str)
                        and isinstance(row.get("sessionId"), str)
                    ):
                        self._outbound_map[(row["chatId"], row["messageId"])] = {
                            "sessionId": row["sessionId"],
                            "kind": str(row.get("kind") or ""),
                            "eventId": str(row.get("eventId") or ""),
                            "at": float(row.get("at") or 0.0),
                        }
            last_sid = data.get("lastAlertedSessionId")
            if isinstance(last_sid, str) and last_sid:
                self._last_alerted_session_id = last_sid
        except Exception:
            pass

    def _save_outbound_map(self) -> None:
        try:
            payload = {
                "lastAlertedSessionId": self._last_alerted_session_id,
                "entries": [
                    {
                        "chatId": chat_id,
                        "messageId": message_id,
                        **meta,
                    }
                    for (chat_id, message_id), meta in self._outbound_map.items()
                ],
            }
            write_private(
                self._message_map_path,
                json.dumps(payload),
                owned_root=self._message_map_path.parent.parent,
            )
        except Exception:
            pass

    async def dispatch(
        self,
        event: NotificationEvent,
        *,
        only_channel: str | None = None,
    ) -> list[DeliveryResult]:
        """Fan out one notification event across enabled channels concurrently."""
        raw = self._read_raw()
        config = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        preview_mode = config["previewMode"]

        if only_channel is not None:
            if only_channel not in self.channels:
                raise ValueError(f"Unknown notification channel: {only_channel}")
            targets = [self.channels[only_channel]]
        else:
            targets = list(self.channels.values())

        # Quiet hours check (test ALWAYS bypasses quiet hours).
        quiet_active = (
            event.kind != "test"
            and is_quiet_hours_active(config["quietHours"], now=self._current_now())
        )
        is_urgent = event.urgent or event.kind in {"needs_input", "failed"}
        quiet_suppress = quiet_active and not (
            is_urgent and config["quietHours"].get("allowUrgent", True)
        )

        results: list[DeliveryResult] = []
        to_send: list[OutboundChannel] = []
        in_flight_keys: list[tuple[str, str, str]] = []
        for channel in targets:
            key = (channel.channel_id, event.kind, event.event_id)
            if only_channel is None and not channel.is_enabled(config):
                self._record_dedup(channel.channel_id, event.kind, event.event_id)
                continue
            if only_channel is None and not channel.is_configured(config, secrets):
                self._record_dedup(channel.channel_id, event.kind, event.event_id)
                continue
            if not channel.wants_event(config, event):
                results.append(
                    DeliveryResult(
                        channel=channel.channel_id,
                        status="skipped",
                        detail="Event trigger is disabled.",
                    )
                )
                continue
            if quiet_suppress:
                self._record_dedup(channel.channel_id, event.kind, event.event_id)
                results.append(
                    DeliveryResult(
                        channel=channel.channel_id,
                        status="skipped",
                        detail="Suppressed during quiet hours.",
                    )
                )
                continue
            if self._is_duplicate(channel.channel_id, event.kind, event.event_id) or (
                event.kind != "test" and bool(event.event_id) and key in self._in_flight
            ):
                results.append(
                    DeliveryResult(
                        channel=channel.channel_id,
                        status="skipped",
                        detail="Duplicate event suppressed.",
                    )
                )
                continue
            if event.kind != "test" and event.event_id:
                self._in_flight.add(key)
                in_flight_keys.append(key)
            to_send.append(channel)

        if not to_send:
            return results

        captured_epoch = self._state_epoch
        captured_telegram_token_fp = _token_fingerprint(secrets["telegramBotToken"])

        try:
            async with self._make_client(timeout=15.0) as client:
                outcomes = await asyncio.gather(
                    *(
                        ch.send(
                            event,
                            config,
                            secrets,
                            client=client,
                            preview_mode=preview_mode,
                        )
                        for ch in to_send
                    ),
                    return_exceptions=True,
                )
        finally:
            for key in in_flight_keys:
                self._in_flight.discard(key)

        tg_chat_id = config["channels"]["telegram"].get("chatId")
        for ch, outcome in zip(to_send, outcomes):
            if isinstance(outcome, BaseException):
                code = _classify_httpx_exception(outcome)
                res = DeliveryResult(
                    channel=ch.channel_id,
                    status="error",
                    status_code=None,
                    error_code=code,
                    detail=_safe_detail(code),
                )
            else:
                res = outcome
            self._record_health(res)
            # Only record confirmed successful sends in dedup LRU so transient failures can recover on retry.
            if res.status == "sent":
                self._record_dedup(ch.channel_id, event.kind, event.event_id)
            if (
                ch.channel_id == "telegram"
                and res.status == "sent"
                and res.message_id is not None
                and tg_chat_id
                and self._telegram_state_matches(captured_epoch, captured_telegram_token_fp)
            ):
                self._record_outbound_message(str(tg_chat_id), res.message_id, event)
            results.append(res)
        return results

    async def test_channel(self, channel_id: str) -> DeliveryResult:
        """Send an explicit test alert to one channel (always bypasses quiet hours)."""
        if channel_id not in self.channels:
            raise ValueError(f"Unknown notification channel: {channel_id}")
        event = NotificationEvent(
            kind="test",
            event_id=f"test:{_secrets.token_hex(8)}",
            title="Amplifier",
        )
        results = await self.dispatch(event, only_channel=channel_id)
        if not results:
            return DeliveryResult(
                channel=channel_id,
                status="error",
                error_code="network_error",
                detail="Notification channel is not configured.",
            )
        return results[0]

    async def test_delivery_with_results(
        self, channel: str = "all"
    ) -> tuple[dict[str, Any], list[DeliveryResult]]:
        """Send a fixed test message now, including during quiet hours.

        ``all`` covers channels that are turned on. Naming a channel also tests
        saved credentials that are not yet turned on. Returns both the #3402-compatible
        per-channel report dict and the underlying DeliveryResult list.
        """
        if channel not in ("all", *self.channels):
            raise ValueError("Choose all, ntfy or telegram")
        raw = self._read_raw()
        config = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        quiet = is_quiet_hours_active(config["quietHours"], now=self._current_now())
        rows: dict[str, dict[str, Any]] = {}
        pending: list[str] = []
        for name, adapter in self.channels.items():
            configured = adapter.is_configured(config, secrets)
            enabled = adapter.is_enabled(config)
            if channel not in ("all", name):
                detail = "Not requested."
            elif not configured:
                detail = "Not set up."
            elif channel == "all" and not enabled:
                detail = "Turned off. Test this channel by name to send anyway."
            else:
                detail = ""
                pending.append(name)
            rows[name] = {
                "configured": configured,
                "enabled": enabled,
                "status": "skipped",
                "detail": detail,
            }
        deliveries: list[DeliveryResult] = []
        if pending:
            deliveries = list(
                await asyncio.gather(*(self.test_channel(name) for name in pending))
            )
            for name, res in zip(pending, deliveries):
                rows[name].update(
                    status="sent" if res.status == "sent" else "failed",
                    detail=(
                        "Test notification accepted for delivery."
                        if res.status == "sent"
                        else (res.detail or "Notification delivery failed.")
                    ),
                )
        elif channel in self.channels:
            # Explicit single-channel test when not configured: produce an error DeliveryResult for v2 callers.
            res = await self.test_channel(channel)
            deliveries = [res]
            rows[channel].update(
                status="skipped" if not rows[channel]["configured"] else "failed",
            )
        report = {
            "testedAt": float(self._clock()),
            "quietHoursActive": quiet,
            "channels": rows,
        }
        return report, deliveries

    async def test_delivery(self, channel: str = "all") -> dict[str, Any]:
        """Send a fixed test message now, including during quiet hours."""
        report, _ = await self.test_delivery_with_results(channel=channel)
        return report

    async def send(self, session: dict[str, Any], generation: dict[str, Any]) -> list[DeliveryResult]:
        """Backward-compatible wrapper dispatching a completion event."""
        identity = generation.get("generation_id")
        if not identity:
            return []
        event = NotificationEvent(
            kind="completed",
            event_id=str(identity),
            session_id=session.get("id") if isinstance(session, dict) else None,
            title=(session.get("title") if isinstance(session, dict) else None) or "Amplifier",
            summary=generation.get("text") if isinstance(generation, dict) else None,
        )
        results = await self.dispatch(event)
        attempted = [r for r in results if r.status in {"sent", "error"}]
        errors = [r for r in attempted if r.status == "error"]
        if attempted and len(errors) == len(attempted):
            summary = " ".join(
                f"{'Telegram' if r.channel == 'telegram' else r.channel} delivery failed: {r.detail}"
                for r in errors
            )
            raise DeliveryError(f"Notification delivery failed. {summary}") from None
        return results

    # ------------------------------------------------------------------
    # OpenClaw-style 2-Stroke Telegram Owner Pairing
    # ------------------------------------------------------------------

    async def telegram_pair_start(self) -> dict[str, Any]:
        """Stroke 1: probe getMe, mint 128-bit single-use nonce, return deep link + QR SVG."""
        raw = self._read_raw()
        secrets = self._read_secrets(raw)
        bot_token = secrets["telegramBotToken"]
        if not bot_token:
            self._setup_pairing = None
            raise ValueError("Configure a Telegram bot token in Amplifier settings before pairing.")

        # Clear any prior setup pairing and capture (epoch, nonce, token_fp) BEFORE awaiting Telegram.
        self._setup_pairing = None
        self._state_epoch += 1
        captured_epoch = self._state_epoch
        captured_token_fp = _token_fingerprint(bot_token)
        nonce = "amp_" + _secrets.token_urlsafe(16)

        bot_username = await self._probe_telegram_get_me(bot_token)

        # Re-verify epoch and token fingerprint AFTER the await; discard cleanly if invalidated
        # by cancel, bot token replacement, clean_start, or a newer pairStart.
        current_raw = self._read_raw()
        current_secrets = self._read_secrets(current_raw)
        current_token_fp = _token_fingerprint(current_secrets["telegramBotToken"])
        if self._state_epoch != captured_epoch or current_token_fp != captured_token_fp:
            return {"active": False, "cancelled": True}

        # Re-read and update ONLY the current on-disk config (never persist a pre-await snapshot!).
        normalized = self._normalize_v2(current_raw)
        if normalized["channels"]["telegram"]["botUsername"] != bot_username:
            normalized["channels"]["telegram"]["botUsername"] = bot_username
            self._persist_v2(current_raw, normalized)

        deep_link = f"https://t.me/{bot_username}?start={nonce}"
        qr_svg = _generate_qr_svg(deep_link)
        now = self._clock()
        expires_at = now + SETUP_NONCE_TTL_SECONDS
        self._setup_pairing = {
            "nonce": nonce,
            "epoch": captured_epoch,
            "tokenFingerprint": captured_token_fp,
            "botUsername": bot_username,
            "deepLink": deep_link,
            "qrSvg": qr_svg,
            "createdAt": now,
            "expiresAt": expires_at,
            "updateOffset": self._telegram_update_offset,
        }
        return {
            "active": True,
            "botUsername": bot_username,
            "deepLink": deep_link,
            "qrSvg": qr_svg,
            "expiresAt": expires_at,
        }

    async def telegram_pair_poll(self) -> dict[str, Any]:
        """Stroke 2: single short-poll getUpdates matching strictly /start <nonce> in private chat."""
        state = self._setup_pairing
        if not state:
            return {"paired": False, "active": False, "expired": False}
        if self._clock() >= state["expiresAt"]:
            self._setup_pairing = None
            return {"paired": False, "active": False, "expired": True}

        raw = self._read_raw()
        secrets = self._read_secrets(raw)
        bot_token = secrets["telegramBotToken"]
        if not bot_token:
            self._setup_pairing = None
            raise ValueError("Configure a Telegram bot token in Amplifier settings before pairing.")

        captured_epoch = state.get("epoch", self._state_epoch)
        captured_nonce = state["nonce"]
        captured_token_fp = _token_fingerprint(bot_token)
        if self._state_epoch != captured_epoch or (
            state.get("tokenFingerprint") and state["tokenFingerprint"] != captured_token_fp
        ):
            self._setup_pairing = None
            return {"paired": False, "active": False, "expired": False}

        channel = self.channels["telegram"]
        assert isinstance(channel, TelegramChannel)
        url = f"{channel.api_base}/bot{bot_token}/getUpdates"
        params: dict[str, Any] = {"timeout": 0, "allowed_updates": ["message"]}
        offset = state.get("updateOffset")
        if offset is not None:
            params["offset"] = offset

        try:
            async with self._make_client(timeout=15.0) as client:
                response = await client.post(url, json=params, timeout=15.0, follow_redirects=False)
                data = response.json() if response.status_code == 200 else {}
                if response.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
                    code = _classify_telegram_http(
                        response.status_code,
                        str(data.get("description") or "") if isinstance(data, dict) else "",
                    )
                    raise AppError(_safe_detail(code), 400, code=code)

                # Re-verify epoch, nonce, token fingerprint, and expiry AFTER awaiting Telegram
                # before updating _telegram_update_offset or persisting any settings!
                current_state = self._setup_pairing
                current_raw = self._read_raw()
                current_secrets = self._read_secrets(current_raw)
                current_token_fp = _token_fingerprint(current_secrets["telegramBotToken"])
                if (
                    current_state is None
                    or self._state_epoch != captured_epoch
                    or current_state.get("nonce") != captured_nonce
                    or current_token_fp != captured_token_fp
                ):
                    return {"paired": False, "active": False, "expired": False}
                if self._clock() >= current_state["expiresAt"]:
                    self._setup_pairing = None
                    return {"paired": False, "active": False, "expired": True}

                updates = data.get("result") if isinstance(data.get("result"), list) else []
                expected_text = f"/start {captured_nonce}"
                matched_chat_id: str | None = None
                matched_owner_id: str | None = None
                matched_owner_label: str | None = None
                max_update_id: int | None = None

                for update in updates:
                    if not isinstance(update, dict):
                        continue
                    uid = update.get("update_id")
                    if isinstance(uid, int):
                        max_update_id = uid if max_update_id is None else max(max_update_id, uid)
                    if matched_chat_id is not None:
                        continue
                    msg = update.get("message")
                    if not isinstance(msg, dict):
                        continue
                    chat = msg.get("chat")
                    sender = msg.get("from")
                    text = msg.get("text")
                    if not isinstance(chat, dict) or not isinstance(sender, dict):
                        continue
                    if chat.get("type") != "private":
                        continue
                    if sender.get("is_bot") is True:
                        continue
                    if sender.get("id") is None or chat.get("id") is None:
                        continue
                    if isinstance(text, str) and text == expected_text:
                        matched_chat_id = str(chat["id"])
                        matched_owner_id = str(sender["id"])
                        matched_owner_label = _format_sender_label(sender)

                if max_update_id is not None:
                    next_offset = max_update_id + 1
                    current_state["updateOffset"] = next_offset
                    self._telegram_update_offset = next_offset

                if matched_chat_id is None or matched_owner_id is None:
                    return {
                        "paired": False,
                        "active": True,
                        "expired": False,
                        "botUsername": current_state["botUsername"],
                        "deepLink": current_state["deepLink"],
                        "expiresAt": current_state["expiresAt"],
                    }

                bot_username = current_state["botUsername"]
                # Atomically apply only the pairing fields onto CURRENT on-disk configuration
                # (never persisting a pre-await snapshot!).
                normalized = self._normalize_v2(current_raw)
                tg = normalized["channels"]["telegram"]
                tg["chatId"] = matched_chat_id
                tg["ownerLabel"] = matched_owner_label
                tg["botUsername"] = bot_username
                tg["enabled"] = True
                tg["twoWay"]["allowFrom"] = [matched_owner_id]
                tg["twoWay"]["dmPolicy"] = "allowlist"
                self.validate_delivery(normalized, secrets=current_secrets)
                self._persist_v2(current_raw, normalized)
                self._setup_pairing = None

                # Send friendly confirmation message in Telegram (best-effort).
                await channel.send_raw_text(
                    bot_token=bot_token,
                    chat_id=matched_chat_id,
                    text="Paired with Amplifier! You'll receive alerts here.",
                    client=client,
                )
                return {
                    "paired": True,
                    "chatIdConfigured": True,
                    "ownerLabel": matched_owner_label,
                    "botUsername": bot_username,
                }
        except AppError:
            raise
        except Exception as exc:
            code = _classify_httpx_exception(exc)
            raise AppError(_safe_detail(code), 400, code=code) from None

    def telegram_pair_cancel(self) -> dict[str, Any]:
        """Cancel active setup pairing state."""
        self._state_epoch += 1
        self._setup_pairing = None
        return {"cancelled": True, "active": False}

    # ------------------------------------------------------------------
    # Opt-in Two-Way Telegram Inbound Handling & Pairing Approval
    # ------------------------------------------------------------------

    def is_two_way_configured(self) -> bool:
        """Return True if Telegram two-way polling is enabled and a bot token is present."""
        raw = self._read_raw()
        config = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        tg = config["channels"]["telegram"]
        return bool(tg["enabled"] and tg["twoWay"]["enabled"] and secrets["telegramBotToken"])

    def should_run_two_way_poller(self) -> bool:
        if self._has_active_setup_pairing():
            return False
        return self.is_two_way_configured()

    def _mint_dm_pairing_code(self) -> str:
        for _ in range(32):
            code = "".join(_secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))
            if code not in self._dm_pairings:
                return code
        raise RuntimeError("Could not allocate unique pairing code.")

    async def telegram_approve_pairing(self, code: str, approve: bool) -> dict[str, Any]:
        """Approve (add sender to allowFrom for chat access only) or reject a pending DM pairing code."""
        if not isinstance(code, str) or not code.strip():
            raise ValueError("Pairing code is required.")
        if type(approve) is not bool:
            raise ValueError("approve must be true or false.")
        self._prune_dm_pairings()
        key = code.strip().upper()
        req = self._dm_pairings.pop(key, None)
        if req is None:
            raise ValueError("Pairing code not found or expired.")
        if not approve:
            return {
                "approved": False,
                "rejected": True,
                "senderId": req["senderId"],
                "senderLabel": req["senderLabel"],
            }

        raw = self._read_raw()
        normalized = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        allow_from = list(normalized["channels"]["telegram"]["twoWay"]["allowFrom"])
        if req["senderId"] not in allow_from:
            allow_from.append(req["senderId"])
        normalized["channels"]["telegram"]["twoWay"]["allowFrom"] = allow_from
        self.validate_delivery(normalized, secrets=secrets)
        self._persist_v2(raw, normalized)

        bot_token = secrets["telegramBotToken"]
        if bot_token and req.get("chatId"):
            channel = self.channels["telegram"]
            assert isinstance(channel, TelegramChannel)
            try:
                async with self._make_client(timeout=15.0) as client:
                    await channel.send_raw_text(
                        bot_token=bot_token,
                        chat_id=str(req["chatId"]),
                        text="Approved! You can now reply to Amplifier alerts from this chat.",
                        client=client,
                    )
            except Exception:
                pass
        return {
            "approved": True,
            "senderId": req["senderId"],
            "senderLabel": req["senderLabel"],
            "allowFrom": allow_from,
        }

    async def handle_telegram_update(
        self,
        update: dict[str, Any],
        *,
        service: Any,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Process one inbound Telegram update (fail-closed, hard approval fence!)."""
        if not isinstance(update, dict):
            return {"handled": False, "action": "ignored"}
        msg = update.get("message")
        if not isinstance(msg, dict):
            return {"handled": False, "action": "ignored"}
        chat = msg.get("chat")
        sender = msg.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return {"handled": False, "action": "ignored"}
        # Private DMs only; ignore bots.
        if chat.get("type") != "private":
            return {"handled": False, "action": "ignored_non_private"}
        if sender.get("is_bot") is True:
            return {"handled": False, "action": "ignored_bot"}
        if sender.get("id") is None or chat.get("id") is None:
            return {"handled": False, "action": "ignored"}
        raw_text = msg.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return {"handled": False, "action": "ignored_empty"}
        cleaned_text = raw_text.strip()
        if cleaned_text.startswith("/start amp_"):
            return {"handled": False, "action": "ignored_setup_handshake"}

        raw = self._read_raw()
        config = self._normalize_v2(raw)
        secrets = self._read_secrets(raw)
        tg = config["channels"]["telegram"]
        two_way = tg["twoWay"]
        bot_token = secrets["telegramBotToken"]
        if not tg["enabled"] or not two_way["enabled"] or not bot_token:
            return {"handled": False, "action": "two_way_disabled"}

        sender_id = str(sender["id"])
        chat_id = str(chat["id"])
        allow_from = {str(x) for x in two_way.get("allowFrom", [])}

        channel = self.channels["telegram"]
        assert isinstance(channel, TelegramChannel)

        async def _reply(reply_text: str, *, reply_to: int | str | None = None) -> None:
            if client is not None:
                await channel.send_raw_text(
                    bot_token=bot_token,
                    chat_id=chat_id,
                    text=reply_text,
                    client=client,
                    reply_to_message_id=reply_to,
                )
            else:
                async with self._make_client(timeout=15.0) as owned_client:
                    await channel.send_raw_text(
                        bot_token=bot_token,
                        chat_id=chat_id,
                        text=reply_text,
                        client=owned_client,
                        reply_to_message_id=reply_to,
                    )

        # FAIL-CLOSED: check allowFrom BEFORE touching any session or agent!
        if sender_id not in allow_from:
            if two_way.get("dmPolicy") == "pairing":
                self._prune_dm_pairings()
                if any(req["senderId"] == sender_id for req in self._dm_pairings.values()):
                    return {"handled": False, "action": "pairing_already_pending"}
                if len(self._dm_pairings) >= DM_PAIRING_MAX_PENDING:
                    return {"handled": False, "action": "pairing_cap_reached"}
                code = self._mint_dm_pairing_code()
                now = self._clock()
                self._dm_pairings[code] = {
                    "code": code,
                    "senderId": sender_id,
                    "senderLabel": _format_sender_label(sender),
                    "chatId": chat_id,
                    "createdAt": now,
                    "expiresAt": now + DM_PAIRING_TTL_SECONDS,
                }
                await _reply(
                    f"Amplifier pairing code: {code}\n"
                    f"Approve this code in Amplifier notification settings to allow replies from this chat."
                )
                return {"handled": False, "action": "pairing_issued", "code": code}
            return {"handled": False, "action": "dropped_unauthorized"}

        # Resolve target session: reply_to_message -> defaultSessionId -> last alerted session.
        target_session_id: str | None = None
        reply_to_msg = msg.get("reply_to_message")
        if isinstance(reply_to_msg, dict) and reply_to_msg.get("message_id") is not None:
            mapped = self._outbound_map.get((chat_id, str(reply_to_msg["message_id"])))
            if mapped is not None:
                target_session_id = mapped["sessionId"]
        if not target_session_id:
            target_session_id = two_way.get("defaultSessionId") or self._last_alerted_session_id

        session = None
        if target_session_id:
            try:
                session = service._session(target_session_id, hydrate=False)
            except Exception:
                session = None
        if session is None:
            await _reply(
                "No matching Amplifier chat was found. Open Amplifier to select or start a chat.",
                reply_to=msg.get("message_id"),
            )
            return {"handled": False, "action": "no_session"}

        # HARD APPROVAL FENCE: Inbound Telegram replies NEVER approve/authorize tool/exec approvals!
        pending_approvals = [
            a for a in session.get("approvals", []) if isinstance(a, dict) and a.get("status") == "pending"
        ]
        if pending_approvals:
            await _reply(
                "This chat is waiting on an in-app approval. Open Amplifier to approve or deny it.",
                reply_to=msg.get("message_id"),
            )
            return {
                "handled": False,
                "action": "blocked_pending_approval",
                "sessionId": session["id"],
            }

        # Check for an unanswered pending human question on this session.
        delivered_via = "conversation.send"
        pending_questions = [
            q
            for q in service.questions.store.all(session["id"])
            if isinstance(q, dict) and q.get("status") == "pending"
        ]
        answered_question = False
        if len(pending_questions) == 1:
            question = pending_questions[0]
            q_fields = question.get("fields") or []
            if not q_fields:
                options = question.get("options") or []
                matched_option = next(
                    (
                        opt
                        for opt in options
                        if isinstance(opt, dict)
                        and cleaned_text.lower()
                        in {
                            str(opt.get("id", "")).strip().lower(),
                            str(opt.get("label", "")).strip().lower(),
                        }
                    ),
                    None,
                )
                q_args: dict[str, Any] | None = None
                if matched_option is not None:
                    q_args = {
                        "sessionId": session["id"],
                        "id": question["id"],
                        "expectedRevision": question["revision"],
                        "optionId": matched_option["id"],
                    }
                elif question.get("allowFreeText"):
                    q_args = {
                        "sessionId": session["id"],
                        "id": question["id"],
                        "expectedRevision": question["revision"],
                        "text": cleaned_text,
                    }
                if q_args is not None:
                    try:
                        await service.dispatch(
                            "question.answer",
                            q_args,
                            origin="user",
                            include_state=False,
                        )
                        answered_question = True
                        delivered_via = "question.answer"
                    except Exception:
                        answered_question = False

        if not answered_question:
            await service.dispatch(
                "conversation.send",
                {
                    "sessionId": session["id"],
                    "text": cleaned_text,
                    "via": "text",
                },
                origin="user",
                include_state=False,
            )

        await _reply("Sent to Amplifier.", reply_to=msg.get("message_id"))
        return {
            "handled": True,
            "action": "delivered",
            "via": delivered_via,
            "sessionId": session["id"],
        }

    async def _fetch_telegram_updates(
        self,
        *,
        bot_token: str,
        client: httpx.AsyncClient,
        timeout: int,
    ) -> list[dict[str, Any]]:
        channel = self.channels["telegram"]
        assert isinstance(channel, TelegramChannel)
        url = f"{channel.api_base}/bot{bot_token}/getUpdates"
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        if self._telegram_update_offset is not None:
            payload["offset"] = self._telegram_update_offset

        response = await client.post(url, json=payload, timeout=float(timeout) + 10.0, follow_redirects=False)
        if response.status_code != 200:
            code = _classify_telegram_http(response.status_code)
            raise RuntimeError(code)
        data = response.json()
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise RuntimeError("network_error")
        updates = data.get("result")
        return [u for u in updates if isinstance(u, dict)] if isinstance(updates, list) else []

    async def poll_two_way_once(
        self,
        *,
        service: Any,
        client: httpx.AsyncClient,
        timeout: int = 25,
    ) -> list[dict[str, Any]]:
        """Execute one Telegram getUpdates poll iteration and handle updates.

        When starting fresh (offset is None or backlog not yet synced since opt-in/token
        change), performs a quick timeout=0 cursor-advance pass that advances offset past
        any updates predating the startup/opt-in watermark without injecting stale backlog.
        """
        self._last_poll_state_mismatch = False
        if self._has_active_setup_pairing():
            return []
        raw = self._read_raw()
        secrets = self._read_secrets(raw)
        bot_token = secrets["telegramBotToken"]
        if not bot_token or not self.should_run_two_way_poller():
            return []

        captured_epoch = self._state_epoch
        captured_token_fp = _token_fingerprint(bot_token)

        if not self._backlog_synced:
            watermark = self._two_way_watermark
            if watermark is None:
                watermark = self._clock()
                self._two_way_watermark = watermark
            outcomes: list[dict[str, Any]] = []
            for _ in range(5):
                updates = await self._fetch_telegram_updates(
                    bot_token=bot_token,
                    client=client,
                    timeout=0,
                )
                if not self._telegram_state_matches(captured_epoch, captured_token_fp):
                    self._last_poll_state_mismatch = True
                    return outcomes
                for update in updates:
                    uid = update.get("update_id")
                    if isinstance(uid, int):
                        self._telegram_update_offset = uid + 1
                    msg = update.get("message")
                    msg_date = msg.get("date") if isinstance(msg, dict) else None
                    # Drop/skip stale backlog predating the opt-in/startup watermark.
                    if not isinstance(msg_date, (int, float)) or msg_date < watermark:
                        continue
                    outcomes.append(
                        await self.handle_telegram_update(update, service=service, client=client)
                    )
                    if not self._telegram_state_matches(captured_epoch, captured_token_fp):
                        self._last_poll_state_mismatch = True
                        return outcomes
                if len(updates) < 100:
                    break
            self._backlog_synced = True
            return outcomes

        updates = await self._fetch_telegram_updates(
            bot_token=bot_token,
            client=client,
            timeout=timeout,
        )
        if not self._telegram_state_matches(captured_epoch, captured_token_fp):
            self._last_poll_state_mismatch = True
            return []
        outcomes = []
        watermark = self._two_way_watermark
        for update in updates:
            uid = update.get("update_id")
            if isinstance(uid, int):
                self._telegram_update_offset = uid + 1
            msg = update.get("message")
            msg_date = msg.get("date") if isinstance(msg, dict) else None
            if (
                watermark is not None
                and isinstance(msg_date, (int, float))
                and msg_date < watermark
            ):
                continue
            outcomes.append(
                await self.handle_telegram_update(update, service=service, client=client)
            )
            if not self._telegram_state_matches(captured_epoch, captured_token_fp):
                self._last_poll_state_mismatch = True
                return outcomes
        return outcomes

    async def run_two_way_poller(self, service: Any) -> None:
        """Background long-poll loop owned by AppService."""
        backoff = 2.0
        while not getattr(service, "_close_started", False):
            if not self.should_run_two_way_poller():
                return
            try:
                async with self._make_client(timeout=40.0) as client:
                    while not getattr(service, "_close_started", False) and self.should_run_two_way_poller():
                        self._last_poll_state_mismatch = False
                        await self.poll_two_way_once(service=service, client=client, timeout=25)
                        if self._last_poll_state_mismatch:
                            _LOG.warning(
                                "Amplifier Telegram two-way poll state changed mid-poll; retrying in %.0fs",
                                backoff,
                            )
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 2.0, 60.0)
                            continue
                        backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never log raw exception text (could contain URL/token).
                code = _classify_httpx_exception(exc)
                _LOG.warning("Amplifier Telegram two-way poll paused (%s); retrying in %.0fs", code, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 60.0)


def install_routes(app: Any) -> None:
    """Install browser-only HTTP route for writing notification credentials into keys.env."""
    from aiohttp import web
    from .prompt_suggestions import BROWSER

    service = app["service"]

    def _require_authenticated_human() -> None:
        current = BROWSER.get()
        if not current or not current["valid"]():
            raise AppError(
                "Notification credentials can only be updated from a signed-in browser session.",
                403,
            )

    async def _read_bounded_json(request: web.Request) -> dict[str, Any]:
        if request.content_length is not None and request.content_length > MAX_CREDENTIALS_BODY_BYTES:
            raise AppError("Request payload is too large.", 413)
        data = bytearray()
        async for chunk in request.content.iter_chunked(8192):
            data.extend(chunk)
            if len(data) > MAX_CREDENTIALS_BODY_BYTES:
                raise AppError("Request payload is too large.", 413)
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeError):
            # Never echo fragments of raw request bytes (could contain a secret).
            raise AppError("Invalid notification credentials payload.", 400) from None
        if not isinstance(payload, dict):
            raise AppError("Invalid notification credentials payload.", 400)
        return payload

    async def set_credentials(request: web.Request) -> web.Response:
        _require_authenticated_human()
        if not service.management:
            raise AppError("Notification service is unavailable.", 503)
        payload = await _read_bounded_json(request)
        channel = payload.get("channel")
        notifications: Notifications = service.management.notifications
        if channel == "telegram":
            extra = set(payload) - {"channel", "botToken", "skipProbe"}
            if extra:
                raise AppError("Unexpected fields in Telegram credentials request.", 400)
            if "botToken" not in payload:
                raise AppError("botToken is required.", 400)
            skip_probe = payload.get("skipProbe", False)
            if type(skip_probe) is not bool:
                raise AppError("skipProbe must be true or false.", 400)
            stop_poller = getattr(service, "stop_notification_poller", None)
            reconcile = getattr(service, "reconcile_notification_poller", None)
            try:
                # Stop the running two-way poller BEFORE resetting _telegram_update_offset
                # and clearing _outbound_map so an in-flight poll cannot restore the old bot's
                # offset or misroute replies across bots.
                if callable(stop_poller):
                    await stop_poller()
                result = await notifications.set_telegram_bot_token(
                    payload["botToken"], skip_probe=skip_probe
                )
            finally:
                if callable(reconcile):
                    reconcile()
        elif channel == "ntfy":
            extra = set(payload) - {"channel", "topic", "token"}
            if extra:
                raise AppError("Unexpected fields in ntfy credentials request.", 400)
            if "topic" not in payload and "token" not in payload:
                raise AppError("Provide topic or token to update ntfy credentials.", 400)
            result = await notifications.set_ntfy_credentials(
                topic=payload["topic"] if "topic" in payload else ...,
                token=payload["token"] if "token" in payload else ...,
            )
            reconcile = getattr(service, "reconcile_notification_poller", None)
            if callable(reconcile):
                reconcile()
        else:
            raise AppError("Unsupported notification channel.", 400)

        async with service.lock:
            service.state["notificationSettings"] = result["notificationSettings"]
            service._publish_changes(globals={"notificationSettings"})
        return web.json_response(
            {"accepted": True, **result},
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_post("/api/notifications/credentials", set_credentials)
