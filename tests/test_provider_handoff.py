"""Tests for U-5: consent-scoped one-time static API key handoff (LH5–LH7)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest
import yaml

from amplifier_web.errors import AppError
from amplifier_web.provider_handoff import APPROVAL_PREFIX
from amplifier_web.service import ACTION_POLICIES, AppService

CANARY_OPENAI_KEY = 'sk-canary-u5-handoff-9f8e7d6c5b4a3210'
CANARY_ANTHROPIC_KEY = 'sk-ant-canary-u5-ambient-112233445566'
CANARY_COPILOT_TOKEN = 'gho_canary_copilot_should_never_export'


def _make_target(base: Path, kind: str, slug: str, *, with_vigil_cli: bool = False, existing_secret: tuple[str, str, int] | None = None):
    kind_dir = base / kind
    kind_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(kind_dir, 0o700)
    home = kind_dir / slug
    home.mkdir(mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)
    secrets_dir = home / 'secrets'
    secrets_dir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(secrets_dir, 0o700)
    if kind == 'vigil':
        (home / 'vigil.toml').write_text('schema = 1\n', encoding='utf-8')
        os.chmod(home / 'vigil.toml', 0o600)
    else:
        (home / 'config.json').write_text(json.dumps({'revision': 1, 'config': {'name': slug}}), encoding='utf-8')
        os.chmod(home / 'config.json', 0o600)
    (secrets_dir / 'unrelated-secret').write_text('keep-intact', encoding='utf-8')
    os.chmod(secrets_dir / 'unrelated-secret', 0o600)
    if existing_secret is not None:
        sec_name, sec_val, mode = existing_secret
        p = secrets_dir / sec_name
        p.write_text(sec_val, encoding='utf-8')
        os.chmod(p, mode)
    cli_log = None
    if with_vigil_cli and kind == 'vigil':
        bin_dir = home / 'venv' / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(home / 'venv', 0o700)
        os.chmod(bin_dir, 0o700)
        cli_log = home / 'cli-argv.json'
        cli_path = bin_dir / 'vigil'
        cli_path.write_text(
            f'#!{sys.executable}\n'
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'args = sys.argv[1:]\n'
            'home = Path(args[args.index("--home") + 1])\n'
            'name = args[-1]\n'
            'data = sys.stdin.buffer.read()\n'
            f'Path({str(cli_log)!r}).write_text(json.dumps({{"argv": sys.argv, "env_keys": sorted(os.environ.keys())}}))\n'
            'target = home / "secrets" / name\n'
            'target.write_bytes(data)\n'
            'os.chmod(target, 0o600)\n',
            encoding='utf-8',
        )
        os.chmod(cli_path, 0o700)
    return home, secrets_dir, cli_log


def _assert_zero_canary_leakage(app: AppService, sid: str, payloads: list, canary: str) -> None:
    for item in payloads:
        assert canary not in json.dumps(item, default=str)
    session = app._session(sid, hydrate=False)
    assert canary not in json.dumps(session, default=str)
    for (table,) in app.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for row in app.db.execute(f'SELECT * FROM "{table}"').fetchall():
            assert canary not in json.dumps(row, default=str), f'Canary leaked in SQLite table {table}!'


@pytest.fixture
async def handoff_env(tmp_path, monkeypatch):
    amp_home = tmp_path / 'amp-home'
    amp_home.mkdir(mode=0o700)
    os.chmod(amp_home, 0o700)
    monkeypatch.setenv('AMPLIFIER_HOME', str(amp_home))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path / 'web-home'))
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)

    # Configure keys.env with static OpenAI key; ambient env with Anthropic key + Copilot token.
    keys_env = amp_home / 'keys.env'
    keys_env.write_text(f'OPENAI_API_KEY="{CANARY_OPENAI_KEY}"\n', encoding='utf-8')
    os.chmod(keys_env, 0o600)
    monkeypatch.setenv('ANTHROPIC_API_KEY', CANARY_ANTHROPIC_KEY)
    monkeypatch.setenv('GITHUB_TOKEN', CANARY_COPILOT_TOKEN)

    settings = {
        'config': {
            'providers': [
                {'id': 'openai-main', 'module': 'provider-openai', 'label': 'OpenAI Personal', 'config': {'api_key': '${OPENAI_API_KEY}'}},
                {'id': 'anthropic-env', 'module': 'provider-anthropic', 'label': 'Anthropic Ambient', 'config': {'api_key': '${ANTHROPIC_API_KEY}'}},
                {'id': 'chatgpt-oauth', 'module': 'provider-openai-chatgpt', 'label': 'ChatGPT Plan', 'config': {}},
                {'id': 'copilot-main', 'module': 'provider-github-copilot', 'label': 'GitHub Copilot', 'config': {}},
                {'id': 'openai-disabled', 'module': 'provider-openai', 'label': 'Disabled OpenAI', 'enabled': False, 'config': {'api_key': '${OPENAI_API_KEY}'}},
            ]
        }
    }
    (amp_home / 'settings.yaml').write_text(yaml.safe_dump(settings), encoding='utf-8')

    xdg_data = tmp_path / 'xdg-data'
    xdg_data.mkdir(mode=0o700)
    os.chmod(xdg_data, 0o700)

    clock_val = [1_800_000_000.0]
    app = AppService(tmp_path / 'app-data', workspace=tmp_path)
    app.provider_handoff.data_home = xdg_data
    app.provider_handoff.clock = lambda: clock_val[0]
    await app.dispatch('session.create', {})
    sid = app.state['selectedSessionId']
    yield app, sid, xdg_data, amp_home, clock_val
    await app.close()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_vigil_stdin_and_agent_instance_private_file_handoff_zero_canary_leakage_and_zero_coupling(handoff_env):
    app, sid, xdg_data, _, _ = handoff_env
    assert ACTION_POLICIES['providerHandoff.request']['access'] == 'domain_authoritative'
    assert ACTION_POLICIES['providerHandoff.status']['access'] == 'peer_read'

    vigil_home, vigil_secrets, cli_log = _make_target(xdg_data, 'vigil', 'clu', with_vigil_cli=True)
    ai_home, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')

    # 1) Vigil via target-owned stdin-command seam.
    req1 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:clu', 'preferredProvider': 'openai', 'purpose': 'Configure CLU model key', 'requestId': 'req-vigil-1'},
        origin='agent',
        caller_session_id=sid,
    )
    assert req1['result'] == {
        'requestId': 'req-vigil-1',
        'state': 'pending_approval',
        'providerLabel': None,
        'target': 'vigil:clu',
        'deliveryMode': 'stdin-command',
    }
    card = next(c for c in app._session(sid)['approvals'] if c['id'] == APPROVAL_PREFIX + 'req-vigil-1')
    assert card['prompt'].startswith('Provided by the assistant:')
    assert [opt['optionId'] for opt in card['eligibleConnections']] == ['openai-main']
    ineligible_by_id = {row['optionId']: row['reason'] for row in card['ineligibleConnections']}
    assert ineligible_by_id['chatgpt-oauth'] == 'Not shareable; sign in directly inside Vigil (clu).'
    assert 'not shareable' in ineligible_by_id['copilot-main'].lower()
    assert 'ambient' in ineligible_by_id['anthropic-env'].lower()

    approved1 = await app.dispatch(
        'approval.respond',
        {
            'sessionId': sid,
            'id': card['id'],
            'decision': 'allow',
            'optionId': 'openai-main',
            'expectedRequestHash': req1['requestHash'],
        },
        origin='ui',
        command_id='decide-vigil-1',
    )
    assert approved1['result'] == {
        'requestId': 'req-vigil-1',
        'state': 'granted',
        'providerLabel': 'OpenAI Personal',
        'target': 'vigil:clu',
        'deliveryMode': 'stdin-command',
    }
    written = vigil_secrets / 'model-key'
    assert written.read_text(encoding='utf-8') == CANARY_OPENAI_KEY
    assert stat.S_IMODE(os.lstat(written).st_mode) == 0o600
    assert (vigil_secrets / 'unrelated-secret').read_text(encoding='utf-8') == 'keep-intact'
    cli_evidence = json.loads(cli_log.read_text(encoding='utf-8'))
    assert CANARY_OPENAI_KEY not in json.dumps(cli_evidence)

    # 2) Agent Instance via private-file (dir_fd + O_NOFOLLOW, 0600) seam.
    req2 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'secretName': 'openai-key', 'requestId': 'req-ai-1'},
        origin='agent',
        caller_session_id=sid,
    )
    approved2 = await app.dispatch(
        'approval.respond',
        {
            'sessionId': sid,
            'id': APPROVAL_PREFIX + 'req-ai-1',
            'decision': 'allow',
            'optionId': 'openai-main',
            'expectedRequestHash': req2['requestHash'],
        },
        origin='ui',
        command_id='decide-ai-1',
    )
    assert approved2['result'] == {
        'requestId': 'req-ai-1',
        'state': 'granted',
        'providerLabel': 'OpenAI Personal',
        'target': 'agent-instance:clu',
        'deliveryMode': 'private-file',
    }
    ai_key = ai_secrets / 'openai-key'
    assert ai_key.read_text(encoding='utf-8') == CANARY_OPENAI_KEY
    assert stat.S_IMODE(os.lstat(ai_key).st_mode) == 0o600
    assert (ai_home / 'config.json').exists()
    assert (ai_secrets / 'unrelated-secret').read_text(encoding='utf-8') == 'keep-intact'

    # 3) Zero canary leakage anywhere in responses, approvals, transcripts, or SQLite.
    _assert_zero_canary_leakage(app, sid, [req1, approved1, req2, approved2], CANARY_OPENAI_KEY)

    # 4) Stopping Amplifier has zero effect on the independent target secret files.
    await app.close()
    assert written.read_text(encoding='utf-8') == CANARY_OPENAI_KEY
    assert ai_key.read_text(encoding='utf-8') == CANARY_OPENAI_KEY


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_full_access_fence_owner_only_mandatory_hash_expiry_and_restart(handoff_env):
    app, sid, xdg_data, _, clock_val = handoff_env
    _make_target(xdg_data, 'agent-instance', 'clu')

    # Even under Full access, providerHandoff.request MUST stay pending_approval (never auto-approved).
    snap = app.access_mode.snapshot(app._session(sid, hydrate=False))
    await app.dispatch(
        'access.set',
        {'sessionId': sid, 'scope': 'session', 'mode': 'full', 'expectedRevision': snap['revision']},
        origin='ui',
    )
    assert app.access_mode.full(app._session(sid, hydrate=False)) is True
    req = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-full-1'},
        origin='agent',
        caller_session_id=sid,
    )
    assert req['result']['state'] == 'pending_approval'

    # Agent cannot answer approval.respond (403).
    with pytest.raises(AppError) as err:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req['requestHash']},
            origin='agent',
            caller_session_id=sid,
        )
    assert err.value.status == 403

    # Missing expectedRequestHash is rejected (409).
    with pytest.raises(AppError) as err:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main'},
            origin='ui',
        )
    assert err.value.code == 'request_hash_required'

    # Mismatched expectedRequestHash is rejected (409).
    with pytest.raises(AppError) as err:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': '0' * 64},
            origin='ui',
        )
    assert err.value.code == 'request_hash_mismatch'

    # Attempting to pick OAuth/Copilot/disabled optionId is rejected.
    for bad_opt in ('chatgpt-oauth', 'copilot-main', 'openai-disabled', 'anthropic-env'):
        with pytest.raises(AppError) as err:
            await app.dispatch(
                'approval.respond',
                {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': bad_opt, 'expectedRequestHash': req['requestHash']},
                origin='ui',
            )
        assert err.value.code == 'provider_option_required'

    # Advance past 15-minute TTL -> approval expires without writing.
    clock_val[0] += 901
    with pytest.raises(AppError) as err:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req['requestHash']},
            origin='ui',
        )
    assert err.value.code == 'handoff_expired'
    assert not (xdg_data / 'agent-instance' / 'clu' / 'secrets' / 'model-key').exists()

    # Pending handoff expires cleanly on host restart and is never replayed.
    req2 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-restart-1'},
        origin='agent',
        caller_session_id=sid,
    )
    app_dir = app.data_dir
    await app.close()
    restarted = AppService(app_dir, workspace=app_dir.parent)
    try:
        status = await restarted.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-restart-1'}, origin='agent', caller_session_id=sid)
        assert status['result']['state'] == 'failed'
        with pytest.raises(AppError) as err:
            await restarted.dispatch(
                'approval.respond',
                {'sessionId': sid, 'id': req2['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req2['requestHash']},
                origin='ui',
            )
        assert err.value.code == 'handoff_not_pending'
    finally:
        await restarted.close()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_target_validation_symlinks_permissions_replacement_and_ambient_opt_in(handoff_env):
    app, sid, xdg_data, _, _ = handoff_env

    # Arbitrary paths, traversal, and unregistered target kinds are refused.
    for bad_target in ('/etc/passwd', '~/.ssh/authorized_keys', 'vigil:../escape', 'other:clu', 'vigil:clu/sub'):
        with pytest.raises(AppError) as err:
            await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': bad_target}, origin='agent', caller_session_id=sid)
        assert err.value.code == 'invalid_handoff_target'

    # Symlinked secrets dir is refused.
    home, secrets_dir, _ = _make_target(xdg_data, 'agent-instance', 'symtest')
    real_other = xdg_data / 'outside'
    real_other.mkdir(mode=0o700)
    (secrets_dir / 'unrelated-secret').unlink()
    secrets_dir.rmdir()
    secrets_dir.symlink_to(real_other)
    with pytest.raises(AppError) as err:
        await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': 'agent-instance:symtest'}, origin='agent', caller_session_id=sid)
    assert err.value.code == 'unsafe_target_path'

    # Group-writable target home is refused.
    bad_home, _, _ = _make_target(xdg_data, 'agent-instance', 'broadperm')
    os.chmod(bad_home, 0o770)
    with pytest.raises(AppError) as err:
        await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': 'agent-instance:broadperm'}, origin='agent', caller_session_id=sid)
    assert err.value.code == 'unsafe_target_path'

    # Existing 0600 secret sets replacesExisting=True on the consent card, and allowAmbientEnv opts in static ambient key.
    _, rep_secrets, _ = _make_target(xdg_data, 'agent-instance', 'replace', existing_secret=('model-key', 'old-key', 0o600))
    req = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:replace', 'allowAmbientEnv': True, 'requestId': 'req-replace-1'},
        origin='agent',
        caller_session_id=sid,
    )
    card = next(c for c in app._session(sid)['approvals'] if c['id'] == req['approvalId'])
    assert card['details']['Replaces existing secret'] == 'Yes'
    assert 'anthropic-env' in {opt['optionId'] for opt in card['eligibleConnections']}
    # Even with allowAmbientEnv=True, Copilot and ChatGPT OAuth remain ineligible.
    assert 'copilot-main' not in {opt['optionId'] for opt in card['eligibleConnections']}
    assert 'chatgpt-oauth' not in {opt['optionId'] for opt in card['eligibleConnections']}

    res = await app.dispatch(
        'approval.respond',
        {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'anthropic-env', 'expectedRequestHash': req['requestHash']},
        origin='ui',
    )
    assert res['result']['state'] == 'granted'
    assert (rep_secrets / 'model-key').read_text(encoding='utf-8') == CANARY_ANTHROPIC_KEY
    _assert_zero_canary_leakage(app, sid, [req, res], CANARY_ANTHROPIC_KEY)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_decline_idempotency_and_windows_unavailable(handoff_env, monkeypatch):
    app, sid, xdg_data, _, _ = handoff_env
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')

    req1 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-decline-1'},
        origin='agent',
        caller_session_id=sid,
    )
    dec = await app.dispatch(
        'approval.respond',
        {'sessionId': sid, 'id': req1['approvalId'], 'decision': 'deny', 'expectedRequestHash': req1['requestHash']},
        origin='ui',
    )
    assert dec['result']['state'] == 'declined'
    assert not (ai_secrets / 'model-key').exists()

    retry_same = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-decline-1'},
        origin='agent',
        caller_session_id=sid,
    )
    assert retry_same['duplicate'] is True
    assert retry_same['result']['state'] == 'declined'

    with pytest.raises(AppError) as err:
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'secretName': 'other-key', 'requestId': 'req-decline-1'},
            origin='agent',
            caller_session_id=sid,
        )
    assert err.value.code == 'handoff_request_conflict'

    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff.is_windows_platform', lambda: True)
        win_res = await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-win-1'},
            origin='agent',
            caller_session_id=sid,
        )
    assert win_res['result'] == {
        'requestId': 'req-win-1',
        'state': 'unavailable',
        'providerLabel': None,
        'target': 'agent-instance:clu',
        'deliveryMode': None,
    }


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_pre_commit_cleanup_post_commit_unknown_and_cli_timeout_unknown(handoff_env, monkeypatch):
    app, sid, xdg_data, _, _ = handoff_env
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')
    _make_target(xdg_data, 'vigil', 'clu', with_vigil_cli=True)

    # 1) Pre-commit failure cleans up temp file and records truthful 'failed'.
    req2 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-precommit-fail'},
        origin='agent',
        caller_session_id=sid,
    )
    orig_replace = os.replace

    def fail_target_replace(*a, **k):
        if 'src_dir_fd' in k:
            raise OSError('simulated replace error')
        return orig_replace(*a, **k)

    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff_targets.os.replace', fail_target_replace)
        failed = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req2['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req2['requestHash']},
            origin='ui',
        )
    assert failed['result']['state'] == 'failed'
    assert [p.name for p in ai_secrets.iterdir() if p.name.startswith('.handoff-')] == []
    assert not (ai_secrets / 'model-key').exists()

    # 2) Post-commit SQLite failure records truthful 'unknown'.
    req3 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-postcommit-unknown'},
        origin='agent',
        caller_session_id=sid,
    )
    real_db = app.db

    class FailingCommitDB:
        def __getattr__(self, name):
            return getattr(real_db, name)

        def commit(self):
            raise RuntimeError('sqlite commit failed after target rename')

    app.db = FailingCommitDB()
    try:
        unk = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req3['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req3['requestHash']},
            origin='ui',
        )
    finally:
        app.db = real_db
    assert unk['result']['state'] == 'unknown'
    assert (ai_secrets / 'model-key').read_text(encoding='utf-8') == CANARY_OPENAI_KEY

    # 3) Vigil CLI timeout records truthful 'unknown'.
    req4 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:clu', 'requestId': 'req-timeout-unknown'},
        origin='agent',
        caller_session_id=sid,
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            'amplifier_web.provider_handoff_targets.subprocess.run',
            lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(['vigil'], 15)),
        )
        timed_out = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req4['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req4['requestHash']},
            origin='ui',
        )
    assert timed_out['result']['state'] == 'unknown'
