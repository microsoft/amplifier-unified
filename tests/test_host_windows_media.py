"""Windows media host integration; real store tests also run on POSIX."""
import builtins
import json
from types import SimpleNamespace

import pytest
from amplifier_core import AmplifierSession
from amplifier_foundation.session import media_host
from amplifier_foundation.session.media import MediaRefusal
from fixtures.narrow_tool_image_fixture import ActualConsumerLoader, RecordingProvider

from amplifier_web.host import config, media, storage
from amplifier_web.host.storage import SessionStore


def fresh_session(identity):
    session = AmplifierSession({"session": {"orchestrator": "loop-live", "context": "context-simple"},
                                "providers": [{"module": "provider-openai"}]},
                               session_id=identity)
    session.coordinator.loader = ActualConsumerLoader(RecordingProvider())
    return session


async def test_bind_media_has_no_platform_gate_and_cleanup_releases_session(tmp_path, monkeypatch):
    # Simulate only this module's former guard; do not change pathlib's or
    # Foundation's native OS adapter. The same real test runs unmocked on NTFS.
    monkeypatch.setattr(media, "os", SimpleNamespace(name="nt"), raising=False)
    session = fresh_session("windows-media")
    store = SessionStore(tmp_path / "sessions")
    media.bind_media(session, store)
    coordinator = session.coordinator
    owned = coordinator.get_capability("web.media.store")
    assert owned is not None
    assert coordinator.get_capability(media.NAMESPACE) is not None
    assert coordinator.get_capability("web.media.construction").store is owned
    assert media.finish_initial_media_mounts(coordinator) is None
    policy = coordinator.get_capability("web.media.source_policy")
    registry = coordinator.get_capability("web.media.request_only")
    policy.pending["call"] = ("path", "source")
    policy.paths["call"] = "path"
    policy.tools["call"] = "computers"
    registry.requests[1] = object()
    registry.uploads["input"] = {}
    closed = []
    close = owned.close

    def checked_close():
        # The host callback clears task/request state before its own close.
        closed.append((bool(policy.pending), bool(registry.requests)))
        close()

    monkeypatch.setattr(owned, "close", checked_close)
    await coordinator.cleanup()
    assert (False, False) in closed
    assert not policy.pending and not policy.paths and not policy.tools
    assert not registry.requests and not registry.uploads
    assert coordinator.get_capability(media.NAMESPACE).enabled is False
    await coordinator.cleanup()
    owned.close()  # Store cleanup is idempotent, including Foundation cleanup.
    directory = store.directory(session.session_id)
    moved = directory.with_name("released-session")
    directory.rename(moved)  # Windows fails here if even one media pin leaked.
    moved.rename(directory)


@pytest.mark.parametrize("phase", ["store", "binding"])
@pytest.mark.parametrize("failure", ["refusal", "import"])
async def test_optional_media_failure_is_text_only_and_closes_partial_store(tmp_path, monkeypatch, phase, failure):
    session = fresh_session("unavailable-media")
    coordinator = session.coordinator
    original_loader = coordinator.loader
    store = SessionStore(tmp_path / "sessions")
    opened = []
    open_media = store.media
    original_binding = media_host.SessionMediaBinding

    def refuse(*args, **kwargs):
        if failure == "import":
            raise ImportError("older Foundation adapter")
        raise MediaRefusal("unsupported filesystem or non-private path: secret-path")

    def binding(*args, **kwargs):
        # Exercise cleanup even after Foundation has installed a disabled cap
        # and its loader facade, not only a pre-construction refusal.
        original_binding(*args, **kwargs)
        refuse()

    def tracked(*args, **kwargs):
        owned = open_media(*args, **kwargs)
        opened.append(owned)
        return owned

    monkeypatch.setattr(store, "media", refuse if phase == "store" else tracked)
    if phase == "binding":
        monkeypatch.setattr(media_host, "SessionMediaBinding", binding)
    media.bind_media(session, store)
    reason = "media-import-unavailable" if failure == "import" else f"media-{phase}-refused"
    assert media.finish_initial_media_mounts(coordinator) == reason
    assert coordinator.get_capability("web.media.unavailable_reason") == reason
    assert coordinator.get_capability(media.NAMESPACE) is None
    assert coordinator.get_capability("web.media.construction") is None
    assert coordinator.get_capability("web.media.registration") is None
    assert coordinator.get_capability("web.media.store") is None
    assert coordinator.get_capability("session.media.tool_post") is None
    assert coordinator.loader is original_loader
    assert media.registration_coordinator(coordinator) is coordinator
    assert media.seal_hook_graph(coordinator) is False
    assert "secret-path" not in reason
    assert all(owned._closed for owned in opened)
    await session.initialize()
    context = coordinator.get("context")
    await context.add_message({"role": "user", "content": "Text still works"})
    assert (await context.get_messages())[-1]["content"] == "Text still works"
    await session.cleanup()
    if opened:
        directory = store.directory(session.session_id)
        directory.rename(directory.with_name("released-after-refusal"))


async def test_missing_foundation_media_import_is_reported_without_opening_store(tmp_path, monkeypatch):
    session = fresh_session("old-worker")
    store = SessionStore(tmp_path / "sessions")
    original = builtins.__import__

    def old_worker(name, *args, **kwargs):
        if name == "amplifier_foundation.session.media_host":
            raise ImportError("old worker")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", old_worker)
    monkeypatch.setattr(store, "media", lambda *a, **k: pytest.fail("Opened store without compatible binding"))
    media.bind_media(session, store)
    assert media.finish_initial_media_mounts(session.coordinator) == "media-import-unavailable"
    assert session.coordinator.get_capability(media.NAMESPACE) is None
    await session.coordinator.cleanup()


async def test_unexpected_binding_errors_still_close_store_and_propagate(tmp_path, monkeypatch):
    session = fresh_session("programming-error")
    store = SessionStore(tmp_path / "sessions")
    opened = store.media(session.session_id)
    monkeypatch.setattr(store, "media", lambda *a, **k: opened)

    def broken(*args, **kwargs):
        raise RuntimeError("unexpected construction failure")

    monkeypatch.setattr(media_host, "SessionMediaBinding", broken)
    with pytest.raises(RuntimeError, match="unexpected construction failure"):
        media.bind_media(session, store)
    assert opened._closed
    await session.coordinator.cleanup()


def test_upload_issuance_uses_its_session_not_app_home_and_reloads_utf8(tmp_path, monkeypatch):
    directory = tmp_path / "shared-sessions" / "unicode-session"
    directory.mkdir(parents=True)
    path = directory / "media-upload-issuance.json"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "different-app"))
    write_private = config.write_private
    owners = []

    def tracked(target, text, *, owned_root=None):
        owners.append(owned_root)
        return write_private(target, text, owned_root=owned_root)

    monkeypatch.setattr(config, "write_private", tracked)
    registry = media.RequestOnlyRegistry(path)
    content = [{"type": "text", "text": "雪"}, {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": "eA=="}}]
    registry.issue_upload("入力", content)
    registry.issue_upload("second", content)
    assert owners == [directory, directory]
    assert media.RequestOnlyRegistry(path).uploads == registry.uploads
    # Exercise non-ASCII JSON from another valid UTF-8 writer, too.
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert media.RequestOnlyRegistry(path).uploads == registry.uploads
    assert "eA==" not in path.read_text(encoding="utf-8")


def test_windows_legacy_atomic_writer_uses_private_native_boundary(tmp_path, monkeypatch):
    from amplifier_web import deployment
    calls = []
    monkeypatch.setattr(storage, "_WINDOWS", True)
    monkeypatch.setattr(deployment, "write_private",
                        lambda path, text, **kwargs: calls.append((path, text, kwargs)))
    path = tmp_path / "job.json"
    storage.SessionStore._atomic(path, b"private")
    assert calls == [(path, b"private", {"owned_root": tmp_path})]


@pytest.mark.parametrize("tool_name", ["computers", "app_control"])
async def test_host_computer_tools_forward_media_unavailability(tool_name):
    from amplifier_web.app_guidance import install_app_access

    session = fresh_session("capture-without-media")
    coordinator = session.coordinator
    await session.initialize()
    coordinator.register_capability("web.media.unavailable_reason", "media-store-refused")

    async def bridge(operation, args):
        return {"result": {"image": {"type": "image", "mimeType": "image/png", "data": "eA=="}}}

    try:
        await install_app_access(coordinator, bridge, execution_role="root")
        arguments = ({"operation": "preview"} if tool_name == "computers" else
                     {"operation": "dispatch", "args": {"action": "computers.preview", "args": {}}})
        result = await coordinator.get("tools")[tool_name].execute(arguments)
        assert result.success
        receipt = result.output["result"]["image"]
        assert receipt["modelDelivery"] == "unavailable"
        assert receipt["unavailableReason"] == "media-store-refused"
        assert result.content[-1].type == "image"
    finally:
        await session.cleanup()