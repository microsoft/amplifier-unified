"""Small online installer shared by native packages and the bash entry.

Only selected verified application code runs. The bootstrap never edits a host
database, pauses work, registers a service or handles certificate trust itself.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from . import release_channels as channels
from .consumer_composition import compose
from . import update_diagnostics as diagnostics


FAILURE_PHASES = {"validate", "resolve", "prepare", "discover", "install", "result-write"}


def _failure_line(result):
    """Small installer-log projection, never a copy of backend output."""
    phase = result.get("failurePhase")
    if not isinstance(phase, str) or phase not in FAILURE_PHASES:
        return None
    error = result.get("errorType")
    code = result.get("osError")
    location = result.get("failureLocation")
    return "|".join(("AmplifierSetupFailure", phase,
                     error if isinstance(error, str) and error in diagnostics.ERROR_TYPES else "-",
                     code if isinstance(code, str) and code in errno.errorcode.values() else "-",
                     location if diagnostics.failure_location(location) else "-"))


def default_destination():
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise ValueError("Sign in to the account that will use Amplifier.")
        return Path(base) / "Amplifier"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Amplifier"
    return Path.home() / ".local/share/amplifier-unified"


def _write_new(path, value):
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(value, output, sort_keys=True)
        output.write("\n")


def _backend(python, request, request_path):
    _write_new(request_path, request)
    # -I ignores source/Python environment injection; -B leaves sealed bytes
    # untouched. The selected runtime's site-packages supplies all dependencies.
    # The backend owns phase deadlines and recovery. An outer deadline can kill
    # that owner between valid phases while its installation child keeps running.
    command = [str(python), "-B", "-I", "-m", "amplifier_web.consumer_online_setup"]
    if request.get("nativeClient") is True:
        # Old backends must reject this option before any setup effect, rather
        # than silently ignore a new JSON field and create a browser shortcut.
        command.append("--native-client")
    result = subprocess.run([*command, "--request", str(request_path)], capture_output=True, text=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if len(result.stdout) > 128 * 1024:
        raise ValueError("The setup response is too large.")
    try:
        value = channels.decode(result.stdout.encode())
    except ValueError as error:
        raise RuntimeError("Setup did not return a result. Check its saved operation before trying again.") from error
    if not isinstance(value, dict) or value.get("schemaVersion") != 1 or (result.returncode and value.get("ok") is not False):
        raise RuntimeError("Setup could not confirm its result. Check its saved operation before trying again.")
    return value


def _prepare(selection, folder):
    inputs = channels.download(selection["recipe"], folder / "inputs")
    result = compose(inputs / "application.zip", inputs / "runtime.zip", inputs / "manifest.json",
                     folder / "payload", recipe=selection["recipe"])
    return inputs, result


def install(args):
    args._phase = "validate"
    if hasattr(os, "getuid") and os.getuid() == 0:
        raise ValueError("Run Amplifier setup as the account that will use it, not as administrator.")
    native_client = getattr(args, "native_client", False)
    if native_client and sys.platform != "linux":
        raise ValueError("This native setup mode is for the Ubuntu app.")
    destination = Path(args.destination) if args.destination else default_destination()
    if not destination.is_absolute():
        raise ValueError("Choose an absolute installation folder.")
    # The neutral bootstrap cannot execute an old or damaged installation to
    # discover its choice. A verified channel package supplies that reader.
    args._phase = "resolve"
    selection = channels.resolve(args.channel or channels.DEFAULT)
    # macOS's /tmp (and some TMPDIR values) aliases a physical directory.
    # Allocate our workspace there; keep composition's destination checks strict.
    args._phase = "prepare"
    temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="amplifier-setup-", dir=temporary_root) as temporary:
        folder = Path(temporary)
        initial = folder / "initial"
        initial.mkdir(mode=0o700)
        inputs, prepared = _prepare(selection, initial)
        args._phase = "discover"
        found = _backend(prepared["python"], {"schemaVersion": 1, "action": "discover",
                         "destination": str(destination)}, folder / "discover.json")
        if found.get("ok") is False or found.get("status") == "unknown":
            return {**found, "failurePhase": "discover"}
        args._phase = "resolve"
        chosen = channels.channel(args.channel or found.get("channel") or channels.DEFAULT)
        if chosen != selection["channel"]:
            selection = channels.resolve(chosen)
            args._phase = "prepare"
            chosen_folder = folder / "selected"
            chosen_folder.mkdir(mode=0o700)
            inputs, prepared = _prepare(selection, chosen_folder)
        args._phase = "install"
        yes = args.yes
        if not yes and not args.json and sys.stdin.isatty():
            yes = input("Install Amplifier and keep your chats and settings? [y/N] ").strip().lower() in {"y", "yes"}
        recipe = selection["recipe"]
        request = {"schemaVersion": 1, "action": "install", "destination": str(destination),
                   "archive": str(inputs), "payload": prepared["directory"], "delivery": channels.delivery(selection),
                   **{key: recipe[key] for key in ("version", "revision", "target")},
                   "channel": chosen, "yes": yes, "repair": args.repair,
                   "adoptExisting": args.adopt_existing, "makeSharedPrivate": args.make_shared_private,
                   "noOpen": args.no_open}
        if native_client:
            request["nativeClient"] = True
        if getattr(args, "windows_desktop", None):
            if sys.platform != "win32" or not args.windows_desktop.is_absolute() or not args.windows_desktop_sha256:
                raise ValueError("Use the native Windows installer for this app package.")
            module = Path(prepared["python"]).parent / "Lib/site-packages/amplifier_web/windows_consumer_desktop.py"
            if not module.is_file():
                raise ValueError("This update channel does not yet include the native Windows app. Choose a compatible channel.")
            request["windowsDesktop"] = {"directory": str(args.windows_desktop), "sha256": args.windows_desktop_sha256}
        if args.no_start:
            request["startup"] = False
        result = _backend(prepared["python"], request, folder / "install.json")
        if result.get("ok") is False or result.get("status") not in {"ready", "installed"}:
            result = {**result, "failurePhase": "install"}
        return {**result, "channel": chosen, "release": {
            **{key: recipe[key] for key in ("version", "revision", "target", "sequence")},
            "recipe": selection["artifact"]}}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install or repair Amplifier. Your chats and settings are kept.")
    parser.add_argument("--channel", choices=channels.CHANNELS)
    parser.add_argument("--destination")
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--adopt-existing", action="store_true")
    parser.add_argument("--make-shared-private", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Confirm installation with existing chats preserved.")
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--no-start", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--native-client", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--windows-desktop", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--windows-desktop-sha256", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args._phase = "validate"
    try:
        if args.result_file and not args.result_file.is_absolute():
            raise ValueError("The setup result file must be an absolute path.")
        result = install(args)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        result = {"schemaVersion": 1, "ok": False, "status": "failed",
                  "failurePhase": args._phase, **diagnostics.exception_facts(error),
                  "message": (str(error) if isinstance(error, ValueError) else
                              "Setup could not finish. Check the connection and any saved installation result before trying again.")}
    exit_code = 1 if result.get("ok") is False else (0 if result.get("status") in {"ready", "installed"} else 2)
    failure = result
    if args.result_file:
        try:
            _write_new(args.result_file, result)
        except (OSError, ValueError, TypeError) as error:
            # Installation may have succeeded. Keep that outcome; never retry
            # effects or overwrite an earlier result to repair reporting.
            failure = {"failurePhase": "result-write", **diagnostics.exception_facts(error)}
            result = {**result, "resultFileError": failure}
            exit_code = 1
        if exit_code:
            line = _failure_line(failure)
            if line:
                print(line, file=sys.stderr)
    message = result.get("message", result.get("status", ""))
    if "resultFileError" in result:
        message = "Setup could not save its result. Check the installation before trying again."
    print(json.dumps(result, sort_keys=True) if args.json else message)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
