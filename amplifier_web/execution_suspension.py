"""Native execution suspension in the existing private control-state owner.

History remains Foundation's transcript. The exact native frame is private
execution state, not portable configuration, a prompt, or a second input queue.
Only a held native writer may change this field; callers retain ordinary Stop
and command admission. Readers never mount a runtime or execute a continuation.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import re
import stat

LOG = logging.getLogger(__name__)

FIELD = "executionSuspension"
FILENAME = "execution-suspension.json"
LEGACY_FILENAME = "control-state.json"
STATES = {"requested", "checkpointed", "paused", "claimed", "cancelled", "completed"}
RETAINED = {"requested", "checkpointed", "paused", "claimed"}
MAX_BYTES = 32 * 1024 * 1024  # The existing private control-state read bound.


def exact(value):
    """JSON round-trip, never credential redaction or string coercion."""
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def path(home, identity):
    from .session_files import validate_id
    return Path(home) / "sessions" / validate_id(identity) / FILENAME


def legacy_path(home, identity):
    from .session_files import validate_id
    return Path(home) / "sessions" / validate_id(identity) / LEGACY_FILENAME


def controls(home, identity):
    target = legacy_path(home, identity)
    raw = stable_bytes(target, missing=True)
    if raw is None:
        return {}
    return decode_controls(raw)


def decode_controls(raw):
    """The same strict reader for execution and bounded lifetime inspection."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Saved execution controls contain duplicate fields")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("Saved execution controls are malformed")
    return value


def stable_bytes(target, *, missing=False):
    """A bounded, stable existing file; never follow a final symlink."""
    try:
        before = target.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    if not stat.S_ISREG(before.st_mode) or target.parent.is_symlink() or before.st_size > MAX_BYTES:
        raise ValueError("Saved execution controls are not a bounded private regular file")
    import os
    descriptor = os.open(target, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("Saved execution file changed while being opened")
        raw = stream.read(MAX_BYTES + 1)
    after = target.lstat()
    if (len(raw) > MAX_BYTES or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        raise ValueError("Saved execution controls changed while being read")
    return raw


def validate(value, identity):
    if value is None:
        return None
    if (not isinstance(value, dict) or type(value.get('version')) is not int or value.get("version") != 1
            or value.get("state") not in STATES or value.get("sessionId") != identity
            or not isinstance(value.get("epoch"), str) or not 1 <= len(value["epoch"]) <= 128
            or type(value.get("revision")) is not int or value["revision"] < 1
            or type(value.get("interruptionRevision")) is not int or value["interruptionRevision"] < 0
            or not isinstance(value.get("runtime"), dict) or not value["runtime"]):
        raise ValueError("Saved execution suspension is malformed")
    if 'resumeAfterHandoff' in value and type(value['resumeAfterHandoff']) is not bool:
        raise ValueError("Saved execution resume disposition is malformed")
    envelope = value.get("envelope")
    between = between_turns(envelope) and value.get('kind', 'root') == 'root'
    if (value["state"] in {"checkpointed", "paused", "claimed"}
            and not (between and value["state"] != 'checkpointed')
            and not isinstance(value.get("frame"), dict)):
        raise ValueError("Saved execution suspension has no native frame")
    if value.get('kind') == 'child':
        binding = value.get('delegation')
        if (not isinstance(binding, dict)
                or binding.get('child_session_id') != identity
                or any(not isinstance(binding.get(key), str) or not binding[key]
                       for key in ('parent_session_id', 'tool_call_id'))
                or not set(binding) <= {'parent_session_id', 'child_session_id', 'tool_call_id', 'parallel_group_id'}):
            raise ValueError('Saved child execution binding is malformed')
        if value.get('assignment') is not None:
            child_assignment(value['assignment'])
    elif value.get('kind', 'root') != 'root':
        raise ValueError('Unknown saved execution kind')
    if value["state"] in {"paused", "claimed"} and value.get('kind') != 'child':
        if (not isinstance(envelope, dict) or envelope.get("session_id") != identity
                or envelope.get("epoch") != value["epoch"]
                or (between and value.get('frame') is not None)
                or (not between and (not isinstance(envelope.get('turn'), dict)
                    or envelope['turn'].get('continuation') != value.get('frame')))):
            raise ValueError("Saved execution envelope does not match its native frame")
    child_references(value)
    return value


def child_assignment(value):
    """Original app-access inputs, retained by the native child checkpoint owner.

    An older record without this binding cannot borrow a later parent turn.
    Live run, cancellation, configuration and task checks still own admission.
    """
    if (not isinstance(value, dict) or set(value) != {
            'rootSessionId', 'generationId', 'inputIds', 'contextBindings', 'stopRevision', 'execution', 'task'}
            or any(not isinstance(value.get(key), str) or not value[key]
                   for key in ('rootSessionId', 'generationId'))
            or not isinstance(value.get('inputIds'), list) or not value['inputIds']
            or any(not isinstance(item, str) or not item for item in value['inputIds'])
            or len(set(value['inputIds'])) != len(value['inputIds'])
            or not isinstance(value.get('contextBindings'), dict)
            or not set(value['contextBindings']) <= set(value['inputIds'])
            or any(not isinstance(item, dict) for item in value['contextBindings'].values())
            or type(value.get('stopRevision')) is not int or value['stopRevision'] < 0
            or not isinstance(value.get('execution'), dict)
            or set(value['execution']) != {'interruptionRevision', 'executionRevision', 'configurationPendingRevision'}
            or any(type(item) is not int or item < 0 for item in value['execution'].values())
            or not isinstance(value.get('task'), dict) or set(value['task']) != {'id', 'revision', 'status'}):
        raise ValueError('The original child assignment is unavailable or malformed')
    return value


def between_turns(envelope):
    """A live boundary has no parent program counter or unfinished generation."""
    return bool(isinstance(envelope, dict) and envelope.get('version') == 1
        and envelope.get('engine') == 'loop-live'
        and 'generation' in envelope and envelope['generation'] is None
        and 'turn' in envelope and envelope['turn'] is None
        and isinstance(envelope.get('boundary'), dict)
        and set(envelope['boundary']) == {'history', 'configuration'}
        and all(isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value)
                for value in envelope['boundary'].values()))


def generation_id(record):
    return ((record or {}).get('envelope', {}).get('generation') or {}).get('id')


def decode_dedicated(raw, identity):
    """Strict decoder for dedicated execution-suspension.json: field must be present and non-null."""
    parsed = decode_controls(raw)
    if FIELD not in parsed or parsed[FIELD] is None:
        raise ValueError("Saved execution suspension is missing or null")
    return validate(parsed[FIELD], identity)


def read(home, identity):
    """Read authoritative execution suspension (dedicated file first, legacy fallback only if absent)."""
    target = path(home, identity)
    raw = stable_bytes(target, missing=True)
    if raw is not None:
        return decode_dedicated(raw, identity)
    legacy_record = controls(home, identity).get(FIELD)
    if legacy_record is not None:
        return validate(legacy_record, identity)
    # Re-check dedicated file once in case a concurrent migrating save wrote it
    # and neutralized legacy control-state.json between the two reads above.
    raw = stable_bytes(target, missing=True)
    if raw is not None:
        return decode_dedicated(raw, identity)
    return None


def retained(record):
    return bool(record and record["state"] in RETAINED)


def pending(record):
    """Only an unconsumed continuation selects how a new worker starts.

    A claim prevents replay of its frame. It is not admission authority for
    later turns; retained() separately keeps its descendant cleanup references.
    """
    return bool(record and record['state'] in {'requested', 'checkpointed', 'paused'})


def runtime_binding(home, generation, source_generation):
    """Identify the already-qualified immutable runtime, without preparing it."""
    if not source_generation:
        return None  # Mutable first-start environments cannot promise exact remount.
    if any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value)
           for value in (generation, source_generation)):
        return None  # Only canonical immutable generations support remount.
    folder = Path(home) / "updates" / "releases" / source_generation
    if not (folder / "profiles-qualified.json").exists() and not (folder / "validated.json").exists():
        return None  # Pre-immutability runtimes retain ordinary startup behavior.
    if folder.is_symlink():
        raise ValueError("Saved execution runtime is not an owned generation")
    names = ("runtime.toml", "runtime.lock", "runtime-installed.json", "runtime-project.json")
    receipts = {}
    for name in names:
        target = folder / name
        if not target.is_file() or target.is_symlink():
            raise ValueError("Saved execution runtime qualification is incomplete")
        receipts[name] = hashlib.sha256(stable_bytes(target)).hexdigest()
    qualification = 'profiles-qualified.json' if (folder / 'profiles-qualified.json').exists() else 'validated.json'
    receipts[qualification] = hashlib.sha256(stable_bytes(folder / qualification)).hexdigest()
    from .runtime_environment import project_path
    project_path(home, source_generation)
    return {"kind": "generation", "generation": generation, "sourceGeneration": source_generation,
            "receipts": receipts}


def verify_runtime(home, binding):
    if (not isinstance(binding, dict) or binding.get("kind") != "generation"
            or runtime_binding(home, binding.get("generation"), binding.get("sourceGeneration")) != binding):
        raise ValueError("The paused execution's exact runtime is unavailable; nothing was resumed")
    return binding["generation"], binding["sourceGeneration"]


def packaged_binding(home, runtime):
    """Bind already verified bytes to their original installed-package owner."""
    from .consumer_updates import runtime_qualification, runtime_delivery
    qualification, _ = runtime_qualification(home, runtime.folder)
    runtime_delivery(runtime, qualification)
    return {"kind": "packaged", "folder": str(runtime.folder),
            "manifestSha256": runtime.sha256, "qualificationSha256": digest(qualification)}


def packaged_folder(binding):
    if (not isinstance(binding, dict)
            or set(binding) not in ({"kind", "folder", "manifestSha256", "qualificationSha256"},
                                   {"kind", "folder", "manifestSha256", "qualificationSha256", "content"})
            or binding["kind"] != "packaged" or not isinstance(binding["folder"], str)
            or not Path(binding["folder"]).is_absolute()
            or '..' in Path(binding['folder']).parts or str(Path(binding['folder'])) != binding['folder']
            or any(not isinstance(binding[key], str) or not re.fullmatch(r"[a-f0-9]{64}", binding[key])
                   for key in ("manifestSha256", "qualificationSha256"))):
        raise ValueError("Unrecognized suspended package; storage retained")
    return Path(binding["folder"])


def verify_packaged_runtime(home, binding, *, load=None, identity=None):
    """Remount the same package without following today's channel or selector."""
    from .consumer_runtime import load_runtime
    folder = packaged_folder(binding)
    # Check ownership before inspecting or executing any selected payload.
    from .consumer_updates import runtime_qualification
    qualification, signature = runtime_qualification(home, folder)
    if digest(qualification) != binding["qualificationSha256"]:
        raise ValueError("The paused execution's package qualification changed; nothing was resumed")
    # The host reuses its existing immutable-package verification across chats.
    # Standalone callers retain full verification; every admission still reads
    # the original qualification, and ordinary module admission checks sources.
    runtime = (load(folder, binding["manifestSha256"],
                    qualification=(binding["qualificationSha256"], signature)) if load else
               load_runtime(folder, expected_sha256=binding["manifestSha256"]))
    # Strip any legacy per-session `content` snapshot field from earlier paused
    # control-state records so existing suspended sessions resume cleanly.
    expected = {key: value for key, value in binding.items() if key != "content"}
    if packaged_binding(home, runtime) != expected:
        raise ValueError("The paused execution's exact package is unavailable; nothing was resumed")
    return runtime


def _suspension_files(home):
    """Yield (path, is_dedicated) once per session directory (single pass, dedicated wins)."""
    sessions_root = Path(home) / "sessions"
    if not sessions_root.is_dir():
        return
    for session_dir in sorted(sessions_root.iterdir()):
        if not session_dir.is_dir() or session_dir.is_symlink():
            continue
        dedicated = session_dir / FILENAME
        if dedicated.exists() or dedicated.is_symlink():
            yield dedicated, True
            continue
        legacy = session_dir / LEGACY_FILENAME
        if legacy.exists() or legacy.is_symlink():
            yield legacy, False


def packaged_references(home):
    """Dedicated execution-suspension.json (or legacy control-state.json) retains packages after exit."""
    result = set()
    size = 0
    for count, (target, is_dedicated) in enumerate(_suspension_files(home), 1):
        if count > 128000:
            raise ValueError("Saved runtime reference inspection reached its limit")
        raw = stable_bytes(target)
        size += len(raw)
        if size > 128 * 1024 * 1024:
            raise ValueError("Saved runtime reference inspection reached its limit")
        saved = (
            decode_dedicated(raw, target.parent.name)
            if is_dedicated
            else validate(decode_controls(raw).get(FIELD), target.parent.name)
        )
        if not is_dedicated and saved is None:
            # Re-check dedicated file once if a concurrent migrating save landed
            # between directory selection and reading the neutralized legacy file.
            dedicated_raw = stable_bytes(target.parent / FILENAME, missing=True)
            if dedicated_raw is not None:
                size += len(dedicated_raw)
                if size > 128 * 1024 * 1024:
                    raise ValueError("Saved runtime reference inspection reached its limit")
                saved = decode_dedicated(dedicated_raw, target.parent.name)
        if retained(saved):
            binding = saved["runtime"]
            if binding.get("kind") == "packaged":
                result.add(packaged_folder(binding))
            elif binding.get("kind") != "generation":
                raise ValueError("Unrecognized suspended runtime; storage retained")
    return result


def require_package_unused(home, folder):
    """Stable-slot replacement must keep a dormant continuation's exact address."""
    folder = Path(folder).absolute()
    if any(path == folder or path.is_relative_to(folder) for path in packaged_references(home)):
        raise ValueError("Paused work still needs this installed runtime; its files were kept")


def generation_references(home):
    """Cleanup-only read of durable owner references; PID exit cannot discard them."""
    result = set()
    for target, _ in _suspension_files(home):
        saved = read(home, target.parent.name)
        if retained(saved):
            binding = saved["runtime"]
            if binding.get("kind") == "packaged":
                packaged_folder(binding)
                continue  # The existing application lifetime owner retains this payload.
            if binding.get("kind") != "generation":
                raise ValueError("Unrecognized suspended runtime; storage retained")
            for key in ("generation", "sourceGeneration"):
                value = binding.get(key)
                if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
                    raise ValueError("Unrecognized suspended runtime; storage retained")
                result.add(value)
    return result


def save(home, identity, record, check):
    """Write dedicated execution-suspension.json and neutralize any legacy control-state field.

    Preflights legacy decoding BEFORE the dedicated write (the sole commit
    point) and never calls `check()` or raises after the dedicated write has
    committed, so compare-and-set callers (such as cold cancellation) and
    in-memory state owners remain consistent.
    """
    from .host.config import write_private
    if record is None:
        raise ValueError("Saved execution suspension cannot be null")
    validate(record, identity)
    check()
    encoded = json.dumps({FIELD: exact(record)}, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode()) > MAX_BYTES:
        raise ValueError("Saved execution exceeds the private control-state bound")
    # Preflight legacy control-state.json before publishing so corrupt/symlinked
    # legacy files cannot fail AFTER the dedicated file has already committed.
    legacy = legacy_path(home, identity)
    neutralized_legacy = None
    try:
        legacy_raw = stable_bytes(legacy, missing=True)
        if legacy_raw is not None:
            legacy_data = decode_controls(legacy_raw)
            if FIELD in legacy_data:
                legacy_data.pop(FIELD, None)
                candidate = json.dumps(legacy_data, ensure_ascii=False, allow_nan=False)
                candidate.encode()  # Preflight UTF-8 encodability (e.g. lone surrogates) before commit.
                neutralized_legacy = candidate
    except (OSError, ValueError):
        # Dedicated file is authoritative; do not let damaged legacy controls
        # block saving or settling a live execution suspension.
        neutralized_legacy = None
    check()
    write_private(path(home, identity), encoded)
    if neutralized_legacy is not None:
        try:
            write_private(legacy, neutralized_legacy)
        except (OSError, ValueError):
            LOG.warning("Could not neutralize legacy executionSuspension in %s; dedicated file is authoritative.", legacy)


def child_workspace(record):
    value = record.get("workspace")
    if not isinstance(value, str):
        raise ValueError("Saved child ownership has no workspace")
    path = Path(value)
    if not path.is_absolute() or str(path.resolve(strict=True)) != value or not path.is_dir():
        raise ValueError("Saved child ownership workspace changed")
    return path


def child_references(record):
    """Direct native children retained by this pause's existing private owner."""
    rows = record.get("children")
    if not isinstance(rows, list):
        raise ValueError("Saved execution has no child ownership proof")
    identities = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"sessionId", "workspace", "delegation"}:
            raise ValueError("Saved child reference is malformed")
        identity, binding = row["sessionId"], row["delegation"]
        if (not isinstance(identity, str) or not identity or identity in identities
                or identity == record["sessionId"] or not isinstance(row["workspace"], str)
                or not isinstance(binding, dict)
                or binding.get("child_session_id") != identity
                or binding.get("parent_session_id") != record["sessionId"]
                or not isinstance(binding.get("tool_call_id"), str) or not binding["tool_call_id"]
                or not set(binding) <= {"parent_session_id", "child_session_id", "tool_call_id", "parallel_group_id"}):
            raise ValueError("Saved child reference lost its original parent or call")
        identities.add(identity)
    return rows


def with_child(record, reference):
    rows = child_references(record)
    previous = next((row for row in rows if row["sessionId"] == reference["sessionId"]), None)
    if previous is not None:
        if previous != reference:
            raise ValueError("The retained child reference changed")
        return record
    if record["state"] not in {"requested", "checkpointed"}:
        raise ValueError("This pause no longer accepts child checkpoints")
    updated = {**record, "children": [*rows, exact(reference)], "revision": record["revision"] + 1}
    child_references(updated)
    return updated


def _check_child_binding(parent_record, reference, record):
    if (record.get("kind") != "child" or record["delegation"] != reference["delegation"]
            or record["workspace"] != reference["workspace"]
            or any(record[key] != parent_record[key]
                   for key in ("runtime", "epoch", "interruptionRevision"))):
        raise ValueError("Saved child no longer belongs to this parent's pause")


def children_settled(home, parent_record, check_parent):
    """Read only this recorded child chain under its existing native writers.

    A terminal child can still own retained descendants. Missing child records
    are inert only after acquiring their writers. No record is changed here.
    """
    from amplifier_foundation.session.shared_state import SharedSessionStore
    seen = {parent_record["sessionId"]}

    def check_root():
        check_parent()
        if read(home, parent_record["sessionId"]) != parent_record:
            raise ValueError("Saved parent child ownership changed during inspection")

    def settled(parent_record, check_owner):
        check_owner()
        for reference in child_references(parent_record):
            identity = reference["sessionId"]
            if identity in seen:
                raise ValueError("Saved child ownership contains a cycle")
            seen.add(identity)
            check_owner()
            held = SharedSessionStore(child_workspace(reference), identity).acquire(app="amplifier-unified")
            try:
                def check():
                    check_owner()
                    held.check()
                check()
                record = read(home, identity)
                if record is not None:
                    _check_child_binding(parent_record, reference, record)
                    if retained(record) or not settled(record, check):
                        return False
                check()
                if read(home, identity) != record:
                    raise ValueError("Saved child ownership changed during inspection")
            finally:
                held.release()
        check_owner()
        return True

    return settled(parent_record, check_root)


async def cancel_saved_children(home, parent_session_id, check_parent):
    """Revoke retained descendants under their existing native session writers.

    This is cancellation only: no runtime is mounted and no native frame runs.
    The caller holds the original parent writer and has already settled its process.
    """
    from amplifier_foundation.session.shared_state import SharedSessionStore
    check_parent()
    parent_record = read(home, parent_session_id)
    if parent_record is None:
        raise ValueError("Saved parent child ownership is unavailable")
    seen = {parent_session_id}
    async def cancel_children(parent_record, check_owner):
        for reference in child_references(parent_record):
            identity = reference["sessionId"]
            if identity in seen:
                raise ValueError("Saved child ownership contains a cycle")
            seen.add(identity)
            check_owner()
            held = await SharedSessionStore(child_workspace(reference), identity).acquire_async(app="amplifier-unified")
            try:
                def check():
                    check_owner()
                    held.check()
                check()
                record = read(home, identity)
                if record is None:
                    # Registration precedes the child's first private write.
                    # Its absent frame is inert only after the writer is ours.
                    check()
                    if read(home, identity) is not None:
                        raise ValueError("Saved child appeared during cancellation")
                    continue
                _check_child_binding(parent_record, reference, record)
                await cancel_children(record, check)
                check()
                if read(home, identity) != record:
                    raise ValueError("Saved child ownership changed during cancellation")
                if retained(record):
                    save(home, identity, {**record, "state": "cancelled", "resumeAfterHandoff": False,
                         "revision": record["revision"] + 1}, check)
            finally:
                held.release()
    await cancel_children(parent_record, check_parent)
    return True


class Suspension:
    """Adapt the native checkpoint/claim capabilities to one existing owner."""

    def __init__(self, home, session, runtime, *, binding, interruption_revision,
                 check_writer, checkpoint, quiescent=None):
        self.home, self.session, self.runtime = Path(home), session, runtime
        self.identity = session.session_id
        self.binding = exact(binding)
        self.interruption_revision = interruption_revision
        self.check_writer, self.history_checkpoint = check_writer, checkpoint
        self.quiescent = quiescent
        self.record = read(home, self.identity)
        self.record_owned = pending(self.record)
        self.requested_epoch = None
        self.resumed_claim = None  # Live confirmation only; never recovered from a claimed file.
        self.stop_revision = interruption_revision()

    def check(self):
        self.check_writer()
        if self.runtime.stop_requested or self.interruption_revision() != self.stop_revision:
            raise ValueError("Stop superseded the saved execution")

    def current(self):
        self.check()
        saved = read(self.home, self.identity)
        if saved != self.record:
            raise ValueError("Saved execution changed; inspect its current owner")
        if saved and (saved.get('kind') == 'child' or self.record_owned
                      and (saved["runtime"] != self.binding
                           or saved["interruptionRevision"] != self.stop_revision)):
            raise ValueError("Saved execution runtime or Stop authority changed")
        return saved

    def store(self, record):
        save(self.home, self.identity, record, self.check)
        self.record = exact(record)
        # Set before any acknowledgement can fail. This live writer must still
        # fence its own unknown claim, unlike a later writer loading history.
        self.record_owned = True

    def requested(self):
        return bool(getattr(self.runtime, 'pause_epoch', None))

    def register_child(self, reference):
        record = self.current()
        if not record or not self.requested() or record["epoch"] != self.runtime.pause_epoch:
            raise ValueError("Child checkpoint has no current root pause")
        updated = with_child(record, reference)
        if updated is not record:
            self.store(updated)

    async def request(self, epoch, *, resume_after_handoff=False):
        if type(resume_after_handoff) is not bool:
            raise ValueError('Resume disposition must be a boolean')
        saved = self.current()
        resumed = bool(saved and saved['state'] == 'claimed'
            and self.resumed_claim == (saved['epoch'], saved['revision'],
                                       generation_id(saved))
            and (generation_id(saved) is None or
                 (self.runtime.generation or {}).get('id') == generation_id(saved))
            and not self.runtime.pause_epoch and self.runtime.suspended is None)
        if self.record_owned and retained(saved) and not resumed:
            if saved["epoch"] != epoch or saved.get('resumeAfterHandoff', False) != resume_after_handoff:
                raise ValueError("Another pause owns this execution")
            return self.status()
        if resumed and saved['epoch'] == epoch:
            return self.status()  # An old Pause receipt cannot pause the resumed turn again.
        if not isinstance(epoch, str) or not 1 <= len(epoch) <= 128 or not self.can_pause():
            raise ValueError("This execution does not support native suspension")
        if (saved and not self.record_owned and child_references(saved)
                and not children_settled(self.home, saved, self.check)):
            raise ValueError("Earlier delegated work still owns its pause; it was kept")
        self.check()
        self.store({"version": 1, "state": "requested", "epoch": epoch,
                    "sessionId": self.identity, "revision": (saved or {}).get('revision', 0) + 1,
                    "resumeAfterHandoff": resume_after_handoff,
                    "interruptionRevision": self.stop_revision, "runtime": self.binding, "children": []})
        self.resumed_claim = None
        # Save intent before native notification yields to the execution task.
        await self.runtime.request_pause(epoch)
        return self.status()

    async def checkpoint(self, frame):
        self.current()
        frame = exact(frame)
        epoch = self.runtime.pause_epoch
        if (not epoch or not self.record or self.record["epoch"] != epoch
                or self.record["state"] not in {"requested", "checkpointed"}):
            raise ValueError("The native checkpoint has no current pause request")
        messages = await self.history_checkpoint("paused")
        self.current()
        from amplifier_module_loop_streaming.suspension import fingerprint
        if messages is None or frame.get('history') != fingerprint(messages):
            raise ValueError('The saved native history does not match its continuation')
        self.store({**self.record, "state": "checkpointed", "frame": frame,
                    "revision": self.record["revision"] + 1})
        return True

    async def suspend(self, envelope):
        saved = self.current()
        envelope = exact(envelope)
        between = between_turns(envelope)
        if (not saved or saved["state"] not in ({'requested', 'paused'} if between else {'checkpointed', 'paused'})
                or envelope.get("session_id") != self.identity
                or envelope.get("epoch") != saved["epoch"]
                or (not between and (not isinstance(envelope.get('turn'), dict)
                    or envelope['turn'].get('continuation') != saved.get('frame')))
                or (between and saved['state'] == 'paused'
                    and envelope['boundary'] != saved['envelope'].get('boundary'))):
            raise ValueError("The live envelope does not belong to this saved boundary")
        children = self.session.coordinator.get_capability('live.children')
        if children is not None:
            children.assert_settled(self.identity)
        if between and saved['state'] == 'requested':
            # The parent completed normally. Save canonical history without
            # manufacturing a streaming frame or replaying that parent's input.
            messages = await self.history_checkpoint('paused')
            if self.current() != saved:
                raise ValueError('The live pause changed during its history checkpoint')
            from amplifier_module_loop_streaming.suspension import fingerprint
            if messages is None or fingerprint(messages) != envelope['boundary']['history']:
                raise ValueError('The saved native history does not match its live boundary')
        # Attribution can advance while paused, but the native frame/history may not.
        self.store({**saved, "state": "paused", "envelope": envelope,
                    "revision": saved["revision"] + 1})
        return True

    async def claim(self, frame):
        saved = self.current()
        if (not isinstance(frame, dict) or not saved or saved["state"] != "paused" or saved.get("frame") != frame
                or self.runtime.pause_epoch or self.runtime.suspended is not None):
            return False
        return await self._claim(saved)

    async def claim_live(self, envelope):
        saved = self.current()
        if (not saved or saved['state'] != 'paused' or not between_turns(envelope)
                or saved.get('envelope') != envelope or self.runtime.generation is not None
                or self.runtime.pause_epoch != saved['epoch']
                or self.runtime.suspended != envelope['boundary'] or not self.runtime.pause_ready):
            return False
        return await self._claim(saved)

    async def _claim(self, saved):
        # Persist before native dispatch. A lost reply is claimed/unknown, never retry authority.
        self.store({**saved, "state": "claimed", "resumeAfterHandoff": False,
                    "revision": saved["revision"] + 1})
        await self.runtime.emit('session.execution_resumed', epoch=saved['epoch'],
                                generation_id=generation_id(saved))
        current = self.current()
        self.resumed_claim = (current['epoch'], current['revision'], generation_id(saved))
        return True

    def restore(self):
        saved = self.current()
        if pending(saved):
            if saved["state"] != "paused":
                raise ValueError("Execution suspension is unconfirmed; no work was resumed")
            self.session.coordinator.register_capability("live.suspended_execution", exact(saved["envelope"]))

    def finish(self, state):
        if state not in {"cancelled", "completed"}:
            raise ValueError("Unknown execution disposition")
        saved = read(self.home, self.identity)
        if not self.record_owned or not retained(saved):
            return
        if saved != self.record or saved['runtime'] != self.binding:
            raise ValueError('The saved execution belongs to another owner')
        # Cancellation is allowed after Stop changes the epoch; writer identity is still mandatory.
        # Drop bulky active suspension payloads (envelope + frame.prepared_request)
        # once settled so control-state.json shrinks from ~19 MB back to ~1 KB while
        # preserving compact frame identity metadata.
        settled = {k: v for k, v in saved.items() if k != "envelope"}
        if isinstance(settled.get("frame"), dict) and "prepared_request" in settled["frame"]:
            settled["frame"] = {k: v for k, v in settled["frame"].items() if k != "prepared_request"}
        settled.update({"state": state, "resumeAfterHandoff": False,
                        "revision": saved["revision"] + 1})
        save(self.home, self.identity, settled, self.check_writer)
        self.record = read(self.home, self.identity)

    def can_pause(self):
        return bool(not self.runtime.closed and (self.runtime.generation or self.continuing())
                    and callable(getattr(self.runtime, 'pause_supported', None))
                    and self.runtime.pause_supported())

    def continuing(self):
        """Only actual live-loop work can need a boundary after the parent ends."""
        if not getattr(self.runtime, 'pause_between_turns_supported', False):
            return False
        loop = self.session.coordinator.get('orchestrator')
        operations = self.session.coordinator.get_capability('context.active_operations')
        return bool(self.runtime.queued_inputs or getattr(loop, 'pending', None)
                    or callable(operations) and operations())

    def status(self):
        saved = self.record if self.record_owned else None
        supported = callable(getattr(self.runtime, 'pause_supported', None)) and self.runtime.pause_supported()
        # No saved pause is not a completed execution. Its current native writer
        # can nevertheless prove that there is no work left to hand off.
        quiescent = False
        if saved is None and self.quiescent is not None and self.quiescent() is True:
            self.current()
            quiescent = (self.record is None or not child_references(self.record)
                         or children_settled(self.home, self.record, self.check))
        return {"supported": supported, "state": saved["state"] if saved else "running",
                "canPause": self.can_pause(), "quiescent": quiescent,
                'resumeAfterHandoff': bool(saved and saved.get('resumeAfterHandoff')),
                'interruptionRevision': saved['interruptionRevision'] if saved else self.stop_revision,
                **({'generationId': generation_id(saved)} if generation_id(saved) else {}),
                **({"epoch": saved["epoch"], "revision": saved["revision"]} if saved else {})}

    def install(self):
        self.restore()
        coordinator = self.session.coordinator
        coordinator.register_capability("execution.suspension", self)
        coordinator.register_capability("execution.resume", self.claim)
        coordinator.register_capability("live.suspend", self.suspend)
        coordinator.register_capability("live.resume", self.claim_live)
        coordinator.register_capability("web.execution.suspension", self)
        return self
