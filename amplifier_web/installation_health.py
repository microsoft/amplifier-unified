"""Installation checks and local maintenance adapters shared by CLI and reset."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace

from . import __version__


def _stale_uv_tool_check(home):
    """Advise when an older uv tool install coexists with a packaged POSIX installation."""
    if sys.platform == 'win32':
        return None
    import os
    from .consumer_updates import running_runtime
    try:
        if running_runtime(home) is None:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    uv_tool_dir = os.environ.get('UV_TOOL_DIR')
    if uv_tool_dir:
        tools_root = Path(uv_tool_dir).expanduser()
    else:
        xdg_data = os.environ.get('XDG_DATA_HOME')
        if xdg_data and Path(xdg_data).is_absolute():
            tools_root = Path(xdg_data) / 'uv' / 'tools'
        else:
            tools_root = Path.home() / '.local' / 'share' / 'uv' / 'tools'
    candidate = tools_root / 'amplifier-unified'
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    installed = any(
        (candidate / rel).is_file()
        for rel in ('uv-receipt.toml', 'bin/amplifier-unified', 'bin/amplifier')
    )
    if not installed:
        return None
    return {
        'ok': True,
        'warning': True,
        'message': (
            'An older uv tool copy of amplifier-unified is still installed alongside this packaged installation. '
            'Run `uv tool uninstall amplifier-unified` to remove the stale copy and verify your packaged launcher still works.'
        ),
        'detail': str(candidate),
    }


def doctor(home):
    from .deployment import load_server_config
    import yaml
    from .tls import certificate_checks, ssl_context
    checks = []
    from .host_dependencies import MissingHostDependency, require_uv, tool_path
    import shutil
    try:
        if sys.platform == 'win32':
            require_uv(home)
        else:
            require_uv()
        checks.append({'ok': True, 'message': 'Setup helper is available'})
    except MissingHostDependency as error:
        checks.append({'ok': False, 'message': str(error)})
    if shutil.which('git', path=tool_path()):
        checks.append({'ok': True, 'message': 'Component download support is available'})
    else:
        guidance = ('Run xcode-select --install, then retry.' if sys.platform == 'darwin'
                    else 'Install user-local Git for Windows, then retry.' if sys.platform == 'win32'
                    else 'Install Git with your Linux package manager (Ubuntu/Debian: sudo apt-get install git), then retry.')
        checks.append({'ok': False, 'message': 'Component downloads need Git. ' + guidance})
    try:
        config = load_server_config(home)
        checks.append({"ok": True, "message": "Settings are valid"})
    except (OSError, ValueError, yaml.YAMLError) as error:
        return {"ok": False, "checks": [{"ok": False, "message": "Settings need attention. Check config/server.yaml.", "detail": str(error)}]}
    if sys.platform == 'win32':
        from .windows_cli_path import doctor as command_path
        checks.append(command_path(home))
        from .auth import read_sign_in_key, saved_sign_out
        try:
            record = read_sign_in_key(home)
            if record is not None and record[0] <= saved_sign_out(home):
                record = None
            if record is None:
                message = ("No Amplifier password is set. Open Amplifier on this PC with: amplifier open. "
                           "To set a password, run: amplifier browsers password.")
            else:
                kind = "password" if record[1].startswith("scrypt ") else "sign-in key"
                message = f"An Amplifier {kind} is set."
            checks.append({"ok": True, "message": message})
        except (OSError, ValueError, RuntimeError):
            # Includes NotImplementedError from the Windows private-file reader.
            checks.append({"ok": False, "message": "Amplifier could not read the saved sign-in record. "
                           "Run: amplifier browsers sign-out. "
                           "Then run: amplifier browsers password. "
                           "If a step fails, ask for help with this report."})
    else:
        try:
            import pam
            if not callable(pam.authenticate):
                raise ImportError("Authentication support is unavailable")
            checks.append({"ok": True, "message": "Sign-in support is available"})
        except (ImportError, OSError, AttributeError) as error:
            checks.append({"ok": False, "message": "Sign-in support needs repair. Run the Amplifier installer again using this account.", "detail": str(error)})
    try:
        ssl_context(home, config)
        checks.append({"ok": True, "message": "Secure connection is configured" if config['tls']['method'] != 'none' else "Local connection is configured"})
        checks.extend(certificate_checks(home, config))
    except (OSError, ValueError, NotImplementedError) as error:
        checks.append({"ok": False, "message": "The connection certificate needs attention. Check your TLS settings.", "detail": str(error)})
    if sys.platform == 'win32':
        from .windows_firewall import doctor as firewall_check
        row = firewall_check(home, config)
        if row is not None:
            checks.append(row)
    else:
        stale_uv = _stale_uv_tool_check(home)
        if stale_uv is not None:
            checks.append(stale_uv)
    return {"ok": all(row['ok'] for row in checks), "version": __version__, "checks": checks}


def service_state(home):
    from . import deployment_service as service
    if sys.platform == 'win32':
        from .windows_service import task_state
        return task_state(home)['state']
    if sys.platform == 'darwin':
        if not service.managed_launchd(home):
            return 'not configured'
        import os
        result = subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{service.LAUNCHD_LABEL}'], capture_output=True, text=True, timeout=10)
        if result.returncode:
            return 'stopped'
        return 'running' if any(line.strip() == 'state = running' for line in result.stdout.splitlines()) else 'starting'
    if not service.managed_unit(home):
        return 'not configured'
    from .reset import user_service_environment
    result = subprocess.run(['systemctl', '--user', 'show', service.UNIT_NAME, '--property=ActiveState', '--value'], capture_output=True, text=True, timeout=10, env=user_service_environment())
    if result.returncode:
        raise RuntimeError('Unable to contact the background service manager.')
    return {'active': 'running', 'activating': 'starting', 'inactive': 'stopped', 'failed': 'failed',
            'deactivating': 'stopping'}.get(result.stdout.strip(), 'unknown')


def matches_health(value, home, expected):
    from .auth import data_identity
    return (isinstance(value, dict) and value.get('ok') is True and value.get('app') == 'amplifier-unified'
            and value.get('dataIdentity') == data_identity(home)
            and value.get('version') == expected['version']
            and (not expected['revision'] or value.get('revision') == expected['revision']))


def started_identity(home, expected):
    """The app version that this installation starts, for a caller that is its launcher.

    A stable launcher keeps the version that setup installed, and starts the
    active app generation. After any in-app update the two differ. The host
    must then match the generation that this launcher itself selects, not the
    launcher's own version. Any other caller keeps its own identity.
    """
    from .application_generations import active, bootstrap_identity
    try:
        target = active(home)
        if target and target.get("bootstrap") == bootstrap_identity(sys.prefix):
            return {**expected, "version": target["version"], "revision": target["revision"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return expected


def _computer_token(home):
    """Read the existing local credential without creating or repairing it."""
    import os
    import re
    import stat
    from .consumer_installation import _root
    path = _root(Path(home) / "config/auth/control-token")
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = os.fstat(parent)
        if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
            raise ValueError("The local credential is unavailable.")
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
                    or before.st_size > 65):
                raise ValueError("The local credential is unavailable.")
            raw = stream.read(66)
            named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            after = os.fstat(stream.fileno())
            named_parent = path.parent.lstat()
            _root(path)
            fields = ("st_dev", "st_ino", "st_uid", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
            if (any(getattr(info, key) != getattr(before, key) for info in (after, named) for key in fields)
                    or not stat.S_ISDIR(named_parent.st_mode)
                    or (named_parent.st_dev, named_parent.st_ino, named_parent.st_uid, named_parent.st_mode)
                    != (directory.st_dev, directory.st_ino, directory.st_uid, directory.st_mode)
                    or not re.fullmatch(rb"[A-Za-z0-9_-]{64}\n?", raw)):
                raise ValueError("The local credential changed or is unavailable.")
            return raw.removesuffix(b"\n").decode("ascii")
    finally:
        os.close(parent)


async def local_computer(home, *, expected, origin, request_id, mode, revalidate):
    """One closed native Connect/observe handoff to this installed Mac host.

    Only the host command ledger authorizes the result. A lost POST is unknown,
    never a reason to resend it, start a service, or enroll a computer here.
    """
    import ipaddress
    from urllib.parse import urlsplit
    import aiohttp
    import yaml
    from .consumer_bundles import _object
    from .deployment import load_server_config, validate_origin
    from .update_readiness import probe_targets
    unavailable = {"status": "unavailable", "ready": False,
                   "message": "Open Amplifier on this Mac and check its local computer setup."}
    unknown = {"status": "unknown", "ready": False,
               "message": "The original local computer request has no confirmed result. Open Amplifier on this Mac to check computer readiness."}
    sent = False

    async def response_value(response):
        if response.status != 200:
            raise ValueError("The local host did not confirm the request.")
        try:
            await response.content.readexactly(131073)
        except asyncio.IncompleteReadError as error:
            return json.loads(error.partial, object_pairs_hook=_object)
        raise ValueError("The local host response is too large.")

    try:
        if sys.platform != "darwin" or mode not in {"connect", "observe"}:
            return unavailable
        # The native caller's timeout exceeds this bound. It already saved the
        # submitted request and observes it if this process is interrupted.
        async with asyncio.timeout(38 if mode == "connect" else 25):
            if await asyncio.to_thread(service_state, home) != "running":
                return unavailable
            config = load_server_config(home, create=False)
            if (validate_origin(origin) != origin or not origin.startswith("https://")
                    or origin not in config["public_origins"]):
                return unavailable
            manager = SimpleNamespace(home=home, service=SimpleNamespace(server_config=config, port=config["port"]))
            urls, pin = await asyncio.to_thread(probe_targets, manager)
            if not isinstance(pin, aiohttp.Fingerprint):
                return unavailable
            local_urls = []
            for url in urls:
                parsed = urlsplit(url)
                if (parsed.scheme == "https" and not parsed.username and not parsed.password
                        and parsed.port == config["port"] and parsed.path == "/api/health"
                        and not parsed.query and not parsed.fragment
                        and ipaddress.ip_address(parsed.hostname).is_loopback):
                    local_urls.append(url)
            if not local_urls:
                return unavailable
            url = local_urls[0]
            headers = {"Host": urlsplit(origin).netloc, "Origin": origin,
                       "X-Amplifier-State-Transport": "delta-v1"}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2), trust_env=False,
                                             connector=aiohttp.TCPConnector(limit=1)) as client:
                # Prove the exact TLS peer before even reading the credential.
                # Public health alone never supplies installation authority.
                async with client.get(url, ssl=pin, headers=headers, allow_redirects=False) as response:
                    await response_value(response)
                revalidate()
                token = _computer_token(home)
                headers = {**headers, "Authorization": "Bearer " + token}
                async with client.get(url, ssl=pin, headers=headers, allow_redirects=False) as response:
                    value = await response_value(response)
                if not matches_health(value, home, expected):
                    return unavailable
                revalidate()
                if (load_server_config(home, create=False) != config
                        or await asyncio.to_thread(service_state, home) != "running"):
                    return unavailable
                revalidate()
                payload = ({"action": "computers.connect", "args": {}, "id": request_id} if mode == "connect"
                           else {"action": "computers.status", "args": {"requestId": request_id}})
                sent = True
                async with client.post(url.removesuffix("/health") + "/actions", json=payload, ssl=pin,
                        headers=headers, allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=30 if mode == "connect" else 10, connect=2)) as response:
                    value = await response_value(response)
                revalidate()
                if not isinstance(value, dict) or value.get("accepted") is not True:
                    return unknown
                result = value.get("result")
                if not isinstance(result, dict):
                    return unknown
                original = result if mode == "connect" else result.get("connectionRequest")
                observation = result if mode == "connect" else result.get("connectionObservation")
                request = original.get("request") if isinstance(original, dict) else None
                if (not isinstance(request, dict) or request.get("id") != request_id
                        or request.get("state") not in {"running", "completed", "unknown"}
                        or not isinstance(observation, dict) or type(observation.get("ready")) is not bool):
                    return unknown
                state, ready = request["state"], observation["ready"]
                message = ("This Mac is connected." if state == "completed" and ready else
                           "Check this Mac's computer setup in Amplifier." if state == "completed" else
                           "Local computer setup is still running." if state == "running" else unknown["message"])
                return {"status": state, "ready": ready, "message": message}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError,
            aiohttp.ClientError, subprocess.SubprocessError, yaml.YAMLError):
        return unknown if sent else unavailable


async def status(home, wait=0, *, expected=None, maintenance=False):
    # A fresh service has not necessarily created its control token or TLS
    # material yet. Apply the readiness budget to initialization as well.
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        options = {"expected": expected} if expected is not None else {}
        if maintenance:
            options['maintenance'] = True
        result = await _status_once(home, **options)
        if result['ok'] or result.get('service') in {'not configured', 'unavailable'}:
            return result
        if asyncio.get_running_loop().time() >= deadline:
            return result
        await asyncio.sleep(.5)


async def maintenance_command(home, action, args=None, *, request_id=None):
    """Submit once through the installed host after its normal owner/health proof.

    The host's existing action/update owners perform the operation. This caller
    neither starts a temporary host nor retries a lost effectful request.
    """
    import uuid
    import re
    if action not in {'updates.check', 'updates.install', 'settings.update'}:
        raise ValueError('Choose an update or channel action.')
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id)):
        raise ValueError('Use the original maintenance request identity.')
    command = {'action': action, 'args': args or {}, 'id': request_id or uuid.uuid4().hex}
    return await _status_once(home, maintenance=True, command=command)


async def _send_maintenance(client, url, pin, headers, command):
    import aiohttp
    result = {'id': command['id'], 'action': command['action'], 'status': 'unknown',
              'accepted': None, 'completed': False,
              'message': 'Amplifier has not confirmed the request. Read service status before trying again.'}
    try:
        async with client.post(url.removesuffix('/api/health') + '/api/actions',
                json=command, ssl=pin, allow_redirects=False,
                headers={**headers, 'X-Amplifier-State-Transport': 'delta-v1'},
                timeout=aiohttp.ClientTimeout(total=30, connect=2)) as response:
            # Compact action receipts do not include the chat/history state.
            try:
                await response.content.readexactly(1024 * 1024 + 1)
            except asyncio.IncompleteReadError as error:
                raw = error.partial
            else:
                return result
            value = json.loads(raw)
            if not isinstance(value, dict):
                return result
            if response.status == 200 and value.get('accepted') is True:
                # settings.update is synchronous; update work continues in its
                # existing owner after admission. Never call acceptance success.
                complete = command['action'] == 'settings.update'
                return {**result, 'accepted': True, 'completed': complete,
                        'status': 'completed' if complete else 'accepted',
                        'message': 'Update channel saved.' if complete else
                                   'Update requested. Use service status to follow its progress.'}
            if 400 <= response.status < 500:
                return {**result, 'status': 'rejected', 'accepted': False,
                        'message': value.get('error') if isinstance(value.get('error'), str) else
                                   'Amplifier did not accept the request.'}
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
        pass
    return result


async def _status_once(home, wait=0, *, expected=None, maintenance=False, command=None):
    import aiohttp
    from .deployment import load_server_config
    from .update_readiness import probe_targets, running_identity
    import yaml
    expected = expected if expected is not None else started_identity(home, running_identity())
    problem = None
    try:
        initial_state = await asyncio.to_thread(service_state, home)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        initial_state, problem = 'unavailable', error
    if initial_state == 'unavailable':
        from .windows_service import TaskNotConfirmed
        if isinstance(problem, TaskNotConfirmed):
            # Task Scheduler answered. The task exists and is not used: say that,
            # not that the service manager is out of reach.
            return {'ok': False, 'service': initial_state, 'message': str(problem),
                    'nextStep': 'Restart Windows, then read the status again.' if problem.retry else
                                f'Review the task {problem.entry} in Task Scheduler. Amplifier uses '
                                'only a task that it can confirm as its own.',
                    'entry': {'name': problem.entry, 'retry': problem.retry}}
        from .reset import service_manager_help
        return {'ok': False, 'service': initial_state, 'message': "The background service manager could not be reached.",
                'nextStep': service_manager_help() if sys.platform == 'linux' else 'Sign in to your desktop account and retry service status.'}
    if sys.platform == 'win32':
        options = {'maintenance': True, 'command': command} if maintenance else {}
        return await _windows_status(home, expected, initial_state, **options)
    try:
        config = load_server_config(home)
        manager = SimpleNamespace(home=home, service=SimpleNamespace(server_config=config, port=config['port']))
        scope = {}
        urls, pin = await asyncio.to_thread(probe_targets, manager, diagnostics=scope)
        token = (Path(home) / 'config/auth/control-token').read_text().strip()
    except (OSError, ValueError, yaml.YAMLError) as error:
        if initial_state == 'not configured':
            return {"ok": False, "service": initial_state, "message": "Amplifier's background service is not set up.",
                    "nextStep": "Run amplifier service install to set it up."}
        return {"ok": False, "service": initial_state, "message": "Amplifier's connection settings need attention. Run amplifier doctor.", "detail": str(error)}
    deadline = asyncio.get_running_loop().time() + wait
    state = 'unknown'
    listener_checks = []
    diagnostics = {'configuredBinds': config['bind'], 'publicUrls': config['public_origins'],
                   'publicUrlsVerified': False, **scope}
    slots = asyncio.Semaphore(4)
    observations = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2), trust_env=False) as client:
        async def check_listener(url):
            row = {'url': url.removesuffix('/api/health'), 'verified': False}
            try:
                async with slots:
                    async with client.get(url, ssl=pin, allow_redirects=False,
                                          **({'params': {'maintenance': '1'}} if maintenance else {}),
                                          headers={'Authorization': 'Bearer ' + token, 'Host': f"localhost:{config['port']}"}) as response:
                        value = await response.json() if response.status == 200 else None
                        if matches_health(value, home, expected):
                            row['verified'] = True
                            observations[row['url']] = value
                        else:
                            row['detail'] = 'No matching authenticated installation health response.'
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
                # Do not print exception text that could include credentials.
                row['detail'] = 'Connection, TLS pin, or health response failed.'
            return row

        while True:
            try:
                state = await asyncio.to_thread(service_state, home)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                state = 'unavailable'
            # Resolve once per pass; connect numerically with at most four
            # concurrent, two-second requests. One failed bind cannot hide others.
            listener_checks = await asyncio.gather(*(check_listener(url) for url in urls))
            verified = [row['url'] for row in listener_checks if row['verified']]
            if verified and (state == 'running' or asyncio.get_running_loop().time() >= deadline):
                # A manual host cannot stand in for a healthy managed service.
                ok = state == 'running'
                result = {"ok": ok, "responding": True, "service": state,
                        "message": "Amplifier is running and responding on this computer." if ok else "Amplifier responds on this computer, but its background service is " + state + ".",
                        "url": verified[0], "listenerUrls": verified,
                        "listenerChecks": listener_checks, **diagnostics}
                if maintenance and isinstance(observations[verified[0]].get('maintenance'), dict):
                    result['maintenance'] = observations[verified[0]]['maintenance']
                if command and ok:
                    result['command'] = await _send_maintenance(client, verified[0] + '/api/health', pin,
                        {'Authorization': 'Bearer ' + token, 'Host': f"localhost:{config['port']}"}, command)
                return result
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(.5)
    return {"ok": False, "responding": False, "service": state,
            "listenerUrls": [], "listenerChecks": listener_checks, **diagnostics,
            "message": f"Amplifier is not ready yet (background service: {state}).",
            "nextStep": "Run amplifier service logs to see why startup has not completed."}


_LAUNCHER_REFRESH_FRESH_SECONDS = 3600
_LAUNCHER_REFRESH_FUTURE_SKEW_SECONDS = 300
_UPDATE_VERSION_RE = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", re.ASCII)


def _update_version(value):
    return value if isinstance(value, str) and _UPDATE_VERSION_RE.fullmatch(value) else None


def _windows_active_launcher_refresh(home, spec):
    """Advisory, bounded indication of a stopped automatic launcher refresh. Never raises.

    Freshness bounds the time since the helper last wrote `launcher-refresh.json`
    (matching the helper task's 1-hour `ExecutionTimeLimit`), not proof that the
    helper process is still alive.
    """
    try:
        registration_id = getattr(spec, "registration_id", None)
        if not isinstance(registration_id, str) or not registration_id:
            return None
        from . import windows_launcher_refresh as refresh
        request = refresh.read_json(home, refresh.REQUEST)
        if (not isinstance(request, dict) or request.get("status") != "open"
                or request.get("registration") != registration_id):
            return None
        request_id = request.get("id")
        if not isinstance(request_id, str) or not request_id:
            return None
        record = refresh.read_json(home, refresh.RECORD)
        if (not isinstance(record, dict) or record.get("request") != request_id
                or record.get("state") != "stopped"):
            return None
        at = record.get("at")
        if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
            return None
        now = time.time()
        if now - at > _LAUNCHER_REFRESH_FRESH_SECONDS or at - now > _LAUNCHER_REFRESH_FUTURE_SKEW_SECONDS:
            return None
        to = record.get("to")
        target = request.get("target")
        version = (_update_version(to.get("version") if isinstance(to, dict) else None)
                   or _update_version(target.get("version") if isinstance(target, dict) else None))
        active = {"kind": "launcher-refresh", "state": "stopped", "at": at}
        if version is not None:
            active["version"] = version
        return active, at
    except Exception:
        return None


def _windows_active_app_recovery(spec):
    """Advisory read of an in-flight app handoff or restore while the task is starting. Never raises."""
    try:
        from . import windows_app_recovery
        recovery = windows_app_recovery.read(spec)
        if not isinstance(recovery, dict):
            return None
        status_name = recovery.get("status")
        if status_name not in {"prepared", "restoring"}:
            return None
        source = recovery.get("promoted") if status_name == "prepared" else recovery.get("identity")
        version = _update_version(source.get("version") if isinstance(source, dict) else None)
        active = {"kind": "app-recovery", "state": status_name}
        if version is not None:
            active["version"] = version
        return active
    except Exception:
        return None


def _active_update_notice(active):
    version = active.get("version")
    if active.get("kind") == "app-recovery" and active.get("state") == "restoring":
        message = f"Restoring Amplifier v{version}..." if version else "Restoring Amplifier..."
    else:
        message = f"Updating Amplifier to v{version}..." if version else "Updating Amplifier..."
    return message, "Wait a moment; Amplifier will restart automatically."


async def _windows_status(home, expected, state, *, maintenance=False, command=None):
    """Correlate private task receipt, real PID, listener and authenticated app."""
    import aiohttp
    from urllib.parse import urlsplit
    from . import browser_entry, windows_service
    from .windows_task_runtime import listener_owned, observe
    from .deployment import load_server_config
    result = {"ok": False, "service": state, "responding": False,
              "probeAttempted": False, "processVerified": False,
              "message": "Windows background host is not ready.",
              "nextStep": "Run amplifier service status --verbose; preserve the failed stage before retrying."}
    started = phase_started = time.monotonic()
    phase, durations = 'task', {}

    def mark(next_phase):
        nonlocal phase, phase_started
        now = time.monotonic()
        durations[phase] = durations.get(phase, 0) + (now - phase_started) * 1000
        phase, phase_started = next_phase, now

    def finish(code):
        mark(phase)
        # Fixed names and clocks only: never exception text, credentials, URLs
        # or response bodies. This observes the existing proof, not readiness.
        result['diagnostics'] = {'stage': phase, 'code': code,
            'elapsedMs': round((phase_started - started) * 1000, 2),
            'phaseMs': {name: round(value, 2) for name, value in durations.items()}}
        return result

    async def stopped(spec):
        """The task is not running: report an active launcher refresh or the saved failure.

        An active automatic launcher refresh (open request, matching `stopped`
        record, fresh within 1 hour) takes precedence over an older-or-equal
        failure record; a newer failure always wins. A task that runs without a
        listening host yet is a host that is starting; an older failure is not
        shown there.
        """
        from .windows_task_runtime import last_failure
        failure = await asyncio.to_thread(last_failure, spec) if spec else None
        refresh_active = await asyncio.to_thread(_windows_active_launcher_refresh, home, spec) if spec else None
        if refresh_active is not None:
            active, started_at = refresh_active
            failure_at = failure.get("at") if isinstance(failure, dict) else None
            if (not failure or not isinstance(failure_at, (int, float))
                    or isinstance(failure_at, bool) or failure_at <= started_at):
                message, next_step = _active_update_notice(active)
                return {**finish('task_not_running'), "activeUpdate": active,
                        "message": message, "nextStep": next_step}
        if not failure:
            return finish('task_not_running')
        at = datetime.fromtimestamp(failure["at"])  # This computer's local time.
        when = f"{at:%B} {at.day} at {at.hour % 12 or 12}:{at:%M} {'AM' if at.hour < 12 else 'PM'}"
        reason = (": " + failure["message"] if failure["message"]
                  else f" with an unexpected error ({failure['errorType']}).")
        return {**finish('task_not_running'), "lastFailure": failure,
                "message": f"{result['message']} Amplifier's background app stopped on {when}{reason}"}
    try:
        task, spec = await asyncio.to_thread(windows_service._read, home)
        if not spec or task.get("state") != 4 or task.get("instances") != 1:
            return await stopped(spec)
        mark('process')
        record = await asyncio.to_thread(observe, spec)
        if not record or record["phase"] != "listening":
            refresh_active = await asyncio.to_thread(_windows_active_launcher_refresh, home, spec)
            active = (refresh_active[0] if refresh_active is not None
                      else await asyncio.to_thread(_windows_active_app_recovery, spec))
            if active is not None:
                message, next_step = _active_update_notice(active)
                return {**finish('process_not_listening'), "activeUpdate": active,
                        "message": message, "nextStep": next_step}
            return finish('process_not_listening')
        mark('target')
        config = load_server_config(home)
        # This canonical boundary validates private CA-layout/leaf identity
        # before the existing control credential is read.
        urls, pin = browser_entry._owner_probe_targets(home, config)
        if not isinstance(pin, aiohttp.Fingerprint):
            return finish('pin_unverified')
        code = 'no_owned_listener'
        for url in urls:
            mark('listener')
            address = urlsplit(url)
            if address.scheme != "https":
                continue
            if not await asyncio.to_thread(listener_owned, record, address.hostname, address.port):
                continue
            mark('credential')
            token = browser_entry._control_token(home, spec.sid)
            result["probeAttempted"] = True
            mark('request')
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2),
                                             trust_env=False) as client:
                async with client.get(url, ssl=pin, allow_redirects=False,
                                      **({'params': {'maintenance': '1'}} if maintenance else {}),
                                      headers={"Authorization": "Bearer " + token,
                                               "Host": address.netloc}) as response:
                    mark('response')
                    http_status = response.status
                    value = await response.json() if response.status == 200 else None
            mark('identity')
            current_task, current_spec = await asyncio.to_thread(windows_service._read, home)
            current = await asyncio.to_thread(observe, spec)
            if (current_spec == spec and current_task.get("state") == 4
                    and current_task.get("instances") == 1 and current == record
                    and await asyncio.to_thread(listener_owned, record, address.hostname, address.port)):
                if not matches_health(value, home, expected):
                    code = 'http_status' if http_status != 200 else 'health_mismatch'
                    continue
                ready = {**finish('ready'), "ok": True, "service": "running", "responding": True,
                        "processVerified": True, "pid": record["pid"], "created": record["created"],
                        "url": url.removesuffix("/api/health"),
                        "publicUrls": config["public_origins"], "publicUrlsVerified": False,
                        "message": "Amplifier's owner-logon host is running and responding on this computer."}
                if maintenance and isinstance(value.get('maintenance'), dict):
                    ready['maintenance'] = value['maintenance']
                if command:
                    async with aiohttp.ClientSession(trust_env=False) as client:
                        ready['command'] = await _send_maintenance(client, url, pin,
                            {'Authorization': 'Bearer ' + token, 'Host': address.netloc}, command)
                return ready
            code = 'owner_changed'
    except (OSError, ValueError, RuntimeError, aiohttp.ClientError, TimeoutError) as error:
        code = ('timeout' if isinstance(error, TimeoutError) else
                'tls_failed' if isinstance(error, (aiohttp.ServerFingerprintMismatch, aiohttp.ClientSSLError)) else
                'invalid_response' if isinstance(error, (ValueError, aiohttp.ContentTypeError)) and phase == 'response' else
                'connection_failed' if isinstance(error, aiohttp.ClientError) else 'inspection_failed')
    return finish(code)


async def windows_working(home, *, wait=15.0):
    """How many chats this installation's own running app is working on.

    The same private boundary as browser entry: HTTPS to loopback, pinned to
    this installation's own leaf, with the owner credential. None when no host
    answers as this installation or when it does not report a count. It reads
    Task Scheduler never.

    One read has a time limit of 3 seconds. A busy host can give no answer in
    that time: on hosted test machines its loop stayed in one database commit
    for about 11 seconds at the longest, some seconds after a start. With
    None the uninstall goes on and does not ask; a chat that is at work is
    then stopped with no question. So the reads are made in rounds, one
    read at a time, and a later round can read again an address whose read
    ended with `TimeoutError`, as the time limit ends it. The first round
    has every address, in the order of the list; a later round keeps that
    order. What one read does:

    - It ends with `TimeoutError`: its address is in the next round, when
      one starts.
    - Its answer has status 200, this app's name, this installation's data
      identity and an `activity` dictionary: the function ends. The result
      is `working` of that dictionary when that is an `int` (no `bool`) of 0
      or more, and None when it is not.
    - It ends with an `aiohttp.ClientError`, `OSError` or `ValueError` that
      is no `TimeoutError` (a refused connection, a connection that is cut
      off, an answer that is not JSON), or its answer is another one (a
      status that is not 200, another app or installation, no `activity`
      dictionary): its address is in no later round.
    - It ends with an error of another kind: the function ends, as before
      this change. Its last clause gives None for a `RuntimeError` and a
      `yaml.YAMLError`; any other error goes to the caller.

    A round starts after the first only when a read of the round before
    ended with `TimeoutError`, and only while fewer than `wait` seconds
    have gone by since the clock was read before the first read. The bound
    does not end a round that has started. An installation from the setup
    file has one address. With the default `wait`, five reads that each
    take 3 seconds reach the bound: about 15 seconds. Reads that take
    longer can be fewer, and the whole can take longer. When the last round
    has ended and no answer ended the function, the result is None, as it
    was after one read.

    No read is made again unless it ended with `TimeoutError`. That end does
    not prove that a host is there: the limit can end a read while it
    connects, and while it waits for the answer. A busy host is one cause.
    Another program at that port after the host has gone is one, and a
    computer that gives this program no time is one.
    A refusal ends the reads of its address. It takes time too: a hosted
    Windows test machine refused a port with no listener after about 2
    seconds.
    """
    import aiohttp
    import yaml
    from . import browser_entry
    from .auth import data_identity
    from .deployment import load_server_config
    try:
        urls, pin = browser_entry._owner_probe_targets(home, load_server_config(home))
        if not isinstance(pin, aiohttp.Fingerprint):
            return None
        token = browser_entry._control_token(home, browser_entry.current_owner_sid())
        identity = data_identity(home)
        # The module's `time`, not the event loop's clock: a case gives this function a clock of its own and
        # leaves the loop's clock, which aiohttp's time limits use, as it is.
        deadline = time.monotonic() + wait
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3), trust_env=False) as client:
            while True:
                silent = []
                for url in urls:
                    try:
                        async with client.get(url, ssl=pin, allow_redirects=False, params={"activity": "1"},
                                              headers={"Authorization": "Bearer " + token}) as response:
                            value = await response.json() if response.status == 200 else None
                    except TimeoutError:
                        # Before the next clause: a time limit is an OSError, and aiohttp's own are a ClientError.
                        silent.append(url)
                        continue
                    except (aiohttp.ClientError, OSError, ValueError):
                        continue
                    if (isinstance(value, dict) and value.get("app") == "amplifier-unified"
                            and value.get("dataIdentity") == identity and isinstance(value.get("activity"), dict)):
                        working = value["activity"].get("working")
                        return working if type(working) is int and working >= 0 else None
                if not silent or time.monotonic() >= deadline:
                    break
                urls = silent
    except (OSError, ValueError, RuntimeError, yaml.YAMLError):
        pass
    return None


def display(result, *, as_json=False, verbose=False):
    if as_json:
        print(json.dumps(result, ensure_ascii=True))
        return
    if 'checks' in result:
        separator, passed, warned, failed = '·', '✓', '!', '•'
        try:
            '·✓!•'.encode(getattr(sys.stdout, 'encoding', None) or 'utf-8')
        except UnicodeEncodeError:
            separator, passed, warned, failed = '-', '[ok]', '[warn]', '[!]'
        print(f'Amplifier {separator} Installation check')
        for row in result['checks']:
            marker = failed if not row['ok'] else (warned if row.get('warning') else passed)
            print(marker + ' ' + row['message'])
            if verbose and row.get('detail'):
                print('  ' + row['detail'])
    else:
        print(result['message'])
        maintenance = result.get('maintenance', {})
        current = maintenance.get('updates', {}).get('currentStatus', {})
        if current.get('title'):
            print(current['title'])
        if current.get('detail'):
            print(current['detail'])
        if maintenance.get('channel'):
            print('Update channel: ' + maintenance['channel'])
        if verbose:
            for part in maintenance.get('parts', []):
                version = part.get('version') or part.get('current')
                print(f"{part.get('name') or part.get('id')}: {version or 'not observed'}")
        for url in result.get('listenerUrls', [result['url']] if result.get('ok') and result.get('url') else []):
            print('Host listener: ' + url)
        for row in result.get('listenerChecks', []):
            if not row['verified']:
                print('Listener not verified: ' + row['url'] + ' — ' + row['detail'])
        if result.get('configuredBinds'):
            print('Configured binds (not listener proof): ' + ', '.join(result['configuredBinds']))
            print('Probe scope: ' + result['listenerScope'])
        for url in result.get('publicUrls', []):
            print('Configured public address (not checked): ' + url)
        if result.get('publicUrls'):
            print('Check DNS, network access and certificate trust on the device you will use.')
        if result.get('nextStep'):
            print(result['nextStep'])
        if verbose and result.get('detail'):
            print(result['detail'])
