"""Comprehensive tests for interactive browser handoff (U-3 / contracts/computers.v1.md)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from amplifier_web.browser_handoff import (
    BROWSER_HANDOFF_RECORD_KIND,
    validate_handoff_url,
    validate_origin_only,
)
from amplifier_web.errors import AppError
from amplifier_web.service import AppService


def _card_for(service: AppService, sid: str, approval_id: str) -> dict[str, Any]:
    session = service._session(sid)
    card = next((a for a in session.get('approvals', []) if a.get('id') == approval_id), None)
    assert card is not None, f'Expected card {approval_id} on session'
    return card


def test_url_policy_punycode_userinfo_sensitive_params_and_loopback():
    # Valid HTTPS + punycode IDN normalization
    origin, rebuilt, is_lb = validate_handoff_url('https://bücher.example/signin/workspace?org=personal')
    assert origin == 'https://xn--bcher-kva.example'
    assert rebuilt == 'https://xn--bcher-kva.example/signin/workspace?org=personal'
    assert is_lb is False

    # Reject userinfo always
    with pytest.raises(AppError) as e_ui:
        validate_handoff_url('https://user:pass@slack.com/signin')
    assert e_ui.value.code == 'invalid_handoff_url'

    # Reject non-HTTPS non-loopback
    with pytest.raises(AppError):
        validate_handoff_url('http://slack.com/signin')

    # Reject javascript: / data: / file:
    for bad in ('javascript:alert(1)', 'data:text/html,hi', 'file:///etc/passwd'):
        with pytest.raises(AppError):
            validate_handoff_url(bad)

    # Reject model-visible OAuth/secret query & fragment params
    for secret_url in (
        'https://accounts.google.com/o/oauth2/auth?state=abc123',
        'https://accounts.google.com/o/oauth2/auth?code_challenge=xyz&code_challenge_method=S256',
        'https://slack.com/oauth?code=secretcode',
        'https://slack.com/signin#access_token=tok123',
        'https://slack.com/oauth?redirect_uri=http://127.0.0.1:8080/callback',
        'https://slack.com/oauth?redirect_uri=http://localhost:3000/cb',
    ):
        with pytest.raises(AppError) as e_sec:
            validate_handoff_url(secret_url)
        assert e_sec.value.code == 'sensitive_handoff_url_rejected'

    # Loopback rejected unless explicitly allowed by component shared local context
    for lb_url in ('http://127.0.0.1:8080/login', 'https://localhost:8443/login', 'http://[::1]:9000/login'):
        with pytest.raises(AppError) as e_lb:
            validate_handoff_url(lb_url, allow_loopback=False)
        assert e_lb.value.code == 'loopback_handoff_rejected'

    lb_origin, _, is_lb2 = validate_handoff_url('http://127.0.0.1:8080/login', allow_loopback=True)
    assert lb_origin == 'http://127.0.0.1:8080' and is_lb2 is True

    # Origin-only validator
    assert validate_origin_only('https://app.example.com') == 'https://app.example.com'
    with pytest.raises(AppError):
        validate_origin_only('https://app.example.com/callback')
    with pytest.raises(AppError):
        validate_origin_only('https://127.0.0.1:8443')


async def test_link_mode_lifecycle_fences_receipts_and_restart_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / 'app-data'
    work_dir = tmp_path / 'work'
    work_dir.mkdir()
    app = AppService(data_dir, workspace=work_dir)
    try:
        created = await app.dispatch('session.create', {'title': 'Browser Handoff Link'})
        sid = created['state']['selectedSessionId']

        # Enable Full access to verify interactive browser handoff is NEVER auto-approved!
        access = (await app.dispatch('access.get', {'sessionId': sid}))['result']
        await app.dispatch('access.set', {'scope': 'session', 'sessionId': sid, 'mode': 'full', 'expectedRevision': access['revision']})

        req = await app.dispatch(
            'computers.handoff.request',
            {
                'sessionId': sid,
                'url': 'https://bücher.example/workspace/signin?org=home',
                'purpose': 'Sign in to your personal workspace',
                'mode': 'link',
                'requestId': 'bh-link-1',
            },
            origin='agent',
            caller_session_id=sid,
        )
        assert req['accepted'] is True
        assert req['result']['state'] == 'pending'
        assert req['result']['origin'] == 'https://xn--bcher-kva.example'
        assert req['result']['mode'] == 'link'
        assert req['result']['deviceLabel'] == 'Your browser'
        # Receipt MUST NOT contain path, query, fragment, or raw URL!
        assert 'workspace/signin' not in json.dumps(req['result'])
        assert 'org=home' not in json.dumps(req['result'])

        card = _card_for(app, sid, req['approvalId'])
        assert card['kind'] == 'browser-handoff'
        assert card['requiresHuman'] is True
        assert card['browserHandoff']['origin'] == 'https://xn--bcher-kva.example'
        assert card['browserHandoff']['providedByAssistant'] is True
        assert 'workspace/signin' not in json.dumps(card)

        # SQLite durable record MUST NOT contain path, query, or openUrl!
        db_row = app.db.execute(
            'SELECT value FROM shell_records WHERE kind = ? AND id = ?',
            (BROWSER_HANDOFF_RECORD_KIND, 'bh-link-1'),
        ).fetchone()
        assert db_row is not None
        assert 'workspace/signin' not in db_row[0]
        assert 'org=home' not in db_row[0]
        # Full access settle pass MUST leave browser-handoff card untouched/pending!
        await app.access_mode._settle_once(sid)
        assert card['status'] == 'pending'

        # Max-1 active handoff per conversation!
        with pytest.raises(AppError) as e_dup:
            await app.dispatch(
                'computers.handoff.request',
                {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Second', 'mode': 'link', 'requestId': 'bh-link-2'},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_dup.value.code == 'browser_handoff_already_active'

        # Agent/non-UI cannot click Continue, Done, or Cancel; stale hash rejected; direct approval.respond refused!
        with pytest.raises(AppError) as e_agent:
            await app.dispatch(
                'computers.handoff.continue',
                {'sessionId': sid, 'requestId': 'bh-link-1', 'expectedRequestHash': card['requestHash']},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_agent.value.code == 'owner_consent_required'

        with pytest.raises(AppError) as e_hash:
            await app.dispatch(
                'computers.handoff.continue',
                {'sessionId': sid, 'requestId': 'bh-link-1', 'expectedRequestHash': 'wrong-hash'},
                origin='ui',
            )
        assert e_hash.value.code == 'stale_request_hash'

        with pytest.raises(AppError):
            await app.dispatch(
                'approval.respond',
                {'sessionId': sid, 'id': card['id'], 'decision': 'allow', 'expectedRequestHash': card['requestHash']},
                origin='ui',
            )

        # Owner UI clicks Continue in browser -> returns openUrl ONLY to owner UI, transitions to active!
        cont = await app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-link-1', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert cont['result']['state'] == 'active'
        assert cont['result']['openUrl'] == 'https://xn--bcher-kva.example/workspace/signin?org=home'

        # Status read MUST NEVER leak openUrl!
        st = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-link-1'}, origin='agent', caller_session_id=sid)
        assert st['result']['state'] == 'active'
        assert 'openUrl' not in st['result']
        assert 'workspace/signin' not in json.dumps(st['result'])

        # Owner clicks Done -> completed!
        done = await app.dispatch(
            'computers.handoff.complete',
            {'sessionId': sid, 'requestId': 'bh-link-1', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert done['result']['state'] == 'completed'

        # Start another handoff, activate it, then simulate host restart -> active MUST become 'unknown' (never reopened)!
        req2 = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Restart test', 'mode': 'link', 'requestId': 'bh-restart-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card2 = _card_for(app, sid, req2['approvalId'])
        await app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-restart-1', 'expectedRequestHash': card2['requestHash']},
            origin='ui',
        )
    finally:
        await app.close()

    restarted = AppService(data_dir, workspace=work_dir)
    try:
        st_after = await restarted.dispatch(
            'computers.handoff.status',
            {'sessionId': sid, 'requestId': 'bh-restart-1'},
            origin='ui',
        )
        assert st_after['result']['state'] == 'unknown'
        # session.delete terminates pending handoff
        req3 = await restarted.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Delete test', 'mode': 'link', 'requestId': 'bh-del-1'},
            origin='agent',
            caller_session_id=sid,
        )
        assert restarted.browser_handoff.active_for_session(sid) is not None
        async def _stub_del(*_a, **_kw):
            return {'accepted': True, 'result': {'deleted': True}}
        monkeypatch.setattr('amplifier_web.managed_deletion.dispatch', _stub_del)
        await restarted.dispatch('session.delete', {'id': sid}, origin='ui')
        assert restarted.browser_handoff.active_for_session(sid) is None
    finally:
        await restarted.close()


async def test_component_mode_capability_discovery_observation_blocking_auto_return_and_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / 'comp-data'
    work_dir = tmp_path / 'comp-work'
    work_dir.mkdir()
    app = AppService(data_dir, workspace=work_dir)
    try:
        created = await app.dispatch('session.create', {'title': 'Component Handoff'})
        sid = created['state']['selectedSessionId']

        # Fake devices: (1) headless browser, (2) interactive without handoff capability, (3) interactive WITH handoff capability
        fake_rows = [
            {'id': 'dev-headless', 'name': 'Separate browser', 'managedBrowserOnly': True, 'reachLocal': True},
            {'id': 'dev-no-cap', 'name': 'Old MacBook', 'reachLocal': False},
            {'id': 'dev-ready', 'name': "Brian's MacBook Pro", 'reachLocal': False},
        ]
        monkeypatch.setattr(app.computers, 'rows', lambda: list(fake_rows))
        app.computers.readiness['dev-headless'] = {'ready': True, 'headless': True, 'capabilities': {'interactiveHandoff': True}}
        app.computers.readiness['dev-no-cap'] = {'ready': True, 'capabilities': {'interactiveHandoff': False}}
        app.computers.readiness['dev-ready'] = {
            'ready': True,
            'capabilities': {'interactiveHandoff': {'supported': True, 'method': 'browser.handoff.start'}},
        }

        # 1. Headless target MUST return truthful 'unavailable' without opening anything
        r_head = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-headless', 'url': 'https://slack.com/signin', 'purpose': 'Sign in', 'mode': 'component', 'requestId': 'bh-head-1'},
            origin='agent',
            caller_session_id=sid,
        )
        assert r_head['result']['state'] == 'unavailable'

        # 2. Component not advertising interactive handoff MUST return truthful 'unavailable'
        r_nocap = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-no-cap', 'url': 'https://slack.com/signin', 'purpose': 'Sign in', 'mode': 'component', 'requestId': 'bh-nocap-1'},
            origin='agent',
            caller_session_id=sid,
        )
        assert r_nocap['result']['state'] == 'unavailable'

        # 3. Remote computer MUST reject host-loopback destination!
        with pytest.raises(AppError) as e_remote_lb:
            await app.dispatch(
                'computers.handoff.request',
                {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'http://127.0.0.1:8080/setup', 'purpose': 'Local', 'mode': 'component', 'requestId': 'bh-lb-1'},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_remote_lb.value.code == 'loopback_handoff_rejected'

        # 4. Valid component handoff with expectedReturnOrigin
        comp_calls: list[tuple[str, str, dict[str, Any]]] = []
        comp_status_response: dict[str, Any] = {'state': 'active'}

        async def _fake_call(identity: str, method: str, params: dict[str, Any] | None = None, **_kw):
            comp_calls.append((identity, method, dict(params or {})))
            if method == 'browser.handoff.start':
                return {'structuredContent': {'handoff_id': 'reach-h-42', 'state': 'active', 'target': {'kind': 'browser', 'id': 'tab-99'}}}
            if method == 'browser.handoff.status':
                return {'structuredContent': dict(comp_status_response)}
            if method == 'browser.handoff.cancel':
                return {'structuredContent': {'state': 'cancelled'}}
            return {'structuredContent': {'ok': True}}

        monkeypatch.setattr(app.computers, 'call', _fake_call)

        req = await app.dispatch(
            'computers.handoff.request',
            {
                'sessionId': sid,
                'deviceId': 'dev-ready',
                'url': 'https://slack.com/workspace-signin',
                'purpose': 'Authorize CLU',
                'mode': 'component',
                'expectedReturnOrigin': 'https://app.slack.com',
                'requestId': 'bh-comp-1',
            },
            origin='agent',
            caller_session_id=sid,
        )
        assert req['result']['state'] == 'pending'
        assert req['result']['deviceLabel'] == "Brian's MacBook Pro"
        card = _card_for(app, sid, req['approvalId'])

        # Observation / preview / click MUST be blocked while handoff is pending or active!
        assert app.browser_handoff.is_observation_blocked(sid, 'dev-ready', {'kind': 'browser', 'id': 'tab-99'}) is True

        # Owner clicks Continue in browser -> dispatches browser.handoff.start to Reach, does NOT return openUrl!
        cont = await app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-comp-1', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert cont['result']['state'] == 'active'
        assert 'openUrl' not in cont['result']
        assert comp_calls[-1][0] == 'dev-ready' and comp_calls[-1][1] == 'browser.handoff.start'

        # Observation still blocked for handoff tab 'tab-99' while active!
        assert app.browser_handoff.is_observation_blocked(sid, 'dev-ready', {'kind': 'browser', 'id': 'tab-99'}) is True

        # Auto-return: Reach reports completed with matching expectedReturnOrigin -> transitions to completed!
        comp_status_response.update({'state': 'completed', 'return_origin': 'https://app.slack.com'})
        st = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-comp-1'}, origin='agent', caller_session_id=sid)
        assert st['result']['state'] == 'completed'
        # Once terminal, observation is unblocked!
        assert app.browser_handoff.is_observation_blocked(sid, 'dev-ready', {'kind': 'browser', 'id': 'tab-99'}) is False

        # 5. Interrupt cancels an active component handoff cleanly without closing pre-existing tabs!
        req2 = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'https://slack.com/signin', 'purpose': 'Interrupt test', 'mode': 'component', 'requestId': 'bh-int-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card2 = _card_for(app, sid, req2['approvalId'])
        await app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-int-1', 'expectedRequestHash': card2['requestHash']},
            origin='ui',
        )
        inter = await app.computers.interrupt(sid)
        assert inter['state'] == 'interrupted'
        assert any(c[1] == 'browser.handoff.cancel' and c[2].get('preserve_existing_tabs') is True for c in comp_calls)
        st2 = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-int-1'}, origin='ui')
        assert st2['result']['state'] == 'cancelled'
    finally:
        await app.close()
