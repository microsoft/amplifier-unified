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
    # Run against the native OS adapter, including unmocked NTFS on Windows.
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


@pytest.mark.parametrize("phase", ["registry", "store"])
@pytest.mark.parametrize("failure", [MediaRefusal, ImportError, PermissionError, OSError, ValueError])
async def test_pre_binding_media_failure_is_text_only(tmp_path, monkeypatch, phase, failure):
    session = fresh_session("unavailable-media")
    coordinator = session.coordinator
    original_loader = coordinator.loader
    store = SessionStore(tmp_path / "sessions")
    def refuse(*args, **kwargs):
        raise failure("unsupported filesystem or non-private path: secret-path")

    if phase == "registry":
        monkeypatch.setattr(media, "RequestOnlyRegistry", refuse)
        monkeypatch.setattr(store, "media", lambda *a, **k: pytest.fail("Opened store after registry refusal"))
    else:
        monkeypatch.setattr(store, "media", refuse)
    media.bind_media(session, store)
    reason = "media-import-unavailable" if failure is ImportError else "media-store-refused"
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
    await session.initialize()
    context = coordinator.get("context")
    await context.add_message({"role": "user", "content": "Text still works"})
    assert (await context.get_messages())[-1]["content"] == "Text still works"
    await session.cleanup()


@pytest.mark.parametrize("payload", [
    'not-json', '[]', '{}', '{"v": 1, "inputs": ["not-a-dict"]}',
    '{"v": 1, "inputs": null}', '{"v": 1, "inputs": "not-a-dict"}',
])
async def test_corrupt_upload_issuance_is_refused_before_binding(tmp_path, monkeypatch, payload):
    session = fresh_session("corrupt-issuance")
    store = SessionStore(tmp_path / "sessions")
    directory = store.directory(session.session_id)
    directory.mkdir()
    path = directory / "media-upload-issuance.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        media.RequestOnlyRegistry(path)
    monkeypatch.setattr(store, "media", lambda *a, **k: pytest.fail("Opened store with corrupt issuance"))
    media.bind_media(session, store)
    coordinator = session.coordinator
    assert media.finish_initial_media_mounts(coordinator) == "media-store-refused"
    assert coordinator.get_capability(media.NAMESPACE) is None
    assert coordinator.get_capability("web.media.store") is None
    await session.initialize()
    context = coordinator.get("context")
    await context.add_message({"role": "user", "content": "Text still works"})
    assert (await context.get_messages())[-1]["content"] == "Text still works"
    await session.cleanup()
    assert path.read_text(encoding="utf-8") == payload


@pytest.mark.parametrize("failure", [PermissionError, OSError])
async def test_upload_issuance_read_error_is_text_only(tmp_path, monkeypatch, failure):
    session = fresh_session("locked-issuance")
    store = SessionStore(tmp_path / "sessions")
    directory = store.directory(session.session_id)
    directory.mkdir()
    path = directory / "media-upload-issuance.json"
    path.write_text('{"v": 1, "inputs": {}}', encoding="utf-8")
    original = type(path).read_text

    def read_text(target, *args, **kwargs):
        if target == path:
            assert kwargs["encoding"] == "utf-8"
            raise failure("locked issuance: private-path")
        return original(target, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", read_text)
    monkeypatch.setattr(store, "media", lambda *a, **k: pytest.fail("Opened store after registry read error"))
    media.bind_media(session, store)
    coordinator = session.coordinator
    assert media.finish_initial_media_mounts(coordinator) == "media-store-refused"
    assert coordinator.get_capability(media.NAMESPACE) is None
    await session.initialize()
    context = coordinator.get("context")
    await context.add_message({"role": "user", "content": "Text still works"})
    assert (await context.get_messages())[-1]["content"] == "Text still works"
    await session.cleanup()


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


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("failure", [MediaRefusal, ImportError, PermissionError, OSError, ValueError, RuntimeError])
async def test_binding_errors_close_store_and_propagate_without_rollback(tmp_path, monkeypatch, failure, partial):
    session = fresh_session("programming-error")
    store = SessionStore(tmp_path / "sessions")
    opened = store.media(session.session_id, policy_verifier=lambda *a, **k: False)
    monkeypatch.setattr(store, "media", lambda *a, **k: opened)
    original_binding = media_host.SessionMediaBinding
    original_loader = session.coordinator.loader
    error = failure("construction failure")

    def broken(*args, **kwargs):
        if partial:
            original_binding(*args, **kwargs)
        raise error

    monkeypatch.setattr(media_host, "SessionMediaBinding", broken)
    with pytest.raises(failure) as caught:
        media.bind_media(session, store)
    assert caught.value is error
    assert opened._closed
    coordinator = session.coordinator
    assert coordinator.get_capability("web.media.unavailable_reason") is None
    assert coordinator.get_capability("web.media.construction") is None
    if partial:
        # The failed session must be discarded, not presented as text-usable.
        # Do not silently restore a coordinator whose callbacks were mutated.
        assert coordinator.get_capability(media.NAMESPACE) is not None
        assert coordinator.loader is not original_loader
    await session.coordinator.cleanup()


@pytest.mark.parametrize("windows", [False, True])
def test_upload_issuance_uses_its_session_not_app_home_and_reloads_utf8(tmp_path, monkeypatch, windows):
    directory = tmp_path / "shared~sessions" / "unicode-session"
    directory.mkdir(parents=True)
    path = directory / "media-upload-issuance.json"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "different-app"))
    write_private = config.write_private
    atomic = storage.SessionStore._atomic
    owners = []

    def tracked(target, text):
        owners.append(target.parent)
        return write_private(target, text)

    def tracked_atomic(target, text):
        owners.append(target.parent)
        return atomic(target, text)

    native_windows = windows or storage._WINDOWS
    monkeypatch.setattr(media, "os", SimpleNamespace(name="nt" if native_windows else "posix"))
    if native_windows:
        monkeypatch.setattr(config, "write_private", lambda *a, **k: pytest.fail("Used setup private writer"))
        monkeypatch.setattr(storage.SessionStore, "_atomic", staticmethod(tracked_atomic))
    else:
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


@pytest.mark.parametrize("dangling", [False, True])
def test_upload_issuance_reload_refuses_symlinks(tmp_path, dangling):
    target = tmp_path / "outside.json"
    if not dangling:
        target.write_text('{"v": 1, "inputs": {}}', encoding="utf-8")
    path = tmp_path / "media-upload-issuance.json"
    try:
        path.symlink_to(target)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")
    with pytest.raises(ValueError, match="owner is unavailable"):
        media.RequestOnlyRegistry(path)


@pytest.mark.parametrize("windows", [False, True])
def test_upload_issuance_write_refuses_replaced_symlink(tmp_path, monkeypatch, windows):
    target = tmp_path / "outside.json"
    target.write_text("unchanged", encoding="utf-8")
    path = tmp_path / "media-upload-issuance.json"
    registry = media.RequestOnlyRegistry(path)
    try:
        path.symlink_to(target)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")
    monkeypatch.setattr(media, "os", SimpleNamespace(name="nt" if windows or storage._WINDOWS else "posix"))
    with pytest.raises(ValueError, match="owner is unavailable"):
        registry.issue_upload("input", [])
    assert target.read_text(encoding="utf-8") == "unchanged"
    assert registry.uploads == {}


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


async def test_bind_media_logs_path_free_warning_on_store_refusal(tmp_path, monkeypatch, caplog):
    import logging

    session = fresh_session("log-redaction")
    store = SessionStore(tmp_path / "sessions")
    sentinel = r"C:\Users\secret-user\AppData\Local\Amplifier\private-dir"

    def refuse(*args, **kwargs):
        err = PermissionError(f"access denied: {sentinel}")
        err.winerror = 5
        raise err

    monkeypatch.setattr(store, "media", refuse)
    with caplog.at_level(logging.WARNING, logger="amplifier_web.host.media"):
        media.bind_media(session, store)
    assert media.media_unavailable_reason(session.coordinator) == "media-store-refused"
    messages = [record.getMessage() for record in caplog.records]
    assert any("media-store-refused" in msg and "PermissionError" in msg and "winerror=5" in msg for msg in messages)
    assert all(sentinel not in msg and "secret-user" not in msg for msg in messages)
    await session.coordinator.cleanup()


async def test_media_unavailable_reason_derived_across_lifecycle(tmp_path):
    from amplifier_web.app_guidance import install_app_access

    session = fresh_session("derived-reason")
    store = SessionStore(tmp_path / "sessions")
    media.bind_media(session, store)
    coordinator = session.coordinator
    await session.initialize()

    async def checkpoint():
        return []

    async def bridge(operation, args):
        return {"result": {"image": {"type": "image", "mimeType": "image/png", "data": "eA=="}}}

    try:
        coordinator.register_capability("session.durable_checkpoint", checkpoint)
        await install_app_access(coordinator, bridge, execution_role="root")
        await media.flush_adapters(coordinator)
        # Pre-seal open construction is not an error.
        assert media.media_unavailable_reason(coordinator) is None
        await coordinator.get("orchestrator")._media_consumer.refresh()
        assert media.seal_hook_graph(coordinator) is True
        assert media.media_unavailable_reason(coordinator) is None
        # Mutating a mounted tool outside a configuration phase invalidates the sealed receipt.
        coordinator.get("tools")["rogue"] = SimpleNamespace(name="rogue")
        assert media.media_unavailable_reason(coordinator) == "media-graph-invalidated"
        result = await coordinator.get("tools")["computers"].execute({"operation": "preview"})
        receipt = result.output["result"]["image"]
        assert receipt["modelDelivery"] == "unavailable"
        assert receipt["unavailableReason"] == "media-graph-invalidated"
    finally:
        await session.cleanup()


def test_apply_pending_adapters_direct_checks_slot_identity():
    raw_a, wrapped_a = SimpleNamespace(name="a"), SimpleNamespace(name="a-wrapped")
    raw_b, other_b, wrapped_b = SimpleNamespace(name="b"), SimpleNamespace(name="b-other"), SimpleNamespace(name="b-wrapped")
    raw_c, wrapped_c = SimpleNamespace(name="c"), SimpleNamespace(name="c-wrapped")
    tools = {"a": raw_a, "b": other_b}  # c is absent (e.g. disabled after queueing)
    pending = [
        ("tools", "a", raw_a, wrapped_a),
        ("tools", "b", raw_b, wrapped_b),
        ("tools", "c", raw_c, wrapped_c),
    ]
    coordinator = SimpleNamespace(
        get=lambda kind: tools if kind == "tools" else {},
        get_capability=lambda name: pending if name == "web.media.adapters" else None,
    )
    media.apply_pending_adapters_direct(coordinator)
    assert tools["a"] is wrapped_a
    assert tools["b"] is other_b
    assert "c" not in tools
    assert pending == []
