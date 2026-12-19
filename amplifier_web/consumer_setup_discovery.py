"""Read this account's POSIX service before choosing a consumer setup path.

Discovery never runs an installed launcher or accepts old roots from its caller.
The selection is an opaque witness; resolve reads the same authorities again.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys

from . import application_generations as generations
from . import consumer_installation as installation, deployment_service as services

_LIMIT = 1024 * 1024
_ENVIRONMENT = {"PATH", "AMPLIFIER_SESSION_STATE_HOME", "AMPLIFIER_GITHUB_ACCESS"}


def _path(value):
    if not isinstance(value, (str, Path)) or not Path(value).is_absolute():
        raise ValueError("Setup needs an absolute installation folder.")
    return installation._root(value)


def _directory(value):
    path = _path(value)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("The existing installation folders must belong to this account.")
    if info.st_mode & 0o022:
        raise ValueError(f"The folder {path} allows other accounts to make changes. Setup kept its permissions and files.")
    return path


def _read(path):
    path = _path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > _LIMIT):
        raise ValueError("An installation identity is not an ordinary file owned by this account.")
    raw = path.read_bytes()
    after = path.stat()
    fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
    if any(getattr(after, key) != getattr(info, key) for key in fields) or len(raw) != info.st_size:
        raise ValueError("The installation changed while it was being read. Check again.")
    return raw


def _identity(info):
    return {name: getattr(info, name) for name in (
        "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
        "st_size", "st_mtime_ns", "st_ctime_ns")}


def _software_directory(value):
    """An old software location is identity data, not a writable data root."""
    path = _path(value)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("The existing software folder must belong to this account.")
    return path, _identity(info)


def legacy_bootstrap_identity(prefix):
    """Read the retained package identity without running or repairing it.

    uv software can have group-writable modes and shared package-file links.
    Its canonical package digest binds the old application selection; neither
    this directory nor its Python becomes an execution source for Setup.
    """
    prefix, before = _software_directory(prefix)
    files = {}

    def read_metadata(path):
        # The canonical owner may omit an absent direct URL. A dangling link
        # must not be mistaken for that ordinary absence by its exists check.
        if path.name == "METADATA" and path.with_name("direct_url.json").is_symlink():
            raise ValueError("The existing package metadata must have an ordinary path.")
        raw, files[path] = _read_software(path, single_link=False)
        return raw

    identity = generations.bootstrap_identity(prefix, read_file=read_metadata)
    if (_software_directory(prefix)[1] != before
            or any(_identity(_path(path).lstat()) != info for path, info in files.items())):
        raise ValueError("The existing software folder changed while it was being read.")
    return identity


def legacy_version(prefix):
    """Read the recognized old app's version without executing its program."""
    from email.parser import BytesParser
    prefix = _path(prefix)
    entries = list(prefix.glob('lib/python*/site-packages/amplifier_unified-*.dist-info/METADATA'))
    if len(entries) != 1:
        raise ValueError('The existing application version could not be identified.')
    raw, _ = _read_software(entries[0], single_link=False)
    metadata = BytesParser().parsebytes(raw)
    version = metadata.get('Version', '')
    if metadata.get('Name') != 'amplifier-unified' or not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('The existing application version could not be identified.')
    return version


def _read_software(path, *, single_link):
    """Read identity data only; metadata may use uv's shared package links."""
    path = _path(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink < 1 or (single_link and info.st_nlink != 1)
                or info.st_uid != os.getuid()
                or info.st_size > _LIMIT or info.st_mode & 0o7000):
            raise ValueError("The existing software identity is not an ordinary file owned by this account.")
        before = _identity(info)
        if _identity(path.lstat()) != before:
            raise ValueError("The existing launcher changed while it was being read.")
        raw = stream.read(_LIMIT + 1)
        if (len(raw) != info.st_size or _identity(os.fstat(stream.fileno())) != before
                or _identity(path.lstat()) != before):
            raise ValueError("The existing launcher changed while it was being read.")
    return raw, before


def _read_entrypoint(path):
    """Read bounded generated-source data; the caller must recognize its AST.

    Unlike service/selection records, these bytes are never executed by Setup.
    Keep their ownership, link and stable-read checks without changing uv's
    software permissions or applying this exception to the private reader.
    """
    return _read_software(path, single_link=True)


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _manager(path):
    """Missing registration and an unreachable manager are different results."""
    if sys.platform == "linux":
        executable = shutil.which("systemctl")
        if not executable:
            raise ValueError("The background service manager is unavailable.")
        from .reset import user_service_environment
        result = subprocess.run([executable, "--user", "show", services.UNIT_NAME,
                                 "--property=LoadState,FragmentPath,DropInPaths,ActiveState"],
                                capture_output=True, text=True, timeout=10,
                                env=user_service_environment())
        if result.returncode:
            raise ValueError("The background service manager could not be reached.")
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if values.get("LoadState") == "not-found":
            return "absent"
        if (values.get("LoadState") != "loaded" or values.get("FragmentPath") != str(path)
                or values.get("DropInPaths")):
            raise ValueError("An existing service has a different or customized registration.")
        state = {"active": "running", "activating": "starting", "inactive": "stopped",
                 "failed": "failed", "deactivating": "stopping"}.get(values.get("ActiveState"))
        if state is None:
            raise ValueError("The background service state could not be determined.")
        return state
    result = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{services.LAUNCHD_LABEL}"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode:
        if f'Could not find service "{services.LAUNCHD_LABEL}"' in result.stderr:
            return "absent"
        raise ValueError("The background service manager could not be reached. Sign in to your desktop account.")
    match = re.search(r"^\s*path = (.+)$", result.stdout, re.MULTILINE)
    if not match or match.group(1) != str(path):
        raise ValueError("An existing service has a different registration.")
    return "running" if re.search(r"^\s*state = running$", result.stdout, re.MULTILINE) else "stopped"


def _assignment(value):
    """Decode only the quoted literal assignment emitted by our service writer."""
    match = re.fullmatch(r'"([A-Z_]+)=(.*)"', value)
    if not match:
        raise ValueError("The service environment is customized.")
    text, decoded, index = match[2], [], 0
    while index < len(text):
        char = text[index]
        if char in ('\\', '%'):
            index += 1
            if index == len(text) or (char == '%' and text[index] != '%') or (
                    char == '\\' and text[index] not in ('\\', '"')):
                raise ValueError("The service environment contains an unsupported expansion.")
            char = text[index]
        elif char == '"':
            raise ValueError("The service environment is ambiguous.")
        decoded.append(char)
        index += 1
    return match[1], ''.join(decoded)


def _definition(raw):
    if sys.platform == "darwin":
        value = plistlib.loads(raw)
        required = {"Label", "AmplifierUnifiedMarker", "ProgramArguments", "WorkingDirectory",
                    "EnvironmentVariables", "RunAtLoad", "KeepAlive", "StandardOutPath", "StandardErrorPath"}
        optional = {"AssociatedBundleIdentifiers", "ThrottleInterval"}
        associated = value.get("AssociatedBundleIdentifiers")
        throttle = value.get("ThrottleInterval")
        if (not required.issubset(value) or (set(value) - required - optional)
                or (associated is not None and associated != [services.MACOS_APP_BUNDLE_ID])
                or (throttle is not None and (type(throttle) is not int or throttle != services.LAUNCHD_THROTTLE_INTERVAL))
                or value.get("Label") != services.LAUNCHD_LABEL
                or value.get("AmplifierUnifiedMarker") != services.LAUNCHD_MARKER
                or value.get("RunAtLoad") is not True or value.get("KeepAlive") is not True):
            raise ValueError("The existing launch agent is customized.")
        command = services.unwrap_macos_service_helper(value["ProgramArguments"])
        environment = value["EnvironmentVariables"]
        if not isinstance(environment, dict) or environment.get("AMPLIFIER_UNIFIED_LAUNCHD_LABEL") != services.LAUNCHD_LABEL:
            raise ValueError("The existing launch agent environment is ambiguous.")
        environment = {k: v for k, v in environment.items() if k != "AMPLIFIER_UNIFIED_LAUNCHD_LABEL"}
    else:
        text = raw.decode("utf-8")
        if not services._generated_unit_matches(text, None):
            raise ValueError("The existing service does not contain the generated Amplifier command.")
        section, values, environment, command = "", {}, {}, None
        allowed = {"Unit": {"Description", "After"},
                   "Service": {"Type", "ExecStart", "Restart", "RestartSec", "KillMode", "Environment"},
                   "Install": {"WantedBy"}}
        seen = set()
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
                if section not in allowed or section in seen:
                    raise ValueError("The existing service has ambiguous sections.")
                seen.add(section)
                continue
            key, separator, value = line.partition("=")
            if not separator or key not in allowed.get(section, set()):
                raise ValueError("The existing service contains customized launch settings.")
            if key == "Environment":
                name, item = _assignment(value)
                if name in environment:
                    raise ValueError("The service environment contains duplicate settings.")
                environment[name] = item
            elif (section, key) in values:
                raise ValueError("The service contains duplicate settings.")
            else:
                values[section, key] = value
            if key == "ExecStart":
                command = shlex.split(value)
        if values.get(("Service", "Type")) != "simple":
            raise ValueError("The existing service has a different launch type.")
    if (not isinstance(command, list) or not all(isinstance(x, str) for x in command)
            or not isinstance(environment, dict) or not all(isinstance(v, str) for v in environment.values())
            or set(environment) - _ENVIRONMENT or "AMPLIFIER_SESSION_STATE_HOME" not in environment
            or environment.get("AMPLIFIER_GITHUB_ACCESS", "anonymous") != "anonymous"):
        raise ValueError("The existing service does not preserve an unambiguous data location.")
    if command and Path(command[0]).name in {"amplifier", "amplifier-unified"}:
        offset = 1
    elif (len(command) >= 3 and re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(command[0]).name)
          and command[1:3] == ["-m", "amplifier_web"]):
        offset = 3
    else:
        raise ValueError("The existing service uses a different launcher.")
    tail = command[offset:]
    if len(tail) != 6 or tail[:2] != ["--no-open", "--data-dir"] or tail[3] != "--workspace" or tail[5] != "serve":
        raise ValueError("The existing service command is customized.")
    home, workspace = _directory(tail[2]), _directory(tail[4])
    if sys.platform == "darwin" and (value.get("WorkingDirectory") != str(workspace)
            or value.get("StandardOutPath") != str(home / "logs/launchd.out.log")
            or value.get("StandardErrorPath") != str(home / "logs/launchd.err.log")):
        raise ValueError("The existing launch agent has different working folders.")
    from .consumer_ownership import inspect as ownership_directory
    ownership, _ = ownership_directory(environment["AMPLIFIER_SESSION_STATE_HOME"])
    return command, {"home": home, "shared": _path(Path.home() / ".amplifier"),
                     "ownership": ownership, "workspace": workspace}


_ENTRYPOINTS = ('''import sys
from amplifier_web.cli import main
if __name__ == "__main__":
    if sys.argv[0].endswith("-script.pyw"):
        sys.argv[0] = sys.argv[0][:-11]
    elif sys.argv[0].endswith(".exe"):
        sys.argv[0] = sys.argv[0][:-4]
    sys.exit(main())
''', '''import re
import sys
from amplifier_web.cli import main
if __name__ == "__main__":
    sys.argv[0] = re.sub(r"(-script\\.pyw|\\.exe)?$", "", sys.argv[0])
    sys.exit(main())
''')


def _bootstrap(command):
    executable = Path(command[0])
    if not executable.is_absolute():
        raise ValueError("The existing launcher has no absolute location.")
    if executable.name in {"amplifier", "amplifier-unified"}:
        launcher = executable.resolve(strict=True)
        raw, launcher_file = _read_entrypoint(launcher)
        lines = raw.decode("utf-8").splitlines()
        if not lines or not lines[0].startswith("#!/"):
            raise ValueError("The existing launcher is not a generated Python entry point.")
        interpreter, body = lines[0][2:], '\n'.join(lines[1:])
        if lines[0] == "#!/bin/sh":
            if len(lines) < 4 or lines[2] != "' '''":
                raise ValueError("The existing launcher is customized.")
            match = re.fullmatch(r"'''exec' (.+) \"\$0\" \"\$@\"", lines[1])
            parts = shlex.split(match[1]) if match else []
            if len(parts) != 1:
                raise ValueError("The existing launcher is customized.")
            interpreter, body = parts[0], '\n'.join(lines[3:])
        if ast.dump(ast.parse(body)) not in {ast.dump(ast.parse(source)) for source in _ENTRYPOINTS}:
            raise ValueError("The existing launcher is customized.")
        python = Path(interpreter)
        if (python.parent != launcher.parent or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", python.name)
                or not python.is_file()):
            raise ValueError("The existing launcher's Python could not be identified.")
        prefix, prefix_identity = _software_directory(launcher.parent.parent)
        _, bin_identity = _software_directory(launcher.parent)
        launcher_digest = _hash(raw)
    else:
        if executable.parent.name != "bin" or not executable.is_file():
            raise ValueError("The existing Python installation could not be identified.")
        prefix, prefix_identity = _software_directory(executable.parent.parent)
        _, bin_identity = _software_directory(executable.parent)
        launcher_digest, launcher_file = None, None
    identity = legacy_bootstrap_identity(prefix)
    if (_software_directory(prefix)[1] != prefix_identity
            or _software_directory(prefix / "bin")[1] != bin_identity):
        raise ValueError("The existing software folders changed while they were being read.")
    return prefix, {"identity": identity, "launcherSha256": launcher_digest,
                    "launcherResolved": str(executable.resolve(strict=True)), "launcherFile": launcher_file,
                    "softwareDirectories": {"prefix": prefix_identity, "bin": bin_identity}}


def _discover(destination, *, reserved=False):
    if sys.platform not in {"linux", "darwin"} or os.name == "nt":
        raise ValueError("Use the native installer for this operating system.")
    destination = _path(destination)
    parent = destination
    while not parent.exists():
        parent = parent.parent
    parent = _directory(parent)
    # Only the current prepare call supplies this in-memory reservation. Keep
    # ordinary fresh discovery strict even when reserved=True is used by the
    # existing script-adoption reader.
    fresh = reserved if isinstance(reserved, dict) else None
    if fresh is not None:
        original_parent = _directory(fresh["parent"][0])
        parent_info = original_parent.stat()
        root_info = _directory(destination).stat()
        if ([str(original_parent), parent_info.st_dev, parent_info.st_ino] != fresh["parent"]
                or [root_info.st_dev, root_info.st_ino] != fresh["root"]):
            raise ValueError("The installation folder changed while setup was preparing. Check it again.")
        lock = destination / ".consumer-setup-operation.lock"
        with os.scandir(destination) as entries:
            first, extra = next(entries, None), next(entries, None)
        if (first is None or first.name != lock.name or extra is not None
                or _read(lock) != b"" or _identity(lock.lstat()) != fresh["lock"]):
            raise ValueError("The installation folder changed while setup was preparing. Its files were kept.")
    path = services.launchd_path() if sys.platform == "darwin" else services.unit_path()
    state = _manager(path)
    exists = os.path.lexists(path)
    common = {"destination": str(destination), "platform": sys.platform, "uid": os.getuid()}
    if not exists:
        if state != "absent":
            raise ValueError("Another service registration already uses Amplifier's name.")
        if fresh is None and os.path.lexists(destination / "consumer-setup-operation.json"):
            from .consumer_uninstall import rediscover
            return rediscover(destination)
        if fresh is None and destination.exists() and any(destination.iterdir()):
            raise ValueError("This installation folder already contains files. Keep them and choose its existing setup or recovery.")
        info = parent.stat()
        identity = {**common, "kind": "fresh",
                    "parent": fresh["parent"] if fresh is not None else [str(parent), info.st_dev, info.st_ino]}
        return {"kind": "fresh", "status": "available", "message": "Ready to install Amplifier.",
                "root": str(destination), "service": {"state": "not configured"}}, identity, None
    if fresh is not None:
        raise ValueError("An Amplifier service appeared while setup was preparing. Check the installation again.")
    raw = _read(path)
    settings_identity = None
    if sys.platform == "linux" and os.path.lexists(path.with_name(path.name + ".d")):
        settings = _directory(path.with_name(path.name + ".d"))
        settings_identity = _identity(settings.lstat())
        if any(settings.iterdir()):
            raise ValueError("The existing service has additional settings. Keep them for their owner.")
        if _identity(_directory(settings).lstat()) != settings_identity:
            raise ValueError("The service settings folder changed during discovery. Check again.")
    command, paths = _definition(raw)
    if services.registration(paths["home"]) != (path, raw):
        raise ValueError("The service registration changed during discovery.")
    binding = paths["home"] / installation.BINDING
    records = {}
    if os.path.lexists(binding):
        # External Setup must be able to replace corrupt program bytes without
        # importing them. The private binding/launcher still proves this owner;
        # only ordinary launch/readiness requires the old bootstrap metadata.
        value = installation.record(paths["home"], repair=True)
        root = _directory(value["root"])
        if not value["target"].startswith("darwin-" if sys.platform == "darwin" else "linux-"):
            raise ValueError("The existing installation belongs to a different operating system.")
        from .consumer_ownership import inspect as ownership_directory
        paths = {key: ownership_directory(item)[0] if key == "ownership" else _directory(item)
                 for key, item in installation.paths(root, value).items()}
        if not services.registration_targets(raw, home=paths["home"], launcher=value["launcher"],
                workspace=paths["workspace"], ownership=paths["ownership"]):
            raise ValueError("The existing service differs from its completed installation.")
        bootstrap = _directory(value["bootstrap"])
        owner = {"identity": value["installation"]}
        records = {"binding": _hash(_read(binding)), "record": _hash(_read(root / installation.RECORD))}
        kind, message = "consumer", "Amplifier is already installed. Keep using this installation."
    else:
        root = destination
        if not reserved and root.exists() and any(root.iterdir()):
            raise ValueError("The new application folder already contains files. The existing installation was kept.")
        shared_info = paths["shared"].stat()
        needs_privacy = (sys.platform == "linux" and stat.S_ISDIR(shared_info.st_mode)
                         and shared_info.st_uid == os.getuid() and bool(shared_info.st_mode & 0o022))
        if needs_privacy:
            from . import consumer_setup_permissions as permissions
            shared_info = permissions.inspect(paths["shared"])
        else:
            paths["shared"] = _directory(paths["shared"])
        bootstrap, owner = _bootstrap(command)
        kind, message = "script", "Your existing Amplifier installation was found. Its chats and settings will be kept."
    pointer = paths["home"] / "updates/application-active.json"
    pointer_digest = None
    if os.path.lexists(pointer):
        pointer_digest = _hash(installation._pointer_bytes(paths["home"]) if kind == "consumer" else _read(pointer))
        if kind != "consumer":
            selected = generations.active(paths["home"])
            if selected is None or selected.get("bootstrap") != owner["identity"]:
                raise ValueError("The selected app belongs to a different launcher.")
    from .consumer_ownership import inspect as ownership_directory
    _, ownership = ownership_directory(paths["ownership"])
    identity = {**common, "kind": kind, "root": str(root), "paths": {k: str(v) for k, v in paths.items()},
                "ownershipDirectory": ownership,
                "servicePath": str(path), "serviceSha256": _hash(raw), "bootstrap": owner,
                "pointerSha256": pointer_digest, "records": records}
    if settings_identity is not None:
        identity["serviceSettingsDirectory"] = settings_identity
    privacy = {}
    if kind == "script" and sys.platform == "linux":
        from . import consumer_setup_permissions as permissions
        identity["sharedDirectory"] = (shared_info if needs_privacy else permissions.identity(paths["shared"].stat()))
        identity["serviceState"] = state
        if needs_privacy:
            privacy = {"sharedFolderPrivacy": {"path": str(paths["shared"]), "mode": oct(shared_info["st_mode"] & 0o777),
                "message": "Make this Amplifier folder private and continue. Its files and ownership will stay unchanged."}}
    resolved = {**paths, "bootstrap": bootstrap}
    return {"kind": kind, "status": "installed" if kind == "consumer" else "available", "message": message, "root": str(root),
            "home": str(paths["home"]), "launcher": command[0],
            "service": {"path": str(path), "state": "stopped" if state == "absent" else state}, **privacy}, identity, resolved


def _selection(identity):
    return {"schemaVersion": 1, "identity": _hash(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode())}


def discover(destination):
    """Describe fresh/script/consumer/blocked without starting or changing anything."""
    try:
        result, identity, _ = _discover(destination)
        return {"schemaVersion": 1, "ok": True, **result, "selection": _selection(identity), "operation": None}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, SyntaxError, subprocess.SubprocessError) as error:
        return {"schemaVersion": 1, "ok": True, "kind": "blocked", "status": "blocked",
                "root": str(destination), "message": str(error), "selection": None, "operation": None}


def resolve(selection, destination, *, allow_private_folder=False, with_ownership=False):
    """Revalidate the opaque selection and recover only canonical existing paths."""
    result, identity, paths = _discover(destination)
    if selection != _selection(identity):
        raise ValueError("The installation changed after it was selected. Check again before continuing.")
    if result.get("sharedFolderPrivacy") and not allow_private_folder:
        raise ValueError("Confirm making the Amplifier folder private before continuing.")
    resolved = paths if paths is not None else {"root": Path(result["root"])}
    return (resolved, identity.get("ownershipDirectory")) if with_ownership else resolved


def make_shared_private(selection, destination):
    """Called only within the saved setup operation, never from discovery."""
    from . import consumer_setup_permissions as permissions
    found, original, paths = _discover(destination, reserved=True)
    if selection != _selection(original) or not found.get("sharedFolderPrivacy"):
        raise ValueError("The selected installation changed before its folder permissions could be updated.")

    def revalidate():
        current, identity, _ = _discover(destination, reserved=True)
        if identity != original or current["service"] != found["service"]:
            raise ValueError("The existing installation changed. Its permissions were kept.")

    changed = permissions.make_private(paths["shared"], original["sharedDirectory"], revalidate)
    current, identity, _ = _discover(destination, reserved=True)
    if (identity != {**original, "sharedDirectory": changed} or current.get("sharedFolderPrivacy")
            or current["service"] != found["service"]):
        raise ValueError("The existing installation changed during permission recovery. Check saved progress.")
    return {"path": str(paths["shared"]), "before": original["sharedDirectory"], "after": changed}
