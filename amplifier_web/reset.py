"""Dependency-free emergency repair, also runnable with ``python3 reset.py``.

Only named, regenerable installation paths are retired. Unknown/user state is
never classified as disposable. Successful resets replace the recovery point.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import ssl
import stat
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid
import urllib.request
import urllib.error

if __package__:
    from . import reset_retention, app_optional_features
else:
    # -I excludes the script directory from sys.path. Load only our inspected
    # sibling, not cwd/PYTHONPATH or the ordinary application package.
    import importlib.util
    _spec = importlib.util.spec_from_file_location("reset_retention", Path(__file__).with_name("reset_retention.py"))
    reset_retention = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(reset_retention)
    _spec = importlib.util.spec_from_file_location("app_optional_features", Path(__file__).with_name("app_optional_features.py"))
    app_optional_features = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(app_optional_features)

# Keep in sync with storage_layout.STORAGE_LAYOUT_SUPPORTED_VERSION (tested in test_stage2a0.py).
# Inlined so standalone emergency recovery retains its exact three-file download contract.
_STORAGE_LAYOUT_SUPPORTED_VERSION = 2


def _check_storage_layout(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_layout'").fetchone():
        return 0
    row = db.execute("SELECT MAX(version) FROM storage_layout").fetchone()
    version = int(row[0]) if row and row[0] is not None else 0
    if version > _STORAGE_LAYOUT_SUPPORTED_VERSION:
        raise RuntimeError(
            f"Storage layout version {version} requires a newer amplifier-unified release "
            f"(this version supports up to layout {_STORAGE_LAYOUT_SUPPORTED_VERSION})."
        )
    return version

REPOSITORY = "microsoft/amplifier-unified"
REGENERABLE = ("updates", "runtime", "foundation", "source-store")
UNIT = "amplifier-unified.service"
LABEL = "com.microsoft.amplifier-unified"
PUBLIC_COMMANDS = ("amplifier", "amplifier-unified")


def find_uv():
    # Keep this small lookup independent of app modules: this file also repairs
    # damaged installations when run directly with the system Python.
    directories = [Path.home() / '.local/bin', Path.home() / '.cargo/bin']
    if sys.platform == 'darwin':
        directories += [Path('/opt/homebrew/bin'), Path('/usr/local/bin')]
    return shutil.which('uv') or shutil.which('uv', path=os.pathsep.join(map(str, directories)))


def options(parser):
    parser.add_argument("--verbose", action="store_true", help="Show technical repair details")
    parser.add_argument("--yes", "-y", action="store_true", help="Confirm the displayed repair plan")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be repaired without changing anything")
    parser.add_argument("--source", help="Override the latest published release with a trusted wheel or Git source")
    parser.add_argument("--no-start", action="store_true", help="Leave the managed service stopped after repair")
    parser.add_argument("--cleanup-only", action="store_true", help="Retry older successful reset recovery cleanup without resetting or starting Amplifier")
    parser.add_argument("--anonymous", action="store_true", help="Download public sources without GitHub sign-in or personal Git configuration")
    # Also accept the customary post-command spelling, retaining a global value.
    parser.add_argument("--data-dir", default=argparse.SUPPRESS, help="Amplifier data directory to repair")


def home_path(args):
    return Path(getattr(args, "data_dir", None) or os.environ.get("AMPLIFIER_WEB_HOME")
                or os.environ.get("AMPLIFIER_WEB_DATA_DIR") or Path.home() / ".amplifier-unified").expanduser().resolve()


def require_script_installation(home):
    # This emergency owner stays dependency-free and never follows a damaged
    # packaged binding. Its presence, including a dangling link, reserves the
    # data for that installer: resetting a separate uv tool would not repair it.
    if os.path.lexists(Path(home) / "config/consumer-installation.json"):
        raise ValueError(
            "This data folder belongs to a full installer. The script reset cannot repair it. "
            "Keep the installation and follow the repair guidance in docs/RESET.md. "
            "Your installation and data were not changed.")


_REPORT = None


class RepairReport:
    def __init__(self, home, verbose=False):
        directory = home / "reset-reports"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / (uuid.uuid4().hex + ".log")
        self.stream = os.fdopen(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w")
        self.verbose = verbose
        self.label = "Working"

    def write(self, text):
        self.stream.write(text + "\n")
        self.stream.flush()
        if self.verbose:
            print(text, flush=True)


def progress(text, *, done=False):
    if _REPORT:
        _REPORT.label = text
        _REPORT.write(("Completed: " if done else "Started: ") + text)
    print(("✓ " if done else "  ") + text, flush=True)


@contextmanager
def report_session(report):
    global _REPORT
    previous, _REPORT = _REPORT, report
    try:
        yield
    finally:
        _REPORT = previous


def user_service_environment():
    """Recover a missing login environment without changing users or services."""
    import stat
    env = os.environ.copy()
    directory = Path('/run/user') / str(os.getuid())
    try:
        info = directory.stat()
        bus = (directory / 'bus').stat()
        if info.st_uid == os.getuid() and bus.st_uid == os.getuid() and stat.S_ISSOCK(bus.st_mode):
            env['XDG_RUNTIME_DIR'] = str(directory)
            env['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=' + str(directory / 'bus')
    except OSError:
        pass
    return env


def service_manager_help():
    import getpass
    import shlex
    return ("Linux's background service manager is unavailable for your account. "
            "Sign in directly as the account that installed Amplifier and try again. "
            "If this machine runs without a desktop login, an administrator can enable your background services with: "
            "sudo loginctl enable-linger " + shlex.quote(getpass.getuser()) +
            ". Then sign in again and retry. Do not run reset with sudo.")


def command(*args, env=None, capture=False, check=True, timeout=120):
    if Path(str(args[0])).name == "systemctl" and env is None:
        env = user_service_environment()
    collect = capture or _REPORT is not None
    if _REPORT:
        _REPORT.write("Command: " + " ".join(map(str, args)))
    process = subprocess.Popen(list(map(str, args)), env=env, text=True,
                               stdout=subprocess.PIPE if collect else None,
                               stderr=subprocess.PIPE if collect else None,
                               start_new_session=True)
    try:
        started = time.monotonic()
        while True:
            remaining = timeout - (time.monotonic() - started)
            try:
                stdout, stderr = process.communicate(timeout=max(.01, min(10, remaining)))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started >= timeout:
                    raise
                if _REPORT:
                    elapsed = int(time.monotonic() - started)
                    print(f"  {_REPORT.label}… {elapsed // 60}m {elapsed % 60}s. Still working.", flush=True)
    except BaseException:
        # A timed-out installer must not keep writing after rollback begins.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        finally:
            # The parent can exit while a build child ignores SIGTERM.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise
    if _REPORT:
        detail = "[Process listing omitted]" if Path(str(args[0])).name == 'ps' else (stdout or '') + (stderr or '')
        _REPORT.write(f"Exit: {process.returncode}\n{detail}")
    result = subprocess.CompletedProcess(list(args), process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def git_filesystem_environment(env=None):
    """Add only the Windows Git child's filesystem capability, not auth policy."""
    env = dict(os.environ if env is None else env)
    if sys.platform == "win32":
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        env[f"GIT_CONFIG_KEY_{count}"] = "core.longpaths"
        env[f"GIT_CONFIG_VALUE_{count}"] = "true"
        env["GIT_CONFIG_COUNT"] = str(count + 1)
    return env


def repository_environment(env=None, *, anonymous=False):
    """Scope download policy to children; never edit the user's Git configuration.

    Kept here so the emergency repair script remains dependency-free.
    """
    env = dict(os.environ if env is None else env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    anonymous = anonymous or env.get("AMPLIFIER_GITHUB_ACCESS") == "anonymous"
    if anonymous:
        env["AMPLIFIER_GITHUB_ACCESS"] = "anonymous"
        # Personal config can rewrite public HTTPS URLs to authenticated SSH,
        # inject Authorization headers, or use an account blocked by org policy.
        for key in list(env):
            if key.startswith("GIT_CONFIG_") or key in {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS"}:
                env.pop(key, None)
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        settings = [("credential.helper", ""), ("http.extraHeader", ""),
                    ("http.cookieFile", ""), ("core.askPass", "")]
    else:
        settings = [("credential.https://github.com.helper", "!gh auth git-credential")] if shutil.which("gh") else []
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    for key, value in settings:
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return git_filesystem_environment(env)


def repository_auth_failure(*details):
    """Classify in memory only; callers must not publish provider error text."""
    text = "\n".join(value.decode(errors="replace") if isinstance(value, bytes) else str(value or "") for value in details).lower()
    return any(marker in text for marker in (
        "saml", "single sign-on", "sso enforcement", "authentication failed", "could not read username",
        "could not read password", "invalid username or token", "permission denied (publickey)",
        "repository not found", "requested url returned error: 403", "requested url returned error: 401",
        "http 403", "http 401", "oauth token access", "terminal prompts disabled",
    ))


def anonymous_retry_environment(argv, env, stdout=b"", stderr=b""):
    """One anonymous retry for a failed GitHub read, never a remote write."""
    current = os.environ if env is None else env
    if current.get("AMPLIFIER_GITHUB_ACCESS") == "anonymous":
        return None
    args = [str(arg) for arg in argv]
    executable = Path(args[0]).name
    details = b"\n".join(value if isinstance(value, bytes) else str(value or "").encode() for value in (stdout, stderr))
    github = "github.com/" in " ".join(args).lower() or b"github.com" in details.lower()
    read = executable == "git" and any(arg in {"ls-remote", "fetch", "clone"} for arg in args[1:]) and not any(arg in {"push", "send-pack"} for arg in args[1:])
    install = executable in {"uv", "uv.exe"} and any(arg in {"install", "sync", "lock"} for arg in args[1:])
    if github and (read or install) and repository_auth_failure(details):
        return repository_environment(current, anonymous=True)
    return None


def download_command(*args, env, timeout=120, **kwargs):
    """Repair downloads retry inside the existing backup/rollback boundary."""
    started = time.monotonic()
    try:
        return command(*args, env=env, capture=True, timeout=timeout, **kwargs)
    except subprocess.CalledProcessError as error:
        retry = anonymous_retry_environment(args, env, error.stdout, error.stderr)
        remaining = timeout - (time.monotonic() - started)
        if retry is None or remaining <= 0:
            raise
        progress("GitHub sign-in was rejected; retrying this public download anonymously")
        return command(*args, env=retry, capture=True, timeout=remaining, **kwargs)


def environment(*, anonymous=False):
    env = os.environ.copy()
    # Never inherit a worker's generation, a development Python path, or uv's
    # project overrides into a recovery installation. Keep tool/bin ownership.
    for key in list(env):
        if key.startswith(("PYTHON", "UV_")) and key not in {
            "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_PYTHON_INSTALL_DIR", "UV_NATIVE_TLS",
        }:
            env.pop(key, None)
    for key in ("VIRTUAL_ENV", "AMPLIFIER_UNIFIED_RELEASE", "AMPLIFIER_APP_GENERATION_EXEC"):
        env.pop(key, None)
    env["UV_NO_CONFIG"] = "1"
    env["UV_NO_CACHE"] = "1"
    return repository_environment(env, anonymous=anonymous)


def download_failure(error):
    """Useful diagnostics without echoing proxy URLs, headers or response bodies."""
    code = getattr(error, "code", None)
    if code:
        headers = getattr(error, "headers", None) or {}
        if code == 429 or (code == 403 and headers.get("X-RateLimit-Remaining") == "0"):
            return f"HTTP {code} (GitHub rate limit reached)"
        return f"HTTP {code}"
    reason = getattr(error, "reason", error)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed"
    if isinstance(reason, ssl.SSLError):
        return "TLS connection failed"
    if isinstance(reason, socket.gaierror):
        return "DNS lookup failed"
    if isinstance(reason, TimeoutError):
        return "request timed out"
    if isinstance(error, ValueError):
        return "invalid release metadata"
    return "network connection failed"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def release_published(tag, timeout=30):
    """Whether this release's checksum file is public.

    A draft or an unfinished publication has none. GitHub answers a public
    release file with a redirect to its file host and a missing one with 404.
    The redirect is the answer: reset needs github.com only, not that host.
    """
    request = urllib.request.Request(f"https://github.com/{REPOSITORY}/releases/download/{tag}/SHA256SUMS",
        headers={"User-Agent": "amplifier-unified-reset"}, method="HEAD")
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout):
            return True
    except urllib.error.HTTPError as error:
        if error.code in {301, 302, 303, 307, 308}:
            return True
        if error.code == 404:
            return False
        raise


# How many of the newest tags to look at. The newest one can be a release whose
# publication has not finished; scripts/install.sh uses the same rule and count.
RELEASE_CANDIDATES = 5


def release_source(env):
    """The newest published stable release, as its exact commit.

    GitHub's "latest" marker stays on an earlier compatibility release while
    platforms are delivered independently, so it does not name the newest
    release. Take the highest stable tag whose checksums are public.
    """
    remote = f"https://github.com/{REPOSITORY}"
    output = download_command("git", "ls-remote", "--tags", remote, "v*", env=env, timeout=60).stdout
    rows = dict((ref, sha) for sha, ref in (line.split() for line in output.splitlines() if len(line.split()) == 2))
    stable = sorted((ref.removeprefix("refs/tags/") for ref in rows if re.fullmatch(r"refs/tags/v\d+\.\d+\.\d+", ref)),
                    key=lambda tag: tuple(map(int, tag[1:].split("."))), reverse=True)
    for tag in stable[:RELEASE_CANDIDATES]:
        try:
            published = release_published(tag)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            # Do not go on to an older release after a failed read: that
            # would install it as if it were the newest.
            failure = download_failure(error)
            if _REPORT:
                _REPORT.write("Public release files: " + failure)
            raise RuntimeError(f"Could not find the latest public release. Release files: {failure}. "
                               "Check network/certificate settings, or use --source with a trusted "
                               "release wheel or exact Git revision.") from error
        if not published:
            continue
        sha = rows.get(f"refs/tags/{tag}^{{}}", rows[f"refs/tags/{tag}"])
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise ValueError("The published release could not be resolved to an exact commit.")
        return f"git+{remote}@{sha}"
    raise ValueError("No supported published release was found; use --source with a trusted release wheel.")


def service_commands(home):
    """Recognize only our generated service, with an exact data-directory arg."""
    import plistlib
    import shlex

    if sys.platform == "darwin":
        path = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
        if not path.exists():
            return None
        data = plistlib.loads(path.read_bytes())
        if data.get("Label") != LABEL or data.get("AmplifierUnifiedMarker") != "amplifier-unified launch agent v1":
            raise ValueError("The launch agent is unmanaged; stop it manually before repairing its installation.")
        args = data.get("ProgramArguments", [])
        stop = ["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"]
        start = ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)]
        loaded = ["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"]
    elif sys.platform == "linux":
        path = Path.home() / ".config/systemd/user" / UNIT
        if not path.exists():
            return None
        text = path.read_text()
        if "# Managed by amplifier-unified; do not edit." not in text:
            raise ValueError("The service is unmanaged; stop it manually before repairing its installation.")
        lines = [line[len("ExecStart="):] for line in text.splitlines() if line.startswith("ExecStart=")]
        args = shlex.split(lines[0]) if len(lines) == 1 else []
        stop = ["systemctl", "--user", "stop", UNIT]
        start = ["systemctl", "--user", "start", UNIT]
        loaded = None
    else:
        raise ValueError("Reset repairs script installations on Linux, WSL and macOS. "
                         "For native Windows, use Windows Setup under the same Windows account.")
    if "--data-dir" not in args or args.index("--data-dir") + 1 >= len(args):
        raise ValueError("The service data directory could not be verified.")
    owned = Path(args[args.index("--data-dir") + 1]).expanduser().resolve()
    if owned != home:
        raise ValueError(f"The service uses {owned}. Run reset --data-dir with that directory.")
    return stop, start, loaded


@contextmanager
def repair_lock(home, *, shared=False):
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home / ".reset.lock"
    # Never unlink a lock: waiters must continue to agree on the same inode.
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or hasattr(os, "getuid") and info.st_uid != os.getuid()):
            raise ValueError("The repair lock is not a private regular file")
        unlock = None
        try:
            if os.name == "nt":
                unlock = _lock_file_windows(stream, shared=shared)
            else:
                import fcntl
                fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A host or reset is already using this data directory. Stop manually launched hosts before retrying.") from None
        try:
            yield
        finally:
            if unlock is not None:
                unlock()


def _lock_file_windows(stream, *, shared):
    """Use the same stdlib kernel lease as retained recovery operations."""
    return reset_retention._lock_file_windows(stream, shared=shared)


def reset_update_state(home, backup):
    """Retire saved update fences without rewriting chats, resources or receipts."""
    path = home / "app.sqlite3"
    if not path.exists():
        return
    if path.is_symlink():
        raise ValueError("The application database is external; refusing to alter it.")
    with sqlite3.connect(path, timeout=5) as db:
        _check_storage_layout(db)
        with sqlite3.connect(backup / "app.sqlite3") as saved:
            db.backup(saved)
        (backup / "app.sqlite3").chmod(0o600)
        db.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "state" in tables:
            row = db.execute("SELECT value FROM state WHERE id=1").fetchone()
            if row:
                state = json.loads(row[0])
                state.pop("updates", None)
                db.execute("UPDATE state SET value=? WHERE id=1", (json.dumps(state),))
        if "state_records" in tables:
            db.execute("DELETE FROM state_records WHERE kind='global' AND id='updates'")


def installed_extras(prefix):
    """Read the old tool metadata without importing its possibly damaged code."""
    sites = sorted((prefix / "lib").glob("python*/site-packages"))
    return app_optional_features.installed_extras(path=list(map(str, sites)))


def verify(prefix, env, extras=()):
    python = prefix / "bin/python"
    command(python, "-B", "-I", "-c", "from amplifier_web.app_updates import PROBE; exec(PROBE)", *extras,
            env=env, timeout=120)


def prepare_saved_configurations(prefix, home, backup, env, moves):
    """Use only the verified new installation to interpret legacy saved plans."""
    sessions = home / "sessions"
    if sessions.is_symlink():
        raise ValueError("Saved configurations are external; refusing to retire their sources.")
    # Keep empty installations independent of ordinary app imports, including
    # the synthetic install probe. Pending requests also retain source intent.
    if not any(path for name in ("configuration.json", "effective-configuration.json",
                                 "pending-configuration.json")
               for path in sessions.glob("*/" + name)):
        return
    destination = backup / "portable-configurations"
    progress("Preserving saved conversation sources")
    try:
        command(prefix / "bin/python", "-B", "-I", "-c",
                "import json,sys; from amplifier_web.recovery import stage_reset_configurations; "
                "stage_reset_configurations(sys.argv[1], json.loads(sys.argv[2]), sys.argv[3])",
                home, json.dumps(REGENERABLE), destination, env=env, timeout=300)
    except subprocess.SubprocessError as error:
        raise RuntimeError("Saved conversation sources could not be prepared for reset. "
                           "No cache was retired. See the repair report for the affected "
                           "plan or preparation error.") from error
    entries = json.loads((destination / "prepared.json").read_text())
    prepared = []
    for entry in entries:
        relative = Path(entry["path"])
        if (len(relative.parts) != 3 or relative.parts[0] != "sessions"
                or relative.parts[1] in {".", ".."}
                or relative.name not in {"configuration.json", "effective-configuration.json"}):
            raise ValueError("Invalid prepared configuration path.")
        path = home / relative
        if any(part.is_symlink() for part in (path, path.parent)):
            raise ValueError("Saved configuration is redirected; no cache was retired.")
        observed = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                observed.update(chunk)
        if observed.hexdigest() != entry["before"]:
            raise ValueError("Saved configuration changed during reset; no cache was retired.")
        prepared.append((path, backup / relative, destination / relative))
    for path, saved, staged in prepared:
        saved.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        shutil.copy2(path, saved)
        saved.chmod(0o600)
        moves.append((path, saved))
        staged.replace(path)


def assert_no_processes(prefix, home):
    """Older hosts/workers predate the shared lease; never remove their files."""
    output = command("ps", "-axo", "pid=,command=", capture=True).stdout
    roots = (str(prefix) + "/", str(home / "runtime") + "/", str(home / "updates/applications") + "/")
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or int(parts[0]) == os.getpid():
            continue
        text = parts[1]
        if any(root in text for root in roots) or (
            "amplifier_web" in text and str(home) in text
        ):
            if _REPORT:
                _REPORT.write(f"Installation still in use by process {parts[0]}")
            raise RuntimeError("Amplifier is still closing or is running in another terminal. Close that copy and try reset again.")


def stop_service(service, *, timeout=30):
    stop, _, loaded = service
    if loaded and command(*loaded, capture=True, check=False).returncode != 0:
        return False
    if stop[0] == 'systemctl':
        result = command(*stop, capture=True, check=False)
        if result.returncode:
            if any(text in (result.stderr or '').lower() for text in ('connect to bus', 'no medium found', 'bus connection')):
                raise RuntimeError(service_manager_help())
            raise RuntimeError("Amplifier could not be stopped. No installation files were changed. See the repair report for details.")
    else:
        command(*stop)
    if loaded:
        deadline = time.monotonic() + timeout
        while command(*loaded, capture=True, check=False).returncode == 0:
            if time.monotonic() >= deadline:
                raise RuntimeError("Amplifier is taking too long to close. No installation files were changed. Wait a moment and try reset again.")
            time.sleep(.25)
    return True


def start_service(service):
    _, start, loaded = service
    # Rollback must not bootstrap a launch agent which is already loaded.
    if loaded and command(*loaded, capture=True, check=False).returncode == 0:
        return
    command(*start)


def wait_until_unused(locks, prefix, home, *, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        try:
            assert_no_processes(prefix, home)
            locks.enter_context(repair_lock(home))
            return
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.25)


def post_checks(prefix, home, *, wait=60):
    """Run both public diagnostics from the newly installed environment."""
    results = {}
    for name, args in (("doctor", ["doctor", "--json"]),
                       ("service status", ["service", "status", "--json", "--wait", str(wait)])):
        progress("Checking installation" if name == "doctor" else "Checking that Amplifier is responding")
        try:
            result = command(prefix / "bin/python", "-B", "-I", "-m", "amplifier_web", "--data-dir", home,
                             *args, env=environment(), capture=True, check=False, timeout=120)
        except (OSError, subprocess.SubprocessError):
            results[name] = {"ok": False, "message": f"The {name} check could not finish. See the repair report for details."}
            continue
        try:
            value = json.loads(result.stdout)
            if not isinstance(value, dict):
                raise ValueError("Unexpected check result")
        except (ValueError, TypeError):
            value = {"ok": False, "message": f"The {name} check could not finish. See the repair report for details."}
        value['ok'] = result.returncode == 0 and value.get('ok') is True
        results[name] = value
        if value['ok']:
            progress("Installation check passed" if name == "doctor" else "Amplifier is running and responding", done=True)
    return results


def tool_recovery_root(tool_root):
    # uv enumerates children of its tool directory as installed environments.
    # Keep recovery files outside that namespace, on the same filesystem so
    # moving an installation out and restoring it remain atomic renames.
    return tool_root.parent / (tool_root.name + "-amplifier-unified-recovery")


def launcher_state(path):
    """Observe a public entry without reading or following another program."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    identity = (info.st_dev, info.st_ino, info.st_mode, info.st_uid)
    target = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
    current = path.lstat()
    if identity != (current.st_dev, current.st_ino, current.st_mode, current.st_uid):
        raise ValueError("A public command changed while checking it; no command was replaced.")
    return identity, target


def owned_launcher(path, prefix, state):
    # uv publishes POSIX entry points as links into its exact tool environment.
    # A dangling link is useful evidence when that environment is damaged. Do
    # not follow links or adopt a same-name regular script, even with equal bytes.
    if state is None or state[1] is None or state[0][3] != os.getuid():
        return False
    target = os.path.abspath(path.parent / state[1])
    return target == str(prefix / "bin" / path.name)


def script_launchers(prefix, bin_root):
    if prefix.is_symlink():
        raise ValueError("The uv tool environment is redirected; no command was replaced.")
    entries = {name: launcher_state(bin_root / name) for name in PUBLIC_COMMANDS}
    for name, state in entries.items():
        if state is not None and not owned_launcher(bin_root / name, prefix, state):
            raise ValueError(f"The command {bin_root / name} is not owned by this installation. "
                             "Keep it in place; Reset will not replace another command.")
    return entries


def restore_launchers(bin_root, before, installed, removed):
    """Restore exact saved links, never overwrite a concurrent public entry."""
    conflicts = []
    for name in PUBLIC_COMMANDS:
        path = bin_root / name
        try:
            current = launcher_state(path)
            if name not in removed and name not in installed:
                if current != before[name]:
                    conflicts.append(str(path))
                continue
            if current is not None:
                if current != installed.get(name):
                    conflicts.append(str(path))
                    continue
                path.unlink()
            if before[name] is not None:
                # symlink creation refuses an entry that appears after the read.
                path.symlink_to(before[name][1])
        except (OSError, ValueError):
            conflicts.append(str(path))
    return conflicts


def repair(home, uv, tool_root, bin_root, source, env, service, no_start):
    require_script_installation(home)
    script_launchers(tool_root / "amplifier-unified", bin_root)
    # Different profiles can share one uv tool directory. Acquire in the same
    # order as explicit/in-app retention; never invert these two process leases.
    with reset_retention.lease(home) as owner:
        with repair_lock(tool_recovery_root(tool_root)):
            operation = owner.begin("cli", tool_root=tool_root)
            try:
                backup = _repair(home, uv, tool_root, bin_root, source, env, service, no_start, operation)
            except BaseException:
                owner.fail(operation)
                raise
        # Other profiles' tool leases are acquired separately during cleanup.
        # Cleanup failure cannot turn a healthy replacement into a failed reset.
        try:
            owner.succeed(operation)
            result = owner.cleanup()
            if result["errors"]:
                print("Reset succeeded; older-backup cleanup incomplete. Retry: amplifier reset --cleanup-only")
                for error in result["errors"]:
                    print("  " + error)
            if result["preservedUnresolved"] or result["legacyReview"]:
                print("Unresolved or legacy recovery copies were preserved for explicit review.")
            if _REPORT:
                _REPORT.write("Reset retention: " + json.dumps(result))
        except (OSError, ValueError, RuntimeError) as error:
            print("Reset succeeded; older-backup cleanup incomplete. Retry: amplifier reset --cleanup-only")
            if _REPORT:
                _REPORT.write("Retention cleanup: " + str(error))
        return backup


def _repair(home, uv, tool_root, bin_root, source, env, service, no_start, operation):
    prefix = tool_root / "amplifier-unified"
    launchers = script_launchers(prefix, bin_root)
    backup = home / "reset-backups" / operation
    recovery = tool_recovery_root(tool_root) / backup.name
    tool_backup = recovery / "previous"
    moves = []
    removed = set()
    installed = {}
    (backup / "launchers").mkdir(mode=0o700)
    for name, state in launchers.items():
        if state is not None:
            (backup / "launchers" / name).symlink_to(state[1])
    (backup / "manifest.json").write_text(json.dumps({
        "dataDir": str(home), "tool": str(prefix), "toolBackup": str(tool_backup),
        "launchers": {name: str(bin_root / name) for name, state in launchers.items() if state is not None},
        "regenerable": list(REGENERABLE), "source": source,
    }, indent=2) + "\n")
    if _REPORT:
        _REPORT.write(f"Recovery backup: {backup}\nPrevious installation: {tool_backup}")
    stopped = False
    installing = False
    locks = ExitStack()
    try:
        if service:
            progress("Stopping Amplifier")
            stopped = stop_service(service)
        wait_until_unused(locks, prefix, home, timeout=30 if service else 0)
        progress("Amplifier is stopped", done=True)
        extras = installed_extras(prefix)
        # Put extras on the source requirement itself. uv rejects --from SOURCE
        # combined with a separate NAME[extras] install request. Local paths need
        # file URIs in a named PEP 508 direct reference (also handles spaces).
        requirement = source
        named = re.fullmatch(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([A-Za-z0-9._,\s-]*)\])?\s*@\s*(.+?)\s*", source)
        name, origin = "amplifier-unified", source
        if named:
            name, requested, origin = named.groups()
            # An explicit PEP 508 reference already has a name and may request
            # additional features. Preserve those alongside discovered extras,
            # in both the install requirement and post-install verification.
            extras = sorted(set(extras) | {extra.strip() for extra in (requested or "").split(",") if extra.strip()})
        if extras or named:
            if "://" not in origin and Path(origin).exists():
                origin = Path(origin).resolve().as_uri()
            requirement = name + ("[" + ",".join(extras) + "]" if extras else "") + " @ " + origin
        if script_launchers(prefix, bin_root) != launchers:
            raise ValueError("A public command changed during Reset; no command was replaced.")
        for name, state in launchers.items():
            if state is not None:
                path = bin_root / name
                if launcher_state(path) != state:
                    raise ValueError("A public command changed during Reset; no command was replaced.")
                path.unlink()
                removed.add(name)
        if prefix.exists() or prefix.is_symlink():
            prefix.rename(tool_backup)
            moves.append((prefix, tool_backup))
        # An empty target forces a genuinely fresh environment even if receipt
        # metadata or installed package files were manually modified.
        progress("Recovery backup saved", done=True)
        installing = True
        progress("Installing a fresh copy")
        try:
            # The old owned links were retired above. Without --force, uv also
            # refuses an unrelated command that appears during installation.
            download_command(uv, "tool", "install", "--python", "3.13", requirement,
                    env=env, timeout=1800)
        finally:
            # Capture even a partial install before later verification can fail.
            # Unknown/replaced entries are never rollback deletion candidates.
            for name in PUBLIC_COMMANDS:
                try:
                    state = launcher_state(bin_root / name)
                except (OSError, ValueError):
                    continue
                if owned_launcher(bin_root / name, prefix, state):
                    installed[name] = state
        progress("Fresh copy installed", done=True)
        current = script_launchers(prefix, bin_root)
        selected = next((name for name in PUBLIC_COMMANDS if current[name] is not None
                         and (prefix / "bin" / name).is_file()), None)
        if selected is None:
            raise ValueError("The fresh installation has no verified public command.")
        # A generated service may still name an observed older public entry.
        # Preserve that exact link through the new installed command. Do not
        # create a legacy alias for a fresh installation or rewrite its service.
        for name, state in launchers.items():
            if state is not None and current[name] is None:
                entry = prefix / "bin" / name
                if not os.path.lexists(entry):
                    entry.symlink_to(selected)
                if not entry.is_file():
                    raise ValueError("The retained service command could not be restored.")
                path = bin_root / name
                path.symlink_to(state[1])  # Refuses a concurrent public entry.
                observed = launcher_state(path)
                if owned_launcher(path, prefix, observed):
                    installed[name] = observed
        current = script_launchers(prefix, bin_root)
        progress("Checking installed components")
        probe_env = env
        verify(prefix, probe_env, extras)
        progress("Installed components checked", done=True)
        prepare_saved_configurations(prefix, home, backup, env, moves)
        if script_launchers(prefix, bin_root) != current:
            raise ValueError("A public command changed during Reset; the previous installation will be restored.")
        for name in REGENERABLE:
            path = home / name
            if path.exists() or path.is_symlink():
                path.rename(backup / name)
                moves.append((path, backup / name))
        reset_update_state(home, backup)
    except BaseException:
        # Preserve failed candidates too, then put the exact old paths back.
        if installing and (prefix.exists() or prefix.is_symlink()):
            prefix.rename(recovery / "failed")
        for original, saved in reversed(moves):
            saved.rename(original)
        conflicts = restore_launchers(bin_root, launchers, installed, removed)
        locks.close()
        if conflicts:
            print("The previous installation and data were kept. Commands changed during Reset were not replaced.")
            print("Saved command links: " + str(backup / "launchers"))
            if _REPORT:
                _REPORT.write("Public commands needing attention: " + json.dumps(conflicts))
        elif installing:
            print("The repair could not finish. Your previous installation was restored.")
        if stopped and not no_start and not conflicts:
            try:
                start_service(service)
            except (OSError, subprocess.SubprocessError):
                print("The previous installation also could not restart. See the repair report for details.")
        raise
    locks.close()
    progress("Downloaded components will rebuild when needed", done=True)
    start_error = None
    if not no_start:
        progress("Restarting Amplifier" if service else "Setting up Amplifier's background service")
        try:
            if service:
                start_service(service)
            else:
                command(prefix / "bin/python", "-B", "-I", "-m", "amplifier_web",
                        "--data-dir", home, "service", "install",
                        env=environment(), timeout=120)
        except (OSError, subprocess.SubprocessError) as error:
            start_error = error
    # Always run both checks, even if startup failed or was explicitly skipped.
    results = post_checks(prefix, home, wait=0 if no_start else 60)
    if not results['doctor']['ok']:
        print("\nAmplifier was reinstalled, but its settings or sign-in setup need attention.")
        for row in results['doctor'].get('checks', []):
            if not row.get('ok'):
                print(row['message'])
        raise RuntimeError(f"Run {selected} doctor for the next steps. Your data and recovery backup are preserved.")
    if no_start:
        print("\nAmplifier was reinstalled. It has been left stopped.")
        print(f"To start it: {selected} service start" if service else
              f"To set it up: {selected} service install")
    elif start_error or not results['service status']['ok']:
        raise RuntimeError(f"Amplifier was reinstalled, but could not be confirmed ready. Run {selected} service status for guidance. Your data and recovery backup are preserved.")
    else:
        print("\nAmplifier is ready on this computer.")
        if results['service status'].get('url'):
            print("Host listener: " + results['service status']['url'])
        for url in results['service status'].get('publicUrls', []):
            print("Configured public address (not checked): " + url)
        if results['service status'].get('publicUrls'):
            print("Check DNS, network access and certificate trust on the device you will use.")
    print("Your chats, settings, sign-ins, and files are preserved.")
    print("The first message may take longer while components finish preparing.")
    return backup


def run(args):
    report = None
    try:
        if os.name == "nt":
            raise ValueError("For native Windows, use Windows Setup under the same Windows account "
                             "to keep your chats and settings. WSL installations are separate.")
        home = home_path(args)
        if home in {Path.home().resolve(), Path(home.anchor)}:
            raise ValueError("Use a dedicated Amplifier data directory, not a home or filesystem root.")
        require_script_installation(home)
        if getattr(args, "cleanup_only", False):
            if args.dry_run:
                print("Nothing changed. Cleanup retries only obsolete committed successful reset sets.")
                return
            result = reset_retention.retry_cleanup(home)
            print(json.dumps(result, indent=2))
            if not result["cleanupComplete"]:
                raise RuntimeError("Older-backup cleanup incomplete; inspect the reported errors and retry --cleanup-only.")
            return
        service = service_commands(home)
        print("Amplifier · " + ("Repair preview" if args.dry_run else "Repair"))
        print("\nWe’ll reinstall Amplifier and rebuild its downloaded components.")
        print("Your chats, settings, sign-ins, and files will be kept.")
        print("A recovery backup will be saved. A successful reset automatically replaces the previous reset recovery point.")
        if args.source:
            print("Install from: " + args.source)
        else:
            print("Install the latest released version.")
        if service:
            print("Amplifier will stop temporarily and " + ("stay stopped." if args.no_start else "restart automatically."))
        else:
            print("Close any copy of Amplifier running in another terminal before continuing.")
        print("The installation and service will be checked after repair.")
        print("This can take a few minutes.")
        if args.dry_run:
            print("\nNothing has changed. To proceed, run:")
            import shlex
            print("  amplifier " + shlex.join([a for a in sys.argv[1:] if a != '--dry-run']) if __package__ else
                  "  python3 " + shlex.join([a for a in sys.argv if a != '--dry-run']))
            return
        if not args.yes:
            if not sys.stdin.isatty():
                raise ValueError("Use --yes to confirm reset in a non-interactive terminal, or --dry-run to preview.")
            if input("\nContinue? [y/N] ").strip().lower() not in {"y", "yes"}:
                print("Reset cancelled.")
                return
        report = RepairReport(home, getattr(args, 'verbose', False))
        with report_session(report):
            try:
                perform(args, home, service)
            except BaseException:
                report.write(traceback.format_exc())
                raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as error:
        message = str(error)
        if isinstance(error, FileNotFoundError):
            tool = Path(error.filename or '').name
            message = ("GitHub CLI is needed to download this release. Install it and run gh auth login, then try reset again."
                       if tool == 'gh' else "A required file or tool could not be found. See the repair report for details.")
        elif isinstance(error, PermissionError):
            message = "Amplifier's files could not be accessed. Run reset using the account that installed Amplifier. See the repair report for details."
        elif isinstance(error, subprocess.SubprocessError):
            executable = Path(str(error.cmd[0])).name if getattr(error, 'cmd', None) else ''
            message = ("GitHub access could not be confirmed. Run gh auth login with an account that can access Amplifier, then try again."
                       if executable == 'gh' else "A repair step could not finish. Check your internet connection and GitHub access, then try again. Technical details are in the repair report.")
        raise SystemExit("\nRepair needs attention. " + message) from None
    finally:
        if report:
            report.stream.close()
            print("\nRepair details and backup locations:\n  " + str(report.path), flush=True)


def perform(args, home, service):
    require_script_installation(home)
    if os.environ.get("AMPLIFIER_SOURCE_STORE"):
        raise ValueError("Unset AMPLIFIER_SOURCE_STORE for reset. External/shared source stores are not reset.")
    uv = find_uv()
    if not uv:
        raise ValueError("uv is required. Install uv, then run reset again.")
    env = environment(anonymous=getattr(args, "anonymous", False))
    progress("Checking the installation location")
    tool_root = Path(command(uv, "tool", "dir", env=env, capture=True).stdout.strip()).resolve()
    bin_root = Path(command(uv, "tool", "dir", "--bin", env=env, capture=True).stdout.strip()).resolve()
    prefix = tool_root / "amplifier-unified"
    if prefix.is_symlink() or home.is_relative_to(prefix) or prefix.is_relative_to(home):
        raise ValueError("Tool installation and data directory must be separate, without a symlinked tool environment.")
    tool_root.mkdir(parents=True, exist_ok=True)
    bin_root.mkdir(parents=True, exist_ok=True)
    progress("Finding the latest release" if not args.source else "Preparing the selected installation")
    source = args.source or release_source(env)
    if args.source and Path(args.source).expanduser().exists():
        source = str(Path(args.source).expanduser().resolve())
    progress("Installation source found", done=True)
    repair(home, uv, tool_root, bin_root, source, env, service, args.no_start)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    options(parser)
    run(parser.parse_args())
