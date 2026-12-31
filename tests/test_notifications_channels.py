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
        "chatIdConfigured": True,
        "ownerLabel": "@alice_owner",
        "botUsername": "amp_test_bot",
    }
    assert "chatId" not in polled_ok
    pub = n.public()["channels"]["telegram"]
    assert pub["enabled"] is True
    assert pub["paired"] is True
    assert pub["chatIdConfigured"] is True
    assert "chatId" not in pub
    assert n.read()["channels"]["telegram"]["chatId"] == "777001"
    assert pub["ownerLabel"] == "@alice_owner"
    assert "allowFrom" not in pub["twoWay"]
    assert pub["twoWay"]["allowFromCount"] == 1
    assert n.read()["channels"]["telegram"]["twoWay"]["allowFrom"] == ["777001"]
    assert "777001" not in json.dumps(n.public())
    assert pub["twoWay"]["dmPolicy"] == "allowlist"
    assert pub["pairingActive"] is False
    assert "pairing" not in pub
    assert len(sent_messages) == 1
    assert "Amplifier" in sent_messages[0]["text"]
    assert "Unified" not in sent_messages[0]["text"]

    # pairCancel clears active pairing state, and public state NEVER exposes nonce/deepLink/qrSvg.
    started_again = await n.telegram_pair_start()
    pub_during = n.public()
    assert pub_during["channels"]["telegram"]["pairingActive"] is True
    assert "pairing" not in pub_during["channels"]["telegram"]
    _assert_no_secret_leak(
        [started_again["deepLink"], started_again["qrSvg"], started_again["deepLink"].split("?start=")[1]],
        pub_during,
    )
    cancelled = n.telegram_pair_cancel()
    assert cancelled == {"cancelled": True, "active": False}
    assert n.public()["channels"]["telegram"]["pairingActive"] is False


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
    assert "9002" not in n.read()["channels"]["telegram"]["twoWay"]["allowFrom"]
    pub_two_way = n.public()["channels"]["telegram"]["twoWay"]
    assert "allowFrom" not in pub_two_way
    assert pub_two_way["allowFromCount"] == 2
    assert "5001" not in json.dumps(n.public())
    assert "9001" not in json.dumps(n.public())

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
        "chatIdConfigured": True,
        "ownerLabel": "Ada",
        "botUsername": "e2e_amp_bot",
    }
    assert "chatId" not in p_poll["result"]
    assert "chatId" not in service.state["notificationSettings"]["channels"]["telegram"]
    assert service.state["notificationSettings"]["channels"]["telegram"]["chatIdConfigured"] is True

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


# ---------------------------------------------------------------------------
# 7. PR Review Regression Tests (Lazy httpx, Clean Start, v1 Migration,
#    Polling Cursor/Backlog/Re-pairing, Agent Origin Fencing, Silent & Dedup)
# ---------------------------------------------------------------------------


def test_notifications_module_imports_cleanly_without_httpx():
    """Fix #1: windows-private-config-tls runs without httpx installed."""
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['httpx'] = None; "
        "import amplifier_web.notifications as mod; "
        "assert hasattr(mod, 'Notifications')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Import without httpx failed: {proc.stderr}"


def test_clean_start_from_v1_legacy_file_keeps_keys_env_empty_and_clears_topic(
    tmp_path: Path, monkeypatch
):
    """Fix #2a: clean_start() from unmigrated v1 file must NOT re-migrate inline secrets to keys.env."""
    shared = tmp_path / "shared"
    shared.mkdir(parents=True, mode=0o700)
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
    cfg_path.write_text(json.dumps(legacy_v1), encoding="utf-8")
    cfg_path.chmod(0o600)

    n = Notifications(app_dir, shared_home=shared)
    n._telegram_update_offset = 4242
    snap = n.reset_snapshot()

    pub = n.clean_start(snap)
    assert pub["topicConfigured"] is False
    assert pub["tokenConfigured"] is False
    assert pub["enabled"] is False
    assert pub["channels"]["ntfy"]["enabled"] is False
    assert pub["desktop"] is True
    assert pub["needsInput"] is False
    assert pub["preview"] is False
    assert pub["previewMode"] == "minimal"
    assert n._telegram_update_offset is None

    keys_path = shared / "keys.env"
    if keys_path.exists():
        assert _read_keys(keys_path) == {}
    _assert_no_secret_leak([NTFY_TOPIC_CANARY, NTFY_TOKEN_CANARY], cfg_path.read_text(encoding="utf-8"))
    # Subsequent reset_snapshot() must succeed cleanly!
    post_snap = n.reset_snapshot()
    assert post_snap["present"] is True


@pytest.mark.asyncio
async def test_clean_start_from_enabled_v2_with_nondefault_presentation_and_stale_snapshot_guard(
    tmp_path: Path, monkeypatch
):
    """Fix #2b: clean_start() validates expected BEFORE deleting keys.env, succeeds from
    enabled v2 + non-default presentation flags, resets offset, and allows subsequent reset_snapshot()."""
    shared = tmp_path / "shared"
    shared.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    keys_path = shared / "keys.env"
    keys_path.write_text("KEEP_ME=1\n", encoding="utf-8")
    keys_path.chmod(0o600)

    n = Notifications(tmp_path / "app", shared_home=shared)
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY, token=NTFY_TOKEN_CANARY)
    n.save({
        "desktop": False,
        "needsInput": True,
        "completionBadge": True,
        "preview": True,
        "channels": {
            "ntfy": {"enabled": True, "server": "https://ntfy.example.com"},
            "telegram": {"enabled": True, "chatId": "998877", "twoWay": {"enabled": True}},
        },
    })
    n._telegram_update_offset = 777
    snap = n.reset_snapshot()

    # Stale expected snapshot MUST fail BEFORE deleting any keys.env entries!
    stale_snap = {**snap, "text": "{}"}
    with pytest.raises(ValueError, match="Start fresh"):
        n.clean_start(stale_snap)
    assert _read_keys(keys_path)[KEY_TELEGRAM_BOT_TOKEN] == TELEGRAM_TOKEN
    assert _read_keys(keys_path)[KEY_NTFY_TOPIC] == NTFY_TOPIC_CANARY
    assert _read_keys(keys_path)[KEY_NTFY_TOKEN] == NTFY_TOKEN_CANARY
    assert n._telegram_update_offset == 777

    # Also verify clean_start succeeds even if SetupManager.clean_start already emptied keys.env
    # before notifications.clean_start(snap) runs!
    keys_path.write_text("KEEP_ME=1\n", encoding="utf-8")
    pub = n.clean_start(snap)
    assert pub["desktop"] is True
    assert pub["needsInput"] is False
    assert pub["completionBadge"] is False
    assert pub["preview"] is False
    assert pub["channels"]["ntfy"]["enabled"] is False
    assert pub["channels"]["telegram"]["enabled"] is False
    assert pub["channels"]["telegram"]["twoWay"]["enabled"] is False
    assert pub["topicConfigured"] is False
    assert pub["tokenConfigured"] is False
    assert pub["channels"]["telegram"]["botTokenConfigured"] is False
    assert n._telegram_update_offset is None
    assert _read_keys(keys_path) == {"KEEP_ME": "1"}

    # Subsequent reset_snapshot() must succeed cleanly!
    next_snap = n.reset_snapshot()
    assert next_snap["present"] is True


@pytest.mark.asyncio
async def test_unmigrated_v1_ntfy_preserved_when_setting_telegram_bot_token(
    tmp_path: Path, monkeypatch
):
    """Fix #3: set_telegram_bot_token() on unmigrated v1 notifications.json migrates
    inline ntfy topic/token into keys.env BEFORE rewriting notifications.json as v2."""
    shared = tmp_path / "shared"
    shared.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    app_dir = tmp_path / "app"
    cfg_path = app_dir / "config" / "notifications.json"
    cfg_path.parent.mkdir(parents=True, mode=0o700)
    cfg_path.write_text(
        json.dumps({
            "desktop": True,
            "enabled": True,
            "server": "https://ntfy.legacy.example",
            "topic": NTFY_TOPIC_CANARY,
            "token": NTFY_TOKEN_CANARY,
        }),
        encoding="utf-8",
    )
    cfg_path.chmod(0o600)

    captured_ntfy: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "ntfy.legacy.example" in str(request.url):
            captured_ntfy.append(request)
            return httpx.Response(200, text="ok")
        return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "username": "mig_bot"}})

    n = Notifications(app_dir, shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)

    # Inline v1 ntfy secrets must be safely migrated to keys.env and stripped from notifications.json!
    keys = _read_keys(shared / "keys.env")
    assert keys[KEY_TELEGRAM_BOT_TOKEN] == TELEGRAM_TOKEN
    assert keys[KEY_NTFY_TOPIC] == NTFY_TOPIC_CANARY
    assert keys[KEY_NTFY_TOKEN] == NTFY_TOKEN_CANARY
    _assert_no_secret_leak([NTFY_TOPIC_CANARY, NTFY_TOKEN_CANARY, TELEGRAM_TOKEN], cfg_path.read_text(encoding="utf-8"))

    # ntfy delivery remains completely intact!
    res = await n.test_channel("ntfy")
    assert res.status == "sent"
    assert len(captured_ntfy) == 1
    assert captured_ntfy[0].headers.get("authorization") == f"Bearer {NTFY_TOKEN_CANARY}"
    assert json.loads(captured_ntfy[0].content)["topic"] == NTFY_TOPIC_CANARY


@pytest.mark.asyncio
async def test_bot_switch_resets_cursor_and_guards_against_stale_backlog(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """Fix #4a & #4b: switching bots resets telegram_update_offset and drops stale backlog."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    now_clock = [1_700_000_000.0]

    bot_a_token = "111111111:AAFakeBotA_0123456789abcdefghijk"
    bot_b_token = "222222222:AAFakeBotB_0123456789abcdefghijk"

    bot_a_requests: list[dict] = []
    bot_b_requests: list[dict] = []
    bot_a_updates = [
        {
            "update_id": 5000,
            "message": {
                "message_id": 1,
                "date": int(now_clock[0] + 1),
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "Fresh message on Bot A",
            },
        },
    ]
    bot_b_backlog = [
        {
            "update_id": 10,
            "message": {
                "message_id": 10,
                "date": int(now_clock[0] - 600),  # Stale!
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "STALE OLD BACKLOG 1",
            },
        },
        {
            "update_id": 11,
            "message": {
                "message_id": 11,
                "date": int(now_clock[0] - 120),  # Stale!
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "STALE OLD BACKLOG 2",
            },
        },
    ]
    bot_b_fresh = [
        {
            "update_id": 12,
            "message": {
                "message_id": 12,
                "date": int(now_clock[0] + 50),  # Fresh!
                "chat": {"id": 5001, "type": "private"},
                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                "text": "Fresh message on Bot B",
            },
        },
    ]
    bot_b_phase = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/sendMessage"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 888}})
        if url.endswith("/getUpdates"):
            body = json.loads(request.content)
            if bot_a_token in url:
                bot_a_requests.append(body)
                batch = list(bot_a_updates)
                bot_a_updates.clear()
                return httpx.Response(200, json={"ok": True, "result": batch})
            if bot_b_token in url:
                bot_b_requests.append(body)
                if bot_b_phase[0] == 0:
                    bot_b_phase[0] = 1
                    return httpx.Response(200, json={"ok": True, "result": list(bot_b_backlog)})
                if bot_b_phase[0] == 1:
                    bot_b_phase[0] = 2
                    return httpx.Response(200, json={"ok": True, "result": list(bot_b_fresh)})
                return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(200, json={"ok": True, "result": {}})

    transport = httpx.MockTransport(handler)
    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, transport)
    service: AppService = app["service"]
    n = service.management.notifications
    n._clock = lambda: now_clock[0]
    sid = await _create_session(service, "Cursor Chat")

    await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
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

    # Poll Bot A -> advances offset to 5001 and delivers fresh Bot A message.
    async with n._make_client() as client:
        res_a = await n.poll_two_way_once(service=service, client=client)
    assert len(res_a) == 1 and res_a[0]["handled"] is True
    assert n._telegram_update_offset == 5001

    # Switch to Bot B (lower update ID range 10..12) -> offset MUST reset to None!
    now_clock[0] += 10.0
    await n.set_telegram_bot_token(bot_b_token, skip_probe=True)
    assert n._telegram_update_offset is None

    # First poll on Bot B drains stale backlog with NO old offset (not 5001!) and ZERO injection!
    async with n._make_client() as client:
        res_b_drain = await n.poll_two_way_once(service=service, client=client)
        assert res_b_drain == []
        assert "offset" not in bot_b_requests[0]
        assert bot_b_requests[0]["timeout"] == 0
        assert n._telegram_update_offset == 12

        # Next poll sends offset=12 and delivers fresh Bot B message!
        res_b_fresh = await n.poll_two_way_once(service=service, client=client)
    assert bot_b_requests[1]["offset"] == 12
    assert len(res_b_fresh) == 1 and res_b_fresh[0]["handled"] is True

    user_texts = [m.get("text") for m in service._session(sid)["messages"] if m.get("role") == "user"]
    assert "Fresh message on Bot A" in user_texts
    assert "Fresh message on Bot B" in user_texts
    assert "STALE OLD BACKLOG 1" not in user_texts
    assert "STALE OLD BACKLOG 2" not in user_texts


@pytest.mark.asyncio
async def test_repairing_pauses_two_way_poller_and_resumes_after_cancel_or_completion(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """Fix #4c: pairStart pauses two-way poller so pairPoll owns getUpdates exclusively."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    poll_started = asyncio.Event()
    updates_queue: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 5, "is_bot": True, "username": "repair_bot"}})
        if url.endswith("/sendMessage"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 600}})
        if url.endswith("/getUpdates"):
            body = json.loads(request.content)
            if body.get("timeout", 0) > 0:
                poll_started.set()
                await asyncio.sleep(5)
                return httpx.Response(200, json={"ok": True, "result": []})
            batch = list(updates_queue)
            updates_queue.clear()
            return httpx.Response(200, json={"ok": True, "result": batch})
        return httpx.Response(404)

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications

    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    await service.dispatch(
        "notifications.configure",
        {
            "patch": {
                "channels": {
                    "telegram": {
                        "enabled": True,
                        "chatId": "5001",
                        "twoWay": {"enabled": True, "allowFrom": ["5001"]},
                    }
                }
            }
        },
        origin="ui",
    )
    assert service._telegram_poller_task is not None
    await asyncio.wait_for(poll_started.wait(), timeout=2.0)

    # pairStart MUST pause/stop the background two-way poller!
    started = await service.dispatch("notifications.telegram.pairStart", {}, origin="ui")
    assert n.should_run_two_way_poller() is False
    assert service._telegram_poller_task is None
    assert service.state["notificationSettings"]["channels"]["telegram"]["pairingActive"] is True
    assert "pairing" not in service.state["notificationSettings"]["channels"]["telegram"]

    # pairCancel resumes two-way poller cleanly!
    poll_started.clear()
    await service.dispatch("notifications.telegram.pairCancel", {}, origin="ui")
    assert n.should_run_two_way_poller() is True
    assert service._telegram_poller_task is not None

    # Clean shutdown.
    await service.stop_notification_poller()
    assert service._telegram_poller_task is None


@pytest.mark.asyncio
async def test_agent_origin_fencing_routing_pairing_schema_and_public_allowlist(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """Fix #5: strict origin in {'ui', 'user'} gating, schema hygiene, and public() allowlist."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 9, "is_bot": True, "username": "fence_bot"}})
        if str(request.url).endswith("/sendMessage"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 12}})
        return httpx.Response(200, json={"ok": True, "result": {}})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications

    # Schema advertisement must NOT expose botToken, topic, or token!
    configure_props = ACTION_DEFINITIONS["notifications.configure"][1]["properties"]
    assert "botToken" not in configure_props
    assert "topic" not in configure_props
    assert "token" not in configure_props

    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    await n.set_ntfy_credentials(topic=NTFY_TOPIC_CANARY, token=NTFY_TOKEN_CANARY)
    await service.dispatch(
        "notifications.configure",
        {"patch": {"channels": {"telegram": {"enabled": True, "chatId": "5001"}}}},
        origin="ui",
    )

    # All 4 pairing actions MUST return 403 for origin='agent'!
    for pairing_action, pairing_args in (
        ("notifications.telegram.pairStart", {}),
        ("notifications.telegram.pairPoll", {}),
        ("notifications.telegram.pairCancel", {}),
        ("notifications.telegram.approvePairing", {"code": "ABCD2345", "approve": True}),
    ):
        with pytest.raises(AppError) as exc_info:
            await service.dispatch(pairing_action, pairing_args, origin="agent")
        assert exc_info.value.status == 403, f"Expected 403 for agent calling {pairing_action}"

    # All routing/security mutations MUST return 403 for origin='agent'!
    for bad_action, bad_args in (
        ("notifications.configure", {"server": "https://evil.attacker.example"}),
        ("notifications.configure", {"patch": {"server": "https://evil.attacker.example"}}),
        ("notifications.configure", {"patch": {"channels": {"ntfy": {"server": "https://evil.attacker.example"}}}}),
        ("notifications.save", {"patch": {"channels": {"ntfy": {"server": "https://evil.attacker.example"}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"chatId": "999999"}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"enabled": True}}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"dmPolicy": "pairing"}}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"allowFrom": ["999"]}}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"defaultSessionId": "s-1"}}}}}),
        ("notifications.save", {"patch": {"channels": {"telegram": {"twoWay": {"enabled": True}}}}}),
    ):
        with pytest.raises(AppError) as exc_info:
            await service.dispatch(bad_action, bad_args, origin="agent")
        assert exc_info.value.status == 403, f"Expected 403 for agent calling {bad_action} with {bad_args}"

    # Safe non-routing preferences, status, and test MUST remain agent-accessible!
    st = await service.dispatch("notifications.status", {}, origin="agent")
    assert st["accepted"] is True
    cfg_ok = await service.dispatch(
        "notifications.configure",
        {
            "patch": {
                "desktop": False,
                "needsInput": True,
                "completionBadge": True,
                "previewMode": "summary",
                "quietHours": {"enabled": True, "start": "23:00", "end": "06:00", "timezone": "UTC", "allowUrgent": True},
                "channels": {
                    "ntfy": {"enabled": True, "triggers": {"completed": True, "needsInput": True, "failed": True}},
                    "telegram": {"enabled": True, "silent": True, "triggers": {"completed": False}},
                },
            }
        },
        origin="agent",
    )
    assert cfg_ok["accepted"] is True
    assert "operationId" not in cfg_ok  # Fix #6b: synchronous configure has no dangling operationId!
    assert cfg_ok["result"]["channels"]["telegram"]["silent"] is True
    assert cfg_ok["result"]["channels"]["telegram"]["triggers"]["completed"] is False

    test_ok = await service.dispatch("notifications.test", {"channel": "telegram"}, origin="agent")
    assert test_ok["accepted"] is True
    assert test_ok["result"]["status"] == "sent"

    # Hand-edited unknown top-level keys (e.g. botToken) MUST NEVER leak through Notifications.public()!
    raw_on_disk = json.loads(n.path.read_text(encoding="utf-8"))
    raw_on_disk["botToken"] = "999999999:HAND_EDITED_SECRET_SHOULD_NOT_LEAK"
    raw_on_disk["unexpectedSecretKey"] = "top-secret-value"
    n.path.write_text(json.dumps(raw_on_disk), encoding="utf-8")
    pub = n.public()
    assert "botToken" not in pub
    assert "unexpectedSecretKey" not in pub
    _assert_no_secret_leak(["HAND_EDITED_SECRET_SHOULD_NOT_LEAK", "top-secret-value"], pub)


@pytest.mark.asyncio
async def test_telegram_silent_flag_worker_exclusion_and_dedup_retry_after_failure(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """Fix #6: Telegram silent -> disable_notification, worker sub-agent exclusion,
    and failed sends are NOT recorded in dedup LRU so retries succeed."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    sent_telegram: list[dict] = []
    fail_once = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/sendMessage"):
            if fail_once[0]:
                fail_once[0] = False
                raise httpx.ReadTimeout("transient network failure", request=request)
            sent_telegram.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 55}})
        return httpx.Response(200, json={"ok": True, "result": {}})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
    n.save({"channels": {"telegram": {"enabled": True, "silent": True, "chatId": "5001"}}})

    # 1. Failed send must NOT be recorded as duplicate -> retry succeeds with disable_notification=True!
    ev = NotificationEvent(kind="completed", event_id="retry-ev-1", session_id="s-1", title="Retry Test")
    r_fail = await n.dispatch(ev)
    assert r_fail[0].status == "error"
    assert r_fail[0].error_code == "timeout"

    r_retry = await n.dispatch(ev)
    assert r_retry[0].status == "sent"
    assert len(sent_telegram) == 1
    assert sent_telegram[0]["disable_notification"] is True

    # 2. Third dispatch AFTER a successful send IS suppressed as duplicate!
    r_dup = await n.dispatch(ev)
    assert r_dup[0].status == "skipped"
    assert len(sent_telegram) == 1

    # 3. sessionKind == 'worker' sessions MUST be excluded from notifications!
    sid_worker = await _create_session(service, "Worker Session")
    worker_session = service._session(sid_worker)
    worker_session["sessionKind"] = "worker"
    worker_session.pop("parentSessionId", None)

    await service.on_runtime_event(
        "runtime.generation",
        {"sessionId": sid_worker, "rootSessionId": sid_worker, "event": "generation.finished", "generation_id": "g-worker-ok"},
    )
    await service.on_runtime_event(
        "runtime.generation",
        {"sessionId": sid_worker, "rootSessionId": sid_worker, "event": "generation.failed", "generation_id": "g-worker-fail"},
    )
    await service.on_runtime_event(
        "approval.requested",
        {"sessionId": sid_worker, "id": "appr-worker-1", "prompt": "Worker approval"},
    )
    await service.dispatch(
        "question.create",
        {
            "sessionId": sid_worker,
            "prompt": "Worker question?",
            "allowFreeText": True,
            "required": True,
            "dependency": "Worker",
        },
        origin="ui",
    )
    await asyncio.gather(*list(service.tasks), return_exceptions=True)
    # Still only the 1 message from earlier!
    assert len(sent_telegram) == 1


# ---------------------------------------------------------------------------
# 8. Surgical Follow-Up Regression Tests (Pairing Concurrency, Poller Recovery,
#    Fail-Closed Management Origin, Bot Switch Poller Stop & Outbound Map Clear)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["cancel", "token_replace", "clean_start"])
async def test_pair_start_in_flight_invalidation_discards_stale_result(
    tmp_path: Path, monkeypatch, interruption: str
):
    """Fix #1a: cancel, bot token replacement, or clean_start during in-flight pairStart
    must discard the stale getMe response without writing settings or activating pairing."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    bot_a_token = "111111111:AAInFlightPairStartBotA_0123456789abcdef"
    bot_b_token = "222222222:AAInFlightPairStartBotB_fedcba9876543210"

    get_me_entered = asyncio.Event()
    release_get_me = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getMe"):
            get_me_entered.set()
            await release_get_me.wait()
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 10, "is_bot": True, "username": "stale_bot_a"}},
            )
        return httpx.Response(404)

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
    n.save({"desktop": False})

    pair_task = asyncio.create_task(n.telegram_pair_start())
    await asyncio.wait_for(get_me_entered.wait(), timeout=2.0)

    if interruption == "cancel":
        n.telegram_pair_cancel()
    elif interruption == "token_replace":
        await n.set_telegram_bot_token(bot_b_token, skip_probe=True)
    elif interruption == "clean_start":
        snapshot = n._read_snapshot(validate_delivery=False)
        n.clean_start(snapshot)

    release_get_me.set()
    result = await pair_task

    assert result["active"] is False
    assert n._setup_pairing is None
    pub = n.public()
    assert pub["channels"]["telegram"]["pairingActive"] is False
    assert pub["channels"]["telegram"]["botUsername"] != "stale_bot_a"
    if interruption == "clean_start":
        assert pub["desktop"] is True
        assert pub["channels"]["telegram"]["botTokenConfigured"] is False
        assert pub["channels"]["telegram"]["enabled"] is False
    elif interruption == "token_replace":
        assert _read_keys(shared / "keys.env").get(KEY_TELEGRAM_BOT_TOKEN) == bot_b_token
        assert pub["desktop"] is False
    else:
        assert pub["desktop"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["cancel", "token_replace", "clean_start", "expired"])
async def test_pair_poll_in_flight_invalidation_discards_stale_result_and_offset(
    tmp_path: Path, monkeypatch, interruption: str
):
    """Fix #1b: cancel, bot token replacement, clean_start, or expiry while pairPoll is
    awaiting getUpdates must discard the stale match without updating offset or settings."""
    import hashlib

    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    bot_a_token = "111111111:AAInFlightPairPollBotA_0123456789abcdef"
    bot_b_token = "222222222:AAInFlightPairPollBotB_fedcba9876543210"
    now_clock = [1_700_000_000.0]

    poll_entered = asyncio.Event()
    release_poll = asyncio.Event()
    sent_confirmations: list[dict] = []
    nonce_holder: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 11, "is_bot": True, "username": "poll_race_bot"}},
            )
        if url.endswith("/getUpdates"):
            poll_entered.set()
            await release_poll.wait()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 9001,
                            "message": {
                                "message_id": 77,
                                "chat": {"id": 777001, "type": "private"},
                                "from": {"id": 777001, "is_bot": False, "username": "stale_owner"},
                                "text": f"/start {nonce_holder[0]}",
                            },
                        }
                    ],
                },
            )
        if url.endswith("/sendMessage"):
            sent_confirmations.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 88}})
        return httpx.Response(404)

    n = Notifications(
        tmp_path / "app",
        shared_home=shared,
        http_transport=httpx.MockTransport(handler),
        clock=lambda: now_clock[0],
    )
    await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
    started = await n.telegram_pair_start()
    nonce = started["deepLink"].split("?start=")[1]
    nonce_holder.append(nonce)

    # Verify tokenFingerprint stores SHA-256 digest only (never the raw bot token!).
    assert n._setup_pairing is not None
    expected_fp = hashlib.sha256(bot_a_token.encode("utf-8")).hexdigest()
    assert n._setup_pairing["tokenFingerprint"] == expected_fp
    assert bot_a_token not in json.dumps(n._setup_pairing)

    poll_task = asyncio.create_task(n.telegram_pair_poll())
    await asyncio.wait_for(poll_entered.wait(), timeout=2.0)

    if interruption == "cancel":
        n.telegram_pair_cancel()
    elif interruption == "token_replace":
        await n.set_telegram_bot_token(bot_b_token, skip_probe=True)
    elif interruption == "clean_start":
        snapshot = n._read_snapshot(validate_delivery=False)
        n.clean_start(snapshot)
    elif interruption == "expired":
        now_clock[0] += 700.0

    release_poll.set()
    result = await poll_task

    assert result["paired"] is False
    assert result["active"] is False
    assert result["expired"] is (interruption == "expired")
    # Offset must NEVER advance from an invalidated getUpdates response!
    assert n._telegram_update_offset is None
    assert sent_confirmations == []
    assert n._setup_pairing is None
    pub = n.public()["channels"]["telegram"]
    assert pub["paired"] is False
    assert pub["chatIdConfigured"] is False
    assert "chatId" not in pub
    assert pub["enabled"] is False


@pytest.mark.asyncio
async def test_pairing_re_reads_current_disk_config_preserving_concurrent_edits(
    tmp_path: Path, monkeypatch
):
    """Fix #1c: concurrent unrelated save() edits during pairStart/pairPoll must be preserved."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    get_me_entered = asyncio.Event()
    release_get_me = asyncio.Event()
    poll_entered = asyncio.Event()
    release_poll = asyncio.Event()
    nonce_holder: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            get_me_entered.set()
            await release_get_me.wait()
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 12, "is_bot": True, "username": "merge_safe_bot"}},
            )
        if url.endswith("/getUpdates"):
            poll_entered.set()
            await release_poll.wait()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 42,
                            "message": {
                                "message_id": 9,
                                "chat": {"id": 555001, "type": "private"},
                                "from": {"id": 555001, "is_bot": False, "username": "merge_owner"},
                                "text": f"/start {nonce_holder[0]}",
                            },
                        }
                    ],
                },
            )
        if url.endswith("/sendMessage"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 10}})
        return httpx.Response(404)

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)

    # Concurrent edit while pairStart awaits getMe
    start_task = asyncio.create_task(n.telegram_pair_start())
    await asyncio.wait_for(get_me_entered.wait(), timeout=2.0)
    n.save({"desktop": False, "quietHours": {"enabled": True, "start": "23:00", "end": "06:00", "timezone": "UTC"}})
    release_get_me.set()
    started = await start_task
    assert started["active"] is True
    nonce_holder.append(started["deepLink"].split("?start=")[1])
    pub_mid = n.public()
    assert pub_mid["desktop"] is False
    assert pub_mid["quietHours"]["enabled"] is True
    assert pub_mid["channels"]["telegram"]["botUsername"] == "merge_safe_bot"

    # Concurrent edit while pairPoll awaits getUpdates
    poll_task = asyncio.create_task(n.telegram_pair_poll())
    await asyncio.wait_for(poll_entered.wait(), timeout=2.0)
    n.save({"completionBadge": True})
    release_poll.set()
    polled = await poll_task
    assert polled["paired"] is True
    pub_after = n.public()
    assert pub_after["desktop"] is False
    assert pub_after["completionBadge"] is True
    assert pub_after["quietHours"]["enabled"] is True
    assert pub_after["channels"]["telegram"]["chatIdConfigured"] is True
    assert "chatId" not in pub_after["channels"]["telegram"]
    assert n.read()["channels"]["telegram"]["chatId"] == "555001"
    assert pub_after["channels"]["telegram"]["enabled"] is True


@pytest.mark.asyncio
async def test_two_way_poller_recovers_after_failed_pair_start_and_expired_pairing(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """Fix #2: two-way poller MUST restart automatically after (a) a failed pairStart getMe probe,
    (b) an abandoned/expired pairing via the expiry timer without another settings write, and
    (c) an expired pairing observed by notifications.status."""
    from amplifier_web import notifications as notifications_mod

    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    poll_started = asyncio.Event()
    fail_get_me = [True]

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            if fail_get_me[0]:
                return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 22, "is_bot": True, "username": "recover_bot"}},
            )
        if url.endswith("/getUpdates"):
            body = json.loads(request.content)
            if body.get("timeout", 0) > 0:
                poll_started.set()
                await asyncio.sleep(5)
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications

    try:
        await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)
        await service.dispatch(
            "notifications.configure",
            {
                "patch": {
                    "channels": {
                        "telegram": {
                            "enabled": True,
                            "chatId": "5001",
                            "twoWay": {"enabled": True, "allowFrom": ["5001"]},
                        }
                    }
                }
            },
            origin="ui",
        )
        assert service._telegram_poller_task is not None
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)

        # (a) Failed pairStart MUST restart the poller automatically in finally!
        poll_started.clear()
        with pytest.raises(AppError) as exc_info:
            await service.dispatch("notifications.telegram.pairStart", {}, origin="ui")
        assert exc_info.value.status == 400
        assert service._telegram_poller_task is not None
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)

        # (b) Abandoned/expired pairing MUST automatically restart poller via expiry timer
        #     with ZERO further calls or settings writes!
        fail_get_me[0] = False
        monkeypatch.setattr(notifications_mod, "SETUP_NONCE_TTL_SECONDS", 0.08)
        poll_started.clear()
        started = await service.dispatch("notifications.telegram.pairStart", {}, origin="ui")
        assert started["result"]["active"] is True
        assert service._telegram_poller_task is None
        assert service._telegram_pairing_expiry_task is not None

        # Wait ONLY for the expiry timer to fire and restart the poller.
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)
        assert service._telegram_poller_task is not None
        assert n._setup_pairing is None
        assert service._telegram_pairing_expiry_task is None

        # (c) notifications.status reconciles immediately when an expired pairing clears!
        monkeypatch.setattr(notifications_mod, "SETUP_NONCE_TTL_SECONDS", 600)
        now_clock = [1_700_000_000.0]
        n._clock = lambda: now_clock[0]
        poll_started.clear()
        started2 = await service.dispatch("notifications.telegram.pairStart", {}, origin="ui")
        assert started2["result"]["active"] is True
        assert service._telegram_poller_task is None
        assert service._telegram_pairing_expiry_task is not None

        now_clock[0] += 601.0
        st = await service.dispatch("notifications.status", {}, origin="ui")
        assert st["result"]["channels"]["telegram"]["pairingActive"] is False
        assert service._telegram_poller_task is not None
        assert service._telegram_pairing_expiry_task is None
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)
    finally:
        await service.stop_notification_poller()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_source", [None, {}])
async def test_management_boundary_fails_closed_on_missing_or_empty_origin(
    aiohttp_client, tmp_path: Path, monkeypatch, bad_source
):
    """Fix #3: direct management.perform() calls with source=None or source={} MUST fail closed
    with 403 on routing (server, twoWay, chatId), credential, and pair* mutations."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 9, "is_bot": True, "username": "m_bot"}})
        return httpx.Response(200, json={"ok": True, "result": {}})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    await n.set_telegram_bot_token(TELEGRAM_TOKEN, skip_probe=True)

    forbidden_calls = [
        # Routing mutations (server, chatId, twoWay)
        ("notifications.save", {"patch": {"server": "https://evil.example"}}),
        ("notifications.configure", {"server": "https://evil.example"}),
        ("notifications.save", {"patch": {"channels": {"ntfy": {"server": "https://evil.example"}}}}),
        ("notifications.configure", {"patch": {"channels": {"ntfy": {"server": "https://evil.example"}}}}),
        ("notifications.save", {"patch": {"channels": {"telegram": {"chatId": "999999"}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"chatId": "999999"}}}}),
        ("notifications.save", {"patch": {"channels": {"telegram": {"twoWay": {"enabled": True}}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"dmPolicy": "pairing"}}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"allowFrom": ["999"]}}}}}),
        ("notifications.configure", {"patch": {"channels": {"telegram": {"twoWay": {"defaultSessionId": "s-1"}}}}}),
        # Credential mutations
        ("notifications.save", {"patch": {"topic": NTFY_TOPIC_CANARY}}),
        ("notifications.save", {"patch": {"token": NTFY_TOKEN_CANARY}}),
        ("notifications.configure", {"patch": {"botToken": TELEGRAM_TOKEN}}),
        # Pairing actions
        ("notifications.telegram.pairStart", {}),
        ("notifications.telegram.pairPoll", {}),
        ("notifications.telegram.pairCancel", {}),
        ("notifications.telegram.approvePairing", {"code": "ABCD2345", "approve": True}),
    ]
    for action, args in forbidden_calls:
        with pytest.raises(AppError) as exc_info:
            await service.management.perform(action, args, source=bad_source)
        assert exc_info.value.status == 403, f"Expected 403 for {action}({args}) with source={bad_source!r}"

    # Safe non-routing presentation mutation still works without origin, and ui origin succeeds on routing.
    safe_pub = await service.management.perform(
        "notifications.save", {"patch": {"completionBadge": True}}, source=bad_source
    )
    assert safe_pub["completionBadge"] is True
    ui_pub = await service.management.perform(
        "notifications.save",
        {"patch": {"channels": {"telegram": {"chatId": "5001"}}}},
        source={"origin": "ui"},
    )
    assert ui_pub["channels"]["telegram"]["chatIdConfigured"] is True
    assert "chatId" not in ui_pub["channels"]["telegram"]
    assert service.management.notifications.read()["channels"]["telegram"]["chatId"] == "5001"


@pytest.mark.asyncio
async def test_bot_token_replace_and_clear_stop_poller_before_reset_and_clear_outbound_map(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """Fix #4b: replacing or clearing the Telegram bot token via /api/notifications/credentials
    MUST stop the running two-way poller BEFORE resetting _telegram_update_offset and clear
    _outbound_map (in-memory and on disk) so replies can never misroute across bots."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    bot_a_token = "111111111:AABotTokenOrderA_0123456789abcdef"
    bot_b_token = "222222222:AABotTokenOrderB_fedcba9876543210"
    poll_started = asyncio.Event()
    events: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            if bot_b_token in url:
                return httpx.Response(200, json={"ok": True, "result": {"id": 2, "is_bot": True, "username": "bot_b"}})
            return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
        if url.endswith("/sendMessage"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7001}})
        if url.endswith("/getUpdates"):
            body = json.loads(request.content)
            if body.get("timeout", 0) > 0:
                poll_started.set()
                await asyncio.sleep(5)
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)

    app, client, browser_headers, _ = await _make_served_app(
        aiohttp_client, tmp_path, httpx.MockTransport(handler)
    )
    service: AppService = app["service"]
    n = service.management.notifications

    try:
        sid = await _create_session(service, "Bot A Chat")
        await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
        await service.dispatch(
            "notifications.configure",
            {
                "patch": {
                    "channels": {
                        "telegram": {
                            "enabled": True,
                            "chatId": "5001",
                            "twoWay": {"enabled": True, "allowFrom": ["5001"]},
                        }
                    }
                }
            },
            origin="ui",
        )
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)

        # Record outbound message map entry and non-None polling cursor from Bot A.
        await n.dispatch(NotificationEvent(kind="completed", event_id="ev-bot-a", session_id=sid, title="Bot A"))
        n._telegram_update_offset = 5001
        assert ("5001", "7001") in n._outbound_map
        assert n._last_alerted_session_id == sid
        assert n._message_map_path.exists()

        # Observe strict ordering: stop_notification_poller MUST finish BEFORE set_telegram_bot_token runs!
        orig_stop = service.stop_notification_poller
        orig_set_token = n.set_telegram_bot_token

        async def traced_stop():
            await orig_stop()
            events.append("stop_done")

        async def traced_set_token(*args, **kwargs):
            events.append("set_token_start")
            assert service._telegram_poller_task is None
            return await orig_set_token(*args, **kwargs)

        monkeypatch.setattr(service, "stop_notification_poller", traced_stop)
        monkeypatch.setattr(n, "set_telegram_bot_token", traced_set_token)

        # 1. Replace token with Bot B -> poller stopped FIRST, outbound map + cursor cleared, poller restarted!
        poll_started.clear()
        resp = await client.post(
            "/api/notifications/credentials",
            headers=browser_headers,
            json={"channel": "telegram", "botToken": bot_b_token, "skipProbe": False},
        )
        assert resp.status == 200
        assert events == ["stop_done", "set_token_start"]
        assert n._outbound_map == {}
        assert n._last_alerted_session_id is None
        assert not n._message_map_path.exists()
        assert n._telegram_update_offset is None
        assert service._telegram_poller_task is not None
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)

        # 2. Failed token replacement MUST still restart the existing poller cleanly!
        events.clear()
        poll_started.clear()
        bad_resp = await client.post(
            "/api/notifications/credentials",
            headers=browser_headers,
            json={"channel": "telegram", "botToken": "999999999:AAInvalidTokenThatFailsGetMe_12345"},
        )
        assert bad_resp.status == 400
        assert service._telegram_poller_task is not None
        await asyncio.wait_for(poll_started.wait(), timeout=2.0)

        # 3. Clearing token stops poller BEFORE clearing map/cursor and leaves poller stopped.
        events.clear()
        await n.dispatch(NotificationEvent(kind="completed", event_id="ev-bot-b", session_id=sid, title="Bot B"))
        assert ("5001", "7001") in n._outbound_map
        clear_resp = await client.post(
            "/api/notifications/credentials",
            headers=browser_headers,
            json={"channel": "telegram", "botToken": ""},
        )
        assert clear_resp.status == 200
        assert events == ["stop_done", "set_token_start"]
        assert n._outbound_map == {}
        assert n._last_alerted_session_id is None
        assert not n._message_map_path.exists()
        assert n._telegram_update_offset is None
        assert service._telegram_poller_task is None
    finally:
        await service.stop_notification_poller()


@pytest.mark.asyncio
async def test_inflight_dispatch_discards_outbound_map_after_token_replace_clear_or_clean_start(
    tmp_path: Path, monkeypatch
):
    """In-flight Telegram outbound delivery MUST NOT repopulate _outbound_map,
    _last_alerted_session_id, or telegram-message-map.json if the bot token was
    replaced (Bot A -> Bot B), cleared, or clean_start() ran while sending."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    bot_a_token = "111111111:AAInflightDispatchA_0123456789abc"
    bot_b_token = "222222222:AAInflightDispatchB_fedcba9876543"

    send_entered = asyncio.Event()
    release_send = asyncio.Event()
    msg_counter = [7000]

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/sendMessage"):
            send_entered.set()
            await release_send.wait()
            msg_counter[0] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": msg_counter[0]}})
        return httpx.Response(404)

    n = Notifications(tmp_path / "app", shared_home=shared, http_transport=httpx.MockTransport(handler))
    await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
    n.save({"channels": {"telegram": {"enabled": True, "chatId": "5001"}}})

    # 1. Suspend outbound Telegram send across Bot A -> Bot B token replacement.
    send_task = asyncio.create_task(
        n.dispatch(
            NotificationEvent(
                kind="completed",
                event_id="ev-inflight-replace",
                session_id="sess-bot-a",
                title="Bot A Turn",
            )
        )
    )
    await asyncio.wait_for(send_entered.wait(), timeout=2.0)
    await n.set_telegram_bot_token(bot_b_token, skip_probe=True)
    release_send.set()
    results = await send_task
    assert len(results) == 1 and results[0].status == "sent"
    assert n._outbound_map == {}
    assert n._last_alerted_session_id is None
    assert not n._message_map_path.exists()

    # 2. Suspend outbound Telegram send across token clearing.
    send_entered.clear()
    release_send.clear()
    send_task2 = asyncio.create_task(
        n.dispatch(
            NotificationEvent(
                kind="completed",
                event_id="ev-inflight-clear",
                session_id="sess-bot-b",
                title="Bot B Turn",
            )
        )
    )
    await asyncio.wait_for(send_entered.wait(), timeout=2.0)
    await n.set_telegram_bot_token("")
    release_send.set()
    results2 = await send_task2
    assert len(results2) == 1 and results2[0].status == "sent"
    assert n._outbound_map == {}
    assert n._last_alerted_session_id is None
    assert not n._message_map_path.exists()

    # 3. Suspend outbound Telegram send across clean_start().
    send_entered.clear()
    release_send.clear()
    await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
    n.save({"channels": {"telegram": {"enabled": True, "chatId": "5001"}}})
    snap = n.reset_snapshot()
    send_task3 = asyncio.create_task(
        n.dispatch(
            NotificationEvent(
                kind="completed",
                event_id="ev-inflight-clean-start",
                session_id="sess-clean-start",
                title="Clean Start Turn",
            )
        )
    )
    await asyncio.wait_for(send_entered.wait(), timeout=2.0)
    n.clean_start(snap)
    release_send.set()
    results3 = await send_task3
    assert len(results3) == 1 and results3[0].status == "sent"
    assert n._outbound_map == {}
    assert n._last_alerted_session_id is None
    assert not n._message_map_path.exists()


@pytest.mark.asyncio
async def test_inflight_poll_two_way_once_discards_stale_updates_across_bot_token_swap(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    """An in-flight poll_two_way_once() whose getUpdates spans a bot token swap MUST
    discard stale updates without advancing _telegram_update_offset, marking backlog
    synced, or dispatching replies (for both steady-state and backlog-sync passes)."""
    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    now_clock = [1_700_000_000.0]
    bot_a_token = "111111111:AAInflightPollA_0123456789abcdefg"
    bot_b_token = "222222222:AAInflightPollB_fedcba98765432100"

    poll_entered = asyncio.Event()
    release_poll = asyncio.Event()
    handled_updates: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getUpdates"):
            poll_entered.set()
            await release_poll.wait()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 9001,
                            "message": {
                                "message_id": 55,
                                "date": int(now_clock[0] + 10),
                                "chat": {"id": 5001, "type": "private"},
                                "from": {"id": 5001, "is_bot": False, "username": "owner"},
                                "text": "Stale reply from old bot",
                            },
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": {}})

    app, _, _, _ = await _make_served_app(aiohttp_client, tmp_path, httpx.MockTransport(handler))
    service: AppService = app["service"]
    n = service.management.notifications
    n._clock = lambda: now_clock[0]

    sid = await _create_session(service, "Two-Way Race Chat")
    await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
    n.save(
        {
            "channels": {
                "telegram": {
                    "enabled": True,
                    "chatId": "5001",
                    "twoWay": {
                        "enabled": True,
                        "allowFrom": ["5001"],
                        "defaultSessionId": sid,
                    },
                }
            }
        }
    )

    orig_handle = n.handle_telegram_update

    async def spy_handle(update, *, service, client):
        handled_updates.append(update)
        return await orig_handle(update, service=service, client=client)

    monkeypatch.setattr(n, "handle_telegram_update", spy_handle)

    async with n._make_client(timeout=15.0) as http_client:
        # 1. Steady-state poll (_backlog_synced=True) spanning Bot A -> Bot B swap.
        n._backlog_synced = True
        n._two_way_watermark = now_clock[0]
        n._telegram_update_offset = 9000

        poll_task = asyncio.create_task(
            n.poll_two_way_once(service=service, client=http_client, timeout=5)
        )
        await asyncio.wait_for(poll_entered.wait(), timeout=2.0)
        await n.set_telegram_bot_token(bot_b_token, skip_probe=True)
        release_poll.set()
        outcomes = await poll_task

        assert outcomes == []
        assert n._telegram_update_offset is None
        assert n._backlog_synced is False
        assert handled_updates == []

        # 2. Initial backlog-sync poll (_backlog_synced=False) spanning Bot B -> Bot A swap.
        poll_entered.clear()
        release_poll.clear()
        poll_task2 = asyncio.create_task(
            n.poll_two_way_once(service=service, client=http_client, timeout=5)
        )
        await asyncio.wait_for(poll_entered.wait(), timeout=2.0)
        await n.set_telegram_bot_token(bot_a_token, skip_probe=True)
        release_poll.set()
        outcomes2 = await poll_task2

        assert outcomes2 == []
        assert n._telegram_update_offset is None
        assert n._backlog_synced is False
        assert n._last_poll_state_mismatch is True
        assert handled_updates == []


@pytest.mark.asyncio
async def test_two_way_poller_handles_unmigrated_inline_token_and_backs_off_on_mismatch(
    tmp_path: Path, monkeypatch
):
    """Unmigrated inline telegramBotToken in notifications.json must match _telegram_state_matches
    without spinning, and any genuine state mismatch inside run_two_way_poller() must back off."""
    from amplifier_web import notifications as notifications_mod

    shared = tmp_path / "shared"
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    inline_token = "333333333:AAInlineUnmigratedToken_0123456789abc"
    get_updates_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_updates_calls
        if str(request.url).endswith("/getUpdates"):
            get_updates_calls += 1
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(200, json={"ok": True, "result": {}})

    n = Notifications(
        tmp_path / "app",
        shared_home=shared,
        http_transport=httpx.MockTransport(handler),
    )
    n.path.parent.mkdir(parents=True, exist_ok=True)
    n.path.write_text(
        json.dumps(
            {
                "telegramEnabled": True,
                "telegramBotToken": inline_token,
                "telegramChatId": "5001",
                "channels": {
                    "telegram": {
                        "enabled": True,
                        "chatId": "5001",
                        "twoWay": {"enabled": True, "allowFrom": ["5001"]},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert not n._keys_env_path().exists()

    class DummyService:
        _close_started = False

    service = DummyService()
    async with n._make_client(timeout=15.0) as http_client:
        outcomes = await n.poll_two_way_once(service=service, client=http_client, timeout=5)
    assert outcomes == []
    assert n._backlog_synced is True
    assert n._last_poll_state_mismatch is False
    assert get_updates_calls == 1

    # Now force repeated _telegram_state_matches() mismatches and verify run_two_way_poller
    # sleeps with exponential backoff instead of tight-spinning getUpdates.
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) >= 2:
            service._close_started = True

    monkeypatch.setattr(n, "_telegram_state_matches", lambda epoch, fp: False)
    monkeypatch.setattr(notifications_mod.asyncio, "sleep", fake_sleep)
    n._backlog_synced = False
    await n.run_two_way_poller(service)
    assert sleep_delays == [2.0, 4.0]

