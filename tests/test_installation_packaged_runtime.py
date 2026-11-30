"""Native setup reuses its audited payload instead of downloading a new base."""
import asyncio

import pytest

from amplifier_web import consumer_updates, installation_runtime as setup, updates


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


def test_fresh_packaged_setup_and_status_need_no_dependency_project(tmp_path, selection):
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
