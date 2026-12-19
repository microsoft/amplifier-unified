"""Move a stopped, Setup-owned Windows installation to a complete payload.

Setup stages authenticated bytes beside the existing installation. This command
uses the existing installation exclusion and launcher-refresh journal; it never
resolves packages or replaces any history, TLS or component state. The separate
explicit --stop-for-maintenance step uses the product's normal owned Stop.
The old Python and application generations remain available for rollback.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

from . import application_generations as generations
from . import windows_consumer_payload as payload
from . import windows_launcher_refresh as refresh
from . import windows_service as service

KIND = "packaged-upgrade"
SELECTION = "consumer-upgrade-selection.json"
POINTER = "app/updates/application-active.json"
COMPLETE = "unified-setup-complete.json"
FILES = (payload.RECEIPT, payload.QUALIFICATION, POINTER, COMPLETE)
LIMIT = 1024 * 1024


def _encoded(value):
    return None if value is None else base64.b64encode(value).decode("ascii")


def _decoded(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > LIMIT:
        raise ValueError("The saved upgrade file is invalid.")
    return base64.b64decode(value, validate=True)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _read(root, relative):
    from .windows_files import directory
    path = root / relative
    try:
        with directory(path.parent, owned_root=root, create=False) as owned:
            return owned.read_private(path.name, limit=LIMIT)
    except FileNotFoundError:
        return None


def _set(root, relative, expected, content):
    """Compare private bytes under the shared installation/pointer exclusion."""
    from .windows_files import directory
    path = root / relative
    with directory(path.parent, owned_root=root, create=False) as owned:
        try:
            current = owned.read_private(path.name, limit=LIMIT)
        except FileNotFoundError:
            current = None
        if current != expected:
            raise ValueError("An installation record changed; no replacement was made.")
        if content is None:
            if current is not None:
                owned.remove_private(path.name, hashlib.sha256(current).hexdigest())
        elif current != content:
            owned.publish_private(path.name, content, replace=current is not None)


def _legacy(root, files):
    """Validate the original Setup receipt without importing its old program."""
    from .app_release_artifacts import validate_descriptor
    from .app_component_graph import validate_graph, digest
    receipt = json.loads(files[payload.RECEIPT])
    proof = json.loads(files[payload.QUALIFICATION])
    complete = json.loads(files[COMPLETE])
    if not isinstance(complete, dict) or complete.get("schema") != 1 or complete.get("version") != receipt.get("version"):
        raise ValueError("The earlier Setup completion record changed.")
    if (not isinstance(receipt, dict) or set(receipt) != {
            "schema", "kind", "version", "revision", "artifact", "graph", "uv", "git"}
            or receipt.get("schema") != 1 or receipt.get("kind") != "windows-consumer-preview"):
        raise ValueError("This folder is not an earlier Amplifier Setup installation.")
    artifact = validate_descriptor(receipt["artifact"], receipt["version"])
    if Path(artifact["path"]).parent != root:
        raise ValueError("The earlier application belongs to another installation.")
    graph = validate_graph(receipt["graph"])
    binding = generations.bootstrap_identity(root / "tools/amplifier-unified")
    facts = refresh.launcher_facts(root / "tools/amplifier-unified")
    if facts["version"] != receipt["version"] or facts["revision"] != receipt["revision"]:
        raise ValueError("The earlier launcher's version or source changed.")
    if (set(proof) != {"schema", "receiptDigest", "installation", "qualification"}
            or proof["schema"] != 1 or proof["receiptDigest"] != payload._digest(receipt)
            or proof["installation"] != binding):
        raise ValueError("The earlier Setup qualification changed.")
    checked = proof["qualification"]
    if (not isinstance(checked, dict) or set(checked) != {"app", "artifact", "extras", "dependencyDigest"}
            or checked["artifact"] != artifact
            or [checked["app"]] != [row for row in graph if row["name"] == "amplifier-unified"]
            or checked["dependencyDigest"] != digest([row for row in graph if row["name"] != "amplifier-unified"])):
        raise ValueError("The earlier Setup package qualification changed.")
    active = generations.active(root / "app")
    if active is not None:
        if active["bootstrap"] != binding:
            raise ValueError("The selected application belongs to another launcher.")
        generations.verify_candidate(active)
    return receipt, binding


def _stopped(root, expected=None, *, home=None):
    observed, spec = service._read(home or root / "app")
    if spec is None or (expected is not None and observed["xml"] != expected):
        raise ValueError("The existing Amplifier start entry changed.")
    if observed.get("instances") != 0 or observed.get("state") != 3:
        raise refresh.Refused("Use Stop Amplifier in the Start menu, then run this setup again. Your chats and settings are kept.")
    from .windows_task_runtime import read, process, matches
    run = read(spec)
    if run is not None:
        with process(run["pid"]) as actual:
            if matches(run, actual) and not actual["exited"]():
                raise refresh.Refused("Amplifier is still finishing its stop. Wait for it to stop, then run setup again.")
    return observed, spec


_HANDOFF_SETTLE_SECONDS = 15.0


def _wait_for_stopped(root, *, home, timeout=10.0):
    """Wait briefly when Task Scheduler reports 0 instances while flipping state from Running (4) to Ready (3)."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            return _stopped(root, home=home)
        except refresh.Refused:
            observed, spec = service._read(home)
            if spec is None or observed.get("instances") != 0 or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def _wait_for_live_handoff(owner, *, home, timeout=None, poll=0.25):
    """Wait briefly for an active background app-update handoff to finish while the task is running.

    Returns True if the handoff cleared during the bounded wait; False if it is still active
    (or if the task is already stopped, in which case callers should proceed directly to
    stopped-handoff recovery without waiting).
    """
    budget = _HANDOFF_SETTLE_SECONDS if timeout is None else max(0.0, timeout)
    deadline = time.monotonic() + budget
    while owner.handoff_in_flight():
        observed, spec = service._read(home)
        if spec is None or (observed.get("instances") == 0 and observed.get("state") == 3):
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))
    return True


def _maintenance_source(root, selection, folder):
    """Only Setup's fixed, private staging location may supply this program.

    The native Setup verified the complete archive before starting this Python.
    Recheck its exact selection, complete inventory and executing package here.
    The source stays in place until this process and any recovery have finished.
    """
    from .windows_files import address, directory
    from .consumer_runtime import load_runtime
    from .consumer_updates import validate_delivery
    folder, selection = address(folder), address(selection)
    if folder != root / "new" or selection != root / "new.json":
        raise ValueError("The Setup payload is outside its private staging folder.")
    raw = _read(root, selection.relative_to(root))
    selected = json.loads(raw)
    if (not isinstance(selected, dict) or type(selected.get("schema")) is not int
            or selected["schema"] != 2 or selected.get("kind") != payload.KIND
            or not isinstance(selected.get("source"), str)
            or not re.fullmatch("[a-f0-9]{40}", selected["source"])):
        raise ValueError("Setup did not select a complete host package.")
    delivery = validate_delivery(selected["delivery"], version=selected["version"], target=payload.target())
    if delivery != selected["delivery"]:
        raise ValueError("The staged delivery differs from Setup's selection.")
    with directory(folder, owned_root=root, create=False):
        runtime = load_runtime(folder, expected_sha256=delivery["manifestSha256"])
    if (runtime.manifest["version"] != selected["version"] or runtime.manifest["source"] != selected["source"]
            or runtime.manifest["target"] != delivery["target"]):
        raise ValueError("The staged package differs from Setup's selection.")
    _maintenance_interpreter(runtime)
    setup = {"root": str(root), "selection": str(selection), "payload": str(folder),
             "selectionSha256": hashlib.sha256(raw).hexdigest()}
    return selected, runtime, setup


def _maintenance_interpreter(runtime):
    prefix = runtime.folder / "python"
    if (Path(sys.prefix) != prefix or not Path(__file__).resolve().is_relative_to(prefix.resolve())
            or refresh.launcher_facts(prefix)["revision"] != runtime.manifest["source"]):
        raise ValueError("Use the verified Setup package to maintain this installation.")


class _StoppedService:
    """A stopped Setup transaction never stops a new run or starts any host."""

    def __init__(self, root, home, original, xml):
        self.root, self.home, self.original, self.xml = root, home, original, xml

    def __getattr__(self, name):
        return getattr(self.original, name)

    def running(self):
        _stopped(self.root, self.xml, home=self.home)
        return False

    def stop(self):
        raise refresh.Refused("Amplifier started during Setup. Stop it normally before recovering this repair.")

    def start(self):
        raise refresh.Refused("Setup maintenance keeps Amplifier stopped.")

    async def ready(self, wait):
        return False


def _is_reparse_or_link(path):
    if os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _valid_consumer_receipts(root, old, consumer):
    from . import windows_consumer_paths as locations
    from .app_component_graph import digest as graph_digest, validate_graph
    from .consumer_updates import validate_delivery
    if not isinstance(consumer, dict) or set(consumer) != set(refresh.RECEIPTS):
        return False
    decoded = {}
    for name, raw in consumer.items():
        if not isinstance(raw, str) or len(raw) > 2 * 1024 * 1024:
            return False
        data = base64.b64decode(raw.encode("ascii"), validate=True)
        if not data or len(data) > 1024 * 1024:
            return False
        decoded[name] = json.loads(data)
    receipt = decoded[payload.RECEIPT]
    if (not isinstance(receipt, dict) or set(receipt) not in ({
            "schema", "kind", "version", "revision", "delivery", "launcherSha256", "uv", "git"},
            {"schema", "kind", "version", "revision", "delivery", "launcherSha256", "uv", "git", "paths", "adoption"})
            or type(receipt.get("schema")) is not int or receipt["schema"] != 2
            or receipt.get("kind") != payload.KIND
            or not isinstance(receipt.get("version"), str)
            or not isinstance(receipt.get("revision"), str) or not re.fullmatch("[a-f0-9]{40}", receipt["revision"])
            or not isinstance(receipt.get("launcherSha256"), str)
            or not re.fullmatch("[a-f0-9]{64}", receipt["launcherSha256"])
            or receipt.get("uv") != str(root / "uv/uv.exe")
            or receipt.get("git") != str(root / "git/cmd/git.exe")):
        return False
    locations.paths(root, receipt)
    if validate_delivery(receipt["delivery"], version=receipt["version"], target=payload.target()) != receipt["delivery"]:
        return False
    proof = decoded[payload.QUALIFICATION]
    if (not isinstance(proof, dict)
            or set(proof) != {"schema", "receiptDigest", "installation", "qualification"}
            or type(proof.get("schema")) is not int or proof["schema"] != 2
            or proof.get("receiptDigest") != payload._digest(receipt)
            or proof.get("installation") != old):
        return False
    qualified = proof.get("qualification")
    flags = ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")
    if (not isinstance(qualified, dict) or set(qualified) != {
            "consumerBundle", "version", "revision", "probe", "componentGraph", "componentDigest", "extras"}
            or qualified["consumerBundle"] != receipt["delivery"]
            or qualified["version"] != receipt["version"]
            or qualified["revision"] != receipt["revision"]
            or not isinstance(qualified["probe"], dict)
            or any(qualified["probe"].get(flag) is not True for flag in flags)
            or qualified["probe"].get("version") != receipt["version"]
            or qualified["probe"].get("stage") != "complete"
            or graph_digest(validate_graph(qualified["componentGraph"])) != qualified["componentDigest"]):
        return False
    return True


def _maintenance_journal(root, setup, journal):
    """A Setup journal can restore only this installation's retained names."""
    try:
        old = journal["old"]
        kept = Path(journal["previous"])
        unused = Path(journal["unused"])
        version = journal["from"]["version"]
        valid = (journal.get("setup") == setup and journal.get("packaged") is True
                 and "staging" not in journal and "stagingIdentity" not in journal
                 and journal.get("root") == str(root)
                 and journal.get("wheel") is None
                 and type(journal.get("entries")) is dict and journal.get("entries") == {}
                 and journal.get("wasRunning") is False
                 and Path(journal["prefix"]) == payload.prefix(root)
                 and old["prefix"] == str(payload.prefix(root))
                 and re.fullmatch("[a-f0-9]{64}", old["digest"])
                 and re.fullmatch(r"\d+\.\d+\.\d+", version)
                 and kept.parent == root and re.fullmatch(
                     "launcher-" + re.escape(version) + "-" + old["digest"][:8]
                     + r"(-(\d{2,}|[2-9]))?", kept.name)
                 and unused.parent == root and re.fullmatch(r"launcher-not-used(-(\d{2,}|[2-9]))?", unused.name)
                 and not _is_reparse_or_link(kept) and not _is_reparse_or_link(unused)
                 and isinstance(journal.get("setupTask"), str)
                 and _valid_consumer_receipts(root, old, journal.get("consumer")))
        refresh._saved_pointer(journal)
    except (KeyError, TypeError, ValueError, OSError):
        valid = False
    if not valid:
        raise refresh.Refused("The saved Setup repair does not belong to this installation. It was kept unchanged.")


def _same_or_forward(selected, *, version, revision, delivery):
    """The same app may acquire a newer runtime, never an older recipe."""
    from .app_updates import version_tuple
    from .release_channels import compare
    same = version_tuple(selected['version']) == version_tuple(version)
    if same and selected['source'] != revision:
        return False
    if selected['delivery'].get('kind') == 'composed':
        installed_recipe = (delivery or {}).get('recipe')
        return compare(selected['delivery']['recipe'], version=version,
                       installed_recipe=installed_recipe) != 'ahead'
    return (version_tuple(selected['version']) >= version_tuple(version)
            and (not same or selected['delivery'] == delivery))


async def maintain(root, selection, folder, *, stop=False, process=None, retry_completed=None, retry_evidence=None,
                   admission=None):
    """Update a packaged baseline through the existing refresh transaction.

    Stop is a separate explicitly requested native Setup step. A repair requires
    its exact task to be stopped, and leaves it stopped on success or recovery.
    """
    from .windows_files import address
    from .windows_consumer import _one_at_a_time
    from .windows_consumer_paths import home as data_home
    from .consumer_updates import qualify_runtime
    from . import windows_uninstall
    root = address(root)
    home = data_home(root)
    retry = retry_completed is not None or retry_evidence is not None
    if retry and (not isinstance(retry_completed, str) or not re.fullmatch("[a-f0-9]{64}", retry_completed)
                  or retry_evidence is None or Path(retry_evidence).parent != root
                  or not re.fullmatch(r"upgrade-[0-9a-f]{32}-previous\.json", Path(retry_evidence).name)):
        raise refresh.Refused("The explicit repair retry has no matching diagnostic identity.")
    saved = refresh.read_json(home, refresh.JOURNAL)
    if saved and saved.get("setup") and saved.get("done") is True and not retry:
        raise refresh.Refused("Run Setup again to finish removing its verified temporary files.")
    owner = refresh.TaskService(home)
    await asyncio.to_thread(refresh._outside, owner, settle=3.0)
    with _one_at_a_time(root), refresh._lock(home):
        if admission is not None:
            admission()  # An online child may have waited while its earlier operation was retired.
        if windows_uninstall.unfinished(root):
            raise refresh.Refused("Removal of this installation has started. Setup kept the folder unchanged.")
        refresh._refuse_stale(home, owner.registration)
        saved = refresh.read_json(home, refresh.JOURNAL)
        if saved and saved.get("setup") and saved.get("done") is True and not retry:
            raise refresh.Refused("Run Setup again to finish removing its verified temporary files.")
        # Cleanup takes these same exclusions. Recheck source custody after
        # admission so a child waiting for the lock cannot use a removed stage.
        selected, runtime, setup = _maintenance_source(root, selection, folder)
        completed = None
        if retry:
            completed = _read(home, Path("config/services") / refresh.JOURNAL)
            if (completed is None or hashlib.sha256(completed).hexdigest() != retry_completed
                    or saved is None or saved.get("done") is not True
                    or saved.get("result") not in {"rolled-back", "unchanged"}
                    or saved.get("schema") != 1 or saved.get("packaged") is not True
                    or saved.get("setup") != setup or saved.get("registration") != owner.registration
                    or saved.get("root") != str(root) or saved.get("prefix") != str(payload.prefix(root))):
                raise refresh.Refused("The previous repair is not a completed rollback. Check its result first.")
        journal = refresh.unfinished(home)
        if journal is not None:
            if stop or journal.get("setup") != setup:
                raise refresh.Refused("Run the same Setup file again to recover its unfinished repair.")
            _maintenance_journal(root, setup, journal)
            guarded = _StoppedService(root, home, owner, journal["setupTask"])
            guarded.running()
            result = await refresh._undo(guarded, home, journal, 0, earlier=True)
            return {**result, "ok": result["settled"] and result["state"] != "rollback-incomplete",
                    "committed": False, "recovered": True, "started": False,
                    "stopPreserved": True, "dataPreserved": result["settled"]}
        request = refresh.read_json(home, refresh.REQUEST)
        if request and request.get("status") == "open":
            raise refresh.Refused("An app update is still finishing. Let it finish before running Setup.")
        original = payload.read(root)
        payload.qualification(root, original)
        original_files = {name: _read(root, name) for name in refresh.RECEIPTS}
        if Path(owner.launcher) != payload.prefix(root):
            raise ValueError("Setup's task starts another installation.")
        old = refresh.launcher_facts(owner.launcher)
        if (old["revision"] != original["revision"] or not _same_or_forward(selected,
                version=old["version"], revision=old["revision"], delivery=original["delivery"])):
            raise refresh.Refused("This Setup is older or has a different package identity. The installation was kept.")
        target = generations.active(home)
        pointer = refresh._current(home / "updates/application-active.json")
        if target is not None:
            if (target["bootstrap"] != old["identity"]
                    or not _same_or_forward(selected, version=target["version"],
                        revision=target["revision"], delivery=target.get("consumerBundle"))):
                raise ValueError("The active app differs from this Setup's update selection.")
        if owner.handoff_in_flight():
            if not stop:
                raise refresh.Refused("Run Setup's normal maintenance step to recover the unfinished app update first.")
            # If the app is currently running through a background self-update handoff,
            # give it a brief bounded window to finish cleanly before refusing.
            settled = await asyncio.to_thread(_wait_for_live_handoff, owner, home=home)
            if settled:
                target = generations.active(home)
                if target is not None and (
                    target["bootstrap"] != old["identity"]
                    or not _same_or_forward(
                        selected,
                        version=target["version"],
                        revision=target["revision"],
                        delivery=target.get("consumerBundle"),
                    )
                ):
                    raise ValueError("The active app differs from this Setup's update selection.")
            else:
                # An already-ended supervisor cannot consume its old handoff.
                # Explicit Setup may recover it, but never stop a live successor
                # or treat a task listing alone as proof that its hosts ended.
                observed, spec = service._read(home)
                if spec is not None and (observed.get("instances") != 0 or observed.get("state") != 3):
                    raise refresh.Refused(
                        "Amplifier is finishing an automatic update in the background. "
                        "Wait a minute for it to finish, then run Setup again—your chats and settings are kept."
                    )
                observed, spec = _stopped(root, home=home)
                from .windows_app_recovery import recover_stopped
                try:
                    recovered = await asyncio.to_thread(recover_stopped, spec, observed["xml"])
                except ValueError as error:
                    raise refresh.Refused(str(error)) from error
                return {"ok": True, "stopped": True, "running": False, **recovered}
        if stop:
            # This is the same normal owned Stop as the product command. It
            # waits for the exact process; it never uses Task.Stop or a kill.
            await asyncio.to_thread(service.command, "stop", home, timeout=180)
            await asyncio.to_thread(_wait_for_stopped, root, home=home)
            return {"ok": True, "stopped": True, "started": False, "running": False,
                    "ready": False, "stopPreserved": True}
        observed, _ = _stopped(root, home=home)
        guarded = _StoppedService(root, home, owner, observed["xml"])
        # Setup is also the repair route when installed program files are
        # damaged. Preserve their exact observed bytes, not a claim that the
        # old code can run. Private qualification/task identity still passed.
        # The selected generation is neither copied nor executed: its saved
        # pointer is retired, its files kept untouched, and rollback restores
        # that pointer. Only the supplied replacement must pass qualification.
        baseline = {"manifestSha256": original["delivery"]["manifestSha256"],
                    "snapshot": payload.repair_snapshot(root / "host",
                        expected_sha256=original["delivery"]["manifestSha256"])}
        checked = await qualify_runtime(runtime, **({"run": process} if process is not None else {}))
        validated = {**checked, "version": selected["version"], "revision": selected["source"],
                     "consumerBundle": selected["delivery"]}

        def plan():
            if admission is not None:
                admission()
            guarded.running()
            current_selection = _read(root, Path(selection).relative_to(root))
            if (current_selection is None or hashlib.sha256(current_selection).hexdigest() != setup["selectionSha256"]
                    or payload.read(root) != original or refresh.launcher_facts(owner.launcher) != old
                    or any(_read(root, name) != raw for name, raw in original_files.items())
                    or refresh._current(home / "updates/application-active.json") != pointer
                    or generations.active(home) != target):
                raise ValueError("The installation changed while Setup checked the update.")
            return {"action": "refresh", "packaged": True, "setup": True, "old": old, "target": target, "pointer": pointer,
                    "validated": validated, "graph": checked["componentGraph"], "extras": checked["extras"],
                    "source": runtime.folder, "entries": [], "store": root, "wheel": None,
                    "new": {"version": selected["version"], "revision": selected["source"]},
                    "setupBaseline": baseline}

        if completed is not None:
            # This is evidence only. Fresh current receipt/task/package checks
            # above authorize the new explicit repair, never the old outcome.
            relative = Path(retry_evidence).relative_to(root)
            prior = _read(root, relative)
            if prior not in (None, completed):
                raise ValueError("The previous repair diagnostic changed.")
            _set(root, relative, prior, completed)
        result = await refresh._run(guarded, home, 0, process, setup=setup, setup_task=observed["xml"],
                                    select=plan, replace_completed=completed)
        return {"committed": False, "started": False, "stopPreserved": True, **result}


def _journal(root):
    value = refresh.read_json(root / "app", refresh.JOURNAL)
    if value is None or value.get("done") is True:
        return None
    if (value.get("schema") != 2 or value.get("kind") != KIND
            or value.get("root") != str(root) or set(value.get("files", {})) != set(FILES)
            or set(value.get("next", {})) != set(FILES)
            or not all(isinstance(value.get(key), str) for key in ("selectionSha256", "oldTask", "newTask"))):
        raise refresh.Refused("An earlier launcher operation needs recovery before this setup can continue.")
    for collection in ("files", "next"):
        for raw in value[collection].values():
            _decoded(raw)
    return value


def _task(root, xml):
    return service.owned_spec(xml, service._owner(), root / "app")


def _finish(root, journal, outcome):
    # Keep the original task/receipts as bounded recovery evidence. No old
    # executable or application generation is deleted by this transition.
    refresh.write_json(root / "app", refresh.RECORD, {**journal, "done": True, "result": outcome})
    refresh.write_json(root / "app", refresh.JOURNAL, {**journal, "done": True, "result": outcome})


def _recover(root, journal):
    """Restore only our exact stopped transition; unknown effects stay recorded."""
    old, new = _task(root, journal["oldTask"]), _task(root, journal["newTask"])
    if (Path(old.python).parent != root / "tools/amplifier-unified/Scripts"
            or Path(new.python) != root / "host/python/pythonw.exe"
            or replace(old, python=new.python, supervised=True) != new
            or generations.bootstrap_identity(root / "tools/amplifier-unified") != journal["bootstrap"]):
        raise ValueError("The saved launcher identities changed; recovery was withheld.")
    observed, spec = service._read(root / "app")
    if spec is not None:
        if observed["xml"] not in (journal["oldTask"], journal["newTask"]):
            raise ValueError("Another task definition replaced this upgrade.")
        _stopped(root, observed["xml"])
    before = {name: _decoded(raw) for name, raw in journal["files"].items()}
    after = {name: _decoded(raw) for name, raw in journal["next"].items()}
    pending = _json({"schema": 2, "kind": "windows-consumer-upgrade-pending"})
    current = {name: _read(root, name) for name in FILES}
    for name, raw in current.items():
        allowed = (before[name], after[name], pending) if name == payload.RECEIPT else (before[name], after[name])
        if raw not in allowed:
            raise ValueError("An installation file changed after the upgrade; recovery was withheld.")
    if spec is not None and observed["xml"] == journal["newTask"]:
        service._scheduler("remove", spec.sid, previous=observed["xml"])
    # Restore the receipt last: older shortcuts refuse the interim kind until
    # all original binding files and the original stopped task are back.
    for name in (POINTER, payload.QUALIFICATION, COMPLETE):
        _set(root, name, current[name], before[name])
    observed, spec = service._read(root / "app")
    if spec is None:
        service._scheduler("create", old.sid, xml=journal["oldTask"])
    _stopped(root, journal["oldTask"])
    _set(root, payload.RECEIPT, current[payload.RECEIPT], before[payload.RECEIPT])
    _finish(root, journal, "rolled-back")
    return {"ok": False, "recovered": True, "message": "The previous Amplifier installation was restored and remains stopped. Run setup again when ready."}


async def upgrade(root, selection):
    from .windows_files import address, directory
    from .windows_consumer import _one_at_a_time
    from .consumer_updates import qualify_runtime
    root = address(root)
    if Path(selection) != root / SELECTION:
        raise ValueError("Setup selection belongs to another folder.")
    raw = _read(root, SELECTION)
    selected = json.loads(raw)
    if (selected.get("schema") != 2 or selected.get("kind") != payload.KIND
            or selected.get("source") is None):
        raise ValueError("Setup did not select a complete host package.")
    with directory(root / "bin", owned_root=root, create=False) as owned:
        command = owned.read_private("amplifier-unified.exe", limit=payload.MAX_LAUNCHER_BYTES)
    # This selection was embedded in the native Setup executable; the complete
    # archive hash was checked there. The inventory and process identity are
    # independently checked again here before any installed record changes.
    receipt = {"schema": 2, "kind": payload.KIND, "version": selected["version"],
               "revision": selected["source"], "delivery": selected["delivery"],
               "launcherSha256": hashlib.sha256(command).hexdigest(),
               "uv": str(root / "uv/uv.exe"), "git": str(root / "git/cmd/git.exe")}
    payload.installation(root, receipt)
    runtime = payload.runtime(root, receipt)
    checked = await qualify_runtime(runtime)
    proof = {"schema": 2, "receiptDigest": payload._digest(receipt),
             "installation": generations.bootstrap_identity(payload.prefix(root)),
             "qualification": {**checked, "consumerBundle": receipt["delivery"],
                               "version": receipt["version"], "revision": receipt["revision"]}}
    with _one_at_a_time(root), refresh._lock(root / "app"), generations._pointer_lock(root / "app"):
        pending = _journal(root)
        if pending is not None:
            if pending["selectionSha256"] != hashlib.sha256(raw).hexdigest():
                raise ValueError("Use the original setup package to recover this upgrade.")
            return _recover(root, pending)
        files = {name: _read(root, name) for name in FILES}
        old_receipt, binding = _legacy(root, files)
        if any(old_receipt[key] != receipt[key] for key in ("uv", "git")):
            raise ValueError("The earlier installation uses different private tools.")
        observed, old = _stopped(root)
        if (Path(old.python).parent != root / "tools/amplifier-unified/Scripts"
                or Path(old.workspace) != root / "workspace" or Path(old.state_home) != root / "ownership"
                or any(not Path(path).is_relative_to(root) for path in old.launch_roots.values())):
            raise ValueError("The existing start entry does not belong to this Setup folder.")
        _stopped(root, observed["xml"])
        new = replace(old, python=str(root / "host/python/pythonw.exe"), supervised=True)
        journal = {"schema": 2, "kind": KIND, "root": str(root), "bootstrap": binding,
                   "selectionSha256": hashlib.sha256(raw).hexdigest(), "oldTask": observed["xml"],
                   "newTask": service.task_xml(new), "files": {k: _encoded(v) for k, v in files.items()},
                   "next": {payload.RECEIPT: _encoded(_json(receipt)),
                            payload.QUALIFICATION: _encoded(_json(proof)), POINTER: None,
                            COMPLETE: _encoded(_json({"schema": 1, "version": receipt["version"], "packaged": True}))}}
        refresh.write_json(root / "app", refresh.JOURNAL, journal)
        try:
            _set(root, payload.RECEIPT, files[payload.RECEIPT],
                 _json({"schema": 2, "kind": "windows-consumer-upgrade-pending"}))
            service._scheduler("remove", old.sid, previous=observed["xml"])
            _set(root, POINTER, files[POINTER], None)
            _set(root, payload.QUALIFICATION, files[payload.QUALIFICATION], _json(proof))
            _set(root, COMPLETE, files[COMPLETE], _decoded(journal["next"][COMPLETE]))
            _set(root, payload.RECEIPT, _json({"schema": 2, "kind": "windows-consumer-upgrade-pending"}), _json(receipt))
            service._scheduler("create", old.sid, xml=journal["newTask"])
            current, confirmed = service._read(root / "app")
            if confirmed != new:
                raise ValueError("The new start entry was not confirmed.")
            payload.qualification(root, receipt)
        except Exception:
            _recover(root, journal)
            raise
        _finish(root, journal, "upgraded")
        return {"ok": True, "committed": True, "version": receipt["version"], "revision": receipt["revision"],
                "dataPreserved": True, "previousLauncherRetained": str(root / "tools/amplifier-unified"),
                "started": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--payload", type=Path, help="Setup's verified staged payload for packaged maintenance")
    parser.add_argument("--stop-for-maintenance", action="store_true", help="The separately consented normal Stop step")
    parser.add_argument("--retry-completed", help="Exact completed rollback chosen for an explicit new repair")
    parser.add_argument("--retry-evidence", type=Path, help="Private per-attempt previous-result diagnostic")
    args = parser.parse_args()
    if args.stop_for_maintenance and args.payload is None:
        parser.error("--stop-for-maintenance requires --payload")
    retry = {"retry_completed": args.retry_completed, "retry_evidence": args.retry_evidence} if (
        args.retry_completed is not None or args.retry_evidence is not None) else {}
    if retry and args.payload is None:
        parser.error("An explicit repair retry requires --payload")
    result = asyncio.run(maintain(args.root, args.selection, args.payload, stop=args.stop_for_maintenance, **retry)
                         if args.payload is not None else upgrade(args.root, args.selection))
    print(json.dumps(result, sort_keys=True))
    if not result["ok"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
