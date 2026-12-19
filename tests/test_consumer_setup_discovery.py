"""Discover one owned POSIX installation without invoking its launcher."""
import json
import os
from pathlib import Path
import plistlib
import shlex
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_setup_discovery as discovery, deployment_service as services
from test_consumer_installation_record import installed  # Completed, independently validated package fixture.


pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX setup discovery")


@pytest.fixture(autouse=True)
def ordinary_file_modes():
    # The reused sealed payload fixture declares ordinary 0644 files explicitly.
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.fixture
def account(tmp_path, monkeypatch):
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(discovery, "_manager", lambda path: "running" if path.exists() else "absent")
    monkeypatch.setattr(discovery.subprocess, "run", lambda *a, **k: pytest.fail("Discovery ran a program"))
    return home


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    path.chmod(0o600)


def unit(command, ownership):
    return (services.MARKER + "\n[Unit]\nDescription=Amplifier Unified\nAfter=network.target\n"
            "[Service]\nType=simple\nExecStart=" + shlex.join(command) + "\nRestart=on-failure\n"
            "RestartSec=5\nKillMode=mixed\nEnvironment=\"PATH=/usr/bin\"\n"
            f'Environment="AMPLIFIER_SESSION_STATE_HOME={ownership}"\n'
            "[Install]\nWantedBy=default.target\n")


def agent(command, home, workspace, ownership):
    return plistlib.dumps({"Label": services.LAUNCHD_LABEL, "AmplifierUnifiedMarker": services.LAUNCHD_MARKER,
        "ProgramArguments": command, "WorkingDirectory": str(workspace), "RunAtLoad": True, "KeepAlive": True,
        "EnvironmentVariables": {"PATH": "/usr/bin", "AMPLIFIER_SESSION_STATE_HOME": str(ownership),
                                 "AMPLIFIER_UNIFIED_LAUNCHD_LABEL": services.LAUNCHD_LABEL},
        "StandardOutPath": str(home / "logs/launchd.out.log"), "StandardErrorPath": str(home / "logs/launchd.err.log")})


@pytest.fixture
def script(account):
    paths = {"home": account / "old app", "shared": account / ".amplifier",
             "ownership": account / "locks", "workspace": account / "work"}
    for path in paths.values():
        path.mkdir(mode=0o700)
    prefix = account / "uv/tools/amplifier-unified"
    python = prefix / "bin/python3"
    write(python, "synthetic interpreter; must never execute\n")
    metadata = prefix / "lib/python3.13/site-packages/amplifier_unified-0.137.2.dist-info/METADATA"
    write(metadata, "Name: amplifier-unified\nVersion: 0.137.2\n")
    launcher = prefix / "bin/amplifier-unified"
    write(launcher, "#!" + str(python) + "\n" + discovery._ENTRYPOINTS[0])
    link = account / ".local/bin/amplifier-unified"
    link.parent.mkdir(parents=True)
    link.symlink_to(launcher)
    command = [str(link), "--no-open", "--data-dir", str(paths["home"]), "--workspace", str(paths["workspace"]), "serve"]
    service = services.unit_path()
    write(service, unit(command, paths["ownership"]))
    return SimpleNamespace(paths=paths, prefix=prefix, python=python, metadata=metadata, launcher=launcher,
                           link=link, command=command, service=service, destination=account / "Amplifier")


def test_fresh_does_not_guess_from_cwd_path_or_environment(account, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_HOME", "/unrelated/config")
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", "/unrelated/data")
    monkeypatch.chdir(account)
    destination = account / "Amplifier"
    found = discovery.discover(destination)
    assert found["kind"] == "fresh" and not destination.exists()
    assert discovery.resolve(found["selection"], destination) == {"root": destination}


def test_script_recovers_registered_roots_and_bootstrap_without_running_it(script, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_HOME", "/unrelated/config")
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found.get("message")
    assert set(found["selection"]) == {"schemaVersion", "identity"}
    assert discovery.resolve(found["selection"], script.destination) == {**script.paths, "bootstrap": script.prefix}
    assert not script.destination.exists()


@pytest.mark.parametrize("foreign", [False, True])
def test_new_script_command_keeps_generated_entrypoint_ownership_check(script, foreign):
    launcher = script.launcher.with_name("amplifier")
    script.launcher.rename(launcher)
    link = script.link.with_name("amplifier")
    link.symlink_to(launcher)
    command = [str(link), *script.command[1:]]
    write(script.service, unit(command, script.paths["ownership"]))
    if foreign:
        write(launcher, "#!" + str(script.python) + "\nfrom another_app import main\nmain()\n")
    found = discovery.discover(script.destination)
    assert found["kind"] == ("blocked" if foreign else "script")
    assert not script.destination.exists()


def test_empty_owned_service_settings_directory_is_kept(script):
    settings = script.service.with_name(script.service.name + ".d")
    settings.mkdir(mode=0o700)
    before = discovery._identity(settings.stat())
    service = script.service.read_bytes()
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found
    assert discovery.resolve(found["selection"], script.destination) == {**script.paths, "bootstrap": script.prefix}
    assert discovery._identity(settings.stat()) == before
    assert list(settings.iterdir()) == [] and script.service.read_bytes() == service
    assert not script.destination.exists()


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling-link", "writable", "foreign",
                                  "hidden-entry", "directory-entry"])
def test_service_settings_directory_keeps_unsafe_or_nonempty_refusals(script, monkeypatch, kind):
    settings = script.service.with_name(script.service.name + ".d")
    if kind == "file":
        settings.write_text("")
    elif kind in {"symlink", "dangling-link"}:
        target = settings.with_name("other-settings")
        if kind == "symlink":
            target.mkdir(mode=0o700)
        settings.symlink_to(target, target_is_directory=True)
    else:
        settings.mkdir(mode=0o700)
        if kind == "writable":
            settings.chmod(0o775)
        elif kind == "foreign":
            original = Path.stat
            def foreign(path, *args, **kwargs):
                info = original(path, *args, **kwargs)
                if path == settings:
                    fields = list(info)
                    fields[4] += 1
                    return os.stat_result(fields)
                return info
            monkeypatch.setattr(Path, "stat", foreign)
        elif kind == "hidden-entry":
            (settings / ".kept").write_text("")
        else:
            (settings / "nested").mkdir()
    found = discovery.discover(script.destination)
    assert found["kind"] == "blocked" and found["selection"] is None
    assert os.path.lexists(settings) and not script.destination.exists()


@pytest.mark.parametrize("change", ["appeared", "removed", "replaced", "mode", "entry"])
def test_service_settings_directory_changes_fence_the_saved_selection(script, change):
    settings = script.service.with_name(script.service.name + ".d")
    if change != "appeared":
        settings.mkdir(mode=0o700)
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found
    if change == "appeared":
        settings.mkdir(mode=0o700)
    elif change == "removed":
        settings.rmdir()
    elif change == "replaced":
        settings.rename(settings.with_name("previous-settings"))
        settings.mkdir(mode=0o700)
    elif change == "mode":
        settings.chmod(0o755)
    else:
        write(settings / "override.conf", "[Service]\nEnvironment=EXTRA=setting\n")
    with pytest.raises(ValueError):
        discovery.resolve(found["selection"], script.destination)
    assert not script.destination.exists()


def test_service_settings_directory_replaced_during_listing_is_refused(script, monkeypatch):
    settings = script.service.with_name(script.service.name + ".d")
    settings.mkdir(mode=0o700)
    original = Path.iterdir
    def replaced(path):
        if path == settings:
            settings.rename(settings.with_name("previous-settings"))
            settings.mkdir(mode=0o700)
            return iter(())
        return original(path)
    monkeypatch.setattr(Path, "iterdir", replaced)
    found = discovery.discover(script.destination)
    assert found["kind"] == "blocked" and found["selection"] is None
    assert not script.destination.exists()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("nested", [False, True])
def test_unused_script_ownership_path_stays_absent(script, monkeypatch, platform, nested):
    script.paths["ownership"].rmdir()
    if nested:
        script.paths["ownership"] /= "amplifier/sessions"
    monkeypatch.setattr(sys, "platform", platform)
    if platform == "darwin":
        write(services.launchd_path(), agent(script.command, script.paths["home"],
              script.paths["workspace"], script.paths["ownership"]))
    else:
        write(script.service, unit(script.command, script.paths["ownership"]))
    before = set(script.destination.parent.rglob("*"))
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found.get("message")
    assert discovery.resolve(found["selection"], script.destination)["ownership"] == script.paths["ownership"]
    assert set(script.destination.parent.rglob("*")) == before
    assert not script.paths["ownership"].exists()


@pytest.mark.parametrize("change", ["appeared", "link", "ancestor"])
def test_missing_ownership_selection_refuses_appearance_or_changed_ancestor(script, change):
    original = script.paths["ownership"]
    script.paths["ownership"] = original / "sessions"
    write(script.service, unit(script.command, script.paths["ownership"]))
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found.get("message")
    if change == "appeared":
        script.paths["ownership"].mkdir(mode=0o700)
    elif change == "link":
        script.paths["ownership"].symlink_to(original / "missing")
    else:
        original.rename(original.with_name("retained-locks"))
        original.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        discovery.resolve(found["selection"], script.destination)
    assert not script.destination.exists()


@pytest.mark.parametrize("kind", ["file", "link", "writable", "foreign"])
def test_ownership_root_keeps_present_path_refusals(script, monkeypatch, kind):
    path = script.paths["ownership"]
    if kind in {"file", "link"}:
        path.rmdir()
        if kind == "file":
            path.write_text("not a directory")
        else:
            path.symlink_to(path.with_name("absent"))
    elif kind == "writable":
        path.chmod(0o775)
    else:
        original = Path.lstat
        def foreign(candidate, *args, **kwargs):
            info = original(candidate, *args, **kwargs)
            if candidate == path:
                fields = list(info)
                fields[4] += 1
                return os.stat_result(fields)
            return info
        monkeypatch.setattr(Path, "lstat", foreign)
    assert discovery.discover(script.destination)["kind"] == "blocked"
    assert not script.destination.exists()


@pytest.mark.parametrize("shared_private", [True, False])
def test_generated_uv_0775_software_is_identity_data_without_permission_changes(script, monkeypatch, shared_private):
    # Real retained uv layout: launcher/prefix/bin 0775, metadata 0664 and
    # shared through uv's hardlink cache. The old software must never run.
    for path in (script.prefix, script.launcher.parent, script.launcher):
        path.chmod(0o775)
    script.metadata.chmod(0o664)
    os.link(script.metadata, script.prefix.parent / "cached-metadata")
    os.link(script.metadata, script.prefix.parent / "another-metadata")
    if not shared_private:
        script.paths["shared"].chmod(0o775)
    watched = (script.prefix, script.launcher.parent, script.launcher, script.metadata, script.paths["shared"])
    before = {path: path.stat() for path in watched}
    monkeypatch.setattr(os, "chmod", lambda *a, **k: pytest.fail("Discovery changed permissions"))
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: pytest.fail("Discovery changed permissions"))
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found
    assert ("sharedFolderPrivacy" in found) is not shared_private
    resolved = discovery.resolve(found["selection"], script.destination, allow_private_folder=not shared_private)
    assert resolved == {**script.paths, "bootstrap": script.prefix}
    fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
    assert all(all(getattr(path.stat(), key) == getattr(info, key) for key in fields)
               for path, info in before.items())
    assert script.metadata.stat().st_nlink == 3
    # The software-data exception must never reach service or pointer reads.
    with pytest.raises(ValueError, match="installation identity"):
        discovery._read(script.launcher)
    assert not script.destination.exists()


@pytest.mark.parametrize("change", ["body", "other-interpreter", "hardlink", "oversized"])
def test_group_writable_unknown_or_aliased_entrypoint_still_refuses(script, change):
    script.launcher.chmod(0o775)
    if change == "body":
        script.launcher.write_text(script.launcher.read_text() + "\n__import__('os').system('must never run')\n")
    elif change == "other-interpreter":
        script.launcher.write_text("#!/another/bin/python\n" + discovery._ENTRYPOINTS[0])
    elif change == "hardlink":
        os.link(script.launcher, script.prefix / "another-launcher")
    else:
        script.launcher.write_bytes(b"#" * (discovery._LIMIT + 1))
    found = discovery.discover(script.destination)
    assert found["kind"] == "blocked" and found["selection"] is None
    assert not script.destination.exists()


@pytest.mark.parametrize("change", ["launcher-inode", "launcher-mode", "prefix-mode", "bin-inode"])
def test_software_identity_changes_fence_the_saved_selection(script, change):
    script.launcher.chmod(0o775)
    script.prefix.chmod(0o775)
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found
    if change == "launcher-inode":
        replacement = script.launcher.with_name("replacement")
        replacement.write_bytes(script.launcher.read_bytes())
        replacement.chmod(0o775)
        replacement.replace(script.launcher)
    elif change == "launcher-mode":
        script.launcher.chmod(0o755)
    elif change == "prefix-mode":
        script.prefix.chmod(0o755)
    else:
        previous = script.launcher.parent.with_name("old-bin")
        script.launcher.parent.rename(previous)
        script.launcher.parent.mkdir(mode=0o700)
        for name in (script.launcher.name, script.python.name):
            write(script.launcher.parent / name, (previous / name).read_bytes())
    with pytest.raises(ValueError, match="changed"):
        discovery.resolve(found["selection"], script.destination)
    assert not script.destination.exists()


def test_entrypoint_read_refuses_a_named_file_replaced_during_read(script, monkeypatch):
    original = os.fdopen

    class Replaced:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def read(self, limit):
            raw = self.stream.read(limit)
            replacement = script.launcher.with_name("replacement")
            write(replacement, raw)
            replacement.replace(script.launcher)
            return raw

    monkeypatch.setattr(os, "fdopen", lambda *a, **k: Replaced(original(*a, **k)))
    with pytest.raises(ValueError, match="changed"):
        discovery._read_entrypoint(script.launcher)


@pytest.mark.parametrize("kind", ["foreign", "symlink", "fifo", "special-mode"])
def test_entrypoint_reader_retains_owned_ordinary_file_boundary(script, monkeypatch, kind):
    path = script.launcher
    if kind == "foreign":
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    elif kind == "symlink":
        path = script.prefix / "aliased-launcher"
        path.symlink_to(script.launcher)
    elif kind == "fifo":
        path = script.prefix / "not-a-file"
        os.mkfifo(path)
    else:
        path.chmod(0o4775)
    with pytest.raises(ValueError):
        discovery._read_entrypoint(path)


@pytest.mark.parametrize("kind", ["foreign", "symlink", "changed-during-read"])
def test_legacy_software_prefix_must_remain_the_same_owned_directory(script, monkeypatch, kind):
    path = script.prefix
    if kind == "foreign":
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    elif kind == "symlink":
        path = script.prefix.with_name("aliased-prefix")
        path.symlink_to(script.prefix, target_is_directory=True)
    else:
        original = discovery.generations.bootstrap_identity

        def changed(prefix, **kwargs):
            result = original(prefix, **kwargs)
            prefix.chmod(0o775)
            return result

        monkeypatch.setattr(discovery.generations, "bootstrap_identity", changed)
    with pytest.raises(ValueError):
        discovery.legacy_bootstrap_identity(path)


@pytest.mark.parametrize("kind", ["metadata-symlink", "direct-symlink", "fifo", "oversized", "foreign"])
def test_legacy_metadata_is_bounded_owned_data_not_a_path_to_execute_or_follow(script, monkeypatch, kind):
    script.prefix.chmod(0o775)
    script.launcher.chmod(0o775)
    if kind == "metadata-symlink":
        target = script.metadata.with_name("metadata-original")
        script.metadata.rename(target)
        script.metadata.symlink_to(target)
    elif kind == "direct-symlink":
        script.metadata.with_name("direct_url.json").symlink_to("absent-file")
    elif kind == "fifo":
        script.metadata.unlink()
        os.mkfifo(script.metadata)
    elif kind == "oversized":
        script.metadata.write_bytes(b"x" * (discovery._LIMIT + 1))
    else:
        inode = script.metadata.stat().st_ino
        original = os.fstat

        def foreign(fd):
            info = original(fd)
            return SimpleNamespace(**{**discovery._identity(info), "st_uid": info.st_uid + 1}) if info.st_ino == inode else info

        monkeypatch.setattr(os, "fstat", foreign)
    found = discovery.discover(script.destination)
    assert found["kind"] == "blocked" and found["selection"] is None
    assert not script.destination.exists()


@pytest.mark.parametrize("launch", ["module", "legacy-console", "mac"])
def test_canonical_other_launch_forms(script, monkeypatch, launch):
    command = script.command
    if launch == "module":
        command = [str(script.python), "-m", "amplifier_web", *command[1:]]
    elif launch == "legacy-console":
        write(script.launcher, "#!" + str(script.python) + "\n" + discovery._ENTRYPOINTS[1])
    else:
        monkeypatch.setattr(sys, "platform", "darwin")
        write(services.launchd_path(), agent(command, script.paths["home"], script.paths["workspace"], script.paths["ownership"]))
    if launch != "mac":
        write(script.service, unit(command, script.paths["ownership"]))
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found.get("message")
    assert discovery.resolve(found["selection"], script.destination)["bootstrap"] == script.prefix


@pytest.mark.parametrize("change", ["service", "bootstrap", "launcher", "new-pointer"])
def test_resolve_fences_changed_identity_without_accepting_old_paths(script, change):
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found.get("message")
    if change == "service":
        write(script.service, script.service.read_text().replace("RestartSec=5", "RestartSec=8"))
    elif change == "bootstrap":
        write(script.metadata, "Name: amplifier-unified\nVersion: 0.137.3\n")
    elif change == "launcher":
        write(script.launcher, "#!/bin/sh\nexit 1\n")
    else:
        write(script.paths["home"] / "updates/application-active.json", '{"schema":1}')
    with pytest.raises((ValueError, KeyError)):
        discovery.resolve(found["selection"], script.destination)
    assert not script.destination.exists()


def test_caller_supplied_paths_are_not_an_authority(script):
    found = discovery.discover(script.destination)
    forged = {**found["selection"], "home": "/another/account/data"}
    with pytest.raises(ValueError, match="changed"):
        discovery.resolve(forged, script.destination)
    with pytest.raises(ValueError, match="changed"):
        discovery.resolve(found["selection"], script.destination.with_name("elsewhere"))


@pytest.mark.parametrize("change", ["comment-only", "different-program", "duplicate-launch", "environment-file",
                                    "duplicate-environment", "shared-override", "symlink-unit", "drop-in", "symlink-data"])
def test_ambiguous_or_custom_service_is_blocked(script, change):
    original = script.service.read_text()
    if change == "comment-only":
        write(script.service, "# " + original.replace("\n", "\n# "))
    elif change == "different-program":
        write(script.service, original.replace(str(script.link), "/other/amplifier"))
    elif change == "duplicate-launch":
        write(script.service, original.replace("Restart=", "ExecStart=/another/app\nRestart="))
    elif change == "environment-file":
        write(script.service, original.replace("Restart=", "EnvironmentFile=/unrelated/env\nRestart="))
    elif change == "duplicate-environment":
        write(script.service, original.replace("Restart=", 'Environment="PATH=/another/bin"\nRestart='))
    elif change == "shared-override":
        write(script.service, original.replace("Restart=", 'Environment="AMPLIFIER_HOME=/another/account"\nRestart='))
    elif change == "symlink-unit":
        other = script.service.with_name("other")
        script.service.rename(other)
        script.service.symlink_to(other)
    elif change == "drop-in":
        write(script.service.with_name(script.service.name + ".d") / "override.conf", "[Service]\nRestartSec=8\n")
    else:
        home = script.paths["home"]
        home.rmdir()
        home.symlink_to(script.paths["workspace"], target_is_directory=True)
    found = discovery.discover(script.destination)
    assert found["kind"] == "blocked", found
    assert found["selection"] is None and not script.destination.exists()


def test_unreachable_manager_is_not_fresh(account, monkeypatch):
    def unavailable(path):
        raise ValueError("The background service manager could not be reached.")
    monkeypatch.setattr(discovery, "_manager", unavailable)
    assert discovery.discover(account / "Amplifier")["kind"] == "blocked"


def test_service_from_another_registration_is_not_fresh(account, monkeypatch):
    monkeypatch.setattr(discovery, "_manager", lambda _: "running")
    assert discovery.discover(account / "Amplifier")["kind"] == "blocked"


def test_fresh_selection_is_invalid_when_files_appear(account):
    destination = account / "Amplifier"
    found = discovery.discover(destination)
    write(destination / "keep.txt", "do not replace")
    with pytest.raises(ValueError, match="contains files"):
        discovery.resolve(found["selection"], destination)
    assert (destination / "keep.txt").read_text() == "do not replace"


@pytest.mark.parametrize("empty_settings", [False, True])
def test_completed_consumer_keeps_its_bound_roots(account, installed, empty_settings):
    command = [str(installed.root / "bin/amplifier-unified"), "--no-open", "--data-dir", str(installed.home),
               "--workspace", str(installed.locations["workspace"]), "serve"]
    write(services.unit_path(), unit(command, installed.locations["ownership"]))
    if empty_settings:
        services.unit_path().with_name(services.UNIT_NAME + ".d").mkdir(mode=0o700)
    found = discovery.discover(account / "different default")
    assert found["kind"] == "consumer", found.get("message")
    assert found["root"] == str(installed.root)
    assert discovery.resolve(found["selection"], account / "different default") == {
        **installed.locations, "bootstrap": installed.root / "bootstrap/python"}


def test_completed_consumer_can_still_await_first_ownership_acquisition(account, installed):
    (installed.locations["ownership"] / "owner.json").unlink()
    installed.locations["ownership"].rmdir()
    command = [str(installed.root / "bin/amplifier-unified"), "--no-open", "--data-dir", str(installed.home),
               "--workspace", str(installed.locations["workspace"]), "serve"]
    write(services.unit_path(), unit(command, installed.locations["ownership"]))
    found = discovery.discover(account / "another-installation")
    assert found["kind"] == "consumer", found.get("message")
    assert not installed.locations["ownership"].exists()
    assert not (account / ".amplifier").exists()


def test_native_discovery_wire_examples(account, script, installed, tmp_path):
    original = script.service.read_bytes()
    script.service.unlink()
    fresh = discovery.discover(script.destination)
    write(script.service, original)
    legacy = discovery.discover(script.destination)
    command = [str(installed.root / "bin/amplifier-unified"), "--no-open", "--data-dir", str(installed.home),
               "--workspace", str(installed.locations["workspace"]), "serve"]
    write(services.unit_path(), unit(command, installed.locations["ownership"]))
    consumer = discovery.discover(script.destination)
    assert [item["kind"] for item in (fresh, legacy, consumer)] == ["fresh", "script", "consumer"]
    assert all(item["operation"] is None and item["selection"] for item in (fresh, legacy, consumer))
    assert consumer["root"] == str(installed.root) != str(script.destination)
    (tmp_path / "discovery-wire-examples.json").write_text(json.dumps({
        "discover-fresh": fresh, "discover-script": legacy, "discover-consumer": consumer}, indent=2))


@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux folder permissions and /proc mount identity")
def test_owned_group_writable_shared_home_is_discovered_without_permission_effects(script, monkeypatch):
    shared = script.paths["shared"]
    shared.chmod(0o775)
    kept = shared / "settings.yaml"
    write(kept, "existing connection and settings")
    before = shared.stat()
    monkeypatch.setattr(os, "fchmod", lambda *args: pytest.fail("Discovery changed permissions"))
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found
    assert found["sharedFolderPrivacy"]["path"] == str(shared)
    assert found["sharedFolderPrivacy"]["mode"] == "0o775"
    assert set(found["selection"]) == {"schemaVersion", "identity"}
    with pytest.raises(ValueError, match="Confirm making"):
        discovery.resolve(found["selection"], script.destination)
    assert discovery.resolve(found["selection"], script.destination, allow_private_folder=True)["shared"] == shared
    assert shared.stat().st_ino == before.st_ino and shared.stat().st_mode == before.st_mode
    assert kept.read_text() == "existing connection and settings"
    assert not script.destination.exists()


@pytest.mark.parametrize("change", ["service", "service-state", "shared-inode", "shared-mode", "service-during-revalidation"])
@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux folder permissions and /proc mount identity")
def test_permission_recovery_rechecks_the_original_service_and_folder(script, monkeypatch, change):
    from amplifier_web import consumer_setup_permissions as permissions
    shared = script.paths["shared"]
    shared.chmod(0o775)
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found

    def change_service():
        write(script.service, script.service.read_text().replace("RestartSec=5", "RestartSec=8"))

    if change == "service":
        change_service()
    elif change == "service-state":
        monkeypatch.setattr(discovery, "_manager", lambda _: "absent")
    elif change == "shared-inode":
        shared.rename(shared.with_name("previous-shared"))
        shared.mkdir(mode=0o700)
        shared.chmod(0o775)
    elif change == "shared-mode":
        shared.chmod(0o770)
    else:
        original = permissions.make_private

        def raced(path, expected, revalidate):
            def check():
                change_service()
                revalidate()
            return original(path, expected, check)

        monkeypatch.setattr(permissions, "make_private", raced)
    monkeypatch.setattr(os, "fchmod", lambda *args: pytest.fail("Changed selection reached permission effect"))
    with pytest.raises(ValueError, match="changed"):
        discovery.make_shared_private(found["selection"], script.destination)
    assert shared.stat().st_mode & 0o777 == (0o770 if change == "shared-mode" else 0o775)
    assert not script.destination.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux folder permissions and /proc mount identity")
def test_confirmed_privacy_change_requires_new_strict_discovery_selection(script):
    shared = script.paths["shared"]
    shared.chmod(0o775)
    before = discovery.discover(script.destination)
    proof = discovery.make_shared_private(before["selection"], script.destination)
    assert proof["path"] == str(shared)
    assert proof["before"]["st_ino"] == proof["after"]["st_ino"]
    assert proof["before"]["st_mode"] & 0o777 == 0o775
    assert proof["after"]["st_mode"] & 0o777 == 0o700
    after = discovery.discover(script.destination)
    assert after["kind"] == "script" and "sharedFolderPrivacy" not in after
    assert after["selection"] != before["selection"]
    with pytest.raises(ValueError, match="changed"):
        discovery.resolve(before["selection"], script.destination)
    assert discovery.resolve(after["selection"], script.destination)["shared"] == shared


def test_macos_does_not_offer_linux_permission_recovery(script, monkeypatch):
    script.paths["shared"].chmod(0o775)
    monkeypatch.setattr(sys, "platform", "darwin")
    write(services.launchd_path(), agent(script.command, script.paths["home"],
                                       script.paths["workspace"], script.paths["ownership"]))
    found = discovery.discover(script.destination)
    assert found["kind"] == "blocked" and found["selection"] is None
    assert "sharedFolderPrivacy" not in found
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o775


@pytest.mark.parametrize("throttle_case,fmt,accepted", [
    ("absent", plistlib.FMT_XML, True),
    (services.LAUNCHD_THROTTLE_INTERVAL, plistlib.FMT_XML, True),
    (1, plistlib.FMT_XML, False),
    (True, plistlib.FMT_XML, False),
    (None, plistlib.FMT_BINARY, False),
])
def test_macos_launchd_throttle_interval_validation(script, monkeypatch, throttle_case, fmt, accepted):
    monkeypatch.setattr(sys, "platform", "darwin")
    plist = plistlib.loads(agent(script.command, script.paths["home"],
                                 script.paths["workspace"], script.paths["ownership"]))
    if throttle_case != "absent":
        plist["ThrottleInterval"] = throttle_case
    raw = plistlib.dumps(plist, fmt=fmt)
    if accepted:
        command, discovered = discovery._definition(raw)
        assert command == script.command
        assert discovered["home"] == script.paths["home"]
    else:
        with pytest.raises(ValueError, match="customized"):
            discovery._definition(raw)
