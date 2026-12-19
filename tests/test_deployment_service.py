from pathlib import Path
from types import SimpleNamespace
import os
import plistlib
import shlex
import shutil
import sys

import pytest

from amplifier_web import deployment_service
from amplifier_web.cli import _parse
from test_consumer_setup_discovery import account, script  # noqa: F401 — exact generated entrypoint fixture


@pytest.fixture(autouse=True)
def isolated_service_backend(tmp_path, monkeypatch):
    # These cases default to systemd; macOS cases select Darwin explicitly.
    # Never let the machine running the tests choose a real service manager.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", "")
    monkeypatch.setattr(deployment_service, "unit_path", lambda: tmp_path / "unit.service")
    monkeypatch.setattr(deployment_service, "launchd_path", lambda: tmp_path / "agent.plist")
    def unexpected(*args, **kwargs):
        pytest.fail("Service manager calls must be mocked by the test")
    monkeypatch.setattr(deployment_service, "_systemctl", unexpected)
    monkeypatch.setattr(deployment_service, "_launchctl", unexpected)


def test_install_refuses_unmanaged_unit(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    unit.write_text("[Service]\n")
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    with pytest.raises(RuntimeError, match="unmanaged"):
        deployment_service.install(tmp_path / "data")


def test_install_replace_backs_up_unmanaged_unit_only_when_explicit(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    unit.write_text("[Service]\nExecStart=/old/host\n")
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: None)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/usr/bin/amplifier")
    deployment_service.install(tmp_path / "data", replace=True)
    backups = list(tmp_path.glob("amplifier-unified.service.backup-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == "[Service]\nExecStart=/old/host\n"
    assert deployment_service.MARKER in unit.read_text()


def test_generated_exec_start_uses_top_level_options_before_serve(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: None)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/usr/bin/amplifier")
    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)
    # SIGTERM reaches the host first; its final SIGKILL still covers the cgroup.
    assert 'KillMode=mixed\n' in unit.read_text()
    assert 'Description=Amplifier\n' in unit.read_text()
    exec_start = next(line.removeprefix("ExecStart=") for line in unit.read_text().splitlines()
                      if line.startswith("ExecStart="))
    command = shlex.split(exec_start)
    assert command == ["/usr/bin/amplifier", "--no-open", "--data-dir", str(data_dir),
                       "--workspace", str(workspace), "serve"]
    monkeypatch.setattr(sys, "argv", command)
    args = _parse()
    assert args.command == "serve"
    assert args.data_dir == str(data_dir)
    assert args.workspace == str(workspace)


@pytest.mark.parametrize("entry", ["current", "other-app", "other-prefix", "other-distribution", "missing"])
def test_script_service_uses_only_its_own_generated_amplifier_entry(script, monkeypatch, entry):
    registered = script.service.read_bytes()
    launcher = script.launcher.with_name("amplifier")
    script.launcher.rename(launcher)
    link = script.link.with_name("amplifier")
    link.symlink_to(launcher)
    monkeypatch.setattr(sys, "prefix", str(script.prefix))
    monkeypatch.setattr(deployment_service.shutil, "which", lambda name: str(link) if name == "amplifier" else None)
    if entry == "other-app":
        launcher.write_text("#!" + str(script.python) + "\nfrom amplifier_app_cli.main import main\nmain()\n")
    elif entry == "other-prefix":
        monkeypatch.setattr(sys, "prefix", str(script.prefix.parent / "another-app"))
    elif entry == "other-distribution":
        script.metadata.write_text("Name: amplifier-app-cli\nVersion: 1.0.0\n")
    elif entry == "missing":
        launcher.unlink()
    command, *_ = deployment_service._service_values(script.paths["home"], script.paths["workspace"])
    if entry == "current":
        assert command[0] == str(link)
    else:
        assert command[:3] == [sys.executable, "-m", "amplifier_web"]
    assert script.service.read_bytes() == registered


def test_install_replace_creates_private_timestamped_backup(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: None)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/usr/bin/amplifier")
    deployment_service.install(tmp_path / "data")
    original = unit.read_bytes()
    assert deployment_service.install(tmp_path / "data")['status'] == 'current'
    unit.write_text(unit.read_text().replace("RestartSec=5", "RestartSec=9"))
    customized = unit.read_bytes()
    with pytest.raises(RuntimeError, match="--replace"):
        deployment_service.install(tmp_path / "data")
    assert unit.read_bytes() == customized
    result = deployment_service.install(tmp_path / "data", replace=True)
    backups = list(tmp_path.glob("amplifier-unified.service.backup-*"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600
    assert backups[0].read_bytes() == customized and unit.read_bytes() == original
    assert result['backup'] == str(backups[0]) and result['status'] == 'replaced'


def test_repeat_systemd_install_starts_without_rewrite_backup_or_restart(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/usr/bin/amplifier")
    first = deployment_service.install(tmp_path / 'data', tmp_path)
    path = Path(first['path'])
    original, modified = path.read_bytes(), path.stat().st_mtime_ns
    calls.clear()
    result = deployment_service.install(tmp_path / 'data', tmp_path)
    assert result['status'] == 'current'
    assert path.read_bytes() == original and path.stat().st_mtime_ns == modified
    assert not list(tmp_path.glob('*.backup-*'))
    assert calls == [('daemon-reload',), ('enable', deployment_service.UNIT_NAME), ('start', deployment_service.UNIT_NAME)]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_replacement_can_preserve_a_stopped_service(tmp_path, monkeypatch, platform):
    import hashlib
    monkeypatch.setattr(sys, "platform", platform)
    calls = []
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(deployment_service, "_launchd_loaded", lambda uid: False)
    monkeypatch.setattr(deployment_service, "_launchd_bootout", lambda uid: pytest.fail("Do not stop on no-start"))
    monkeypatch.setattr(deployment_service, "_launchd_bootstrap", lambda uid: pytest.fail("Do not start on no-start"))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/old/bin/amplifier")
    first = deployment_service.install(tmp_path / "data", tmp_path, start=False)
    path = Path(first["path"])
    previous = path.read_bytes()
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/new/bin/amplifier")
    result = deployment_service.install(tmp_path / "data", tmp_path, replace=True, start=False,
        expected_registration_sha256=hashlib.sha256(previous).hexdigest())
    assert result["status"] == "replaced" and path.read_bytes() != previous
    assert Path(result["backup"]).read_bytes() == previous
    assert not any(call[0] in {"start", "restart", "stop"} for call in calls)


def test_no_start_mac_replacement_refuses_loaded_service_before_writing(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "_launchd_loaded", lambda uid: False)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/old/bin/amplifier")
    first = deployment_service.install(tmp_path / "data", tmp_path, start=False)
    path = Path(first["path"])
    previous = path.read_bytes()
    monkeypatch.setattr(deployment_service, "_launchd_loaded", lambda uid: True)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/new/bin/amplifier")
    with pytest.raises(RuntimeError, match="must be stopped"):
        deployment_service.install(tmp_path / "data", tmp_path, replace=True, start=False,
            expected_registration_sha256=hashlib.sha256(previous).hexdigest())
    assert path.read_bytes() == previous


def test_legacy_shutdown_upgrade_preserves_installed_launch_and_private_backup(tmp_path, monkeypatch):
    path = deployment_service.unit_path()
    original = (deployment_service.MARKER + '\n[Unit]\nDescription=Owned app\n\n[Service]\n'
                'ExecStart=/retained/bin/amplifier-unified --no-open --data-dir ' + str(tmp_path) + ' --workspace /retained serve\n'
                'Environment="PATH=/custom/bin:/usr/bin"\nRestartSec=9\n\n[Install]\nWantedBy=default.target\n')
    path.write_text(original)
    calls = []
    monkeypatch.setattr(deployment_service, '_systemctl', lambda *a, **k: calls.append((a, k)))
    deployment_service.prepare_managed_shutdown(tmp_path)
    assert path.read_text() == original.replace('[Service]\n', '[Service]\nKillMode=mixed\n')
    backup, = tmp_path.glob('unit.service.backup-*')
    assert backup.read_text() == original
    assert backup.stat().st_mode & 0o777 == path.stat().st_mode & 0o777 == 0o600
    modified = path.stat().st_mtime_ns
    deployment_service.prepare_managed_shutdown(tmp_path)
    assert path.stat().st_mtime_ns == modified and len(list(tmp_path.glob('*.backup-*'))) == 1
    assert calls == [(('daemon-reload',), {'timeout': 30})] * 2


@pytest.mark.parametrize('selection', ['unmanaged', 'other-root', 'explicit-policy', 'other-platform'])
def test_shutdown_preparation_leaves_other_owners_and_operator_policy_unchanged(tmp_path, monkeypatch, selection):
    path = deployment_service.unit_path()
    content = deployment_service.MARKER + '\n[Service]\nExecStart=/bin/amplifier-unified --no-open --data-dir ' + str(tmp_path) + ' --workspace /retained serve\n'
    if selection == 'unmanaged':
        content = content.replace(deployment_service.MARKER, '# Custom service')
    elif selection == 'other-root':
        content = content.replace(str(tmp_path), '/another/data/root')
    elif selection == 'explicit-policy':
        content += 'KillMode = control-group\n'
    else:
        monkeypatch.setattr(sys, 'platform', 'darwin')
    path.write_text(content)
    deployment_service.prepare_managed_shutdown(tmp_path)
    assert path.read_text() == content and not list(tmp_path.glob('*.backup-*'))


@pytest.mark.parametrize('selection', ['prefix', 'workspace', 'environment', 'comment', 'other-program',
                                     'duplicate-launch', 'reset-launch', 'expansion', 'continuation'])
def test_shutdown_migration_requires_exact_generated_launch_root(tmp_path, selection):
    path = deployment_service.unit_path()
    root = tmp_path / 'unified'
    launch = f'ExecStart=/bin/amplifier-unified --no-open --data-dir {root} --workspace /workspace serve\n'
    content = deployment_service.MARKER + '\n[Service]\n' + launch
    if selection == 'prefix':
        content = content.replace(str(root), str(root) + '-prod')
    elif selection in {'workspace', 'environment', 'comment'}:
        content = content.replace(str(root), '/other-root')
        if selection == 'workspace':
            content = content.replace('/workspace', str(root))
        else:
            content += (f'Environment="ROOT={root}"\n' if selection == 'environment' else f'# {root}\n')
    elif selection == 'other-program':
        content = content.replace('/bin/amplifier-unified', '/bin/another-app')
    elif selection == 'duplicate-launch':
        content += launch.replace(str(root), '/other-root')
    elif selection == 'reset-launch':
        content += 'ExecStart=\n'
    elif selection == 'expansion':
        content = content.replace(str(root), '$DATA_ROOT') + f'Environment="DATA_ROOT={root}"\n'
    else:
        content = content.replace(' --workspace', ' \\\n --workspace')
    path.write_text(content)
    before = path.stat().st_mtime_ns
    deployment_service.prepare_managed_shutdown(root)
    assert path.read_text() == content and path.stat().st_mtime_ns == before
    assert not list(tmp_path.glob('*.backup-*'))


@pytest.mark.parametrize('module_launch', [False, True])
def test_shutdown_migration_accepts_installer_command_including_spaces(tmp_path, monkeypatch, module_launch):
    calls = []
    monkeypatch.setattr(deployment_service, '_systemctl', lambda *a, **k: calls.append(a))
    monkeypatch.setattr(deployment_service, '_script_executable', lambda: None if module_launch else '/retained tools/amplifier')
    root = tmp_path / 'data with spaces'
    deployment_service.install(root, tmp_path / 'workspace with spaces')
    path = deployment_service.unit_path()
    legacy = path.read_text().replace('KillMode=mixed\n', '')
    path.write_text(legacy)
    calls.clear()
    deployment_service.prepare_managed_shutdown(root)
    assert calls == [('daemon-reload',)]
    assert path.read_text() == legacy.replace('[Service]\n', '[Service]\nKillMode=mixed\n')


def test_failed_reload_is_retried_without_another_backup_or_rewrite(tmp_path, monkeypatch):
    path = deployment_service.unit_path()
    path.write_text(deployment_service.MARKER + '\n[Service]\nExecStart=/bin/amplifier-unified --no-open --data-dir /data --workspace /workspace serve\n')
    calls = []
    def reload(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError('User bus temporarily unavailable')
    monkeypatch.setattr(deployment_service, '_systemctl', reload)
    with pytest.raises(RuntimeError, match='User bus'):
        deployment_service.command('restart')
    assert calls == [('daemon-reload',)]
    changed = path.read_bytes(), path.stat().st_mtime_ns
    deployment_service.command('restart')
    assert calls == [('daemon-reload',), ('daemon-reload',), ('restart', deployment_service.UNIT_NAME)]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == changed
    assert len(list(tmp_path.glob('*.backup-*'))) == 1


@pytest.mark.parametrize('operation', ['start', 'stop', 'restart'])
def test_service_commands_prepare_shutdown_policy_first(tmp_path, monkeypatch, operation):
    path = deployment_service.unit_path()
    path.write_text(deployment_service.MARKER + '\n[Service]\nExecStart=/bin/amplifier-unified --no-open --data-dir /data --workspace /workspace serve\n')
    calls = []
    monkeypatch.setattr(deployment_service, '_systemctl', lambda *a, **k: calls.append(a))
    deployment_service.command(operation)
    assert calls == [('daemon-reload',), (operation, deployment_service.UNIT_NAME)]
    assert 'KillMode=mixed\n' in path.read_text()


def test_uninstall_absent_unit_does_not_disable_service(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(deployment_service, "unit_path", lambda: tmp_path / "missing.service")
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: calls.append(args))
    deployment_service.uninstall()
    assert calls == []


def test_uninstall_unmanaged_unit_does_not_disable_service(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    unit.write_text("[Service]\n")
    calls = []
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(RuntimeError, match="unmanaged"):
        deployment_service.uninstall()
    assert calls == []


def test_uninstall_preserves_unit_when_stop_or_disable_fails(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    unit.write_text(deployment_service.MARKER + "\n[Service]\n")
    calls = []
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    def failing_systemctl(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("systemd user bus is unavailable")
    monkeypatch.setattr(deployment_service, "_systemctl", failing_systemctl)
    with pytest.raises(RuntimeError, match="user bus"):
        deployment_service.uninstall()
    assert unit.exists()
    assert calls == [("disable", "--now", deployment_service.UNIT_NAME)]


def test_current_process_must_have_systemd_invocation_and_our_cgroup(tmp_path, monkeypatch):
    monkeypatch.setattr(deployment_service, "managed_unit", lambda data_dir: True)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    assert not deployment_service.current_process_is_unit_managed(tmp_path)
    monkeypatch.setenv("INVOCATION_ID", "unit-invocation")
    monkeypatch.setattr(deployment_service.Path, "read_text",
                        lambda path: "0::/user.slice/user-1000.slice/user@1000.service/app.slice/amplifier-unified.service\n")
    assert deployment_service.current_process_is_unit_managed(tmp_path)


def _unit_environment_path(unit):
    assignment = next(line.removeprefix("Environment=") for line in unit.read_text().splitlines()
                      if line.startswith("Environment="))
    # systemd accepts quoted assignments and expands %% to literal %.
    return shlex.split(assignment)[0].removeprefix("PATH=").replace("%%", "%")


@pytest.mark.parametrize("location", ["snap/bin", "custom tools/bin", "literal%h/bin", 'quote"and\\slash/bin'])
def test_installed_service_can_find_uv_from_installer_path(tmp_path, monkeypatch, location):
    uv_dir = tmp_path / location
    uv_dir.mkdir(parents=True)
    uv = uv_dir / "uv"
    # A lexical executable path matters for dispatchers such as /snap/bin/uv.
    dispatcher = tmp_path / "dispatcher"
    dispatcher.write_text("#!/bin/sh\nexit 0\n")
    dispatcher.chmod(0o755)
    uv.symlink_to(dispatcher)
    installer_path = str(uv_dir) + os.pathsep + os.defpath
    monkeypatch.setenv("PATH", installer_path)
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: None)
    deployment_service.install(tmp_path / "data", tmp_path)
    service_path = _unit_environment_path(unit)
    assert service_path.startswith(installer_path + os.pathsep)
    assert shutil.which("uv", path=service_path) == str(uv)
    # Exercise the actual runtime discovery, not only the generated text.
    monkeypatch.setenv("PATH", service_path)
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "data"))
    from amplifier_web.runtime import RuntimeManager
    assert RuntimeManager()._command()[0] == str(uv)


def test_replacing_service_restarts_it_to_apply_new_environment(tmp_path, monkeypatch):
    unit = tmp_path / "amplifier-unified.service"
    unit.write_text(deployment_service.MARKER + "\n[Service]\nEnvironment=PATH=/old/bin\n")
    calls = []
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setenv("PATH", "/snap/bin:/usr/bin:/bin")
    deployment_service.install(tmp_path / "data", tmp_path, replace=True)
    assert calls == [("daemon-reload",), ("enable", deployment_service.UNIT_NAME),
                     ("restart", deployment_service.UNIT_NAME)]
    assert _unit_environment_path(unit).startswith("/snap/bin:/usr/bin:/bin:")


def test_missing_path_uses_portable_default(tmp_path, monkeypatch):
    monkeypatch.delenv("PATH", raising=False)
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: None)
    deployment_service.install(tmp_path / "data", tmp_path)
    assert set(_unit_environment_path(unit).split(os.pathsep)) >= {"/bin", "/usr/bin", str(Path.home() / ".local/bin"), str(Path.home() / ".cargo/bin")}


@pytest.mark.parametrize("value", ["/bin\n[Service]\nExecStart=/bad", "/bin\r", "/bin\x01"])
def test_path_control_characters_cannot_inject_unit_directives(tmp_path, monkeypatch, value):
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setenv("PATH", value)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: pytest.fail("invalid PATH"))
    with pytest.raises(ValueError, match="PATH"):
        deployment_service.install(tmp_path / "data", tmp_path)
    assert not unit.exists()


@pytest.mark.parametrize("selection", ["default", "xdg", "explicit"])
def test_service_pins_shell_shared_root_before_systemd_changes_environment(tmp_path, monkeypatch, selection):
    monkeypatch.delenv("AMPLIFIER_SESSION_STATE_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "owner")
    expected = tmp_path / "owner" / ".local" / "state" / "amplifier" / "sessions"
    if selection == "xdg":
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        expected = tmp_path / "state" / "amplifier" / "sessions"
    elif selection == "explicit":
        expected = tmp_path / 'shared %h "state"'
        monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(expected))
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    monkeypatch.setattr(deployment_service, "_systemctl", lambda *args, **kwargs: None)
    deployment_service.install(tmp_path / "data", tmp_path)
    line = next(row.removeprefix("Environment=") for row in unit.read_text().splitlines()
                if row.startswith('Environment="AMPLIFIER_SESSION_STATE_HOME='))
    resolved = shlex.split(line)[0].split("=", 1)[1].replace("%%", "%")
    assert resolved == str(expected)
    assert not expected.exists(), "Resolving the namespace must not create shared state"


def test_shared_state_control_characters_cannot_inject_unit_directives(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(tmp_path / "bad\npath"))
    unit = tmp_path / "amplifier-unified.service"
    monkeypatch.setattr(deployment_service, "unit_path", lambda: unit)
    with pytest.raises(ValueError, match="control characters"):
        deployment_service.install(tmp_path / "data", tmp_path)
    assert not unit.exists()


def _macos_launchctl(monkeypatch, calls):
    def run(*args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "print":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(deployment_service, "_launchctl", run)


def test_macos_install_writes_private_launch_agent_and_bootstraps(tmp_path, monkeypatch):
    plist = tmp_path / "Library" / "LaunchAgents" / "com.microsoft.amplifier-unified.plist"
    calls = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "launchd_path", lambda: plist)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/opt/homebrew/bin/amplifier")
    monkeypatch.setenv("PATH", "/custom/bin:/usr/bin:/bin")
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(tmp_path / "shared-state"))
    _macos_launchctl(monkeypatch, calls)

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)

    with plist.open("rb") as stream:
        contents = plistlib.load(stream)
    assert contents["Label"] == deployment_service.LAUNCHD_LABEL
    assert contents["AmplifierUnifiedMarker"] == deployment_service.LAUNCHD_MARKER
    assert contents["ProgramArguments"] == [
        "/opt/homebrew/bin/amplifier", "--no-open", "--data-dir", str(data_dir),
        "--workspace", str(workspace), "serve",
    ]
    assert contents["WorkingDirectory"] == str(workspace)
    assert contents["EnvironmentVariables"]["PATH"].startswith("/custom/bin:/usr/bin:/bin:")
    assert contents["EnvironmentVariables"]["AMPLIFIER_SESSION_STATE_HOME"] == str(tmp_path / "shared-state")
    assert contents["EnvironmentVariables"]["AMPLIFIER_UNIFIED_LAUNCHD_LABEL"] == deployment_service.LAUNCHD_LABEL
    assert Path(contents["StandardOutPath"]).parent == data_dir / "logs"
    assert plist.stat().st_mode & 0o777 == 0o600
    assert ("bootout", f"gui/{os.getuid()}/{deployment_service.LAUNCHD_LABEL}") in [call[0] for call in calls]
    assert ("bootstrap", f"gui/{os.getuid()}", str(plist)) in [call[0] for call in calls]


def test_macos_install_refuses_unmanaged_launch_agent(tmp_path, monkeypatch):
    plist = tmp_path / "agent.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    with plist.open("wb") as stream:
        plistlib.dump({"Label": deployment_service.LAUNCHD_LABEL}, stream)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "launchd_path", lambda: plist)
    with pytest.raises(RuntimeError, match="unmanaged"):
        deployment_service.install(tmp_path / "data")


@pytest.mark.parametrize('loaded', [True, False])
def test_repeat_macos_install_reuses_definition_and_only_bootstraps_if_unloaded(tmp_path, monkeypatch, loaded):
    calls = []
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(deployment_service.shutil, 'which', lambda name: '/usr/bin/amplifier-unified')
    _macos_launchctl(monkeypatch, calls)
    first = deployment_service.install(tmp_path / 'data', tmp_path)
    path = Path(first['path'])
    original, modified = path.read_bytes(), path.stat().st_mtime_ns
    calls.clear()
    monkeypatch.setattr(deployment_service, '_launchd_loaded', lambda uid: loaded)
    result = deployment_service.install(tmp_path / 'data', tmp_path)
    assert result['status'] == 'current'
    assert path.read_bytes() == original and path.stat().st_mtime_ns == modified
    assert not list(tmp_path.glob('*.backup-*'))
    assert [call[0][0] for call in calls] == ([] if loaded else ['bootstrap'])


def test_changed_macos_definition_is_preserved_until_explicit_private_backup(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(deployment_service.shutil, 'which', lambda name: '/usr/bin/amplifier-unified')
    _macos_launchctl(monkeypatch, calls)
    first = deployment_service.install(tmp_path / 'data', tmp_path)
    path = Path(first['path'])
    original = path.read_bytes()
    calls.clear()
    with pytest.raises(RuntimeError, match='definition has changed'):
        deployment_service.install(tmp_path / 'new-data', tmp_path)
    assert path.read_bytes() == original and calls == []
    assert not (tmp_path / 'new-data').exists()
    result = deployment_service.install(tmp_path / 'new-data', tmp_path, replace=True)
    backup = Path(result['backup'])
    assert result['status'] == 'replaced' and backup.read_bytes() == original
    assert backup.stat().st_mode & 0o777 == 0o600


def test_macos_service_command_restarts_launch_agent(tmp_path, monkeypatch):
    plist = tmp_path / "agent.plist"
    calls = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "launchd_path", lambda: plist)
    monkeypatch.setattr(deployment_service, "managed_launchd", lambda data_dir=None: True)
    _macos_launchctl(monkeypatch, calls)

    deployment_service.command("restart")

    commands = [call[0] for call in calls]
    assert commands[0] == ("bootout", f"gui/{os.getuid()}/{deployment_service.LAUNCHD_LABEL}")
    assert ("bootstrap", f"gui/{os.getuid()}", str(plist)) in commands


def test_macos_service_logs_uses_installed_launch_agent_paths(tmp_path, monkeypatch):
    plist = tmp_path / "agent.plist"
    stdout, stderr = tmp_path / "custom-data" / "logs" / "launchd.out.log", tmp_path / "custom-data" / "logs" / "launchd.err.log"
    plistlib.dump({
        "Label": deployment_service.LAUNCHD_LABEL,
        "AmplifierUnifiedMarker": deployment_service.LAUNCHD_MARKER,
        "StandardOutPath": str(stdout),
        "StandardErrorPath": str(stderr),
    }, plist.open("wb"))
    calls = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "launchd_path", lambda: plist)
    monkeypatch.setattr(deployment_service, "managed_launchd", lambda data_dir=None: True)
    monkeypatch.setattr(deployment_service.subprocess, "run",
                        lambda args, **kwargs: calls.append((args, kwargs)))

    deployment_service.command("logs")

    assert calls == [(["tail", "-n", "100", str(stdout), str(stderr)], {"check": False})]


def test_macos_current_process_requires_managed_launch_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "managed_launchd", lambda data_dir=None: True)
    monkeypatch.delenv("AMPLIFIER_UNIFIED_LAUNCHD_LABEL", raising=False)
    assert not deployment_service.current_process_is_unit_managed(tmp_path)
    monkeypatch.setenv("AMPLIFIER_UNIFIED_LAUNCHD_LABEL", deployment_service.LAUNCHD_LABEL)
    assert deployment_service.current_process_is_unit_managed(tmp_path)


def test_macos_managed_restart_uses_launchctl(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service.os, "getuid", lambda: 501)
    assert deployment_service.managed_restart_command() == (
        "launchctl", "kickstart", "-k", "gui/501/" + deployment_service.LAUNCHD_LABEL,
    )


@pytest.mark.parametrize('loaded', [True, False])
def test_macos_start_reuses_registered_job_without_restarting(monkeypatch, loaded):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(deployment_service, 'managed_launchd', lambda: True)
    monkeypatch.setattr(deployment_service, '_launchd_loaded', lambda uid: loaded)
    calls = []
    monkeypatch.setattr(deployment_service, '_launchctl', lambda *a, **kw: calls.append(a) or SimpleNamespace(returncode=0))
    deployment_service.command('start')
    assert calls == ([('kickstart', f'gui/{os.getuid()}/{deployment_service.LAUNCHD_LABEL}')] if loaded else
                     [('bootstrap', f'gui/{os.getuid()}', str(deployment_service.launchd_path()))])


def test_macos_start_keeps_bootstrap_failure_visible(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(deployment_service, 'managed_launchd', lambda: True)
    monkeypatch.setattr(deployment_service, '_launchd_loaded', lambda uid: False)
    monkeypatch.setattr(deployment_service, '_launchctl', lambda *a, **kw: SimpleNamespace(returncode=5, stderr='Input/output error', stdout=''))
    with pytest.raises(RuntimeError, match='Input/output error'):
        deployment_service.command('start')


@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_anonymous_download_mode_survives_service_replacement(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(sys, 'platform', platform)
    monkeypatch.setattr(deployment_service, '_systemctl', lambda *a, **kw: None)
    monkeypatch.setattr(deployment_service, '_launchctl', lambda *a, **kw: SimpleNamespace(returncode=1 if a[0] == 'print' else 0))
    monkeypatch.setattr(deployment_service.shutil, 'which', lambda _: '/fixture/amplifier-unified')
    def enabled():
        if platform == 'linux':
            return 'Environment="AMPLIFIER_GITHUB_ACCESS=anonymous"' in (tmp_path / 'unit.service').read_text()
        return plistlib.loads((tmp_path / 'agent.plist').read_bytes())['EnvironmentVariables'].get('AMPLIFIER_GITHUB_ACCESS') == 'anonymous'
    monkeypatch.setenv('AMPLIFIER_GITHUB_ACCESS', 'anonymous')
    deployment_service.install(tmp_path / 'data', tmp_path, replace=True)
    assert enabled()
    monkeypatch.delenv('AMPLIFIER_GITHUB_ACCESS')
    deployment_service.install(tmp_path / 'data', tmp_path, replace=True)
    assert enabled()
    monkeypatch.setenv('AMPLIFIER_GITHUB_ACCESS', 'auto')
    deployment_service.install(tmp_path / 'data', tmp_path, replace=True)
    assert not enabled()


def test_windows_dispatch_never_falls_through_to_systemd_or_launchd(tmp_path, monkeypatch):
    from amplifier_web import windows_service
    monkeypatch.setattr(sys, "platform", "win32")
    calls = []
    monkeypatch.setattr(windows_service, "install", lambda *a, **kw: calls.append(("install", a, kw)) or {"status": "installed"})
    monkeypatch.setattr(windows_service, "command", lambda *a: calls.append(("command", a)))
    monkeypatch.setattr(windows_service, "uninstall", lambda *a: calls.append(("uninstall", a)))
    monkeypatch.setattr(windows_service, "managed", lambda root: root == tmp_path)
    monkeypatch.setattr(windows_service, "current_process_is_managed", lambda root: False)
    monkeypatch.setattr(windows_service, "managed_restart_command", lambda: ("owned-restart",))
    assert deployment_service.install(tmp_path, tmp_path, replace=True)["status"] == "installed"
    deployment_service.command("stop", tmp_path)
    deployment_service.uninstall(tmp_path)
    assert deployment_service.managed(tmp_path)
    assert not deployment_service.current_process_is_unit_managed(tmp_path)
    assert deployment_service.managed_restart_command() == ("owned-restart",)
    assert calls == [("install", (tmp_path, tmp_path), {"replace": True}),
                     ("command", ("stop", tmp_path)), ("uninstall", (tmp_path,))]


def test_macos_launchd_wraps_with_service_helper_app_when_installed(tmp_path, monkeypatch):
    from amplifier_web import consumer_setup_discovery
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "_launchctl",
                        lambda *a, **kw: SimpleNamespace(returncode=1 if a[0] == "print" else 0, stdout="", stderr=""))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/fixture/bin/amplifier-unified")
    helper = tmp_path / "Applications" / deployment_service.MACOS_SERVICE_HELPER_RELATIVE
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", str(helper))

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    data_dir.mkdir(mode=0o700); workspace.mkdir(mode=0o700)
    result = deployment_service.install(data_dir, workspace)
    assert result["status"] == "installed"

    plist_bytes = (tmp_path / "agent.plist").read_bytes()
    plist = plistlib.loads(plist_bytes)
    expected_inner = ["/fixture/bin/amplifier-unified", "--no-open", "--data-dir",
                      str(data_dir.resolve()), "--workspace", str(workspace.resolve()), "serve"]
    assert plist["ProgramArguments"] == [str(helper), *expected_inner]
    assert plist["AssociatedBundleIdentifiers"] == [deployment_service.MACOS_APP_BUNDLE_ID]
    assert plist["KeepAlive"] is True
    assert plist["ThrottleInterval"] == deployment_service.LAUNCHD_THROTTLE_INTERVAL
    assert deployment_service.managed_launchd(data_dir)
    assert deployment_service.registration_targets(
        plist_bytes, home=data_dir.resolve(), launcher="/fixture/bin/amplifier-unified",
        workspace=workspace.resolve(),
        ownership=plist["EnvironmentVariables"]["AMPLIFIER_SESSION_STATE_HOME"],
    )
    discovered_command, discovered = consumer_setup_discovery._definition(plist_bytes)
    assert discovered["home"] == data_dir.resolve()
    assert discovered["workspace"] == workspace.resolve()
    assert discovered_command == expected_inner

    forged_assoc = dict(plist, AssociatedBundleIdentifiers=["com.example.other"])
    with pytest.raises(ValueError, match="customized"):
        consumer_setup_discovery._definition(plistlib.dumps(forged_assoc))
    for bad_value, fmt in [
        (1, plistlib.FMT_XML),
        (True, plistlib.FMT_XML),
        (None, plistlib.FMT_BINARY),
    ]:
        forged_throttle = dict(plist, ThrottleInterval=bad_value)
        forged_bytes = plistlib.dumps(forged_throttle, fmt=fmt)
        with pytest.raises(ValueError, match="customized"):
            consumer_setup_discovery._definition(forged_bytes)
        assert not deployment_service.registration_targets(
            forged_bytes, home=data_dir.resolve(), launcher="/fixture/bin/amplifier-unified",
            workspace=workspace.resolve(),
            ownership=plist["EnvironmentVariables"]["AMPLIFIER_SESSION_STATE_HOME"],
        )
    # Legacy plists without ThrottleInterval remain accepted across both validators.
    legacy_plist = {k: v for k, v in plist.items() if k != "ThrottleInterval"}
    legacy_bytes = plistlib.dumps(legacy_plist)
    assert deployment_service.registration_targets(
        legacy_bytes, home=data_dir.resolve(), launcher="/fixture/bin/amplifier-unified",
        workspace=workspace.resolve(),
        ownership=plist["EnvironmentVariables"]["AMPLIFIER_SESSION_STATE_HOME"],
    )
    assert consumer_setup_discovery._definition(legacy_bytes)[0] == expected_inner
    forged_wrapper = dict(plist, ProgramArguments=["/tmp/evil-wrapper", *expected_inner])
    with pytest.raises(ValueError, match="different launcher"):
        consumer_setup_discovery._definition(plistlib.dumps(forged_wrapper))


def test_macos_launchd_headless_install_omits_service_helper_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "_launchctl",
                        lambda *a, **kw: SimpleNamespace(returncode=1 if a[0] == "print" else 0, stdout="", stderr=""))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/fixture/bin/amplifier-unified")
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", "")

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)
    plist = plistlib.loads((tmp_path / "agent.plist").read_bytes())
    assert plist["ProgramArguments"][0] == "/fixture/bin/amplifier-unified"
    assert "AssociatedBundleIdentifiers" not in plist
    assert plist["ThrottleInterval"] == deployment_service.LAUNCHD_THROTTLE_INTERVAL


def test_prepare_managed_shutdown_migrates_legacy_macos_launchd_for_helper_app(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    def fake_launchctl(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1 if args[0] == "print" else 0, stdout="", stderr="")
    monkeypatch.setattr(deployment_service, "_launchctl", fake_launchctl)
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/fixture/bin/amplifier-unified")
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", "")

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)
    plist_path = tmp_path / "agent.plist"
    before = plistlib.loads(plist_path.read_bytes())
    assert before["ProgramArguments"][0] == "/fixture/bin/amplifier-unified"
    assert "AssociatedBundleIdentifiers" not in before

    helper = tmp_path / "Applications" / deployment_service.MACOS_SERVICE_HELPER_RELATIVE
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", str(helper))

    calls.clear()
    deployment_service.command("restart", data_dir)
    migrated = plistlib.loads(plist_path.read_bytes())
    assert migrated["ProgramArguments"] == [str(helper), *before["ProgramArguments"]]
    assert migrated["AssociatedBundleIdentifiers"] == [deployment_service.MACOS_APP_BUNDLE_ID]
    assert len(list(tmp_path.glob("agent.plist.backup-*"))) == 1
    assert any(c[0] == "bootout" for c in calls) and any(c[0] == "bootstrap" for c in calls)

    deployment_service.prepare_managed_shutdown(data_dir)
    assert len(list(tmp_path.glob("agent.plist.backup-*"))) == 1


def test_prepare_managed_shutdown_leaves_customized_macos_launchd_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "_launchctl",
                        lambda *a, **kw: SimpleNamespace(returncode=1 if a[0] == "print" else 0, stdout="", stderr=""))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/fixture/bin/amplifier-unified")
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", "")

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)
    plist_path = tmp_path / "agent.plist"
    customized = plistlib.loads(plist_path.read_bytes())
    customized["Nice"] = 5
    original_bytes = plistlib.dumps(customized, sort_keys=False)
    plist_path.write_bytes(original_bytes)

    helper = tmp_path / "Applications" / deployment_service.MACOS_SERVICE_HELPER_RELATIVE
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", str(helper))

    deployment_service.prepare_managed_shutdown(data_dir)
    assert plist_path.read_bytes() == original_bytes
    assert list(tmp_path.glob("agent.plist.backup-*")) == []


@pytest.mark.parametrize("bad_value,fmt", [
    (1, plistlib.FMT_XML),
    (True, plistlib.FMT_XML),
    (None, plistlib.FMT_BINARY),
])
def test_prepare_managed_shutdown_rejects_invalid_throttle_interval_in_macos_launchd(
    tmp_path, monkeypatch, bad_value, fmt
):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "_launchctl",
                        lambda *a, **kw: SimpleNamespace(returncode=1 if a[0] == "print" else 0, stdout="", stderr=""))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/fixture/bin/amplifier-unified")
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", "")

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)
    plist_path = tmp_path / "agent.plist"
    customized = plistlib.loads(plist_path.read_bytes())
    customized["ThrottleInterval"] = bad_value
    original_bytes = plistlib.dumps(customized, fmt=fmt, sort_keys=False)
    plist_path.write_bytes(original_bytes)

    helper = tmp_path / "Applications" / deployment_service.MACOS_SERVICE_HELPER_RELATIVE
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", str(helper))

    deployment_service.prepare_managed_shutdown(data_dir)
    assert plist_path.read_bytes() == original_bytes
    assert list(tmp_path.glob("agent.plist.backup-*")) == []


def test_prepare_managed_shutdown_migrates_legacy_macos_launchd_without_throttle_interval(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(deployment_service, "_launchctl",
                        lambda *a, **kw: SimpleNamespace(returncode=1 if a[0] == "print" else 0, stdout="", stderr=""))
    monkeypatch.setattr(deployment_service, "_script_executable", lambda: "/fixture/bin/amplifier-unified")
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", "")

    data_dir, workspace = tmp_path / "data", tmp_path / "workspace"
    deployment_service.install(data_dir, workspace)
    plist_path = tmp_path / "agent.plist"
    legacy = plistlib.loads(plist_path.read_bytes())
    legacy.pop("ThrottleInterval", None)
    plist_path.write_bytes(plistlib.dumps(legacy, sort_keys=False))

    helper = tmp_path / "Applications" / deployment_service.MACOS_SERVICE_HELPER_RELATIVE
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    monkeypatch.setenv("AMPLIFIER_MACOS_SERVICE_HELPER", str(helper))

    deployment_service.prepare_managed_shutdown(data_dir)
    migrated = plistlib.loads(plist_path.read_bytes())
    assert migrated["ProgramArguments"] == [str(helper), *legacy["ProgramArguments"]]
    assert migrated["AssociatedBundleIdentifiers"] == [deployment_service.MACOS_APP_BUNDLE_ID]
    assert "ThrottleInterval" not in migrated
    assert len(list(tmp_path.glob("agent.plist.backup-*"))) == 1
