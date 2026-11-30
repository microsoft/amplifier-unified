"""An existing person's chat and browser identities survive packaged setup."""
import os

import pytest

from amplifier_web import auth, consumer_adoption as adoption, consumer_installation as setup
from amplifier_web import consumer_updates, deployment, deployment_service as services, tls
from amplifier_web import installation_health, message_queue
from amplifier_web.service import AppService
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_updates import fake_runner, SOURCE, TARGET, VERSION


pytestmark = pytest.mark.skipif(os.name == "nt", reason="Existing POSIX installation setup")


@pytest.mark.parametrize("new_intent", [None, "stop", "queue", "working"])
async def test_packaged_setup_keeps_chat_queue_stop_browser_identity_and_existing_roots(
        tmp_path, delivery, monkeypatch, new_intent):
    locations = {name: tmp_path / name for name in ("home", "shared", "ownership", "workspace")}
    for path in locations.values():
        path.mkdir(mode=0o700)
    home = locations["home"]
    monkeypatch.setenv("AMPLIFIER_HOME", str(locations["shared"]))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(locations["ownership"]))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    legacy = tmp_path / "legacy-bootstrap"
    metadata = legacy / "lib/python3.13/site-packages/amplifier_unified-0.131.0.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)
    legacy.chmod(0o700)
    metadata.write_text("Name: amplifier-unified\nVersion: 0.131.0\n")
    original_launcher = legacy / "bin/amplifier-unified"
    original_launcher.parent.mkdir()
    original_launcher.write_text("#!/bin/sh\n")
    monkeypatch.setattr(services.sys, "platform", "linux")
    monkeypatch.setattr(services, "unit_path", lambda: tmp_path / "host.service")
    manager_calls = []
    monkeypatch.setattr(services, "_systemctl", lambda *args, **kwargs: manager_calls.append(args))
    monkeypatch.setattr(services.shutil, "which", lambda name: str(original_launcher))
    services.install(home, locations["workspace"])
    original_service = services.unit_path().read_bytes()
    manager_calls.clear()
    config = deployment.load_server_config(home)
    config["public_origins"] = [f"https://localhost:{config['port']}"]
    tls.setup_local_ca(home, config)
    original_ca = tls.ca_bytes(home)
    original_config = (home / "config/server.yaml").read_bytes()
    identity = auth.data_identity(home)
    secret, credential = auth.session_secret(home), "fixture-browser-credential"
    history_scope = auth.history_scope(secret, credential, home)

    app = AppService(home, workspace=locations["workspace"])
    try:
        await app.dispatch("session.create", {"title": "Keep this conversation", "bundle": "work"})
        session = app._session(hydrate=False)
        sid = session["id"]
        app._message(session, "user", "Retain this earlier message")
        queued = message_queue.enqueue(app, session, {"text": "Wait until I resume"}, "kept-input", "ui")
        await app.dispatch("conversation.stop", {"sessionId": sid})
        stop = session["interruptionRevision"]
        assert stop > 0 and session["queuedMessages"]["status"] == "held"
        app._save_changes(sessions={sid})
    finally:
        await app.close()

    runner, _ = fake_runner(delivery[2])
    qualify = consumer_updates.qualify_runtime

    async def installed_probe(runtime, **kwargs):
        return await qualify(runtime, run=runner)

    monkeypatch.setattr(consumer_updates, "qualify_runtime", installed_probe)
    monkeypatch.setattr(installation_health, "service_state", lambda path: "stopped")

    async def ready(path, **kwargs):
        assert path == home
        assert kwargs["expected"] == {"version": VERSION, "revision": SOURCE}
        return {"ok": True}

    monkeypatch.setattr(installation_health, "status", ready)
    root = tmp_path / "Packaged Host"
    prepared = await adoption.prepare_existing(delivery[0], root, **locations,
        bootstrap=legacy, delivery=delivery[1], revision=SOURCE, version=VERSION, target=TARGET)
    assert prepared["home"] == str(home)
    assert services.unit_path().read_bytes() == original_service and not manager_calls
    assert not (home / setup.BINDING).exists()
    assert not any((root / name).exists() for name in ("app", "shared", "ownership", "workspace"))

    if new_intent:
        changed = AppService(home, workspace=locations["workspace"])
        try:
            if new_intent == "stop":
                await changed.dispatch("conversation.stop", {"sessionId": sid})
                assert changed._session(sid)["interruptionRevision"] > stop
            elif new_intent == "queue":
                revision = changed._session(sid)["queuedMessages"]["revision"]
                await changed.dispatch("conversation.queue.cancel", {"sessionId": sid,
                    "itemId": queued["id"], "expectedQueueRevision": revision})
                assert changed._session(sid)["queuedMessages"]["revision"] > revision
                assert changed._session(sid)["interruptionRevision"] == stop
            else:
                active = changed._session(sid)
                active["status"] = "working"
                active["collaborationGeneration"] = {"id": "later-generation", "terminal": False}
                changed._save_changes(sessions={sid})
        finally:
            await changed.close()
        with pytest.raises(ValueError, match="existing work|Work, Stop or settings changed"):
            await adoption.activate_existing(root)
        assert services.unit_path().read_bytes() == original_service and not manager_calls
        assert not (home / setup.BINDING).exists()
        return

    activated = await adoption.activate_existing(root)
    assert activated["ready"]
    bound = setup.record(home)
    assert setup.paths(root, bound) == locations
    assert setup.installation_home(root) == home
    command, _, ownership, bound_home, workspace = services._service_values(home, locations["workspace"])
    assert command[0] == str(root / "bin/amplifier-unified")
    assert ownership == str(locations["ownership"])
    assert bound_home == home and workspace == locations["workspace"]
    assert str(locations["ownership"]) in services.unit_path().read_text()
    assert auth.data_identity(home) == identity
    assert auth.history_scope(auth.session_secret(home), credential, home) == history_scope
    assert tls.ca_bytes(home) == original_ca
    assert (home / "config/server.yaml").read_bytes() == original_config

    reopened = AppService(home, workspace=locations["workspace"])
    try:
        restored = reopened._session(sid)
        assert restored["interruptionRevision"] == stop
        assert restored["queuedMessages"]["status"] == "held"
        assert restored["queuedMessages"]["items"] == [queued]
        assert any(row.get("text") == "Retain this earlier message" for row in restored["messages"])
        assert reopened.runtime is None
    finally:
        await reopened.close()
