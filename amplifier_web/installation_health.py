"""Read-only installation and service checks shared by CLI and reset."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

from . import __version__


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
                message = ("No Amplifier password is set. Open Amplifier on this PC with: amplifier-unified open. "
                           "To set a password, run: amplifier-unified browsers password.")
            else:
                kind = "password" if record[1].startswith("scrypt ") else "sign-in key"
                message = f"An Amplifier {kind} is set."
            checks.append({"ok": True, "message": message})
        except (OSError, ValueError, RuntimeError):
            # Includes NotImplementedError from the Windows private-file reader.
            checks.append({"ok": False, "message": "Amplifier could not read the saved sign-in record. "
                           "Run: amplifier-unified browsers sign-out. "
                           "Then run: amplifier-unified browsers password. "
                           "If a step fails, ask for help with this report."})
    else:
        try:
            import pam
            if not callable(pam.authenticate):
                raise ImportError("Authentication support is unavailable")
            checks.append({"ok": True, "message": "Sign-in support is available"})
        except (ImportError, OSError, AttributeError) as error:
            checks.append({"ok": False, "message": "Sign-in support needs repair. Try amplifier-unified reset.", "detail": str(error)})
    try:
        ssl_context(home, config)
        checks.append({"ok": True, "message": "Secure connection is configured" if config['tls']['method'] != 'none' else "Local connection is configured"})
        checks.extend(certificate_checks(home, config))
    except (OSError, ValueError, NotImplementedError) as error:
        checks.append({"ok": False, "message": "The connection certificate needs attention. Check your TLS settings.", "detail": str(error)})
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


async def status(home, wait=0, *, expected=None):
    # A fresh service has not necessarily created its control token or TLS
    # material yet. Apply the readiness budget to initialization as well.
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        result = await _status_once(home, **({"expected": expected} if expected is not None else {}))
        if result['ok'] or result.get('service') in {'not configured', 'unavailable'}:
            return result
        if asyncio.get_running_loop().time() >= deadline:
            return result
        await asyncio.sleep(.5)


async def _status_once(home, wait=0, *, expected=None):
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
        return await _windows_status(home, expected, initial_state)
    try:
        config = load_server_config(home)
        manager = SimpleNamespace(home=home, service=SimpleNamespace(server_config=config, port=config['port']))
        scope = {}
        urls, pin = await asyncio.to_thread(probe_targets, manager, diagnostics=scope)
        token = (Path(home) / 'config/auth/control-token').read_text().strip()
    except (OSError, ValueError, yaml.YAMLError) as error:
        if initial_state == 'not configured':
            return {"ok": False, "service": initial_state, "message": "Unified's background service is not set up.",
                    "nextStep": "Run amplifier-unified service install to set it up."}
        return {"ok": False, "service": initial_state, "message": "Unified's connection settings need attention. Run amplifier-unified doctor.", "detail": str(error)}
    deadline = asyncio.get_running_loop().time() + wait
    state = 'unknown'
    listener_checks = []
    diagnostics = {'configuredBinds': config['bind'], 'publicUrls': config['public_origins'],
                   'publicUrlsVerified': False, **scope}
    slots = asyncio.Semaphore(4)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2), trust_env=False) as client:
        async def check_listener(url):
            row = {'url': url.removesuffix('/api/health'), 'verified': False}
            try:
                async with slots:
                    async with client.get(url, ssl=pin, allow_redirects=False,
                                          headers={'Authorization': 'Bearer ' + token, 'Host': f"localhost:{config['port']}"}) as response:
                        value = await response.json() if response.status == 200 else None
                        if matches_health(value, home, expected):
                            row['verified'] = True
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
                return {"ok": ok, "responding": True, "service": state,
                        "message": "Unified is running and responding on this computer." if ok else "Unified responds on this computer, but its background service is " + state + ".",
                        "url": verified[0], "listenerUrls": verified,
                        "listenerChecks": listener_checks, **diagnostics}
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(.5)
    return {"ok": False, "responding": False, "service": state,
            "listenerUrls": [], "listenerChecks": listener_checks, **diagnostics,
            "message": f"Unified is not ready yet (background service: {state}).",
            "nextStep": "Run amplifier-unified service logs to see why startup has not completed."}


async def _windows_status(home, expected, state):
    """Correlate private task receipt, real PID, listener and authenticated app."""
    import aiohttp
    from urllib.parse import urlsplit
    from . import browser_entry, windows_service
    from .windows_task_runtime import listener_owned, observe
    from .deployment import load_server_config
    result = {"ok": False, "service": state, "responding": False,
              "probeAttempted": False, "processVerified": False,
              "message": "Windows background host is not ready.",
              "nextStep": "Run amplifier-unified service status --verbose; preserve the failed stage before retrying."}
    async def stopped(spec):
        """The task is not running: add the saved reason, if no later start exists.

        A task that runs without a listening host yet is a host that is starting.
        An older failure is not its reason, so that case returns the plain result.
        """
        from .windows_task_runtime import last_failure
        failure = await asyncio.to_thread(last_failure, spec) if spec else None
        if not failure:
            return result
        at = datetime.fromtimestamp(failure["at"])  # This computer's local time.
        when = f"{at:%B} {at.day} at {at.hour % 12 or 12}:{at:%M} {'AM' if at.hour < 12 else 'PM'}"
        reason = (": " + failure["message"] if failure["message"]
                  else f" with an unexpected error ({failure['errorType']}).")
        return {**result, "lastFailure": failure,
                "message": f"{result['message']} Amplifier's background app stopped on {when}{reason}"}
    try:
        task, spec = await asyncio.to_thread(windows_service._read, home)
        if not spec or task.get("state") != 4 or task.get("instances") != 1:
            return await stopped(spec)
        record = await asyncio.to_thread(observe, spec)
        if not record or record["phase"] != "listening":
            return result
        config = load_server_config(home)
        # This canonical boundary validates private CA-layout/leaf identity
        # before the existing control credential is read.
        urls, pin = browser_entry._owner_probe_targets(home, config)
        if not isinstance(pin, aiohttp.Fingerprint):
            return result
        for url in urls:
            address = urlsplit(url)
            if address.scheme != "https":
                continue
            if not await asyncio.to_thread(listener_owned, record, address.hostname, address.port):
                continue
            token = browser_entry._control_token(home, spec.sid)
            result["probeAttempted"] = True
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2),
                                             trust_env=False) as client:
                async with client.get(url, ssl=pin, allow_redirects=False,
                                      headers={"Authorization": "Bearer " + token,
                                               "Host": address.netloc}) as response:
                    value = await response.json() if response.status == 200 else None
            current_task, current_spec = await asyncio.to_thread(windows_service._read, home)
            current = await asyncio.to_thread(observe, spec)
            if (current_spec == spec and current_task.get("state") == 4
                    and current_task.get("instances") == 1 and current == record
                    and await asyncio.to_thread(listener_owned, record, address.hostname, address.port)
                    and matches_health(value, home, expected)):
                return {**result, "ok": True, "service": "running", "responding": True,
                        "processVerified": True, "pid": record["pid"], "created": record["created"],
                        "url": url.removesuffix("/api/health"),
                        "publicUrls": config["public_origins"], "publicUrlsVerified": False,
                        "message": "Unified's owner-logon host is running and responding on this computer."}
    except (OSError, ValueError, RuntimeError, aiohttp.ClientError, TimeoutError):
        pass
    return result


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
        separator, passed, failed = '·', '✓', '•'
        try:
            '·✓•'.encode(getattr(sys.stdout, 'encoding', None) or 'utf-8')
        except UnicodeEncodeError:
            separator, passed, failed = '-', '[ok]', '[!]'
        print(f'Amplifier Unified {separator} Installation check')
        for row in result['checks']:
            print((passed if row['ok'] else failed) + ' ' + row['message'])
            if verbose and row.get('detail'):
                print('  ' + row['detail'])
    else:
        print(result['message'])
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
