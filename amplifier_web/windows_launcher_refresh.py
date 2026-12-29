"""Replace the stable Windows launcher with the version of the running app.

Task Scheduler starts a launcher from the folder that setup installed. An
in-app update adds app generations and never replaces that launcher, so a
defect in launcher code stays until the launcher itself is replaced.

Run this with the Python of the ACTIVE APP VERSION, from a process outside the
app (a terminal, setup, a remote shell). The normal stop ends every process
inside the app, so the command refuses to run from inside it:

    <data>\\updates\\a\\<generation>\\tools\\amplifier-unified\\Scripts\\python.exe
        -I -m amplifier_web.windows_launcher_refresh --data-dir <data> [--check | --recover]

It installs the launcher again at the same path, from the active version's own
verified release file and exact package list. Packaged and script installations
then run from the stable installation directly, without a second active copy.
The previous launcher is temporary rollback material until startup succeeds.
The task definition, port, certificates, settings and chats are not touched.

For packaged installations, staging and runtime qualification run in a private
sibling directory while Amplifier remains live. Before its first live effect
(stopping Amplifier or modifying the installed host) it saves everything that a
rollback needs in one private record. After any failure it puts the previous
launcher and launch record back, restores the app's running state, and says in
plain words what is true. If this command itself is ended part-way (a closed
window, a lost connection), run it again: it finds that record and first puts
the previous state back. --recover does only that. --check reports and changes
nothing.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
import tomllib

RECORD = "launcher-refresh.json"
JOURNAL = "launcher-refresh-journal.json"
PREPARE = "launcher-refresh-prepare.json"
REQUEST = "launcher-refresh-request.json"
KEPT = "launcher-refresh-kept.json"
RUN_FIELDS = ("schema", "registration", "run", "pid", "created", "image")
LOCK = "launcher-refresh.lock"
RECEIPTS = ("consumer-install.json", "consumer-qualified.json")
# Real-time Windows Defender scanning during full-tree SHA-256 verification and
# runtime qualification in `windows_consumer --audit` can exceed 5 minutes on
# consumer hardware; 30 minutes avoids spurious CommandTimeout rollbacks while
# still bounding wedged child processes inside Setup's 2-hour maintenance budget.
AUDIT_TIMEOUT = 1800
# Reserve headroom inside the helper task's 1-hour ExecutionTimeLimit so the
# critical stop -> swap -> start -> ready (or rollback) section never begins
# without time to finish safely.
MIN_SWAP_BUDGET = 900
_STAGING_NAME_RE = re.compile(r"launcher-not-used(?:-(?:[2-9]|[1-9][0-9]+))?")
_WINDOWS = os.name == "nt"


class Refused(RuntimeError):
    """A plain reason. Nothing was changed."""


class NoHold(RuntimeError):
    """No running host gave permission for this stop."""


def _python(prefix, windowless=False):
    if _WINDOWS:
        if (Path(prefix).parent / "bundle.json").is_file():
            return Path(prefix) / ("pythonw.exe" if windowless else "python.exe")
        return Path(prefix) / "Scripts" / ("pythonw.exe" if windowless else "python.exe")
    return Path(prefix) / "bin/python"


def _same(left, right):
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))


def _dist_info(prefix):
    prefix = Path(prefix)
    return [*prefix.glob("lib/python*/site-packages/amplifier_unified-*.dist-info"),
            *prefix.glob("Lib/site-packages/amplifier_unified-*.dist-info")]


def launcher_facts(prefix):
    """Version, source revision and identity of an installed launcher or app."""
    from .application_generations import bootstrap_identity
    identity = bootstrap_identity(prefix)
    folder = _dist_info(prefix)[0]
    version = next((line[9:].strip() for line in (folder / "METADATA").read_text(
        encoding="utf-8", errors="replace").splitlines() if line.startswith("Version: ")), None)
    revision = None
    try:
        revision = json.loads((folder / "direct_url.json").read_text()).get("vcs_info", {}).get("commit_id")
    except (OSError, ValueError, AttributeError):
        pass
    if revision is None:
        try:
            revision = json.loads((folder.parent / "amplifier_web/release-source.json").read_text())["revision"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return {"version": version, "revision": revision, "identity": identity}


def _base_python(prefix):
    """The launcher keeps its interpreter: every app version uses the same one."""
    try:
        for line in (Path(prefix) / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home":
                python = Path(value.strip()) / ("python.exe" if _WINDOWS else "python3")
                if python.is_file():
                    return python
    except OSError:
        pass
    raise Refused("The launcher's own Python could not be found.")


def _entry_points(prefix):
    try:
        receipt = tomllib.loads((Path(prefix) / "uv-receipt.toml").read_text(encoding="utf-8"))
        return [Path(row["install-path"]) for row in receipt["tool"]["entrypoints"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _free(path):
    candidate, count = Path(path), 1
    while candidate.exists():
        count += 1
        candidate = Path(f"{path}-{count}")
    return candidate


SETTLE_SECONDS = 30


async def _settled(change, *args):
    """Make one file change, waiting while a program that is closing still holds the folder.

    Measured on a setup-made installation: while the app's worker programs are
    alive, nothing can be renamed into the installation folder (Windows error
    32). They end with the task, a moment after it reports that it stopped. A
    scanner can also hold a new file briefly. Every change here can run again.
    """
    for attempt in range(SETTLE_SECONDS * 2):
        try:
            return change(*args)
        except PermissionError:
            if attempt == SETTLE_SECONDS * 2 - 1:
                raise
            await asyncio.sleep(0.5)


def _assert_not_link(path):
    if os.path.islink(path):
        raise ValueError(f"Refusing to move symlink or junction: {path}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if getattr(st, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Refusing to move reparse point: {path}")


async def _move(source, target):
    def _checked_rename(src, dst):
        _assert_not_link(src)
        _assert_not_link(dst)
        os.rename(src, dst)

    await _settled(_checked_rename, source, target)


def _copy(source, target):
    partial = Path(target).with_name(Path(target).name + ".part")
    shutil.copyfile(source, partial)
    os.replace(partial, target)


async def _discard(folder):
    """Remove a launcher that was never used. Returns the folder if part of it remains."""
    from .consumer_bundles import _io_path
    from .consumer_setup_operations import _settled_thread
    target = _io_path(folder)
    for _ in range(3):
        await _settled_thread(shutil.rmtree, target, True)
        if not target.exists():
            return None
        await asyncio.sleep(1)
    return folder


def _normalize_identity(value):
    if isinstance(value, (tuple, list)):
        return [_normalize_identity(item) for item in value]
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    return value


def _directory_identity(path, *, owned_root):
    """Path-independent private directory identity that survives a same-volume rename."""
    path = Path(path)
    if _WINDOWS:
        from .windows_files import directory
        with directory(path, owned_root=owned_root, create=False) as pinned:
            _, ident, acl = pinned.identity()[-1]
            return _normalize_identity((ident, acl))
    _assert_not_link(path)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Expected a directory: {path}")
    return [st.st_dev, st.st_ino]


def _kept_paths(home):
    try:
        kept = read_json(home, KEPT) or {}
    except (OSError, ValueError):
        return set()
    paths = kept.get("paths")
    if not isinstance(paths, list):
        return set()
    return {os.path.normcase(str(Path(item))) for item in paths if isinstance(item, str)}


def _free_staging(home, store, *, exclude=()):
    """Choose a free `launcher-not-used*` sibling name, skipping names in KEPT."""
    blocked = _kept_paths(home) | {os.path.normcase(str(Path(item))) for item in exclude}
    base = Path(store) / "launcher-not-used"
    candidate, count = base, 1
    while candidate.exists() or os.path.normcase(str(candidate)) in blocked:
        count += 1
        candidate = Path(f"{base}-{count}")
    return candidate


def _valid_staging_path(folder, store, *, home=None, reserved=()):
    try:
        folder, store = Path(folder), Path(store)
        if folder.parent != store or not _STAGING_NAME_RE.fullmatch(folder.name):
            return False
        _assert_not_link(folder)
        norm = os.path.normcase(str(folder))
        if any(os.path.normcase(str(Path(item))) == norm for item in reserved if item is not None):
            return False
        if home is not None and norm in _kept_paths(home):
            return False
        return True
    except (OSError, ValueError, TypeError):
        return False


def _staging_matches_identity(folder, store, expected_identity):
    if expected_identity is None:
        return False
    try:
        return _directory_identity(folder, owned_root=store) == expected_identity
    except (OSError, ValueError, PermissionError):
        return False


def _clear_prepare(home, *, expected_staging=None):
    try:
        if expected_staging is not None:
            saved = read_json(home, PREPARE)
            if not saved or saved.get("staging") != str(expected_staging):
                return
        remove_json(home, PREPARE)
    except (OSError, ValueError):
        pass


async def _dispose_staging(home, store, folder, *, dir_identity, manifest_sha256=None,
                           retain_complete=False, reserved=()):
    """Identity-verified disposal of a staging directory. Never touches unrelated directories."""
    folder = Path(folder)
    if not _valid_staging_path(folder, store, home=home, reserved=reserved):
        return None
    if not folder.exists():
        return None
    if not _staging_matches_identity(folder, store, dir_identity):
        return None
    if retain_complete and manifest_sha256:
        try:
            proof = await asyncio.to_thread(
                _unused_proof, folder, {"packaged": True, "replacementManifestSha256": manifest_sha256}
            )
        except (OSError, ValueError, KeyError, TypeError):
            proof = None
        if proof is not None:
            _retain_for_cleanup(home, folder, proof=proof)
            return None
    leftover = await _discard(folder)
    if folder.exists():
        try:
            _retain_for_cleanup(home, folder, proof={"kind": "unused-launcher", "unverified": True})
        except (OSError, ValueError, TypeError):
            pass
    return leftover


async def _sweep_abandoned_staging(home, store):
    """Dispose an abandoned pre-journal staging directory whose recorded identity still matches."""
    try:
        saved = read_json(home, PREPARE)
    except (OSError, ValueError):
        _clear_prepare(home)
        return
    if not saved:
        return
    staging = saved.get("staging")
    dir_identity = saved.get("dirIdentity")
    try:
        active_journal = read_json(home, JOURNAL)
    except (OSError, ValueError):
        active_journal = None
    if (isinstance(active_journal, dict) and not active_journal.get("done")
            and isinstance(staging, str) and active_journal.get("staging") == staging):
        return  # Owned by the active rollback journal.
    if isinstance(staging, str) and dir_identity is not None:
        await _dispose_staging(
            home, store, Path(staging), dir_identity=dir_identity,
            manifest_sha256=saved.get("manifestSha256"), retain_complete=False,
        )
    _clear_prepare(home)


def _sha(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def plan(service, home, *, verify_files=True):
    """Decide without changing anything. Raises Refused with a plain reason."""
    from . import app_component_graph as components, application_generations as generations
    from .app_release_artifacts import filename, verify
    from .app_updates import validated_extras, version_tuple
    home, prefix = Path(home), Path(service.launcher)
    from .windows_consumer_payload import prefix as payload_prefix, record as payload_record
    packaged = prefix == payload_prefix(prefix.parent.parent)
    if packaged:
        payload_record(home)
    if (not packaged and prefix.name != "amplifier-unified") or not _python(prefix, windowless=True).is_file():
        raise Refused("The start-at-sign-in task does not start an Amplifier launcher that this command knows.")
    old = launcher_facts(prefix)
    target = generations.active(home)
    if target is None:
        return {"action": "none", "old": old,
                "reason": "The app runs from the launcher itself. No newer app version is active, "
                          "so there is nothing to refresh."}
    if packaged:
        from .execution_suspension import require_package_unused
        try:
            require_package_unused(home, prefix.parent)
        except ValueError as error:
            raise Refused(str(error)) from error
    if target["bootstrap"] != old["identity"]:
        raise Refused("The active app version belongs to another launcher than the one the task starts.")
    if not _same(sys.prefix, target["prefix"]):
        raise Refused("Start this command with the Python of the active app version: "
                      + str(_python(target["prefix"])))
    if service.handoff_in_flight():
        raise Refused("An app update is still finishing. Wait until Amplifier has restarted, then run this again.")
    validated = json.loads((target["folder"] / "validated.json").read_text())
    version, revision, artifact = validated["version"], validated["revision"], validated.get("artifact")
    if (version_tuple(old["version"]) and version_tuple(version)
            and version_tuple(old["version"]) > version_tuple(version)):
        raise Refused(f"The launcher (version {old['version']}) is newer than the active app version ({version}).")
    if packaged:
        if not validated.get("consumerBundle"):
            raise Refused("A complete host launcher requires a complete qualified host update.")
        from .consumer_updates import selected_runtime
        from .windows_consumer_payload import target as native_target
        if verify_files:
            runtime = generations.verify_candidate(target)
            if runtime is None:
                runtime = selected_runtime(target["folder"], validated)
        else:
            runtime = selected_runtime(target["folder"], validated, verify_files=False)
            if (Path(target["prefix"]) != runtime.folder / "python"
                    or target["componentDigest"] != validated["componentDigest"]):
                raise Refused("Consumer launch target differs from its qualified receipt.")
        if runtime.manifest["target"] != native_target():
            raise Refused("The selected launcher update is for another platform.")
        return {"action": "refresh", "packaged": True, "old": old, "target": target,
                "validated": validated, "graph": validated["componentGraph"], "extras": validated.get("extras", []),
                "source": runtime.folder, "entries": [], "store": prefix.parent.parent, "wheel": None,
                "new": {"version": version, "revision": revision}}
    if not artifact:
        raise Refused("The active app version was not installed from an official release file.")
    try:
        if generations.bootstrap_identity(target["prefix"]) != validated.get("installation"):
            raise ValueError("The active app installation changed.")
        graph = components.validate_graph(validated["componentGraph"])
        if components.digest(graph) != target["componentDigest"]:
            raise ValueError("The active app package list changed.")
        extras = validated_extras(validated.get("extras") or [])
        artifact = verify(artifact, version, revision)
        requirements = target["folder"] / "components.txt"
        if requirements.read_text(encoding="utf-8") != components.requirements(graph):
            raise ValueError("The active app package list file changed.")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Refused("The active app version did not pass its own checks, so it cannot become the launcher.") from error
    uv = shutil.which("uv", path=os.pathsep.join([service.tool_path, os.environ.get("PATH", "")]))
    # A path that is not absolute is a program in the current folder, which
    # Windows tries first. Only a folder of the task's own path may give uv.
    if not uv or not os.path.isabs(uv):
        raise Refused("Amplifier's setup helper (uv) was not found.")
    entries = _entry_points(prefix)
    bin_dir = service.launch_roots.get("UV_TOOL_BIN_DIR") or (str(entries[0].parent) if entries else None)
    if not bin_dir:
        raise Refused("The launcher's installation record does not say where its start programs are.")
    store = prefix.parent.parent
    return {"action": "refresh", "old": old, "target": target, "validated": validated, "graph": graph,
            "extras": extras, "source": artifact, "requirements": requirements, "uv": uv,
            "python": _base_python(prefix), "bin": Path(bin_dir), "entries": entries, "store": store,
            "wheel": store / filename(version), "new": {"version": version, "revision": revision}}


def _consumer(home, prefix):
    """Setup's own receipts, when setup made this installation."""
    from .windows_consumer_paths import from_home
    try:
        root = from_home(home)
    except ValueError:
        return None
    if ((root / "consumer-install.json").is_file()
            and (_same(prefix, root / "tools/amplifier-unified") or _same(prefix, root / "host/python"))):
        return root
    return None


def _services(home):
    return Path(home) / "config/services"


def _write(owner, path, raw):
    from .deployment import write_private
    write_private(Path(path), raw, **({"owned_root": Path(owner)} if _WINDOWS else {}))


def read_json(home, name):
    """Read a private JSON object, allowing a short concurrent replacement."""
    for attempt in range(6):
        try:
            if _WINDOWS:
                from .windows_files import directory
                with directory(_services(home), owned_root=home, create=False) as pinned:
                    raw = pinned.read_private(name, limit=1024 * 1024)
            else:
                raw = (_services(home) / name).read_bytes()
            break
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.1)
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"The record is not a JSON object: {name}")
    return value


def write_json(home, name, value):
    _write(home, _services(home) / name, json.dumps(value))


def remove_json(home, name):
    (_services(home) / name).unlink(missing_ok=True)


def run_identity(record):
    return None if record is None else {key: record[key] for key in RUN_FIELDS}


def _record(home, value):
    try:
        _write(home, _services(home) / RECORD, json.dumps({"schema": 1, "at": time.time(), **value}))
    except (OSError, ValueError, RuntimeError):
        pass  # A support record must never change the outcome.


def _retire(home):
    try:
        (_services(home) / JOURNAL).unlink(missing_ok=True)
    except OSError:
        pass  # A record that says "done" is ignored; one that does not is settled again.


def unfinished(home):
    """The saved record of a refresh that did not finish, or None. Reads only."""
    path = _services(home) / JOURNAL
    try:
        value = read_json(home, JOURNAL)
    except (OSError, ValueError) as error:
        raise Refused(f"The record of an earlier, unfinished launcher refresh cannot be read: {path}") from error
    if value is None or value.get("done") is True:
        return None  # That refresh finished; only its record could not be removed.
    if (not isinstance(value, dict) or value.get("schema") != 1
            or not all(isinstance(value.get(key), str) for key in ("prefix", "previous", "unused"))
            or not (isinstance(value.get("pointer"), str)
                    or (value.get("pointer") is None and isinstance(value.get("setup"), dict)))
            or not isinstance(value.get("old"), dict) or not isinstance(value.get("entries"), dict)):
        raise Refused(f"The record of an earlier, unfinished launcher refresh cannot be read: {path}")
    return value


def journal_kind(home, registration):
    journal = unfinished(home)
    if journal is None:
        return "none"
    if "registration" not in journal:
        return "manual"
    return "live" if journal["registration"] == registration else "stale"


def set_stale_aside(home):
    if unfinished(home) is None:
        return None
    stamp = int(time.time())
    name = f"launcher-refresh-journal-stale-{stamp}.json"
    while (_services(home) / name).exists():
        stamp += 1
        name = f"launcher-refresh-journal-stale-{stamp}.json"
    os.rename(_services(home) / JOURNAL, _services(home) / name)
    return name


def started(home, request):
    if journal_kind(home, request["registration"]) == "live":
        return True
    record = read_json(home, RECORD)
    return bool(record and record.get("request") == request["id"]
                and record.get("state") in {"stopped", "waiting"})


@contextmanager
def try_lock(home):
    """Try once. The operating system releases this lock when its process ends."""
    from filelock import FileLock, Timeout
    folder = _services(home)
    with ExitStack() as stack:
        if _WINDOWS:
            from .windows_files import directory
            stack.enter_context(directory(folder, owned_root=home, create=True))
        else:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Keep the lock file in place on Windows so acquiring/releasing the lock
        # does not delete and recreate it inside config/services/ (which would
        # mutate the directory witness during application retention admission).
        lock_options = {"preserve_lock_file": True} if _WINDOWS else {}
        lock = FileLock(folder / LOCK, timeout=0, mode=0o600, **lock_options)
        try:
            lock.acquire()
        except Timeout:
            yield False
            return
        try:
            yield True
        finally:
            lock.release()


@contextmanager
def _lock(home):
    """One refresh per installation, from its saved record to its settled result."""
    with try_lock(home) as held:
        if not held:
            raise Refused("Another launcher refresh is running for this installation.")
        yield


async def _observe(service, wait):
    """What is true now: (running, answers). None means that it could not be read."""
    try:
        running = await asyncio.to_thread(service.running)
        return running, (await service.ready(wait) if running else False)
    except Exception:
        return None, None


def _state_text(running, ready):
    if running is None:
        return "It could not be read whether Amplifier is running."
    if not running:
        return "Amplifier is NOT running."
    return "Amplifier is running." if ready else "Amplifier is running, but it does not answer yet."


async def refresh(service, home, *, check=False, recover=False, wait=180, process=None):
    """Refresh, or first settle an unfinished refresh. The result has a plain `message`."""
    home = Path(home)
    _outside(service)
    if check:
        _refuse_stale(home, service.registration)
        if unfinished(home) is not None:
            return {"ok": True, "changed": False, "action": "recover",
                    "message": "An earlier launcher refresh did not finish. The next run of this command "
                               "first puts the previous launcher back. Nothing was changed now."}
        return _report(plan(service, home))
    with _lock(home):
        _refuse_stale(home, service.registration)
        saved = read_json(home, JOURNAL)
        if saved and saved.get("setup") and saved.get("done") is True:
            raise Refused("Run Setup again to finish removing its verified temporary files.")
        journal = unfinished(home)  # Read under the lock: another run may have settled it.
        if journal is not None and journal.get("setup"):
            raise Refused("Run the same Setup file again to finish its stopped installation repair.")
        if journal is not None:
            result = await _undo(service, home, journal, wait, earlier=True)
            _record(home, {"result": "recovered:" + result["state"], "from": journal.get("from"),
                           "to": journal.get("to")})
            return {"ok": result["state"] != "rollback-incomplete" and result["settled"], "action": "recover",
                    **result, "message": "An earlier launcher refresh did not finish. " + result["message"]
                    + (" Run this command again to refresh the launcher." if result["state"] != "rollback-incomplete" else "")}
        _retire(home)  # Only the record of a finished refresh can be here now.
        if recover:
            await _sweep_abandoned_staging(home, Path(service.launcher).parent.parent)
            return {"ok": True, "changed": False, "action": "none",
                    "message": "No unfinished launcher refresh was found. Nothing was changed."}
        return await _run(service, home, wait, process)


def _outside(service, *, settle=0.0):
    deadline = time.monotonic() + max(0.0, settle)
    while True:
        try:
            inside = service.inside_host()
            break
        except Refused as error:
            ancestry = getattr(error, "ancestry", None) or {}
            if ancestry.get("operation") != "matching-host" or time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    if inside:
        error = Refused("This command was started from inside the running app. The refresh stops the app, "
                        "which would end this command too. Start it from outside the app.")
        error.ancestry = {"operation": "host-descendant"}
        raise error
    if _same(sys.prefix, service.launcher):
        error = Refused("This command was started with the launcher's own Python. Start it with the Python "
                        "of the active app version.")
        error.ancestry = {"operation": "launcher-python"}
        raise error


def _refuse_stale(home, registration):
    if journal_kind(home, registration) == "stale":
        raise Refused(f"The file {_services(home) / JOURNAL} belongs to an earlier installation "
                      "of Amplifier. It was not used.")


def _report(selected):
    old = selected["old"]
    facts = {"launcher": {"version": old["version"], "revision": old["revision"]}, "app": selected.get("new")}
    if selected["action"] == "none":
        return {"ok": True, "changed": False, "action": "none", **facts, "message": selected["reason"]}
    return {"ok": True, "changed": False, "action": "refresh", **facts,
            "message": f"The launcher has version {old['version']}. The app has version "
                       f"{selected['new']['version']}. A refresh will stop Amplifier, replace the launcher "
                       "and start Amplifier again. Nothing was changed now."}


def _selection_matches_prepared(current, prepared, *, home, root):
    expected = prepared["selected"]
    pointer = home / "updates/application-active.json"
    return (
        current["action"] == "refresh"
        and current.get("packaged") is True
        and current["new"] == expected["new"]
        and current["old"] == expected["old"]
        and current["validated"]["consumerBundle"] == expected["validated"]["consumerBundle"]
        and current["validated"]["componentDigest"] == expected["validated"]["componentDigest"]
        and _current(pointer) == prepared["pointerBytes"]
        and root is not None
        and _current(root / "consumer-install.json") == prepared["installReceiptBytes"]
    )


async def _prepare_packaged(service, home, selected, root, receipts, process, state):
    """Stage and qualify a complete host payload in a private sibling while the app stays live."""
    from .consumer_bundles import stage_bundle
    from .consumer_runtime import _load_runtime_for_worker
    from .consumer_updates import qualify_runtime
    from .windows_consumer_payload import read as read_receipt
    if root is None or not receipts.get("consumer-install.json"):
        raise Refused("The packaged installation receipt is missing.")
    validated = selected["validated"]
    delivery = validated["consumerBundle"]
    await _sweep_abandoned_staging(home, root)
    read_receipt(root)
    pointer_bytes = _current(home / "updates/application-active.json")
    install_receipt_bytes = receipts["consumer-install.json"]
    staging = _free_staging(home, selected["store"])
    created_identity = None
    staged_complete = False

    def on_created(destination):
        nonlocal created_identity
        created_identity = _directory_identity(destination, owned_root=root)
        write_json(home, PREPARE, {
            "schema": 1,
            "staging": str(destination),
            "manifestSha256": delivery["manifestSha256"],
            "dirIdentity": created_identity,
        })

    try:
        state["step"] = "copying the complete host"
        for attempt in range(SETTLE_SECONDS * 2):
            created_identity = None
            try:
                stage_bundle(
                    selected["source"], staging,
                    expected_sha256=delivery["manifestSha256"], target=delivery["target"],
                    on_created=on_created,
                )
                break
            except PermissionError:
                if created_identity is not None:
                    await _dispose_staging(
                        home, root, staging, dir_identity=created_identity,
                        manifest_sha256=delivery["manifestSha256"], retain_complete=False,
                    )
                    _clear_prepare(home, expected_staging=staging)
                    created_identity = None
                if attempt == SETTLE_SECONDS * 2 - 1:
                    raise
                staging = _free_staging(home, selected["store"])
                await asyncio.sleep(0.5)
        staged_complete = True
        state["step"] = "checking the new launcher"
        runtime = _load_runtime_for_worker(staging, expected_sha256=delivery["manifestSha256"])
        if (runtime.manifest["target"] != delivery["target"]
                or runtime.manifest["version"] != selected["new"]["version"]
                or runtime.manifest["source"] != selected["new"]["revision"]):
            raise ValueError("The staged host differs from the selected release.")
        staged_facts = launcher_facts(staging / "python")
        if (staged_facts["revision"] != selected["new"]["revision"]
                or staged_facts["version"] != selected["new"]["version"]):
            raise ValueError("The complete launcher identity is not the expected one.")
        state["step"] = "qualifying the new launcher"
        checked = await qualify_runtime(runtime, run=process)
        if checked["componentDigest"] != validated["componentDigest"]:
            raise ValueError("The complete launcher's packages differ from the active app.")
        if _directory_identity(staging, owned_root=root) != created_identity:
            raise ValueError("The staged launcher directory changed during qualification.")
    except BaseException:
        if created_identity is not None:
            await _dispose_staging(
                home, root, staging, dir_identity=created_identity,
                manifest_sha256=delivery["manifestSha256"], retain_complete=staged_complete,
            )
            _clear_prepare(home, expected_staging=staging)
        raise
    return {
        "staging": staging,
        "dirIdentity": created_identity,
        "manifestSha256": delivery["manifestSha256"],
        "installationDigest": staged_facts["identity"]["digest"],
        "qualification": checked,
        "selected": selected,
        "pointerBytes": pointer_bytes,
        "installReceiptBytes": install_receipt_bytes,
    }


async def _run(service, home, wait, process, *, request=None, setup=None, setup_task=None, select=None,
               replace_completed=None, prepared=None):
    from . import app_component_graph as components, application_generations as generations
    from .app_updates import PROBE, install_requirement
    from .update_diagnostics import probe_record
    if process is None:
        from .updates import process

    async def stopped():
        if await asyncio.to_thread(service.running):
            raise RuntimeError("The app is running.")

    if prepared is not None:
        selected = select() if select is not None else plan(service, home, verify_files=False)
    else:
        selected = select() if select is not None else plan(service, home)
    if request is not None:
        _matches_request(selected, request)
    report = _report(selected)
    if selected["action"] == "none":
        return report
    if selected.get('packaged'):
        from .execution_suspension import require_package_unused
        require_package_unused(home, Path(service.launcher).parent)
    old, facts = selected["old"], {key: report[key] for key in ("launcher", "app")}
    prefix, target, validated = Path(service.launcher), selected["target"], selected["validated"]
    pointer, wheel = home / "updates/application-active.json", selected["wheel"]
    root = _consumer(home, prefix)
    receipts = {name: (root / name).read_bytes() if (root / name).is_file() else None
                for name in RECEIPTS} if root is not None else {}
    if prepared is not None:
        if not _selection_matches_prepared(selected, prepared, home=home, root=root):
            raise Refused("The installation changed while preparing the launcher update.")
    elif setup is None and selected.get("packaged"):
        prep_state = {"step": "preparing the update"}
        try:
            prepared = await _prepare_packaged(service, home, selected, root, receipts, process, prep_state)
            selected = select() if select is not None else plan(service, home, verify_files=False)
            if request is not None:
                _matches_request(selected, request)
            if not _selection_matches_prepared(selected, prepared, home=home, root=root):
                raise Refused("The installation changed while preparing the launcher update.")
        except BaseException as error:
            if prepared is not None:
                await _dispose_staging(
                    home, root, prepared["staging"], dir_identity=prepared["dirIdentity"],
                    manifest_sha256=prepared["manifestSha256"], retain_complete=False,
                )
                _clear_prepare(home, expected_staging=prepared["staging"])
            if not isinstance(error, Exception):
                raise
            running, ready = await _observe(service, min(wait, 10))
            if request is None:
                _record(home, {"result": "unchanged", "step": prep_state["step"],
                               "errorType": type(error).__name__, "from": facts["launcher"], "to": facts["app"]})
            return {"ok": False, "action": "refresh", **facts, "step": prep_state["step"],
                    "errorType": type(error).__name__, "rolledBack": False, "state": "unchanged",
                    "changed": False, "settled": running is not None, "running": running, "ready": ready,
                    "message": (str(error) + " " if isinstance(error, Refused) else
                                f"The launcher refresh did not finish. It stopped at this step: {prep_state['step']}. ")
                               + "Nothing was changed. " + _state_text(running, ready)}
        old, target, validated = selected["old"], selected["target"], selected["validated"]
        receipts = {name: (root / name).read_bytes() if (root / name).is_file() else None
                    for name in RECEIPTS} if root is not None else {}
    previous = _free(selected["store"] / f"launcher-{old['version']}-{old['identity']['digest'][:8]}")
    unused = _free_staging(home, selected["store"], exclude=([prepared["staging"]] if prepared is not None else ()))
    journal = {"schema": 1, "registration": service.registration,
               "request": request["id"] if request else None,
               "prefix": str(prefix), "previous": str(previous), "old": old["identity"],
               "from": facts["launcher"], "to": facts["app"],
               "wasRunning": await asyncio.to_thread(service.running),
               "pointer": (base64.b64encode(pointer.read_bytes()).decode("ascii")
                           if pointer.exists() else None),
               "root": str(root) if root is not None else None,
               "consumer": {name: None if raw is None else base64.b64encode(raw).decode("ascii")
                            for name, raw in receipts.items()},
               "entries": {str(path): _digest(path) for path in selected["entries"]},
               "unused": str(unused),
               "wheel": None if wheel is None or wheel.exists() else str(wheel)}
    if selected.get("packaged"):
        journal["packaged"] = True
        journal["replacementManifestSha256"] = validated["consumerBundle"]["manifestSha256"]
    if prepared is not None:
        journal["staging"] = str(prepared["staging"])
        journal["stagingIdentity"] = prepared["dirIdentity"]
    if setup is None:
        # The selected app ends at the stable command's own runtime. Older
        # saved journals still describe a pointer rebind.
        journal["settlesAtBootstrap"] = True
    if setup is not None:
        journal["setup"] = setup
        journal["setupTask"] = setup_task
        baseline = journal["setupBaseline"] = selected["setupBaseline"]
        # Setup already owns a stopped installation. Finish its observations
        # before the one final full scan, then recheck the cheap witnesses.
        # A changed baseline must not leave an unfinished recovery journal.
        await stopped()
        from .windows_consumer_payload import repair_snapshot
        if repair_snapshot(root / "host", expected_sha256=baseline["manifestSha256"]) != baseline["snapshot"]:
            raise ValueError("The installation changed while Setup checked the update.")
        again = select()
        if (again["action"] != "refresh" or again["new"] != selected["new"] or again["old"] != old
                or _current(pointer) != _saved_pointer(journal)):
            raise Refused("The installation changed while Amplifier stopped.")
    # Everything that a rollback needs is saved before the first live effect.
    # If this process is ended, the next run puts the previous state back from it.
    if replace_completed is not None and _current(_services(home) / JOURNAL) != replace_completed:
        raise Refused("The previous repair result changed before the new repair began.")
    _write(home, _services(home) / JOURNAL, json.dumps(journal))
    if prepared is not None:
        # Ownership of staging now lives in JOURNAL; drop PREPARE best-effort.
        _clear_prepare(home, expected_staging=prepared["staging"])
    if request is not None:
        _automatic_record(home, request, state="stopped", stoppedApp=True, previous=str(previous))
    state = {"step": "stopping Amplifier"}
    stop_started = None
    stop_to_start = None
    stop_to_ready = None

    try:
        if setup is None:
            stop_started = time.monotonic()
            if journal["wasRunning"]:
                await asyncio.to_thread(service.stop)
            await stopped()
            # Decide again with the app stopped: an update could have finished meanwhile.
            state["step"] = "checking again after the stop"
            again = select() if select is not None else (
                plan(service, home, verify_files=False) if prepared is not None else plan(service, home)
            )
            if (again["action"] != "refresh" or again["new"] != selected["new"] or again["old"] != old
                    or _current(pointer) != _saved_pointer(journal)
                    or (prepared is not None and not _selection_matches_prepared(again, prepared, home=home, root=root))):
                raise Refused("The installation changed while Amplifier stopped.")
        state["step"] = "copying the release file"
        if selected.get("packaged"):
            payload_selected = {**selected, "_prepared": prepared} if prepared is not None else selected
            await _refresh_payload(service, home, payload_selected, previous, root, receipts, process, stopped, state)
        elif wheel.exists():
            if _sha(wheel) != selected["source"]["sha256"]:
                raise ValueError("Another file has the release file's name.")
        else:
            # The first change in the installation folder itself.
            await _settled(_copy, selected["source"]["path"], wheel)
        if not selected.get("packaged"):
            await _refresh_wheel(service, home, selected, previous, root, receipts, process, stopped, state, wheel)
        before_start = None
        if setup is None:
            state["step"] = "starting Amplifier"
            before_start = _desktop_filetime()
            await asyncio.to_thread(service.start)
            if stop_started is not None:
                stop_to_start = round(time.monotonic() - stop_started, 3)
            # A first start of new files can be slow: one more wait while the task still runs.
            if not (await service.ready(wait) or (await asyncio.to_thread(service.running)
                                                  and await service.ready(wait))):
                raise RuntimeError("The app did not become ready with the new launcher.")
            if stop_started is not None:
                stop_to_ready = round(time.monotonic() - stop_started, 3)
        else:
            await stopped()
        state["step"] = "recording the result"
        _write(home, _services(home) / JOURNAL, json.dumps({**journal, "done": True, "result": "refreshed"}))
    except BaseException as error:
        result = await _undo(service, home, journal, wait)
        if request is None:
            _record(home, {"result": result["state"], "step": state["step"], "errorType": type(error).__name__,
                           "from": facts["launcher"], "to": facts["app"]})
        if not isinstance(error, Exception):
            raise
        return {"ok": False, "action": "refresh", **facts, "step": state["step"],
                "errorType": type(error).__name__, **result,
                "message": (str(error) + " " if isinstance(error, Refused) else
                            f"The launcher refresh did not finish. It stopped at this step: {state['step']}. ")
                           + result["message"]}
    timing = {}
    if stop_to_start is not None:
        timing["stopToStartSeconds"] = stop_to_start
    if stop_to_ready is not None:
        timing["stopToReadySeconds"] = stop_to_ready
    try:
        if request is not None:
            # Same-version dependency replacements can keep identical app
            # metadata. Save their actual result before discarding rollback
            # evidence; a restarted helper must not infer it from the version.
            _automatic_record(home, request, state="settled", result="refreshed",
                              previous=str(previous), prepared=False, **timing)
        _retain_for_cleanup(home, previous, proof=journal.get("setupBaseline"))
    except (OSError, ValueError, TypeError):
        # The completed journal still names this owned backup. Its failure
        # to join the cleanup list cannot undo a verified replacement.
        pass
    else:
        if setup is None:
            _retire(home)
    fresh = {"version": selected["new"]["version"], "revision": selected["new"]["revision"]}
    if request is None:
        _record(home, {"result": "refreshed", "from": facts["launcher"], "to": fresh,
                       "previous": str(previous), **timing})
    if setup is not None:
        return {"ok": True, "changed": True, "committed": True, "action": "refresh", **fresh,
                "previousLauncher": str(previous), "state": "refreshed", "dataPreserved": True,
                "started": False, "running": False, "ready": False, "stopPreserved": True,
                "message": "Amplifier was updated and remains stopped. Your chats and settings were kept. "
                           "Open Amplifier from the Start menu when you are ready."}
    recycle = await asyncio.to_thread(_notify_desktop_ready, root, created_before=before_start)
    return {"ok": True, "changed": True, "action": "refresh", "launcher": fresh, "app": fresh,
            "previousLauncher": str(previous), "state": "refreshed", "running": True, "ready": True,
            **timing,
            **({"desktopRecycle": recycle} if recycle is not None else {}),
            "message": "The launcher was updated and Amplifier is ready."}


async def _refresh_payload(service, home, selected, previous, root, receipts, process, stopped, state):
    """Replace a complete payload inside the existing refresh transaction."""
    from . import application_generations as generations
    from .consumer_bundles import manifest_digest, stage_bundle
    from .consumer_runtime import load_runtime
    from .windows_consumer_payload import build_qualification_proof, qualification
    prefix, validated = Path(service.launcher), selected["validated"]
    delivery = validated["consumerBundle"]
    prepared = selected.get("_prepared")
    await stopped()
    # External Setup and the ordinary refresh share this last pre-swap check.
    # Ending a worker process does not release its saved continuation.
    from .execution_suspension import require_package_unused
    require_package_unused(home, prefix.parent)
    if selected.get("setup"):
        # Setup replaces the baseline, not an active generation. The existing
        # pointer owner retains the old selection for exact rollback.
        generations.retire_for_adoption(home, selected["pointer"],
                                       selected["old"]["identity"])
    if prepared is not None:
        staging = Path(prepared["staging"])
        if _directory_identity(staging, owned_root=root) != prepared["dirIdentity"]:
            raise ValueError("The staged launcher directory changed before swap.")
        state["step"] = "keeping the previous launcher"
        await _move(prefix.parent, previous)
        await stopped()
        state["step"] = "activating the staged host"
        await _move(staging, prefix.parent)
        if _directory_identity(prefix.parent, owned_root=root) != prepared["dirIdentity"]:
            raise ValueError("The activated launcher directory identity changed.")
        if manifest_digest(prefix.parent) != delivery["manifestSha256"]:
            raise ValueError("The activated launcher manifest differs from the selected release.")
        state["step"] = "checking the new launcher"
        fresh = launcher_facts(prefix)
        if (fresh["revision"] != selected["new"]["revision"] or fresh["version"] != selected["new"]["version"]
                or fresh["identity"]["digest"] != prepared["installationDigest"]):
            raise ValueError("The complete launcher identity is not the expected one.")
        await stopped()
        state["step"] = "updating setup's records"
        receipt = json.loads(receipts["consumer-install.json"])
        receipt.update(version=selected["new"]["version"], revision=selected["new"]["revision"], delivery=delivery)
        await _settled(_write, root, root / "consumer-install.json", json.dumps(receipt))
        proof = build_qualification_proof(root, receipt, prepared["qualification"], installation=fresh["identity"])
        await _settled(_write, root, root / "consumer-qualified.json", json.dumps(proof))
        qualified = qualification(root)["qualification"]
        if qualified["componentDigest"] != validated["componentDigest"]:
            raise ValueError("The complete launcher's packages differ from the active app.")
    else:
        state["step"] = "keeping the previous launcher"
        await _move(prefix.parent, previous)
        await stopped()
        state["step"] = "copying the complete host"
        await _settled(lambda: stage_bundle(selected["source"], prefix.parent,
            expected_sha256=delivery["manifestSha256"], target=delivery["target"]))
        runtime = load_runtime(prefix.parent, expected_sha256=delivery["manifestSha256"])
        state["step"] = "checking the new launcher"
        fresh = launcher_facts(prefix)
        if fresh["revision"] != selected["new"]["revision"] or fresh["version"] != selected["new"]["version"]:
            raise ValueError("The complete launcher identity is not the expected one.")
        await stopped()
        state["step"] = "updating setup's records"
        receipt = json.loads(receipts["consumer-install.json"])
        receipt.update(version=selected["new"]["version"], revision=selected["new"]["revision"], delivery=delivery)
        await _settled(_write, root, root / "consumer-install.json", json.dumps(receipt))
        await process(runtime.python, "-B", "-I", "-m", "amplifier_web.windows_consumer", "--root", str(root),
                      "--audit", env={**os.environ, **runtime.environment()}, timeout=AUDIT_TIMEOUT)
        # The installed audit owns package probes, the final inventory check and
        # their receipt. Compare its bound result inside this rollback transaction.
        qualified = qualification(root)["qualification"]
        if qualified["componentDigest"] != validated["componentDigest"]:
            raise ValueError("The complete launcher's packages differ from the active app.")
    if selected.get("setup"):
        await stopped()
        if _current(home / "updates/application-active.json") is not None:
            raise generations.BindingChanged("The application selection changed during Setup.")
        return
    await stopped()
    state["step"] = "selecting the complete installed app"
    # The newly audited payload already contains the app and its complete
    # graph. Starting the same version from staging would keep two full copies
    # indefinitely and make another bootstrap refresh part of every launch.
    generations.settle_at_bootstrap(home, selected["target"],
                                   selected["old"]["identity"], fresh["identity"])


async def _refresh_wheel(service, home, selected, previous, root, receipts, process, stopped, state, wheel):
    from . import app_component_graph as components, application_generations as generations
    from .app_updates import PROBE, install_requirement
    from .update_diagnostics import probe_record
    prefix, target, validated = Path(service.launcher), selected["target"], selected["validated"]
    old = selected["old"]
    artifact = {**{key: selected["source"][key] for key in ("url", "sha256")}, "path": str(wheel)}
    state["step"] = "keeping the previous launcher"
    await stopped()
    await _move(prefix, previous)
    state["step"] = "installing the launcher"
    from .reset import repository_environment
    environment = repository_environment({
        **os.environ, "PATH": service.tool_path, **service.launch_roots,
        "AMPLIFIER_GITHUB_ACCESS": service.github_access})
    environment.update(UV_TOOL_DIR=str(prefix.parent), UV_TOOL_BIN_DIR=str(selected["bin"]),
                       UV_NO_CONFIG="1", UV_NO_PROGRESS="1", UV_NO_BUILD_PACKAGE="amplifier-core")
    await process(selected["uv"], "tool", "install", "--force", "--python", str(selected["python"]),
                  "--link-mode", "copy", "--overrides", str(selected["requirements"]),
                  "--with-requirements", str(selected["requirements"]),
                  install_requirement(selected["new"]["revision"], selected["extras"], artifact),
                  env=environment, timeout=900)
    state["step"] = "checking the new launcher"
    python = _python(prefix)
    if not python.is_file() or not _python(prefix, windowless=True).is_file():
        raise ValueError("The new launcher has no Python entry.")
    probe = probe_record(await process(python, "-B", "-I", "-c", PROBE, env=environment, timeout=120))
    if not probe or probe.get("ok") is not True or probe.get("version") != selected["new"]["version"]:
        raise ValueError("The new launcher does not start as the expected version.")
    if await components.read_graph(process, python, artifact=artifact) != selected["graph"]:
        raise ValueError("The new launcher's packages differ from the app's packages.")
    fresh = launcher_facts(prefix)
    if fresh["revision"] != selected["new"]["revision"] or fresh["version"] != selected["new"]["version"]:
        raise ValueError("The new launcher identity is not the expected one.")
    if root is not None:
        state["step"] = "updating setup's records"
        receipt = json.loads(receipts["consumer-install.json"])
        receipt.update(version=selected["new"]["version"], revision=selected["new"]["revision"],
                       artifact=artifact, graph=selected["graph"])
        await _settled(_write, root, root / "consumer-install.json", json.dumps(receipt))
        await process(python, "-I", "-B", "-m", "amplifier_web.windows_consumer", "--root", str(root),
                      "--audit", env=environment, timeout=AUDIT_TIMEOUT)
    state["step"] = "selecting the complete installed app"
    await stopped()
    generations.settle_at_bootstrap(home, target, old["identity"], fresh["identity"])


def _current(path):
    return path.read_bytes() if path.is_file() else None


def _saved_pointer(journal):
    return None if journal["pointer"] is None else base64.b64decode(journal["pointer"], validate=True)


def _digest(path):
    return _sha(path) if Path(path).is_file() else None


def _restore_entries(prefix, entries, added):
    """The start programs are copies of the launcher's own; take them from the restored launcher."""
    known = {os.path.normcase(name) for name in entries}
    for name, digest in entries.items():
        path = Path(name)
        source = _python(prefix).parent / path.name
        if _digest(path) != digest and source.is_file() and _digest(path) != _digest(source):
            shutil.copyfile(source, path)
    for path in added:
        if os.path.normcase(str(path)) not in known:
            Path(path).unlink(missing_ok=True)


def _entries_restored(prefix, entries):
    """Each start program has its saved bytes, or is a copy of the launcher's own."""
    for name, digest in entries.items():
        now = _digest(name)
        if now != digest and (now is None or now != _digest(_python(prefix).parent / Path(name).name)):
            return False
    return True


def _unused_recorded(home, unused):
    """This transaction's failed copy has been handed to the retention owner."""
    kept = read_json(home, KEPT) or {}
    proofs, paths = kept.get("proofs", {}), kept.get("paths", [])
    if not isinstance(proofs, dict) or not isinstance(paths, list):
        return False
    proof = proofs.get(str(unused))
    return (kept.get("schema") == 1 and str(unused) in paths
            and isinstance(proof, dict) and proof.get("kind") == "unused-launcher")


def _unused_proof(unused, journal):
    """Prove the complete failed copy before transferring disposal ownership."""
    if journal.get("packaged"):
        from .consumer_bundles import validate_bundle
        from .windows_consumer_payload import repair_snapshot, target
        digest = journal.get("replacementManifestSha256")
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("The failed replacement has no selected manifest proof.")
        validate_bundle(unused, expected_sha256=digest, target=target())
        return {"kind": "unused-launcher", "manifestSha256": digest,
                "snapshot": repair_snapshot(unused, expected_sha256=digest)}
    from .runtime_environment_retention import inspect_environment
    inspect_environment(unused, windows_interpreters=os.name == "nt")
    facts = launcher_facts(unused)
    if any(facts[key] != journal["to"][key] for key in ("version", "revision")):
        raise ValueError("The failed replacement identity changed.")
    return {"kind": "unused-launcher", "installation": facts["identity"]}


def _pending(home, journal, *, unused=True):
    """Whether anything that a rollback puts back still differs. Read from the disk only.

    This is the one gate for "the previous state is back": the saved record is
    removed only when it returns False. It never trusts that an earlier
    rollback finished because one of its steps did. The launch record counts by
    its launcher binding: an app update that finished meanwhile under the
    previous launcher is not this refresh's change.
    """
    from . import application_generations as generations
    home, prefix = Path(home), Path(journal["prefix"])
    root = Path(journal["root"]) if journal.get("root") else None
    try:
        unused_path = Path(journal["unused"])
        if (Path(journal["previous"]).exists()
                or (unused and unused_path.exists() and not _unused_recorded(home, unused_path))):
            return True
        for name, text in (journal.get("consumer") or {}).items():
            if _current(root / name) != (None if text is None else base64.b64decode(text)):
                return True
        if journal.get("packaged") is True:
            from .windows_consumer_payload import runtime, qualification, repair_snapshot
            baseline = journal.get("setupBaseline")
            if journal.get("setup") and baseline is not None:
                if repair_snapshot(root / "host", expected_sha256=baseline["manifestSha256"]) != baseline["snapshot"]:
                    return True
            else:
                runtime(root)
            qualification(root)
        if journal.get("setup"):
            return (generations.bootstrap_identity(prefix) != journal["old"]
                    or _current(home / "updates/application-active.json") != _saved_pointer(journal))
        target = generations.active(home)
        return (generations.bootstrap_identity(prefix) != journal["old"] or target is None
                or target["bootstrap"] != journal["old"]
                or not _entries_restored(prefix, journal["entries"]))
    except (OSError, ValueError, KeyError, TypeError):
        return True


async def _undo(service, home, journal, wait, *, earlier=False):
    """Put back what a refresh changed, from its saved record and what is on disk now.

    Every step looks at the actual state first, so it can run again after it
    was itself ended. The saved record is removed only when the disk shows the
    previous state again.
    """
    from . import application_generations as generations
    home = Path(home)
    prefix, previous, unused = Path(journal["prefix"]), Path(journal["previous"]), Path(journal["unused"])
    root = Path(journal["root"]) if journal.get("root") else None
    storage = prefix.parent if journal.get("packaged") is True else prefix
    saved = _saved_pointer(journal)
    receipts = {name: None if text is None else base64.b64decode(text)
                for name, text in (journal.get("consumer") or {}).items()}
    was_running, problems, leftover, conflict = bool(journal.get("wasRunning")), [], None, False
    changed = _pending(home, journal)
    if changed:
        try:
            # Whatever runs now runs from a launcher that is about to be replaced.
            if await asyncio.to_thread(service.running):
                await asyncio.to_thread(service.stop)
            if await asyncio.to_thread(service.running):
                raise RuntimeError("still running")
        except Exception:
            problems.append("the app could not be stopped")
        if not problems:
            try:
                # First, and only over this refresh's own change: a record that
                # changed in another way belongs to a later update.
                if journal.get("setup") or journal.get("settlesAtBootstrap"):
                    if _current(home / "updates/application-active.json") not in (None, saved):
                        raise generations.BindingChanged("The application selection changed after replacement.")
                else:
                    generations.restore_binding(home, saved)
            except generations.BindingChanged:
                conflict = True
                problems.append("the app's launch record was changed by something else")
            except Exception:
                problems.append("the app's launch record could not be put back")
        if not problems:
            try:
                for name, raw in receipts.items():
                    if raw is None:
                        await _settled((root / name).unlink, True)
                    elif _current(root / name) != raw:
                        await _settled(_write, root, root / name, raw)
                if previous.exists():
                    if storage.exists():
                        await _move(storage, unused)
                    await _move(previous, storage)
                if journal.get("setup") or journal.get("settlesAtBootstrap"):
                    generations.restore_after_adoption(home, saved, journal["old"])
                # The new launcher is set aside now, by this run or by an earlier
                # rollback that was ended. Its record names the start programs it added.
                await _settled(_restore_entries, prefix, journal["entries"],
                               _entry_points(unused) if unused.exists() and not journal.get("packaged") else [])
            except Exception:
                problems.append("the previous launcher could not be put back")
        if not problems and _pending(home, journal, unused=False):
            problems.append("the previous launcher could not be put back")
        # The set-aside new launcher goes only after the disk shows the previous
        # state: until then its record is the list of start programs to remove.
        if not problems and unused.exists():
            expected_staging_id = journal.get("stagingIdentity")
            if (expected_staging_id is not None and root is not None
                    and not _staging_matches_identity(unused, root, expected_staging_id)):
                # The directory moved aside from `host` does not match our recorded
                # staging identity (e.g. post-rename substitution). Preserve it untouched.
                leftover = unused
            else:
                try:
                    proof = await asyncio.to_thread(_unused_proof, unused, journal)
                except (OSError, ValueError, KeyError, TypeError):
                    # An incomplete install still belongs to this transaction.
                    # If immediate removal cannot finish, retain its identity but
                    # give future retention no authority to guess its contents.
                    leftover = await _discard(unused)
                    proof = {"kind": "unused-launcher", "unverified": True}
                if unused.exists():
                    try:
                        _retain_for_cleanup(home, unused, proof=proof)
                    except Exception:
                        problems.append("the unused installation cleanup could not be recorded")
    if problems:
        running, ready = await _observe(service, min(wait, 10))
        return {"rolledBack": False, "state": "rollback-incomplete", "changed": True, "settled": False,
                "running": running, "ready": ready,
                "message": "The previous state could not be restored: " + "; ".join(problems) + ". "
                           + _state_text(running, ready)
                           + (f" The previous launcher is in {previous}." if previous.exists() else "")
                           + (" The app updated itself after the new launcher was installed, so the launcher "
                              "cannot be put back. If Amplifier works, the new launcher can stay: delete the file "
                              f"{_services(home) / JOURNAL} to end this refresh." if conflict else
                              " Run this command again with --recover. It changes only what this refresh changed.")}
    if journal.get("wheel"):
        try:
            Path(journal["wheel"]).unlink(missing_ok=True)
        except OSError:
            pass
    staging_raw = journal.get("staging")
    staging_identity = journal.get("stagingIdentity")
    has_staging = (
        not journal.get("setup")
        and isinstance(staging_raw, str)
        and staging_identity is not None
        and root is not None
    )
    defer_retire = False
    if has_staging and Path(staging_raw).exists():
        # Durably transfer staging ownership back to PREPARE before retiring JOURNAL
        # so an interruption before post-restart disposal stays recoverable via --recover.
        # If transferring ownership fails, retain JOURNAL until disposal completes.
        try:
            write_json(home, PREPARE, {
                "schema": 1,
                "staging": staging_raw,
                "manifestSha256": journal.get("replacementManifestSha256"),
                "dirIdentity": staging_identity,
            })
        except (OSError, ValueError):
            defer_retire = True
    if not journal.get("setup") and not defer_retire:
        _retire(home)
    # The previous state is confirmed on disk. Now the app's own running state.
    restarted = False
    before_start = None
    running, ready = await _observe(service, wait if was_running else min(wait, 10))
    if was_running and running is not None and not (running and ready):
        # A stop that was asked for and not confirmed can still take effect.
        try:
            if not await asyncio.to_thread(service.running):
                before_start = _desktop_filetime()
                await asyncio.to_thread(service.start)
                restarted = True
                running, ready = await _observe(service, wait)
        except Exception:
            running, ready = None, None
    # Dispose any unpromoted pre-stop staging directory AFTER restoring the running
    # app (or without stopping a healthy service when nothing changed).
    if has_staging:
        staging_leftover = await _dispose_staging(
            home, root, Path(staging_raw), dir_identity=staging_identity,
            manifest_sha256=journal.get("replacementManifestSha256"),
            retain_complete=False, reserved=(previous, unused, storage),
        )
        if leftover is None and staging_leftover is not None:
            leftover = staging_leftover
        _clear_prepare(home, expected_staging=staging_raw)
        if defer_retire and not Path(staging_raw).exists():
            _retire(home)
    settled = bool(running and ready) if was_running else running is not None
    if journal.get("setup"):
        # This exact durable record also authorizes native Setup's later stage
        # cleanup. Keep it until cleanup, and never mark uncertainty as done.
        settled = running is False and not _pending(home, journal)
        if settled:
            write_json(home, JOURNAL, {**journal, "done": True,
                       "result": "rolled-back" if changed else "unchanged"})
    if not was_running and running is False:
        text = "Amplifier was not running before and is not running now."
    else:
        text = _state_text(running, ready)
        if running is False:
            text += " Open Amplifier from the Start menu, or sign out of Windows and sign in again."
        elif running and not ready:
            text += " Wait a minute, then open Amplifier."
    if not journal.get("setup") and restarted and running and ready:
        await asyncio.to_thread(_notify_desktop_ready_for_home, home, service.launcher, created_before=before_start)
    return {"rolledBack": changed, "state": "rolled-back" if changed else "unchanged", "changed": False,
            "settled": settled, "running": running, "ready": ready,
            "message": ("The previous launcher is back. " if changed else
                        "The previous launcher is in place. " if earlier else "Nothing was changed. ") + text
                       + (f" You can delete this unused folder: {leftover}" if leftover else "")}


def _desktop_filetime():
    try:
        from . import windows_consumer_desktop as desktop
        return desktop.current_filetime()
    except Exception:
        return None


def _notify_desktop_ready(root, *, created_before=None):
    """Best-effort post-readiness background activation for the installed desktop tray.

    Must never raise ordinary exceptions or affect a committed refresh/rollback.
    """
    if root is None:
        return None
    stats = {}
    try:
        from . import windows_consumer_desktop as desktop
        launched = bool(desktop.launch(
            root, background=True, recycle_headless=True,
            created_before=created_before, stats=stats,
        ))
        return {"launched": launched, **stats}
    except Exception:
        return None


def _notify_desktop_ready_for_home(home, launcher, *, created_before=None):
    """Resolve the consumer root best-effort and notify the desktop tray if applicable."""
    try:
        root = _consumer(home, Path(launcher))
    except Exception:
        return None
    return _notify_desktop_ready(root, created_before=created_before)


def _retire_task(home):
    try:
        from .windows_launcher_task import retire_task
        retire_task(home)
    except Exception:
        pass  # The next trigger can try again.


def _open_request(home, request_id, registration):
    value = read_json(home, REQUEST)
    return value if (value and value.get("id") == request_id and value.get("status") == "open"
                     and value.get("registration") == registration) else None


def _automatic_record(home, request, **changes):
    """Merge only this request's record. A later state must not forget a stop."""
    record = read_json(home, RECORD)
    new = record is None or record.get("request") != request["id"]
    if new:
        record = {"schema": 1, "request": request["id"], "state": "ready", "result": None,
                  "step": None, "errorType": None, "run": None, "stoppedApp": False,
                  "attempts": 0, "lastAttempt": None, "from": {}, "to": {
                      key: request["target"][key] for key in ("version", "revision")}, "previous": None}
    if not new and all(record.get(key) == value for key, value in changes.items()):
        return record  # Polling the same host needs no new private write.
    stopped = record.get("stoppedApp", False)
    record.update(changes)
    record.update(at=time.time(), stoppedApp=bool(stopped or record["stoppedApp"]))
    write_json(home, RECORD, record)
    return record


def _matches_request(selected, request):
    target = selected.get("target") or {}
    if (selected["action"] != "refresh" or selected["old"]["identity"] != request["launcher"]
            or any(target.get(key) != request["target"].get(key) for key in ("generation", "revision"))):
        raise Refused("The launcher or the active app version changed. The refresh did not start.")


class _HeldService:
    """Every automatic stop needs the hold of the exact host that it stops."""

    def __init__(self, service, home, request, stop_wait, poll=5.0):
        self.service, self.home, self.request, self.stop_wait = service, home, request, stop_wait
        self.poll = poll

    def __getattr__(self, name):
        return getattr(self.service, name)

    def stop(self):
        deadline = time.monotonic() + self.stop_wait
        while self.service.running():
            run = self.service.run()
            request = _open_request(self.home, self.request["id"], self.service.registration)
            if run is not None and request and request.get("hold") == run:
                if self.service.handoff_in_flight():
                    raise NoHold("An app update is still finishing. No stop was sent.")
                self.service.stop_exact(run)
                return
            _automatic_record(self.home, self.request, state="ready", run=run)
            left = deadline - time.monotonic()
            if left <= 0:
                raise NoHold("No running host gave permission for this stop.")
            time.sleep(min(self.poll, left))


async def _recovery_hold(service, home, request, recover_wait, poll):
    deadline = time.monotonic() + recover_wait
    while service.running():
        run = service.run()
        current = _open_request(home, request["id"], service.registration)
        if run is not None and current and current.get("hold") == run:
            return True
        _automatic_record(home, request, state="ready", run=run)
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        await asyncio.sleep(min(poll, left))
    return True


async def _recover_automatic(service, home, request, journal, record, wait, recover_wait, poll):
    attempts, last = (record or {}).get("attempts", 0), (record or {}).get("lastAttempt")
    if attempts >= 6 and last is not None and time.time() - last < 3600:
        return record
    if _pending(home, journal) and service.running():
        if not await _recovery_hold(service, home, request, recover_wait, poll):
            return read_json(home, RECORD)
    _automatic_record(home, request, attempts=attempts + 1, lastAttempt=time.time(),
                      **{"from": journal.get("from", {}), "to": journal.get("to", {})})
    result = await _undo(service, home, journal, wait, earlier=True)
    if result["state"] == "rollback-incomplete":
        return _automatic_record(home, request, state="waiting")
    if journal.get("wasRunning") and not service.running():
        return _automatic_record(home, request, state="waiting", stoppedApp=True)
    return _automatic_record(home, request, state="settled", result="rolled-back")


async def _settle_automatic(service, home, request, record, wait):
    from .application_generations import bootstrap_identity
    if record.get("state") == "preparing" or record.get("prepared"):
        store = Path(service.launcher).parent.parent
        await _sweep_abandoned_staging(home, store)
    completed = read_json(home, JOURNAL) or {}
    confirmed = (completed.get("done") is True and completed.get("result") == "refreshed"
                 and completed.get("registration") == service.registration
                 and completed.get("request") == request["id"])
    result = ("refreshed" if confirmed or bootstrap_identity(service.launcher) != request["launcher"] else
              "rolled-back" if record["state"] in {"stopped", "waiting"} else "withdrawn")
    ready = False
    before_start = None
    if record.get("stoppedApp") and not service.running():
        try:
            before_start = _desktop_filetime()
            await asyncio.to_thread(service.start)
            ready = bool(await service.ready(wait))
        except Exception as error:
            return _automatic_record(home, request, state="waiting", errorType=type(error).__name__)
        if not service.running():
            return _automatic_record(home, request, state="waiting")
    settled = _automatic_record(home, request, state="settled", result=result, prepared=False)
    if ready:
        recycle = await asyncio.to_thread(
            _notify_desktop_ready_for_home, home, service.launcher, created_before=before_start,
        )
        if recycle is not None:
            try:
                settled = _automatic_record(home, request, desktopRecycle=recycle)
            except Exception:
                pass
    return settled


async def _first_automatic(service, home, request, wait, process, hold_wait, poll, *,
                           started_at=None, task_budget=None, swap_budget=MIN_SWAP_BUDGET):
    from .windows_launcher_task import TASK_TIME_BUDGET_SECONDS
    if started_at is None:
        started_at = time.monotonic()
    if task_budget is None:
        task_budget = TASK_TIME_BUDGET_SECONDS
    try:
        selected = plan(service, home)
        _matches_request(selected, request)
    except Refused as error:
        return _automatic_record(home, request, state="settled", result="refused",
                                 errorType=type(error).__name__)
    run = service.run()
    if not service.running() or run is None:
        return _automatic_record(home, request, state="settled", result="withdrawn")
    from_facts = {key: selected["old"][key] for key in ("version", "revision")}
    prepared = None
    root = _consumer(home, Path(service.launcher))
    owned_prepared = False
    try:
        if selected.get("packaged"):
            _automatic_record(home, request, state="preparing", run=run, prepared=False,
                              **{"from": from_facts})
            receipts = {name: (root / name).read_bytes() if (root / name).is_file() else None
                        for name in RECEIPTS} if root is not None else {}
            prep_state = {"step": "preparing the update"}
            try:
                prepared = await _prepare_packaged(service, home, selected, root, receipts, process, prep_state)
                owned_prepared = True
            except Exception as error:
                return _automatic_record(home, request, state="settled", result="refused",
                                         step=prep_state["step"], errorType=type(error).__name__,
                                         prepared=False)
            remaining = task_budget - (time.monotonic() - started_at)
            if remaining < swap_budget:
                # Preparation itself exhausted the task budget: record a counted failure
                # so slow hardware does not loop on full 47k-file copies every 5 minutes.
                return _automatic_record(home, request, state="settled", result="not-started",
                                         step="preparing the update", prepared=False)
            current = _open_request(home, request["id"], service.registration)
            if current is None or service.run() != run:
                return _automatic_record(home, request, state="settled", result="withdrawn", prepared=False)
            _automatic_record(home, request, state="ready", run=run, prepared=True,
                              **{"from": from_facts})
            budget_hold = max(0.0, task_budget - (time.monotonic() - started_at) - swap_budget)
            effective_hold_wait = budget_hold if hold_wait is None else min(hold_wait, budget_hold)
        else:
            _automatic_record(home, request, state="ready", run=run, **{"from": from_facts})
            effective_hold_wait = 300 if hold_wait is None else hold_wait
        deadline = time.monotonic() + effective_hold_wait
        while True:
            current = _open_request(home, request["id"], service.registration)
            if current is None or service.run() != run:
                return _automatic_record(home, request, state="settled", result="withdrawn", prepared=False)
            if current.get("hold") == run:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                if prepared is not None:
                    return _automatic_record(home, request, state="settled", result="withdrawn", prepared=False)
                return _automatic_record(home, request, state="settled", result="not-started")
            await asyncio.sleep(min(poll, left))
        if service.run() != run or service.handoff_in_flight():
            return _automatic_record(home, request, state="settled", result="withdrawn", prepared=False)
        if prepared is not None and task_budget - (time.monotonic() - started_at) < swap_budget:
            return _automatic_record(home, request, state="settled", result="withdrawn", prepared=False)
        try:
            result = await _run(service, home, wait, process, request=request, prepared=prepared)
            owned_prepared = False
        except Refused as error:
            return _automatic_record(home, request, state="settled", result="refused",
                                     errorType=type(error).__name__, prepared=False)
    finally:
        if owned_prepared and prepared is not None and root is not None:
            await _dispose_staging(
                home, root, prepared["staging"], dir_identity=prepared["dirIdentity"],
                manifest_sha256=prepared["manifestSha256"], retain_complete=False,
            )
            _clear_prepare(home, expected_staging=prepared["staging"])
    if result["state"] == "refreshed":
        timing = {k: result[k] for k in ("stopToStartSeconds", "stopToReadySeconds", "desktopRecycle") if k in result}
        return _automatic_record(home, request, state="settled", result="refreshed",
                                 previous=result["previousLauncher"], prepared=False, **timing)
    details = {key: result.get(key) for key in ("step", "errorType")}
    if result["state"] == "rollback-incomplete" or not service.running():
        return _automatic_record(home, request, state="waiting", prepared=False, **details)
    return _automatic_record(home, request, state="settled",
                             result="rolled-back" if result["rolledBack"] else "refused",
                             prepared=False, **details)


def _retain_for_cleanup(home, previous, *, proof=None):
    """Give the existing maintenance owner this transaction's obsolete copy.

    No files are removed here: the helper can still be using a staged runtime,
    and maintenance owns the process, saved-source and pending-operation checks.
    A successful refresh has no permanently protected previous app version.
    """
    kept = read_json(home, KEPT) or {"schema": 1, "paths": []}
    if (kept.get("schema") != 1 or not isinstance(kept.get("paths"), list)
            or not all(isinstance(value, str) for value in kept["paths"])):
        raise ValueError("The previous application cleanup record is invalid.")
    proofs = kept.get("proofs", {})
    if not isinstance(proofs, dict) or any(key not in kept["paths"] for key in proofs):
        raise ValueError("The previous application cleanup proofs are invalid.")
    if proof is not None:
        if str(previous) in proofs and proofs[str(previous)] != proof:
            raise ValueError("The previous application cleanup proof changed.")
        proofs = {**proofs, str(previous): proof}
    write_json(home, KEPT, {"schema": 1,
                           "paths": list(dict.fromkeys([*kept["paths"], str(previous)])),
                           **({"proofs": proofs} if proofs else {})})


async def automatic(home, request_id, *, service, wait=180, process=None,
                    hold_wait=None, recover_wait=600, stop_wait=90, poll=5.0,
                    task_budget=None, swap_budget=MIN_SWAP_BUDGET):
    """Run or recover one host request, with all decisions under the refresh lock.

    Each look at the app is a Task Scheduler query, and that is a PowerShell
    process. A wait can last 10 minutes: one look in 5 seconds, not one a second.
    """
    started_at = time.monotonic()
    home, deadline = Path(home), started_at + 15
    result = {}
    while True:
        with try_lock(home) as held:
            if held:
                saved = read_json(home, JOURNAL)
                if saved and saved.get("setup") and saved.get("done") is True:
                    return {}  # Setup still owns cleanup; never replace its authority.
                request = read_json(home, REQUEST)
                if not request or request.get("id") != request_id or request.get("status") != "open":
                    await _sweep_abandoned_staging(home, Path(service.launcher).parent.parent)
                    return {}
                if request.get("registration") != service.registration:
                    _retire_task(home)
                    return {}
                try:
                    _outside(service)
                except Refused as error:
                    # Only a new, unchanged request with no earlier work can
                    # settle as a pre-effect refusal. Recovery/terminal records
                    # remain authoritative, including unknown prior effects.
                    current = read_json(home, REQUEST)
                    prior = read_json(home, RECORD)
                    if (current == request and current.get("status") == "open"
                            and current.get("registration") == service.registration
                            and unfinished(home) is None
                            and (prior is None or prior.get("request") != request_id)):
                        _automatic_record(home, request, state="settled", result="refused",
                                          step="checking refresh custody", errorType=type(error).__name__,
                                          preflightFailure=_custody_failure(error))
                    raise  # Preserve the helper's failure exit, without a dialog.
                if journal_kind(home, service.registration) == "stale":
                    set_stale_aside(home)
                journal, record = unfinished(home), read_json(home, RECORD)
                if record and record.get("request") != request_id:
                    record = None
                if journal and journal.get("request") != request_id:
                    if record is None:
                        return _automatic_record(home, request, state="settled", result="refused",
                                                 step="an unfinished manual refresh")
                    return record
                guarded = _HeldService(service, home, request, stop_wait, poll)
                if journal:
                    result = await _recover_automatic(guarded, home, request, journal, record,
                                                      wait, recover_wait, poll)
                elif record is not None:
                    if record.get("state") == "settled":
                        return record
                    result = await _settle_automatic(guarded, home, request, record, wait)
                else:
                    result = await _first_automatic(
                        guarded, home, request, wait, process, hold_wait, poll,
                        started_at=started_at, task_budget=task_budget, swap_budget=swap_budget,
                    )
                break
        left = deadline - time.monotonic()
        if left <= 0:
            return {}
        # The lock is a file: a try costs nothing. Only a look at the app is slow.
        await asyncio.sleep(min(poll, 1.0, left))
    return result


MAX_START_SECONDS = 180


def _custody_failure(error):
    """Finite private diagnostic facts, never paths or exception messages."""
    value = {"operation": "outside-check"}
    facts = getattr(error, "ancestry", None)
    if isinstance(facts, dict):
        if facts.get("operation") in {
            "host-descendant", "launcher-python", "reading-host", "opening-host", "matching-host",
            "opening-caller", "checking-ancestor", "querying-parent", "opening-parent", "checking-parent",
            "querying-parent-birth", "checking-parent-birth", "rechecking-host",
        }:
            value["operation"] = facts["operation"]
        pid = facts.get("processId")
        if type(pid) is int and 0 < pid < 2 ** 32:
            value["processId"] = pid
    cause = error.__cause__
    if isinstance(cause, (OSError, ValueError, KeyError, TypeError)):
        name = type(cause).__name__
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name):
            value["causeType"] = name
        for key in ("errno", "winerror"):
            number = getattr(cause, key, None)
            if type(number) is int and -(2 ** 31) <= number < 2 ** 32:
                value[key] = number
        native = getattr(cause, "native_operation", None)
        if isinstance(native, str) and native in {
                "OpenProcess", "GetProcessTimes", "QueryFullProcessImageNameW", "WaitForSingleObject", "CloseHandle"}:
            value["nativeOperation"] = native
    return value


class TaskService:
    """The owned start-at-sign-in task: where the launcher is, and how the app stops and starts."""

    def __init__(self, home):
        from . import windows_service
        self._service, self.home = windows_service, Path(home)
        _, spec = windows_service._read(self.home)
        if spec is None:
            raise Refused("No Amplifier start-at-sign-in task exists for this data folder and this Windows account.")
        self.spec = spec
        self.registration = spec.registration_id
        from .windows_consumer_payload import bootstrap as task_bootstrap
        self.launcher = task_bootstrap(spec.python, home)
        self.tool_path, self.launch_roots = spec.tool_path, dict(spec.launch_roots)
        self.github_access = spec.github_access
        self._start_pending = False
        self._started_run = None

    def running(self):
        value, spec = self._service._read(self.home)
        if spec != self.spec:
            raise RuntimeError("The start-at-sign-in task changed.")
        return value.get("instances", 0) != 0

    def inside_host(self):
        # Toolhelp parent IDs outlive their processes and may be reused. Keep
        # native handles and check birth order before accepting any parent edge.
        from .windows_task_runtime import (parent_pid, read, process, matches,
                                          process_births, CIM_BIRTH_MARGIN)
        if not self.running():
            return False
        reason = "The command's process ancestry could not be confirmed; no refresh was started."
        operation, process_id = "reading-host", None
        try:
            record = read(self.spec)
            if record is None:
                raise Refused(reason)
            with ExitStack() as held:
                operation, process_id = "opening-host", record["pid"]
                host = held.enter_context(process(record["pid"]))
                operation = "matching-host"
                if not matches(record, host) or host["exited"]():
                    raise Refused(reason)
                operation, process_id = "opening-caller", os.getpid()
                current = held.enter_context(process(os.getpid(), query_only=True))
                seen = set()
                for _ in range(64):
                    operation = "checking-ancestor"
                    if current is None or current["pid"] in seen:
                        raise Refused(reason)
                    process_id = current["pid"]
                    seen.add(current["pid"])
                    if current["pid"] == host["pid"]:
                        return True
                    if int(current["created"]) < int(host["created"]):
                        # The verified host was born after this caller/ancestor.
                        return False
                    operation = "querying-parent"
                    parent = parent_pid(current["pid"])
                    if not parent:
                        return False
                    operation, process_id = "opening-parent", parent
                    try:
                        older = held.enter_context(process(parent, query_only=True))
                    except OSError as error:
                        if (getattr(error, "winerror", None) != 5
                                or getattr(error, "native_operation", None) != "OpenProcess"
                                or parent in seen or parent == host["pid"]):
                            raise
                        operation = "querying-parent-birth"
                        births = process_births((host["pid"], current["pid"], parent))
                        operation = "checking-parent-birth"
                        if (any(abs(births[node["pid"]] - int(node["created"])) > CIM_BIRTH_MARGIN
                                for node in (host, current))
                                or births[parent] + CIM_BIRTH_MARGIN >= int(host["created"])):
                            raise Refused(reason) from error
                        # Only this older-than-host proof needs no parent handle.
                        # Never follow a metadata row's parent or reuse its PID.
                        operation = "rechecking-host"
                        if (host["exited"]() or read(self.spec) != record
                                or parent_pid(current["pid"]) != parent):
                            raise Refused(reason) from error
                        return False
                    operation = "checking-parent"
                    if older is None or int(older["created"]) > int(current["created"]):
                        # An unrelated reused intermediate ID does not establish
                        # what the now-missing original parent descended from.
                        raise Refused(reason)
                    current = older
                raise Refused(reason)
        except Refused as error:
            error.ancestry = {"operation": operation, "processId": process_id}
            raise
        except (OSError, ValueError, KeyError, TypeError) as error:
            refused = Refused(reason)
            refused.ancestry = {"operation": operation, "processId": process_id}
            raise refused from error

    def handoff_in_flight(self):
        from .windows_app_recovery import read
        value = read(self.spec)
        return bool(value and value["status"] in {"prepared", "restoring"})

    def stop(self):
        if self._start_pending:
            raise RuntimeError("The new host's identity is not confirmed; reconcile before stopping.")
        if self._started_run is None:
            self._service.command("stop", self.home)
        else:
            self.stop_exact(self._started_run)
            self._started_run = None

    def run(self):
        from .windows_task_runtime import read, process, matches
        if not self.running():
            return None
        record = read(self.spec)
        if record is not None:
            with process(record["pid"]) as actual:
                if actual and matches(record, actual) and not actual["exited"]():
                    return run_identity(record)
        return None

    def stop_exact(self, run):
        value, spec = self._service._read(self.home)
        if spec != self.spec:
            raise RuntimeError("The start-at-sign-in task changed.")
        self._service._stop(value, spec, expected=run)

    def start(self):
        from .windows_task_runtime import read, process, matches
        if self._start_pending:
            raise RuntimeError("The previous start is unconfirmed; reconcile before retrying.")
        value, spec = self._service._read(self.home)
        if spec != self.spec or value.get("instances") != 0:
            raise RuntimeError("The owned task is not stopped; no fresh start was requested.")
        previous = read(spec)
        self._start_pending, self._started_run = True, None
        # Scheduler acceptance precedes the host's private identity. An immediate
        # rollback must not send Stop using the retained, already exited receipt.
        accepted = self._service._scheduler("start", spec.sid, previous=value["xml"], require_stopped=True)
        seen_instance = accepted.get("instances") == 1
        deadline = time.monotonic() + MAX_START_SECONDS
        while True:
            current, installed = self._service._read(self.home)
            count = current.get("instances")
            if installed != spec or count not in (0, 1) or (seen_instance and count == 0):
                raise RuntimeError("The fresh task stopped or changed before its host was confirmed.")
            seen_instance = seen_instance or count == 1
            record = read(spec)
            if count == 1 and record is not None and (previous is None or record["run"] != previous["run"]):
                with process(record["pid"]) as actual:
                    if actual and matches(record, actual) and not actual["exited"]():
                        self._started_run = run_identity(record)
                        self._start_pending = False
                        return
                raise RuntimeError("The new host's native process identity was not confirmed.")
            if time.monotonic() >= deadline:
                raise RuntimeError("The new host did not publish its identity; reconcile before retrying.")
            time.sleep(0.1)

    async def ready(self, wait):
        from .installation_health import status
        result = await status(self.home, wait=wait)
        return result.get("ok") is True and result.get("processVerified") is True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, help="Amplifier's data folder (the task's data folder)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Say what a run would do; change nothing")
    mode.add_argument("--recover", action="store_true",
                      help="Only put back the previous state after a refresh that did not finish")
    mode.add_argument("--automatic", help="Private host request, encoded as URL-safe base64 JSON")
    parser.add_argument("--wait", type=int, default=180, help="Seconds to wait for the app to become ready")
    args = parser.parse_args(argv)
    if args.automatic is not None:
        code = 1
        try:
            from .windows_hidden_console import ensure_hidden_console
            ensure_hidden_console()
            if sys.platform != "win32":
                raise Refused("The launcher refresh is for native Windows installations.")
            value = json.loads(base64.urlsafe_b64decode(args.automatic))
            home, request_id = Path(value["home"]), value["request"]
            if not isinstance(request_id, str) or not re.fullmatch("[a-f0-9]{32}", request_id):
                raise ValueError("Invalid launcher refresh request.")
            try:
                service = TaskService(home)
            except Refused:
                _retire_task(home)
                raise SystemExit(0)
            _task_environment(service, home)
            result = asyncio.run(automatic(home, request_id, service=service, wait=args.wait))
            code = 1 if result.get("state") == "waiting" else 0
        except SystemExit:
            raise
        except BaseException:
            pass  # A scheduled helper never opens a message box or waits for input.
        raise SystemExit(code)
    if args.data_dir is None:
        parser.error("--data-dir is required without --automatic")
    if sys.platform != "win32":
        raise SystemExit("The launcher refresh is for native Windows installations.")
    try:
        service = TaskService(args.data_dir)
        # The same private roots as the task's own host, for this process only.
        _task_environment(service, args.data_dir)
        result = asyncio.run(refresh(service, args.data_dir, check=args.check, recover=args.recover, wait=args.wait))
    except Refused as reason:
        result = {"ok": False, "changed": False, "refused": True, "message": str(reason) + " Nothing was changed."}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        result = {"ok": False, "changed": False, "errorType": type(error).__name__,
                  "message": "The launcher refresh could not finish its checks. Nothing was changed."}
    if sys.stdout is None:
        from .windows_installation import owner_notice
        owner_notice(result["message"])
    else:
        print(json.dumps(result))
    raise SystemExit(0 if result["ok"] else 1)


def _task_environment(service, home):
    os.environ.update(AMPLIFIER_WEB_HOME=str(home), AMPLIFIER_SESSION_STATE_HOME=service.spec.state_home,
                      AMPLIFIER_GITHUB_ACCESS=service.github_access, **service.launch_roots)
    # As in the host: Windows program lookup must not try the current folder
    # before the task's own path. The helper task's folder is the app
    # generation's Scripts folder, which holds a uv.exe of its own (a package
    # that the app depends on); on a Windows runner the helper ran that one
    # and not setup's. A person's terminal can be in any folder.
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")


if __name__ == "__main__":
    main()
