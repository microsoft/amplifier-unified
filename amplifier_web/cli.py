"""Terminal launcher and deployment operations; bundled assets need no Node."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, ExitStack, suppress
import errno
import inspect
import logging
import os
import socket
import sys
from pathlib import Path
import threading
import webbrowser

from . import __version__
from . import browser_entry

_LOG = logging.getLogger(__name__)
# Bounded backoff schedule (~4 minutes) for re-binding deferred non-loopback
# addresses (e.g. a disconnected VPN/Tailscale interface) without infinite polling.
_DEFERRED_BIND_DELAYS = (2.0, 5.0, 10.0, 20.0, 30.0, 60.0, 60.0, 60.0)
_DEFERRED_BIND_SHUTDOWN_TIMEOUT = 15.0


def run_service_status(data_dir: Path, *, wait: int = 0, as_json: bool = False, verbose: bool = False) -> None:
    """Shared read-only `service status` body used by both cli.main and packaged status observation."""
    import subprocess
    from . import deployment_service
    try:
        if sys.platform == "win32":
            for stream in (getattr(sys, "stdout", None), getattr(sys, "stderr", None)):
                if callable(getattr(stream, "reconfigure", None)):
                    try:
                        stream.reconfigure(errors="backslashreplace")
                    except (OSError, ValueError):
                        pass
        from .installation_health import status, display
        result = asyncio.run(status(data_dir, wait=wait, maintenance=True))
        display(result, as_json=as_json, verbose=verbose)
        if verbose and not as_json:
            deployment_service.command("status", data_dir)
        if not result["ok"]:
            raise SystemExit(1)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Service status did not complete: {exc}") from None


def run_service_stop(data_dir: Path) -> None:
    """Shared `service stop` body used by both cli.main and packaged service stop."""
    import subprocess
    from . import deployment_service
    try:
        deployment_service.command("stop", data_dir)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Service stop did not complete: {exc}") from None
    if sys.platform == "win32":
        try:
            from . import windows_consumer_desktop as desktop, windows_consumer_paths as locations
            root = locations.from_home(Path(data_dir))
            desktop.close_tray(root)
        except (OSError, ValueError, RuntimeError):
            pass


def _data_dir(value: str | None) -> Path:
    from .host.config import app_home
    if value and browser_entry.is_windows():
        from .windows_files import address
        return address(value)
    return Path(value).expanduser().resolve() if value else app_home()


def _connection_options(parser):
    parser.add_argument("--port", type=int)
    parser.add_argument("--workspace", default=os.getcwd())
    parser.add_argument("--data-dir")
    parser.add_argument("--no-open", action="store_true", help="Do not open the browser automatically")
    binding = parser.add_mutually_exclusive_group()
    binding.add_argument("--bind", action="append", default=None, help="Address to bind (may be repeated)")
    binding.add_argument("--host", help="Alias for one --bind address")
    parser.add_argument("--public-origin", action="append", default=None, help="Exact public HTTP(S) origin (may be repeated)")
    parser.add_argument("--trusted-proxy", action="append", default=None, help="Trusted reverse-proxy IP or CIDR range (may be repeated)")
    parser.add_argument("--tls-cert")
    parser.add_argument("--tls-key")
    parser.add_argument("--session-ttl", dest="session_ttl_seconds", type=int)


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="amplifier")
    _connection_options(parser)
    parser.add_argument("--version", action="version", version="amplifier " + __version__)
    subcommands = parser.add_subparsers(dest="command")
    serve = subcommands.add_parser("serve", help="Run the authenticated web host")
    serve.add_argument("--candidate-wheel", nargs=2, metavar=("PATH", "SHA256"),
                       help="Test an installed candidate, including Docker cleanup, using its original wheel and digest")
    opening = subcommands.add_parser("open", help="Open an already running owned web host")
    opening.add_argument("--native-json", action="store_true", help=argparse.SUPPRESS)
    opening.add_argument("--next", dest="next_path", help=argparse.SUPPRESS)
    acp = subcommands.add_parser("acp", help="Attach ACP stdio to an already running Amplifier host")
    acp.add_argument("--server", help="Existing host HTTP(S) origin; defaults to this installation")
    acp.add_argument("--token-file", help="Private file containing the existing host owner credential")
    acp.add_argument("--ca-file", help="Trusted CA for the host, when not in the system trust store")
    acp.add_argument("--bundle", help="Bundle for new conversations; defaults to the host selection")
    acp.add_argument("--agent-created", action="store_true",
                     help="Mark new conversations created over this ACP attachment as agent-created")
    for name in ("run", "continue"):
        command = subcommands.add_parser(name, help="Run one task using the shared Amplifier host")
        command.add_argument("prompt", nargs="?", default="")
        command.add_argument("--resume")
        command.add_argument("--bundle", "-B")
        command.add_argument("--provider", "-p")
        command.add_argument("--model", "-m")
        command.add_argument("--max-tokens", type=int)
        command.add_argument("--output-format", choices=["text", "json", "json-trace"], default="text")
        command.add_argument("--timeout", type=int, default=3600)
        _access_options(command)
    command = subcommands.add_parser("tool", help="Invoke one configured tool with normal policy checks")
    command.add_argument("name")
    command.add_argument("--args", default="{}")
    command.add_argument("--bundle", "-B")
    command.add_argument("--resume")
    command.add_argument("--timeout", type=int, default=3600)
    _access_options(command)
    access = subcommands.add_parser("access", help="Read or save standing access without starting work")
    access.add_argument("mode", nargs="?", choices=["status", "ask", "full", "inherit"], default="status")
    access.add_argument("--scope", choices=["app", "workspace", "session", "externalAgent"], default="app")
    access.add_argument("--session", help="Exact chat ID; required for workspace or session scope")
    access.add_argument("--external-agent", dest="external_agent",
                        help="Configured external agent ID; required for externalAgent scope")
    access.add_argument("--json", action="store_true")
    tui = subcommands.add_parser("tui", help="Attach the optional terminal client to an existing service")
    tui.add_argument('tui_command', nargs='?', choices=['open', 'install', 'status'], default='open')
    tui.add_argument('--setup-file', help='Install a private setup file downloaded from the service setup page')
    tui.add_argument("--server", default=os.environ.get("AMPLIFIER_UNIFIED_URL"))
    for flag in ("token-file", "ca-file", "client", "state-dir"):
        tui.add_argument("--" + flag)
    tui.add_argument("--workspace", dest="tui_workspace", help="Workspace path on the host (defaults to the launch directory)")
    selection = tui.add_mutually_exclusive_group()
    selection.add_argument("--session", help="Native CLI or host conversation ID, unique prefix, or latest")
    selection.add_argument("--resume", nargs="?", const="", metavar="ID",
                           help="Open this directory's resume picker, or resume an ID or unique prefix")
    selection.add_argument("--new", action="store_true")
    tui.add_argument("--list-sessions", action="store_true")
    config = subcommands.add_parser("config", help="Manage server configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("list")
    get = config_commands.add_parser("get"); get.add_argument("key")
    set_value = config_commands.add_parser("set"); set_value.add_argument("key"); set_value.add_argument("value")
    set_value.add_argument("more", nargs="*", metavar="KEY VALUE", help="More settings to save in the same write")
    reset = config_commands.add_parser("reset"); reset.add_argument("key", nargs="?", default="all")
    service = subcommands.add_parser("service", help="Manage the systemd or launchd user service")
    service.add_argument("service_command", choices=["install", "uninstall", "start", "stop", "restart", "status", "logs"])
    service.add_argument("--replace", action="store_true", help="Back up and replace an existing generated unit (install only)")
    update = subcommands.add_parser("update", help="Update this Amplifier installation")
    update.add_argument("--check", action="store_true", help="Check for updates without installing them")
    update.add_argument("--json", action="store_true", help="Print the request result as JSON")
    update.add_argument("--request-id", help=argparse.SUPPRESS)
    update.add_argument("--finish-native", help=argparse.SUPPRESS)
    update.add_argument("--parent-pid", type=int, help=argparse.SUPPRESS)
    update.add_argument("--parent-created", help=argparse.SUPPRESS)
    channel = subcommands.add_parser("channel", help="Read or change this installation's update channel")
    from .release_channels import CHANNELS
    channel.add_argument("name", nargs="?", choices=CHANNELS)
    channel.add_argument("--json", action="store_true", help="Print the result as JSON")
    channel.add_argument("--resolve", action="store_true",
                         help="Read this channel's exact published release without installing it")
    runtime = subcommands.add_parser("runtime", help="Prepare or inspect the default installation runtime without a conversation")
    runtime.add_argument("runtime_command", choices=["prepare", "status"])
    runtime.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    browsers = subcommands.add_parser("browsers", help="Manage signed-in browsers")
    browsers.add_argument("browsers_command", choices=["sign-out", "key", "password"],
                          help="sign-out: sign out every browser on every device; "
                               "key: make a random sign-in key; password: set your Amplifier password (Windows)")
    browsers.add_argument("--remove", action="store_true",
                          help="key or password: remove the saved sign-in key or password")
    browsers.add_argument("--username", metavar="NAME", help="password: set the Amplifier username")
    browsers.add_argument("--stdin", action="store_true", help="password: read one password line from standard input")
    setup_tls = subcommands.add_parser("setup-tls", help="Create or inspect the app-owned local CA")
    setup_tls.add_argument("mode", nargs="?", choices=["status", "default", "force", "export"], default="default")
    repair = subcommands.add_parser("repair", help="Repair this installation, keeping chats and settings")
    repair.add_argument("--yes", action="store_true", help="Confirm the verified repair plan")
    repair.add_argument("--no-start", action="store_true", help="Leave Amplifier stopped after repair")
    repair.add_argument("--json", action="store_true")
    repair.add_argument("--make-shared-private", action="store_true",
                        help="Allow Setup to make its recognized shared Amplifier folder private")
    uninstall = subcommands.add_parser("uninstall", help="Remove this installation's app and service, keeping data by default")
    uninstall.add_argument("--plan", action="store_true", help="Show the exact removal plan without changes")
    uninstall.add_argument("--yes", action="store_true", help="Confirm software removal only")
    uninstall.add_argument("--delete-data", action="store_true", help="Also offer deletion of the listed local app records")
    uninstall.add_argument("--confirm-delete-data", help="Confirm the exact displayed data-deletion plan identity")
    uninstall.add_argument("--json", action="store_true")
    reset = subcommands.add_parser("reset", help="Reinstall a clean app and runtime while preserving user data")
    from .reset import options
    options(reset)
    doctor = subcommands.add_parser("doctor", help="Check installation and settings")
    doctor.add_argument("--repair-paused", metavar="SESSION_ID",
                        help="Reconcile one saved pause while its installed service is stopped")
    for diagnostic in (doctor, service):
        diagnostic.add_argument("--verbose", action="store_true", help="Show technical details")
        diagnostic.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    service.add_argument("--wait", type=int, choices=range(0, 121), default=0, metavar="SECONDS", help="Wait up to this many seconds for service readiness (status only)")
    linked = subcommands.add_parser("linked-instances", help="Connect this Amplifier with another installation")
    linked_commands = linked.add_subparsers(dest="linked_command", required=True)
    offer = linked_commands.add_parser("offer", help="Create a single-use code another installation can join with")
    offer.add_argument("--origin", required=True, help="This installation's configured HTTPS address")
    offer.add_argument("--json", action="store_true", help="Print the result as JSON")
    completion = subcommands.add_parser("completion", help="Print shell completion setup")
    completion.add_argument("shell", choices=["bash", "zsh", "fish"])
    args = parser.parse_args()
    if args.command == "open" and args.next_path is not None and not args.native_json:
        parser.error("--next requires native entry")
    if args.command == "access":
        if args.scope in {"workspace", "session"} and not args.session:
            parser.error("access --scope workspace/session requires --session ID")
        if args.scope == "externalAgent":
            if args.session:
                parser.error("access --scope externalAgent cannot be combined with --session")
            if not args.external_agent:
                parser.error("access --scope externalAgent requires --external-agent ID")
            if args.mode == "ask":
                parser.error("access --scope externalAgent supports status, full, or inherit only")
        elif args.external_agent:
            parser.error("--external-agent requires --scope externalAgent")
    if args.command == 'channel' and args.resolve and args.name is not None:
        parser.error('Read the selected channel with --resolve; change it in a separate command.')
    if args.command == 'update':
        import re
        if args.request_id is not None and not re.fullmatch(r'[a-f0-9]{32}', args.request_id):
            parser.error('Use the original maintenance request identity.')
        if args.finish_native:
            if (args.check or args.json or args.request_id is not None
                    or not re.fullmatch(r'[a-f0-9]{32}', args.finish_native)
                    or args.parent_pid is None or not 0 < args.parent_pid <= 0xFFFFFFFF
                    or args.parent_created is None or not re.fullmatch(r'[1-9][0-9]{0,19}', args.parent_created)
                    or int(args.parent_created) > 0xFFFFFFFFFFFFFFFF):
                parser.error('Native update completion requires its original operation and app process.')
        elif args.parent_pid is not None or args.parent_created is not None:
            parser.error('A parent process is only used by native update completion.')
    return args


def _access_options(parser):
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--access", choices=["ask", "full", "inherit"],
                        help="Save this task's access preference before starting work")
    access.add_argument("--yolo", dest="access", action="store_const", const="full",
                        help="Accept the risks of Full access for this task; persists until changed")


def _server_overrides(args: argparse.Namespace) -> dict:
    """Translate top-level serving options without replacing nested TLS settings."""
    overrides = {
        "port": args.port,
        "public_origins": args.public_origin,
        "trusted_proxies": getattr(args, "trusted_proxy", None),
        "session_ttl_seconds": args.session_ttl_seconds,
    }
    if args.bind is not None:
        overrides["bind"] = args.bind
    elif args.host is not None:
        overrides["bind"] = [args.host]
    tls = {key: value for key, value in {
        "cert": args.tls_cert,
        "key": args.tls_key,
    }.items() if value is not None}
    if args.tls_cert is not None and args.tls_key is not None:
        tls["method"] = "ca"
    if tls:
        overrides["tls"] = tls
    return {key: value for key, value in overrides.items() if value is not None}


def _print_completion(shell: str) -> None:
    words = "serve open tui acp run continue tool access doctor reset config service update channel setup-tls browsers completion password key sign-out --username --stdin --remove --port --workspace --data-dir --no-open --bind --host --public-origin --trusted-proxy --tls-cert --tls-key --session-ttl --version"
    if shell == "bash":
        print('complete -W "' + words + '" amplifier')
    elif shell == "zsh":
        print('#compdef amplifier\n_arguments "1:command:(serve open tui acp run continue tool access doctor reset config service update channel setup-tls browsers)"')
        print('_arguments "2:browser command:(password key sign-out)" "--username[Amplifier username]" "--stdin[Read password]" "--remove[Remove password or key]"')
    else:
        print('complete -c amplifier -f -a "serve open tui acp run continue tool access doctor reset config service update channel setup-tls browsers"')
        print('complete -c amplifier -n "__fish_seen_subcommand_from browsers" -a "password key sign-out"')
        print('complete -c amplifier -l username -l stdin -l remove')


async def _maintenance(args, data_dir):
    from .installation_health import maintenance_command
    if args.command == 'channel' and args.name is None:
        import sqlite3
        from . import release_channel_settings, release_channels
        try:
            chosen = release_channel_settings.read_saved(data_dir) or release_channels.DEFAULT
        except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
            return {'ok': False, 'status': 'unavailable',
                    'message': 'The saved update channel could not be read. No update was checked or installed.'}
        if not getattr(args, 'resolve', False):
            return {'ok': True, 'status': 'observed', 'channel': chosen, 'message': chosen}
        try:
            selection = await asyncio.to_thread(release_channels.resolve, chosen)
        except (OSError, ValueError, KeyError, RuntimeError):
            return {'ok': False, 'status': 'unavailable', 'channel': chosen,
                    'message': 'This update channel could not be checked. No update was installed.'}
        return {'ok': True, 'status': 'resolved', **selection,
                'message': f"Amplifier {selection['recipe']['version']} is selected for {chosen}."}
    if args.command == 'channel':
        action, values = 'settings.update', {'patch': {'updates': {'channel': args.name}}}
    else:
        action, values = ('updates.check' if args.check else 'updates.install'), {}
    options = {'request_id': args.request_id} if getattr(args, 'request_id', None) else {}
    result = await maintenance_command(data_dir, action, values, **options)
    request = result.get('command')
    if request is None:
        return {**result, 'ok': False, 'status': 'unavailable',
                'message': 'Amplifier is not ready. Start its service or use Repair; no update request was sent.'}
    return {'ok': request['accepted'] is True, **request,
            **({'channel': args.name} if args.command == 'channel' and request['completed'] else {})}


def _config(args, data_dir: Path) -> None:
    import yaml
    from .deployment import DEFAULT_SERVER, load_server_config, save_server_config, setting_get, setting_set
    config = load_server_config(data_dir)
    if args.config_command == "list":
        print(yaml.safe_dump(config, sort_keys=False), end="")
    elif args.config_command == "get":
        value = setting_get(config, args.key)
        if isinstance(value, (dict, list)):
            print(yaml.safe_dump(value, sort_keys=False), end="")
        else:
            print(value)
    elif args.config_command == "set":
        # Related settings (a port and the origins that name it) change in one
        # validated write, so an interrupted command cannot leave them apart.
        more = getattr(args, "more", None) or []
        if len(more) % 2:
            raise SystemExit("config set needs a value for every setting.")
        for key, value in ((args.key, args.value), *zip(more[::2], more[1::2])):
            config = setting_set(config, key, yaml.safe_load(value))
        save_server_config(data_dir, config)
    else:
        if args.key == "all":
            save_server_config(data_dir, DEFAULT_SERVER)
        else:
            save_server_config(data_dir, setting_set(config, args.key, setting_get(DEFAULT_SERVER, args.key)))


def _linked_instances_offer(args, data_dir: Path) -> None:
    """Mint one offer in the ledger the running host reads; settings are only read."""
    import json
    import uuid
    from .deployment import load_server_config
    from .errors import AppError
    from .linked_instances import LinkedInstances, _origin
    try:
        _origin(args.origin)
        # Only saved settings: a serving override here could mint an offer for an
        # address this installation was never configured to publish.
        links = LinkedInstances(data_dir, load_server_config(data_dir, create=False))
        links.require_enabled()
        offer = links.offer({"commandId": "cli-" + uuid.uuid4().hex, "origin": args.origin})
    except (AppError, OSError, ValueError) as error:
        code = getattr(error, "code", None) or "link_configuration"
        message = {
            "link_invalid": "Use an exact https:// address, such as https://computer.example:8941.",
            "link_unsupported": "Turn on linked_instances, add this address to public_origins, keep "
                                "Amplifier's local certificate, and restart Amplifier.",
        }.get(code, str(error))
        if args.json:
            print(json.dumps({"ok": False, "code": code, "message": message}))
        else:
            print(message, file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps({"ok": True, "code": offer["code"], "origin": args.origin,
                          "expiresAt": offer["expiresAt"]}))
    else:
        print(offer["code"])
        print("This code works once and expires in 5 minutes.", file=sys.stderr)


def _doctor(data_dir: Path) -> None:
    from .installation_health import doctor, display
    result = doctor(data_dir)
    display(result)
    if not result['ok']:
        raise SystemExit(1)


def _doctor_details(data_dir: Path) -> None:
    from .deployment import load_server_config
    config = load_server_config(data_dir)
    try:
        import pam  # noqa: F401
        pam_state = "available"
    except ImportError:
        pam_state = "unavailable (install python-pam and the system PAM library)"
    from .tls import ca_bytes, ca_fingerprint, tls_ready
    print(f"Amplifier {__version__}")
    print(f"Configuration: {data_dir / 'config' / 'server.yaml'}")
    print(f"Private update command details (review before sharing): {data_dir / 'updates' / 'command-details'}")
    print("PAM:", pam_state)
    print("TLS local CA:", "configured" if ca_bytes(data_dir) else "not configured")
    print("TLS listener:", "ready" if tls_ready(data_dir, config) else "not configured or not startable")
    print("CA SHA-256 fingerprint:", ca_fingerprint(data_dir) or "not configured")
    print("Binds:", ", ".join(config["bind"]))
    print("Port:", config["port"])
    from .shared_state import shared_state_home
    print("Shared session state:", shared_state_home())
    print("Standalone hosts must share the state root and canonical workspace. Connected clients use the service API.")


def _setup_tls(data_dir: Path, mode: str) -> None:
    from .tls import ca_bytes, ca_fingerprint, exported_ca_bytes, setup_local_ca, tls_ready
    if mode == "export":
        import sys
        sys.stdout.buffer.write(exported_ca_bytes(data_dir))
        return
    from .deployment import load_server_config
    config = load_server_config(data_dir)
    if mode == "status":
        configured = bool(ca_bytes(data_dir))
        print("Local CA:", "configured" if configured else "not configured")
        print("TLS:", config["tls"]["method"])
        print("TLS listener:", "ready" if tls_ready(data_dir, config) else "not configured or not startable")
        print("CA SHA-256 fingerprint:", ca_fingerprint(data_dir) or "not configured")
        if browser_entry.is_windows():
            _windows_roots(data_dir, configured)
        return
    stopped = ()
    if browser_entry.is_windows():
        from .windows_tls import ReplacedRecord as stopped
    try:
        setup_local_ca(data_dir, config, force=mode == "force")
    except stopped as stop:
        # `force` changed nothing: the record of earlier certificates cannot take one more.
        raise SystemExit(str(stop)) from None
    print("Created app-owned local CA and leaf certificate. Restart the service to use HTTPS.")
    print("CA SHA-256 fingerprint:", ca_fingerprint(data_dir))
    if mode == "force" and browser_entry.is_windows():
        from .windows_tls import keyless_identity
        if keyless_identity(data_dir) is not None:
            # No key can reissue this installation's certificate, so force made a new one.
            print("This is a new certificate. Windows asks you to confirm it the next time you open "
                  "Amplifier on this PC. Other devices must import it again (setup-tls export).")
            # Windows can still hold the replaced root. The launcher asks Windows
            # to delete it; this command cannot know which launcher the PC has.
            print("If Windows also asks whether to delete an earlier certificate, select Yes. "
                  "It asks once for each earlier certificate that it still holds. "
                  "Amplifier no longer uses them.")


def _windows_roots(data_dir: Path, configured: bool) -> None:
    """`setup-tls status` on Windows: the thumbprints that find Amplifier's certificates in Windows.

    Read-only. Only a key-less identity: for another identity Amplifier added
    nothing to Windows. Windows shows a certificate's SHA-1 thumbprint, not
    the SHA-256 fingerprint above. What cannot be read is said, never shown
    as "none": a person deletes a certificate in Windows by these lines.
    """
    from . import windows_tls, windows_trust
    try:
        identity = windows_tls.keyless_identity(data_dir)
    except (OSError, ValueError) as error:
        # No certificate at all is said above ("Local CA: not configured").
        if configured or not isinstance(error, FileNotFoundError):
            print("Thumbprint in Windows (SHA-1): Amplifier could not read its certificate")
        return
    if identity is None:
        return
    print("Thumbprint in Windows (SHA-1):", windows_trust.thumbprint(identity[0]))
    try:
        # Strict: a record that is too long to read is not "no earlier certificate".
        earlier = windows_trust.replaced(data_dir, identity[0], strict=True)
    except (OSError, ValueError, RuntimeError):
        print("Earlier certificates that Windows still holds: Amplifier could not read them")
        return
    print("Earlier certificates that Windows still holds:", len(earlier))
    for der in earlier:
        print("  " + windows_trust.thumbprint(der))


def _serve(args, data_dir: Path, *, task_runner=None) -> None:
    from .reset import repair_lock
    if sys.platform == "win32" and task_runner is not None:
        from .windows_cli_path import ensure
        ensure(data_dir)
    if task_runner is not None:
        # The host that the Windows start-at-sign-in task started. It has started
        # nothing yet and does not hold its own lock yet: the one moment for a
        # step that needs the data folder to itself. It raises no error.
        from .source_store_repair import at_host_start
        at_host_start(data_dir)
    with repair_lock(data_dir, shared=True):
        if task_runner is None:
            _serve_unlocked(args, data_dir)
        else:
            _serve_unlocked(args, data_dir, task_runner=task_runner)


@contextmanager
def _listener_sockets(binds, port, *, deferred: list[str] | None = None):
    """Reserve real listeners before application startup, without a rebind gap.

    Each configured name must succeed unless ``deferred`` is provided, in which
    case a non-loopback address that fails with EADDRNOTAVAIL is deferred when
    at least one loopback listener succeeds. Like asyncio's per-name resolution,
    an unavailable address family may yield to another result of that same name.
    Keep raw bind errors: asyncio discards EADDRNOTAVAIL and loses its errno.
    """
    from .deployment import is_loopback
    with ExitStack() as owned:
        sockets = []
        bound_hosts = []
        skipped: list[tuple[str, OSError]] = []
        host = binds[0] if binds else ""
        try:
            for host in binds:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                           flags=socket.AI_PASSIVE)
                if not infos:
                    raise socket.gaierror(socket.EAI_NONAME, "No listener addresses")
                available = []
                unavailable = None
                for family, kind, protocol, _, address in dict.fromkeys(infos):
                    try:
                        sock = socket.socket(family, kind, protocol)
                    except OSError as exc:
                        if exc.errno not in {errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT}:
                            raise
                        unavailable = exc
                        continue
                    owned.callback(sock.close)
                    if os.name == "posix" and sys.platform != "cygwin":
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
                    if family == socket.AF_INET6 and hasattr(socket, "IPPROTO_IPV6"):
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, True)
                    try:
                        sock.bind(address)
                    except OSError as exc:
                        if exc.errno != errno.EADDRNOTAVAIL:
                            raise
                        sock.close()
                        unavailable = exc
                        continue
                    # Strong reservation, including overlapping wildcard binds.
                    # TCP may queue here; authenticated HTTP health is not ready.
                    sock.listen(128)
                    sock.setblocking(False)
                    available.append(sock)
                if not available:
                    assert unavailable is not None
                    if (deferred is not None
                            and unavailable.errno == errno.EADDRNOTAVAIL
                            and not is_loopback(host)):
                        skipped.append((host, unavailable))
                        continue
                    raise unavailable
                sockets.extend(available)
                bound_hosts.append(host)
            if skipped:
                if not any(is_loopback(bound) for bound in bound_hosts):
                    host, first_error = skipped[0]
                    raise first_error
                deferred.extend(skipped_host for skipped_host, _ in skipped)
        except socket.gaierror:
            # EAI codes can collide numerically with ordinary errno values.
            raise SystemExit(
                f"Could not resolve configured bind address {host}, port {port}.\n"
                "Check the bind hostname and this computer's name resolution. "
                "No running process was stopped or replaced."
            ) from None
        except OSError as exc:
            guidance = {
                errno.EADDRINUSE: 'The address or port is already in use. Check the existing service with amplifier service status, or choose another port with --port.',
                errno.EADDRNOTAVAIL: 'The configured bind address is not available on this computer. Check its current network addresses and your bind setting.',
                errno.EACCES: 'Permission was denied. Check permission to use the configured address and port; choose an allowed port with --port if needed.',
                errno.EAFNOSUPPORT: 'The configured address family is not supported on this computer. Check its network support and your bind setting.',
                errno.EPROTONOSUPPORT: 'The configured address family is not supported on this computer. Check its network support and your bind setting.',
            }.get(exc.errno)
            if guidance is None:
                raise
            raise SystemExit(
                f"Could not start Amplifier on {host}, port {port}.\n"
                f"{guidance}\nNo running process was stopped or replaced."
            ) from None
        # Do not classify exceptions from application construction or serving as
        # bind failures. The same owned sockets close on every exit, even when
        # aiohttp never attaches them or only attaches a prefix.
        yield sockets


async def _bind_recovery_sockets(host: str, port: int) -> list[socket.socket]:
    """Attempt a single non-fatal bind of a deferred listener host without blocking the loop."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    if not infos:
        raise socket.gaierror(socket.EAI_NONAME, "No listener addresses")
    available: list[socket.socket] = []
    unavailable: OSError | None = None
    try:
        for family, kind, protocol, _, address in dict.fromkeys(infos):
            try:
                sock = socket.socket(family, kind, protocol)
            except OSError as exc:
                if exc.errno not in {errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT}:
                    raise
                unavailable = exc
                continue
            try:
                if os.name == "posix" and sys.platform != "cygwin":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
                if family == socket.AF_INET6 and hasattr(socket, "IPPROTO_IPV6"):
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, True)
                sock.bind(address)
                sock.listen(128)
                sock.setblocking(False)
            except OSError as exc:
                sock.close()
                if exc.errno != errno.EADDRNOTAVAIL:
                    raise
                unavailable = exc
                continue
            available.append(sock)
        if not available:
            assert unavailable is not None
            raise unavailable
        return available
    except BaseException:
        for sock in available:
            sock.close()
        raise


def _warn_stderr(message: str) -> None:
    try:
        print(message, file=sys.stderr, flush=True)
    except OSError:
        pass


async def _shutdown_recovered_listeners(
    servers: list[asyncio.AbstractServer],
    handlers: list,
    owned: ExitStack,
    *,
    timeout: float = _DEFERRED_BIND_SHUTDOWN_TIMEOUT,
) -> None:
    """Stop recovered listeners without awaiting unbounded srv.wait_closed().

    Follows aiohttp's TCPSite.stop() / BaseRunner.cleanup() order: stop
    accepting first, then close active client connections through each handler
    with a bounded timeout. On Python 3.13, awaiting srv.wait_closed() before
    closing clients blocks until every open connection drops, hanging teardown
    and blocking subsequent on_cleanup callbacks such as service.close().
    """
    for srv in servers:
        with suppress(Exception):
            srv.close()
    if handlers:
        with suppress(Exception):
            await asyncio.sleep(0)
    for handler in handlers:
        with suppress(Exception):
            handler.pre_shutdown()
    for handler in handlers:
        with suppress(Exception):
            await handler.shutdown(timeout)
    for srv in servers:
        if hasattr(srv, "close_clients"):
            with suppress(Exception):
                srv.close_clients()
    owned.close()


async def _attach_recovered_sockets(app, loop, new_sockets: list[socket.socket], secure, access_log_class):
    """Attach recovered listening sockets to the running aiohttp application."""
    attached_servers: list[asyncio.AbstractServer] = []
    handler = None
    try:
        handler = app._make_handler(
            loop=loop,
            access_log_class=access_log_class,
            access_log_format='%a %t "%r" %s %b',
        )
        for sock in new_sockets:
            attached_servers.append(
                await loop.create_server(handler, sock=sock, ssl=secure, backlog=128)
            )
        return handler, attached_servers
    except BaseException:
        for srv in attached_servers:
            with suppress(Exception):
                srv.close()
        if handler is not None and attached_servers:
            with suppress(Exception):
                handler.pre_shutdown()
            with suppress(Exception):
                await handler.shutdown(0)
        for sock in new_sockets:
            with suppress(Exception):
                sock.close()
        raise


def _deferred_bind_recovery(deferred: list[str], port: int, secure, access_log_class):
    """Return an aiohttp cleanup_ctx that retries deferred EADDRNOTAVAIL binds with bounded backoff."""
    async def lifetime(app):
        loop = asyncio.get_running_loop()
        servers: list[asyncio.AbstractServer] = []
        handlers = []
        owned = ExitStack()
        pending = list(deferred)
        delays = tuple(_DEFERRED_BIND_DELAYS)

        async def recover():
            remaining = list(pending)
            attempts = len(delays)
            for attempt, delay in enumerate(delays, start=1):
                await asyncio.sleep(delay)
                next_remaining: list[str] = []
                for host in remaining:
                    try:
                        bound = _bind_recovery_sockets(host, port)
                        new_sockets = await bound if inspect.isawaitable(bound) else bound
                    except OSError as exc:
                        if exc.errno == errno.EADDRNOTAVAIL:
                            next_remaining.append(host)
                            continue
                        _LOG.warning(
                            "Stopped retrying deferred bind address",
                            extra={
                                "event": "listener.bind_recovery_abandoned",
                                "host": host,
                                "port": port,
                                "errno": exc.errno,
                                "attempt": attempt,
                            },
                        )
                        _warn_stderr(
                            f"Warning: stopped retrying bind address {host}, port {port} "
                            f"after non-transient error ({exc.errno or type(exc).__name__})."
                        )
                        continue
                    try:
                        handler, attached_servers = await _attach_recovered_sockets(
                            app, loop, new_sockets, secure, access_log_class
                        )
                    except Exception as exc:
                        _LOG.warning(
                            "Stopped retrying deferred bind address after listener attach failure",
                            extra={
                                "event": "listener.bind_recovery_abandoned",
                                "host": host,
                                "port": port,
                                "errno": getattr(exc, "errno", None),
                                "error": type(exc).__name__,
                                "attempt": attempt,
                            },
                            exc_info=True,
                        )
                        _warn_stderr(
                            f"Warning: stopped retrying bind address {host}, port {port} "
                            f"after listener attach error ({getattr(exc, 'errno', None) or type(exc).__name__})."
                        )
                        continue
                    for sock in new_sockets:
                        owned.callback(sock.close)
                    handlers.append(handler)
                    servers.extend(attached_servers)
                    _LOG.info(
                        "Recovered deferred bind address",
                        extra={
                            "event": "listener.bind_recovered",
                            "host": host,
                            "port": port,
                            "attempt": attempt,
                        },
                    )
                    _warn_stderr(
                        f"Amplifier recovered deferred bind address {host}, port {port} "
                        f"(attempt {attempt}/{attempts})."
                    )
                remaining = next_remaining
                if not remaining:
                    return
            if remaining:
                _LOG.warning(
                    "Deferred bind addresses remained unavailable after bounded retries",
                    extra={
                        "event": "listener.bind_recovery_exhausted",
                        "deferred_binds": list(remaining),
                        "port": port,
                        "attempts": attempts,
                    },
                )
                _warn_stderr(
                    f"Warning: configured bind address(es) {', '.join(remaining)} on port {port} "
                    f"remained unavailable (EADDRNOTAVAIL) after {attempts} retry attempts; "
                    "continuing on active listeners. Restart Amplifier once the network interface returns."
                )

        task = asyncio.create_task(recover())
        try:
            yield
        finally:
            try:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    _LOG.warning(
                        "Deferred bind recovery task ended with an unexpected error",
                        extra={
                            "event": "listener.bind_recovery_error",
                            "deferred_binds": list(pending),
                            "port": port,
                        },
                        exc_info=True,
                    )
            finally:
                await _shutdown_recovered_listeners(servers, handlers, owned)

    return lifetime


def _serve_unlocked(args, data_dir: Path, *, task_runner=None) -> None:
    from .deployment import load_server_config
    from .tls import ssl_context
    config = load_server_config(data_dir, overrides=_server_overrides(args))
    os.environ["AMPLIFIER_WEB_HOME"] = str(data_dir)
    secure = ssl_context(data_dir, config)
    deferred: list[str] = []
    with _listener_sockets(config["bind"], config["port"], deferred=deferred) as sockets:
        if deferred:
            _serve_listeners(args, data_dir, config, secure, sockets,
                             task_runner=task_runner, deferred=deferred)
        else:
            _serve_listeners(args, data_dir, config, secure, sockets, task_runner=task_runner)


def _configured_address(config: dict, secure: bool, *, active_binds: list[str] | None = None) -> str:
    scheme = "https" if secure else "http"
    binds = active_binds or config['bind']
    browser_host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(binds[0], binds[0])
    if ':' in browser_host:
        browser_host = f'[{browser_host}]'
    return (config["public_origins"][0] if config["public_origins"] else
            f"{scheme}://{browser_host}:{config['port']}")


def _state_folder_in_use_message(data_dir: Path, config: dict, *, secure: bool | None = None) -> str:
    from shlex import quote
    if secure is None:
        secure = config["tls"]["method"] != "none"
    url = _configured_address(config, secure)
    return (
        f"This Amplifier state folder is already in use: {data_dir}\n"
        f"Configured address: {url}\n"
        f"Check the existing service with amplifier --data-dir {quote(str(data_dir))} service status. "
        "No running process was stopped or replaced."
    )


def _is_publishing_owner_conflict(exc: BaseException) -> bool:
    from amplifier_publishing import PublishingError
    # The same library error can also mean unsupported OS locking. Only an
    # actual held-lock conflict establishes that another process owns it.
    return (isinstance(exc, PublishingError)
            and exc.code == 'root_busy'
            and isinstance(exc.__cause__, BlockingIOError))


def _serve_listeners(args, data_dir, config, secure, sockets, *, task_runner=None,
                     deferred: list[str] | None = None):
    from aiohttp import web
    from .settings_migration import migrate_settings
    migrate_settings(data_dir, [args.workspace])
    from .host.config import load_config
    load_config(args.workspace)
    from .server import create_app
    scheme = "https" if secure else "http"
    deferred_binds = list(deferred or ())
    active_binds = [bind for bind in config['bind'] if bind not in deferred_binds] or list(config['bind'])
    url = _configured_address(config, bool(secure), active_binds=active_binds)
    timer = None

    if deferred_binds:
        _LOG.warning(
            "Continuing startup without unavailable secondary bind address(es)",
            extra={
                "event": "listener.bind_degraded",
                "errno": errno.EADDRNOTAVAIL,
                "deferred_binds": deferred_binds,
                "active_binds": active_binds,
                "port": config["port"],
                "retry_attempts": len(_DEFERRED_BIND_DELAYS),
            },
        )
        _warn_stderr(
            f"Warning: configured bind address(es) {', '.join(deferred_binds)} on port {config['port']} "
            f"are unavailable (EADDRNOTAVAIL); continuing on {', '.join(active_binds)} "
            f"and retrying in the background ({len(_DEFERRED_BIND_DELAYS)} bounded attempts)."
        )

    def listening(_message):
        # aiohttp calls this only after every held socket has attached.
        # TCP reservation and application startup alone cannot establish this.
        nonlocal timer
        if task_runner is not None:
            task_runner.phase("listening")
        print(f"Amplifier · listening on {', '.join(active_binds)}, port {config['port']} ({scheme})\n"
              f"Workspace: {args.workspace}\nState: {data_dir}")
        if config['public_origins']:
            for origin in config['public_origins']:
                print(f"Configured public address (not checked): {origin}")
        else:
            print(f"Open: {url}")
        if not args.no_open:
            timer = threading.Timer(1.5, lambda: _open_browser_safely(args, data_dir, config)
                                    if browser_entry.is_windows() else webbrowser.open(url))
            timer.daemon = True
            timer.start()

    from .mcp_oauth import SafeAccessLogger
    from amplifier_publishing import PublishingError
    try:
        options = {'workspace': args.workspace, 'server_config': config}
        if getattr(args, 'candidate_wheel', None):
            options['candidate_wheel'] = args.candidate_wheel
        if task_runner is None and not deferred_binds:
            app = create_app(data_dir, **options)
        else:
            async def managed_app():
                created = create_app(data_dir, **options)
                app = await created if inspect.isawaitable(created) else created
                if task_runner is not None:
                    task_runner.attach(app)
                    # The definition of the Windows task that started this host. The
                    # host compared it with the Task Scheduler's before it served.
                    app["owner_task"] = task_runner.spec
                if deferred_binds and isinstance(app, web.Application):
                    app.cleanup_ctx.append(
                        _deferred_bind_recovery(deferred_binds, config["port"], secure, SafeAccessLogger)
                    )
                return app
            app = managed_app()
        from .setup_proxy import register_amplifier_port, unregister_amplifier_port
        bound_ports = [s.getsockname()[1] for s in sockets]
        for p in bound_ports:
            register_amplifier_port(p)
        try:
            web.run_app(app,
                        sock=sockets, ssl_context=secure, print=listening, access_log_class=SafeAccessLogger, access_log_format='%a %t "%r" %s %b')
        finally:
            for p in bound_ports:
                unregister_amplifier_port(p)
    except PublishingError as exc:
        if not _is_publishing_owner_conflict(exc):
            raise
        raise SystemExit(_state_folder_in_use_message(data_dir, config, secure=bool(secure))) from None
    finally:
        if timer is not None:
            timer.cancel()


def _say_waiting():
    try:
        print("Amplifier is not ready yet. Waiting up to a minute for it.", file=sys.stderr, flush=True)
    except OSError:
        pass  # Nobody reads this output any more. The wait itself goes on.


def _open_again():
    """The next step after a failed `open`. On Windows none: the command does not name itself."""
    return "" if browser_entry.is_windows() else " " + browser_entry.RUN_OPEN


def _open_browser(args, data_dir, config, *, wait=0.0):
    if args.no_open:
        print("Browser opening disabled; no browser grant was issued.")
        return
    if browser_entry.is_windows():
        url = asyncio.run(browser_entry.owner_browser_url(data_dir, config, wait=wait, waiting=_say_waiting))
    else:
        from types import SimpleNamespace
        from .update_readiness import probe_targets
        urls, _ = probe_targets(SimpleNamespace(home=data_dir, service=SimpleNamespace(
            server_config=config, port=config["port"])))
        url = (config["public_origins"] or [urls[0].removesuffix("/api/health")])[0]
    try:
        opened = webbrowser.open(url)
    except Exception:
        # Some browser backends include the URL (and grant) in exceptions.
        raise browser_entry.BrowserEntryUnavailable("Could not open the browser." + _open_again()) from None
    if not opened:
        raise browser_entry.BrowserEntryUnavailable("The browser did not accept the open request." + _open_again())


def _native_browser_entry(args, data_dir):
    """One private child-pipe result for a local native workspace, never terminal output."""
    import json
    import stat
    from .consumer_network import existing_network
    from .deployment import load_server_config

    if (not browser_entry.is_windows() or args.no_open or _server_overrides(args)
            or sys.stdout is None or not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)):
        raise browser_entry.BrowserEntryUnavailable("Native entry requires its private output pipe.")
    config = load_server_config(data_dir, create=False)
    origin = existing_network(data_dir)["origin"]
    url = asyncio.run(browser_entry.owner_browser_url(
        data_dir, config, wait=browser_entry.HOST_WAIT, browser_origin=origin,
        next_path=args.next_path if args.next_path is not None else "/"))
    # The native caller consumes this once in memory. No progress or confirmation
    # line shares stdout; failure/closed-pipe handling never repeats issuance.
    result = json.dumps({"schemaVersion": 1, "url": url}, separators=(",", ":")) + "\n"
    if len(result.encode("utf-8")) > 4096:
        raise browser_entry.BrowserEntryUnavailable("The native entry result is too large.")
    sys.stdout.write(result)
    sys.stdout.flush()


def _remote_origins(config):
    """Amplifier's addresses for other devices; none is a plain refusal."""
    from urllib.parse import urlsplit
    remote = [origin for origin in config["public_origins"] if origin.startswith("https://")
              and not browser_entry.loopback_host(urlsplit(origin).hostname)]
    if not remote:
        raise SystemExit("Amplifier has no address for other devices yet; add one with "
                         "amplifier config set public_origins (the deployment guide has the steps).")
    return remote


def _browser_password(args, data_dir):
    """The password never goes through arguments, output or exception text."""
    if not browser_entry.is_windows():
        raise SystemExit("On this computer, sign in with the host account password on the sign-in page.")
    if args.remove:
        if args.stdin or args.username is not None:
            raise SystemExit("Use --remove without --username or --stdin.")
        return _browser_key(args, data_dir)
    import getpass
    from .deployment import validate_sign_in_username
    saving = False
    try:
        if args.username is not None:
            try:
                username = validate_sign_in_username(args.username)
            except ValueError:
                raise SystemExit("Use a username of 1 to 256 characters. Do not use control characters. "
                                 "Nothing was changed.") from None
        else:
            username = browser_entry.sign_in_username(data_dir)
            if not username:
                raise SystemExit("No Amplifier username is set. Run: "
                                 "amplifier browsers password --username NAME. Nothing was changed.")
        if args.stdin:
            password = sys.stdin.readline(browser_entry.PASSWORD_MAX + 3).removesuffix("\n").removesuffix("\r")
        else:
            # Do not allow getpass to fall back to visible input.
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("New Amplifier password: ")
                confirm = getpass.getpass("New Amplifier password again: ")
            if password != confirm:
                raise SystemExit("The two passwords are not the same. Nothing was changed.")
        saving = True
        browser_entry.set_password(data_dir, password)
        browser_entry.save_sign_in_settings(data_dir, username=username, dismissed=True)
    except browser_entry.PasswordRefused as refused:
        raise SystemExit(str(refused)) from None
    except browser_entry.BrowserEntryUnavailable as unavailable:
        raise SystemExit(str(unavailable)) from None
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        if saving:
            raise SystemExit("Amplifier could not confirm the change. Set the username and password again.") from None
        raise SystemExit("The password was not read. Nothing was changed.") from None
    except (OSError, ValueError):
        raise SystemExit("Amplifier could not confirm the change. Set the username and password again.") from None
    print("The Amplifier password is set.")
    print("Username: " + username)
    print("Use it at this PC's local Amplifier address and at its addresses for other devices.")
    print("Browsers that are signed in stay signed in.")


def _browser_key(args, data_dir):
    """Show the owner a new sign-in key once, or remove the saved one. No credential is read."""
    if not browser_entry.is_windows():
        raise SystemExit("On this computer, sign in with the host account password on the sign-in page.")
    if args.remove:
        try:
            removed = browser_entry.remove_key(data_dir)
        except (OSError, ValueError):
            # The record may or may not have changed: a save can fail after it is in place.
            raise SystemExit(f"Amplifier could not confirm that the sign-in key or password is removed (its record is in {data_dir}). "
                             "Run the command again. To end it another way, run this: "
                             "amplifier browsers sign-out.") from None
        print("The saved sign-in key or password is removed. Browsers that are signed in stay signed in." if removed
              else "No sign-in key or password was saved.")
        return
    from .deployment import load_server_config
    try:
        remote = _remote_origins(load_server_config(data_dir, overrides=_server_overrides(args)))
        key, replaced = browser_entry.make_key(data_dir)
    except browser_entry.BrowserEntryUnavailable as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError):
        # The record may or may not have changed: a save can fail after it is in place. A key that was
        # saved and not shown is known to nobody.
        raise SystemExit(f"Amplifier could not confirm that a new sign-in key is saved (its record is in {data_dir}). "
                         "No key is shown. A key that you had before may no longer work. "
                         "Run the command again. If it fails again, run amplifier browsers sign-out, "
                         "then this command.") from None
    print("Save this sign-in key now, for example in a password manager. Amplifier does not show it again.")
    print()
    print("    " + browser_entry.SavedKey.display(key))
    print()
    print("Username: " + browser_entry.sign_in_username(data_dir))
    print('Open Amplifier and type this username and the key in the field "Password". '
          "Addresses for other devices:")
    for origin in remote:
        print("  " + origin)
    print('Amplifier must be running. It uses a new address only after the steps "Turn remote access on" '
          "of the deployment guide.")
    print("To set a password of your own instead, use the app on the PC: " + browser_entry.SETTINGS_PATH)
    print("The key works until you make a new key, set a password, remove it (amplifier browsers key --remove) "
          "or sign out all browsers.")
    if replaced:
        print("The earlier key or password no longer works.")


def _open_browser_safely(args, data_dir, config):
    try:
        _open_browser(args, data_dir, config)
    except (OSError, ValueError, RuntimeError):
        print("Owner browser entry is unavailable. Verify private storage and the owned local host, then run amplifier open.", file=sys.stderr)


def _tui(args, data_dir):
    from .terminal_cli import install, saved
    if args.tui_command == 'install':
        return install(args, data_dir)
    if args.setup_file:
        raise ValueError('--setup-file is only valid with tui install.')
    managed = saved()
    if args.tui_command == 'status':
        print('Terminal connected to ' + managed['server'] if managed else 'No managed terminal installation. Run amplifier tui install.')
        return
    # Connected Terminal uses this scope for Resume, latest and paged listings.
    args.tui_workspace = args.tui_workspace or str(Path.cwd().resolve())
    if managed:
        import subprocess
        options = []
        if not args.server:
            args.server = managed['server']
            args.token_file = args.token_file or managed['tokenFile']
            args.ca_file = args.ca_file or managed.get('caFile')
        for key in ('server', 'token_file', 'ca_file', 'client', 'state_dir', 'session'):
            if getattr(args, key):
                options += ['--' + key.replace('_', '-'), str(getattr(args, key))]
        if args.tui_workspace:
            options += ['--workspace', args.tui_workspace]
        if args.resume is not None:
            options += ['--resume'] + ([args.resume] if args.resume else [])
        for key in ('new', 'list_sessions'):
            if getattr(args, key):
                options += ['--' + key.replace('_', '-')]
        print('Connecting to ' + args.server, flush=True)
        raise SystemExit(subprocess.call([str(Path(managed['environment']) / 'bin/python'), '-m', 'amplifier_tui.connected', *options]))
    try:
        from amplifier_tui.connected import main as launch
    except ModuleNotFoundError as exc:
        if exc.name not in {"amplifier_tui", "amplifier_tui.connected"}:
            raise
        raise SystemExit("Terminal client is optional. Run amplifier tui install, or open /setup/terminal on your Amplifier service.") from None
    options = []
    server = args.server
    if not server:
        from .deployment import load_server_config
        config = load_server_config(data_dir)
        secure = config["tls"]["method"] != "none"
        server = f"{'https' if secure else 'http'}://127.0.0.1:{config['port']}"
        if not args.token_file and not os.environ.get("AMPLIFIER_UNIFIED_TOKEN"):
            options += ["--token-file", str(data_dir / "config/auth/control-token")]
        ca = data_dir / "config/tls/ca.crt"
        if secure and not args.ca_file and ca.is_file():
            options += ["--ca-file", str(ca)]
    options += ["--server", server]
    for key in ("token_file", "ca_file", "client", "state_dir", "session"):
        if getattr(args, key):
            options += ["--" + key.replace("_", "-"), str(getattr(args, key))]
    if args.tui_workspace:
        options += ["--workspace", args.tui_workspace]
    if args.resume is not None:
        options += ["--resume"] + ([args.resume] if args.resume else [])
    for key in ("new", "list_sessions"):
        if getattr(args, key):
            options += ["--" + key.replace("_", "-")]
    return launch(options)


def _open_background_service(args, data_dir):
    from . import deployment_service as service
    from .installation_health import status, display
    import subprocess
    try:
        print('Starting Amplifier in the background…', flush=True)
        if service.managed(data_dir):
            service.command('start', data_dir)
        else:
            service.install(data_dir, args.workspace)
        result = asyncio.run(status(data_dir, wait=60))
        display(result)
        if not result['ok']:
            raise SystemExit(1)
        if not args.no_open and result.get('url'):
            # Preserve the user's chosen browser address. The status report
            # explicitly separates it from the verified host listener.
            webbrowser.open((result.get('publicUrls') or [result['url']])[0])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f'Background setup did not complete: {exc}\nRun amplifier serve to run in this terminal.') from None


def main():
    # Recognize explicit repair before following an older/broken active pointer.
    # Reset remains dependency-free; saved-pause repair uses this package with
    # the existing runtime. Other commands retain the active generation's parser.
    probe = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    _connection_options(probe)
    probe.add_argument("command", nargs="?")
    probe.add_argument("--repair-paused")
    try:
        recovery, _ = probe.parse_known_args(sys.argv[1:])
    except argparse.ArgumentError:
        recovery = None
    if recovery is not None and recovery.command == "repair":
        args = _parse()
        if browser_entry.is_windows():
            raise SystemExit("Open Amplifier Setup and choose Repair. Your chats and settings will be kept.")
        from .consumer_online import main as repair
        options = ["--repair", "--adopt-existing"]
        for name in ("yes", "no_start", "json", "make_shared_private", "no_open"):
            if getattr(args, name):
                options.append("--" + name.replace("_", "-"))
        return repair(options, expected_home=_data_dir(args.data_dir))
    if recovery is not None and recovery.command == "uninstall":
        from .consumer_uninstall import cli as uninstall
        return uninstall(_parse(), _data_dir(recovery.data_dir))
    if recovery is not None and recovery.command == "reset":
        from .reset import run
        return run(_parse())
    if recovery is not None and recovery.command == "doctor" and recovery.repair_paused:
        # Deliberately use this package's repair, even when the installed active
        # generation predates it. Never replace that generation or start a host.
        import json
        from .execution_repair import repair_paused
        args = _parse()
        try:
            result = repair_paused(_data_dir(args.data_dir), args.repair_paused)
        except (OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(result) if args.json else
              f"Saved pause reconciled ({result['workersReconciled']} worker records changed). "
              "The service remains stopped; start it normally to continue its existing update.")
        return
    from .host_dependencies import prepare_environment
    prepare_environment()
    from .application_generations import delegate
    delegate()
    args = _parse()
    from .deployment import load_server_config
    data_dir = _data_dir(args.data_dir)
    if args.command == "acp":
        from .acp_stdio import run
        try:
            return asyncio.run(run(args, data_dir))
        except (OSError, ValueError, RuntimeError) as exc:
            print(str(exc) or "ACP attachment ended; inspect retained work before retrying.", file=sys.stderr)
            raise SystemExit(1) from None
    if args.command == "runtime":
        from .installation_runtime import prepare, status
        os.environ["AMPLIFIER_WEB_HOME"] = str(data_dir)
        try:
            result = (asyncio.run(prepare(data_dir)) if args.runtime_command == "prepare"
                      else status(data_dir))
        except (OSError, ValueError, RuntimeError):
            raise SystemExit("Default runtime preparation did not complete. Private installation receipts were retained; no message was sent.") from None
        if args.json:
            import json
            print(json.dumps(result))
        else:
            print(("Runtime dependencies are prepared. Connect an AI account in the app; no conversation worker or model request was started."
                   if result.get("connectionRequired") else
                   "Default runtime is prepared; no model request was sent.")
                  if result["ok"] else result["message"])
        if not result["ok"]:
            raise SystemExit(1)
        return
    if args.command == "tui":
        try:
            return _tui(args, data_dir)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
    if args.command == "completion":
        _print_completion(args.shell)
        return
    if args.command in {'update', 'channel'}:
        import json
        if args.command == 'update' and args.finish_native:
            if sys.platform == 'win32':
                from .consumer_online_windows import apply_native_update_after_exit
            elif sys.platform == 'linux':
                from .consumer_online_setup import apply_native_update_after_exit
            else:
                raise SystemExit('This platform uses its native application updater.')
            result = apply_native_update_after_exit(data_dir, args.finish_native,
                args.parent_pid, args.parent_created, sys.stdin.buffer, sys.stdout.buffer)
            if not result.get('ok'):
                raise SystemExit(1)
            return
        result = asyncio.run(_maintenance(args, data_dir))
        print(json.dumps(result) if args.json else result['message'])
        if not result['ok']:
            raise SystemExit(1)
        return
    if args.command == "config":
        _config(args, data_dir)
        return
    if args.command == "linked-instances":
        _linked_instances_offer(args, data_dir)
        return
    if args.command == "browsers":
        if args.browsers_command == "password":
            return _browser_password(args, data_dir)
        if args.username is not None or args.stdin:
            raise SystemExit("--username and --stdin are only valid with browsers password.")
        if args.remove and args.browsers_command != "key":
            raise SystemExit("--remove is only valid with browsers key or browsers password.")
        if args.browsers_command == "key":
            return _browser_key(args, data_dir)
        from .auth import SignOutUncertain, sign_out_all
        try:
            sign_out_all(data_dir)
        except SignOutUncertain:
            raise SystemExit("Amplifier could not confirm that every browser is signed out. "
                             "Run the command again.") from None
        except (OSError, ValueError):
            raise SystemExit("Browsers were NOT signed out: the sign-out time could not be saved in "
                             f"{data_dir}. Nothing was changed.") from None
        print("All browsers on all devices are signed out. A running Amplifier applies this within a few seconds.")
        print("To use Amplifier in a browser again, open it from this computer.")
        if not browser_entry.is_windows():
            return                                          # Only a Windows host has a sign-in key or password.
        try:
            # The saved second ends a key from before it (auth.sign_in_key_is_current). That rule reads the
            # clock of this PC, so the record of the key is removed as well: a key must not come back when a
            # clock that was set back reaches the second of the key again.
            if browser_entry.remove_key(data_dir):
                print("The saved sign-in key or password no longer works. Set a new password in the app on the PC "
                      "when you need one.")
        except (OSError, ValueError):
            print("Amplifier could not confirm that the saved sign-in key or password is removed. Run this: "
                  "amplifier browsers key --remove.")
        return
    if args.command == "doctor":
        # Escape unencodable diagnostic text, not output from other commands.
        if sys.platform == "win32":
            for stream in (getattr(sys, "stdout", None), getattr(sys, "stderr", None)):
                if callable(getattr(stream, "reconfigure", None)):
                    try:
                        stream.reconfigure(errors="backslashreplace")
                    except (OSError, ValueError):
                        pass
        from .installation_health import doctor, display
        result = doctor(data_dir)
        display(result, as_json=args.json, verbose=args.verbose)
        if args.verbose and not args.json:
            _doctor_details(data_dir)
        if not result['ok']:
            raise SystemExit(1)
        return
    if args.command == "setup-tls":
        _setup_tls(data_dir, args.mode)
        return
    if args.command == "service":
        from . import deployment_service
        import subprocess
        try:
            if args.replace and args.service_command != "install":
                raise ValueError("--replace is only valid with service install.")
            if args.service_command == "install":
                result = deployment_service.install(data_dir, args.workspace, replace=args.replace)
                if result['status'] == 'current':
                    print(f"Service configuration already matches: {result['path']}\n"
                          "After a package update, use amplifier service restart to load the new version.")
                else:
                    print(f"Service {result['status']}: {result['path']}")
                if result.get('backup'):
                    print(f"Previous definition saved at: {result['backup']}")
            elif args.service_command == "status":
                run_service_status(data_dir, wait=args.wait, as_json=args.json, verbose=args.verbose)
            elif args.service_command == "stop":
                run_service_stop(data_dir)
            elif args.service_command == "uninstall":
                deployment_service.uninstall(data_dir)
            else:
                deployment_service.command(args.service_command, data_dir)
                if args.service_command in {'start', 'restart'}:
                    from .installation_health import status, display
                    result = asyncio.run(status(data_dir, wait=60))
                    display(result, as_json=args.json, verbose=args.verbose)
                    if not result['ok']:
                        raise SystemExit(1)
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            raise SystemExit(f"Service {args.service_command} did not complete: {exc}") from None
        return
    background_launch = args.command is None and not _server_overrides(args)
    if background_launch and sys.platform == 'win32':
        raise SystemExit(
            "Windows default launcher remains unavailable pending native owner-browser and "
            "task/host qualification. No service was installed or started.")
    if args.command == "open" and args.native_json:
        try:
            _native_browser_entry(args, data_dir)
        except Exception:
            # Neither child exceptions nor a partially written result may turn
            # the transient grant into diagnostic text or another open request.
            raise SystemExit("Amplifier could not prepare its local sign-in.") from None
        return
    config = load_server_config(data_dir, overrides=_server_overrides(args))
    args.port, args.data_dir = config["port"], str(data_dir)
    if args.command == "open":
        # Explicit foreground-owner entry only. Default Windows launch and
        # Scheduler/installer activation remain independently gated above.
        try:
            # The host can be away for some seconds: it restarts to finish an
            # update. Wait for it, then open the browser once.
            _open_browser(args, data_dir, config, wait=browser_entry.HOST_WAIT)
        except (OSError, ValueError):
            raise SystemExit("Cannot open the owned host." + _open_again()) from None
        except browser_entry.BrowserEntryUnavailable as exc:
            raise SystemExit(str(exc)) from None
        if not args.no_open:
            print(browser_entry.OPENED, flush=True)
        return
    if args.command in {"run", "continue", "tool", "access"}:
        os.environ["AMPLIFIER_WEB_HOME"] = str(data_dir)
        from .settings_migration import migrate_settings
        migrate_settings(data_dir, [args.workspace])
        from .host.config import load_config
        load_config(args.workspace)
        from .headless import run
        from amplifier_publishing import PublishingError
        try:
            raise SystemExit(asyncio.run(run(args, config=config)))
        except PublishingError as exc:
            if not _is_publishing_owner_conflict(exc):
                raise
            raise SystemExit(_state_folder_in_use_message(data_dir, config)) from None
        except (RuntimeError, ValueError, TimeoutError) as exc:
            print(str(exc) or "The task exceeded its wait timeout.", file=sys.stderr)
            raise SystemExit(1)
    # Explicit serving options preserve the existing foreground launch contract.
    # The ordinary first launch installs/starts the per-user background service.
    if background_launch:
        _open_background_service(args, data_dir)
    else:
        _serve(args, data_dir)


if __name__ == "__main__":
    main()
