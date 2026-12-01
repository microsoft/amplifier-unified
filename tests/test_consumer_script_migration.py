"""Migration qualification cannot use a normal account or replace prior state."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("consumer_script_migration",
    Path(__file__).parent / "fixtures/consumer_script_migration.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


@pytest.fixture
def resource(tmp_path, monkeypatch):
    account = tmp_path / "task-account"
    account.mkdir()
    monkeypatch.setattr(Path, "home", lambda: account)
    monkeypatch.setattr(fixture.sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: 20073, raising=False)
    monkeypatch.setenv("AMPLIFIER_CONSUMER_SCRIPT_TRIAL", "a" * 32)
    path = tmp_path / "resource.json"
    path.write_text(json.dumps({"kind": "owned-consumer-installation-trial", "uid": 20073,
                               "home": str(account), "taskId": "a" * 32}))
    return path, account


@pytest.mark.parametrize("fault", ["normal-account", "missing-opt-in", "different-home"])
def test_migration_fixture_requires_owned_account_before_any_effect(resource, monkeypatch, fault):
    path, account = resource
    if fault == "normal-account":
        monkeypatch.setattr(os, "getuid", lambda: 1000)
    elif fault == "missing-opt-in":
        monkeypatch.delenv("AMPLIFIER_CONSUMER_SCRIPT_TRIAL")
    else:
        value = json.loads(path.read_bytes()); value["home"] += "-other"
        path.write_text(json.dumps(value))
    monkeypatch.setattr(fixture.subprocess, "run", lambda *args, **kwargs: pytest.fail("No process allowed"))
    with pytest.raises(RuntimeError, match="explicitly owned"):
        fixture.main(SimpleNamespace(resource=path))
    assert not list(account.iterdir())


def test_existing_account_state_is_never_replaced(resource, monkeypatch):
    path, account = resource
    (account / ".amplifier").mkdir()
    marker = account / ".amplifier/keep"
    marker.write_text("existing shared settings")
    # environment() is a child-process-only setup; keep this test's environment
    # under monkeypatch ownership while retaining its filesystem guard.
    monkeypatch.setattr(fixture, "environment", lambda: (
        account / ".amplifier-unified", account / ".amplifier", account / "workspace"))
    monkeypatch.setattr(fixture.subprocess, "run", lambda *args, **kwargs: pytest.fail("No process allowed"))
    with pytest.raises(RuntimeError, match="fresh task account"):
        fixture.main(SimpleNamespace(resource=path))
    assert marker.read_text() == "existing shared settings"


async def test_retention_probe_uses_real_private_history_and_keeps_held_stop(resource, monkeypatch):
    path, account = resource
    monkeypatch.setattr(os, "getuid", lambda: account.stat().st_uid)
    monkeypatch.setattr(fixture, "guarded", lambda ignored: json.loads(path.read_bytes()))
    home, shared, workspace = account / "app", account / "shared", account / "workspace"
    for folder in (home, shared, workspace):
        folder.mkdir(mode=0o700)
    for name, folder in {"AMPLIFIER_WEB_HOME": home, "AMPLIFIER_HOME": shared,
                         "AMPLIFIER_SESSION_STATE_HOME": account / "ownership"}.items():
        monkeypatch.setenv(name, str(folder))
    monkeypatch.setattr(fixture, "environment", lambda: (home, shared, workspace))
    from amplifier_web.consumer_network import prepare_consumer_network
    prepare_consumer_network(home)
    identity = account / "fixture-identity.json"
    assert not (account / "ownership").exists()
    before = await fixture.retained_state(path, identity, seed=True)
    assert (account / "ownership").is_dir()
    after = await fixture.retained_state(path, identity, seed=False)
    assert after == before
    assert before["state"]["interruptionRevision"] > 0
    assert before["state"]["queuedMessages"]["status"] == "held"
    assert before["runtimeStarted"] is False
    assert any(name.endswith("transcript.jsonl") for name in before["files"])


def test_api_migration_phases_bind_one_saved_chat_and_exact_versions(resource, monkeypatch):
    path, account = resource
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "fixtures"))
    # Real invocation requires the resource itself inside the disposable account.
    owned_resource = account / "resource.json"
    owned_resource.write_bytes(path.read_bytes())
    args = SimpleNamespace(resource=owned_resource, connection_file=account / "connection.json",
        api_case="linux-script", legacy_version="0.137.7", legacy_revision="a" * 40,
        candidate_version="0.138.0", candidate_revision="b" * 40,
        before_nonce="BEFORE-MIGRATION-1234", after_nonce="AFTER-MIGRATION-1234")
    requests = fixture.api_requests(args, {}, account / "proof", account / "Packaged Amplifier")
    before, after = requests["api-before"], requests["api-after"]
    assert before["operation"] == "seed" and "installationRoot" not in before
    assert after["operation"] == "chat" and after["expectedRevision"] == "b" * 40
    assert before["privateDirectory"] == after["privateDirectory"] and before["case"] == after["case"]
    assert before["nonce"] != after["nonce"]
    assert requests["api-observe"]["operation"] == "observe"
    assert requests["api-cleanup"]["operation"] == "cleanup"
    assert "connectionFile" not in after
    assert not (account / "proof").exists()
    args.after_nonce = args.before_nonce
    with pytest.raises(ValueError, match="different"):
        fixture.api_requests(args, {}, account / "proof", account / "Packaged Amplifier")


def test_script_baseline_uses_ordinary_stopped_tls_setup_before_api(tmp_path):
    ownership = tmp_path / "ownership"
    launcher = tmp_path / "amplifier-unified"
    calls = []

    def run(command, label, **options):
        if label == "baseline-stop-for-tls":
            assert not options.get("json_result")
        calls.append((command, label))
        if label == "baseline-stopped-state":
            assert options["timeout"] == 10
            return SimpleNamespace(stdout="MainPID=0\nActiveState=inactive\n")
        return {"ok": True}

    result = fixture.prepare_script_baseline(run, launcher, ownership, https=True)
    assert [command[1:] for command, _ in calls if command[0] == launcher] == [
        ["service", "stop"], ["setup-tls", "default"], ["service", "start", "--json"]]
    assert result["emptyScriptDiscovery"] == "Not exercised"
    assert not ownership.exists()


def test_script_baseline_does_not_continue_after_failed_https_start(tmp_path):
    def run(command, label, **options):
        if label == "baseline-stopped-state":
            return SimpleNamespace(stdout="MainPID=0\nActiveState=inactive\n")
        return {"ok": label != "baseline-https-start"}

    with pytest.raises(RuntimeError, match="did not start"):
        fixture.prepare_script_baseline(run, tmp_path / "amplifier-unified", tmp_path / "ownership", https=True)


def test_script_baseline_requires_confirmed_stop_before_tls_setup(tmp_path):
    calls = []

    def run(command, label, **options):
        calls.append(label)
        raise RuntimeError("normal stop did not complete")

    with pytest.raises(RuntimeError, match="did not complete"):
        fixture.prepare_script_baseline(run, tmp_path / "amplifier-unified", tmp_path / "ownership", https=True)
    assert calls == ["baseline-stop-for-tls"]


@pytest.mark.parametrize("output", ["", "ActiveState=active\nMainPID=100\n", "ActiveState=inactive\nMainPID=100\n"])
def test_migration_requires_observed_stop_before_tls_or_state_seed(output):
    def run(command, label, **options):
        return SimpleNamespace(stdout=output)

    with pytest.raises(RuntimeError, match="stopped state"):
        fixture.confirm_script_stopped(run, "stopped-state")


def test_default_script_baseline_keeps_http_and_never_prepares_tls(tmp_path):
    ownership = tmp_path / "ownership"
    result = fixture.prepare_script_baseline(
        lambda *a, **kw: pytest.fail("Default HTTP baseline needs no configuration or restart"),
        tmp_path / "amplifier-unified", ownership)
    assert result["network"] == "unchanged default loopback HTTP"
    assert not ownership.exists() and not (tmp_path / "config/tls").exists()


def test_script_baseline_keeps_service_created_native_folder_unchanged(tmp_path):
    ownership = tmp_path / "ownership"
    ownership.mkdir(mode=0o755)
    marker = ownership / "existing-native-state"
    marker.write_bytes(b"keep ordinary native storage")
    before = ownership.stat()
    fixture.prepare_script_baseline(
        lambda *a, **kw: pytest.fail("Default HTTP baseline needs no configuration or restart"),
        tmp_path / "amplifier-unified", ownership)
    assert ownership.stat() == before
    assert marker.read_bytes() == b"keep ordinary native storage"


@pytest.mark.parametrize("fault", ["file", "symlink", "writable", "other-owner"])
def test_script_baseline_refuses_unsafe_existing_native_folder(tmp_path, monkeypatch, fault):
    ownership = tmp_path / "ownership"
    if fault == "file":
        ownership.write_text("keep")
    elif fault == "symlink":
        target = tmp_path / "other"
        target.mkdir()
        ownership.symlink_to(target, target_is_directory=True)
    else:
        ownership.mkdir(mode=0o700)
        if fault == "writable":
            ownership.chmod(0o777)
        else:
            monkeypatch.setattr(os, "getuid", lambda: ownership.stat().st_uid + 1)
    before = ownership.lstat()
    with pytest.raises(ValueError):
        fixture.prepare_script_baseline(
            lambda *a, **kw: pytest.fail("Refusal must precede commands"),
            tmp_path / "amplifier-unified", ownership)
    assert ownership.lstat() == before


def test_tls_absence_is_retained_and_new_files_change_the_witness(tmp_path):
    before = fixture.tls_material(tmp_path)
    assert before == {"exists": False, "files": {}}
    folder = tmp_path / "config/tls"
    folder.mkdir(parents=True)
    assert fixture.tls_material(tmp_path) != before
    (folder / "ca.crt").write_text("synthetic certificate")
    (folder / "ca.crt").chmod(0o600)
    assert set(fixture.tls_material(tmp_path)["files"]) == {"ca.crt"}
