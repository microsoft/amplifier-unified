"""Shared setup reader for public releases or included complete packages.

Only selected verified application code runs. The bootstrap never edits a host
database, pauses work, registers a service or handles certificate trust itself.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import json
import os
import re
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid
import zipfile

from . import release_channels as channels
from .consumer_composition import RELEASE_URL, compose
from .consumer_bundles import _io_path, stage_archive
from . import update_diagnostics as diagnostics


FAILURE_PHASES = {"validate", "resolve", "prepare", "discover", "plan", "confirm", "install", "result-write",
                  "remove-plan", "remove", "remove-observe", "observe", "start"}
REMOVE_ACTIONS = {"remove-plan", "remove", "remove-observe", "observe"}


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
    base = Path.home() / ".local/share"
    roots = [base / name for name in ("amplifier", "amplifier-unified", "amplifier-host")]
    present = [root for root in roots if os.path.lexists(root)]
    if len(present) > 1:
        raise ValueError("More than one Amplifier folder exists. Choose the installation folder explicitly; its files were kept.")
    # Existence selects only where to inspect. Ordinary discovery must still
    # prove ownership, including an unfinished setup or a completed removal.
    return present[0] if present else roots[0]


def _write_new(path, value, *, directory=None):
    path = Path(path)
    fd = os.open(path.name if directory is not None else path,
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(value, output, sort_keys=True)
        output.write("\n")


def _backend(python, request, request_path, *, operation_mode=False):
    if operation_mode:
        _operation_request_value(request)
    _write_new(request_path, request)
    # -I ignores source/Python environment injection; -B leaves sealed bytes
    # untouched. The selected runtime's site-packages supplies all dependencies.
    # The backend owns phase deadlines and recovery. An outer deadline can kill
    # that owner between valid phases while its installation child keeps running.
    command = [str(python), "-B", "-I", "-m", "amplifier_web.consumer_online_setup"]
    if operation_mode:
        # Old selected code must refuse this mode before interpreting observe
        # as removal or an explicit Start as another installation request.
        command.append("--operation-mode")
    elif request.get("action") in REMOVE_ACTIONS:
        # An older downloaded backend must reject removal before it can enter
        # its ordinary installation flow or reinterpret a saved operation.
        command.append("--remove-mode")
    if request.get("confirmPlan") is True:
        # The independently downloaded backend must understand original-plan
        # binding. Older backends reject this CLI option before any effects.
        command.append("--confirm-plan")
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


def _selection(args):
    """Select public inputs or explicit complete media, never a fallback."""
    archive = getattr(args, "host_archive", None)
    checksum = getattr(args, "host_archive_sha256", None)
    manifest = getattr(args, "host_manifest_sha256", None)
    if all(item is None for item in (archive, checksum, manifest)):
        return channels.resolve(args.channel or channels.DEFAULT)
    if (sys.platform not in {"linux", "win32"} or archive is None
            or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                   for value in (checksum, manifest))):
        raise ValueError("Complete setup needs its host archive and both exact checksums.")
    if args.channel is not None:
        raise ValueError("This package includes its selected software. Setup keeps your saved update channel.")
    archive = Path(archive)
    if (not archive.is_absolute() or archive.resolve(strict=True) != archive
            or any(ord(char) < 32 or ord(char) == 127 for char in str(archive))):
        raise ValueError("The complete host archive must be an absolute ordinary path.")
    return {"channel": channels.DEFAULT, "completeHost": {
        "archive": str(archive), "sha256": checksum, "manifestSha256": manifest,
        "target": channels.target()}}


def _prepare(selection, folder):
    if "completeHost" in selection:
        selected = selection["completeHost"]
        archive = Path(selected["archive"])
        try:
            result = stage_archive(archive, folder / "payload", expected_archive_sha256=selected["sha256"],
                                   expected_sha256=selected["manifestSha256"], target=selected["target"])
        except zipfile.BadZipFile as error:
            raise ValueError("The complete host archive is invalid. Obtain an intact setup package.") from error
        return archive, result
    inputs = channels.download(selection["recipe"], folder / "inputs")
    result = compose(inputs / "application.zip", inputs / "runtime.zip", inputs / "manifest.json",
                     folder / "payload", recipe=selection["recipe"])
    return inputs, result


def _frame(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if len(raw.encode("utf-8")) > 128 * 1024:
        raise ValueError("The setup response is too large.")
    print(raw, flush=True)


def _read_plan(value, version, channel):
    fields = {"action", "channel", "version", "installedVersion", "canConfirm", "requiresPrivateFolder", "message"}
    if (not isinstance(value, dict) or set(value) != fields
            or type(value.get("canConfirm")) is not bool
            or type(value.get("requiresPrivateFolder")) is not bool
            or value.get("requiresPrivateFolder") is True and (
                value.get("action") != "update" or value.get("canConfirm") is not True)
            or value.get("action") not in (None, "install", "update", "repair")
            or value["canConfirm"] != (value["action"] is not None)
            or value.get("channel") != channel
            or value.get("version") != version
            or value.get("installedVersion") is not None and (
                not isinstance(value["installedVersion"], str)
                or not re.fullmatch(r"\d+\.\d+\.\d+", value["installedVersion"]))
            or not isinstance(value.get("message"), str) or not 0 < len(value["message"].encode()) <= 4096):
        raise ValueError("This setup package did not return a confirmed installation plan.")
    return value


def _decision(token, *, requires_private=False):
    raw = sys.stdin.buffer.readline(4097)
    if not raw:
        return {"decision": "cancel"}
    if len(raw) > 4096 or not raw.endswith(b"\n"):
        raise ValueError("The setup choice is too large or incomplete.")
    value = channels.decode(raw)
    if not isinstance(value, dict):
        raise ValueError("Choose one of the actions offered by Setup.")
    expected = {"schemaVersion", "token", "decision"}
    if value.get("decision") == "choose-channel":
        expected.add("channel")
    if value.get("decision") == "confirm" and requires_private:
        expected.add("privateFolderConsent")
    if (set(value) != expected or type(value.get("schemaVersion")) is not int
            or value["schemaVersion"] != 1 or value.get("token") != token
            or value.get("decision") not in ("confirm", "cancel", "choose-channel")):
        raise ValueError("The setup choice no longer matches its current offer.")
    if "privateFolderConsent" in value and value["privateFolderConsent"] is not True:
        raise ValueError("Choose Make private and continue to approve this folder change.")
    if value["decision"] == "choose-channel":
        channels.channel(value["channel"])
    return value


def _remove_request_value(value, *, observe_only=False):
    """Closed transport only; the Setup owner validates the selected authority."""
    if (not isinstance(value, dict) or type(value.get("schemaVersion")) is not int
            or value["schemaVersion"] != 1 or not isinstance(value.get("action"), str)
            or value["action"] not in REMOVE_ACTIONS):
        raise ValueError("Choose an original Amplifier removal plan or observation.")
    action = value["action"]
    if observe_only and action not in {"observe", "remove-observe"}:
        raise ValueError("Reopen the original removal result without repeating removal.")
    fields = {"schemaVersion", "action"}
    if action == "observe":
        fields.add("operation")
        operation = value.get("operation")
        if (not isinstance(operation, dict) or set(operation) != {"id", "root"}
                or not isinstance(operation.get("id"), str)
                or not re.fullmatch("[a-f0-9]{32}", operation["id"])):
            raise ValueError("Choose the original saved removal operation.")
        root = operation["root"]
    else:
        fields.add("root")
        root = value.get("root")
    if not isinstance(root, str) or not Path(root).is_absolute() or any(ord(c) < 32 or ord(c) == 127 for c in root):
        raise ValueError("Choose the original absolute Amplifier installation folder.")
    if action in {"remove", "remove-observe"}:
        fields.add("plan")
        plan = value.get("plan")
        if (not isinstance(plan, dict) or set(plan) != {"schemaVersion", "identity"}
                or type(plan.get("schemaVersion")) is not int or plan["schemaVersion"] != 1
                or not isinstance(plan.get("identity"), str) or not re.fullmatch("[a-f0-9]{64}", plan["identity"])):
            raise ValueError("Choose the exact original removal plan.")
    if action == "remove":
        fields.add("deleteData")
        if type(value.get("deleteData")) is not bool:
            raise ValueError("Choose whether to keep the listed local chat data.")
        if "deleteDataConfirmation" in value:
            fields.add("deleteDataConfirmation")
            if value["deleteData"] is not True or value["deleteDataConfirmation"] != value["plan"]["identity"]:
                raise ValueError("Separately confirm the exact listed data deletion.")
        elif value["deleteData"]:
            raise ValueError("Separately confirm the exact listed data deletion.")
    if set(value) != fields:
        raise ValueError("Removal cannot be combined with installation, repair or another setup action.")
    return value


def _operation_request_value(value):
    """Only the original Setup handle can be observed or explicitly started."""
    if (not isinstance(value, dict) or set(value) != {"schemaVersion", "action", "operation"}
            or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or not isinstance(value.get("action"), str) or value["action"] not in {"observe", "start"}):
        raise ValueError("Choose observation or Start for the original saved setup operation.")
    operation = value["operation"]
    if (not isinstance(operation, dict) or set(operation) != {"id", "root"}
            or not isinstance(operation.get("id"), str)
            or not re.fullmatch("[a-f0-9]{32}", operation["id"])):
        raise ValueError("Choose the original saved setup operation.")
    root = operation["root"]
    if not isinstance(root, str) or not Path(root).is_absolute() or any(ord(c) < 32 or ord(c) == 127 for c in root):
        raise ValueError("Choose the original absolute Amplifier installation folder.")
    return value


def _remove_request_file(path):
    return _private_request_file(path)


def _operation_request_file(path):
    return _private_request_file(path, operation_mode=True)


@contextmanager
def _private_request_file(path, *, operation_mode=False):
    """Pin one bounded private request through runtime acquisition and dispatch."""
    purpose = "operation" if operation_mode else "removal"
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError(f"Use this computer's native Amplifier {purpose} entry.")
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f"Choose an absolute private {purpose} request file.")
    path = path.parent.resolve(strict=True) / path.name
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > 128 * 1024):
        raise ValueError(f"The {purpose} request must be one private file owned by this account.")
    def stamp(item):
        return (item.st_dev, item.st_ino, item.st_mode, item.st_uid, item.st_nlink,
                item.st_size, item.st_mtime_ns, item.st_ctime_ns)
    witness = stamp(info)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        def read():
            if stamp(os.fstat(stream.fileno())) != witness:
                raise ValueError(f"The {purpose} request changed. Keep the original result for inspection.")
            stream.seek(0)
            raw = stream.read(128 * 1024 + 1)
            if (len(raw) > 128 * 1024 or stamp(os.fstat(stream.fileno())) != witness
                    or stamp(path.lstat()) != witness or path.resolve(strict=True) != path):
                raise ValueError(f"The {purpose} request changed. Keep the original result for inspection.")
            return raw
        raw = read()
        value = channels.decode(raw)
        (_operation_request_value if operation_mode else _remove_request_value)(value)
        def check():
            if read() != raw:
                raise ValueError(f"The {purpose} request changed. Keep the original result for inspection.")
        yield value, check


def operation(args):
    """Observe or explicitly start through the same verified Setup owner."""
    if (os.name != "posix" or sys.platform not in {"linux", "darwin"}
            or os.getuid() == 0):
        raise ValueError("Use Amplifier setup as the account that owns this installation.")
    if (args.yes or args.repair or args.adopt_existing or args.make_shared_private
            or args.no_start or args.no_open or args.native_client or args.windows_desktop
            or args.windows_desktop_sha256 or args._expected_home is not None
            or args.destination is not None or args.confirm_pipe or not args.json):
        raise ValueError("Use the original operation request and JSON result without installation or removal options.")
    if args.result_file is None or os.path.lexists(args.result_file):
        raise ValueError("Choose a new setup result file; earlier results are kept.")
    with _operation_request_file(args.operation_request) as (request, check):
        return _operation(args, request, check)


def _operation(args, request, check):
    args._phase = "resolve"
    selection = _selection(args)
    args._phase = "prepare"
    temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="amplifier-setup-", dir=_io_path(temporary_root)) as temporary:
        folder = temporary_root / Path(temporary).name
        candidate = folder / "candidate-0"
        candidate.mkdir(mode=0o700)
        _, prepared = _prepare(selection, candidate)
        check()
        args._phase = request["action"]
        return _backend(prepared["python"], request, folder / "request.json", operation_mode=True)


def _remove_decision(token, planned):
    raw = sys.stdin.buffer.readline(4097)
    if not raw:
        return {"decision": "cancel"}
    if len(raw) > 4096 or not raw.endswith(b"\n"):
        raise ValueError("The removal choice is too large or incomplete.")
    value = channels.decode(raw)
    if not isinstance(value, dict):
        raise ValueError("Choose one of the offered removal actions.")
    fields = {"schemaVersion", "token", "decision"}
    if value.get("decision") == "confirm":
        fields.add("deleteData")
        if value.get("deleteData") is True:
            fields.add("deleteDataConfirmation")
    if (set(value) != fields or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or value.get("token") != token or value.get("decision") not in ("confirm", "cancel")):
        raise ValueError("The removal choice no longer matches its original offer.")
    if value["decision"] == "confirm":
        if (type(value["deleteData"]) is not bool or value["deleteData"] and (
                planned.get("canDeleteData") is not True
                or value.get("deleteDataConfirmation") != planned["plan"]["identity"])):
            raise ValueError("Separately confirm the exact listed data deletion.")
    return value


def remove(args):
    """One verified runtime handles the offer, choice and original observation."""
    if (os.name != "posix" or sys.platform not in {"linux", "darwin"}
            or os.getuid() == 0):
        raise ValueError("Use Amplifier removal as the account that owns this installation.")
    if (args.yes or args.repair or args.adopt_existing or args.make_shared_private
            or args.no_start or args.no_open or args.native_client or args.windows_desktop
            or args.windows_desktop_sha256 or args._expected_home is not None):
        raise ValueError("Removal cannot be combined with installation or repair options.")
    if args.result_file is None or os.path.lexists(args.result_file):
        raise ValueError("Choose a new removal result file; earlier results are kept.")
    if args.remove_request is not None:
        if args.destination is not None or args.confirm_pipe or not args.json:
            raise ValueError("Observe removal with its private request, JSON result and no installation options.")
        with _remove_request_file(args.remove_request) as (request, check):
            _remove_request_value(request, observe_only=True)
            return _remove(args, request, check)
    if not args.confirm_pipe or not args.destination:
        raise ValueError("Confirm removal through its private pipe and original installation folder.")
    request = _remove_request_value({"schemaVersion": 1, "action": "remove-plan", "root": args.destination})
    return _remove(args, request)


def _remove(args, request, check=lambda: None):
    args._phase = "resolve"
    selection = _selection(args)
    args._phase = "prepare"
    temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="amplifier-setup-", dir=_io_path(temporary_root)) as temporary:
        folder = temporary_root / Path(temporary).name
        candidate = folder / "candidate-0"
        candidate.mkdir(mode=0o700)
        _, prepared = _prepare(selection, candidate)
        check()
        _check_result_parent(args)
        args._phase = request["action"]
        result = _backend(prepared["python"], request, folder / "request.json")
        if request["action"] != "remove-plan" or result.get("ok") is False:
            return result
        plan = result.get("plan")
        _remove_request_value({"schemaVersion": 1, "action": "remove-observe", "root": request["root"], "plan": plan})
        if (result.get("schemaVersion") != 1 or result.get("status") != "planned"
                or result.get("root") != request["root"] or result.get("action") != "remove"
                or result.get("canRemove") is not True or type(result.get("canDeleteData")) is not bool
                or result.get("deleteData") is not False):
            raise ValueError("Setup did not return the original removal offer.")
        token = uuid.uuid4().hex
        _frame({**result, "event": "plan", "token": token})
        args._phase = "confirm"
        decision = _remove_decision(token, result)
        if decision["decision"] == "cancel":
            return {"schemaVersion": 1, "ok": True, "status": "cancelled", "operation": None,
                    "message": "Removal was cancelled. Nothing was changed."}
        _check_result_parent(args)
        chosen = {key: decision[key] for key in ("deleteData", "deleteDataConfirmation") if key in decision}
        request = {"schemaVersion": 1, "action": "remove", "root": request["root"], "plan": plan, **chosen}
        _remove_request_value(request)
        args._phase = "remove"
        return _backend(prepared["python"], request, folder / "remove.json")


def _pipe_mode(args):
    if not getattr(args, "confirm_pipe", False):
        return None
    # This bootstrap has no Windows private-directory ACL owner. The native
    # Windows installer uses its existing confirmed path, not this pipe mode.
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError("This confirmation mode is supported only by the Mac and Linux installers.")
    if args.yes or sys.stdin.isatty() or sys.stdout.isatty() or args.result_file is None:
        raise ValueError("Use a private confirmation pipe and a new result file for this setup mode.")
    path = args.result_file
    if not path.is_absolute() or os.path.lexists(path):
        raise ValueError("Choose a new absolute setup result file; earlier results are kept.")
    parent = path.parent
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("The setup result folder must be an existing private folder.")
    # macOS supplies /var and /tmp aliases. Resolve only their ancestry; the
    # private leaf must itself be an ordinary directory, never a link.
    parent = parent.resolve(strict=True)
    resolved = parent.stat()
    if (info.st_dev, info.st_ino) != (resolved.st_dev, resolved.st_ino):
        raise ValueError("The setup result folder changed before confirmation.")
    args.result_file = parent / path.name
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("The setup result folder must be private to this account.")
    if not all(stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode) for stream in (sys.stdin, sys.stdout)):
        raise ValueError("Use pipes for the setup confirmation and result frames.")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid) != (
                info.st_dev, info.st_ino, info.st_mode, info.st_uid):
            raise ValueError("The setup result folder changed before confirmation.")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_result_parent(args):
    if not getattr(args, "confirm_pipe", False):
        return None
    fd = getattr(args, "_pipe_result_directory", None)
    if fd is None:
        raise ValueError("Setup could not confirm its private result folder.")
    parent = args.result_file.parent
    info, opened = parent.lstat(), os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (info.st_dev, info.st_ino, info.st_mode, info.st_uid) != (
                opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid)
            or parent.resolve(strict=True) != parent):
        raise ValueError("The setup result folder changed during confirmation. Check Setup again.")
    return fd


def _install_request(args, destination, selection, inputs, prepared):
    if "completeHost" in selection:
        identity = {"version": prepared["version"], "revision": prepared["source"], "target": prepared["target"]}
        delivery = {key: selection["completeHost"][key] for key in ("sha256", "manifestSha256", "target")}
        delivery["url"] = (f"{RELEASE_URL}v{identity['version']}/"
                           f"amplifier-unified-{identity['version']}-{identity['target']}.zip")
    else:
        identity = {key: selection["recipe"][key] for key in ("version", "revision", "target")}
        delivery = channels.delivery(selection)
    request = {"schemaVersion": 1, "action": "plan", "confirmPlan": True,
               "destination": str(destination), "archive": str(inputs),
               "payload": prepared["directory"], "delivery": delivery, **identity,
               "channel": selection["channel"], "repair": args.repair,
               "adoptExisting": args.adopt_existing, "makeSharedPrivate": args.make_shared_private,
               "noOpen": args.no_open}
    if getattr(args, "native_client", False):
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
    return request


@contextmanager
def _repair_target(home):
    """Hold this CLI's existing data folder while the verified owner prepares."""
    if home is None:
        yield None
        return
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError("Use Amplifier Setup to repair this installation.")
    home = Path(home)
    info = home.lstat()
    if (not home.is_absolute() or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o022
            or home.resolve(strict=True) != home):
        raise ValueError("Repair needs this account's existing Amplifier data folder.")
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        witness = (info.st_dev, info.st_ino, info.st_mode, info.st_uid)
        opened = os.fstat(fd)
        if witness != (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid):
            raise ValueError("The Amplifier data folder changed. Check the installation before repairing it.")
        yield home, fd, witness
    finally:
        os.close(fd)


def _check_repair_target(target, found, original=None):
    if target is None:
        return
    home, fd, witness = target
    current, opened = home.lstat(), os.fstat(fd)
    if (any((info.st_dev, info.st_ino, info.st_mode, info.st_uid) != witness for info in (current, opened))
            or home.resolve(strict=True) != home):
        raise ValueError("The Amplifier data folder changed. Check the installation before repairing it.")
    if (found.get("kind") not in {"script", "consumer"} or found.get("home") != str(home)
            or not isinstance(found.get("root"), str) or not Path(found["root"]).is_absolute()
            or not isinstance(found.get("selection"), dict)):
        raise ValueError("Setup did not find this Amplifier installation. Its files were kept.")
    if original is not None and any(found.get(key) != original.get(key)
                                   for key in ("kind", "root", "home", "selection", "operation")):
        raise ValueError("The installation changed while preparing Repair. Check its current setup before continuing.")


def _pinned(args, selection):
    """A reviewed remote plan names the exact release recipe it may install."""
    expected = getattr(args, "recipe_sha256", None)
    if expected is not None and selection.get("artifact", {}).get("sha256") != expected:
        raise ValueError("The release channel no longer offers the reviewed version. Make a new plan.")
    return selection


def _occupied(args, found):
    """``--fresh-only``: refuse any installation, finished or not, that this run did not start."""
    if not getattr(args, "fresh_only", False) or (found.get("kind") == "fresh" and not found.get("operation")):
        return None
    return {"schemaVersion": 1, "ok": False, "status": "failed", "failurePhase": args._phase,
            "message": "Amplifier is already on that computer. It was not touched.",
            "rollback": {"status": "not-needed"}}


def _rollback_fresh(python, destination, operation, folder):
    """The guarded fresh-install rollback, run by the verified package, never the installed files.

    Only an operation this attempt created is removed. The destination is never
    searched for one: what is saved there may be another installation's.
    """
    def setup(name, request):
        _write_new(folder / name, {"schemaVersion": 1, **request})
        completed = subprocess.run([str(python), "-B", "-I", "-m", "amplifier_web.consumer_setup",
                                    "--request", str(folder / name)], capture_output=True, text=True, timeout=300)
        return channels.decode(completed.stdout.splitlines()[-1].encode())

    try:
        if not os.path.lexists(destination):
            return {"status": "not-needed", "message": "Nothing was installed."}
        if not operation:
            return {"status": "kept", "message": "Removal was not run: Setup did not return an operation "
                                                 "that this attempt created. The files were kept."}
        result = setup("rollback.json", {"action": "rollback", "operation": operation})
        return {"status": "rolled-back" if result.get("status") == "rolled-back" else "kept",
                "message": str(result.get("message", ""))[:500]}
    except (OSError, ValueError, IndexError, AttributeError, subprocess.SubprocessError):
        return {"status": "unknown", "message": "Removal did not confirm its result. Check that computer."}


def install(args):
    args._phase = "validate"
    with _repair_target(getattr(args, "_expected_home", None)) as target:
        return _install(args, target)


def _install(args, target):
    args._phase = "validate"
    if hasattr(os, "getuid") and os.getuid() == 0:
        raise ValueError("Run Amplifier setup as the account that will use it, not as administrator.")
    pipe = getattr(args, "confirm_pipe", False)
    _check_result_parent(args)
    if getattr(args, "native_client", False) and sys.platform != "linux":
        raise ValueError("This native setup mode is for the Ubuntu app.")
    if target is not None and (not args.repair or not args.adopt_existing):
        raise ValueError("An existing data folder must be repaired as the same installation.")
    destination = Path(args.destination) if args.destination else default_destination()
    if not destination.is_absolute():
        raise ValueError("Choose an absolute installation folder.")
    args._phase = "resolve"
    selection = _pinned(args, _selection(args))
    # A verified package supplies discovery even if the old app is damaged.
    # Keep its preparation in this process; a native confirmation is not a
    # second installer invocation or another download of identical bytes.
    args._phase = "prepare"
    temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
    # The archive may contain paths above Windows' ordinary path limit. Give
    # tempfile the same I/O form as staging so cleanup can remove those files;
    # requests and payload identities still use the ordinary path below.
    with tempfile.TemporaryDirectory(prefix="amplifier-setup-", dir=_io_path(temporary_root)) as temporary:
        folder = temporary_root / Path(temporary).name
        prepared_recipes = {}
        def prepare(selected):
            key = json.dumps(selected.get("completeHost", selected.get("recipe")), sort_keys=True, separators=(",", ":"))
            if key not in prepared_recipes:
                chosen_folder = folder / ("candidate-" + str(len(prepared_recipes)))
                chosen_folder.mkdir(mode=0o700)
                prepared_recipes[key] = _prepare(selected, chosen_folder)
            return prepared_recipes[key]
        inputs, prepared = prepare(selection)
        args._phase = "discover"
        found = _backend(prepared["python"], {"schemaVersion": 1, "action": "discover",
                         "destination": str(destination)}, folder / "discover.json")
        if found.get("ok") is False or found.get("status") == "unknown":
            return {**found, "failurePhase": "discover"}
        if refusal := _occupied(args, found):
            return refusal
        _check_repair_target(target, found)
        chosen = channels.channel(args.channel or found.get("channel") or channels.DEFAULT)
        if "completeHost" in selection:
            selection = {**selection, "channel": chosen}
        explicit_channel = args.channel is not None
        request_number = 0
        while True:
            if chosen != selection["channel"]:
                args._phase = "resolve"
                selection = _pinned(args, channels.resolve(chosen))
                args._phase = "prepare"
                inputs, prepared = prepare(selection)
            request = _install_request(args, destination, selection, inputs, prepared)
            args._phase = "plan"
            planned = _backend(prepared["python"], request, folder / f"plan-{request_number}.json")
            request_number += 1
            if planned.get("ok") is False:
                return {**planned, "failurePhase": "plan"}
            # The install request is bound to this plan, so a later change is refused by Setup.
            if refusal := _occupied(args, planned):
                return refusal
            _check_repair_target(target, planned, found)
            if not explicit_channel and planned.get("channel", channels.DEFAULT) != chosen:
                raise ValueError("The saved update channel changed. Check Setup again to use its current choice.")
            plan = _read_plan(planned.get("plan"), request["version"], chosen)
            token = uuid.uuid4().hex
            if pipe:
                _frame({"schemaVersion": 1, "event": "plan", "token": token, **plan})
            if not plan["canConfirm"]:
                return {key: item for key, item in planned.items() if key not in {"plan", "confirmation"}}
            args._phase = "confirm"
            yes = args.yes
            private_consent = False
            if pipe:
                decision = _decision(token, requires_private=plan["requiresPrivateFolder"])
                if decision["decision"] == "cancel":
                    return {"schemaVersion": 1, "ok": True, "status": "cancelled", "operation": None,
                            "message": "Setup was cancelled. Nothing was changed."}
                if decision["decision"] == "choose-channel":
                    if "completeHost" in selection:
                        raise ValueError("This package keeps your saved update channel. Choose a channel later in Settings.")
                    chosen = decision["channel"]
                    explicit_channel = True
                    continue
                private_consent = decision.get("privateFolderConsent") is True
                yes = True
            elif not yes and not args.json and sys.stdin.isatty():
                question = (f"Make this Amplifier folder private to your account and update Amplifier {plan['version']}, keeping your chats and settings? [Y/n] "
                            if plan["requiresPrivateFolder"] else
                            f"{plan['action'].capitalize()} Amplifier {plan['version']} and keep your chats and settings? [Y/n] ")
                answer = input(question)
                yes = answer.strip().lower() in {"", "y", "yes"}
                private_consent = yes and plan["requiresPrivateFolder"]
            if not yes:
                return {"schemaVersion": 1, "ok": True, "status": "confirmation-required",
                        "message": plan["message"], "plan": plan, "operation": planned.get("operation")}
            if plan["requiresPrivateFolder"] and not (private_consent or args.make_shared_private):
                return {"schemaVersion": 1, "ok": True, "status": "confirmation-required",
                        "message": "Confirm making this Amplifier folder private. Run Setup interactively or include --make-shared-private.",
                        "plan": plan, "operation": planned.get("operation")}
            _check_result_parent(args)
            _check_repair_target(target, planned, found)
            request.update(action="install", yes=True, selection=planned.get("selection"),
                           confirmation=planned["confirmation"])
            if private_consent:
                request["privateFolderConsent"] = True
            args._phase = "install"
            result = _backend(prepared["python"], request, folder / "install.json")
            if result.get("ok") is False or result.get("status") not in {"ready", "installed"}:
                result = {**result, "failurePhase": "install"}
            if (getattr(args, "rollback_failed_install", False) and found.get("kind") == "fresh"
                    and result.get("status") not in {"ready", "installed"}):
                # An operation already saved when this plan was made belongs to an earlier attempt.
                owned = result.get("operation") if result.get("operation") != planned.get("operation") else None
                result["rollback"] = _rollback_fresh(prepared["python"], destination, owned, folder)
            if "completeHost" in selection:
                return {**result, "channel": chosen, "completeHost": {
                    **{key: request[key] for key in ("version", "revision", "target")},
                    **{key: selection["completeHost"][key] for key in ("sha256", "manifestSha256")}}}
            recipe = selection["recipe"]
            return {**result, "channel": chosen, "release": {
                **{key: recipe[key] for key in ("version", "revision", "target", "sequence")},
                "recipe": selection["artifact"]}}


def main(argv=None, *, expected_home=None):
    parser = argparse.ArgumentParser(description="Install or repair Amplifier. Your chats and settings are kept.")
    parser.add_argument("--channel", choices=channels.CHANNELS)
    parser.add_argument("--recipe-sha256", help="Install only the release recipe with this checksum")
    parser.add_argument("--fresh-only", action="store_true",
                        help="Install only where Amplifier is not already present")
    parser.add_argument("--rollback-failed-install", action="store_true",
                        help="If a new Linux installation does not finish, remove it when that is proven safe")
    parser.add_argument("--host-archive", type=Path, help="Use this complete host ZIP without downloading software")
    parser.add_argument("--host-archive-sha256", help="Selected complete host ZIP checksum")
    parser.add_argument("--host-manifest-sha256", help="Selected complete host manifest checksum")
    parser.add_argument("--destination")
    parser.add_argument("--existing-home", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--adopt-existing", action="store_true")
    parser.add_argument("--make-shared-private", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Confirm installation with existing chats preserved.")
    parser.add_argument("--confirm-pipe", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--no-start", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--native-client", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--windows-desktop", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--windows-desktop-sha256", help=argparse.SUPPRESS)
    removal = parser.add_mutually_exclusive_group()
    removal.add_argument("--remove", action="store_true", help=argparse.SUPPRESS)
    removal.add_argument("--remove-request", type=Path, help=argparse.SUPPRESS)
    removal.add_argument("--operation-request", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if expected_home is not None and args.existing_home is not None:
        parser.error("Choose one existing installation to repair.")
    args._expected_home = expected_home if expected_home is not None else args.existing_home
    args._pipe_result_directory = None
    try:
        return _complete(args)
    finally:
        if args._pipe_result_directory is not None:
            os.close(args._pipe_result_directory)


def _complete(args):
    args._phase = "validate"
    unexpected_error = False
    try:
        if args.result_file and not args.result_file.is_absolute():
            raise ValueError("The setup result file must be an absolute path.")
        args._pipe_result_directory = _pipe_mode(args)
        if args.operation_request is not None:
            result = operation(args)
        else:
            result = remove(args) if args.remove or args.remove_request is not None else install(args)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        result = {"schemaVersion": 1, "ok": False, "status": "failed",
                  "failurePhase": args._phase, **diagnostics.exception_facts(error),
                  "message": (str(error) if isinstance(error, ValueError) else
                              "Setup could not finish. Check the connection and any saved installation result before trying again.")}
    except Exception as error:
        unexpected_error = True
        result = {"schemaVersion": 1, "ok": False, "status": "failed",
                  "failurePhase": args._phase, **diagnostics.exception_facts(error),
                  "message": "Setup encountered an unexpected error. For help, share the Setup log or diagnostic line."}
    completed = {"removed"} if args.remove or args.remove_request is not None else {"ready", "installed"}
    exit_code = 1 if result.get("ok") is False else (0 if result.get("status") in completed else 2)
    failure = result
    emitted_failure_line = False
    if args.result_file:
        try:
            _write_new(args.result_file, result, directory=_check_result_parent(args))
            _check_result_parent(args)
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
                emitted_failure_line = True
    if unexpected_error and exit_code and not emitted_failure_line:
        line = _failure_line(failure)
        if line:
            print(line, file=sys.stderr)
    message = result.get("message", result.get("status", ""))
    if "resultFileError" in result:
        message = "Setup could not save its result. Check the installation before trying again."
    if args.confirm_pipe:
        _frame({"schemaVersion": 1, "event": "result", "result": result})
    else:
        print(json.dumps(result, sort_keys=True) if args.json else message)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
