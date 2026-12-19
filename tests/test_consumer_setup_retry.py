"""A known failed preparation can retry without replaying uncertain effects."""
import json
import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_setup_discovery import account, script  # noqa: F401
from test_consumer_updates import SOURCE, TARGET, VERSION

from amplifier_web import consumer_adoption as adoption
from amplifier_web import consumer_installation as installation
from amplifier_web import consumer_online_setup as online
from amplifier_web import consumer_setup_discovery as discovery
from amplifier_web import consumer_setup_operations as operations

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX preparation; Windows has its own owner")


@pytest.fixture
async def failed(script, delivery, monkeypatch, request):
    private = getattr(request, "param", False)
    if private:
        script.paths["shared"].chmod(0o775)
    found = discovery.discover(script.destination)
    value = {"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
             "destination": str(script.destination), "delivery": delivery[1], "revision": SOURCE,
             "version": VERSION, "target": TARGET, "selection": found["selection"],
             "releaseChannel": "recommended"}
    if private:
        value["makeSharedPrivate"] = True
    failure = AsyncMock(side_effect=ValueError("Existing configuration work needs its original owner before setup."))
    monkeypatch.setattr(adoption, "prepare_existing", failure)
    result = await operations.prepare(value)
    assert result["status"] == "failed" and failure.await_count == 1
    raw = {name: (script.destination / name).read_bytes()
           for name in (operations.RECORD, installation.RECORD)}
    return script, value, result, raw


def prepared(script):
    value = installation._read(script.destination / installation.RECORD)
    return {"home": str(script.paths["home"]), "launcher": value["launcher"],
            "network": {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:8941"}}


async def test_discovery_offers_fresh_selection_but_observation_keeps_failed_receipt(failed, monkeypatch):
    script, _, result, raw = failed
    monkeypatch.setattr(adoption, "prepare_existing", AsyncMock(side_effect=AssertionError("Discovery repeated preparation")))
    found = await operations.discover(script.destination)
    assert found["kind"] == "script" and found["status"] == "available" and found["ok"]
    assert found["operation"] is None and found["selection"]
    assert await operations.observe(result["operation"]) == result
    assert {name: (script.destination / name).read_bytes() for name in raw} == raw


@pytest.mark.parametrize("failed", [False, True], indirect=True)
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("bound", [False, True])
async def test_online_explicit_retry_uses_incoming_release_and_preserves_originals(failed, monkeypatch, legacy, bound):
    script, request, first, raw = failed
    if legacy:
        record = installation._read(script.destination / installation.RECORD)
        record["launcher"] = str(script.destination / "bin/amplifier-unified")
        installation._write(script.destination / installation.RECORD, record)
        raw[installation.RECORD] = (script.destination / installation.RECORD).read_bytes()
    original_service = script.service.read_bytes()
    call = AsyncMock(return_value=prepared(script))
    monkeypatch.setattr(adoption, "prepare_existing", call)
    # A corrected release is a new selection, not reuse of the failed package.
    version, revision = "100.0.0", "d" * 40
    delivery = {**request["delivery"], "url": request["delivery"]["url"].replace(VERSION, version)}
    value = {**{key: request[key] for key in ("schemaVersion", "destination", "archive", "target")},
             "action": "install", "channel": "recommended", "version": version,
             "revision": revision, "delivery": delivery, "adoptExisting": True,
             "makeSharedPrivate": request.get("makeSharedPrivate", False), "noOpen": True}
    if bound:
        found = await online.run({**value, "action": "discover"})
        assert found["kind"] == "script" and found["operation"] is None
        value["confirmPlan"] = True
        plan = await online.run({**value, "action": "plan"})
        assert plan["selection"] == found["selection"]
        assert plan["plan"]["action"] == "update" and plan["plan"]["canConfirm"]
        assert plan["plan"]["installedVersion"] == "0.137.2"
        value.update(selection=plan["selection"], confirmation=plan["confirmation"])
        assert {name: (script.destination / name).read_bytes() for name in raw} == raw
        assert not list(script.destination.glob("repair-*"))
    awaiting = await online.run(value)
    assert awaiting["status"] == "confirmation-required" and call.await_count == 0
    # Stop at the ordinary activation boundary: its effects are independently tested.
    activate = AsyncMock(side_effect=operations.observe)
    monkeypatch.setattr(operations, "activate", activate)
    result = await online.run({**value, "yes": True})
    assert result["status"] == "prepared" and result["operation"] != first["operation"]
    assert call.await_count == activate.await_count == 1
    assert call.call_args.kwargs["version"] == version
    assert call.call_args.kwargs["revision"] == revision
    assert call.call_args.kwargs["delivery"] == delivery
    folder = installation.repair_folder(script.destination, first["operation"]["id"])
    assert (folder / "previous-operation.json").read_bytes() == raw[operations.RECORD]
    assert (folder / "previous-installation.json").read_bytes() == raw[installation.RECORD]
    assert json.loads((folder / "previous-operation.json").read_bytes())["phase"] == "failed"
    assert script.service.read_bytes() == original_service
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o700
    assert not (script.paths["home"] / installation.BINDING).exists()
    assert installation._read(script.destination / installation.RECORD)["launcher"] == json.loads(raw[installation.RECORD])["launcher"]


async def test_second_pre_payload_refusal_can_retry_without_rereading_earlier_receipts(failed, monkeypatch):
    script, request, first, raw = failed
    for _ in range(2):
        found = await operations.discover(script.destination)
        result = await operations.prepare({**request, "selection": found["selection"]})
        assert result["status"] == "failed" and result["operation"] != first["operation"]
    previous = installation._read(script.destination / operations.RECORD)["priorPreparations"]
    assert len(previous) == 2
    folder = installation.repair_folder(script.destination, first["operation"]["id"])
    assert (folder / "previous-operation.json").read_bytes() == raw[operations.RECORD]
    original_read = discovery._read
    def current_only(path):
        assert path.parent == script.destination or path.parent not in {
            installation.repair_folder(script.destination, item) for item in previous}
        return original_read(path)
    monkeypatch.setattr(discovery, "_read", current_only)
    assert (await operations.discover(script.destination))["status"] == "available"
    plan = await online.run({**request, "action": "plan", "channel": "recommended", "confirmPlan": True})
    assert plan["plan"]["canConfirm"] and plan["plan"]["installedVersion"] == "0.137.2"


@pytest.mark.parametrize("change", ["unknown", "preparing", "privacy-unknown", "privacy-started",
                                    "privacy-missing", "privacy-malformed", "privacy-foreign",
                                    "bootstrap", "backup", "binding", "extra", "advanced-record",
                                    "saved-home", "foreign-paths", "record-link", "foreign-root"])
async def test_uncertain_partial_or_changed_preparations_are_not_retryable(failed, monkeypatch, change):
    script, request, first, _ = failed
    root = script.destination
    saved = installation._read(root / operations.RECORD)
    if change in {"unknown", "preparing"}:
        saved["phase"] = change
    elif change == "privacy-missing":
        saved["sharedFolderPrivacy"] = {}
    elif change == "privacy-malformed":
        saved["sharedFolderPrivacy"] = None
    elif change == "privacy-foreign":
        saved["sharedFolderPrivacy"] = {"status": "completed", "path": "/another-folder"}
    elif change.startswith("privacy-"):
        saved["sharedFolderPrivacy"] = {"status": change.removeprefix("privacy-")}
    elif change == "saved-home":
        saved["home"] = str(script.paths["home"])
    elif change in {"bootstrap", "backup", "extra"}:
        (root / {"backup": "adoption-backup", "extra": "unowned"}.get(change, change)).mkdir()
    elif change == "binding":
        installation._write(script.paths["home"] / installation.BINDING, {"schemaVersion": 1, "root": str(root)})
    elif change in {"advanced-record", "foreign-paths"}:
        identity = installation._read(root / installation.RECORD)
        if change == "advanced-record":
            identity["phase"] = "prepared"
        else:
            identity["paths"]["home"] = str(root.parent / "another-home")
            identity["home"] = identity["paths"]["home"]
        installation._write(root / installation.RECORD, identity)
    elif change == "record-link":
        record = root / installation.RECORD
        moved = root.parent / "other-record.json"
        record.rename(moved)
        record.symlink_to(moved)
    else:
        original = Path.stat
        def foreign(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == root:
                fields = list(info)
                fields[4] += 1
                return os.stat_result(fields)
            return info
        monkeypatch.setattr(Path, "stat", foreign)
    installation._write(root / operations.RECORD, saved)
    call = AsyncMock(side_effect=AssertionError("An uncertain or partial operation was retried"))
    monkeypatch.setattr(adoption, "prepare_existing", call)
    result = await operations.discover(root)
    assert result["operation"] == first["operation"] and not result.get("selection")
    assert result["status"] in {"failed", "unknown"}
    assert call.await_count == 0 and not list(root.glob("repair-*"))


@pytest.mark.parametrize("change", ["service", "downgrade", "binding", "extra-file"])
async def test_retry_rechecks_current_selection_before_preserving_or_replacing_records(failed, monkeypatch, change):
    script, request, _, raw = failed
    found = await operations.discover(script.destination)
    if change == "service":
        script.service.write_bytes(script.service.read_bytes().replace(b"RestartSec=5", b"RestartSec=7"))
    elif change == "downgrade":
        script.metadata.write_text("Name: amplifier-unified\nVersion: 999.0.0\n")
        found = await operations.discover(script.destination)
    elif change == "binding":
        installation._write(script.paths["home"] / installation.BINDING,
                            {"schemaVersion": 1, "root": str(script.destination)})
    else:
        (script.destination / "unexpected").write_text("keep")
    monkeypatch.setattr(adoption, "prepare_existing", AsyncMock(side_effect=AssertionError("Changed selection ran")))
    with pytest.raises((ValueError, FileNotFoundError)):
        await operations.prepare({**request, "selection": found["selection"]})
    assert {name: (script.destination / name).read_bytes() for name in raw} == raw
    assert not list(script.destination.glob("repair-*"))


async def test_retry_revalidates_again_inside_operation_lock(failed, monkeypatch):
    script, request, _, raw = failed
    found = await operations.discover(script.destination)
    original = operations._preparation_retry
    calls = 0
    def changed_on_lock(root, saved):
        nonlocal calls
        calls += 1
        if calls == 2:
            script.service.write_bytes(script.service.read_bytes().replace(b"RestartSec=5", b"RestartSec=7"))
        return original(root, saved)
    monkeypatch.setattr(operations, "_preparation_retry", changed_on_lock)
    with pytest.raises(ValueError, match="changed"):
        await operations.prepare({**request, "selection": found["selection"]})
    assert {name: (script.destination / name).read_bytes() for name in raw} == raw
    assert not list(script.destination.glob("repair-*"))


async def test_retry_resolves_only_through_operation_owner(failed):
    script, _, _, _ = failed
    found = await operations.discover(script.destination)
    assert operations.resolve_selection(found["selection"], script.destination) == {
        **script.paths, "bootstrap": script.prefix}
    # Neither a retry witness nor the presence of journals relaxes the ordinary
    # resolver's empty-destination requirement.
    with pytest.raises(ValueError, match="already contains files"):
        discovery.resolve(found["selection"], script.destination)


@pytest.mark.parametrize("token", ["missing", "wrong", "ordinary"])
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared-folder permission recovery")
async def test_retry_resolver_refuses_missing_wrong_or_ordinary_selection(failed, token):
    script, _, _, raw = failed
    script.paths["shared"].chmod(0o775)
    found = await operations.discover(script.destination)
    _, identity, _ = discovery._discover(script.destination, reserved=True)
    selection = {"missing": None, "wrong": {"schemaVersion": 1, "identity": "0" * 64},
                 "ordinary": discovery._selection(identity)}[token]
    assert selection != found["selection"]
    with pytest.raises(ValueError, match="changed after it was selected"):
        operations.resolve_selection(selection, script.destination, allow_private_folder=True)
    assert {name: (script.destination / name).read_bytes() for name in raw} == raw
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o775
    assert not list(script.destination.glob("repair-*"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared-folder permission recovery")
async def test_retry_resolver_requires_private_folder_consent_without_effects(failed):
    script, _, _, raw = failed
    script.paths["shared"].chmod(0o775)
    found = await operations.discover(script.destination)
    assert found["sharedFolderPrivacy"]
    with pytest.raises(ValueError, match="Confirm making the Amplifier folder private"):
        operations.resolve_selection(found["selection"], script.destination)
    assert operations.resolve_selection(found["selection"], script.destination, allow_private_folder=True) == {
        **script.paths, "bootstrap": script.prefix}
    assert {name: (script.destination / name).read_bytes() for name in raw} == raw
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o775
    assert not list(script.destination.glob("repair-*"))


@pytest.mark.parametrize("failed", [False, True], indirect=True)
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared-folder permission recovery")
async def test_online_retry_privatizes_current_shared_folder_with_canonical_selection(failed, monkeypatch):
    script, request, first, raw = failed
    root = script.destination
    script.paths["shared"].chmod(0o775)
    service = script.service.read_bytes()
    found = await online.run({**request, "action": "discover"})
    assert found["kind"] == "script" and found["operation"] is None
    value = {**{key: item for key, item in request.items() if key != "makeSharedPrivate"},
             "action": "plan", "channel": "recommended", "confirmPlan": True, "noOpen": True}
    plan = await online.run(value)
    assert plan["selection"] == found["selection"]
    assert plan["plan"]["canConfirm"] and plan["plan"]["requiresPrivateFolder"]
    _, identity, _ = discovery._discover(root, reserved=True)
    canonical_selection = discovery._selection(identity)
    assert canonical_selection != plan["selection"]
    assert {name: (root / name).read_bytes() for name in raw} == raw

    actual = discovery.make_shared_private
    secured = []

    def secure(selection, destination):
        assert selection == canonical_selection and destination == root
        proof = actual(selection, destination)
        secured.append(proof)
        return proof

    async def prepare_existing(*args, **kwargs):
        saved = operations.read(root / operations.RECORD)
        assert saved["phase"] == "preparing"
        assert saved["sharedFolderPrivacy"] == {"status": "completed", **secured[0]}
        assert script.paths["shared"].stat().st_mode & 0o777 == 0o700
        assert kwargs["expected_ownership"] == identity["ownershipDirectory"]
        return prepared(script)

    monkeypatch.setattr(discovery, "make_shared_private", secure)
    call = AsyncMock(side_effect=prepare_existing)
    monkeypatch.setattr(adoption, "prepare_existing", call)
    activate = AsyncMock(side_effect=operations.observe)
    monkeypatch.setattr(operations, "activate", activate)
    confirm = {**value, "action": "install", "yes": True, "selection": plan["selection"],
               "confirmation": plan["confirmation"]}
    awaiting = await online.run(confirm)
    assert awaiting["status"] == "confirmation-required" and not secured
    assert call.await_count == 0
    result = await online.run({**confirm, "privateFolderConsent": True})
    assert result["status"] == "prepared" and result["operation"] != first["operation"]
    assert call.await_count == activate.await_count == len(secured) == 1
    folder = installation.repair_folder(root, first["operation"]["id"])
    assert (folder / "previous-operation.json").read_bytes() == raw[operations.RECORD]
    assert (folder / "previous-installation.json").read_bytes() == raw[installation.RECORD]
    assert script.service.read_bytes() == service
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared-folder permission recovery")
async def test_retry_after_privatization_uses_new_journals_and_private_folder_witness(failed, monkeypatch):
    script, request, _, _ = failed
    script.paths["shared"].chmod(0o775)
    value = {**request, "action": "plan", "channel": "recommended", "confirmPlan": True, "noOpen": True}
    plan = await online.run(value)
    assert plan["plan"]["requiresPrivateFolder"]
    # The fixture still refuses payload preparation, after the real privacy change.
    refused = await online.run({**value, "action": "install", "yes": True,
                               "selection": plan["selection"], "confirmation": plan["confirmation"],
                               "privateFolderConsent": True})
    assert refused["status"] == "failed"
    saved = operations.read(script.destination / operations.RECORD)
    assert saved["sharedFolderPrivacy"]["status"] == "completed"
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o700
    next_plan = await online.run(value)
    assert next_plan["plan"]["canConfirm"] and not next_plan["plan"]["requiresPrivateFolder"]
    assert next_plan["selection"] != plan["selection"]
    with pytest.raises(ValueError, match="changed after it was selected"):
        operations.resolve_selection(plan["selection"], script.destination, allow_private_folder=True)
    assert operations.resolve_selection(next_plan["selection"], script.destination) == {
        **script.paths, "bootstrap": script.prefix}
    call = AsyncMock(return_value=prepared(script))
    monkeypatch.setattr(adoption, "prepare_existing", call)
    monkeypatch.setattr(operations, "activate", AsyncMock(side_effect=operations.observe))
    result = await online.run({**value, "action": "install", "yes": True,
                              "selection": next_plan["selection"], "confirmation": next_plan["confirmation"]})
    assert result["status"] == "prepared" and call.await_count == 1
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o700


def change_preparation(script, change):
    root = script.destination
    if change == "extra-file":
        (root / "unowned.txt").write_text("keep this file")
    elif change == "partial-payload":
        (root / "bootstrap").mkdir(mode=0o700)
        (root / "bootstrap/partial").write_text("keep this payload")
    elif change == "directory":
        retained = root.with_name("retained-preparation")
        root.rename(retained)
        shutil.copytree(retained, root)
    elif change == "permissions":
        root.chmod(0o755)
    elif change == "service":
        script.service.write_bytes(script.service.read_bytes().replace(b"RestartSec=5", b"RestartSec=7"))
    elif change == "ownership":
        ownership = script.paths["ownership"]
        ownership.rename(ownership.with_name("retained-ownership"))
        ownership.mkdir(mode=0o700)
    elif change == "installation":
        identity = installation._read(root / installation.RECORD)
        identity["launcher"] = str(root / "bin/amplifier-unified")
        installation._write(root / installation.RECORD, identity)
    else:
        saved = operations.read(root / operations.RECORD)
        saved.update({"phase": "unknown"} if change == "unknown" else {"message": "changed preparation"})
        operations._save(root, saved)


@pytest.mark.parametrize("stage", ["version-lookup", "confirmation", "locked-retry"])
@pytest.mark.parametrize("change", ["extra-file", "partial-payload", "directory", "service",
                                   "permissions", "ownership", "operation", "installation", "unknown"])
async def test_online_retry_revalidates_preparation_at_every_boundary(failed, monkeypatch, stage, change):
    script, request, _, _ = failed
    root = script.destination
    value = {**request, "action": "plan", "channel": "recommended", "confirmPlan": True, "noOpen": True}
    call = AsyncMock(side_effect=AssertionError("A changed preparation reached payload preparation"))
    monkeypatch.setattr(adoption, "prepare_existing", call)
    kept = {}

    def mutate():
        change_preparation(script, change)
        kept.update({path: path.read_bytes() for path in root.rglob("*") if path.is_file()})
        kept[script.service] = script.service.read_bytes()

    if stage == "version-lookup":
        original = operations.discover

        async def changed(destination):
            found = await original(destination)
            assert found["kind"] == "script" and found["operation"] is None
            mutate()
            return found

        monkeypatch.setattr(operations, "discover", changed)
    else:
        plan = await online.run(value)
        assert plan["plan"]["canConfirm"]
        value.update(action="install", yes=True, selection=plan["selection"], confirmation=plan["confirmation"])
        if stage == "confirmation":
            mutate()
        else:
            original = operations.FileLock

            @contextmanager
            def changed(*args, **kwargs):
                with original(*args, **kwargs) as held:
                    mutate()
                    yield held

            monkeypatch.setattr(operations, "FileLock", changed)
    with pytest.raises(ValueError):
        await online.run(value)
    assert call.await_count == 0 and kept
    assert {path: path.read_bytes() for path in kept} == kept
    assert not list(root.glob("repair-*"))


async def test_retry_refuses_directory_replaced_during_selection_read(failed, monkeypatch):
    script, _, first, raw = failed
    original = discovery._discover

    def replaced(destination, **kwargs):
        found = original(destination, **kwargs)
        retained = destination.with_name("retained-preparation")
        destination.rename(retained)
        shutil.copytree(retained, destination)
        return found

    monkeypatch.setattr(discovery, "_discover", replaced)
    found = await operations.discover(script.destination)
    assert found["operation"] == first["operation"] and not found.get("selection")
    assert {name: (script.destination / name).read_bytes() for name in raw} == raw
