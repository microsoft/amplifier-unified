"""Installed backend for the small online bootstrap; lifecycle stays canonical."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import json
import hashlib
import os
from pathlib import Path
import sys
import subprocess

from . import release_channels
from .consumer_bundles import _object
from .update_diagnostics import exception_facts


def linux_native_installed(target, *, contents=False):
    """Read the package manager's root-owned native inventory, not a viewer claim."""
    import stat
    from . import consumer_composition as composition
    path = Path(composition.LINUX_NATIVE_IDENTITY)

    def read(candidate, *, size, mode=None, expected=None):
        if candidate.resolve() != candidate:
            raise ValueError("The native package contains a redirected path")
        for parent in candidate.parents:
            info = parent.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("The native package is not owned by the system")
        with candidate.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_nlink != 1
                    or before.st_mode & 0o022 or before.st_size > size
                    or mode is not None and stat.S_IMODE(before.st_mode) != mode):
                raise ValueError("The native package file is invalid")
            raw = stream.read(size + 1) if expected is None else hashlib.file_digest(stream, "sha256").hexdigest()
            if expected is not None and (before.st_size != size or raw != expected):
                raise ValueError("The installed native package differs from its inventory")
            after = candidate.stat()
            if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise ValueError("The native package changed while being read")
            return raw

    raw = read(path, size=composition.bundles.MAX_MANIFEST_BYTES, mode=0o644)
    identity = composition.linux_native_identity(raw)
    if contents:
        _native_package_state(target)
        for row in identity["files"]:
            read(Path(row["path"]), size=row["size"], mode=row["mode"], expected=row["sha256"])
    return {key: identity[key] for key in ("source", "version", "entrypoint")} | {
        "target": target, "manifestSha256": hashlib.sha256(raw).hexdigest()}


def _native_package_state(target):
    """A complete file inventory cannot stand in for dpkg's configured state."""
    from .consumer_composition import LINUX_NATIVE_IDENTITY
    try:
        owner = subprocess.run(["/usr/bin/dpkg-query", "--search", LINUX_NATIVE_IDENTITY],
                               check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        package = owner.removesuffix(": " + LINUX_NATIVE_IDENTITY)
        if package not in {"amplifier-setup", "amplifier-desktop"} or owner != package + ": " + LINUX_NATIVE_IDENTITY:
            raise ValueError("The native app has no installed package owner")
        status = subprocess.run(["/usr/bin/dpkg-query", "--show", "--showformat=${db:Status-Status}\t${Architecture}", package],
                                check=True, capture_output=True, text=True, timeout=10).stdout
    except subprocess.SubprocessError:
        raise ValueError("The native package state could not be confirmed") from None
    architecture = {"linux-aarch64": "arm64", "linux-x86_64": "amd64"}[target]
    if status != "installed\t" + ("all" if package == "amplifier-desktop" else architecture):
        raise ValueError("The native package needs ordinary package-manager repair")


@contextmanager
def _native_install_lock(root):
    """The ordinary install lock, retained by the package command if we exit."""
    import fcntl
    descriptor = os.open(Path(root) / ".consumer-install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield descriptor
    finally:
        # Close, do not explicitly unlock: the waiting command may still own its
        # inherited descriptor after an interrupted finisher.
        os.close(descriptor)


def _native_locked_run(command, descriptor):
    # pkexec closes inherited descriptors. This fixed shell waits and retains
    # ours, including while an OS consent question waits after our process exits.
    process = subprocess.Popen(["/bin/sh", "-c", '"$@"; result=$?; exit "$result"',
                                "amplifier-native-update", *command], pass_fds=(descriptor,),
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return process.wait()  # No timeout and no kill of an admitted package change.


def bind_linux_native(home):
    """Only explicit native Setup associates this host with the shared app."""
    from filelock import FileLock
    from . import consumer_installation as installation
    value = installation.record(home)
    root = Path(value["root"])
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
        current = installation.record(home)
        if current != value:
            raise ValueError("The installation changed before native setup completed")
        selected = linux_native_installed(value["target"], contents=True)
        installation._write(root / installation.RECORD, {**value, "nativeDesktop": selected})


def _selected_native(recipe, shell=None):
    """Return (native_dict, is_shell_selection) without conflating host/shell sequences."""
    if shell is not None:
        from .consumer_composition import validate_shell_entry
        return validate_shell_entry(shell, target=recipe["target"]), True
    return recipe["native"], False


def native_application(recipe, *, home, shell=None):
    from . import consumer_installation as installation
    value = installation.record(home)
    if "nativeDesktop" not in value:
        return None  # A shared system package does not turn a headless host into an app.
    installed = linux_native_installed(recipe["target"])
    saved = value["nativeDesktop"]
    if not isinstance(saved, dict):
        raise ValueError("The native installation association is invalid")
    native, is_shell = _selected_native(recipe, shell)
    if is_shell:
        floor = saved.get("shellSelection") or {}
        if native["sequence"] < floor.get("shellSequence", 0):
            comparison = "ahead"
        else:
            if native["sequence"] == floor.get("shellSequence") and native != floor.get("shell"):
                raise ValueError("The native shell release sequence changed")
            comparison = release_channels.compare_shell(native, installed=installed)
    else:
        floor = saved.get("releaseSelection") or {}
        if recipe["sequence"] < floor.get("sequence", 0):
            comparison = "ahead"
        else:
            if recipe["sequence"] == floor.get("sequence") and recipe["native"] != floor.get("native"):
                raise ValueError("The native release sequence changed")
            comparison = release_channels.compare_native(recipe, installed=installed)
    return {"id": "native-application", "name": "Amplifier desktop app",
            "latest": native["version"], "current": installed["version"],
            **{key: installed[key] for key in ("source", "target", "manifestSha256")},
            "status": "current" if comparison == "ahead" else comparison,
            "releaseBehind": comparison == "ahead", "updateAvailable": comparison == "update",
            "detail": "A desktop app update is available. The service can keep running."
                if comparison == "update" else "The desktop app is up to date for this channel."}


def _native_folder(home, operation):
    import re
    from . import consumer_installation as installation
    if sys.platform != "linux" or not isinstance(operation, str) or not re.fullmatch("[a-f0-9]{32}", operation):
        raise ValueError("Use the original Linux desktop update")
    value = installation.record(home)
    if "nativeDesktop" not in value:
        raise ValueError("This installation has no native application")
    folder = installation._root(Path(home) / "temp" / ("native-" + operation))
    installation._directory_identity(Path(home))
    for path in (folder.parent, folder):
        if path.exists():
            installation._directory_identity(path)
    return value, folder


def _native_result(operation, status, **extra):
    messages = {"native-ready": "The desktop update is ready. Amplifier can reopen its windows.",
                "installed": "The desktop update is installed. The service was kept running.",
                "failed": "The desktop update could not be prepared. The installed app was kept.",
                "unknown": "The package manager has not confirmed the desktop update. Open the Amplifier installer to check it; the original request was kept.",
                "cancelled": "The desktop update was cancelled. The installed app was kept.",
                "rejected": "The desktop update request was not confirmed. The installed app was kept.",
                "current": "The installed desktop app is verified. Updates can continue."}
    return {"schemaVersion": 1, "ok": status in {"native-ready", "installed", "current"}, "nativeOnly": True,
            "status": status, "readyToExit": status == "native-ready", "operation": {"id": operation},
            "message": messages[status], **extra}


def _native_saved(home, operation):
    from . import consumer_installation as installation, consumer_composition as composition
    value, folder = _native_folder(home, operation)
    request = installation._read(folder / "request.json")
    required = {"schemaVersion", "operation", "home", "delivery", "channel", "previous", "host"}
    if (not required <= set(request) <= required | {"shellSelection"}
            or request["schemaVersion"] != 1 or request["operation"] != operation
            or request["home"] != str(Path(home))):
        raise ValueError("The saved desktop update differs from its original request")
    recipe = composition.validate_recipe(request["delivery"]["recipe"], target=value["target"])
    if request["delivery"] != release_channels.delivery({"recipe": recipe}):
        raise ValueError("The saved desktop update has a different delivery")
    if "shellSelection" in request:
        composition.validate_shell_entry(request["shellSelection"], target=value["target"])
    release_channels.channel(request["channel"])
    raw = (folder / "request.json").read_bytes()
    if json.loads(raw, object_pairs_hook=_object) != request:
        raise ValueError("The original native update changed while being read")
    digest = hashlib.sha256(raw).hexdigest()
    return value, folder, request, digest


def _native_host(home, recipe=None):
    from . import consumer_installation as installation, consumer_updates, application_generations
    value = installation.record(home)
    runtime = consumer_updates.running_runtime(home)
    if (runtime is None or recipe is not None and any(runtime.manifest[key] != recipe[selected] for key, selected in
            (("version", "version"), ("source", "revision"), ("target", "target")))):
        raise ValueError("The selected service must finish before its desktop update")
    from .deployment_service import registration
    service_path, service = registration(home)
    pointer = application_generations.binding_bytes(home)
    return {"installation": value["installation"], "servicePath": str(service_path),
            "serviceSha256": hashlib.sha256(service).hexdigest(),
            "pointerSha256": hashlib.sha256(pointer).hexdigest() if pointer is not None else None}


def _native_package(path, recipe, *, shell=None):
    """Verify the package's native inventory without running package code."""
    import subprocess
    import tarfile
    from . import consumer_composition as composition
    before = Path(path).stat()
    native, is_shell = _selected_native(recipe, shell)
    if is_shell:
        composition.verify_shell_artifact(path, native["installer"])
    else:
        composition.verify_artifact(path, native["installer"])
    metadata = subprocess.run(["/usr/bin/dpkg-deb", "--field", str(path), "Package", "Architecture"],
                              check=True, capture_output=True, text=True, timeout=30).stdout
    architecture = {"linux-aarch64": "arm64", "linux-x86_64": "amd64"}[recipe["target"]]
    lines = metadata.splitlines()
    if native.get("packageKind") == "ubuntu-thin-installer":
        valid_meta = (
            len(lines) == 2
            and lines[0] in {"Package: amplifier-setup", "Package: amplifier"}
            and lines[1] in {"Architecture: all", "Architecture: " + architecture}
        )
    else:
        valid_meta = lines == ["Package: amplifier-setup", "Architecture: " + architecture]
    if not valid_meta:
        raise ValueError("The selected native package targets another installation")
    found, raw = {}, None
    process = subprocess.Popen(["/usr/bin/dpkg-deb", "--fsys-tarfile", str(path)],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for item in archive:
                name = "/" + item.name.removeprefix("./").rstrip("/")
                if name == composition.LINUX_NATIVE_IDENTITY:
                    if (raw is not None or not item.isfile() or item.size > composition.bundles.MAX_MANIFEST_BYTES
                            or item.uid != 0 or item.gid != 0 or item.mode != 0o644):
                        raise ValueError("The native inventory is invalid")
                    raw = archive.extractfile(item).read()
                elif item.isfile() and (name.startswith(("/usr/lib/amplifier-desktop/", "/usr/share/doc/amplifier-desktop/", "/usr/share/icons/hicolor/"))
                        or name in {"/usr/bin/amplifier-desktop", "/etc/apparmor.d/amplifier-desktop",
                                    "/usr/share/applications/io.github.bkrabach.Amplifier.desktop",
                                    "/usr/share/polkit-1/actions/com.microsoft.amplifier.certificate-setup.policy"}):
                    if name in found or item.uid != 0 or item.gid != 0:
                        raise ValueError("The native package entry is invalid")
                    found[name] = {"path": name, "size": item.size, "mode": item.mode,
                                   "sha256": hashlib.file_digest(archive.extractfile(item), "sha256").hexdigest()}
        if process.wait() != 0 or raw is None:
            raise ValueError("The native package inventory was not read")
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.kill()
            process.wait()
    identity = composition.linux_native_identity(raw)
    # Setup's branding icon may share the native owner's exact icon path.
    if any(found.get(row["path"]) != row for row in identity["files"]):
        raise ValueError("The native package differs from its declared inventory")
    if (any(identity[key] != native[key] for key in ("version", "source"))
            or hashlib.sha256(raw).hexdigest() != native["manifestSha256"]):
        raise ValueError("The native package differs from the selected release")
    after = Path(path).stat()
    if any(getattr(before, key) != getattr(after, key) for key in
           ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")):
        raise ValueError("The native package changed during verification")


class NativePreparationCancelled(asyncio.CancelledError):
    """The package download settled without an admitted package-manager effect."""


async def prepare_native_update(home, delivery, channel, operation, *, shell=None):
    import threading
    from filelock import FileLock
    from . import consumer_installation as installation, consumer_composition as composition
    from .consumer_setup_operations import _settled_thread
    value, folder = _native_folder(home, operation)
    recipe = composition.validate_recipe(delivery["recipe"], target=value["target"])
    if delivery != release_channels.delivery({"recipe": recipe}):
        raise ValueError("The desktop update requires its exact selected release")
    native, is_shell = _selected_native(recipe, shell)
    with FileLock(Path(value["root"]) / ".consumer-install.lock", timeout=0, mode=0o600):
        if folder.exists():
            return await observe_native_update(home, operation)
        if native_application(recipe, home=home, shell=native if is_shell else None).get("status") != "update":
            raise ValueError("No native update is available")
        previous = linux_native_installed(value["target"], contents=True)
        host = _native_host(home, recipe)
        folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        installation._directory_identity(folder.parent)
        folder.mkdir(mode=0o700)
        request = {"schemaVersion": 1, "operation": operation, "home": str(Path(home)),
                   "delivery": delivery, "channel": release_channels.channel(channel),
                   "previous": previous, "host": host,
                   **({"shellSelection": native} if is_shell else {})}
        installation._write(folder / "request.json", request)
        try:
            cancelled = threading.Event()
            fetcher = release_channels.fetch_shell if is_shell else release_channels.fetch
            await _settled_thread(fetcher, native["installer"], folder / "installer.deb",
                                  cancelled=cancelled, on_cancel=cancelled.set)
            await _settled_thread(_native_package, folder / "installer.deb", recipe,
                                  shell=native if is_shell else None)
            if _native_host(home, recipe) != host or linux_native_installed(value["target"]) != previous:
                raise ValueError("The installed selection changed during preparation")
            installation._write(folder / "result.json", {"status": "native-ready"})
        except asyncio.CancelledError:
            installation._write(folder / "result.json", {"status": "cancelled"})
            raise NativePreparationCancelled from None
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
            installation._write(folder / "result.json", {"status": "failed"})
        digest = hashlib.sha256((folder / "request.json").read_bytes()).hexdigest()
        result = installation._read(folder / "result.json")
        return _native_result(operation, result["status"], requestSha256=digest)


def read_native_update_completion(home, operation):
    from . import consumer_installation as installation
    _value, folder, request, digest = _native_saved(home, operation)
    try:
        result = installation._read(folder / "result.json")
    except FileNotFoundError:
        return None
    if result.get("status") not in {"installed", "failed", "cancelled", "rejected"}:
        return None
    return {"channel": request["channel"], "requestSha256": digest,
            "receiptSha256": hashlib.sha256((folder / "result.json").read_bytes()).hexdigest()}


def verify_native_update_completion(home, operation, *, current_check=False):
    from . import consumer_installation as installation
    value, folder, request, digest = _native_saved(home, operation)
    try:
        result = installation._read(folder / "result.json")
    except FileNotFoundError:
        result = {}  # Interrupted preparation is retained, never replayed.
    status = result.get("status", "unknown")
    if status == "installed":
        current = linux_native_installed(value["target"], contents=True)
        native = request.get("shellSelection") or request["delivery"]["recipe"]["native"]
        if (any(current[key] != native[key] for key in ("source", "version", "manifestSha256"))
                or result.get("desktop") != current
                or any(value["nativeDesktop"].get(key) != item for key, item in current.items())):
            raise ValueError("The installed app differs from the completed update")
    elif current_check and status not in {"native-ready", "failed", "cancelled", "rejected"}:
        # An old unknown result is not a permanent dependency. An explicit Check
        # may verify the current installation once the original package actor has
        # released the same install lock. Keep its historical outcome unchanged.
        return _native_current(home, operation, digest)
    return _native_result(operation, status if status in {"installed", "failed", "cancelled", "rejected"} else "unknown",
                          requestSha256=digest)


def _native_current(home, operation, digest=None):
    value, _folder = _native_folder(home, operation)
    with _native_install_lock(value["root"]):
        linux_native_installed(value["target"], contents=True)
        _native_host(home)
        return _native_result(operation, "current", **({"requestSha256": digest} if digest else {}))


async def observe_native_update(home, operation):
    from . import consumer_installation as installation, consumer_composition as composition
    try:
        value, folder, request, digest = _native_saved(home, operation)
        try:
            result = installation._read(folder / "result.json")
        except FileNotFoundError:
            result = {}
        if result.get("status") != "native-ready":
            return await asyncio.to_thread(verify_native_update_completion, home, operation, current_check=True)
        recipe = request["delivery"]["recipe"]
        shell = request.get("shellSelection")
        native, is_shell = _selected_native(recipe, shell)
        verifier = composition.verify_shell_artifact if is_shell else composition.verify_artifact
        await asyncio.to_thread(verifier, folder / "installer.deb", native["installer"])
        if linux_native_installed(value["target"]) != request["previous"] or _native_host(home, recipe) != request["host"]:
            raise ValueError("The installed selection changed before native completion")
        return _native_result(operation, "native-ready", requestSha256=digest)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        # Preparation may have stopped before a request/result was saved, or a
        # later repair may have superseded it. Its old files are not a dependency
        # when the current installation and absence of an actor can be verified.
        try:
            return await asyncio.to_thread(_native_current, home, operation)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
            return _native_result(operation, "unknown")


def _native_parent(pid, created):
    """Wait on the actual native Python identity, without optional pidfd support."""
    import re
    if (type(pid) is not int or pid <= 0 or not isinstance(created, str)
            or not re.fullmatch("[1-9][0-9]{0,19}", created)):
        raise ValueError("The native parent identity is invalid")
    proc = Path("/proc") / str(pid)
    def identity():
        value = proc.joinpath("stat").read_text().rsplit(")", 1)
        if len(value) != 2 or len(value[1].split()) < 20:
            raise ValueError("The native parent identity could not be read")
        return value[1].split()
    if (proc.stat().st_uid != os.getuid() or identity()[19] != created
            or proc.joinpath("cmdline").read_bytes().split(b"\0")[1:3] != [b"-I", b"/usr/bin/amplifier-desktop"]
            or not os.path.samefile(proc / "exe", "/usr/bin/python3") or identity()[19] != created):
        raise ValueError("The native parent is not the installed app")
    def wait():
        import time
        while True:
            try:
                current = identity()
            except FileNotFoundError:
                return
            if current[19] != created or current[0] in {"Z", "X"}:
                return
            time.sleep(.05)
    return wait


def apply_native_update_after_exit(home, operation, parent_pid, parent_created, input_stream, output_stream):
    """Save/exit once, use the ordinary OS package manager, then reopen the app."""
    import subprocess
    from . import consumer_installation as installation
    committed = False

    def emit(value):
        output_stream.write((json.dumps(value, separators=(",", ":")) + "\n").encode())
        output_stream.flush()

    def terminal(status):
        value = _native_result(operation, status)
        frame = {key: value[key] for key in ("schemaVersion", "ok", "status", "message")}
        try:
            emit({**frame, "operation": operation})
        except (OSError, ValueError):
            pass
        return frame

    try:
        value, folder, request, digest = _native_saved(home, operation)
        with _native_install_lock(value["root"]) as descriptor:
            if installation._read(folder / "result.json").get("status") != "native-ready":
                return terminal("unknown")
            shell = request.get("shellSelection")
            _native_package(folder / "installer.deb", request["delivery"]["recipe"], shell=shell)
            if _native_host(home, request["delivery"]["recipe"]) != request["host"]:
                return terminal("unknown")
            if linux_native_installed(value["target"], contents=True) != request["previous"]:
                return terminal("rejected")
            wait_for_parent = _native_parent(parent_pid, parent_created)
            emit({"schemaVersion": 1, "status": "ready", "operation": operation, "requestSha256": digest})
            line = input_stream.readline(1025)
            if not line:
                return terminal("cancelled")
            if (not isinstance(line, bytes) or len(line) > 1024 or not line.endswith(b"\n")
                    or json.loads(line, object_pairs_hook=_object) != {"schemaVersion": 1, "action": "commit",
                        "operation": operation, "requestSha256": digest}):
                return terminal("rejected")
            committed = True
            wait_for_parent()  # Exit of this exact process, not an age threshold.
            if _native_saved(home, operation)[3] != digest:
                return terminal("unknown")
            recipe = request["delivery"]["recipe"]
            native, is_shell = _selected_native(recipe, shell)
            from .consumer_composition import verify_artifact, verify_shell_artifact
            (verify_shell_artifact if is_shell else verify_artifact)(folder / "installer.deb", native["installer"])
            if _native_host(home, recipe) != request["host"]:
                return terminal("unknown")
            installation._write(folder / "result.json", {"status": "installing"})
            installed = _native_locked_run(["/usr/bin/pkexec", "/usr/bin/dpkg", "--force-confdef", "--force-confold",
                "--install", str(folder / "installer.deb")], descriptor)
            current = linux_native_installed(value["target"], contents=True)
            if installed in {126, 127} and current == request["previous"]:
                status = "cancelled"
            elif installed == 0 and all(current[key] == native[key]
                    for key in ("source", "version", "manifestSha256")):
                latest = installation.record(home)
                if _native_host(home, recipe) != request["host"]:
                    return terminal("unknown")
                if is_shell:
                    prev_floor = (latest.get("nativeDesktop") or {}).get("releaseSelection")
                    selection = {**current,
                                 **({"releaseSelection": prev_floor} if prev_floor is not None else {}),
                                 "shellSelection": {"shellSequence": native["sequence"], "shell": native}}
                else:
                    selection = {**current, "releaseSelection": {"sequence": recipe["sequence"], "native": recipe["native"]}}
                installation._write(Path(value["root"]) / installation.RECORD, {**latest, "nativeDesktop": selection})
                status = "installed"
            else:
                return terminal("unknown")
            installation._write(folder / "result.json", {"status": status, "desktop": current})
            subprocess.Popen(["/usr/bin/amplifier-desktop"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return terminal(status)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        return terminal("unknown" if committed else "rejected")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def confirmation(value, found, authority):
    """One stable original offer, never a capability or a second saved intent."""
    inputs = {key: value.get(key) for key in (
        "destination", "delivery", "revision", "version", "target", "channel", "startup",
        "repair", "adoptExisting", "makeSharedPrivate", "nativeClient", "windowsDesktop", "noOpen")}
    return {"schemaVersion": 1, "identity": _digest({"input": inputs, "authority": authority,
            "root": found.get("root"), "kind": found.get("kind"), "selection": found.get("selection")})}


def require_confirmation(value, found, authority):
    if (value.get("selection") != found.get("selection")
            or value.get("confirmation") != confirmation(value, found, authority)):
        raise ValueError("The installation or setup choice changed. Check it again before continuing.")


def private_folder_consent(value, found):
    """A separate explicit decision, never a rewrite of the original offer."""
    if "privateFolderConsent" in value:
        if (value["privateFolderConsent"] is not True or value.get("confirmPlan") is not True
                or value.get("action") != "install" or found.get("kind") != "script"
                or not found.get("sharedFolderPrivacy")):
            raise ValueError("The private-folder choice no longer matches Setup's offer.")
        return True
    return value.get("makeSharedPrivate") is True


def selection_order(delivery, version, current):
    """One ordering rule for the offered plan and the locked install recheck."""
    from .app_updates import version_tuple
    if not current:
        return None
    if delivery.get("kind") == "composed":
        previous = (current.get("delivery") or current.get("consumerBundle") or {}).get("recipe")
        return release_channels.compare(delivery["recipe"], version=current.get("version"), installed_recipe=previous)
    desired, before = version_tuple(version), version_tuple(current.get("version"))
    if desired is None or before is None:
        raise ValueError("The installation version could not be confirmed.")
    return "ahead" if desired < before else "current" if desired == before else "update"


def plan_result(value, found, authority, current, *, pending_matches=True):
    """Project an owner-verified decision; no native UI interprets versions."""
    action, installed = None, current.get("version") if current else None
    allowed = (found.get("ok") is not False and found.get("kind") in {"fresh", "script", "legacy", "consumer"}
               and found.get("status") not in {"unknown", "failed", "blocked"})
    if found.get("operation") and found.get("status") not in {"ready", "installed", "rolled-back", "repair-available"}:
        allowed = allowed and found.get("canActivate") is True and pending_matches
    elif found.get("status") == "waiting":
        allowed = False
    if value.get("adoptExisting") and found.get("kind") == "fresh":
        raise ValueError("No existing Amplifier installation was found.")
    order = selection_order(value["delivery"], value["version"], current)
    if order == "ahead":
        raise ValueError("This installation is newer than the selected channel. Its files were kept.")
    if allowed:
        action = ("install" if found["kind"] == "fresh" else
                  "update" if found["kind"] in {"script", "legacy"} else
                  "repair" if order in {None, "current"} or found.get("status") == "repair-available" else "update")
    privacy = bool(allowed and found.get("kind") == "script" and found.get("sharedFolderPrivacy"))
    message = ("Check the earlier setup selection before choosing another release." if not pending_matches else
               "Make this Amplifier folder private to your account and continue. Your chats and settings will be kept." if privacy else
               f"{action.capitalize()} Amplifier and keep your chats and settings." if allowed else
               found.get("message") or "Check the saved setup operation before continuing.")
    return {**found, "plan": {"action": action, "channel": release_channels.channel(value["channel"]),
            "version": value["version"], "installedVersion": installed, "canConfirm": bool(allowed),
            "requiresPrivateFolder": privacy, "message": message},
            "confirmation": confirmation(value, found, authority)}


def _posix_current(found, value):
    from . import consumer_setup_discovery as discovery, consumer_installation as installation
    if found.get("kind") == "consumer":
        return installation.repair_selection(found["root"], delivery=value["delivery"],
            version=value["version"], target=value["target"])[2]
    if found.get("kind") == "script":
        from . import application_generations as generations, consumer_setup_operations as operations
        locations = operations.resolve_selection(found["selection"], value["destination"],
                                                 allow_private_folder=bool(found.get("sharedFolderPrivacy")))
        return generations.active(locations["home"]) or {"version": discovery.legacy_version(locations["bootstrap"])}
    return None


def _same_prepared(saved, value):
    from . import consumer_setup_operations as operations
    if saved.get("phase") not in {"prepared", "waiting"}:
        return False
    identity = operations.installation._read(Path(saved['root']) / operations.installation.RECORD)
    selected = (saved.get('repair') or {}).get('replacement', identity)
    return (selected.get('delivery') == value.get('delivery') and saved.get('releaseChannel') == value.get('channel')
            and saved.get('version') == value.get('version') and saved.get('revision') == value.get('revision'))


async def _remove(value):
    from .consumer_online import _remove_request_value
    _remove_request_value(value)
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError("Use this computer's native Amplifier removal entry.")
    from . import consumer_setup_operations as operations
    if value["action"] == "observe":
        _, saved = operations._handle(value["operation"])
        if saved.get("operationType") != "remove":
            raise ValueError("Choose the original saved removal operation.")
    return await operations.request(value)


async def _operation(value):
    from .consumer_online import _operation_request_value
    _operation_request_value(value)
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError("Use this computer's native Amplifier setup entry.")
    from . import consumer_setup_operations as operations
    _, saved = operations._handle(value["operation"])
    if "operationType" in saved:
        raise ValueError("Choose the original saved installation operation, not a removal operation.")
    return await operations.request(value)


async def run(value, *, remove_mode=False, operation_mode=False):
    if remove_mode and operation_mode:
        raise ValueError("Choose one setup request mode.")
    if operation_mode:
        return await _operation(value)
    if remove_mode:
        return await _remove(value)
    if not isinstance(value, dict) or value.get("schemaVersion") != 1 or value.get("action") not in {"discover", "plan", "install"}:
        raise ValueError("The setup request is invalid.")
    if 'nativeOnly' in value and (value['nativeOnly'] is not True or os.name != 'nt'
                                  or value['action'] != 'install'):
        raise ValueError('Native app maintenance requires its Windows installation request.')
    if "confirmPlan" in value and type(value["confirmPlan"]) is not bool:
        raise ValueError("The setup confirmation mode must be true or false.")
    if "makeSharedPrivate" in value and type(value["makeSharedPrivate"]) is not bool:
        raise ValueError("The folder privacy choice must be true or false.")
    if "privateFolderConsent" in value and (
            value["privateFolderConsent"] is not True or value.get("action") != "install"
            or value.get("confirmPlan") is not True):
        raise ValueError("The private-folder choice must explicitly confirm Setup's offer.")
    if value["action"] == "plan" and value.get("confirmPlan") is not True:
        raise ValueError("Setup needs its original confirmed plan.")
    if "nativeClient" in value and (type(value["nativeClient"]) is not bool or sys.platform != "linux"):
        raise ValueError("The native setup request is invalid.")
    if os.name == "nt":
        from .consumer_online_windows import run as windows
        return await windows(value)
    from . import consumer_setup_operations as operations
    from .release_channel_settings import read_saved
    found = await operations.discover(value["destination"])
    if found.get("removed") is True:
        found["channel"] = operations.online_confirmation(found)["channel"]
    elif found.get("home"):
        found["channel"] = read_saved(Path(found["home"])) or release_channels.DEFAULT
    else:
        found["channel"] = release_channels.DEFAULT
    if found.get('operation') and found.get('status') not in {'ready', 'installed', 'rolled-back'}:
        _, saved = operations._handle(found['operation'])
        if saved.get('releaseChannel'):
            found['channel'] = release_channels.channel(saved['releaseChannel'])
    if value["action"] == "discover":
        return found
    chosen = release_channels.channel(value["channel"])
    bound = value.get("confirmPlan") is True
    authority = operations.online_confirmation(found) if bound else None
    if value["action"] == "plan":
        saved = operations._handle(found["operation"])[1] if found.get("operation") else None
        pending = saved is not None and not operations._finished(saved)
        # Prepared input already carries its qualified selection; do not read
        # a half-installed payload as a completed consumer installation.
        current = None if pending else _posix_current(found, value)
        return plan_result(value, found, authority, current,
                           pending_matches=not pending or _same_prepared(saved, value))
    if bound:
        require_confirmation(value, found, authority)
    private_consent = private_folder_consent(value, found)
    if found.get("operation") and found.get("status") not in {"ready", "installed", "rolled-back"}:
        if (found.get('canActivate') is True and value.get('yes') is True
                and found.get('version') == value.get('version') and found.get('revision') == value.get('revision')):
            # Continue the exact saved, known pre-effect operation. Never
            # replace its selection with the newly resolved recipe on a retry.
            _, saved = operations._handle(found['operation'])
            identity = operations.installation._read(Path(found['root']) / operations.installation.RECORD)
            selected = (saved.get('repair') or {}).get('replacement', identity)
            if selected.get('delivery') == value.get('delivery') and saved.get('releaseChannel') == chosen:
                result = await operations.activate(found['operation'],
                    expected=authority if bound else None)
                from .consumer_browser_setup import finish
                return await asyncio.to_thread(finish, result, no_open=value.get('noOpen', False),
                                               native_client=value.get('nativeClient', False))
        # Reopening Setup observes a saved uncertain effect; it is not new intent
        # to repeat activation or stop/start the installed service.
        return found
    if found.get("kind") not in {"fresh", "script", "consumer"}:
        return {**found, "ok": False, "status": "needs-attention"}
    if value.get("adoptExisting") and found["kind"] == "fresh":
        raise ValueError("No existing Amplifier installation was found.")
    if not value.get("yes"):
        return {**found, "status": "confirmation-required", "message":
                "Install Amplifier and keep any existing chats and settings?"}
    if found.get("sharedFolderPrivacy") and not private_consent:
        return {**found, "status": "confirmation-required", "message":
                "Make this Amplifier folder private to your account and continue?"}
    request = {"schemaVersion": 1, "action": "prepare", "destination": value["destination"],
               "archive": value["archive"], "delivery": value["delivery"],
               "revision": value["revision"], "version": value["version"], "target": value["target"],
               "selection": value["selection"] if bound else found["selection"], "releaseChannel": chosen}
    if bound:
        request["onlineConfirmation"] = authority
    if private_consent and found.get("sharedFolderPrivacy"):
        request["makeSharedPrivate"] = True
    if "startup" in value:
        request["startup"] = value["startup"]
    prepared = await operations.prepare(request)
    if prepared.get("status") != "prepared" or prepared.get("canActivate") is not True:
        return prepared
    result = await operations.activate(prepared["operation"])
    from .consumer_browser_setup import finish
    return await asyncio.to_thread(finish, result, no_open=value.get("noOpen", False),
                                   native_client=value.get("nativeClient", False))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--native-client", action="store_true")
    parser.add_argument("--confirm-plan", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--remove-mode", action="store_true")
    modes.add_argument("--operation-mode", action="store_true")
    args = parser.parse_args(argv)
    phase = "validate"
    try:
        if args.operation_mode:
            from .consumer_online import _operation_request_file
            if args.native_client or args.confirm_plan:
                raise ValueError("Operation requests cannot be combined with installation or repair modes.")
            with _operation_request_file(args.request) as (value, check):
                check()
                phase = value["action"]
                result = asyncio.run(run(value, operation_mode=True))
        elif args.remove_mode:
            from .consumer_online import _remove_request_file
            if args.native_client or args.confirm_plan:
                raise ValueError("Removal cannot be combined with installation or repair modes.")
            with _remove_request_file(args.request) as (value, check):
                check()
                phase = value["action"]
                result = asyncio.run(run(value, remove_mode=True))
        else:
            raw = args.request.read_bytes()
            if len(raw) > 128 * 1024:
                raise ValueError("The setup request is too large.")
            value = json.loads(raw, object_pairs_hook=_object)
            if not isinstance(value, dict) or args.native_client != value.get("nativeClient", False):
                raise ValueError("The native setup mode does not match its request.")
            if args.confirm_plan != value.get("confirmPlan", False):
                raise ValueError("The setup confirmation mode does not match its request.")
            if value.get("schemaVersion") == 1 and value.get("action") in ("discover", "plan", "install"):
                phase = value["action"]
            result = asyncio.run(run(value))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        message = (
            "Setup did not finish in time. Check the saved operation before trying again."
            if isinstance(error, subprocess.TimeoutExpired) else
            "Setup could not finish its helper step. Check the saved operation before trying again."
            if isinstance(error, subprocess.SubprocessError) else
            str(error)
        )
        result = {"schemaVersion": 1, "ok": False, "status": "failed", "message": message,
                  "failurePhase": phase, **exception_facts(error)}
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("ok") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
