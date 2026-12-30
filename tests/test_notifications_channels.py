"""Comprehensive tests for #77 outbound notifications, keys.env credentials,
OpenClaw 2-stroke Telegram pairing, opt-in two-way Telegram replies, and security fences.

All network calls use httpx.MockTransport — ZERO real network requests.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re

import httpx
import pytest

from test_service import Runtime

from amplifier_web.auth import SESSION_COOKIE, new_session
from amplifier_web.errors import AppError
from amplifier_web.host.config import (
    _KEY_FILE_VALUES,
    _read_keys,
    bash_environment,
)
from amplifier_web.management import Management
from amplifier_web.notifications import (
    DEDUP_MAX_ENTRIES,
    DEFAULT_TRIGGERS,
    KEY_NTFY_TOKEN,
    KEY_NTFY_TOPIC,
    KEY_TELEGRAM_BOT_TOKEN,
    PAIRING_CODE_ALPHABET,
    NotificationEvent,
    Notifications,
    format_notification_body,
    is_quiet_hours_active,
)
from amplifier_web.server import create_app
from amplifier_web.service import ACTION_DEFINITIONS, AppService

TELEGRAM_TOKEN = "123456789:AAFakeTelegramBotToken_0123456789abcdef"
NTFY_TOPIC_CANARY = "amp-secret-topic-9a8b7c6d"
NTFY_TOKEN_CANARY = "tk_ntfy_super_secret_token_99887766"


def _assert_no_secret_leak(secrets_list: list[str], *items) -> None:
    for item in items:
        text = item if isinstance(item, str) else json.dumps(item, default=str)
        for secret in secrets_list:
            assert secret not in text, f"Secret leaked into output: {text[:300]}"


async def _make_served_app(aiohttp_client, tmp_path: Path, transport: httpx.AsyncBaseTransport | None = None):
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    app = await create_app(
        tmp_path / "data",
        workspace=ws,
        runtime=Runtime(),
        voice=False,
        background_updates=False,
        preload_providers=False,
        background_work=False,
    )
    if transport is not None:
        app["service"].management.notifications._http_transport = transport
    client = await aiohttp_client(app)
    cookie = new_session(app["session_secret"])
    browser_headers = {"Cookie": f"{SESSION_COOKIE}={cookie}"}
    bearer_headers = {"Authorization": f"Bearer {app['control_token']}"}
    return app, client, browser_headers, bearer_headers


async def _create_session(service: AppService, title: str) -> str:
    res = await service.dispatch("session.create", {"title": title}, origin="ui")
    return res["sessionId"]


# ---------------------------------------------------------------------------
# 1. Delivery Adapters (Telegram & ntfy), Error Mapping & Zero-Token-Leakage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code,expected_error_code",
    [
        (200, None),
        (401, "unauthorized"),
        (400, "chat_not_found"),
        (403, "bot_blocked"),
        (429, "rate_limited"),
    ],
)
async def test_telegram_delivery_status_codes_and_zero_token_leakage(
    tmp_path: Path,
    monkeypatch,
    caplog,
    status_code: int,
    expected_error_code: str | None,
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        if status_code == 200:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 4242}})
        return httpx.Response(
            status_code,
            json={"ok": False, "error_code": status_code, "description": f"raw {TELEGRAM_TOKEN} error"},
        )

    transport = httpx.MockTransport(handler)
    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=transport)
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    n.save({"channels": {"telegram": {"enabled": True, "chatId": "987654321"}}})

    with caplog.at_level(logging.DEBUG):
        results = await n.dispatch(
            NotificationEvent(kind="completed", event_id="gen-1", session_id="s-1", title="Build")
        )

    assert len(results) == 1
    res = results[0]
    if status_code == 200:
        assert res.status == "sent"
        assert res.status_code == 200
        assert res.error_code is None
        assert res.message_id == 4242
    else:
        assert res.status == "error"
        assert res.status_code == status_code
        assert res.error_code == expected_error_code
        assert "Unified" not in res.detail

    # Strict zero-token-leakage across logs, DeliveryResult, public state, notifications.json, bash_environment!
    _assert_no_secret_leak(
        [TELEGRAM_TOKEN],
        caplog.text,
        res.to_dict(),
        n.public(),
        n.path.read_text(encoding="utf-8"),
        bash_environment(),
    )
    assert KEY_TELEGRAM_BOT_TOKEN not in bash_environment()


@pytest.mark.asyncio
async def test_telegram_timeout_and_network_error_never_leak_url_or_token(
    tmp_path: Path, monkeypatch, caplog
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out requesting {request.url}", request=request)

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(timeout_handler))
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    n.save({"channels": {"telegram": {"enabled": True, "chatId": "111222"}}})

    with caplog.at_level(logging.DEBUG):
        res = await n.test_channel("telegram")

    assert res.status == "error"
    assert res.error_code == "timeout"
    assert res.status_code is None
    _assert_no_secret_leak([TELEGRAM_TOKEN, "/bot"], caplog.text, res.to_dict(), n.public())

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed connecting to {request.url}", request=request)

    n._http_transport = httpx.MockTransport(connect_handler)
    with caplog.at_level(logging.DEBUG):
        res2 = await n.test_channel("telegram")

    assert res2.status == "error"
    assert res2.error_code == "network_error"
    _assert_no_secret_leak([TELEGRAM_TOKEN, "/bot"], caplog.text, res2.to_dict(), n.public())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code,expected_error_code",
    [
        (200, None),
        (401, "unauthorized"),
        (403, "unauthorized"),
        (429, "rate_limited"),
        (502, "network_error"),
    ],
)
async def test_ntfy_delivery_status_codes_and_zero_secret_leakage(
    tmp_path: Path,
    monkeypatch,
    caplog,
    status_code: int,
    expected_error_code: str | None,
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status_code, text="ok" if status_code == 200 else "fail")

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY, token=NTFY_TOKEN_CANARY)
    n.save({"channels": {"ntfy": {"enabled": True, "server": "https://ntfy.example.com"}}})

    with caplog.at_level(logging.DEBUG):
        res = await n.test_channel("ntfy")

    assert len(captured) == 1
    assert captured[0].headers.get("authorization") == f"Bearer {NTFY_TOKEN_CANARY}"
    assert json.loads(captured[0].content)["topic"] == NTFY_TOPIC_CANARY
    if status_code == 200:
        assert res.status == "sent"
        assert res.error_code is None
    else:
        assert res.status == "error"
        assert res.error_code == expected_error_code

    _assert_no_secret_leak(
        [NTFY_TOPIC_CANARY, NTFY_TOKEN_CANARY],
        caplog.text,
        res.to_dict(),
        n.public(),
        n.path.read_text(encoding="utf-8"),
        bash_environment(),
    )
    assert KEY_NTFY_TOPIC not in bash_environment()
    assert KEY_NTFY_TOKEN not in bash_environment()


@pytest.mark.asyncio
async def test_concurrent_fanout_isolates_channel_failure_and_tracks_last_delivery(
    tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.telegram.org" in str(request.url):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
        raise httpx.ReadTimeout("ntfy timed out", request=request)

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY, token=NTFY_TOKEN_CANARY)
    n.save({
        "channels": {
            "ntfy": {"enabled": True, "server": "https://ntfy.example.com"},
            "telegram": {"enabled": True, "chatId": "555000"},
        }
    })

    results = await n.dispatch(
        NotificationEvent(kind="completed", event_id="fanout-1", session_id="s-fanout", title="Fanout")
    )
    by_channel = {r.channel: r for r in results}
    assert by_channel["telegram"].status == "sent"
    assert by_channel["ntfy"].status == "error"
    assert by_channel["ntfy"].error_code == "timeout"

    pub = n.public()
    assert pub["channels"]["telegram"]["lastDelivery"]["status"] == "sent"
    assert pub["channels"]["ntfy"]["lastDelivery"]["status"] == "error"
    assert pub["channels"]["ntfy"]["lastDelivery"]["errorCode"] == "timeout"


# ---------------------------------------------------------------------------
# 2. v1 -> v2 Non-Destructive Migration, keys.env Migration, Reset & Clean Start
# ---------------------------------------------------------------------------


def test_v1_to_v2_non_destructive_read_and_keys_env_migration_on_save(tmp_path: Path, monkeypatch):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    app_dir = tmp_path / "app"
    cfg_path = app_dir / "config" / "notifications.json"
    cfg_path.parent.mkdir(parents=True, mode=0o700)
    legacy_v1 = {
        "desktop": False,
        "enabled": True,
        "server": "https://ntfy.legacy.example",
        "topic": NTFY_TOPIC_CANARY,
        "token": NTFY_TOKEN_CANARY,
        "preview": True,
        "completionBadge": True,
        "needsInput": True,
    }
    raw_v1_bytes = json.dumps(legacy_v1).encode("utf-8")
    cfg_path.write_bytes(raw_v1_bytes)
    cfg_path.chmod(0o600)

    n = Notifications(app_dir, shared_home=shared)
    pub = n.public()
    # Read is non-destructive: v1 file bytes unchanged on disk.
    assert cfg_path.read_bytes() == raw_v1_bytes
    assert not (shared / "keys.env").exists()

    # Backward-compat top-level fields + v2 aligned triggers & previewMode synced.
    assert pub["schemaVersion"] == 2
    assert pub["desktop"] is False
    assert pub["needsInput"] is True
    assert pub["completionBadge"] is True
    assert pub["preview"] is True
    assert pub["previewMode"] == "summary"
    assert pub["enabled"] is True
    assert pub["server"] == "https://ntfy.legacy.example"
    assert pub["topicConfigured"] is True
    assert pub["tokenConfigured"] is True
    assert pub["channels"]["ntfy"]["triggers"] == DEFAULT_TRIGGERS
    assert pub["channels"]["telegram"]["triggers"] == DEFAULT_TRIGGERS
    _assert_no_secret_leak([NTFY_TOPIC_CANARY, NTFY_TOKEN_CANARY], pub)

    # Save migrates inline topic/token into private keys.env and strips plaintext from json!
    n.save({"desktop": True})
    saved_json_text = cfg_path.read_text(encoding="utf-8")
    _assert_no_secret_leak([NTFY_TOPIC_CANARY, NTFY_TOKEN_CANARY], saved_json_text)
    keys_path = shared / "keys.env"
    assert keys_path.exists()
    if os.name != "nt":
        assert keys_path.stat().st_mode & 0o777 == 0o600
    keys = _read_keys(keys_path)
    assert keys[KEY_NTFY_TOPIC] == NTFY_TOPIC_CANARY
    assert keys[KEY_NTFY_TOKEN] == NTFY_TOKEN_CANARY
    assert KEY_NTFY_TOPIC not in bash_environment()
    assert KEY_NTFY_TOKEN not in bash_environment()


@pytest.mark.asyncio
async def test_reset_presentation_keeps_keys_while_clean_start_clears_notify_keys_only(
    tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    shared.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    keys_path = shared / "keys.env"
    keys_path.write_text("UNRELATED_APP_KEY=keep-me\n", encoding="utf-8")
    keys_path.chmod(0o600)

    n = Notifications(tmp_path / "app", shared_home=shared)
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY, token=NTFY_TOKEN_CANARY)
    n.save({
        "desktop": False,
        "previewMode": "summary",
        "completionBadge": True,
        "needsInput": True,
        "channels": {
            "ntfy": {"enabled": True, "server": "https://ntfy.example.com"},
            "telegram": {"enabled": True, "chatId": "12345"},
        },
    })

    # reset_presentation resets presentation flags only and keeps delivery + keys.env!
    snap = n.reset_snapshot()
    pub_after_reset = n.reset_presentation(snap)
    assert pub_after_reset["desktop"] is True
    assert pub_after_reset["preview"] is False
    assert pub_after_reset["previewMode"] == "minimal"
    assert pub_after_reset["completionBadge"] is False
    assert pub_after_reset["needsInput"] is False
    assert pub_after_reset["channels"]["ntfy"]["enabled"] is True
    assert pub_after_reset["channels"]["telegram"]["enabled"] is True
    assert _read_keys(keys_path)[KEY_TELEGRAM_BOT_TOKEN] == TELEGRAM_TOKEN
    assert _read_keys(keys_path)[KEY_NTFY_TOPIC] == NTFY_TOPIC_CANARY
    assert _read_keys(keys_path)[KEY_NTFY_TOKEN] == NTFY_TOKEN_CANARY

    # clean_start clears notifications.json AND removes all 3 AMPLIFIER_NOTIFY_* keys (preserving UNRELATED_APP_KEY).
    snap2 = n.reset_snapshot()
    pub_after_clean = n.clean_start(snap2)
    assert pub_after_clean["channels"]["ntfy"]["enabled"] is False
    assert pub_after_clean["channels"]["telegram"]["enabled"] is False
    assert pub_after_clean["topicConfigured"] is False
    assert pub_after_clean["tokenConfigured"] is False
    assert pub_after_clean["channels"]["telegram"]["botTokenConfigured"] is False
    remaining_keys = _read_keys(keys_path)
    assert remaining_keys == {"UNRELATED_APP_KEY": "keep-me"}
    for env_name in (KEY_TELEGRAM_BOT_TOKEN, KEY_NTFY_TOPIC, KEY_NTFY_TOKEN):
        assert env_name not in _KEY_FILE_VALUES


# ---------------------------------------------------------------------------
# 3. Quiet Hours, Preview Redaction & Bounded LRU Deduplication
# ---------------------------------------------------------------------------


def test_quiet_hours_same_day_overnight_and_iana_timezone():
    # Same-day window: 09:00..17:00 UTC
    same_day = {"enabled": True, "start": "09:00", "end": "17:00", "timezone": "UTC", "allowUrgent": True}
    assert is_quiet_hours_active(same_day, now=datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)) is True
    assert is_quiet_hours_active(same_day, now=datetime(2026, 6, 15, 17, 0, tzinfo=timezone.utc)) is False
    assert is_quiet_hours_active(same_day, now=datetime(2026, 6, 15, 8, 59, tzinfo=timezone.utc)) is False

    # Overnight wrap: 22:00..07:00 America/Los_Angeles (UTC-7 in summer PDT)
    overnight = {
        "enabled": True,
        "start": "22:00",
        "end": "07:00",
        "timezone": "America/Los_Angeles",
        "allowUrgent": True,
    }
    # 06:30 UTC on June 15 = 23:30 PDT on June 14 -> INSIDE quiet hours
    assert is_quiet_hours_active(overnight, now=datetime(2026, 6, 15, 6, 30, tzinfo=timezone.utc)) is True
    # 13:30 UTC on June 15 = 06:30 PDT on June 15 -> INSIDE quiet hours
    assert is_quiet_hours_active(overnight, now=datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc)) is True
    # 15:00 UTC on June 15 = 08:00 PDT on June 15 -> OUTSIDE quiet hours
    assert is_quiet_hours_active(overnight, now=datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc)) is False


@pytest.mark.asyncio
async def test_quiet_hours_allow_urgent_and_test_bypass(tmp_path: Path, monkeypatch):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    sent_bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content)["message"])
        return httpx.Response(200, text="ok")

    fixed_now = datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)  # Inside 22:00..07:00 UTC
    n = Notifications(
        tmp_path / "app",
        shared_home=shared,
        http_transport=httpx.MockTransport(handler),
        now_fn=lambda: fixed_now,
    )
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY)
    n.save({
        "quietHours": {
            "enabled": True,
            "start": "22:00",
            "end": "07:00",
            "timezone": "UTC",
            "allowUrgent": True,
        },
        "channels": {"ntfy": {"enabled": True}},
    })
    assert n.public()["quietHours"]["activeNow"] is True

    # Completed is suppressed during quiet hours.
    r_comp = await n.dispatch(NotificationEvent(kind="completed", event_id="q-1", summary="Done!"))
    assert r_comp[0].status == "skipped"
    assert sent_bodies == []

    # Urgent (needs_input & failed) allowed when allowUrgent=True.
    r_need = await n.dispatch(NotificationEvent(kind="needs_input", event_id="q-2", urgent=True))
    r_fail = await n.dispatch(NotificationEvent(kind="failed", event_id="q-3", urgent=True))
    assert r_need[0].status == "sent"
    assert r_fail[0].status == "sent"
    assert len(sent_bodies) == 2

    # When allowUrgent=False, urgent is suppressed too — EXCEPT test ALWAYS bypasses quiet hours!
    n.save({"quietHours": {"allowUrgent": False}})
    r_need2 = await n.dispatch(NotificationEvent(kind="needs_input", event_id="q-4", urgent=True))
    assert r_need2[0].status == "skipped"
    r_test = await n.test_channel("ntfy")
    assert r_test.status == "sent"
    assert len(sent_bodies) == 3


def test_preview_redaction_minimal_vs_summary_and_strict_redaction_on_needs_input_and_failed():
    sensitive = "SECRET_PROMPT_CONTENT " + ("x" * 250)

    _, body_min = format_notification_body(
        NotificationEvent(kind="completed", event_id="p1", summary=sensitive),
        preview_mode="minimal",
    )
    assert body_min == "Your Amplifier response is ready."
    assert "SECRET_PROMPT_CONTENT" not in body_min

    _, body_sum = format_notification_body(
        NotificationEvent(kind="completed", event_id="p2", summary=sensitive),
        preview_mode="summary",
    )
    assert body_sum.startswith("SECRET_PROMPT_CONTENT")
    assert len(body_sum) <= 180
    assert body_sum.endswith("…")

    # needs_input and failed MUST STAY REDACTED even in summary mode!
    _, body_need = format_notification_body(
        NotificationEvent(kind="needs_input", event_id="p3", summary=sensitive),
        preview_mode="summary",
    )
    assert "SECRET_PROMPT_CONTENT" not in body_need
    assert "Amplifier" in body_need

    _, body_fail = format_notification_body(
        NotificationEvent(kind="failed", event_id="p4", summary=sensitive),
        preview_mode="summary",
    )
    assert "SECRET_PROMPT_CONTENT" not in body_fail
    assert "Amplifier" in body_fail


@pytest.mark.asyncio
async def test_bounded_lru_dedup_suppresses_duplicates_and_evicts_at_cap(tmp_path: Path, monkeypatch):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="ok")

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY)
    n.save({"channels": {"ntfy": {"enabled": True}}})

    e1 = NotificationEvent(kind="completed", event_id="dup-1")
    r1 = await n.dispatch(e1)
    r2 = await n.dispatch(e1)
    assert r1[0].status == "sent"
    assert r2[0].status == "skipped"
    assert calls == 1

    # Fill past DEDUP_MAX_ENTRIES and verify LRU stays bounded and oldest is evicted.
    for i in range(DEDUP_MAX_ENTRIES + 5):
        n._dedup_check_and_record("ntfy", "completed", f"evict-{i}")
    assert len(n._dedup) == DEDUP_MAX_ENTRIES
    assert ("ntfy", "completed", "dup-1") not in n._dedup
    assert ("ntfy", "completed", f"evict-{DEDUP_MAX_ENTRIES + 4}") in n._dedup


# ---------------------------------------------------------------------------
# 4. OpenClaw-Style 2-Stroke Telegram Owner Pairing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telegram_two_stroke_owner_pairing_security_and_success(tmp_path: Path, monkeypatch):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    updates_queue: list[dict] = []
    sent_messages: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 999, "is_bot": True, "username": "amp_test_bot"}})
        if url.endswith("/getUpdates"):
            batch = list(updates_queue)
            updates_queue.clear()
            return httpx.Response(200, json={"ok": True, "result": batch})
        if url.endswith("/sendMessage"):
            sent_messages.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 500}})
        return httpx.Response(404)

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)

    # Stroke 1: pairStart
    started = await n.telegram_pair_start()
    assert started["active"] is True
    assert started["botUsername"] == "amp_test_bot"
    m = re.fullmatch(r"https://t\.me/amp_test_bot\?start=(amp_[A-Za-z0-9_-]{22})", started["deepLink"])
    assert m is not None
    nonce = m.group(1)
    assert started["qrSvg"].startswith("<svg ")
    assert "</svg>" in started["qrSvg"]

    # Reject wrong nonce, group chat, and bot sender!
    updates_queue.extend([
        {
            "update_id": 100,
            "message": {
                "message_id": 1,
                "chat": {"id": 10, "type": "private"},
                "from": {"id": 10, "is_bot": False, "username": "wrong_nonce_user"},
                "text": "/start amp_wrong_nonce_value_000",
            },
        },
        {
            "update_id": 101,
            "message": {
                "message_id": 2,
                "chat": {"id": -200, "type": "group"},
                "from": {"id": 20, "is_bot": False, "username": "group_user"},
                "text": f"/start {nonce}",
            },
        },
        {
            "update_id": 102,
            "message": {
                "message_id": 3,
                "chat": {"id": 30, "type": "private"},
                "from": {"id": 30, "is_bot": True, "username": "evil_bot"},
                "text": f"/start {nonce}",
            },
        },
    ])
    polled_none = await n.telegram_pair_poll()
    assert polled_none["paired"] is False
    assert polled_none["active"] is True
    assert n.public()["channels"]["telegram"]["paired"] is False

    # Valid private /start <nonce> from human succeeds!
    updates_queue.append({
        "update_id": 103,
        "message": {
            "message_id": 4,
            "chat": {"id": 777001, "type": "private"},
            "from": {"id": 777001, "is_bot": False, "username": "alice_owner"},
            "text": f"/start {nonce}",
        },
    })
    polled_ok = await n.telegram_pair_poll()
    assert polled_ok == {
        "paired": True,
        "chatId": "777001",
        "ownerLabel": "@alice_owner",
        "botUsername": "amp_test_bot",
    }
    pub = n.public()["channels"]["telegram"]
    assert pub["enabled"] is True
    assert pub["paired"] is True
    assert pub["chatId"] == "777001"
    assert pub["ownerLabel"] == "@alice_owner"
    assert pub["twoWay"]["allowFrom"] == ["777001"]
    assert pub["twoWay"]["dmPolicy"] == "allowlist"
    assert pub["pairing"] is None
    assert len(sent_messages) == 1
    assert "Amplifier" in sent_messages[0]["text"]
    assert "Unified" not in sent_messages[0]["text"]

    # pairCancel clears active pairing state.
    await n.telegram_pair_start()
    assert n.public()["channels"]["telegram"]["pairing"] is not None
    cancelled = n.telegram_pair_cancel()
    assert cancelled == {"cancelled": True, "active": False}
    assert n.public()["channels"]["telegram"]["pairing"] is None


# ---------------------------------------------------------------------------
# 5. Opt-In Two-Way Telegram Replies: Routing, Fail-Closed Pairing & Approval Fence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_way_reply_to_message_routing_and_hard_approval_fence(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    sent_messages: list[dict] = []
    next_msg_id = [900]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/sendMessage"):
            body = json.loads(request.content)
            sent_messages.append(body)
            next_msg_id[0] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": next_msg_id[0]}})
        return httpx.Response(200, json={"ok": True, "result": []})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications

    # Configure Telegram with two-way OPTED IN.
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    n.save({
        "channels": {
            "telegram": {
                "enabled": True,
                "chatId": "5001",
                "twoWay": {
                    "enabled": True,
                    "dmPolicy": "allowlist",
                    "allowFrom": ["5001"],
                },
            }
        }
    })
    assert n.should_run_two_way_poller() is True

    # Create two sessions and emit outbound alerts to both.
    sid_alpha = await _create_session(service, "Alpha Chat")
    sid_beta = await _create_session(service, "Beta Chat")

    res_a = await n.dispatch(NotificationEvent(kind="completed", event_id="ev-a", session_id=sid_alpha, title="Alpha"))
    msg_id_alpha = res_a[0].message_id
    res_b = await n.dispatch(NotificationEvent(kind="completed", event_id="ev-b", session_id=sid_beta, title="Beta"))
    msg_id_beta = res_b[0].message_id
    assert msg_id_alpha != msg_id_beta

    # Reply specifically to Alpha's message_id -> routes to Alpha (not Beta!).
    sent_messages.clear()
    outcome = await n.handle_telegram_update(
        {
            "update_id": 1,
            "message": {
                "message_id": 1001,
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "Please run the summary for Alpha",
                "reply_to_message": {"message_id": msg_id_alpha},
            },
        },
        service=service,
    )
    assert outcome["handled"] is True
    assert outcome["sessionId"] == sid_alpha
    alpha_texts = [m.get("text") for m in service._session(sid_alpha)["messages"] if m.get("role") == "user"]
    beta_texts = [m.get("text") for m in service._session(sid_beta)["messages"] if m.get("role") == "user"]
    assert "Please run the summary for Alpha" in alpha_texts
    assert beta_texts == []
    assert any("Amplifier" in m["text"] for m in sent_messages)

    # HARD APPROVAL FENCE: Add a pending tool approval to Beta -> reply MUST NOT approve it!
    beta_session = service._session(sid_beta)
    beta_session["approvals"].append({
        "id": "appr-exec-1",
        "tool": "bash",
        "prompt": "Allow bash rm -rf?",
        "status": "pending",
    })
    sent_messages.clear()
    blocked = await n.handle_telegram_update(
        {
            "update_id": 2,
            "message": {
                "message_id": 1002,
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "approve yes allow",
                "reply_to_message": {"message_id": msg_id_beta},
            },
        },
        service=service,
    )
    assert blocked["handled"] is False
    assert blocked["action"] == "blocked_pending_approval"
    assert blocked["sessionId"] == sid_beta
    # Pending approval MUST remain untouched!
    assert beta_session["approvals"][0]["status"] == "pending"
    assert service._session(sid_beta)["messages"] == []
    assert len(sent_messages) == 1
    assert sent_messages[0]["text"] == (
        "This chat is waiting on an in-app approval. Open Amplifier to approve or deny it."
    )


@pytest.mark.asyncio
async def test_two_way_unknown_sender_fail_closed_pairing_code_cap_and_approve(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    sent_messages: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/sendMessage"):
            sent_messages.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 200}})
        return httpx.Response(200, json={"ok": True, "result": []})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    sid = await _create_session(service, "Main Chat")

    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    n.save({
        "channels": {
            "telegram": {
                "enabled": True,
                "chatId": "5001",
                "twoWay": {
                    "enabled": True,
                    "dmPolicy": "allowlist",
                    "allowFrom": ["5001"],
                    "defaultSessionId": sid,
                },
            }
        }
    })

    # Unknown sender under dmPolicy=allowlist -> dropped silently, ZERO session touch!
    r_drop = await n.handle_telegram_update(
        {
            "update_id": 10,
            "message": {
                "message_id": 10,
                "chat": {"id": 9001, "type": "private"},
                "from": {"id": 9001, "is_bot": False, "username": "stranger1"},
                "text": "hello from stranger",
            },
        },
        service=service,
    )
    assert r_drop == {"handled": False, "action": "dropped_unauthorized"}
    assert sent_messages == []
    assert service._session(sid)["messages"] == []

    # Switch to dmPolicy=pairing -> 8-char unambiguous code, repeat DM silent, 3-pending cap!
    n.save({"channels": {"telegram": {"twoWay": {"dmPolicy": "pairing"}}}})
    codes: list[str] = []
    for idx, uid in enumerate((9001, 9002, 9003), start=1):
        res = await n.handle_telegram_update(
            {
                "update_id": 20 + idx,
                "message": {
                    "message_id": 20 + idx,
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid, "is_bot": False, "username": f"guest{idx}"},
                    "text": "hi",
                },
            },
            service=service,
        )
        assert res["action"] == "pairing_issued"
        code = res["code"]
        assert len(code) == 8
        assert all(ch in PAIRING_CODE_ALPHABET for ch in code)
        codes.append(code)
    assert len(sent_messages) == 3

    # Repeat DM from already-pending sender 9001 -> NO reply!
    r_repeat = await n.handle_telegram_update(
        {
            "update_id": 30,
            "message": {
                "message_id": 30,
                "chat": {"id": 9001, "type": "private"},
                "from": {"id": 9001, "is_bot": False, "username": "guest1"},
                "text": "hello again",
            },
        },
        service=service,
    )
    assert r_repeat["action"] == "pairing_already_pending"
    assert len(sent_messages) == 3

    # 4th distinct sender exceeds 3-pending cap -> NO reply!
    r_cap = await n.handle_telegram_update(
        {
            "update_id": 31,
            "message": {
                "message_id": 31,
                "chat": {"id": 9004, "type": "private"},
                "from": {"id": 9004, "is_bot": False, "username": "guest4"},
                "text": "let me in",
            },
        },
        service=service,
    )
    assert r_cap["action"] == "pairing_cap_reached"
    assert len(sent_messages) == 3

    # Approve guest1 via app_control action -> added to allowFrom; reject guest2!
    approved = await service.dispatch(
        "notifications.telegram.approvePairing",
        {"code": codes[0], "approve": True},
        origin="ui",
    )
    assert approved["result"]["approved"] is True
    assert "9001" in approved["result"]["allowFrom"]

    rejected = await service.dispatch(
        "notifications.telegram.approvePairing",
        {"code": codes[1], "approve": False},
        origin="ui",
    )
    assert rejected["result"]["approved"] is False
    assert rejected["result"]["rejected"] is True
    assert "9002" not in n.public()["channels"]["telegram"]["twoWay"]["allowFrom"]

    # Now 9001 can send a message to the default session!
    r_now_ok = await n.handle_telegram_update(
        {
            "update_id": 40,
            "message": {
                "message_id": 40,
                "chat": {"id": 9001, "type": "private"},
                "from": {"id": 9001, "is_bot": False, "username": "guest1"},
                "text": "Now I am paired!",
            },
        },
        service=service,
    )
    assert r_now_ok["handled"] is True
    assert any(m.get("text") == "Now I am paired!" for m in service._session(sid)["messages"])


@pytest.mark.asyncio
async def test_two_way_reply_answers_pending_human_question(aiohttp_client, tmp_path: Path, monkeypatch):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 300}})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    sid = await _create_session(service, "Question Chat")

    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    n.save({
        "channels": {
            "telegram": {
                "enabled": True,
                "chatId": "5001",
                "twoWay": {
                    "enabled": True,
                    "dmPolicy": "allowlist",
                    "allowFrom": ["5001"],
                    "defaultSessionId": sid,
                },
            }
        }
    })

    q_res = await service.dispatch(
        "question.create",
        {
            "sessionId": sid,
            "prompt": "Which region should I deploy to?",
            "allowFreeText": True,
            "required": True,
            "dependency": "Deployment region",
        },
        origin="ui",
    )
    q_id = q_res["result"]["id"]

    outcome = await n.handle_telegram_update(
        {
            "update_id": 50,
            "message": {
                "message_id": 50,
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "us-west-2",
            },
        },
        service=service,
    )
    assert outcome["handled"] is True
    assert outcome["via"] == "question.answer"
    saved_q = service.questions.store.get(sid, q_id)
    assert saved_q["status"] == "answered"
    assert saved_q["answer"]["text"] == "us-west-2"


# ---------------------------------------------------------------------------
# 6. Trigger Wiring, Security Fences & Browser-Only Credentials Endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_wiring_completed_needs_input_failed_and_subagent_replay_exclusions(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content))
        return httpx.Response(200, text="ok")

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY)
    n.save({"channels": {"ntfy": {"enabled": True}}})

    sid = await _create_session(service, "Work Chat")

    # 1. Completed (root generation)
    await service.on_runtime_event(
        "runtime.generation",
        {"sessionId": sid, "rootSessionId": sid, "event": "generation.finished", "generation_id": "g-ok", "text": "All done"},
    )
    # 2. Failed (root generation)
    await service.on_runtime_event(
        "runtime.generation",
        {"sessionId": sid, "rootSessionId": sid, "event": "generation.failed", "generation_id": "g-err", "error_type": "RuntimeError"},
    )
    # 3. Needs input (approval requiring human action)
    await service.on_runtime_event(
        "approval.requested",
        {"sessionId": sid, "id": "appr-1", "prompt": "Run tool?"},
    )
    # 4. Needs input (required question)
    await service.dispatch(
        "question.create",
        {
            "sessionId": sid,
            "prompt": "Pick one",
            "allowFreeText": True,
            "required": True,
            "dependency": "Pick",
        },
        origin="ui",
    )
    # 5. Sub-agent generation.finished MUST be excluded!
    await service.on_runtime_event(
        "runtime.generation",
        {"sessionId": "sub-child-1", "rootSessionId": sid, "event": "generation.finished", "generation_id": "g-sub"},
    )
    # 6. Historical replay MUST be excluded!
    await service.on_runtime_event(
        "runtime.generation",
        {"sessionId": sid, "rootSessionId": sid, "event": "generation.finished", "generation_id": "g-replay", "replay": True},
    )

    await asyncio.gather(*list(service.tasks), return_exceptions=True)
    # Exactly 4 notifications: completed, failed, approval, required question.
    assert len(sent_payloads) == 4
    messages = [p["message"] for p in sent_payloads]
    assert "Your Amplifier response is ready." in messages
    assert "An Amplifier task failed and needs attention." in messages
    assert messages.count("Amplifier needs your input.") == 2


@pytest.mark.asyncio
async def test_security_fences_agent_403_and_browser_only_credentials_endpoint(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 12, "is_bot": True, "username": "verified_bot"}})
        return httpx.Response(200, json={"ok": True, "result": {}})

    app, client, browser_headers, bearer_headers = await _make_served_app(
        aiohttp_client, tmp_path, httpx.MockTransport(handler)
    )
    service: AppService = app["service"]

    # Confirm credentials route is NEVER in app_control ACTION_DEFINITIONS.
    assert "notifications.credentials" not in ACTION_DEFINITIONS
    assert {
        "notifications.status",
        "notifications.configure",
        "notifications.test",
        "notifications.telegram.pairStart",
        "notifications.telegram.pairPoll",
        "notifications.telegram.pairCancel",
        "notifications.telegram.approvePairing",
    } <= set(ACTION_DEFINITIONS)

    # Agent attempting to set botToken / token / topic via notifications.configure or notifications.save -> 403!
    for action_name, bad_args in (
        ("notifications.configure", {"botToken": TELEGRAM_TOKEN}),
        ("notifications.configure", {"patch": {"topic": NTFY_TOPIC_CANARY}}),
        ("notifications.configure", {"patch": {"channels": {"ntfy": {"token": NTFY_TOKEN_CANARY}}}}),
        ("notifications.save", {"patch": {"token": NTFY_TOKEN_CANARY}}),
        ("notifications.save", {"patch": {"topic": NTFY_TOPIC_CANARY}}),
    ):
        with pytest.raises(AppError) as exc_info:
            await service.dispatch(action_name, bad_args, origin="agent")
        assert exc_info.value.status == 403

    # Agent updating non-secret preferences succeeds!
    ok = await service.dispatch(
        "notifications.configure",
        {"patch": {"previewMode": "summary"}},
        origin="agent",
    )
    assert ok["accepted"] is True
    assert ok["result"]["previewMode"] == "summary"

    # Unauthenticated POST /api/notifications/credentials -> 403 (or 401/403 refused, never 200)!
    unauth = await client.post(
        "/api/notifications/credentials",
        json={"channel": "telegram", "botToken": TELEGRAM_TOKEN},
    )
    assert unauth.status in {401, 403}

    # Bearer-only (non-browser) POST /api/notifications/credentials -> 403!
    bearer_resp = await client.post(
        "/api/notifications/credentials",
        json={"channel": "telegram", "botToken": TELEGRAM_TOKEN},
        headers=bearer_headers,
    )
    assert bearer_resp.status == 403

    # Invalid Telegram bot token format -> 400!
    bad_fmt = await client.post(
        "/api/notifications/credentials",
        json={"channel": "telegram", "botToken": "not-a-valid-token"},
        headers=browser_headers,
    )
    assert bad_fmt.status == 400
    assert bad_fmt.headers.get("Cache-Control") == "no-store"

    # Valid authenticated browser request probes getMe, writes keys.env, returns Cache-Control: no-store, never leaks token!
    good_tg = await client.post(
        "/api/notifications/credentials",
        json={"channel": "telegram", "botToken": TELEGRAM_TOKEN},
        headers=browser_headers,
    )
    assert good_tg.status == 200
    assert good_tg.headers.get("Cache-Control") == "no-store"
    tg_body = await good_tg.json()
    assert tg_body["accepted"] is True
    assert tg_body["botUsername"] == "verified_bot"
    assert tg_body["notificationSettings"]["channels"]["telegram"]["botTokenConfigured"] is True
    _assert_no_secret_leak([TELEGRAM_TOKEN], tg_body, service.state["notificationSettings"])
    assert _read_keys(shared / "keys.env")[KEY_TELEGRAM_BOT_TOKEN] == TELEGRAM_TOKEN
    assert KEY_TELEGRAM_BOT_TOKEN not in bash_environment()

    # Valid authenticated browser ntfy credentials write to keys.env & strip legacy JSON fields!
    good_ntfy = await client.post(
        "/api/notifications/credentials",
        json={"channel": "ntfy", "topic": NTFY_TOPIC_CANARY, "token": NTFY_TOKEN_CANARY},
        headers=browser_headers,
    )
    assert good_ntfy.status == 200
    assert good_ntfy.headers.get("Cache-Control") == "no-store"
    ntfy_body = await good_ntfy.json()
    assert ntfy_body["notificationSettings"]["topicConfigured"] is True
    assert ntfy_body["notificationSettings"]["tokenConfigured"] is True
    _assert_no_secret_leak(
        [NTFY_TOPIC_CANARY, NTFY_TOKEN_CANARY],
        ntfy_body,
        service.state["notificationSettings"],
        service.management.notifications.path.read_text(encoding="utf-8"),
    )

    # Clear Telegram token via null -> removed from keys.env!
    clear_tg = await client.post(
        "/api/notifications/credentials",
        json={"channel": "telegram", "botToken": None},
        headers=browser_headers,
    )
    assert clear_tg.status == 200
    assert KEY_TELEGRAM_BOT_TOKEN not in _read_keys(shared / "keys.env")
    assert service.state["notificationSettings"]["channels"]["telegram"]["botTokenConfigured"] is False


@pytest.mark.asyncio
async def test_two_way_poller_starts_only_when_opted_in_and_stops_cleanly(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    poll_started = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        poll_started.set()
        await asyncio.sleep(5)
        return httpx.Response(200, json={"ok": True, "result": []})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(slow_handler))
    service: AppService = app["service"]
    n = service.management.notifications

    # Telegram enabled, twoWay disabled (default) -> poller MUST NOT run!
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    await service.dispatch(
        "notifications.configure",
        {"patch": {"channels": {"telegram": {"enabled": True, "chatId": "5001"}}}},
        origin="ui",
    )
    assert service._telegram_poller_task is None

    # Opt-in twoWay -> poller starts cleanly!
    await service.dispatch(
        "notifications.configure",
        {"patch": {"channels": {"telegram": {"twoWay": {"enabled": True}}}}},
        origin="ui",
    )
    assert service._telegram_poller_task is not None
    await asyncio.wait_for(poll_started.wait(), timeout=2.0)

    # Disabling twoWay stops the poller cleanly!
    await service.dispatch(
        "notifications.configure",
        {"patch": {"channels": {"telegram": {"twoWay": {"enabled": False}}}}},
        origin="ui",
    )
    assert service._telegram_poller_task is None


@pytest.mark.asyncio
async def test_app_control_actions_end_to_end_and_notification_error_hygiene(
    aiohttp_client, tmp_path: Path, monkeypatch, caplog
):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    mode = ["ok"]
    updates_queue: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 5, "is_bot": True, "username": "e2e_amp_bot"}})
        if url.endswith("/getUpdates"):
            batch = list(updates_queue)
            updates_queue.clear()
            return httpx.Response(200, json={"ok": True, "result": batch})
        if url.endswith("/sendMessage"):
            if mode[0] == "fail_401":
                return httpx.Response(401, json={"ok": False, "description": f"Unauthorized {TELEGRAM_TOKEN}"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 707}})
        return httpx.Response(404)

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)

    # notifications.status
    st = await service.dispatch("notifications.status", {}, origin="ui")
    assert st["accepted"] is True
    assert st["result"]["schemaVersion"] == 2
    assert st["result"]["channels"]["telegram"]["botTokenConfigured"] is True

    # 2-stroke pairing via app_control actions
    p_start = await service.dispatch("notifications.telegram.pairStart", {}, origin="ui")
    nonce = p_start["result"]["deepLink"].split("?start=")[1]
    updates_queue.append({
        "update_id": 500,
        "message": {
            "message_id": 10,
            "chat": {"id": 888001, "type": "private"},
            "from": {"id": 888001, "is_bot": False, "first_name": "Ada"},
            "text": f"/start {nonce}",
        },
    })
    p_poll = await service.dispatch("notifications.telegram.pairPoll", {}, origin="ui")
    assert p_poll["result"] == {
        "paired": True,
        "chatId": "888001",
        "ownerLabel": "Ada",
        "botUsername": "e2e_amp_bot",
    }

    # notifications.test failure sets sanitized state['notificationError'] with ZERO token leak
    mode[0] = "fail_401"
    with caplog.at_level(logging.DEBUG):
        t_fail = await service.dispatch("notifications.test", {"channel": "telegram"}, origin="ui")
    assert t_fail["result"]["status"] == "error"
    assert t_fail["result"]["errorCode"] == "unauthorized"
    assert service.state["notificationError"]
    assert "Unified" not in service.state["notificationError"]
    _assert_no_secret_leak(
        [TELEGRAM_TOKEN],
        caplog.text,
        t_fail,
        service.state["notificationError"],
        service.state["notificationSettings"],
    )

    # Subsequent successful notifications.test clears state['notificationError'] (CX6!)
    mode[0] = "ok"
    t_ok = await service.dispatch("notifications.test", {"channel": "telegram"}, origin="ui")
    assert t_ok["result"]["status"] == "sent"
    assert service.state.get("notificationError") is None

    # pairCancel action
    await service.dispatch("notifications.telegram.pairStart", {}, origin="ui")
    p_cancel = await service.dispatch("notifications.telegram.pairCancel", {}, origin="ui")
    assert p_cancel["result"] == {"cancelled": True, "active": False}

