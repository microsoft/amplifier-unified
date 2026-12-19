"""Per-user service integration for Amplifier."""
from __future__ import annotations

import os
import hashlib
from pathlib import Path
import plistlib
import re
import shutil
import shlex
import subprocess
import sys
import time

from .deployment import write_file, write_private

MARKER = "# Managed by amplifier-unified; do not edit."
UNIT_NAME = "amplifier-unified.service"
LAUNCHD_LABEL = "com.microsoft.amplifier-unified"
LAUNCHD_MARKER = "amplifier-unified launch agent v1"
LAUNCHD_THROTTLE_INTERVAL = 30
MACOS_APP_BUNDLE_ID = "com.microsoft.amplifier.macos"
MACOS_SERVICE_HELPER_RELATIVE = Path(
    "Amplifier.app/Contents/Helpers/Amplifier Service.app/Contents/MacOS/AmplifierService"
)


def valid_launchd_throttle_interval(plist: dict) -> bool:
    """Return whether optional ThrottleInterval is absent (legacy) or the exact managed value."""
    if "ThrottleInterval" not in plist:
        return True
    throttle = plist["ThrottleInterval"]
    return type(throttle) is int and throttle == LAUNCHD_THROTTLE_INTERVAL


def macos_service_helper() -> Path | None:
    """Return the signed Amplifier Service.app supervisor when installed on macOS."""
    if sys.platform != "darwin":
        return None
    override = os.environ.get("AMPLIFIER_MACOS_SERVICE_HELPER")
    if override is not None:
        if not override:
            return None
        candidate = Path(override)
        return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None
    for base in (Path("/Applications"), Path.home() / "Applications"):
        candidate = base / MACOS_SERVICE_HELPER_RELATIVE
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def unwrap_macos_service_helper(command: list[str]) -> list[str]:
    """Strip a trusted Amplifier Service.app wrapper prefix from ProgramArguments."""
    suffix = "/" + MACOS_SERVICE_HELPER_RELATIVE.as_posix()
    if (isinstance(command, list) and len(command) >= 2
            and isinstance(command[0], str)
            and Path(command[0]).is_absolute()
            and command[0].endswith(suffix)):
        return command[1:]
    return command


def unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / UNIT_NAME


def launchd_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def managed_unit(data_dir: Path | None = None) -> bool:
    path = unit_path()
    if not path.is_file():
        return False
    content = path.read_text(errors="replace")
    return MARKER in content and (data_dir is None or str(Path(data_dir).expanduser().resolve()) in content)


def managed_launchd(data_dir: Path | None = None) -> bool:
    path = launchd_path()
    try:
        with path.open("rb") as stream:
            contents = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException):
        return False
    if (contents.get("Label") != LAUNCHD_LABEL
            or contents.get("AmplifierUnifiedMarker") != LAUNCHD_MARKER):
        return False
    if data_dir is None:
        return True
    command = contents.get("ProgramArguments", [])
    return str(Path(data_dir).expanduser().resolve()) in command


def _launchd_plist() -> dict:
    try:
        with launchd_path().open("rb") as stream:
            contents = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException) as error:
        raise RuntimeError("Amplifier's launch agent could not be read.") from error
    if (contents.get("Label") != LAUNCHD_LABEL
            or contents.get("AmplifierUnifiedMarker") != LAUNCHD_MARKER):
        raise RuntimeError("Amplifier's generated launch agent is not installed.")
    return contents


def _systemctl(*args: str, check: bool = True, timeout: float | None = None):
    if sys.platform != "linux" or not shutil.which("systemctl"):
        raise RuntimeError("This command requires Linux systemd user services.")
    from .reset import user_service_environment
    return subprocess.run(["systemctl", "--user", *args], check=check,
                          env=user_service_environment(), timeout=timeout)


def _launchctl(*args: str, check: bool = True, **kwargs):
    if sys.platform != "darwin" or not shutil.which("launchctl"):
        raise RuntimeError("This command requires macOS launchd user services.")
    return subprocess.run(["launchctl", *args], check=check, **kwargs)


def _backup(path: Path, content: str | bytes) -> Path:
    timestamp = int(time.time())
    for suffix in range(1_000):
        separator = "" if suffix == 0 else f"-{suffix}"
        backup = path.with_suffix(path.suffix + f".backup-{timestamp}{separator}")
        try:
            descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content.encode() if isinstance(content, str) else content)
            stream.flush()
            os.fsync(stream.fileno())
        return backup
    raise RuntimeError(f"Could not create a unique backup for {path}")


def _generated_unit_matches(content: str, data_dir: Path | None) -> bool:
    """Recognize only our literal generated launch before changing a unit.

    This is deliberately not a general systemd parser. Customized/ambiguous
    launches are left to their owner, including expansions and continuations.
    A root mentioned in a comment, environment or workspace is not ownership.
    """
    lines = content.splitlines()
    if MARKER not in lines or lines.count("[Service]") != 1:
        return False
    section, launches = "", []
    for line in lines:
        value = line.strip()
        if not value or value.startswith(("#", ";")):
            continue
        if value.endswith("\\"):
            return False
        if value.startswith("["):
            section = value
        elif section == "[Service]" and value.partition("=")[0].strip() == "ExecStart":
            launches.append(value.partition("=")[2].strip())
    if len(launches) != 1 or any(char in launches[0] for char in "\\$%;"):
        return False
    try:
        args = shlex.split(launches[0])
    except ValueError:
        return False
    if not args or not Path(args[0]).is_absolute():
        return False
    executable = Path(args[0]).name
    if executable in {"amplifier", "amplifier-unified"}:
        tail = args[1:]
    elif re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable) and args[1:3] == ["-m", "amplifier_web"]:
        tail = args[3:]
    else:
        return False
    if (len(tail) != 6 or tail[:2] != ["--no-open", "--data-dir"]
            or tail[3] != "--workspace" or tail[5] != "serve"
            or any("'" in arg or '"' in arg for arg in args)
            or " ".join(shlex.quote(arg) for arg in args) != launches[0]):
        return False
    root = Path(tail[2])
    return (root.is_absolute() and Path(tail[4]).is_absolute()
            and (data_dir is None or root == Path(data_dir).expanduser().resolve()))


def _prepare_macos_launchd_helper(data_dir: Path | None = None) -> None:
    """Upgrade a generated macOS LaunchAgent to wrap with Amplifier Service.app.

    Preserves the underlying launcher, data directory, workspace, and
    environment. Customized or unmanaged plists are left untouched; headless
    installs without Amplifier Service.app are unchanged.
    """
    helper = macos_service_helper()
    if helper is None:
        return
    path = launchd_path()
    try:
        raw = path.read_bytes()
        contents = plistlib.loads(raw)
    except (OSError, plistlib.InvalidFileException):
        return
    if not isinstance(contents, dict):
        return
    required = {"Label", "AmplifierUnifiedMarker", "ProgramArguments", "WorkingDirectory",
                "EnvironmentVariables", "RunAtLoad", "KeepAlive", "StandardOutPath", "StandardErrorPath"}
    optional = {"AssociatedBundleIdentifiers", "ThrottleInterval"}
    if (not required.issubset(contents) or (set(contents) - required - optional)
            or not valid_launchd_throttle_interval(contents)
            or contents.get("Label") != LAUNCHD_LABEL
            or contents.get("AmplifierUnifiedMarker") != LAUNCHD_MARKER):
        return
    command = contents.get("ProgramArguments")
    if not isinstance(command, list) or not command or not all(isinstance(x, str) for x in command):
        return
    if data_dir is not None and str(Path(data_dir).expanduser().resolve()) not in command:
        return
    desired_command = [str(helper), *unwrap_macos_service_helper(command)]
    desired_associated = [MACOS_APP_BUNDLE_ID]
    if (command == desired_command
            and contents.get("AssociatedBundleIdentifiers") == desired_associated):
        return
    _backup(path, raw)
    updated = dict(contents)
    updated["ProgramArguments"] = desired_command
    updated["AssociatedBundleIdentifiers"] = desired_associated
    write_private(path, plistlib.dumps(updated, sort_keys=False))


def prepare_managed_shutdown(data_dir: Path | None = None) -> None:
    """Upgrade an old generated service before a managed restart or shutdown.

    On Linux, ensures systemd uses KillMode=mixed and reloads even an
    already-correct unit so a previously failed reload is retryable.
    On macOS, wraps an existing generated LaunchAgent with Amplifier
    Service.app when installed so TCC prompts attribute to Amplifier.
    Never starts, stops or restarts the app.
    """
    if sys.platform == "darwin":
        _prepare_macos_launchd_helper(data_dir)
        return
    if sys.platform != "linux":
        return
    path = unit_path()
    try:
        content = path.read_text()
    except FileNotFoundError:
        return
    if not _generated_unit_matches(content, data_dir):
        return
    lines = content.splitlines(keepends=True)
    section, service_header, kill_mode = "", None, None
    for index, line in enumerate(lines):
        value = line.strip()
        if value.startswith("[") and value.endswith("]"):
            section = value
            if section == "[Service]":
                service_header = index
        elif section == "[Service]" and value.partition("=")[0].strip() == "KillMode":
            kill_mode = value.partition("=")[2].strip()
    if service_header is None:
        raise RuntimeError("The generated service has no Service section; review it before restarting.")
    if kill_mode is not None and kill_mode != "mixed":
        return
    if kill_mode is None:
        _backup(path, content)
        lines[service_header] = lines[service_header].rstrip("\r\n") + "\nKillMode=mixed\n"
        write_private(path, "".join(lines))
    _systemctl("daemon-reload", timeout=30)


def _script_executable():
    """Select only this app's generated command, never another Amplifier CLI."""
    executable = shutil.which("amplifier")
    if executable:
        from .consumer_setup_discovery import _bootstrap, legacy_version
        try:
            prefix, _ = _bootstrap([executable])
            legacy_version(prefix)
            if prefix == Path(sys.prefix).resolve():
                return executable
        except (OSError, ValueError, SyntaxError):
            pass
    return None  # The running app's interpreter remains an unambiguous entry.


def _service_values(data_dir: Path, workspace: str | Path | None) -> tuple[list[str], str, str, Path, Path]:
    # The runtime discovers uv by PATH, just like the installer's shell. A
    # fixed short PATH loses Snap, Homebrew, or custom installs. Preserve
    # lexical paths: /snap/bin/uv is a dispatcher, not its resolved target.
    from .host_dependencies import tool_path
    service_path = tool_path()
    if any(ord(char) < 32 or ord(char) == 127 for char in service_path):
        raise ValueError("PATH must not contain control characters.")
    # Freeze the installer's resolved root. A user service need not inherit the
    # shell's XDG_STATE_HOME, and two roots would mean two unrelated locks.
    from .shared_state import shared_state_home
    state_home = str(shared_state_home())
    if any(ord(char) < 32 or ord(char) == 127 for char in state_home):
        raise ValueError("Shared session state path must not contain control characters.")
    data_dir = Path(data_dir).expanduser().resolve()
    workspace = Path(workspace or Path.cwd()).expanduser().resolve()
    # A packaged setup has a qualified, stable launcher of its own. PATH can
    # still contain an older developer installation when a native installer
    # first registers the service; never bind this new host to that command.
    binding = data_dir / "config/consumer-installation.json"
    if os.path.lexists(binding):
        from .consumer_installation import record
        installed = record(data_dir)
        executable = installed["launcher"]
        from .consumer_installation import paths
        state_home = str(paths(Path(installed["root"]), installed)["ownership"])
        service_path = os.pathsep.join((str(Path(executable).parent), service_path))
    else:
        executable = _script_executable()
    command = [executable] if executable else [sys.executable, "-m", "amplifier_web"]
    command += ["--no-open", "--data-dir", str(data_dir), "--workspace", str(workspace), "serve"]
    return command, service_path, state_home, data_dir, workspace


def _install_systemd(data_dir: Path, workspace: str | Path | None, *, replace: bool,
                     expected_registration_sha256=None, start=True) -> dict:
    command, service_path, state_home, _, _ = _service_values(data_dir, workspace)
    # Escape systemd's quoted assignment and percent specifiers, not shell syntax.
    service_path = service_path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    state_home = state_home.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    path = unit_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        previous = path.read_text()
    except FileNotFoundError:
        previous = None
    _expected_registration(previous.encode() if previous is not None else None, expected_registration_sha256)
    access = os.environ.get("AMPLIFIER_GITHUB_ACCESS")
    anonymous_line = 'Environment="AMPLIFIER_GITHUB_ACCESS=anonymous"'
    anonymous = access == "anonymous" or (access is None and anonymous_line in (previous or ""))
    access_line = "\n" + anonymous_line if anonymous else ""
    content = f"""{MARKER}
[Unit]
Description=Amplifier
After=network.target

[Service]
Type=simple
ExecStart={" ".join(shlex.quote(item) for item in command)}
Restart=on-failure
RestartSec=5
KillMode=mixed
Environment="PATH={service_path}"
Environment="AMPLIFIER_SESSION_STATE_HOME={state_home}"{access_line}

[Install]
WantedBy=default.target
"""
    if previous == content and not replace:
        _systemctl("daemon-reload")
        _systemctl("enable", UNIT_NAME)
        if start:
            _systemctl("start", UNIT_NAME)
        return {"status": "current", "path": str(path)}
    backup = None
    if previous is not None:
        if MARKER not in previous and not replace:
            raise RuntimeError(f"Refusing to replace unmanaged unit: {path}. Review it first; --replace saves a backup before replacement.")
        if not replace:
            raise RuntimeError(f"The generated service definition has changed: {path}. Re-run the same install command with --replace to back it up and replace it.")
        backup = _backup(path, previous)
    write_private(path, content)
    _systemctl("daemon-reload")
    _systemctl("enable", UNIT_NAME)
    # enable --now leaves an already-running host's old environment in place.
    if start:
        _systemctl("restart", UNIT_NAME)
    return {"status": "replaced" if previous is not None else "installed", "path": str(path),
            **({"backup": str(backup)} if backup else {})}


def _launchd_loaded(uid: int) -> bool:
    return _launchctl("print", f"gui/{uid}/{LAUNCHD_LABEL}", check=False,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def _launchd_bootout(uid: int) -> None:
    _launchctl("bootout", f"gui/{uid}/{LAUNCHD_LABEL}", check=False,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while _launchd_loaded(uid):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"launchd did not stop {LAUNCHD_LABEL}; refusing to start a second host.")
        time.sleep(0.25)


def _launchd_bootstrap(uid: int) -> None:
    result = _launchctl("bootstrap", f"gui/{uid}", str(launchd_path()), check=False,
                        capture_output=True, text=True)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"launchctl could not start {LAUNCHD_LABEL}"
            + (f": {detail}" if detail else "")
            + f"\nCheck the service with: launchctl print gui/{uid}/{LAUNCHD_LABEL}"
        )


def _launchd_logs(data_dir: Path) -> tuple[Path, Path]:
    directory = data_dir / "logs"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    stdout, stderr = directory / "launchd.out.log", directory / "launchd.err.log"
    for path in (stdout, stderr):
        if not path.exists():
            write_file(path, "", mode=0o600)
        else:
            os.chmod(path, 0o600)
    return stdout, stderr


def _install_launchd(data_dir: Path, workspace: str | Path | None, *, replace: bool,
                    expected_registration_sha256=None, start=True) -> dict:
    command, service_path, state_home, data_dir, workspace = _service_values(data_dir, workspace)
    path = launchd_path()
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    _expected_registration(previous, expected_registration_sha256)
    stdout, stderr = data_dir / "logs/launchd.out.log", data_dir / "logs/launchd.err.log"
    helper = macos_service_helper()
    program_arguments = [str(helper), *command] if helper is not None else command
    contents = {
        "Label": LAUNCHD_LABEL,
        "AmplifierUnifiedMarker": LAUNCHD_MARKER,
        "ProgramArguments": program_arguments,
        "WorkingDirectory": str(workspace),
        "EnvironmentVariables": {
            "PATH": service_path,
            "AMPLIFIER_SESSION_STATE_HOME": state_home,
            "AMPLIFIER_UNIFIED_LAUNCHD_LABEL": LAUNCHD_LABEL,
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": LAUNCHD_THROTTLE_INTERVAL,
        "StandardOutPath": str(stdout),
        "StandardErrorPath": str(stderr),
    }
    if helper is not None:
        contents["AssociatedBundleIdentifiers"] = [MACOS_APP_BUNDLE_ID]
    current = None
    if previous is not None:
        try:
            current = plistlib.loads(previous)
        except (ValueError, plistlib.InvalidFileException):
            pass
    access = os.environ.get("AMPLIFIER_GITHUB_ACCESS")
    previous_access = (current or {}).get("EnvironmentVariables", {}).get("AMPLIFIER_GITHUB_ACCESS")
    if access == "anonymous" or (access is None and previous_access == "anonymous"):
        contents["EnvironmentVariables"]["AMPLIFIER_GITHUB_ACCESS"] = "anonymous"
    uid = os.getuid()
    if current == contents and not replace:
        if start and not _launchd_loaded(uid):
            _launchd_logs(data_dir)
            _launchd_bootstrap(uid)
        return {"status": "current", "path": str(path)}
    backup = None
    if previous is not None:
        if not managed_launchd() and not replace:
            raise RuntimeError(f"Refusing to replace unmanaged launch agent: {path}. Review it first; --replace saves a backup before replacement.")
        if not replace:
            raise RuntimeError(f"The generated launch agent definition has changed: {path}. Re-run the same install command with --replace to back it up and replace it.")
        backup = _backup(path, previous)
    if not start and _launchd_loaded(uid):
        raise RuntimeError("The existing service must be stopped before replacing its registration.")
    _launchd_logs(data_dir)
    write_private(path, plistlib.dumps(contents, sort_keys=False))
    if start:
        _launchd_bootout(uid)
        _launchd_bootstrap(uid)
    return {"status": "replaced" if previous is not None else "installed", "path": str(path),
            **({"backup": str(backup)} if backup else {})}


def _expected_registration(previous, expected):
    if expected is not None and (not isinstance(expected, str) or not re.fullmatch('[a-f0-9]{64}', expected)
                                 or previous is None or hashlib.sha256(previous).hexdigest() != expected):
        raise ValueError("The saved service registration changed before replacement.")


def install(data_dir: Path, workspace: str | Path | None = None, *, replace: bool = False,
            expected_registration_sha256=None, start=True) -> dict:
    if sys.platform == "win32":
        if expected_registration_sha256 is not None or not start:
            raise ValueError("Use the native Windows installation owner.")
        from . import windows_service
        return windows_service.install(data_dir, workspace, replace=replace)
    if sys.platform == "darwin":
        return _install_launchd(data_dir, workspace, replace=replace,
                                expected_registration_sha256=expected_registration_sha256, start=start)
    return _install_systemd(data_dir, workspace, replace=replace,
                            expected_registration_sha256=expected_registration_sha256, start=start)


def registration(data_dir):
    """Read the exact generated POSIX service, for an explicit setup replacement."""
    import stat
    if sys.platform not in {"darwin", "linux"} or not managed(data_dir):
        raise ValueError("The existing generated service must be identified before replacement.")
    path = launchd_path() if sys.platform == "darwin" else unit_path()
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
        raise ValueError("The service registration is not an ordinary owned file.")
    return path, path.read_bytes()


def restore_registration(data_dir, original, *, expected_sha256):
    """Restore only a stopped, unchanged replacement. Never start a service."""
    from .installation_health import service_state
    path, current = registration(data_dir)
    if service_state(data_dir) != "stopped" or hashlib.sha256(current).hexdigest() != expected_sha256:
        raise ValueError("The service changed or is still running; its registration was kept.")
    write_private(path, original)
    if sys.platform == "linux":
        _systemctl("daemon-reload", timeout=30)


def registration_targets(contents, *, home, launcher, workspace, ownership):
    """Recognize the generated replacement after a manager call returned unknown."""
    command = [str(launcher), "--no-open", "--data-dir", str(home), "--workspace", str(workspace), "serve"]
    if sys.platform == "darwin":
        try:
            value = plistlib.loads(contents)
        except (ValueError, plistlib.InvalidFileException):
            return False
        environment = value.get("EnvironmentVariables", {})
        associated = value.get("AssociatedBundleIdentifiers")
        valid_associated = associated is None or associated == [MACOS_APP_BUNDLE_ID]
        return (value.get("Label") == LAUNCHD_LABEL and value.get("AmplifierUnifiedMarker") == LAUNCHD_MARKER
                and valid_associated
                and valid_launchd_throttle_interval(value)
                and unwrap_macos_service_helper(value.get("ProgramArguments", [])) == command
                and value.get("WorkingDirectory") == str(workspace)
                and environment.get("AMPLIFIER_SESSION_STATE_HOME") == str(ownership)
                and not set(environment) - {"PATH", "AMPLIFIER_SESSION_STATE_HOME",
                                           "AMPLIFIER_UNIFIED_LAUNCHD_LABEL", "AMPLIFIER_GITHUB_ACCESS"})
    if sys.platform == "linux":
        lines = contents.decode().splitlines()
        escaped = str(ownership).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return (MARKER in lines and lines.count('ExecStart=' + ' '.join(shlex.quote(item) for item in command)) == 1
                and f'Environment="AMPLIFIER_SESSION_STATE_HOME={escaped}"' in lines
                and sum(line.startswith("ExecStart=") for line in lines) == 1)
    return False


def _uninstall_systemd() -> None:
    path = unit_path()
    if not path.exists():
        return
    if not managed_unit():
        raise RuntimeError(f"Refusing to remove unmanaged unit: {path}")
    _systemctl("disable", "--now", UNIT_NAME)
    path.unlink(missing_ok=True)
    _systemctl("daemon-reload")


def _uninstall_launchd() -> None:
    path = launchd_path()
    if not path.exists():
        return
    if not managed_launchd():
        raise RuntimeError(f"Refusing to remove unmanaged launch agent: {path}")
    _launchd_bootout(os.getuid())
    path.unlink(missing_ok=True)


def uninstall(data_dir: Path | None = None, *, expected_registration_sha256=None) -> None:
    if expected_registration_sha256 is not None:
        # Consumer removal has already journalled and confirmed normal stop.
        # Do not use marker-only ownership or issue a second stop here.
        from . import consumer_setup_discovery as discovery
        if sys.platform not in {"linux", "darwin"} or data_dir is None:
            raise ValueError("Exact consumer removal requires its POSIX service owner.")
        path, original = registration(data_dir)
        _expected_registration(original, expected_registration_sha256)
        if discovery._manager(path) not in {"stopped", "absent"}:
            raise ValueError("The selected service is not confirmed stopped.")
        if sys.platform == "linux":
            _systemctl("disable", UNIT_NAME, timeout=30)
        elif discovery._manager(path) != "absent":
            # A loaded idle launchd job can restart under KeepAlive. Normal
            # stop must have booted it out before its definition is removed.
            raise ValueError("The selected launch agent is still loaded; its registration was kept.")
        if (registration(data_dir) != (path, original)
                or discovery._manager(path) not in {"stopped", "absent"}):
            raise ValueError("The selected service changed before removal; its registration was kept.")
        from .consumer_uninstall import _remove, _stamp
        _remove(path, _stamp(path), delete=True)
        if sys.platform == "linux":
            _systemctl("daemon-reload", timeout=30)
        if os.path.lexists(path) or discovery._manager(path) != "absent":
            raise ValueError("The service removal result is not confirmed.")
        return
    if sys.platform == "win32":
        from . import windows_service
        windows_service.uninstall(data_dir)
    elif sys.platform == "darwin":
        _uninstall_launchd()
    else:
        _uninstall_systemd()


def current_process_is_unit_managed(data_dir: Path) -> bool:
    """Prove this process, rather than merely the installation, belongs to our unit."""
    if sys.platform == "win32":
        from . import windows_service
        return windows_service.current_process_is_managed(data_dir)
    if sys.platform == "darwin":
        return (os.environ.get("AMPLIFIER_UNIFIED_LAUNCHD_LABEL") == LAUNCHD_LABEL
                and managed_launchd(data_dir))
    if not os.environ.get("INVOCATION_ID") or not managed_unit(data_dir):
        return False
    try:
        cgroups = Path("/proc/self/cgroup").read_text().splitlines()
    except OSError:
        return False
    return any(UNIT_NAME in line.rsplit(":", 1)[-1].split("/") for line in cgroups)


def managed_restart_command() -> tuple[str, ...]:
    if sys.platform == "win32":
        from . import windows_service
        return windows_service.managed_restart_command()
    if sys.platform == "darwin":
        return ("launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LAUNCHD_LABEL}")
    return ("systemctl", "--user", "--no-block", "restart", UNIT_NAME)


def shutdown_registration(data_dir: Path, *, expected_registration_sha256: str):
    """Read the exact registration and the sole normal-stop adjustment allowed.

    This is a preflight, not a service mutation. Custom shutdown policies stay
    with their original owner; setup must not guess how they stop workers.
    """
    path, original = registration(data_dir)
    _expected_registration(original, expected_registration_sha256)
    if sys.platform == "darwin":
        return path, original, original
    content = original.decode("utf-8")
    if sys.platform != "linux" or not _generated_unit_matches(content, data_dir):
        raise ValueError("The existing service needs its normal owner before setup can stop it.")
    section, header, policies = "", None, []
    lines = content.splitlines(keepends=True)
    for index, line in enumerate(lines):
        value = line.strip()
        if value.startswith("[") and value.endswith("]"):
            section = value
            if section == "[Service]":
                header = index
        elif section == "[Service]" and value.partition("=")[0].strip() == "KillMode":
            policies.append(value.partition("=")[2].strip())
        elif section == "[Service]" and value.partition("=")[0].strip() in {"ExecStop", "ExecStopPost", "KillSignal"}:
            raise ValueError("The existing service has a custom shutdown policy; its owner must stop it.")
    if policies == ["mixed"]:
        return path, original, original
    if policies or header is None or "\r" in content:
        raise ValueError("The existing service has a custom shutdown policy; its owner must stop it.")
    lines[header] = lines[header].rstrip("\n") + "\nKillMode=mixed\n"
    return path, original, "".join(lines).encode("utf-8")


def command(name: str, data_dir: Path | None = None, *, expected_registration_sha256: str | None = None) -> None:
    checked = None
    if expected_registration_sha256 is not None:
        if name != "stop" or data_dir is None or sys.platform not in {"linux", "darwin"}:
            raise ValueError("An exact registration stop requires its original POSIX data folder.")
        checked = shutdown_registration(data_dir, expected_registration_sha256=expected_registration_sha256)
    if sys.platform == "win32":
        from . import windows_service
        return windows_service.command(name, data_dir)
    if sys.platform == "darwin":
        if not (managed_launchd(data_dir) if data_dir is not None else managed_launchd()):
            raise RuntimeError("Amplifier's generated launch agent is not installed.")
        uid = os.getuid()
        if name == "start":
            if _launchd_loaded(uid):
                # Without -k, kickstart leaves a running process alone and
                # starts a registered job which is currently stopped.
                _launchctl("kickstart", f"gui/{uid}/{LAUNCHD_LABEL}")
            else:
                prepare_managed_shutdown(data_dir)
                _launchd_bootstrap(uid)
        elif name == "stop":
            if checked is not None and registration(data_dir) != checked[:2]:
                raise ValueError("The service changed before its stop; it was kept.")
            _launchd_bootout(uid)
        elif name == "restart":
            prepare_managed_shutdown(data_dir)
            _launchd_bootout(uid)
            _launchd_bootstrap(uid)
        elif name == "status":
            _launchctl("print", f"gui/{uid}/{LAUNCHD_LABEL}", check=False)
        elif name == "logs":
            contents = _launchd_plist()
            stdout, stderr = (Path(contents["StandardOutPath"]),
                              Path(contents["StandardErrorPath"]))
            subprocess.run(["tail", "-n", "100", str(stdout), str(stderr)], check=False)
        else:
            raise ValueError(f"Unknown service command: {name}")
        return
    if not (managed_unit(data_dir) if data_dir is not None else managed_unit()):
        raise RuntimeError("Amplifier's generated service is not installed.")
    if name in {"start", "stop", "restart"}:
        prepare_managed_shutdown(data_dir)
    if checked is not None and registration(data_dir) != (checked[0], checked[2]):
        raise ValueError("The service changed while preparing its stop; no stop was issued.")
    if name == "start":
        _systemctl("start", UNIT_NAME)
    elif name == "stop":
        _systemctl("stop", UNIT_NAME)
    elif name == "restart":
        _systemctl("restart", UNIT_NAME)
    elif name == "status":
        _systemctl("status", UNIT_NAME, "--no-pager", check=False)
    elif name == "logs":
        if sys.platform != "linux" or not shutil.which("systemctl") or not shutil.which("journalctl"):
            raise RuntimeError("This command requires Linux systemd user services and journalctl.")
        subprocess.run(["journalctl", "--user", "-u", UNIT_NAME, "--no-pager"], check=False)
    else:
        raise ValueError(f"Unknown service command: {name}")


def managed(data_dir: Path | None = None) -> bool:
    """Platform-neutral caller seam; inspection never registers or starts."""
    if sys.platform == "win32":
        from . import windows_service
        return windows_service.managed(data_dir)
    return managed_launchd(data_dir) if sys.platform == "darwin" else managed_unit(data_dir)
