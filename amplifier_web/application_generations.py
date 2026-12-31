"""Qualified app environments are launch targets, not reinstall inputs.

The uv-managed launcher remains the bootstrap and manual-upgrade authority.
Once it ships this mechanism, app activation changes a private pointer instead
of reinstalling the already-tested packages into the serving environment.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import contextmanager
import json
import os
import re
import stat
import sys
from pathlib import Path

CONSUMER_PREPARATION_SECONDS = 480


def directory(home, revision, generation):
    if not re.fullmatch("[a-f0-9]{40}", revision) or not re.fullmatch(
        "[a-f0-9]{32}", generation
    ):
        raise ValueError("Invalid app generation identity")
    home = Path(home).resolve()
    legacy = home / "updates/applications" / revision / generation
    if sys.platform != "win32":
        return legacy
    # Windows DLL loading can still refuse >MAX_PATH package files even when
    # Git/Python filesystem operations succeeded. Keep full source/attempt
    # identities in the immutable qualification, not duplicated in this path.
    compact = home / "updates/a" / generation
    old_exists, compact_exists = os.path.lexists(legacy), os.path.lexists(compact)
    if old_exists and compact_exists:
        raise ValueError("Ambiguous Windows app generation locations; neither was changed")
    # Retained older candidates are data, not a fallback installation. Never
    # move, copy, normalize or discard them while selecting a new candidate.
    return legacy if old_exists else compact


def active(home):
    path = Path(home) / "updates/application-active.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if data.get("schema") != 1:
        raise ValueError("Unknown app generation receipt")
    folder = directory(home, data["revision"], data["generation"])
    if folder.is_symlink() or not folder.resolve().is_relative_to(Path(home).resolve()):
        raise ValueError("App generation escapes its owner")
    validated = json.loads((folder / "validated.json").read_text())
    if any(
        validated.get(key) != data.get(key)
        for key in ("revision", "generation", "version", "componentDigest", "consumerBundle")
    ):
        raise ValueError("App generation does not match its qualification receipt")
    prefix = folder / ("payload/python" if validated.get("consumerBundle") else "tools/amplifier-unified")
    return {**data, "folder": folder, "prefix": prefix}


def executable(target):
    """Resolve a qualified generation's interpreter without assuming venv layout."""
    folder = Path(target["folder"])
    validated = json.loads((folder / "validated.json").read_text())
    if "consumerBundle" in validated:
        from .consumer_updates import selected_runtime
        return selected_runtime(folder, validated).python
    return Path(target["prefix"]) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def environment(target):
    """Select packaged worker sources only from this generation's bound receipt."""
    folder = Path(target["folder"])
    validated = json.loads((folder / "validated.json").read_text())
    if "consumerBundle" in validated:
        from .consumer_updates import selected_runtime
        return selected_runtime(folder, validated).environment()
    return {}


def supports(prefix):
    return (
        any(
            (path / "amplifier_web/application_generations.py").is_file()
            for path in Path(prefix).glob("lib/python*/site-packages")
        )
        or (
            Path(prefix) / "Lib/site-packages/amplifier_web/application_generations.py"
        ).is_file()
    )


def bootstrap_identity(prefix, *, read_file=None):
    """Local install identity changes when a manual uv upgrade replaces it."""
    read_file = read_file or Path.read_bytes
    prefix = Path(prefix).resolve()
    folders = [
        *prefix.glob("lib/python*/site-packages/amplifier_unified-*.dist-info"),
        *prefix.glob("Lib/site-packages/amplifier_unified-*.dist-info"),
    ]
    if len(folders) != 1:
        raise ValueError("Application bootstrap identity could not be verified")
    digest = hashlib.sha256(read_file(folders[0] / "METADATA"))
    direct = folders[0] / "direct_url.json"
    digest.update(read_file(direct) if direct.exists() else b"<index>")
    return {"prefix": str(prefix), "digest": digest.hexdigest()}


def promote(home, validated, bootstrap, *, retain_previous=False):
    with _pointer_lock(home):
        return _promote(home, validated, bootstrap, retain_previous=retain_previous)


@contextmanager
def _pointer_lock(home):
    from filelock import FileLock

    folder = Path(home) / 'updates'
    if os.name == "nt":
        from .windows_files import directory
        with directory(folder, owned_root=home, create=True):
            with FileLock(folder / 'application-active.lock', timeout=0, mode=0o600, preserve_lock_file=True):
                yield
    else:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with FileLock(folder / 'application-active.lock', timeout=0, mode=0o600):
            yield


def _promote(home, validated, bootstrap, *, retain_previous=False):
    from .deployment import write_private

    pointer = active(home)
    record = {
        "schema": 1,
        "bootstrap": bootstrap_identity(bootstrap),
        **{
            key: validated[key]
            for key in ("revision", "generation", "version", "componentDigest")
        },
    }
    if "consumerBundle" in validated:
        record["consumerBundle"] = validated["consumerBundle"]
    if pointer and retain_previous:
        record["previous"] = {
            key: value
            for key, value in pointer.items()
            if key not in {"folder", "prefix", "previous"}
        }
    write_private(Path(home) / "updates/application-active.json", json.dumps(record),
                  **({"owned_root": home} if os.name == "nt" else {}))
    return active(home)


class BindingChanged(ValueError):
    """The launch record changed in a way that the launcher refresh did not make."""


_BINDING_LIMIT = 256 * 1024


def _binding_identity(info):
    # Reading a freshly restored pointer can update atime. Keep the identity,
    # ownership and mutation checks without treating that read as a write.
    return None if info is None else (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
        info.st_gid, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _binding_access(home):
    """Pinned private bytes; the caller owns the ordinary pointer lock."""
    folder, name = Path(home) / "updates", "application-active.json"
    if os.name == "nt":
        from .windows_files import directory
        with directory(folder, owned_root=home) as pinned:
            try:
                current = pinned.read_private(name, limit=_BINDING_LIMIT)
            except FileNotFoundError:
                current = None
            def replace(value):
                if value is None:
                    pinned.remove_private(name, hashlib.sha256(current).hexdigest())
                else:
                    pinned.publish_private(name, value, replace=current is not None)
            yield current, replace
        return
    from .update_storage import _posix_directory
    with _posix_directory(folder) as (parent, check):
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            current, info = None, None
        else:
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_uid != os.getuid() or info.st_mode & 0o077
                        or info.st_size > _BINDING_LIMIT):
                    raise BindingChanged("The application binding is not private.")
                current = stream.read(_BINDING_LIMIT + 1)
                if (len(current) > _BINDING_LIMIT
                        or _binding_identity(os.fstat(stream.fileno())) != _binding_identity(info)):
                    raise BindingChanged("The application binding changed while it was read.")
        def unchanged():
            check()
            try:
                actual = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                actual = None
            if _binding_identity(actual) != _binding_identity(info):
                raise BindingChanged("The application binding changed during installation.")
        def replace(value):
            unchanged()
            if value is None:
                os.unlink(name, dir_fd=parent)
            else:
                import uuid
                temporary = ".application-binding-" + uuid.uuid4().hex
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                     0o600, dir_fd=parent)
                try:
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(value)
                        stream.flush()
                        os.fsync(stream.fileno())
                    unchanged()
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=parent)
                    except FileNotFoundError:
                        pass
            os.fsync(parent)
        unchanged()
        yield current, replace


def binding_bytes(home):
    """Return bounded private pointer bytes, including corrupt historical data."""
    with _pointer_lock(home), _binding_access(home) as (current, _):
        return current


def replace_binding(home, expected_bytes, replacement_bytes):
    """Compare and replace installer-owned pointer bytes, never interpret them.

    External installation/repair holds its service and repair exclusion and
    independently verifies the replacement. Corrupt original bytes may be kept
    and restored as data; this function never makes them a valid launch target.
    """
    if any(value is not None and (not isinstance(value, bytes) or len(value) > _BINDING_LIMIT)
           for value in (expected_bytes, replacement_bytes)):
        raise ValueError("The application binding is not bounded bytes.")
    with _pointer_lock(home), _binding_access(home) as (current, replace):
        if current != expected_bytes:
            raise BindingChanged("The application binding changed during installation.")
        if replacement_bytes == current:
            return False
        replace(replacement_bytes)
        return True


def settle_at_bootstrap(home, expected_target, old_bootstrap, new_bootstrap):
    """Unselect the exact generation its owner installed at the stable path.

    The installer owns qualification and health of the replacement. This step
    only retires its old selector; it never removes software. The existing
    installation transaction retains the old pointer bytes for rollback.
    """
    with _pointer_lock(home), _binding_access(home) as (raw, replace):
        if (raw is None or not isinstance(expected_target, dict)
                or not isinstance(old_bootstrap, dict)
                or not isinstance(new_bootstrap, dict)
                or expected_target.get("bootstrap") != old_bootstrap
                or new_bootstrap.get("prefix") != old_bootstrap.get("prefix")
                or bootstrap_identity(new_bootstrap["prefix"]) != new_bootstrap
                or active(home) != expected_target):
            raise BindingChanged("The application changed before its installation could settle.")
        replace(None)


def restore_binding(home, saved):
    """Put back the launch record that a launcher refresh saved before its rebind.

    Only the launcher binding is put back, at the same folder. A record that
    already names the saved launcher needs nothing, even if a later promotion
    changed the rest. A record that names another launcher and also changed in
    another way belongs to a later promotion and is never overwritten
    (`BindingChanged`). Returns whether a write was needed.
    """
    with _pointer_lock(home):
        from .deployment import write_private

        path = Path(home) / "updates/application-active.json"
        current, original = json.loads(path.read_bytes()), json.loads(saved)
        if isinstance(current, dict) and current.get("bootstrap") == original["bootstrap"]:
            return False
        rest = lambda record: {key: value for key, value in record.items() if key != "bootstrap"}
        if (not isinstance(current, dict) or rest(current) != rest(original)
                or not isinstance(current.get("bootstrap"), dict)
                or current["bootstrap"].get("prefix") != original["bootstrap"].get("prefix")):
            raise BindingChanged("The application launch target changed after the launcher refresh")
        write_private(path, saved, **({"owned_root": home} if os.name == "nt" else {}))
        if path.read_bytes() != saved:
            raise ValueError("The application launch target was not restored")
        return True


def retire_for_adoption(home, saved, bootstrap):
    """Unselect exactly the saved legacy launcher, under its exclusive repair lock.

    The caller keeps the original bytes in its private installation receipt.
    This is a baseline replacement, not a same-prefix launcher rebind. Qualified
    generations and the old bootstrap stay on disk until this installation
    transaction completes and their remaining references are released.
    """
    with _pointer_lock(home):
        path = Path(home) / "updates/application-active.json"
        current = path.read_bytes() if path.exists() else None
        if current != saved or bootstrap_identity(bootstrap["prefix"]) != bootstrap:
            raise BindingChanged("The legacy application changed before setup could use it.")
        if saved is not None:
            value = active(home)
            if value["bootstrap"] != bootstrap:
                raise BindingChanged("The saved generation belongs to another launcher.")
            path.unlink()


def restore_after_adoption(home, saved, bootstrap):
    """Restore an unselected legacy pointer; never replace a newer generation."""
    with _pointer_lock(home):
        path = Path(home) / "updates/application-active.json"
        current = path.read_bytes() if path.exists() else None
        if bootstrap_identity(bootstrap["prefix"]) != bootstrap:
            raise BindingChanged("The retained legacy launcher changed.")
        if current == saved:
            return
        if current is not None:
            raise BindingChanged("A newer application generation must be preserved.")
        if saved is not None:
            from .deployment import write_private
            original = json.loads(saved)
            if original.get("bootstrap") != bootstrap:
                raise BindingChanged("The saved generation belongs to another launcher.")
            # Validate its immutable receipt before publishing the original bytes.
            folder = directory(home, original["revision"], original["generation"])
            validated = json.loads((folder / "validated.json").read_text())
            if any(original.get(key) != validated.get(key) for key in
                   ("revision", "generation", "version", "componentDigest", "consumerBundle")):
                raise BindingChanged("The retained generation qualification changed.")
            write_private(path, saved, **({"owned_root": home} if os.name == "nt" else {}))


def restore(home, promoted, previous, bootstrap, *, expected_bootstrap):
    """Restore only the exact pointer this promotion replaced, never an install."""
    with _pointer_lock(home):
        _restore(home, promoted, previous, bootstrap, expected_bootstrap)


def _restore(home, promoted, previous, bootstrap, expected_bootstrap):
    from .deployment import write_private

    if (active(home) != promoted or promoted['bootstrap'] != expected_bootstrap
            or bootstrap_identity(bootstrap) != expected_bootstrap):
        raise ValueError('The application launch target changed during recovery')
    expected = {key: value for key, value in (previous or {}).items()
                if key not in {'folder', 'prefix', 'previous'}}
    if promoted.get('previous') != (expected or None):
        raise ValueError('The previous application generation does not match this promotion')
    if previous is not None and previous['bootstrap'] != expected_bootstrap:
        raise ValueError('The previous application belongs to a different bootstrap')
    path = Path(home) / 'updates/application-active.json'
    if previous is None:
        path.unlink()
    else:
        write_private(path, json.dumps({key: value for key, value in previous.items()
                                       if key not in {'folder', 'prefix'}}),
                      **({"owned_root": home} if os.name == "nt" else {}))
    if active(home) != previous:
        raise ValueError('The previous application launch target was not restored')


def verify_candidate(target):
    """Use this launcher's reader to verify the exact target before execution."""
    import subprocess

    from .app_component_graph import GRAPH_PROBE, digest, normalized

    validated = json.loads((Path(target['folder']) / 'validated.json').read_text())
    if "consumerBundle" in validated:
        from .consumer_updates import verify_candidate as verify_consumer
        runtime = verify_consumer(target["folder"], validated)
        if (Path(target["prefix"]) != runtime.folder / "python"
                or target["componentDigest"] != validated["componentDigest"]):
            raise ValueError("Consumer launch target differs from its qualified receipt")
        return runtime
    artifact = validated.get('artifact')
    prefix = Path(target['prefix'])
    if artifact is not None and bootstrap_identity(prefix) != validated.get('installation'):
        raise ValueError('Active app installation changed; its generation was preserved')
    python = prefix / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    result = subprocess.run([str(python), '-B', '-I', '-c', GRAPH_PROBE],
        capture_output=True, text=True, timeout=30, check=False,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode or digest(normalized(json.loads(result.stdout),
            **({'artifact': artifact} if artifact is not None else {}))) != target['componentDigest']:
        raise ValueError('Active app packages changed; its generation was preserved')


async def can_read_candidate(process, bootstrap, python, validated, *, home=None):
    """Prove the actual bootstrap can read this graph before choosing promotion.

    Older launchers lack the archive-aware reader. The caller retains its normal
    uv replacement path for them; an invalid candidate is still an error.
    """
    script = '''import json,sys
from pathlib import Path
from amplifier_web import application_generations as generations
verify = getattr(generations, "verify_candidate", None)
folder = Path(sys.argv[2])
readable = not (sys.platform == "win32" and sys.argv[4] and
 generations.directory(sys.argv[4], sys.argv[5], sys.argv[6]).resolve() != folder.resolve())
if verify is None or not readable:
 print("unsupported")
else:
 try:
  verify({"prefix": Path(sys.argv[1]), "folder": Path(sys.argv[2]), "componentDigest": sys.argv[3]})
 except ValueError as error:
  # Readers before 0.145.31 refuse compact runtime/<8 hex> source roots (#3230).
  if str(error) != "Duplicate or invalid runtime source identity":
   raise
  print("unsupported")
 else:
  print("compatible")
'''
    consumer = validated.get("consumerBundle")
    folder = directory(home, validated['revision'], validated['generation']) if consumer and home else Path(python).parent.parent.parent.parent
    prefix = folder / "payload/python" if consumer else Path(python).parent.parent
    launcher = Path(bootstrap) / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if consumer and (Path(bootstrap).parent / 'bundle.json').is_file():
        from .consumer_installation import baseline_runtime
        # Hashes the whole installed payload. Active work shares this loop.
        launcher = (await asyncio.to_thread(baseline_runtime, home)).python
    # A consumer bootstrap verifies the complete payload before its 30s graph
    # probe. A managed Windows inventory of 20,509 files took 223s; allow twice
    # that observed scan plus the graph and startup, without assuming faster IO.
    timeout = CONSUMER_PREPARATION_SECONDS if consumer else 40
    output = await process(str(launcher), *(['-B'] if consumer else []), '-I', '-c', script, str(prefix),
        str(folder), validated['componentDigest'], str(home or ''),
        validated.get('revision', ''), validated.get('generation', ''), timeout=timeout)
    if output.strip() not in {'unsupported', 'compatible'}:
        raise ValueError('The application bootstrap compatibility check returned invalid data')
    return output.strip() == 'compatible'


def _console():
    """Whether this Windows process has a console (with or without a window)."""
    import ctypes
    return bool(ctypes.WinDLL("kernel32").GetConsoleCP())


def _standard(descriptor):
    """This process's own standard handle for a child; the null device when it has none."""
    import msvcrt
    import subprocess
    try:
        msvcrt.get_osfhandle(descriptor)
    except (OSError, ValueError):
        return subprocess.DEVNULL
    return descriptor


def hand_over(python, arguments):
    """Let another interpreter run this command in the place of this process. Does not return.

    Elsewhere than on Windows this is exec: the process stays, with its
    output and its exit status.

    Windows has no exec. Its `os.execv` starts a new process and ends the
    calling one at once with exit status 0. The caller of the command then
    went on while the command still ran, and never learned that it failed.
    So on Windows this process starts the interpreter, waits for its end and
    ends with its exit status. The caller gets control back when the output
    is complete.

    - The child gets this process's own standard handles and its console. A
      process without a console gives the child one that has no window:
      Windows would otherwise open a console window for it.
    - Ctrl+C and Ctrl+Break reach both processes. The child decides what
      they do; this process ignores them and reports the child's end.
    - A caller that ends this process at a time limit does not end the
      child. That was so before, too: the command then goes on to its end.
    - `subprocess` quotes each argument, so a folder name with a space (a
      user name such as "Jane Doe") stays one argument.
    """
    command = [str(python), *map(str, arguments)]
    if os.name != "nt":
        return os.execv(command[0], command)
    import signal
    import subprocess
    for name in ("SIGINT", "SIGBREAK"):
        signal.signal(getattr(signal, name), signal.SIG_IGN)
    status = subprocess.Popen(
        command, stdin=_standard(0), stdout=_standard(1), stderr=_standard(2),
        creationflags=0 if _console() else subprocess.CREATE_NO_WINDOW).wait()
    # Windows gives an unsigned 32-bit status (0xC000013A after Ctrl+C).
    # Python ends with the same bits only from the signed form.
    raise SystemExit(status - (1 << 32) if status >= 1 << 31 else status)


def delegate(argv=None):
    """Exec the exact qualified interpreter, retaining CLI args and data scope.

    A newer manual uv upgrade takes precedence over an older active generation.
    Explicit development launches do not become a global application bootstrap.
    """
    # Children inherit the generation marker. It is traceability, not a guard:
    # invoking the public launcher from a child must still select the qualified
    # app. The bootstrap identity below prevents recursive delegation.
    if not Path(__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        return
    args = list(sys.argv[1:] if argv is None else argv)
    from .host.config import app_home

    home = app_home()
    for index, argument in enumerate(args):
        if argument == "--data-dir" and index + 1 < len(args):
            home = Path(args[index + 1]).expanduser().resolve()
        elif argument.startswith("--data-dir="):
            home = Path(argument.split("=", 1)[1]).expanduser().resolve()
    target = active(home)
    if not target:
        return
    # A source checkout, development venv, or manually replaced uv tool must
    # never be redirected by another installation's generation pointer.
    try:
        owner = bootstrap_identity(sys.prefix)
    except (OSError, ValueError):
        return
    if target.get("bootstrap") != owner:
        return
    from . import __version__
    from .app_updates import version_tuple

    if version_tuple(__version__) > version_tuple(target["version"]):
        return
    # The private generation's interpreter and packages must still agree. The
    # serving host performs its separate health/readiness qualification too.
    runtime = verify_candidate(target)
    # Consumer verification already resolved the interpreter through a complete
    # inventory. Keep the post-probe inventory below: the graph child may have
    # changed payload bytes, so its earlier runtime is not launch authority.
    python = runtime.python if runtime is not None else executable(target)
    packaged = environment(target)
    if packaged:
        os.environ.update(packaged)
    else:
        # A rollback to a retained legacy generation must not inherit the newer
        # payload selection from the caller or a child of the consumer process.
        for key in ("AMPLIFIER_CONSUMER_BUNDLE", "AMPLIFIER_CONSUMER_BUNDLE_SHA256", "AMPLIFIER_RUNTIME_IMMUTABLE"):
            os.environ.pop(key, None)
    os.environ["AMPLIFIER_APP_GENERATION_EXEC"] = str(target["generation"])
    os.environ["AMPLIFIER_WEB_HOME"] = str(home)
    # Match qualification's isolated import path. A repository in the caller's
    # working directory must not replace the app in this tested environment.
    hand_over(python, [*(["-B"] if packaged else []), "-I", "-m", "amplifier_web", *args])
