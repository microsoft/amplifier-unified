"""Per-user launchd removal; mocked adapters do not qualify a native package."""
import ctypes
import errno
import hashlib
import os
import plistlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_uninstall as removal, consumer_installation as installation
from amplifier_web import consumer_setup_operations as operations, consumer_setup_discovery as discovery
from amplifier_web import deployment_service as services, reset
from test_consumer_installation import delivery, install  # noqa: F401

NATIVE_DARWIN = sys.platform == "darwin"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor and launchd adapter")


@pytest.fixture
async def mac_install(tmp_path, delivery, monkeypatch):
    root, value = await install(tmp_path, delivery)
    monkeypatch.setattr(sys, "platform", "darwin")
    plist = tmp_path / "LaunchAgents/com.microsoft.amplifier-unified.plist"
    plist.parent.mkdir(mode=0o700)
    monkeypatch.setattr(services, "launchd_path", lambda: plist)
    state, calls = ["absent"], []
    monkeypatch.setattr(discovery, "_manager", lambda _: state[0])
    monkeypatch.setattr(removal, "_darwin_mount", lambda fd: (os.fstat(fd).st_dev,))
    monkeypatch.setattr(removal, "_darwin_access", lambda fd: None)
    monkeypatch.setattr(reset, "assert_no_processes", lambda *args: None)
    def bootout(uid):
        calls.append(("bootout", uid))
        state[0] = "absent"
    monkeypatch.setattr(services, "_launchd_bootout", bootout)
    monkeypatch.setattr(services, "_systemctl", lambda *args, **kwargs: pytest.fail("No systemd on Mac"))
    return root, value, plist, state, calls


def registration(root, value, plist):
    home = root / "app"
    raw = plistlib.dumps({"Label": services.LAUNCHD_LABEL,
        "AmplifierUnifiedMarker": services.LAUNCHD_MARKER,
        "ProgramArguments": [value["launcher"], "--no-open", "--data-dir", str(home),
                             "--workspace", str(root / "workspace"), "serve"],
        "WorkingDirectory": str(root / "workspace"), "KeepAlive": True, "RunAtLoad": True,
        "EnvironmentVariables": {"AMPLIFIER_SESSION_STATE_HOME": str(root / "ownership"),
                                 "AMPLIFIER_UNIFIED_LAUNCHD_LABEL": services.LAUNCHD_LABEL},
        "StandardOutPath": str(home / "logs/launchd.out.log"),
        "StandardErrorPath": str(home / "logs/launchd.err.log")})
    plist.write_bytes(raw)
    plist.chmod(0o600)
    return hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("loaded", ["running", "stopped", "absent"])
async def test_launchd_removal_uses_normal_stop_only_if_loaded_and_keeps_native_package(mac_install, tmp_path, loaded, monkeypatch):
    root, value, plist, state, calls = mac_install
    registration(root, value, plist)
    state[0] = loaded
    native = tmp_path / "Applications/Amplifier.app/native-helper"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"separate native owner")
    offer = removal.plan(root)
    assert offer["scope"] == "per-user-host" and not offer["nativeApplicationRemoved"]
    assert not any("Applications" in path for path in offer["softwarePaths"])
    result = await removal.remove(root, offer["plan"])
    assert calls == ([] if loaded == "absent" else [("bootout", os.getuid())])
    assert not plist.exists() and not (root / "bin/amplifier-unified").exists()
    assert native.read_bytes() == b"separate native owner"
    assert result["status"] == "removed" and not result["nativeApplicationRemoved"]
    from amplifier_web import consumer_setup
    async def forbidden(*args):
        pytest.fail("Observation must not execute the removed launcher")
    monkeypatch.setattr(consumer_setup, "_observe", forbidden)
    assert await operations.observe(result["operation"]) == result


@pytest.mark.parametrize("state", ["running", "stopped", "starting", "unknown"])
async def test_exact_launchd_unregistration_never_boots_out_a_loaded_or_unknown_job(mac_install, state):
    root, value, plist, states, calls = mac_install
    expected = registration(root, value, plist)
    states[0] = state
    with pytest.raises(ValueError):
        services.uninstall(root / "app", expected_registration_sha256=expected)
    assert plist.exists() and calls == []


async def test_launchd_changed_definition_refuses_and_cannot_claim_native_removal(mac_install):
    root, value, plist, state, calls = mac_install
    expected = registration(root, value, plist)
    plist.write_bytes(plist.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="registration changed"):
        services.uninstall(root / "app", expected_registration_sha256=expected)
    assert plist.exists() and calls == []


def acl_library(kinds, *, end_errno=errno.EINVAL, valid=True):
    freed, cursor = [], [-1]
    def get(fd, kind):
        assert kind == 0x100
        return 1234
    def free(acl):
        freed.append(acl)
        return 0
    def entry(acl, which, pointer):
        assert which == (0 if cursor[0] == -1 else -1)
        cursor[0] += 1
        if cursor[0] >= len(kinds):
            ctypes.set_errno(end_errno)
            return -1
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] = cursor[0] + 100
        return 0
    def tag(entry, pointer):
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_int))[0] = kinds[entry.value - 100]
        return 0
    return SimpleNamespace(acl_get_fd_np=get, acl_free=free, acl_get_entry=entry,
                           acl_get_tag_type=tag, acl_valid=lambda _: 0 if valid else -1), freed


@pytest.mark.parametrize("kinds", [[], [2], [2, 2]])
def test_mac_acl_reader_accepts_empty_or_normal_deny_entries_and_frees_native_value(monkeypatch, kinds):
    lib, freed = acl_library(kinds)
    monkeypatch.setattr(removal, "_darwin_library", lambda: lib)
    removal._darwin_access(9)
    assert freed == [1234]


@pytest.mark.parametrize("kinds,error,valid", [([1], errno.EINVAL, True), ([99], errno.EINVAL, True),
                                              ([], errno.EIO, True), ([], errno.EINVAL, False)])
def test_mac_acl_reader_refuses_allow_unknown_or_unreadable_rules(monkeypatch, kinds, error, valid):
    lib, freed = acl_library(kinds, end_errno=error, valid=valid)
    monkeypatch.setattr(removal, "_darwin_library", lambda: lib)
    with pytest.raises(ValueError):
        removal._darwin_access(9)
    assert freed == [1234]


@pytest.mark.parametrize("filesystem,flags,allowed", [(b"apfs", 0x1000, True), (b"hfs", 0x1000, True),
    (b"nfs", 0, False), (b"apfs", 0, False), (b"apfs", 0x201000, False), (b"apfs", 0x1001, False)])
def test_mac_mount_uses_descriptor_fsid_and_mountpoint_with_local_owned_filesystem(monkeypatch, filesystem, flags, allowed):
    def native(fd, pointer):
        assert fd == 17
        value = pointer._obj
        assert ctypes.sizeof(value) == 2168
        value.fsid[0], value.fsid[1] = 19, 27
        value.name, value.mounted, value.flags = filesystem, b"/System/Volumes/Data", flags
        return 0
    monkeypatch.setattr(removal, "_darwin_library", lambda: SimpleNamespace(fstatfs=native))
    removal._darwin_mount_api.cache_clear()
    try:
        if allowed:
            assert removal._darwin_mount(17) == ((19, 27), b"/System/Volumes/Data")
        else:
            with pytest.raises(ValueError, match="local Mac filesystem"):
                removal._darwin_mount(17)
    finally:
        removal._darwin_mount_api.cache_clear()


@pytest.mark.skipif(not NATIVE_DARWIN, reason="Actual macOS libc filesystem and ACL APIs")
def test_native_mac_filesystem_and_deny_acl(tmp_path):
    path = tmp_path.resolve() / "owned"
    path.mkdir(mode=0o700)
    with removal._parent(path) as parent:
        mount = removal._mount(parent)
        assert mount[1].startswith(b"/")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        removal._darwin_access(fd)
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete", str(path)], check=True)
        removal._darwin_access(fd)
        subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(path)], check=True)
        with pytest.raises(ValueError, match="additional access grants"):
            removal._darwin_access(fd)
    finally:
        os.close(fd)
        subprocess.run(["/bin/chmod", "-N", str(path)], check=True)


@pytest.mark.parametrize("error,unlink,accepted", [(errno.ENOENT, False, True),
    (errno.ENOENT, True, False), (errno.EACCES, False, False), (errno.EOPNOTSUPP, False, False)])
def test_mac_absent_acl_is_distinct_from_unlinked_or_failed_read(tmp_path, monkeypatch, error, unlink, accepted):
    path = tmp_path / "owned-file"
    path.write_text("owned")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    lib, freed = acl_library([])
    def absent(*args):
        ctypes.set_errno(error)
        return None
    lib.acl_get_fd_np = absent
    monkeypatch.setattr(removal, "_darwin_library", lambda: lib)
    try:
        if unlink:
            path.unlink()
        if accepted:
            removal._darwin_access(fd)
        else:
            with pytest.raises(OSError):
                removal._darwin_access(fd)
        assert freed == []
    finally:
        os.close(fd)


async def test_mac_reinstall_after_removal_keeps_original_paths_and_stopped_choice(mac_install, delivery, monkeypatch):
    from amplifier_web import consumer_updates, consumer_setup
    from test_consumer_updates import fake_runner, SOURCE, VERSION, TARGET
    root, value, plist, _, calls = mac_install
    removed = await removal.remove(root, removal.plan(root)["plan"])
    found = await operations.discover(root)
    assert found["removed"] and found["service"]["registered"] is False
    runner, _ = fake_runner(delivery[2])
    original = consumer_updates.qualify_runtime
    async def qualify(runtime, *, run=None):
        return await original(runtime, run=runner)
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    monkeypatch.setattr(consumer_setup, "_start", lambda *a: pytest.fail("Stopped reinstall never starts"))
    prepared = await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(root), "delivery": delivery[1], "revision": SOURCE, "version": VERSION,
        "target": TARGET, "selection": found["selection"]})
    assert prepared["status"] == "prepared", prepared
    saved = operations.read(root / operations.RECORD)
    assert saved["repair"]["servicePath"] == str(plist)
    assert saved["repair"]["completedRemoval"]["id"] == removed["operation"]["id"]
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "installed", result
    assert result["service"] == {"requested": False, "registered": False, "ready": False}
    assert calls == [] and installation.paths(root) == installation.paths(root, value)
