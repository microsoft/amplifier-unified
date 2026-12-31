from argparse import Namespace
import json
from pathlib import Path, PureWindowsPath
import sys
from types import SimpleNamespace

import pytest

from aiohttp import web
from amplifier_web import cli
from amplifier_web.cli import _config, _parse, _server_overrides
from amplifier_web.deployment import config_path, load_server_config, save_server_config


@pytest.mark.parametrize('flags', [[], ['--yes', '--no-start', '--json', '--make-shared-private']])
def test_repair_uses_verified_setup_before_dependency_preparation_or_delegation(monkeypatch, tmp_path, flags):
    from amplifier_web import application_generations, consumer_online, host_dependencies
    calls = []
    def forbidden():
        raise AssertionError('Repair must not load or prepare the old active program')
    monkeypatch.setattr(application_generations, 'delegate', forbidden)
    monkeypatch.setattr(host_dependencies, 'prepare_environment', forbidden)
    monkeypatch.setattr(cli.browser_entry, 'is_windows', lambda: False)
    def repair(arguments, *, expected_home):
        calls.append((arguments, expected_home))
        return 2  # Confirmation remains a visible incomplete result.
    monkeypatch.setattr(consumer_online, 'main', repair)
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(tmp_path),
                                    '--no-open', 'repair', *flags])
    assert cli.main() == 2
    assert calls == [(['--repair', '--adopt-existing', *flags, '--no-open'], tmp_path.resolve())]


def test_windows_repair_keeps_the_native_setup_owner(monkeypatch):
    from amplifier_web import consumer_online
    monkeypatch.setattr(cli.browser_entry, 'is_windows', lambda: True)
    monkeypatch.setattr(consumer_online, 'main', lambda *args, **kwargs: pytest.fail('No shell installer'))
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', 'repair', '--yes'])
    with pytest.raises(SystemExit, match='Open Amplifier Setup'):
        cli.main()


@pytest.mark.parametrize('command', ['run', 'continue', 'tool'])
def test_unattended_access_flags_are_explicit_and_exclusive(monkeypatch, command):
    arguments = [command, 'fixture-tool'] if command == 'tool' else [command]
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', *arguments, '--yolo'])
    assert _parse().access == 'full'
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', *arguments, '--access', 'ask'])
    assert _parse().access == 'ask'
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', *arguments, '--yolo', '--access', 'ask'])
    with pytest.raises(SystemExit):
        _parse()


def test_access_command_requires_explicit_target_for_nonglobal_policy(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', 'access', 'full'])
    assert _parse().scope == 'app'
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', 'access', 'full', '--scope', 'workspace'])
    with pytest.raises(SystemExit):
        _parse()
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', 'access', 'status', '--scope', 'session', '--session', 'target'])
    assert _parse().session == 'target'


def test_config_cli_sets_and_resets_server_setting(tmp_path, capsys):
    _config(Namespace(config_command="set", key="session_ttl_seconds", value="120"), tmp_path)
    assert load_server_config(tmp_path)["session_ttl_seconds"] == 120
    _config(Namespace(config_command="get", key="session_ttl_seconds"), tmp_path)
    assert capsys.readouterr().out == "120\n"
    _config(Namespace(config_command="reset", key="session_ttl_seconds"), tmp_path)
    assert load_server_config(tmp_path)["session_ttl_seconds"] == 604800


def test_config_cli_saves_related_settings_in_one_validated_write(tmp_path, monkeypatch):
    from amplifier_web import deployment
    monkeypatch.setattr(sys, "argv", [
        "amplifier-unified", "config", "set", "port", "23456",
        "public_origins", '["https://127.0.0.1:23456", "https://pc.example.ts.net"]'])
    args = _parse()
    assert (args.key, args.value) == ("port", "23456") and len(args.more) == 2
    load_server_config(tmp_path)
    writes = []
    save = deployment.save_server_config
    monkeypatch.setattr(deployment, "save_server_config", lambda *a: writes.append(a) or save(*a))
    _config(args, tmp_path)
    saved = load_server_config(tmp_path)
    assert saved["port"] == 23456
    assert saved["public_origins"] == ["https://127.0.0.1:23456", "https://pc.example.ts.net"]
    assert len(writes) == 1
    # A setting without its value changes nothing.
    before = config_path(tmp_path).read_bytes()
    with pytest.raises(SystemExit, match="value for every setting"):
        _config(Namespace(config_command="set", key="port", value="23457", more=["public_origins"]), tmp_path)
    # A later invalid setting discards the earlier ones in the same command.
    with pytest.raises(ValueError):
        _config(Namespace(config_command="set", key="port", value="23457", more=["bind", "[]"]), tmp_path)
    assert config_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("mode,keyless,told", [("force", True, True), ("force", False, False),
                                              ("default", True, False)])
def test_forced_renewal_of_a_keyless_windows_identity_says_what_happens_next(
        tmp_path, monkeypatch, capsys, mode, keyless, told):
    from amplifier_web import tls, windows_tls
    calls = []
    monkeypatch.setattr(cli.browser_entry, "is_windows", lambda: True)
    monkeypatch.setattr(tls, "setup_local_ca", lambda home, config, *, force: calls.append(force))
    monkeypatch.setattr(tls, "ca_fingerprint", lambda home: "AA:BB")
    monkeypatch.setattr(windows_tls, "keyless_identity", lambda home: (b"root", b"leaf") if keyless else None)
    cli._setup_tls(tmp_path, mode)
    output = capsys.readouterr().out
    assert calls == [mode == "force"]
    # A new certificate needs a new Windows confirmation and a new import elsewhere.
    assert ("Windows asks you to confirm it" in output) is told
    assert ("Other devices must import it again" in output) is told
    # Windows can still hold the replaced certificate, and asks about it at the same open.
    # True for one earlier certificate and for several.
    assert ("If Windows also asks whether to delete an earlier certificate, select Yes. "
            "It asks once for each earlier certificate that it still holds. "
            "Amplifier no longer uses them.\n" in output) is told


def test_a_force_that_the_record_stops_ends_with_its_plain_text_and_no_success_line(tmp_path, monkeypatch, capsys):
    from amplifier_web import tls, windows_tls
    text = "Amplifier made no new certificate. Nothing was changed.\n\nIts record of earlier certificates is full."

    def stop(home, config, *, force):
        raise windows_tls.ReplacedRecord(text)
    monkeypatch.setattr(cli.browser_entry, "is_windows", lambda: True)
    monkeypatch.setattr(tls, "setup_local_ca", stop)
    with pytest.raises(SystemExit) as stopped:
        cli._setup_tls(tmp_path, "force")
    assert str(stopped.value) == text and capsys.readouterr().out == ""  # Not "Created ...".


def test_status_on_windows_shows_the_thumbprints_that_find_amplifiers_certificates(tmp_path, monkeypatch, capsys):
    from amplifier_web import tls, windows_tls, windows_trust
    state = {"windows": True, "identity": (b"current", b"leaf"), "earlier": [b"one", b"two"], "configured": True}

    def read(name):
        if isinstance(state[name], Exception):
            raise state[name]
        return state[name]

    def replaced(home, current, *, strict=False):
        assert home == tmp_path and current == b"current"  # Never the certificate that is in use.
        assert strict is True  # A record that is too long to read must not show as "0".
        return read("earlier")
    monkeypatch.setattr(cli.browser_entry, "is_windows", lambda: state["windows"])
    monkeypatch.setattr(tls, "ca_bytes", lambda home: b"certificate" if state["configured"] else None)
    monkeypatch.setattr(tls, "tls_ready", lambda home, config: True)
    monkeypatch.setattr(tls, "ca_fingerprint", lambda home: "AA:BB")
    monkeypatch.setattr(windows_tls, "keyless_identity", lambda home: read("identity"))
    monkeypatch.setattr(windows_trust, "replaced", replaced)
    monkeypatch.setattr(windows_trust, "thumbprint", lambda der: "print of " + der.decode())

    def status(**change):
        state.update({"windows": True, "identity": (b"current", b"leaf"), "earlier": [b"one", b"two"],
                      "configured": True, **change})
        cli._setup_tls(tmp_path, "status")
        output = capsys.readouterr().out
        assert "CA SHA-256 fingerprint: AA:BB\n" in output
        return output.split("CA SHA-256 fingerprint: AA:BB\n", 1)[1]
    # Windows shows the SHA-1 thumbprint. Each earlier certificate that Windows holds has its own line.
    assert status() == ("Thumbprint in Windows (SHA-1): print of current\n"
                        "Earlier certificates that Windows still holds: 2\n  print of one\n  print of two\n")
    assert status(earlier=[]) == ("Thumbprint in Windows (SHA-1): print of current\n"
                                  "Earlier certificates that Windows still holds: 0\n")
    # What cannot be read is said, not counted as none: the record, or the Windows store.
    for unread in (OSError("the store cannot be read"), ValueError("the record is too long to read")):
        assert status(earlier=unread) == (
            "Thumbprint in Windows (SHA-1): print of current\n"
            "Earlier certificates that Windows still holds: Amplifier could not read them\n")
    # An identity with a signing key on disk: Amplifier added nothing to Windows.
    assert status(identity=None) == ""
    # A certificate that cannot be read is said, also when only one of its files is missing.
    for unread in (PermissionError("refused"), ValueError("not a certificate"), FileNotFoundError("leaf.crt")):
        assert status(identity=unread) == "Thumbprint in Windows (SHA-1): Amplifier could not read its certificate\n"
    # No certificate at all: the line "Local CA: not configured" says it.
    assert status(identity=FileNotFoundError("ca.crt"), configured=False) == ""
    assert status(identity=PermissionError("refused"), configured=False) == (
        "Thumbprint in Windows (SHA-1): Amplifier could not read its certificate\n")
    assert status(windows=False) == ""  # macOS and Linux: unchanged.


def test_serve_options_are_top_level_repeatable_and_overlay_nested_tls(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", [
        "amplifier-unified", "--bind", "127.0.0.1", "--bind", "192.0.2.5",
        "--public-origin", "https://BÜCHER.example:443", "--tls-cert", "leaf.crt",
        "--tls-key", "leaf.key", "--session-ttl", "120", "serve",
    ])
    args = _parse()
    config = load_server_config(tmp_path, overrides=_server_overrides(args))
    assert args.command == "serve"
    assert config["bind"] == ["127.0.0.1", "192.0.2.5"]
    assert config["public_origins"] == ["https://xn--bcher-kva.example"]
    assert config["tls"] == {"method": "ca", "cert": "leaf.crt", "key": "leaf.key"}
    assert config["session_ttl_seconds"] == 120


def test_host_alias_is_exclusive_with_bind_and_options_do_not_follow_command(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "--host", "localhost", "serve"])
    assert _parse().host == "localhost"
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "--host", "localhost", "--bind", "127.0.0.1", "serve"])
    with pytest.raises(SystemExit):
        _parse()
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "serve", "--bind", "127.0.0.1"])
    with pytest.raises(SystemExit):
        _parse()
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "service", "install", "--replace"])
    args = _parse()
    assert args.service_command == "install" and args.replace
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "setup-tls", "export"])
    assert _parse().mode == "export"


def test_tls_option_overlay_preserves_unmentioned_nested_values(tmp_path):
    config = load_server_config(tmp_path)
    save_server_config(tmp_path, {**config, "tls": {"method": "ca", "cert": "old.crt", "key": "old.key"}})
    overlaid = load_server_config(tmp_path, overrides={"tls": {"cert": "new.crt"}})
    assert overlaid["tls"] == {"method": "ca", "cert": "new.crt", "key": "old.key"}


def test_cli_starts_with_saved_server_extension_fields(tmp_path, monkeypatch):
    from amplifier_web import server
    path = config_path(tmp_path)
    path.parent.mkdir(parents=True)
    original = "port: 9321\ndebug:\n  profiling: true\n"
    path.write_text(original)
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "--data-dir", str(tmp_path),
                                     "--workspace", str(tmp_path), "--no-open", "serve"])
    monkeypatch.setattr("amplifier_web.settings_migration.migrate_settings", lambda *a, **kw: None)
    monkeypatch.setattr("amplifier_web.host.config.load_config", lambda *a, **kw: None)
    configurations = []
    app = object()
    def create_app(*args, server_config, **kwargs):
        configurations.append(server_config)
        return app
    monkeypatch.setattr(server, "create_app", create_app)
    launches = []
    def run(app, **kwargs):
        assert "host" not in kwargs and "port" not in kwargs
        assert [sock.getsockname()[1] for sock in kwargs["sock"]] == [9321]
        launches.append((app, kwargs))
    monkeypatch.setattr(web, "run_app", run)

    cli.main()
    assert configurations[0]["debug"] == {"profiling": True}
    assert launches[0][0] is app
    assert all(sock.fileno() == -1 for sock in launches[0][1]["sock"])
    assert path.read_text() == original


def test_task_control_attaches_after_async_application_factory(tmp_path, monkeypatch):
    import asyncio
    from amplifier_web import server, tls
    monkeypatch.setattr(tls, "ssl_context", lambda *a: None)
    monkeypatch.setattr("amplifier_web.settings_migration.migrate_settings", lambda *a: None)
    monkeypatch.setattr("amplifier_web.host.config.load_config", lambda *a: None)
    events = []
    app = web.Application()
    async def create(*args, **kwargs):
        events.append("created")
        return app
    monkeypatch.setattr(server, "create_app", create)
    class Runner:
        spec = object()                                     # The definition of the task that started the host.
        def attach(self, value):
            assert value is app
            events.append("attached")
        def phase(self, value):
            events.append(value)
    def run(factory, **kwargs):
        assert asyncio.run(factory) is app
        kwargs["print"]("listening")
    monkeypatch.setattr(web, "run_app", run)
    args = Namespace(port=None, workspace=str(tmp_path), no_open=True, bind=None, host=None,
                     public_origin=None, tls_cert=None, tls_key=None, session_ttl_seconds=None)
    cli._serve_unlocked(args, tmp_path, task_runner=Runner())
    assert events == ["created", "attached", "listening"]
    # The sign-in page reads it: only a host that its own task started names the Start menu.
    assert app["owner_task"] is Runner.spec


def test_a_host_that_a_person_started_has_no_task_definition(tmp_path, monkeypatch):
    from amplifier_web import server, tls
    monkeypatch.setattr(tls, "ssl_context", lambda *a: None)
    monkeypatch.setattr("amplifier_web.settings_migration.migrate_settings", lambda *a: None)
    monkeypatch.setattr("amplifier_web.host.config.load_config", lambda *a: None)
    app = web.Application()
    monkeypatch.setattr(server, "create_app", lambda *args, **kwargs: app)
    served = []
    monkeypatch.setattr(web, "run_app", lambda value, **kwargs: served.append(value))
    args = Namespace(port=None, workspace=str(tmp_path), no_open=True, bind=None, host=None,
                     public_origin=None, tls_cert=None, tls_key=None, session_ttl_seconds=None)
    cli._serve_unlocked(args, tmp_path)
    assert served == [app] and "owner_task" not in app


def test_nonloopback_serve_is_rejected_before_socket_binding(tmp_path, monkeypatch):
    args = Namespace(port=None, workspace=str(tmp_path), no_open=True, bind=["192.0.2.5"], host=None,
                     public_origin=None, tls_cert=None, tls_key=None, session_ttl_seconds=None)
    monkeypatch.setattr(web, "run_app", lambda *args, **kwargs: pytest.fail("unsafe configuration bound a socket"))
    with pytest.raises(ValueError, match="Non-loopback"):
        cli._serve(args, tmp_path)


def test_expected_service_failure_is_a_concise_cli_error(tmp_path, monkeypatch):
    from amplifier_web import deployment_service
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(tmp_path), 'service', 'install'])
    def fail(*args, **kwargs):
        raise RuntimeError('Definition has changed. Use --replace to save a backup.')
    monkeypatch.setattr(deployment_service, 'install', fail)
    with pytest.raises(SystemExit, match='Service install did not complete:.*--replace') as captured:
        cli.main()
    assert captured.value.__suppress_context__


def test_service_cli_reports_reused_definition_and_backup(tmp_path, monkeypatch, capsys):
    from amplifier_web import deployment_service
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(tmp_path), 'service', 'install'])
    monkeypatch.setattr(deployment_service, 'install', lambda *a, **kw: {'status': 'current', 'path': '/fixture/service'})
    cli.main()
    assert 'already matches' in capsys.readouterr().out
    monkeypatch.setattr(deployment_service, 'install', lambda *a, **kw: {'status': 'replaced', 'path': '/fixture/service', 'backup': '/fixture/service.backup-1'})
    cli.main()
    assert 'Previous definition saved at: /fixture/service.backup-1' in capsys.readouterr().out


@pytest.mark.parametrize('installed', [False, True])
@pytest.mark.parametrize('public_url', [None, 'https://configured-public.example'])
def test_default_launch_installs_or_starts_and_opens_only_when_ready(tmp_path, monkeypatch, installed, public_url):
    from amplifier_web import deployment_service as service, installation_health as health
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(tmp_path)])
    monkeypatch.setattr(service, 'managed_launchd', lambda home: installed)
    calls = []
    monkeypatch.setattr(service, 'install', lambda *a: calls.append('install'))
    monkeypatch.setattr(service, 'command', lambda name, data_dir=None: calls.append(name))
    async def ready(home, wait):
        assert wait == 60
        calls.append('ready')
        return {'ok': True, 'url': 'http://127.0.0.1:8941', 'message': 'Ready',
                'publicUrls': [public_url] if public_url else [], 'publicUrlsVerified': False}
    monkeypatch.setattr(health, 'status', ready)
    monkeypatch.setattr(cli.webbrowser, 'open', lambda url: calls.append(url))
    cli.main()
    assert calls == ['start' if installed else 'install', 'ready', public_url or 'http://127.0.0.1:8941']


def test_default_launch_failure_does_not_open_browser(tmp_path, monkeypatch):
    from amplifier_web import deployment_service as service, installation_health as health
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(tmp_path)])
    monkeypatch.setattr(service, 'managed_launchd', lambda home: True)
    monkeypatch.setattr(service, 'command', lambda name, data_dir=None: None)
    async def unavailable(*a, **kw):
        return {'ok': False, 'message': 'Not ready'}
    monkeypatch.setattr(health, 'status', unavailable)
    monkeypatch.setattr(cli.webbrowser, 'open', lambda url: pytest.fail('Opened unready app'))
    with pytest.raises(SystemExit):
        cli.main()


@pytest.mark.parametrize('ready', [True, False])
def test_service_start_checks_readiness_and_exit_status(tmp_path, monkeypatch, ready, capsys):
    from amplifier_web import deployment_service as service, installation_health as health
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(tmp_path), 'service', 'start'])
    calls = []
    monkeypatch.setattr(service, 'command', lambda name, data_dir=None: calls.append(name))
    async def check(home, wait):
        assert home == tmp_path and wait == 60
        return {'ok': ready, 'message': 'Ready' if ready else 'Still starting'}
    monkeypatch.setattr(health, 'status', check)
    if ready:
        cli.main()
    else:
        with pytest.raises(SystemExit) as error:
            cli.main()
        assert error.value.code == 1
    assert calls == ['start']
    assert ('Ready' if ready else 'Still starting') in capsys.readouterr().out


@pytest.mark.parametrize('command', ['start', 'stop', 'restart', 'status', 'logs', 'uninstall'])
def test_service_cli_binds_every_operation_to_selected_data_root(tmp_path, monkeypatch, command):
    from amplifier_web import deployment_service as service, installation_health as health
    from amplifier_web import application_generations, host_dependencies
    monkeypatch.setattr(application_generations, 'delegate', lambda: None)
    monkeypatch.setattr(host_dependencies, 'prepare_environment', lambda: None)
    options = ['--verbose'] if command == 'status' else []
    monkeypatch.setattr(sys, 'argv', [
        'amplifier-unified', '--data-dir', str(tmp_path), 'service', command, *options])
    calls = []
    monkeypatch.setattr(service, 'command',
                        lambda name, data_dir=None: calls.append((name, data_dir)))
    monkeypatch.setattr(service, 'uninstall',
                        lambda data_dir=None: calls.append(('uninstall', data_dir)))
    async def ready(home, wait, *, maintenance=False):
        assert home == tmp_path and maintenance is (command == 'status')
        return {'ok': True, 'message': 'Synthetic ready host'}
    monkeypatch.setattr(health, 'status', ready)
    cli.main()
    assert calls == [(command, tmp_path)]


def test_background_launcher_uses_platform_neutral_owned_service_check(tmp_path, monkeypatch):
    from amplifier_web import deployment_service as service, installation_health as health
    calls = []
    monkeypatch.setattr(service, 'managed', lambda home: home == tmp_path)
    monkeypatch.setattr(service, 'managed_unit',
                        lambda *a: pytest.fail('Caller selected the systemd backend itself'))
    monkeypatch.setattr(service, 'managed_launchd',
                        lambda *a: pytest.fail('Caller selected the launchd backend itself'))
    monkeypatch.setattr(service, 'install', lambda *a: pytest.fail('Existing owned definition was ignored'))
    monkeypatch.setattr(service, 'command',
                        lambda name, data_dir=None: calls.append((name, data_dir)))
    async def ready(home, wait):
        assert home == tmp_path and wait == 60
        return {'ok': True, 'message': 'Synthetic ready host'}
    monkeypatch.setattr(health, 'status', ready)
    cli._open_background_service(Namespace(workspace=str(tmp_path), no_open=True), tmp_path)
    assert calls == [('start', tmp_path)]


@pytest.fixture
def windows_cli_transport(monkeypatch):
    """Real caller/backend; only native identity/COM and OS path spelling adapted.

    On POSIX, Path.resolve cannot resolve a Windows drive. The CLI's existing
    address helper is supplied the lexical Windows address here; this does not
    replace the parser, dispatch, root comparison, definition or health checks.
    On native Windows, the real address helper is used unchanged.
    """
    import aiohttp
    from amplifier_web import application_generations, deployment_service, host_dependencies
    from amplifier_web import installation_health, windows_files, windows_service, windows_task_runtime
    root = Path(__file__).resolve().parents[1]
    for module in (cli, deployment_service, windows_service, windows_files):
        assert Path(module.__file__).resolve().is_relative_to(root), 'Wrong source checkout'
    sid = 'S-1-5-21-100-200-300-1001'
    value = windows_service.TaskSpec(
        sid, r'C:\Synthetic\Scripts\python.exe', r'C:\Synthetic\data-a',
        r'C:\Synthetic\workspace', r'C:\Synthetic\state', r'C:\Tools', 'a' * 32)
    state = {'xml': windows_service.task_xml(value), 'state': 4, 'exists': True, 'calls': []}
    monkeypatch.setattr(windows_files, '_API', lambda: SimpleNamespace(sid=sid))
    platform = SimpleNamespace(platform='win32')
    monkeypatch.setattr(deployment_service, 'sys', platform)
    monkeypatch.setattr(windows_service, 'sys', platform)
    monkeypatch.setattr(installation_health, 'sys', platform)
    if sys.platform != 'win32':
        monkeypatch.setattr(cli, '_data_dir', lambda path: PureWindowsPath(path))
    monkeypatch.setattr(application_generations, 'delegate', lambda: None)
    monkeypatch.setattr(host_dependencies, 'prepare_environment', lambda: None)
    monkeypatch.setattr(windows_service, '_powershell', lambda: r'C:\Windows\powershell.exe')
    monkeypatch.setattr(aiohttp.ClientSession, '_request',
                        lambda *a, **kw: pytest.fail('Service status must not send a health bearer'))
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a: pytest.fail('No browser permitted'))
    # Only the native private-file/handle seam is replaced. No receipt means a
    # scheduler Running observation must not send credentials or report ready.
    monkeypatch.setattr(windows_task_runtime, 'observe', lambda spec: None)
    def request_stop(spec, **kwargs):
        assert spec.data_dir == value.data_dir
        state['calls'].append('request_stop')
        state['state'] = 3
    monkeypatch.setattr(windows_task_runtime, 'request_stop', request_stop)
    async def one_observation(home, wait=0, *, maintenance=False):
        return await installation_health._status_once(home, maintenance=maintenance)
    # This fixture exercises root routing, not the 60-second readiness budget.
    monkeypatch.setattr(installation_health, 'status', one_observation)
    def run(argv, **kwargs):
        request = json.loads(kwargs['input'])
        operation = request['op']
        state['calls'].append(operation)
        assert request['sid'] == sid
        if operation != 'query':
            assert request['previous'] == state['xml']
        if operation == 'stop':
            state['state'] = 3
        elif operation == 'start':
            state['state'] = 4
        elif operation == 'remove':
            state['exists'] = False
        else:
            assert operation == 'query', 'No install/replace permitted'
        response = ({'exists': True, 'xml': state['xml'], 'state': state['state'],
                     'instances': int(state['state'] == 4), 'lastResult': 0}
                    if state['exists'] else {'exists': False})
        return SimpleNamespace(returncode=0, stdout=json.dumps(response).encode(), stderr=b'')
    monkeypatch.setattr(windows_service.subprocess, 'run', run)
    return state


@pytest.mark.parametrize('command', ['start', 'stop', 'restart', 'status', 'uninstall'])
@pytest.mark.parametrize('matching', [False, True])
def test_windows_service_cli_real_chain_root_boundary(windows_cli_transport, monkeypatch, command, matching, capsys):
    state = windows_cli_transport
    original = state['xml']
    selected = r'C:\Synthetic\data-a' if matching else r'C:\Synthetic\data-b'
    monkeypatch.setattr(sys, 'argv', [
        'amplifier-unified', '--data-dir', selected, 'service', command,
        *(['--verbose'] if command == 'status' else [])])
    # Native health deliberately cannot report ready, even for the right task.
    exits = not matching or command in {'start', 'restart', 'status'}
    if exits:
        with pytest.raises(SystemExit):
            cli.main()
    else:
        cli.main()
    assert state['xml'] == original
    if not matching:
        assert set(state['calls']) == {'query'}, 'Wrong root reached a task mutation'
        assert state['exists'] and state['state'] == 4
    else:
        mutations = [op for op in state['calls'] if op != 'query']
        assert mutations == {
            'start': ['start'], 'stop': ['request_stop'], 'restart': ['request_stop', 'start'],
            'status': [], 'uninstall': ['request_stop', 'remove'],
        }[command]
        assert state['exists'] == (command != 'uninstall')
        if command in {'start', 'restart', 'status'}:
            assert 'not ready' in capsys.readouterr().out


@pytest.mark.parametrize('ambient_argv', [
    pytest.param(['pytest'], id='empty-runner-args'),
    pytest.param(['pytest', '-q', '-p', 'no:cacheprovider'], id='pytest-plugin-args'),
    pytest.param(['pytest', '--unexpected-runner-option'], id='unknown-runner-option'),
])
def test_windows_default_launcher_refuses_before_setup_or_browser(tmp_path, monkeypatch, ambient_argv):
    from amplifier_web import application_generations, deployment, deployment_service, host_dependencies
    monkeypatch.setattr(application_generations, 'delegate', lambda: None)
    monkeypatch.setattr(host_dependencies, 'prepare_environment', lambda: None)
    # Exercise the actual test body independently of the runner/conftest's argv.
    monkeypatch.setattr(sys, 'argv', ambient_argv)
    monkeypatch.setattr(cli, 'sys', SimpleNamespace(
        platform='win32', argv=['amplifier-unified', '--data-dir', str(tmp_path)]))
    # argparse defaults to its own global sys.argv, not the CLI's platform model.
    monkeypatch.setattr(sys, 'argv', cli.sys.argv)
    monkeypatch.setattr(deployment, 'load_server_config',
                        lambda *a, **kw: pytest.fail('Default launcher must refuse before configuration creation'))
    monkeypatch.setattr(deployment_service, 'install', lambda *a: pytest.fail('No automatic Windows setup'))
    monkeypatch.setattr(cli, '_open_background_service', lambda *a: pytest.fail('No default service launch'))
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a: pytest.fail('No browser'))
    with pytest.raises(SystemExit, match='Windows default launcher remains unavailable'):
        cli.main()


@pytest.mark.parametrize("option", ["--help", "--version"])
def test_current_cli_entry_names_amplifier(monkeypatch, capsys, option):
    monkeypatch.setattr(sys, "argv", ["amplifier", option])
    with pytest.raises(SystemExit) as done:
        _parse()
    assert done.value.code == 0
    output = capsys.readouterr().out
    assert "amplifier" in output and "amplifier-unified" not in output and "Unified" not in output


def test_cli_main_service_stop_uses_shared_helper_and_rejects_replace(tmp_path, monkeypatch):
    from amplifier_web import application_generations, deployment_service, host_dependencies

    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    calls = []
    monkeypatch.setattr(deployment_service, "command", lambda name, data_dir: calls.append((name, Path(data_dir))))

    monkeypatch.setattr(sys, "argv", ["amplifier", "--data-dir", str(tmp_path), "service", "stop"])
    cli.main()
    assert calls == [("stop", tmp_path.resolve())]

    calls.clear()
    monkeypatch.setattr(sys, "argv", ["amplifier", "--data-dir", str(tmp_path), "service", "stop", "--replace"])
    with pytest.raises(SystemExit, match="Service stop did not complete: --replace is only valid with service install."):
        cli.main()
    assert calls == []

    def fail(name, data_dir):
        raise RuntimeError("stop refused")

    monkeypatch.setattr(deployment_service, "command", fail)
    monkeypatch.setattr(sys, "argv", ["amplifier", "--data-dir", str(tmp_path), "service", "stop"])
    with pytest.raises(SystemExit, match="Service stop did not complete: stop refused"):
        cli.main()


def test_run_service_stop_closes_headless_tray_on_windows_consumer_root(tmp_path, monkeypatch):
    from amplifier_web import deployment_service, windows_consumer_desktop as desktop
    root = tmp_path / "Amplifier"
    home = root / "app"
    home.mkdir(parents=True)
    events = []
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(deployment_service, "command", lambda name, data_dir: events.append(("service", name, Path(data_dir))))
    monkeypatch.setattr(desktop, "close_tray", lambda actual_root: events.append(("tray", Path(actual_root))) or [101])

    cli.run_service_stop(home)
    assert events == [("service", "stop", home), ("tray", root)]

    # Non-consumer data_dir (not named 'app') still stops the service cleanly without touching tray.
    events.clear()
    other = tmp_path / "custom-data"
    other.mkdir()
    cli.run_service_stop(other)
    assert events == [("service", "stop", other)]

    # Service stop failure skips tray close.
    events.clear()
    def refuse(name, data_dir):
        raise RuntimeError("busy")
    monkeypatch.setattr(deployment_service, "command", refuse)
    with pytest.raises(SystemExit, match="Service stop did not complete: busy"):
        cli.run_service_stop(home)
    assert events == []
