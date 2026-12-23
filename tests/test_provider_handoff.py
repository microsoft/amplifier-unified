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
from amplifier_web.ink_overlay import setup_routes as setup_ink_routes
from amplifier_web.provider_handoff import HANDOFF_RECORD_KIND, HANDOFF_TTL_SECONDS
from amplifier_web.provider_handoff_targets import make_temp_filename
from amplifier_web.service import AppService

CANARY_OPENAI = 'sk-canary-openai-99887766554433221100'
CANARY_AMBIENT = 'sk-canary-ambient-aabbccddeeff1122'
CANARY_GITHUB = 'ghp_canary_copilot_secret_001122334455'
CANARY_GEMINI_KEYFILE = 'AIzaCanaryKeyfile9876543210'
CANARY_GOOGLE_AMBIENT = 'AIzaCanaryAmbient1111222233'
RECEIPT_KEYS = {'requestId', 'state', 'providerLabel', 'target', 'deliveryMode'}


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
                'import os, pathlib, sys, time\n'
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


def _card_for(app: AppService, sid: str, approval_id: str) -> dict:
    return next(a for a in app._session(sid)['approvals'] if a['id'] == approval_id)


def _assert_no_canaries(app: AppService, extra_objs: list[object]) -> None:
    canaries = [CANARY_OPENAI, CANARY_AMBIENT, CANARY_GITHUB, CANARY_GEMINI_KEYFILE, CANARY_GOOGLE_AMBIENT]
    haystacks = [json.dumps(extra_objs, default=str), json.dumps(app.state, default=str)]
    tables = [row[0] for row in app.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    assert tables, 'Expected SQLite tables to sweep'
    for table in tables:
        rows = app.db.execute(f'SELECT * FROM "{table}"').fetchall()
        haystacks.append(json.dumps([tuple(r) for r in rows], default=str))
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
      config:
        api_key: "${ANTHROPIC_API_KEY}"
    - id: gemini-main
      module: provider-gemini
      label: Gemini Keyfile
      config:
        api_key: "${GEMINI_API_KEY}"
    - id: chatgpt-oauth
      module: provider-openai-chatgpt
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

    # 1) Vigil stdin-command handoff -> fixed secret name 'model-key'; agent does NOT receive requestHash!
    req = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:clu', 'requestId': 'req-vigil-1'},
        origin='agent',
        caller_session_id=sid,
    )
    assert req['accepted'] is True
    assert 'requestHash' not in req
    assert set(req['result'].keys()) == RECEIPT_KEYS
    assert req['result']['state'] == 'pending_approval'
    assert req['result']['deliveryMode'] == 'stdin-command'

    card = _card_for(app, sid, req['approvalId'])
    req_hash = card['requestHash']
    assert card['requiresHuman'] is True
    assert card['handoff']['secretName'] == 'model-key'
    assert card['handoff']['deliveryMode'] == 'stdin-command'
    assert card['handoff']['replacesExisting'] is False

    # Verify eligible vs ineligible filtering (real provider-openai-chatgpt disclosure, no workspace injection)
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

    # Always require explicit optionId on allow (even if only 1 option were eligible)
    with pytest.raises(AppError) as e_opt:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'expectedRequestHash': req_hash},
            origin='ui',
        )
    assert e_opt.value.code == 'missing_handoff_option'

    # Owner approves via authenticated UI
    decided = await app.dispatch(
        'approval.respond',
        {
            'sessionId': sid,
            'id': req['approvalId'],
            'decision': 'allow',
            'optionId': 'openai-main',
            'expectedRequestHash': req_hash,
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
    assert set(decided['result'].keys()) == RECEIPT_KEYS
    assert card['status'] == 'allow'
    assert card['handoffOutcome'] == 'granted'
    assert (vigil_secrets / 'model-key').read_text(encoding='utf-8').strip() == CANARY_OPENAI
    cli_data = json.loads(cli_log.read_text(encoding='utf-8'))
    assert CANARY_OPENAI not in json.dumps(cli_data['argv'])
    assert 'OPENAI_API_KEY' not in cli_data['env_keys']

    # 2) Agent Instance private-file handoff (uppercase slug!) -> fixed 'native-model-key'
    req2 = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:instance-20260419T120000-1', 'requestId': 'req-ai-1'},
        origin='agent',
        caller_session_id=sid,
    )
    card2 = _card_for(app, sid, req2['approvalId'])
    decided2 = await app.dispatch(
        'approval.respond',
        {
            'sessionId': sid,
            'id': req2['approvalId'],
            'decision': 'allow',
            'optionId': 'gemini-main',
            'expectedRequestHash': card2['requestHash'],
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
async def test_full_access_companion_ink_fence_and_drift_binding(handoff_env):
    app, sid, xdg_data, amp_home, clock = handoff_env
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')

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
    card = _card_for(app, sid, req['approvalId'])
    req_hash = card['requestHash']

    # Real Full-access settlement sweep & ink overlay MUST NOT touch handoff card!
    await app.access_mode._settle_once(sid)
    assert runtime_calls == []
    assert card['status'] == 'pending'
    assert card.get('approvedBy') is None
    assert app.ink_overlay.pending_approval_payload(sid) is None

    # Companion ink_overlay respond endpoint MUST refuse provider-handoff: with 409!
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    @web.middleware
    async def bind_native_client(request, handler):
        cid = request.headers.get('X-Amplifier-Client')
        try:
            with app.clients.bind(cid) if cid else __import__('contextlib').nullcontext():
                return await handler(request)
        except AppError as exc:
            return web.json_response({'error': str(exc)}, status=exc.status)

    app.clients.attach('companion-native-1', kind='native')
    web_app = web.Application(middlewares=[bind_native_client])
    web_app['service'] = app
    setup_ink_routes(web_app, set())
    async with TestClient(TestServer(web_app)) as client:
        resp = await client.post(
            '/api/ink/approval-respond',
            headers={'X-Amplifier-Client': 'companion-native-1'},
            json={
                'sessionId': sid,
                'id': req['approvalId'],
                'decision': 'allow',
                'expectedRequestHash': req_hash,
            },
        )
        assert resp.status == 409
    assert not (ai_secrets / 'native-model-key').exists()

    # Pending cap: second concurrent request for same (session, target) is refused with 409
    with pytest.raises(AppError) as e_cap:
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-spam-2'},
            origin='agent',
            caller_session_id=sid,
        )
    assert e_cap.value.code == 'handoff_pending_limit'

    # Agent origin refused BEFORE inspecting record state (no cross-session oracle)
    with pytest.raises(AppError) as e_agent:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': 'provider-handoff:nonexistent-id', 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_hash},
            origin='agent',
            caller_session_id=sid,
        )
    assert e_agent.value.status == 403

    # Missing hash refused
    with pytest.raises(AppError) as e_hash:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main'},
            origin='ui',
        )
    assert e_hash.value.code == 'missing_request_hash'

    # Drift 1: repointing openai-main in keys.env before approval MUST fail closed (digest checked server-side, not in public requestHash)
    (amp_home / 'keys.env').write_text(f'OPENAI_API_KEY="sk-swapped-different-key-99998888"\nGEMINI_API_KEY="{CANARY_GEMINI_KEYFILE}"\n', encoding='utf-8')
    with pytest.raises(AppError) as e_cred:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_hash},
            origin='ui',
        )
    assert e_cred.value.code == 'handoff_credential_changed'
    assert not (ai_secrets / 'native-model-key').exists()

    # Drift 2: replacesExisting flipped False -> True before approval MUST fail closed!
    (amp_home / 'keys.env').write_text(DEFAULT_KEYS_ENV, encoding='utf-8')
    (ai_secrets / 'native-model-key').write_text('existing-key\n', encoding='utf-8')
    os.chmod(ai_secrets / 'native-model-key', 0o600)
    with pytest.raises(AppError) as e_state:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_hash},
            origin='ui',
        )
    assert e_state.value.code == 'handoff_state_changed'
    assert (ai_secrets / 'native-model-key').read_text(encoding='utf-8').strip() == 'existing-key'

    # TTL expiry fails closed
    clock[0] += HANDOFF_TTL_SECONDS + 10
    with pytest.raises(AppError) as e_exp:
        await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': req_hash},
            origin='ui',
        )
    assert e_exp.value.code == 'handoff_expired'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_anti_steering_ambient_owner_only_and_posix_ancestor_guards(handoff_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, sid, xdg_data, _, _ = handoff_env
    _make_target(xdg_data, 'agent-instance', 'clu')

    # Agent without caller_session_id refused
    with pytest.raises(AppError) as e_nocaller:
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-no-caller'},
            origin='agent',
            caller_session_id=None,
        )
    assert e_nocaller.value.status == 403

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

    # requestId > 64 chars rejected
    with pytest.raises(AppError):
        await app.dispatch(
            'providerHandoff.request',
            {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'r' * 65},
            origin='agent',
            caller_session_id=sid,
        )

    # Owner UI CAN opt into ambient env with friendly service label ('Anthropic') & provenance disclosure
    req_ui = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'providerFamily': 'anthropic', 'includeAmbientEnv': True, 'requestId': 'req-ui-amb'},
        origin='ui',
    )
    card = _card_for(app, sid, req_ui['approvalId'])
    opt = card['handoff']['options'][0]
    assert opt['sourceKind'] == 'ambient_env'
    assert opt['providerLabel'] == 'Anthropic API'
    assert 'explicitly opted in' in opt['provenance'].lower()
    assert all(o['optionId'] not in {'chatgpt-oauth', 'copilot-main'} for o in card['handoff']['options'])

    # Decline writes nothing and returns settled 'declined' receipt
    dec = await app.dispatch(
        'approval.respond',
        {'sessionId': sid, 'id': req_ui['approvalId'], 'decision': 'deny', 'expectedRequestHash': card['requestHash']},
        origin='ui',
    )
    assert dec['result']['state'] == 'declined'
    assert card['status'] == 'deny'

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

    # Group-writable ancestor directory refused (with offending dir named)!
    gw_root = tmp_path / 'gw-root'
    gw_root.mkdir()
    os.chmod(gw_root, 0o770)
    _make_target(gw_root, 'agent-instance', 'gwtest')
    with monkeypatch.context() as mp:
        mp.setenv('XDG_DATA_HOME', str(gw_root))
        with pytest.raises(AppError) as e_gw:
            await app.dispatch('providerHandoff.request', {'sessionId': sid, 'target': 'agent-instance:gwtest'}, origin='agent', caller_session_id=sid)
        assert e_gw.value.code == 'unsafe_target_permissions'
        assert 'gw-root' in str(e_gw.value)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_two_phase_recovery_duplicate_decision_cleanup_retry_and_timeout(handoff_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, sid, xdg_data, _, clock = handoff_env
    _, ai_secrets, _ = _make_target(xdg_data, 'agent-instance', 'clu')
    _make_target(xdg_data, 'vigil', 'slow-v', with_vigil_cli=True, cli_mode='slow')
    _make_target(xdg_data, 'vigil', 'fail-v', with_vigil_cli=True, cli_mode='fail')
    _make_target(xdg_data, 'vigil', 'timeout-v', with_vigil_cli=True, cli_mode='timeout')

    # 1) Non-blocking event loop: unrelated status dispatch completes while Vigil CLI sleeps 0.35s
    req_slow = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:slow-v', 'requestId': 'req-slow'},
        origin='agent',
        caller_session_id=sid,
    )
    card_slow = _card_for(app, sid, req_slow['approvalId'])
    decide_task = asyncio.create_task(
        app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_slow['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': card_slow['requestHash']},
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

    # 2) Non-zero Vigil CLI exit AND CLI timeout BOTH record truthful 'unknown' (strict 5-field receipt!)
    req_fail = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:fail-v', 'requestId': 'req-cli-fail'},
        origin='agent',
        caller_session_id=sid,
    )
    cli_fail = await app.dispatch(
        'approval.respond',
        {'sessionId': sid, 'id': req_fail['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': _card_for(app, sid, req_fail['approvalId'])['requestHash']},
        origin='ui',
    )
    assert cli_fail['result']['state'] == 'unknown'
    assert set(cli_fail['result'].keys()) == RECEIPT_KEYS

    req_to = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'vigil:timeout-v', 'requestId': 'req-cli-timeout'},
        origin='agent',
        caller_session_id=sid,
    )
    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff_targets._SUBPROCESS_TIMEOUT_SECONDS', 0.15)
        cli_to = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_to['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': _card_for(app, sid, req_to['approvalId'])['requestHash']},
            origin='ui',
        )
    assert cli_to['result']['state'] == 'unknown'

    # 3) Post-commit persistence failure: Phase 1 committed 'delivering' -> durable 'unknown' across
    #    status, duplicate request, duplicate decision WITHOUT command_id, TTL expiry, AND restart!
    req_post = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:clu', 'requestId': 'req-post-fail'},
        origin='agent',
        caller_session_id=sid,
    )
    post_hash = _card_for(app, sid, req_post['approvalId'])['requestHash']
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
            {'sessionId': sid, 'id': req_post['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': post_hash},
            origin='ui',
        )
    assert post_res['result']['state'] == 'unknown'
    assert (ai_secrets / 'native-model-key').read_text(encoding='utf-8').strip() == CANARY_OPENAI

    # Duplicate decision WITHOUT command_id returns saved 'unknown' receipt without re-delivering!
    deliver_calls = {'count': 0}
    orig_deliver = __import__('amplifier_web.provider_handoff', fromlist=['deliver_secret']).deliver_secret

    def spy_deliver(*a, **k):
        deliver_calls['count'] += 1
        return orig_deliver(*a, **k)

    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff.deliver_secret', spy_deliver)
        dup_decide = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_post['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': post_hash},
            origin='ui',
        )
    assert dup_decide['duplicate'] is True
    assert dup_decide['result']['state'] == 'unknown'
    assert deliver_calls['count'] == 0

    clock[0] += HANDOFF_TTL_SECONDS + 100
    st_post = await app.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-post-fail'}, origin='agent', caller_session_id=sid)
    assert st_post['result']['state'] == 'unknown'

    # 4) Plant leftover .handoff-<hash>.tmp + an unanswered pending_approval; simulate transient cleanup failure
    #    on first restart, then verify cleanup succeeds on second restart (cleanupTempFile retained until removed)!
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
    await app.close()

    # Restart 1: simulate transient cleanup failure -> state becomes 'unknown', cleanupTempFile stays set!
    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff.cleanup_interrupted_temp_file', lambda *a, **k: False)
        restarted1 = AppService(tmp_path / 'app-data', workspace=tmp_path / 'workspace')
    try:
        assert (ai_secrets / leftover_tmp).exists()
        st1 = await restarted1.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-post-fail'}, origin='ui')
        assert st1['result']['state'] == 'unknown'
        # Duplicate decision WITHOUT command_id after restart also returns saved 'unknown' without re-delivery
        dup_after = await restarted1.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_post['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': post_hash},
            origin='ui',
        )
        assert dup_after['duplicate'] is True
        assert dup_after['result']['state'] == 'unknown'
        st_un = await restarted1.dispatch('providerHandoff.status', {'sessionId': sid, 'requestId': 'req-unanswered'}, origin='ui')
        assert st_un['result']['state'] == 'failed'
        # Verify cleanupTempFile was preserved AND options/credentialDigest were pruned on BOTH restarted records!
        row = restarted1.db.execute(
            'SELECT value FROM shell_records WHERE kind = ? AND id = ?',
            (HANDOFF_RECORD_KIND, 'req-post-fail'),
        ).fetchone()
        parsed_post = json.loads(row[0])
        assert parsed_post['cleanupTempFile'] == leftover_tmp
        assert 'options' not in parsed_post

        row_un = restarted1.db.execute(
            'SELECT value FROM shell_records WHERE kind = ? AND id = ?',
            (HANDOFF_RECORD_KIND, 'req-unanswered'),
        ).fetchone()
        parsed_un = json.loads(row_un[0])
        assert parsed_un['state'] == 'failed'
        assert 'options' not in parsed_un
    finally:
        await restarted1.close()

    # Restart 2: cleanup succeeds -> leftover temp file removed and cleanupTempFile cleared!
    restarted2 = AppService(tmp_path / 'app-data', workspace=tmp_path / 'workspace')
    try:
        assert not (ai_secrets / leftover_tmp).exists(), 'Second restart must retry and remove leftover temp file'
        row2 = restarted2.db.execute(
            'SELECT value FROM shell_records WHERE kind = ? AND id = ?',
            (HANDOFF_RECORD_KIND, 'req-post-fail'),
        ).fetchone()
        assert json.loads(row2[0])['cleanupTempFile'] is None
    finally:
        await restarted2.close()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_live_unlink_failure_retains_cleanup_metadata_for_granted_and_failed(handoff_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Astra 6.3 regression: failed live temp unlink keeps cleanupTempFile for restart cleanup on BOTH granted and failed."""
    app, sid, xdg_data, _, _ = handoff_env
    _, granted_secrets, _ = _make_target(xdg_data, 'agent-instance', 'unlink-granted')
    _, failed_secrets, _ = _make_target(xdg_data, 'agent-instance', 'unlink-failed')

    orig_unlink = os.unlink
    orig_link = os.link

    def fail_existing_temp_unlink(path, *a, **k):
        if isinstance(path, str) and path.startswith('.handoff-'):
            dir_fd = k.get('dir_fd')
            try:
                os.lstat(path, dir_fd=dir_fd)
            except FileNotFoundError:
                raise
            raise OSError('simulated transient unlink error')
        return orig_unlink(path, *a, **k)

    # 1) Granted non-replace handoff whose post-link temp unlink fails
    req_g = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:unlink-granted', 'requestId': 'req-unlink-g'},
        origin='agent',
        caller_session_id=sid,
    )
    hash_g = _card_for(app, sid, req_g['approvalId'])['requestHash']
    tmp_g = make_temp_filename('req-unlink-g')
    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff_targets.os.unlink', fail_existing_temp_unlink)
        res_g = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_g['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': hash_g},
            origin='ui',
        )
    assert res_g['result']['state'] == 'granted'
    assert (granted_secrets / 'native-model-key').read_text(encoding='utf-8').strip() == CANARY_OPENAI
    assert (granted_secrets / tmp_g).exists()
    row_g = json.loads(app.db.execute('SELECT value FROM shell_records WHERE kind = ? AND id = ?', (HANDOFF_RECORD_KIND, 'req-unlink-g')).fetchone()[0])
    assert row_g['cleanupTempFile'] == tmp_g
    assert 'options' not in row_g

    # 2) Failed pre-commit handoff whose cleanup unlink also fails
    req_f = await app.dispatch(
        'providerHandoff.request',
        {'sessionId': sid, 'target': 'agent-instance:unlink-failed', 'requestId': 'req-unlink-f'},
        origin='agent',
        caller_session_id=sid,
    )
    hash_f = _card_for(app, sid, req_f['approvalId'])['requestHash']
    tmp_f = make_temp_filename('req-unlink-f')

    def fail_target_link(*a, **k):
        if 'src_dir_fd' in k:
            raise OSError('simulated link failure')
        return orig_link(*a, **k)

    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.provider_handoff_targets.os.link', fail_target_link)
        mp.setattr('amplifier_web.provider_handoff_targets.os.unlink', fail_existing_temp_unlink)
        res_f = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req_f['approvalId'], 'decision': 'allow', 'optionId': 'openai-main', 'expectedRequestHash': hash_f},
            origin='ui',
        )
    assert res_f['result']['state'] == 'failed'
    assert not (failed_secrets / 'native-model-key').exists()
    assert (failed_secrets / tmp_f).exists()
    row_f = json.loads(app.db.execute('SELECT value FROM shell_records WHERE kind = ? AND id = ?', (HANDOFF_RECORD_KIND, 'req-unlink-f')).fetchone()[0])
    assert row_f['cleanupTempFile'] == tmp_f
    assert 'options' not in row_f

    # Restart recovers BOTH temp files cleanly and clears cleanupTempFile while preserving outcomes!
    await app.close()
    restarted = AppService(tmp_path / 'app-data', workspace=tmp_path / 'workspace')
    try:
        assert not (granted_secrets / tmp_g).exists()
        assert not (failed_secrets / tmp_f).exists()
        assert (granted_secrets / 'native-model-key').read_text(encoding='utf-8').strip() == CANARY_OPENAI
        for rid, expected_state in (('req-unlink-g', 'granted'), ('req-unlink-f', 'failed')):
            row = json.loads(restarted.db.execute('SELECT value FROM shell_records WHERE kind = ? AND id = ?', (HANDOFF_RECORD_KIND, rid)).fetchone()[0])
            assert row['state'] == expected_state
            assert row['cleanupTempFile'] is None
    finally:
        await restarted.close()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 0600 handoff checks run on POSIX')
async def test_canonical_provider_dropped_disables_all_three_shapes(handoff_env):
    """Fable 5.2 R5 regression: canonical provider_dropped disables module-only, instance_id, and overrides rows."""
    from amplifier_web.provider_handoff_targets import discover_connections, resolve_secret_for_option

    _, _, _, amp_home, _ = handoff_env
    settings_yaml = """config:
  providers:
    - module: provider-openai
      config:
        api_key: "${OPENAI_API_KEY}"
    - module: provider-anthropic
      instance_id: claude-work
      config:
        api_key: "${ANTHROPIC_API_KEY}"
    - id: gem
      module: provider-gemini
      config:
        api_key: "${GEMINI_API_KEY}"
configurator:
  disabled:
    providers:
      - openai
      - claude-work
overrides:
  gem:
    enabled: false
"""
    _write_user_settings(
        amp_home,
        settings_yaml,
        f'OPENAI_API_KEY="{CANARY_OPENAI}"\nANTHROPIC_API_KEY="{CANARY_AMBIENT}"\nGEMINI_API_KEY="{CANARY_GEMINI_KEYFILE}"\n',
    )

    eligible, ineligible = discover_connections(target_display_name='Vigil (clu)', include_ambient=True)
    assert eligible == []
    assert {row['optionId'] for row in ineligible} == {'openai', 'claude-work', 'gem'}
    for oid in ('openai', 'claude-work', 'gem'):
        with pytest.raises(AppError) as err:
            resolve_secret_for_option(oid, include_ambient=True)
        assert err.value.code == 'credential_ineligible'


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
        assert set(res['result'].keys()) == RECEIPT_KEYS
        assert res['result']['state'] == 'unavailable'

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
