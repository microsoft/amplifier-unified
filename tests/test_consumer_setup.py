"""Native setup composes the existing installation/service owners."""
import functools
import asyncio
import json
import os
from pathlib import Path

import pytest

from amplifier_web import consumer_installation as setup, consumer_setup as entry, deployment_service as service
from test_consumer_installation import delivery, install  # noqa: F401 — shared exact-payload fixture
from test_consumer_updates import fake_runner, SOURCE, TARGET, VERSION

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX setup; Windows retains its native owner")


def selection(tmp_path, delivery, *, startup=True):
    return {"schemaVersion": 1, "archive": str(delivery[0]),
            "destination": str(tmp_path / "Amplifier Host"), "delivery": delivery[1],
            "revision": SOURCE, "version": VERSION, "target": TARGET, "startup": startup}


@pytest.fixture
def background(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "unit_path", lambda: tmp_path / "owned.service")
    monkeypatch.setattr(service, "_systemctl", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(service.shutil, "which", lambda name: "/older/bin/amplifier-unified")
    monkeypatch.setattr(entry, "_background_available", lambda: True)
    # The real installed-prefix guard is exercised through the packaged
    # launcher in DTU acceptance. These cases inspect service composition.
    monkeypatch.setattr(setup, "installed_target", lambda home: {"record": setup.record(home)})
    return calls


async def test_native_setup_uses_the_installed_launcher_and_requires_real_readiness(tmp_path, delivery, monkeypatch):
    runner, _ = fake_runner(delivery[2])
    monkeypatch.setattr(setup, "prepare", functools.partial(setup.prepare, run=runner))
    launches = []

    async def start(launcher):
        launches.append(launcher)
        return {"requested": True, "registered": True, "ready": False, "reason": "host-not-ready"}

    monkeypatch.setattr(entry, "_start", start)
    result = await entry.install(selection(tmp_path, delivery))
    assert not result["ok"] and result["status"] == "installed"
    assert result["service"]["registered"] is True and result["service"]["ready"] is False
    assert launches == [str(tmp_path / "Amplifier Host/bin/amplifier")]
    assert result["browserTrustVerified"] is False
    assert result["network"]["origin"].startswith("https://")


async def test_headless_prepare_does_not_register_a_service(tmp_path, delivery, monkeypatch):
    runner, _ = fake_runner(delivery[2])
    monkeypatch.setattr(setup, "prepare", functools.partial(setup.prepare, run=runner))
    monkeypatch.setattr(entry, "_start", lambda *args: pytest.fail("No startup requested"))
    result = await entry.install(selection(tmp_path, delivery, startup=False))
    assert result["ok"] and result["service"] == {"requested": False, "registered": False, "ready": False}
    assert setup.record(Path(result["home"]))["startupRegistered"] is False


async def test_background_start_is_idempotent_bound_to_receipt_and_authenticates_health(tmp_path, delivery, background, monkeypatch):
    root, _ = await install(tmp_path, delivery)
    health_calls = []

    async def health(home, *, wait):
        health_calls.append((home, wait))
        return {"ok": True, "responding": True, "service": "running"}

    from amplifier_web import installation_health
    monkeypatch.setattr(installation_health, "status", health)
    first = await entry.start_installed(root)
    assert first["registered"] and first["ready"]
    text = service.unit_path().read_text()
    assert str(root / "bin/amplifier") in text and "/older/bin" not in text
    assert f'AMPLIFIER_SESSION_STATE_HOME={root / "ownership"}' in text
    assert background[-1] == ("restart", service.UNIT_NAME)
    background.clear()
    monkeypatch.setenv("PATH", "/new/setup/environment")
    before = service.unit_path().read_bytes()
    second = await entry.start_installed(root)
    assert second["ready"] and second["registration"]["status"] == "current"
    assert background == [("daemon-reload",), ("start", service.UNIT_NAME)]
    assert service.unit_path().read_bytes() == before
    assert health_calls == [(root / "app", 60)] * 2
    assert setup.record(root / "app")["startupRegistered"] is True


async def test_another_service_is_never_replaced_or_restarted(tmp_path, delivery, background, monkeypatch):
    root, _ = await install(tmp_path, delivery)
    previous = "[Service]\nExecStart=/another/app serve\n"
    service.unit_path().write_text(previous)
    from amplifier_web import installation_health
    monkeypatch.setattr(installation_health, "status", lambda *args, **kwargs: pytest.fail("Unrelated service"))
    result = await entry.start_installed(root)
    assert result["reason"] == "background-outcome-unknown" and not result["ready"]
    assert not background and service.unit_path().read_text() == previous
    assert setup.record(root / "app")["startupRegistered"] is False


async def test_missing_wsl_user_manager_keeps_installation_and_offers_foreground(tmp_path, delivery, background, monkeypatch):
    root, _ = await install(tmp_path, delivery)
    monkeypatch.setattr(entry, "_background_available", lambda: False)
    result = await entry.start_installed(root)
    assert result["reason"] == "background-unavailable"
    assert result["foregroundCommand"] == [str(root / "bin/amplifier"), "--no-open", "serve"]
    assert not result["registered"] and not result["ready"] and not background
    assert not service.unit_path().exists()
    assert setup.record(root / "app")["phase"] == "complete"


async def test_registration_without_authenticated_health_is_not_success(tmp_path, delivery, background, monkeypatch):
    root, _ = await install(tmp_path, delivery)
    from amplifier_web import installation_health

    async def health(home, *, wait):
        return {"ok": False, "responding": False, "service": "running", "message": "TLS pin differs"}

    monkeypatch.setattr(installation_health, "status", health)
    result = await entry.start_installed(root)
    assert result["registered"] and not result["ready"] and result["reason"] == "host-not-ready"


async def test_registration_failure_after_writing_unit_preserves_unknown_outcome(tmp_path, delivery, background, monkeypatch):
    root, _ = await install(tmp_path, delivery)

    def partial(*args, **kwargs):
        service.unit_path().write_text("[Service]\n# registration reached disk\n")
        raise RuntimeError("The manager stopped responding after registration")

    monkeypatch.setattr(service, "install", partial)
    result = await entry.start_installed(root)
    assert service.unit_path().exists()
    assert result["registered"] is None and result["ready"] is False
    assert result["reason"] == "background-outcome-unknown"


async def test_setup_helper_timeout_does_not_claim_service_was_not_registered(tmp_path, delivery, monkeypatch):
    runner, _ = fake_runner(delivery[2])
    monkeypatch.setattr(setup, "prepare", functools.partial(setup.prepare, run=runner))

    async def timed_out(*args):
        raise TimeoutError("Startup result was not observed")

    monkeypatch.setattr(entry, "_start", timed_out)
    result = await entry.install(selection(tmp_path, delivery))
    assert result["status"] == "installed" and result["ok"] is False
    assert result["service"]["registered"] is None and result["service"]["ready"] is False
    assert result["service"]["reason"] == "background-outcome-unknown"


@pytest.mark.parametrize("change", [{"revision": "main"}, {"startup": "yes"}, {"port": True},
                                   {"destination": "relative"}, {"replace": True}])
def test_native_request_rejects_ambiguous_selection_before_setup(tmp_path, delivery, change):
    with pytest.raises(ValueError):
        entry.request({**selection(tmp_path, delivery), **change})
    assert not (tmp_path / "Amplifier Host").exists()


async def test_unreadable_consumer_binding_never_falls_back_to_path(tmp_path, delivery, background):
    root, _ = await install(tmp_path, delivery)
    (root / "app" / setup.BINDING).write_text("{}")
    with pytest.raises(ValueError):
        service.install(root / "app", root / "workspace")
    assert not background and not service.unit_path().exists()


@pytest.mark.parametrize("healthy,registered", [(True, True), (False, True), (True, False)])
async def test_observe_existing_installation_never_reinstalls_or_restarts(
        tmp_path, delivery, background, monkeypatch, healthy, registered):
    root, _ = await install(tmp_path, delivery)
    from amplifier_web import installation_health
    before = (root / setup.RECORD).read_bytes()

    async def health(home, *, wait):
        assert home == root / "app" and wait == 0
        return {"ok": healthy, "message": "ready" if healthy else "not ready"}

    monkeypatch.setattr(installation_health, "status", health)
    monkeypatch.setattr(service, "managed", lambda home: registered)
    monkeypatch.setattr(service, "install", lambda *a, **k: pytest.fail("Observation must not restart"))
    monkeypatch.setattr(setup, "prepare", lambda *a, **k: pytest.fail("Observation must not install"))
    result = await entry.observe_installed(root)
    assert result["ok"] is (healthy and registered)
    assert result["service"]["ready"] is (healthy and registered)
    assert result["status"] == "current" and result["network"]["origin"].startswith("https://localhost:")
    assert (root / setup.RECORD).read_bytes() == before
    assert not background


async def test_stopped_observation_returns_current_state_without_waiting_for_start(
        tmp_path, delivery, background, monkeypatch):
    root, _ = await install(tmp_path, delivery)
    from amplifier_web import installation_health
    before = (root / setup.RECORD).read_bytes()
    probes = []
    stopped = {"ok": False, "responding": False, "service": "stopped"}

    async def probe(home):
        probes.append(home)
        return stopped

    async def retry(delay):
        pytest.fail("A passive observation must not wait for the stopped service to start")

    monkeypatch.setattr(installation_health, "_status_once", probe)
    monkeypatch.setattr(installation_health.asyncio, "sleep", retry)
    monkeypatch.setattr(service, "managed", lambda home: True)
    monkeypatch.setattr(service, "command", lambda *a, **k: pytest.fail("Observation must not start or stop"))
    result = await entry.observe_installed(root)
    assert probes == [root / "app"]
    assert result["ok"] is False and result["service"]["ready"] is False
    assert result["service"]["registered"] is True
    assert result["service"]["health"] == stopped
    assert result["status"] == "current" and result["network"]["origin"].startswith("https://localhost:")
    assert (root / setup.RECORD).read_bytes() == before
    assert not background


@pytest.mark.parametrize("changed_during_probe", [False, True])
async def test_observation_reuses_newer_active_generation_without_replacing_it(
        tmp_path, delivery, background, monkeypatch, changed_during_probe):
    root, _ = await install(tmp_path, delivery)
    from amplifier_web import application_generations as generations, installation_health
    before = (root / setup.RECORD).read_bytes()
    identity = setup.record(root / "app")["installation"]
    selected = {"bootstrap": identity, "version": "9.9.9", "revision": "c" * 40}
    monkeypatch.setattr(generations, "bootstrap_identity", lambda prefix: identity)
    monkeypatch.setattr(generations, "active", lambda home: selected)
    monkeypatch.setattr(service, "managed", lambda home: True)
    monkeypatch.setattr(service, "install", lambda *a, **k: pytest.fail("No restart"))
    async def health(home, *, wait):
        if changed_during_probe:
            selected.update(version="9.9.10", revision="d" * 40)
        return {"ok": True}
    monkeypatch.setattr(installation_health, "status", health)
    result = await entry.observe_installed(root)
    assert result["version"] == "9.9.9" and result["revision"] == "c" * 40
    assert result["ok"] is (not changed_during_probe)
    assert (root / setup.RECORD).read_bytes() == before
    assert not background


@pytest.mark.parametrize("healthy", [False, True])
def test_launcher_observation_checks_binding_without_full_payload_scan(
        tmp_path, delivery, monkeypatch, capsys, healthy):
    root, value = asyncio.run(install(tmp_path, delivery))
    from amplifier_web import installation_health
    monkeypatch.setattr(setup.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(setup, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    monkeypatch.setattr(setup.os, "environ", dict(os.environ))
    before = (root / setup.RECORD).read_bytes()
    reads, probes = [], []
    load_runtime = setup._load_runtime_for_worker

    def load(*args, **kwargs):
        reads.append(args[0])
        return load_runtime(*args, **kwargs)

    async def health(home, *, wait):
        probes.append((home, wait))
        return {"ok": healthy, "service": "running" if healthy else "stopped"}

    monkeypatch.setattr(setup, "_load_runtime_for_worker", load)
    monkeypatch.setattr(setup, "load_runtime", lambda *a, **k: pytest.fail("No full payload scan for status"))
    monkeypatch.setattr(installation_health, "status", health)
    monkeypatch.setattr(service, "managed", lambda home: True)
    monkeypatch.setattr(service, "command", lambda *a, **k: pytest.fail("Observation must not start or stop"))
    monkeypatch.setattr(service, "install", lambda *a, **k: pytest.fail("Observation must not install"))
    setup.launch(root, ["--consumer-setup-observe"])
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is healthy
    assert result["service"]["health"]["service"] == ("running" if healthy else "stopped")
    assert reads == [root / "bootstrap"]
    assert probes == [(root / "app", 0)]
    assert (root / setup.RECORD).read_bytes() == before

    # No cross-invocation cache: the small descriptor is checked every time.
    sources = root / "bootstrap/runtime/sources.json"
    raw = sources.read_bytes()
    sources.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises(ValueError, match="inventory"):
        setup.launch(root, ["--consumer-setup-observe"])
    assert reads == [root / "bootstrap"] * 2
    assert probes == [(root / "app", 0)]
    assert (root / setup.RECORD).read_bytes() == before


def test_launcher_observation_refuses_installation_change_during_payload_read(
        tmp_path, delivery, monkeypatch):
    root, value = asyncio.run(install(tmp_path, delivery))
    from amplifier_web import installation_health
    monkeypatch.setattr(setup.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(setup, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    monkeypatch.setattr(setup.os, "environ", dict(os.environ))
    load_runtime = setup._load_runtime_for_worker

    def changed(*args, **kwargs):
        runtime = load_runtime(*args, **kwargs)
        current = setup.record(root / "app")
        setup._write(root / setup.RECORD, {**current, "revision": "d" * 40})
        return runtime

    monkeypatch.setattr(setup, "_load_runtime_for_worker", changed)
    monkeypatch.setattr(installation_health, "status", lambda *a, **k: pytest.fail("Changed installation"))
    with pytest.raises(ValueError, match="installation changed"):
        setup.launch(root, ["--consumer-setup-observe"])


@pytest.mark.parametrize("changed", ["manifest", "sources", "version", "source", "target", "python", "executable"])
def test_fast_observation_refuses_changed_binding_before_health(tmp_path, delivery, monkeypatch, changed):
    root, value = asyncio.run(install(tmp_path, delivery))
    from amplifier_web import installation_health
    from amplifier_web.consumer_bundles import manifest_digest
    monkeypatch.setattr(setup.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(setup, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    monkeypatch.setattr(setup.os, "environ", dict(os.environ))
    monkeypatch.setattr(installation_health, "status", lambda *a, **k: pytest.fail("Changed binding"))
    manifest_path = root / "bootstrap/bundle.json"
    if changed in {"version", "source", "target"}:
        manifest = json.loads(manifest_path.read_bytes())
        manifest[changed] = {"version": "99.0.1", "source": "f" * 40, "target": "linux-x86_64"}[changed]
        manifest_path.write_text(json.dumps(manifest))
        # Even a newly sealed, structurally valid manifest must agree with setup.
        value["delivery"]["manifestSha256"] = manifest_digest(root / "bootstrap")
        setup._write(root / setup.RECORD, value)
    elif changed in {"python", "executable"}:
        python = root / "bootstrap/python/bin/python3.13"
        if changed == "python":
            python.unlink()
        else:
            python.chmod(0o644)
    else:
        path = manifest_path if changed == "manifest" else root / "bootstrap/runtime/sources.json"
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises((ValueError, FileNotFoundError)):
        setup.launch(root, ["--consumer-setup-observe"])


@pytest.mark.parametrize("args", [["--consumer-setup-service"], ["--version"]])
def test_commands_that_execute_or_start_software_still_verify_all_bytes(tmp_path, delivery, monkeypatch, args):
    root, value = asyncio.run(install(tmp_path, delivery))
    monkeypatch.setattr(setup.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(setup, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    python = root / "bootstrap/python/bin/python3.13"
    raw = python.read_bytes()
    python.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises(ValueError, match="inventory"):
        setup.launch(root, args)
