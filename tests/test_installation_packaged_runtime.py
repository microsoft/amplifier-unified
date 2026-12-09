"""Installed runtime preparation reuses its qualified complete payload."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_updates, installation_runtime as setup, updates
from amplifier_web import update_health as health


@pytest.fixture
def selection(monkeypatch):
    record = {"version": "99.1.0", "revision": "a" * 40,
              "consumerBundle": {"manifestSha256": "b" * 64},
              "componentGraph": [{"name": "amplifier-core"}, {"name": "amplifier-unified"}]}
    calls = []
    def selected(home):
        calls.append(home)
        return record
    monkeypatch.setattr(consumer_updates, "running_qualification", selected)
    monkeypatch.setattr(setup, "_needs_connection", lambda home: True)
    async def download(*args, **kwargs):
        pytest.fail("An audited complete payload must not invoke dependency acquisition")
    monkeypatch.setattr(updates, "process", download)
    monkeypatch.setattr(setup, "_prepare_baseline", download)
    monkeypatch.setattr(updates.UpdateManager, "validate", download)
    return record, calls


def test_qualified_packaged_runtime_and_status_need_no_dependency_project(tmp_path, selection):
    record, calls = selection
    result = asyncio.run(setup.prepare(tmp_path))
    assert result == setup.status(tmp_path)
    assert result["ok"] and result["prepared"] and result["packaged"]
    assert result["version"] == record["version"]
    assert result["bundleSha256"] == record["consumerBundle"]["manifestSha256"]
    assert result["packageCount"] == 2
    assert result["connectionRequired"] and result["workerReady"] is False
    assert result["modelRequestSent"] is False and result["profileCount"] == 0
    assert calls == [tmp_path, tmp_path]
    assert not (tmp_path / "runtime").exists()
    assert updates.active_release(tmp_path) == {}


@pytest.mark.parametrize("operation", ["status", "prepare"])
@pytest.mark.parametrize("failure", ["missing receipt", "wrong interpreter", "changed payload"])
def test_invalid_selected_payload_never_falls_through_to_download(tmp_path, monkeypatch, selection, operation, failure):
    def invalid(home):
        raise ValueError(failure)
    monkeypatch.setattr(consumer_updates, "running_qualification", invalid)
    with pytest.raises(ValueError, match=failure):
        if operation == "prepare":
            asyncio.run(setup.prepare(tmp_path))
        else:
            setup.status(tmp_path)
    assert updates.active_release(tmp_path) == {}


def test_explicit_extension_generation_keeps_its_existing_verification(tmp_path, monkeypatch, selection):
    record, calls = selection
    monkeypatch.setattr(updates, "active_release", lambda home: {"current": "extension"})
    expected = {"ok": False, "prepared": False, "generation": "extension"}
    inspected = []
    def inspect(home, generation):
        inspected.append((home, generation))
        return expected
    monkeypatch.setattr(setup, "_inspect", inspect)
    assert setup.status(tmp_path) == expected
    assert asyncio.run(setup.prepare(tmp_path)) == expected
    assert inspected == [(tmp_path, "extension"), (tmp_path, "extension")]
    assert calls == []


def test_environment_without_the_installed_proof_is_not_prepared(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(tmp_path / "unproven"))
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
    async def forbidden(*args, **kwargs):
        pytest.fail("An incomplete payload selection cannot download a replacement")
    monkeypatch.setattr(setup, "_prepare_baseline", forbidden)
    with pytest.raises(ValueError, match="Incomplete consumer runtime selection"):
        asyncio.run(setup.prepare(tmp_path))


@pytest.mark.parametrize("connection_required", [False, True])
def test_packaged_setup_health_uses_one_canonical_read_without_legacy_receipts(
        tmp_path, monkeypatch, selection, connection_required):
    from amplifier_web import runtime_environment
    record, calls = selection
    monkeypatch.setattr(setup, "_needs_connection", lambda home: connection_required)
    def legacy_receipt(*args):
        pytest.fail("A packaged inventory needs no legacy dependency receipt")
    monkeypatch.setattr(runtime_environment, "receipt_directory", legacy_receipt)
    proof = health.setup_evidence(SimpleNamespace(home=tmp_path))
    assert proof == {"setupRecord": True, "packageCount": len(record["componentGraph"])}
    assert calls == [tmp_path]  # No second inventory read or a synthesized receipt.
    checked = {"phase": "checked", "sequence": {"stage": "complete"},
               "application": {"status": "current"}, "items": []}
    status = health.current(checked, proof)
    assert status["status"] == "current" and status["actionRequired"] is False
    assert "installed as recorded" in status["detail"] and "qualified" not in status["detail"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("bundle_digest", [None, "", "changed"])
def test_packaged_setup_health_needs_its_verified_bundle_identity(tmp_path, selection, bundle_digest):
    record, _ = selection
    record["consumerBundle"]["manifestSha256"] = bundle_digest
    assert health.setup_evidence(SimpleNamespace(home=tmp_path)) == {}


def test_packaged_setup_health_keeps_a_refused_payload_unverified(tmp_path, monkeypatch, selection):
    def invalid(home):
        raise ValueError("Selected payload changed")
    monkeypatch.setattr(consumer_updates, "running_qualification", invalid)
    assert health.setup_evidence(SimpleNamespace(home=tmp_path)) == {}


@pytest.mark.parametrize("pointer", [{"current": "b" * 32}, {"previous": "b" * 32}])
def test_packaged_setup_health_never_replaces_a_generation_proof(tmp_path, monkeypatch, selection, pointer):
    _, calls = selection
    monkeypatch.setattr(updates, "active_release", lambda home: pointer)
    assert health.setup_evidence(SimpleNamespace(home=tmp_path)) == {}
    assert calls == []


def test_packaged_setup_health_rechecks_the_selection_after_inventory(tmp_path, monkeypatch, selection):
    record, calls = selection
    def selected(home):
        calls.append(home)
        pointer = home / "updates/active.json"
        pointer.parent.mkdir()
        pointer.write_text(json.dumps({"current": "b" * 32}))
        return record
    monkeypatch.setattr(consumer_updates, "running_qualification", selected)
    assert health.setup_evidence(SimpleNamespace(home=tmp_path)) == {}
    assert calls == [tmp_path]


def test_packaged_setup_health_needs_current_check_and_never_authorizes_preparation(tmp_path, selection):
    from amplifier_web.update_partial import Preparation
    manager = SimpleNamespace(home=tmp_path)
    proof = health.setup_evidence(manager)
    assert proof.get("setupRecord") is True
    failure = {"kind": "ecosystem", "status": "failed", "at": 5, "phase": "ecosystem-validation"}
    state = {"phase": "checked", "sequence": {"stage": "included"},
             "application": {"status": "current"}, "items": [],
             "diagnostics": {"activeFailures": {"one": {"latest": failure}}}}
    assert health.current(state, proof)["status"] == "unchecked"
    state['sequence']['stage'] = 'complete'
    current = health.current(state, proof)
    assert current['status'] == 'current' and 'qualified' not in current['detail']
    assert failure['status'] == 'failed'
    stage = tmp_path / "candidate"
    with pytest.raises(ValueError, match="verified working component generation"):
        asyncio.run(Preparation(manager, stage, []).verify_baseline())
    assert not stage.exists() and updates.active_release(tmp_path) == {}


@pytest.mark.parametrize('inventory', ['verified', 'changed'])
def test_current_packaged_app_has_no_incident_from_an_old_lock_or_restart_record(
        tmp_path, monkeypatch, selection, inventory):
    """A no-generation .142.9 installation need not review an old failed candidate.

    A stale .142.7 restart receipt is not its installation authority either.
    The existing complete-payload reader owns what is installed now.
    """
    from amplifier_web.attention import snapshot
    record, calls = selection
    record['version'] = '0.142.9'
    failure = {'id': '1' * 32, 'attemptId': 'bc4131dddd65496aa62046cfa5ae3ea6',
               'kind': 'ecosystem', 'phase': 'ecosystem-runtime-lock', 'status': 'failed',
               'at': 1796741823.152479, 'exitCode': 2, 'errorType': 'CommandFailure'}
    diagnostics = {'events': [failure], 'lastFailure': failure,
                   'activeFailures': {'old': {'latest': failure}},
                   'failureDispositions': [{'status': 'acknowledged-uncertainty',
                                            'latestFailure': failure}]}
    state = {'phase': 'checked', 'error': None, 'release': None, 'available': 0,
             'items': [], 'sequence': {'stage': 'complete', 'install': False},
             'application': {'current': '0.142.9', 'latest': '0.142.9', 'status': 'current',
                             'runningRevision': record['revision'], 'revision': record['revision']},
             'applicationResult': {'version': '0.142.7', 'revision': 'b' * 40,
                                   'phase': 'restart-ack', 'attemptId': '2' * 32},
             'pendingApp': None, 'pendingRelease': None, 'pendingReplacement': None,
             'pendingRestart': None, 'drain': {'phase': 'released'}, 'diagnostics': diagnostics}
    before = copy.deepcopy(state)
    manager = SimpleNamespace(home=tmp_path, service=SimpleNamespace(state={'updates': state}))
    if inventory == 'changed':
        def changed(home):
            raise ValueError('Selected payload changed')
        monkeypatch.setattr(consumer_updates, 'running_qualification', changed)
    proof = health.setup_evidence(manager)
    manager._active_update_evidence = proof
    health.publish(manager)
    current = state.pop('currentStatus')
    assert state == before and updates.active_release(tmp_path) == {}
    assert 'selectedFailure' not in current and 'failureDisposition' not in current
    if inventory == 'verified':
        assert calls == [tmp_path]
        assert current['status'] == 'current' and not current['actionRequired']
        assert 'installed as recorded' in current['detail'] and 'qualified' not in current['detail']
        assert snapshot({'updates': {**state, 'currentStatus': current}})['badgeUnread'] == 0
    else:
        assert not proof and current['status'] == 'unverified' and current['actionRequired']
        assert current['title'] == 'Component verification is incomplete'
