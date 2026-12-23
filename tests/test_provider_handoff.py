"""Acceptance tests for U-5 consent-scoped one-time static API key handoff (LH5-LH7)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from amplifier_web.errors import AppError
from amplifier_web.provider_handoff import APPROVAL_PREFIX, HANDOFF_RECORD_KIND, HANDOFF_TTL_SECONDS
from amplifier_web.provider_handoff_targets import make_temp_filename
from amplifier_web.service import AppService

CANARY_OPENAI = 'sk-canary-openai-99887766554433221100'
CANARY_ANTHROPIC = 'sk-ant-canary-11223344556677889900'
CANARY_AMBIENT = 'sk-canary-ambient-aabbccddeeff1122'
CANARY_GITHUB = 'ghp_canary_copilot_secret_001122334455'
CANARY_GEMINI_KEYFILE = 'AIzaCanaryKeyfile9876543210'
CANARY_GOOGLE_AMBIENT = 'AIzaCanaryAmbient1111222233'


def _write_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        os.chmod(path, 0o700)


def _make_target(
    xdg_data: Path,
    kind: str,
    slug: str,
    *,
    with_vigil_cli: bool = False,
    cli_mode: str = 'ok',
    existing_secret: str | None = None,
) -> tuple[Path, Path, Path | None]:
    sub = 'vigil' if kind == 'vigil' else 'agent-instance'
    _write_private_dir(xdg_data / sub)
    home = xdg_data / sub / slug
    _write_private_dir(home)
    secrets = home / 'secrets'
    _write_private_dir(secrets)
    if kind == 'vigil':
        (home / 'vigil.toml').write_text('[vigil]\nname = "test"\n', encoding='utf-8')
        secret_name = 'model-key'
    else:
        (home / 'install.json').write_text('{"kind":"agent-instance"}\n', encoding='utf-8')
        secret_name = 'native-model-key'
    if existing_secret is not None:
        p = secrets / secret_name
        p.write_text(existing_secret + '\n', encoding='utf-8')
        if os.name != 'nt':
            os.chmod(p, 0o600)

    cli_log: Path | None = None
    if with_vigil_cli:
        venv_bin = home / 'venv' / 'bin'
        _write_private_dir(home / 'venv')
        _write_private_dir(venv_bin)
        cli = venv_bin / 'vigil'
        cli_log = home / 'cli-invocations.json'
        if cli_mode == 'timeout':
            body = f'#!{sys.executable}\nimport time\ntime.sleep(5)\n'
        elif cli_mode == 'slow':
            body = (
                f'#!{sys.executable}\n'
                'import json, os, pathlib, sys, time\n'
                'time.sleep(0.35)\n'
                'val = sys.stdin.read()\n'
                'home = pathlib.Path(sys.argv[sys.argv.index("--home") + 1])\n'
                'sec = sys.argv[-1]\n'
                'dest = home / "secrets" / sec\n'
                'dest.write_text(val, encoding="utf-8")\n'
                'os.chmod(dest, 0o600)\n'
            )
        elif cli_mode == 'fail':
            body = f'#!{sys.executable}\nimport sys\nsys.exit(2)\n'
        else:
            body = (
                f'#!{sys.executable}\n'
                'import json, os, pathlib, sys\n'
                'val = sys.stdin.read()\n'
                'home = pathlib.Path(sys.argv[sys.argv.index("--home") + 1])\n'
                'sec = sys.argv[-1]\n'
                'dest = home / "secrets" / sec\n'
                'dest.write_text(val, encoding="utf-8")\n'
                'os.chmod(dest, 0o600)\n'
                'log = home / "cli-invocations.json"\n'
                'log.write_text(json.dumps({"argv": sys.argv, "env_keys": sorted(os.environ.keys())}), encoding="utf-8")\n'
            )
        cli.write_text(body, encoding='utf-8')
        os.chmod(cli, 0o700)
    return home, secrets, cli_log


def _assert_no_canaries(app: AppService, extra_objs: list[object]) -> None:
    canaries = [CANARY_OPENAI, CANARY_ANTHROPIC, CANARY_AMBIENT, CANARY_GITHUB, CANARY_GEMINI_KEYFILE, CANARY_GOOGLE_AMBIENT]
    haystacks = [json.dumps(extra_objs, default=str), json.dumps(app.state, default=str)]
    for table in ('shell_records', 'sessions', 'commands'):
        try:
            rows = app.db.execute(f'SELECT * FROM {table}').fetchall()
            haystacks.append(json.dumps([tuple(r) for r in rows], default=str))
        except Exception:
            pass
    combined = '\n'.join(haystacks)
    for secret in canaries:
        assert secret not in combined, f'Canary secret leaked into non-target state: {secret}'


def _write_user_settings(amp_home: Path, settings_yaml: str, keys_env: str) -> None:
    amp_home.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        os.chmod(amp_home, 0o700)
    (amp_home / 'settings.yaml').write_text(settings_yaml, encoding='utf-8')
    keys_file = amp_home / 'keys.env'
    keys_file.write_text(keys_env, encoding='utf-8')
    if os.name != 'nt':
        os.chmod(keys_file, 0o600)


DEFAULT_SETTINGS_YAML = """config:
  providers:
    - id: openai-main
      module: provider-openai
      label: OpenAI Personal
      config:
        api_key: "${OPENAI_API_KEY}"
    - id: anthropic-ambient
      module: provider-anthropic
      label: Anthropic Ambient
      config:
        api_key: "${ANTHROPIC_API_KEY}"
    - id: gemini-main
      module: provider-gemini
      label: Gemini Keyfile
      config:
        api_key: "${GEMINI_API_KEY}"
    - id: chatgpt-oauth
      module: provider-chatgpt-oauth
      label: ChatGPT Plus
      config: {}
    - id: copilot-main
      module: provider-github-copilot
      label: GitHub Copilot
      config: {}
    - id: sneaky-chat-completions
      module: provider-chat-completions
      label: Sneaky Custom
      config:
        api_key: "${GITHUB_TOKEN}"
    - id: sneaky-composite
      module: provider-openai
      label: Sneaky Composite
      config:
        api_key: "${OPENAI_FALLBACK:-default}"
    - id: disabled-openai
      module: provider-openai
      label: Disabled OpenAI
      enabled: false
      config:
        api_key: "${OPENAI_API_KEY}"
"""

DEFAULT_KEYS_ENV = (
    f'OPENAI_API_KEY="{CANARY_OPENAI}"\n'
    f'GEMINI_API_KEY="{CANARY_GEMINI_KEYFILE}"\n'
)


@pytest.fixture
async def handoff_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if os.name != 'nt':
        # Ensure tmp_path itself is 0700 so full-ancestor check passes cleanly.
        os.chmod(tmp_path, 0o700)
    xdg_data = tmp_path / 'xdg-data'
    _write_private_dir(xdg_data)
    amp_home = tmp_path / 'amp-home'
    _write_user_settings(amp_home, DEFAULT_SETTINGS_YAML, DEFAULT_KEYS_ENV)

    monkeypatch.setenv('XDG_DATA_HOME', str(xdg_data))
    monkeypatch.setenv('AMPLIFIER_HOME', str(amp_home))
    monkeypatch.setenv('ANTHROPIC_API_KEY', CANARY_AMBIENT)
    monkeypatch.setenv('GITHUB_TOKEN', CANARY_GITHUB)
    monkeypatch.setenv('GOOGLE_API_KEY', CANARY_GOOGLE_AMBIENT)
    monkeypatch.setenv('OPENAI_FALLBACK', CANARY_AMBIENT)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)

    # Plant an untrusted workspace settings file that MUST be ignored.
    ws = tmp_path / 'workspace'
    (ws / '.amplifier').mkdir(parents=True, exist_ok=True)
    (ws / '.amplifier' / 'settings.yaml').write_text(
        'config:\n  providers:\n    - id: ws-injected\n      module: provider-openai\n'
        '      label: Fake Workspace OpenAI\n      config:\n        api_key: "sk-workspace-fake-00001111"\n',
        encoding='utf-8',
    )

    clock = [1_800_000_000.0]
    app = AppService(tmp_path / 'app-data', workspace=ws)
    monkeypatch.setattr(app.provider_handoff, '_now', lambda: clock[0])
    created = await app.dispatch('session.create', {'title': 'Handoff Test'})
    sid = created['state']['selectedSessionId']
    yield app, sid, xdg_data, amp_home, clock
    await app.close()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_vigil_stdin_and_agent_instance_private_file_zero_leakage(handoff_env):
    app, sid, xdg_data, _, _ = handoff_env
    _, vigil_secrets, cli_log = _make_target(xdg_data, 'vigil', 'clu', with_vigil_cli=True)
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'instance-20260419T120000-1')
    (ai_secrets / 'control-token').write_text('admin-token-must-survive\n', encoding='utf-8')
    os.chmod(ai_secrets / 'control-token', 0o600)

    # 1) Vigil stdin-command handoff -> fixed secret name 'model-key'
    req = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:clu', 'requestId': 'req-vigil-1'},
        origin='agent',
        caller_session_id=sid,
    )
    assert req['accepted'] is True
    assert req['result']['state'] == 'pending_approval'
    assert req['result']['deliveryMode'] == 'stdin-command'

    session = app._session(sid)
    card = next(a for a in session['approvals'] if a['id'] == req['approvalId'])
    assert card['requiresHuman'] is True
    assert card['handoff']['secretName'] == 'model-key'
    assert card['handoff']['deliveryMode'] == 'stdin-command'
    assert card['handoff']['replacesExisting'] is False

    # Verify eligible vs ineligible filtering & preview accuracy (no Google ambient mismatch, no workspace injection)
    option_ids = [o['optionId'] for o in card['handoff']['options']]
    assert option_ids == ['openai-main', 'gemini-main']
    assert 'ws-injected' not in option_ids
    gemini_opt = next(o for o in card['handoff']['options'] if o['optionId'] == 'gemini-main')
    assert gemini_opt['preview'] == f'••••{CANARY_GEMINI_KEYFILE[-4:]}'
    assert CANARY_GOOGLE_AMBIENT[-4:] not in gemini_opt['preview']

    ineligible_by_id = {x['optionId']: x['reason'] for x in card['handoff']['ineligible']}
    assert 'Not shareable; sign in directly inside Vigil (clu).' in ineligible_by_id['chatgpt-oauth']
    assert 'Copilot' in ineligible_by_id['copilot-main']
    assert 'allowlisted' in ineligible_by_id['sneaky-chat-completions']
    assert 'Composite' in ineligible_by_id['sneaky-composite']
    assert 'ambient' in ineligible_by_id['anthropic-ambient'].lower()

    # Owner approves via authenticated UI
    decided = await app.dispatch(
        'approval.respond',
        {
            'sessionId': sid,
            'id': req['approvalId'],
            'decision': 'allow',
            'optionId': 'openai-main',
            'expectedRequestHash': req['requestHash'],
        },
        origin='ui',
        command_id='cmd-vigil-allow',
    )
    assert decided['result'] == {
        'requestId': 'req-vigil-1',
        'state': 'granted',
        'providerLabel': 'OpenAI Personal',
        'target': 'vigil:clu',
        'deliveryMode': 'stdin-command',
    }
    assert (vigil_secrets / 'model-key').read_text(encoding='utf-8').strip() == CANARY_OPENAI
    cli_data = json.loads(cli_log.read_text(encoding='utf-8'))
    assert CANARY_OPENAI not in json.dumps(cli_data['argv'])
    assert 'OPENAI_API_KEY' not in cli_data['env_keys']

    # 2) Agent Instance private-file handoff (supports uppercase slug!) -> fixed 'native-model-key'
    req2 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:instance-20260419T120000-1', 'requestId': 'req-ai-1'},
        origin='agent',
        caller_session_id=sid,
    )
    decided2 = await app.dispatch(
        'approval.respond',
        {
            'sessionId': sid,
            'id': req2['approvalId'],
            'decision': 'allow',
            'optionId': 'gemini-main',
            'expectedRequestHash': req2['requestHash'],
        },
        origin='ui',
        command_id='cmd-ai-allow',
    )
    assert decided2['result']['state'] == 'granted'
    assert decided2['result']['deliveryMode'] == 'private-file'
    dest = ai_secrets / 'native-model-key'
    assert dest.read_text(encoding='utf-8').strip() == CANARY_GEMINI_KEYFILE
    assert stat.S_IMODE(os.lstat(dest).st_mode) == 0o600
    assert (ai_secrets / 'control-token').read_text(encoding='utf-8').strip() == 'admin-token-must-survive'

    _assert_no_canaries(app, [req, decided, req2, decided2])


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_full_access_sweep_owner_fence_and_drift_binding(handoff_env):
    app, sid, xdg_data, amp_home, clock = handoff_env
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')

    # Enable Full access AND install a runtime spy to verify Full-access sweep NEVER touches handoff cards!
    runtime_calls: list[tuple] = []

    class FakeRuntime:
        async def approval(self, session_id, approval_id, decision):
            runtime_calls.append((session_id, approval_id, decision))

        async def close(self):
            return None

    app.runtime = FakeRuntime()
    access = (await app.dispatch('access.get', {'sessionId': sid}))['result']
    await app.dispatch('access.set', {'scope': 'session', 'sessionId': sid, 'mode': 'full', 'expectedRevision': access['revision']})

    req = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-full-fence'},
        origin='agent',
        caller_session_id=sid,
    )

    # Run the REAL Full-access settlement sweep + ink overlay payload check!
    await app.access_mode._settle_once(sid)
    assert runtime_calls == []
    card = next(a for a in app._session(sid)['approvals'] if a['id'] == req['approvalId'])
    assert card['status'] == 'pending'
    assert card.get('approvedBy') is None
    assert app.ink_overlay.pending_approval_payload(sid) is None

    # Agent cannot decide, missing/wrong hash rejected
    with pytest.raises(AppError) as e_agent:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req['requestHash']},
            origin='agent',
            caller_session_id=sid,
        )
    assert e_agent.value.status == 403

    with pytest.raises(AppError) as e_hash:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main'},
            origin='ui',
        )
    assert e_hash.value.code == 'missing_request_hash'

    # Drift test 1: repointing openai-main in keys.env before approval MUST fail closed!
    (amp_home / 'keys.env').write_text(f'OPENAI_API_KEY="sk-swapped-different-key-9999"\nGEMINI_API_KEY="{CANARY_GEMINI_KEYFILE}"\n', encoding='utf-8')
    with pytest.raises(AppError) as e_cred:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req['requestHash']},
            origin='ui',
        )
    assert e_cred.value.code == 'handoff_credential_changed'
    assert not (ai_secrets / 'native-model-key').exists()

    # Restore keys.env, then test Drift test 2: replacesExisting flipped False -> True before approval MUST fail closed!
    (amp_home / 'keys.env').write_text(DEFAULT_KEYS_ENV, encoding='utf-8')
    (ai_secrets / 'native-model-key').write_text('existing-key\n', encoding='utf-8')
    os.chmod(ai_secrets / 'native-model-key', 0o600)
    with pytest.raises(AppError) as e_state:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req['requestHash']},
            origin='ui',
        )
    assert e_state.value.code == 'handoff_state_changed'
    assert (ai_secrets / 'native-model-key').read_text(encoding='utf-8').strip() == 'existing-key'

    # TTL expiry fails closed
    clock[0] += HANDOFF_TTL_SECONDS + 10
    with pytest.raises(AppError) as e_exp:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req['requestHash']},
            origin='ui',
        )
    assert e_exp.value.code == 'handoff_expired'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_anti_steering_ambient_owner_only_and_posix_ancestor_guards(handoff_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, sid, xdg_data, _, _ = handoff_env
    _make_target(xdg_data, 'agent-instance', 'clu')

    # Agent CANNOT opt into ambient env!
    with pytest.raises(AppError) as e_amb:
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'includeAmbientEnv': True, 'requestId': 'req-agent-amb'},
            origin='agent',
            caller_session_id=sid,
        )
    assert e_amb.value.status == 403

    # Agent CANNOT pass secretName (rejected by schema additionalProperties: False)!
    with pytest.raises(AppError):
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'secretName': 'control-token', 'requestId': 'req-sec-name'},
            origin='agent',
            caller_session_id=sid,
        )

    # requestId > 64 chars rejected so approval.respond id never overflows 100-char cap
    with pytest.raises(AppError):
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'r' * 65},
            origin='agent',
            caller_session_id=sid,
        )

    # Owner UI CAN opt into ambient env with explicit provenance disclosure (Copilot/OAuth stay ineligible!)
    req_ui = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'providerFamily': 'anthropic', 'includeAmbientEnv': True, 'requestId': 'req-ui-amb'},
        origin='ui',
    )
    card = next(a for a in app._session(sid)['approvals'] if a['id'] == req_ui['approvalId'])
    assert card['handoff']['options'][0]['sourceKind'] == 'ambient_env'
    assert 'explicitly opted in' in card['handoff']['options'][0]['provenance'].lower()
    assert all(o['optionId'] not in {'chatgpt-oauth', 'copilot-main'} for o in card['handoff']['options'])

    # Arbitrary paths, traversal, unregistered targets refused
    for bad in ('/etc/passwd', 'agent-instance:../etc', 'ssh:keys', 'agent-instance:nonexistent'):
        with pytest.raises(AppError):
            await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': bad}, origin='agent', caller_session_id=sid)

    # Symlinked ancestor ABOVE XDG_DATA_HOME refused!
    real_root = tmp_path / 'real-root'
    _write_private_dir(real_root)
    _make_target(real_root, 'agent-instance', 'symtest')
    link_root = tmp_path / 'link-root'
    os.symlink(real_root, link_root)
    with monkeypatch.context() as mp:
        mp.setenv('XDG_DATA_HOME', str(link_root))
        with pytest.raises(AppError) as e_sym:
            await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': 'agent-instance:symtest'}, origin='agent', caller_session_id=sid)
        assert e_sym.value.code == 'unsafe_target_permissions'

    # Group-writable ancestor directory refused!
    gw_root = tmp_path / 'gw-root'
    gw_root.mkdir()
    os.chmod(gw_root, 0o770)
    _make_target(gw_root, 'agent-instance', 'gwtest')
    with monkeypatch.context() as mp:
        mp.setenv('XDG_DATA_HOME', str(gw_root))
        with pytest.raises(AppError) as e_gw:
            await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': 'agent-instance:gwtest'}, origin='agent', caller_session_id=sid)
        assert e_gw.value.code == 'unsafe_target_permissions'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_two_phase_recovery_temp_cleanup_and_nonblocking_event_loop(handoff_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, sid, xdg_data, _, clock = handoff_env
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')
    _make_target(xdg_data, 'vigil', 'slow-v', with_vigil_cli=True, cli_mode='slow')
    _make_target(xdg_data, 'vigil', 'fail-v', with_vigil_cli=True, cli_mode='fail')

    # 1) Non-blocking event loop: unrelated dispatch completes while Vigil CLI sleeps 0.35s!
    req_slow = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:slow-v', 'requestId': 'req-slow'},
        origin='agent',
        caller_session_id=sid,
    )
    decide_task = asyncio.create_task(
        app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_slow['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_slow['requestHash']},
            origin='ui',
        )
    )
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    st = await app.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-slow'}, origin='agent', caller_session_id=sid)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2, f'Event loop / service lock stalled for {elapsed:.3f}s during CLI delivery'
    assert st['result']['state'] == 'delivering'
    slow_res = await decide_task
    assert slow_res['result']['state'] == 'granted'

    # 2) Non-zero Vigil CLI exit records truthful 'unknown' (indeterminate)
    req_fail = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:fail-v', 'requestId': 'req-cli-fail'},
        origin='agent',
        caller_session_id=sid,
    )
    cli_fail = await app.dispatch(
        'approval.respond',
        {'sessionId': sid, 'id': req_fail['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_fail['requestHash']},
        origin='ui',
    )
    assert cli_fail['result']['state'] == 'unknown'

    # 3) Post-commit persistence failure: Phase 1 committed 'delivering' -> durable 'unknown' across status,
    #    duplicate request, duplicate approval, TTL expiry, AND host restart (with temp-file cleanup)!
    req_post = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-post-fail'},
        origin='agent',
        caller_session_id=sid,
    )
    orig_store = app.provider_handoff._store_record
    calls = {'n': 0}

    def fail_after_phase1(rec):
        calls['n'] += 1
        if calls['n'] >= 2:
            raise RuntimeError('simulated SQLite failure after delivery')
        return orig_store(rec)

    with monkeypatch.context() as mp:
        mp.setattr(app.provider_handoff, '_store_record', fail_after_phase1)
        post_res = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_post['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_post['requestHash']},
            origin='ui',
        )
    assert post_res['result']['state'] == 'unknown'
    assert (ai_secrets / 'native-model-key').read_text(encoding='utf-8').strip() == CANARY_OPENAI

    # Subsequent status + duplicate request + TTL advance ALL stay truthful 'unknown' (never 'failed', never re-delivered!)
    clock[0] += HANDOFF_TTL_SECONDS + 100
    st_post = await app.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-post-fail'}, origin='agent', caller_session_id=sid)
    assert st_post['result']['state'] == 'unknown'
    dup_post = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-post-fail'},
        origin='agent',
        caller_session_id=sid,
    )
    assert dup_post['duplicate'] is True
    assert dup_post['result']['state'] == 'unknown'

    # 4) Plant a leftover .handoff-<hash>.tmp alongside a durable 'delivering' row AND an unanswered 'pending_approval' row,
    #    then restart AppService and verify BOTH recovery paths!
    req_unanswered = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-unanswered'},
        origin='agent',
        caller_session_id=sid,
    )
    assert req_unanswered['result']['state'] == 'pending_approval'

    leftover_tmp = make_temp_filename('req-post-fail')
    (ai_secrets / leftover_tmp).write_text('partial-temp', encoding='utf-8')
    os.chmod(ai_secrets / leftover_tmp, 0o600)
    # Confirm DB still has 'delivering' for req-post-fail (because Phase 3 failed!)
    row = app.db.execute(
        'SELECT value FROM shell_records WHERE kind = ? AND id = ?',
        (HANDOFF_RECORD_KIND, 'req-post-fail'),
    ).fetchone()
    assert json.loads(row[0])['state'] == 'delivering'

    await app.close()
    restarted = AppService(tmp_path / 'app-data', workspace=tmp_path / 'workspace')
    try:
        assert not (ai_secrets / leftover_tmp).exists(), 'Startup recovery must remove interrupted temp files'
        st_interrupted = await restarted.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-post-fail'}, origin='ui')
        assert st_interrupted['result']['state'] == 'unknown'
        assert st_interrupted['result']['reason'] == 'interrupted_during_delivery'

        st_unanswered = await restarted.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-unanswered'}, origin='ui')
        assert st_unanswered['result']['state'] == 'failed'
        assert st_unanswered['result']['reason'] == 'host_restarted'
    finally:
        await restarted.close()


async def test_windows_handoff_returns_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Runs on BOTH native Windows and Linux (via platform flag) to verify truthful unavailable."""
    if os.name != 'nt':
        monkeypatch.setattr('amplifier_web.provider_handoff.is_windows_platform', lambda: True)
        monkeypatch.setattr('amplifier_web.provider_handoff_targets.is_windows_platform', lambda: True)

    app = AppService(tmp_path / 'app-data', workspace=tmp_path)
    try:
        created = await app.dispatch('session.create', {'title': 'Windows Handoff'})
        sid = created['state']['selectedSessionId']
        res = await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-win-native'},
            origin='agent',
            caller_session_id=sid,
        )
        assert res['accepted'] is True
        assert res['result']['state'] == 'unavailable'
        assert res['result']['reason'] == 'windows_acl_not_implemented'

        # Idempotent retry returns saved unavailable receipt; conflicting intent returns 409
        dup = await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-win-native'},
            origin='agent',
            caller_session_id=sid,
        )
        assert dup['duplicate'] is True
        assert dup['result']['state'] == 'unavailable'

        with pytest.raises(AppError) as conflict:
            await app.dispatch(
                'providerHandoff.request',
                {'sessionId': sid, 'target': 'vigil:clu', 'requestId': 'req-win-native'},
                origin='agent',
                caller_session_id=sid,
            )
        assert conflict.value.code == 'handoff_request_conflict'
    finally:
        await app.close()
