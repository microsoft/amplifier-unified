"""Comprehensive tests for interactive browser handoff (U-3 / contracts/computers.v1.md)."""

from __future__ import annotations

import asyncio
import json
import sys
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


def test_url_policy_punycode_userinfo_noncanonical_ipv4_sensitive_params_and_loopback():
    # Valid HTTPS + punycode IDN normalization
    origin, rebuilt, is_lb = validate_handoff_url('https://bücher.example/signin/workspace?org=personal')
    assert origin == 'https://xn--bcher-kva.example'
    assert rebuilt == 'https://xn--bcher-kva.example/signin/workspace?org=personal'
    assert is_lb is False

    # Reject userinfo, non-HTTPS non-loopback, dangerous schemes, malformed IPv6, percent-encoded host
    for bad in (
        'https://user:pass@slack.com/signin',
        'http://slack.com/signin',
        'javascript:alert(1)',
        'data:text/html,hi',
        'file:///etc/passwd',
        'https://[::1',
        'https://exa%6dple.com/signin',
    ):
        with pytest.raises(AppError):
            validate_handoff_url(bad)

    # Reject non-canonical IPv4 loopback encodings (B5)
    for tricky_lb in (
        'https://2130706433/login',
        'https://127.1/login',
        'https://0x7f.0.0.1/login',
        'https://0177.0.0.1/login',
        'https://0/login',
    ):
        with pytest.raises(AppError):
            validate_handoff_url(tricky_lb, allow_loopback=False)

    # Reject model-visible OAuth/SAML/JWT/secret query & fragment params (including ; and #/cb?...)
    for secret_url in (
        'https://accounts.google.com/o/oauth2/auth?state=abc123',
        'https://accounts.google.com/o/oauth2/auth?code_challenge=xyz&code_challenge_method=S256',
        'https://slack.com/oauth?code=secretcode',
        'https://slack.com/signin#access_token=tok123',
        'https://slack.com/signin#/callback?state=fragstate',
        'https://slack.com/signin?x=1;state=semistate',
        'https://idp.example.com/sso?SAMLRequest=abc&RelayState=xyz',
        'https://auth.example.com/device?user_code=ABCD-1234',
        'https://auth.example.com/login?oauth_token=tok&jwt=eyJ',
        'https://slack.com/oauth?redirect_uri=http://127.0.0.1:8080/callback',
        'https://slack.com/oauth?redirect_uri=http://localhost:3000/cb',
        'https://slack.com/oauth?redirect_uri=http://127.1/cb',
        'https://slack.com/oauth?redirect_uri=http%3A%2F%2F2130706433%2Fcb',
        'https://slack.com/oauth?redirect_url=localhost:8080/cb',
        'https://slack.com/oauth?returnTo=http://[::1]:9000/cb',
    ):
        with pytest.raises(AppError) as e_sec:
            validate_handoff_url(secret_url)
        assert e_sec.value.code == 'sensitive_handoff_url_rejected', secret_url

    # Canonical loopback rejected unless explicitly allowed by component shared local context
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


async def test_auto_resolution_link_eligibility_fences_receipts_and_restart_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / 'app-data'
    work_dir = tmp_path / 'work'
    work_dir.mkdir()
    app = AppService(data_dir, workspace=work_dir)
    try:
        created = await app.dispatch('session.create', {'title': 'Browser Handoff Auto & Link'})
        sid = created['state']['selectedSessionId']
        monkeypatch.setattr(app.computers, 'rows', lambda: [])

        # Enable Full access to verify interactive browser handoff is NEVER auto-approved!
        access = (await app.dispatch('access.get', {'sessionId': sid}))['result']
        await app.dispatch('access.set', {'scope': 'session', 'sessionId': sid, 'mode': 'full', 'expectedRevision': access['revision']})

        # B1: mode omitted / auto without deviceId and with NO linked computers resolves cleanly to Reach-free link mode!
        req = await app.dispatch(
            'computers.handoff.request',
            {
                'sessionId': sid,
                'url': 'https://bücher.example/workspace/signin?org=home',
                'purpose': 'Sign in to your personal workspace',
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
        assert 'workspace/signin' not in json.dumps(req['result'])
        assert 'org=home' not in json.dumps(req['result'])

        # Different URL under same origin with same requestId MUST conflict (intentHash includes urlDigest!)
        with pytest.raises(AppError) as e_conf:
            await app.dispatch(
                'computers.handoff.request',
                {
                    'sessionId': sid,
                    'url': 'https://bücher.example/different-path',
                    'purpose': 'Sign in to your personal workspace',
                    'requestId': 'bh-link-1',
                },
                origin='agent',
                caller_session_id=sid,
            )
        assert e_conf.value.code == 'browser_handoff_request_conflict'

        card = _card_for(app, sid, req['approvalId'])
        assert card['kind'] == 'browser-handoff'
        assert card['requiresHuman'] is True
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

        # Owner-only UI fences + hash + approval.respond refusal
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

        # Owner clicks Done -> completed; card status uses canonical 'allow' (update_blockers.py compatible) + outcome 'completed'!
        done = await app.dispatch(
            'computers.handoff.complete',
            {'sessionId': sid, 'requestId': 'bh-link-1', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert done['result']['state'] == 'completed'
        assert card['status'] == 'allow'
        assert card['browserHandoffOutcome'] == 'completed'

        # Unknown deviceId MUST NOT echo agent string into deviceLabel!
        r_unk = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'https://x.example/?code=SECRET2', 'url': 'https://slack.com/signin', 'purpose': 'Check', 'mode': 'component', 'requestId': 'bh-unk-dev'},
            origin='agent',
            caller_session_id=sid,
        )
        assert r_unk['result']['state'] == 'unavailable'
        assert r_unk['result']['deviceLabel'] == 'Unavailable computer'
        assert 'SECRET2' not in json.dumps(r_unk['result'])

        # Start another handoff, activate it, then simulate host restart -> active MUST become 'unknown'!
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
    monkeypatch.setattr(restarted.computers, 'rows', lambda: [])
    try:
        st_after = await restarted.dispatch(
            'computers.handoff.status',
            {'sessionId': sid, 'requestId': 'bh-restart-1'},
            origin='ui',
        )
        assert st_after['result']['state'] == 'unknown'

        # session.delete terminates an active handoff (after owner clicks Continue)
        req_del = await restarted.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Delete test', 'mode': 'link', 'requestId': 'bh-del-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card_del = _card_for(restarted, sid, req_del['approvalId'])
        await restarted.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-del-1', 'expectedRequestHash': card_del['requestHash']},
            origin='ui',
        )
        assert restarted.browser_handoff.active_for_session(sid) is not None

        if sys.platform == 'win32':
            # Separate pre-existing Windows blocker: managed_deletion._RecoveryLock uses POSIX fcntl/O_NOFOLLOW.
            async def _stub_del(*_a, **_kw):
                return {'accepted': True, 'result': {'deleted': True}}
            monkeypatch.setattr('amplifier_web.managed_deletion.dispatch', _stub_del)
        deleted = await restarted.dispatch('session.delete', {'id': sid}, origin='ui')
        assert deleted['result']['deleted'] is True
        assert restarted.browser_handoff.active_for_session(sid) is None
    finally:
        await restarted.close()


async def test_component_mode_auto_resolve_concurrency_targets_block_request_bound_return_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / 'comp-data'
    work_dir = tmp_path / 'comp-work'
    work_dir.mkdir()
    app = AppService(data_dir, workspace=work_dir)
    try:
        created = await app.dispatch('session.create', {'title': 'Component Handoff'})
        sid = created['state']['selectedSessionId']

        fake_rows = [
            {'id': 'dev-headless', 'name': 'Separate browser', 'managedBrowserOnly': True, 'reachLocal': True},
            {'id': 'dev-no-cap', 'name': 'Old MacBook', 'reachLocal': False},
            {'id': 'dev-ready', 'name': "Brian's MacBook Pro", 'reachLocal': False},
            {'id': 'dev-cold', 'name': 'Cold Ready Laptop', 'reachLocal': False},
        ]
        monkeypatch.setattr(app.computers, 'rows', lambda: list(fake_rows))
        app.computers.readiness['dev-headless'] = {'ready': True, 'headless': True, 'capabilities': {'interactiveHandoff': True}}
        app.computers.readiness['dev-no-cap'] = {'ready': True, 'capabilities': {'interactiveHandoff': False}}
        app.computers.readiness['dev-ready'] = {
            'ready': True,
            'capabilities': {'interactiveHandoff': {'supported': True, 'method': 'browser.handoff.start'}},
        }

        # Cold readiness cache triggers passive probe_readiness instead of falsely returning unavailable!
        probed: list[str] = []

        async def _fake_probe(identity: str, *, passive: bool = False):
            probed.append(identity)
            res = {'ready': True, 'capabilities': {'interactiveHandoff': True}}
            app.computers.readiness[identity] = res
            return res

        monkeypatch.setattr(app.computers, 'probe_readiness', _fake_probe)

        # Saved selection on dev-cold + auto mode WITHOUT deviceId resolves to component mode via canonical resolve_computer (B1)!
        app.state.setdefault('computerSelections', {})[sid] = {'deviceId': 'dev-cold', 'explicit': True}
        r_auto = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Auto resolve', 'requestId': 'bh-auto-cold'},
            origin='agent',
            caller_session_id=sid,
        )
        assert probed == ['dev-cold']
        assert r_auto['result']['mode'] == 'component'
        assert r_auto['result']['deviceId'] == 'dev-cold'
        assert r_auto['result']['state'] == 'pending'
        card_auto = _card_for(app, sid, r_auto['approvalId'])
        await app.dispatch('computers.handoff.cancel', {'sessionId': sid, 'requestId': 'bh-auto-cold', 'expectedRequestHash': card_auto['requestHash']}, origin='ui')

        # Disconnected saved selection MUST NOT silently fall back to link mode (Astra #4)!
        app.state['computerSelections'][sid] = {'deviceId': 'dev-gone', 'explicit': True}
        r_gone = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Disconnected sel', 'requestId': 'bh-gone-1'},
            origin='agent',
            caller_session_id=sid,
        )
        assert r_gone['result']['state'] == 'unavailable'
        assert r_gone['result']['mode'] == 'component'

        # Link mode refused when a computer is explicitly selected for the conversation (Astra #4)!
        app.state['computerSelections'][sid] = {'deviceId': 'dev-ready', 'explicit': True}
        with pytest.raises(AppError) as e_link:
            await app.dispatch(
                'computers.handoff.request',
                {'sessionId': sid, 'url': 'https://slack.com/signin', 'purpose': 'Link while selected', 'mode': 'link', 'requestId': 'bh-link-inelig'},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_link.value.code == 'link_mode_ineligible'
        app.state['computerSelections'].pop(sid, None)

        # Headless & unadvertised return truthful 'unavailable'
        r_head = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-headless', 'url': 'https://slack.com/signin', 'purpose': 'Sign in', 'mode': 'component', 'requestId': 'bh-head-1'},
            origin='agent',
            caller_session_id=sid,
        )
        assert r_head['result']['state'] == 'unavailable'

        r_nocap = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-no-cap', 'url': 'https://slack.com/signin', 'purpose': 'Sign in', 'mode': 'component', 'requestId': 'bh-nocap-1'},
            origin='agent',
            caller_session_id=sid,
        )
        assert r_nocap['result']['state'] == 'unavailable'

        # Remote computer rejects loopback destination!
        with pytest.raises(AppError) as e_remote_lb:
            await app.dispatch(
                'computers.handoff.request',
                {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'http://127.0.0.1:8080/setup', 'purpose': 'Local', 'mode': 'component', 'requestId': 'bh-lb-1'},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_remote_lb.value.code == 'loopback_handoff_rejected'

        # B2 + B3: Concurrent double Continue sends ONLY ONE start, and Cancel mid-start settles as 'unknown' + sends late cancel!
        start_entered = asyncio.Event()
        release_start = asyncio.Event()
        comp_calls: list[tuple[str, str, dict[str, Any]]] = []
        comp_status_response: dict[str, Any] = {'state': 'active'}

        async def _fake_call(identity: str, method: str, params: dict[str, Any] | None = None, **_kw):
            comp_calls.append((identity, method, dict(params or {})))
            if method == 'browser.handoff.start':
                if params and params.get('request_id') == 'bh-race-1':
                    start_entered.set()
                    await release_start.wait()
                    return {'structuredContent': {'handoff_id': 'reach-race-42', 'state': 'active'}}
                if params and params.get('request_id') == 'bh-err-1':
                    raise RuntimeError('Failed to open https://slack.com/secret-path?x=LEAKME')
                return {'structuredContent': {'handoff_id': 'reach-h-42', 'state': 'active', 'target': {'kind': 'browser', 'id': 'tab-99'}}}
            if method == 'browser.handoff.status':
                return {'structuredContent': dict(comp_status_response)}
            if method in {'browser.handoff.cancel', 'browser.handoff.complete'}:
                return {'structuredContent': {'ok': True}}
            return {'structuredContent': {'targets': [{'kind': 'browser', 'id': 'tab-99', 'url': 'https://slack.com/cb?code=LEAK'}]}}

        monkeypatch.setattr(app.computers, 'call', _fake_call)

        req_race = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'https://slack.com/signin', 'purpose': 'Race test', 'mode': 'component', 'requestId': 'bh-race-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card_race = _card_for(app, sid, req_race['approvalId'])

        t1 = asyncio.create_task(app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-race-1', 'expectedRequestHash': card_race['requestHash']},
            origin='ui',
        ))
        await start_entered.wait()
        # Second concurrent Continue MUST fail with 409 (zero duplicate browser.handoff.start)!
        with pytest.raises(AppError) as e_dup_cont:
            await app.dispatch(
                'computers.handoff.continue',
                {'sessionId': sid, 'requestId': 'bh-race-1', 'expectedRequestHash': card_race['requestHash']},
                origin='ui',
            )
        assert e_dup_cont.value.code == 'browser_handoff_not_pending'
        assert sum(1 for c in comp_calls if c[1] == 'browser.handoff.start') == 1

        # Cancel while start is in flight -> settles as 'unknown', and once start returns, dispatches late browser.handoff.cancel!
        c_mid = await app.dispatch(
            'computers.handoff.cancel',
            {'sessionId': sid, 'requestId': 'bh-race-1', 'expectedRequestHash': card_race['requestHash']},
            origin='ui',
        )
        assert c_mid['result']['state'] == 'unknown'
        release_start.set()
        res_t1 = await t1
        assert res_t1['result']['state'] == 'unknown'
        assert any(c[1] == 'browser.handoff.cancel' and c[2].get('handoff_id') == 'reach-race-42' for c in comp_calls)

        # B4: Component start error quoting full URL MUST NEVER leak URL text into card or SQLite!
        req_err = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'https://slack.com/secret-path?x=ok', 'purpose': 'Err test', 'mode': 'component', 'requestId': 'bh-err-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card_err = _card_for(app, sid, req_err['approvalId'])
        r_err = await app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-err-1', 'expectedRequestHash': card_err['requestHash']},
            origin='ui',
        )
        assert r_err['result']['state'] == 'unknown'
        assert card_err.get('resolutionReason') == 'component_dispatch_failed'
        assert 'LEAKME' not in json.dumps(card_err)
        assert 'secret-path' not in json.dumps(card_err)

        # B6 + Astra #3: targets blocked, agent interrupt blocked, request-bound return-origin auto-completion!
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
        card = _card_for(app, sid, req['approvalId'])
        cont = await app.dispatch(
            'computers.handoff.continue',
            {'sessionId': sid, 'requestId': 'bh-comp-1', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert cont['result']['state'] == 'active'

        # B6: computers.targets MUST be blocked while handoff is active (never leaks tab URL/OAuth code!)
        with pytest.raises(AppError) as e_tgt:
            await app.computers.dispatch('computers.targets', {'sessionId': sid, 'deviceId': 'dev-ready'}, 'agent', sid)
        assert e_tgt.value.code == 'handoff_observation_blocked'

        # Agent-origin computers.interrupt MUST NOT cancel the active handoff or lift observation blocking!
        await app.computers.dispatch('computers.interrupt', {'sessionId': sid}, 'agent', sid)
        assert app.browser_handoff.is_observation_blocked(sid, 'dev-ready') is True

        # Unidentified or CONFLICTING status responses (including conflicting snake/camelCase aliases!) MUST be ignored!
        for bad_payload in (
            {'request_id': 'other-req', 'state': 'completed', 'return_origin': 'https://app.slack.com'},
            {'request_id': 'bh-comp-1', 'handoff_id': 'wrong-hid', 'state': 'completed', 'return_origin': 'https://app.slack.com'},
            {'request_id': 'wrong-req', 'handoff_id': 'reach-h-42', 'state': 'completed', 'return_origin': 'https://app.slack.com'},
            {'request_id': 'bh-comp-1', 'requestId': 'other-req', 'state': 'completed', 'return_origin': 'https://app.slack.com'},
            {'handoff_id': 'reach-h-42', 'handoffId': 'other-hid', 'state': 'completed', 'return_origin': 'https://app.slack.com'},
            {'state': 'completed', 'return_origin': 'https://app.slack.com'},
        ):
            comp_status_response.clear()
            comp_status_response.update(bad_payload)
            st_ign = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-comp-1'}, origin='agent', caller_session_id=sid)
            assert st_ign['result']['state'] == 'active', bad_payload

        # Request-bound matching return_origin completes automatically!
        comp_status_response.clear()
        comp_status_response.update({'request_id': 'bh-comp-1', 'handoff_id': 'reach-h-42', 'state': 'completed', 'return_origin': 'https://app.slack.com'})
        st_ok = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-comp-1'}, origin='agent', caller_session_id=sid)
        assert st_ok['result']['state'] == 'completed'
        assert app.browser_handoff.is_observation_blocked(sid, 'dev-ready') is False

        # Astra #2: Lazy expiry via status BEFORE timer fires MUST still notify component with browser.handoff.cancel!
        req_exp = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'https://slack.com/signin', 'purpose': 'Lazy expiry', 'mode': 'component', 'requestId': 'bh-lazy-exp'},
            origin='agent',
            caller_session_id=sid,
        )
        card_exp = _card_for(app, sid, req_exp['approvalId'])
        await app.dispatch('computers.handoff.continue', {'sessionId': sid, 'requestId': 'bh-lazy-exp', 'expectedRequestHash': card_exp['requestHash']}, origin='ui')
        # Force record past expiresAt before the 10-minute timer fires
        app.browser_handoff._records['bh-lazy-exp']['expiresAt'] = app.browser_handoff._now() - 1.0
        st_exp = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-lazy-exp'}, origin='agent', caller_session_id=sid)
        assert st_exp['result']['state'] == 'expired'
        await asyncio.sleep(0.05)  # allow scheduled best-effort cancel task to run
        assert any(c[1] == 'browser.handoff.cancel' and c[2].get('request_id') == 'bh-lazy-exp' for c in comp_calls)

        # Without expectedReturnOrigin, component 'completed' does NOT auto-complete -> requires explicit human Done (which notifies component!)
        req_nodest = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'https://slack.com/signin', 'purpose': 'Manual done', 'mode': 'component', 'requestId': 'bh-nodest-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card_nd = _card_for(app, sid, req_nodest['approvalId'])
        await app.dispatch('computers.handoff.continue', {'sessionId': sid, 'requestId': 'bh-nodest-1', 'expectedRequestHash': card_nd['requestHash']}, origin='ui')
        comp_status_response.clear()
        comp_status_response.update({'request_id': 'bh-nodest-1', 'state': 'completed'})
        st_nd = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-nodest-1'}, origin='agent', caller_session_id=sid)
        assert st_nd['result']['state'] == 'active'
        done_nd = await app.dispatch('computers.handoff.complete', {'sessionId': sid, 'requestId': 'bh-nodest-1', 'expectedRequestHash': card_nd['requestHash']}, origin='ui')
        assert done_nd['result']['state'] == 'completed'
        assert any(c[1] == 'browser.handoff.complete' and c[2].get('request_id') == 'bh-nodest-1' for c in comp_calls)

        # Owner-origin computers.interrupt cancels active handoff cleanly!
        req_int = await app.dispatch(
            'computers.handoff.request',
            {'sessionId': sid, 'deviceId': 'dev-ready', 'url': 'https://slack.com/signin', 'purpose': 'UI interrupt', 'mode': 'component', 'requestId': 'bh-int-1'},
            origin='agent',
            caller_session_id=sid,
        )
        card_int = _card_for(app, sid, req_int['approvalId'])
        await app.dispatch('computers.handoff.continue', {'sessionId': sid, 'requestId': 'bh-int-1', 'expectedRequestHash': card_int['requestHash']}, origin='ui')
        inter = await app.computers.interrupt(sid, origin='ui')
        assert inter['state'] == 'interrupted'
        st_int = await app.dispatch('computers.handoff.status', {'sessionId': sid, 'requestId': 'bh-int-1'}, origin='ui')
        assert st_int['result']['state'] == 'cancelled'
    finally:
        await app.close()
