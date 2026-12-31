"""Linux remote-install prerequisites: linger, fresh rollback, remote origins, offer CLI."""
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys

import pytest
from aiohttp import web
from filelock import FileLock

from amplifier_web import cli, consumer_setup as entry, consumer_setup_operations as operations
from amplifier_web import consumer_installation as installation, consumer_setup_discovery as discovery
from amplifier_web import consumer_online, deployment, deployment_service as services, reset, tls
from amplifier_web.errors import AppError
from amplifier_web.linked_instances import LinkedInstances, _parse_offer
from amplifier_web.server import create_app
from types import SimpleNamespace
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_local_browser_trust import (  # noqa: F401
    check_material, home, material_request, network_template)
from test_consumer_setup_operations import selected  # noqa: F401
from test_service import Runtime

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX setup; Windows has its native owner")
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd user services")


# Headless linger preflight

def loginctl(monkeypatch, *replies, executable="/usr/bin/loginctl"):
    """Script loginctl's replies; anything beyond the script is a test failure."""
    import pwd
    monkeypatch.setattr(operations.sys, "platform", "linux")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: type("User", (), {"pw_name": "remote user"}))
    monkeypatch.setattr(operations.shutil, "which", lambda name: executable)
    calls, pending = [], list(replies)

    def run(command, **options):
        assert options["timeout"] and "shell" not in options
        calls.append(command[1:])
        reply = pending.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return subprocess.CompletedProcess(command, reply[0], reply[1], "")

    monkeypatch.setattr(operations.subprocess, "run", run)
    return calls


SHOW = ["show-user", "remote user", "-p", "Linger"]
ENABLE = ["--no-ask-password", "enable-linger", "remote user"]
YES, NO = (0, "Linger=yes\n"), (0, "Linger=no\n")


def test_lingering_account_needs_no_change(monkeypatch):
    calls = loginctl(monkeypatch, YES)
    operations.ensure_linger()
    assert calls == [SHOW]


@pytest.mark.parametrize("first", [NO, (1, "")], ids=["not-lingering", "no-user-record"])
def test_one_unprivileged_enable_is_confirmed_by_reading_back(monkeypatch, first):
    calls = loginctl(monkeypatch, first, (0, ""), YES)
    operations.ensure_linger()
    assert calls == [SHOW, ENABLE, SHOW]


@pytest.mark.parametrize("replies", [
    [NO, (1, ""), NO],
    [NO, (0, ""), NO],
    [NO, subprocess.TimeoutExpired("loginctl", 10), NO],
    [OSError("cannot execute"), OSError("cannot execute"), OSError("cannot execute")],
], ids=["denied", "claimed-success", "timeout", "unusable"])
def test_failed_enable_gives_the_exact_admin_command(monkeypatch, replies):
    calls = loginctl(monkeypatch, *replies)
    with pytest.raises(ValueError) as refused:
        operations.ensure_linger()
    message = str(refused.value)
    assert message.endswith("sudo loginctl enable-linger 'remote user'") and "\n" not in message
    assert calls == [SHOW, ENABLE, SHOW] and not any("sudo" in part for call in calls for part in call)


def test_missing_loginctl_fails_closed(monkeypatch):
    calls = loginctl(monkeypatch, executable=None)
    with pytest.raises(ValueError, match="loginctl.*not found"):
        operations.ensure_linger()
    assert calls == []


def test_other_platforms_are_unaffected(monkeypatch):
    calls = loginctl(monkeypatch)
    monkeypatch.setattr(operations.sys, "platform", "darwin")
    operations.ensure_linger()
    assert calls == []


def refuse_linger():
    raise ValueError("sudo loginctl enable-linger someone")


async def test_headless_refusal_happens_before_any_installation_write(selected, monkeypatch):
    root, request, calls = selected
    monkeypatch.setattr(operations, "ensure_linger", refuse_linger)
    with pytest.raises(ValueError, match="enable-linger"):
        await operations.request({**request, "startup": True, "headless": True})
    assert not root.exists() and not calls


@pytest.mark.parametrize("choice", [
    {"startup": True}, {"startup": True, "headless": False}, {"startup": True, "headless": True},
    {"startup": False, "headless": True},
], ids=str)
async def test_only_a_headless_background_start_checks_linger(selected, monkeypatch, choice):
    _, request, _ = selected
    checked = []
    monkeypatch.setattr(operations, "ensure_linger", lambda: checked.append(True))
    assert (await operations.request({**request, **choice}))["status"] == "prepared"
    assert len(checked) == int(choice.get("headless", False) and choice["startup"])


def test_missing_user_record_is_a_plain_refusal(monkeypatch):
    calls = loginctl(monkeypatch)
    import pwd
    def missing(uid):
        raise KeyError(uid)
    monkeypatch.setattr(pwd, "getpwuid", missing)
    with pytest.raises(ValueError, match="--foreground or --no-start.*sudo loginctl enable-linger"):
        operations.ensure_linger()
    assert calls == []


@pytest.mark.parametrize("replies, executable", [([NO, (1, ""), NO], "/usr/bin/loginctl"), ([], None)],
                         ids=["no-systemd", "no-loginctl"])
def test_linger_refusal_offers_modes_which_need_no_systemd(monkeypatch, replies, executable):
    loginctl(monkeypatch, *replies, executable=executable)
    with pytest.raises(ValueError) as refused:
        operations.ensure_linger()
    for advice in ("--foreground", "--no-start", "sudo loginctl enable-linger 'remote user'"):
        assert advice in str(refused.value)


def linux_installer(monkeypatch, action):
    setup = runpy.run_path(str(Path(__file__).parents[1] / "packaging/consumer/linux/setup.py"))
    monkeypatch.setitem(setup["perform_setup"].__globals__, "setup_action", action)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    return setup["perform_setup"]


def installer_args(**flags):
    return SimpleNamespace(**{"headless": False, "foreground": False, "no_start": False, "port": None,
                              "continue_setup": False, "adopt_existing": False, **flags})


RELEASE = {"delivery": {}, "revision": "r", "version": "v", "target": "t"}


@pytest.mark.parametrize("service, startup, expected", [
    ("stopped", None, 0), ("running", None, 1), ("stopped", True, 1), ("running", False, 0),
])
async def test_an_existing_installation_checks_linger_only_if_it_will_run(
        selected, monkeypatch, service, startup, expected):
    """A stopped migration or repair stays stopped, so --headless asks nothing."""
    root, request, _ = selected
    witness = request["selection"]
    monkeypatch.setattr(discovery, "discover", lambda path: {
        "schemaVersion": 1, "ok": True, "kind": "consumer", "status": "installed", "selection": witness,
        "root": str(path), "operation": None, "service": {"state": service}})
    checked = []
    def linger():
        checked.append(True)
        raise ValueError("linger was checked")
    monkeypatch.setattr(operations, "ensure_linger", linger)
    class Past(Exception):
        pass
    def resolve(*args, **kwargs):
        raise Past  # The first step after the preflight.
    monkeypatch.setattr(discovery, "resolve", resolve)
    root.mkdir(mode=0o700)
    value = {key: item for key, item in request.items() if key != "startup"}
    value.update({"headless": True} if startup is None else {"headless": True, "startup": startup})
    with pytest.raises(ValueError if expected else Past):
        await operations.request(value)
    assert len(checked) == expected


def test_stopped_migration_installer_request_never_invokes_loginctl(tmp_path, monkeypatch):
    requests = []
    def action(python, base, request):
        requests.append(request)
        if request["action"] == "discover":
            return {"ok": True, "kind": "script", "selection": {}, "service": {"state": "stopped"}}
        return {"ok": False, "status": "failed"}
    perform = linux_installer(monkeypatch, action)
    perform("python", tmp_path, RELEASE, installer_args(headless=True, adopt_existing=True), tmp_path / "root")
    # No start choice is sent, so the owner retains the stopped state (above).
    assert requests[-1]["action"] == "prepare" and "startup" not in requests[-1]


async def test_continued_headless_setup_enforces_linger_before_activation(selected, monkeypatch, tmp_path):
    root, request, _ = selected
    prepared = await operations.request({**request, "startup": True})
    requests = []
    def action(python, base, value):
        requests.append(value)
        if value["action"] == "discover":
            return {"ok": True, "kind": "fresh", "operation": prepared["operation"]}
        return {"ok": True, "status": "prepared", "canActivate": True}
    perform = linux_installer(monkeypatch, action)
    perform("python", tmp_path, RELEASE, installer_args(headless=True, continue_setup=True), root)
    resume = requests[-1]
    assert resume == {"schemaVersion": 1, "action": "activate", "operation": prepared["operation"],
                      "headless": True}
    monkeypatch.setattr(operations, "ensure_linger", refuse_linger)
    monkeypatch.setattr(entry, "_start", lambda *a: pytest.fail("Started without linger"))
    before = (root / operations.RECORD).read_bytes()
    with pytest.raises(ValueError, match="enable-linger"):
        await operations.request(resume)
    assert (root / operations.RECORD).read_bytes() == before


async def test_continued_setup_which_stays_stopped_needs_no_linger(selected, monkeypatch):
    _, request, _ = selected
    prepared = await operations.request(request)
    monkeypatch.setattr(operations, "ensure_linger", refuse_linger)
    result = await operations.request({"schemaVersion": 1, "action": "activate",
                                       "operation": prepared["operation"], "headless": True})
    assert result["status"] == "installed"


async def test_headless_must_be_boolean(selected):
    root, request, _ = selected
    with pytest.raises(ValueError, match="headless"):
        await operations.request({**request, "headless": "yes"})
    assert not root.exists()


@pytest.mark.parametrize("flags, wsl, expected", [
    ({"headless": True}, None, True), ({"headless": False}, None, False),
    ({"headless": True, "foreground": True}, None, False),
    ({"headless": True, "no_start": True}, None, False),
    ({"headless": True}, "Ubuntu", False),
], ids=["headless", "desktop", "foreground", "no-start", "wsl"])
def test_linux_installer_asks_for_linger_only_for_a_headless_service(tmp_path, monkeypatch, flags, wsl, expected):
    setup = runpy.run_path(str(Path(__file__).parents[1] / "packaging/consumer/linux/setup.py"))
    requests = []
    def action(python, base, request):
        requests.append(request)
        if request["action"] == "discover":
            return {"ok": True, "kind": "fresh", "selection": {}}
        return {"ok": False, "status": "failed"}
    monkeypatch.setitem(setup["perform_setup"].__globals__, "setup_action", action)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    if wsl:
        monkeypatch.setenv("WSL_DISTRO_NAME", wsl)
    args = SimpleNamespace(**{"headless": False, "foreground": False, "no_start": False, "port": None,
                              "continue_setup": False, "adopt_existing": False, **flags})
    selected_release = {"delivery": {}, "revision": "r", "version": "v", "target": "t"}
    setup["perform_setup"]("python", tmp_path, selected_release, args, tmp_path / "root")
    assert requests[-1]["action"] == "prepare" and requests[-1].get("headless", False) is expected


@pytest.mark.parametrize("removed", [True, False])
def test_linux_installer_only_claims_preserved_files_when_they_exist(tmp_path, monkeypatch, capsys, removed):
    import platform
    source = Path(__file__).parents[1] / "packaging/consumer/linux/setup.py"
    (tmp_path / "setup.py").write_bytes(source.read_bytes())
    machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(platform.machine().lower(), platform.machine().lower())
    (tmp_path / "delivery.json").write_text(json.dumps({"target": "linux-" + machine,
        "delivery": {"sha256": "a", "manifestSha256": "b"}}))
    (tmp_path / "consumer_bundles.py").write_text("def stage_archive(*a, **k):\n    return {'python': 'python'}\n")
    main = runpy.run_path(str(tmp_path / "setup.py"))["main"]
    outcome = {"ok": True, "status": "rolled-back", "message": "Done.",
               **({"rootRemoved": True} if removed else {})}
    monkeypatch.setitem(main.__globals__, "perform_setup", lambda *a: dict(outcome))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["--restore-previous", "--destination", str(tmp_path / "root")]) == 1
    assert ("preserved" in capsys.readouterr().err) is not removed


# Fresh-install rollback

@pytest.fixture
def user(tmp_path, monkeypatch):
    """An isolated account whose service manager only records what was asked."""
    account = tmp_path / "account"
    account.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(account))
    calls, state = [], {"value": "running"}
    def systemctl(*args, **kwargs):
        calls.append(args)
        if args[0] == "stop" and state["value"] != "failed":
            state["value"] = "stopped"
        if args[0] == "reset-failed":
            state["value"] = "stopped"
    monkeypatch.setattr(services, "_systemctl", systemctl)
    monkeypatch.setattr(discovery, "_manager",
                        lambda path: state["value"] if os.path.lexists(path) else "absent")
    return type("Account", (), {"home": account, "calls": calls, "state": state})


@pytest.fixture
def fresh(selected, user):
    """A new install at the default ~/.local/share/amplifier destination."""
    _, request, _ = selected
    root = consumer_online.default_destination()
    assert root == user.home / ".local/share/amplifier"
    root.parent.mkdir(parents=True)
    return root, {**request, "destination": str(root)}


def tree(root):
    # Reading a WAL database creates its sidecars; they are not saved work.
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")
                  if path.name != ".reset.lock" and not path.name.endswith(("-wal", "-shm")))


def register(root):
    """Write the real generated unit, as activation would."""
    services._install_systemd(root / "app", root / "workspace", replace=False, start=False)
    return services.unit_path()


def observation(ready, service):
    async def observe(_):
        return {"ok": ready, "service": {"requested": True, "registered": True, "ready": ready,
                                         "health": {"ok": ready, "service": service}}}
    return observe


async def failed_start(request, monkeypatch):
    async def start(_):
        raise TimeoutError("manager result was lost")
    monkeypatch.setattr(entry, "_start", start)
    monkeypatch.setattr(entry, "_observe", observation(False, "failed"))
    prepared = await operations.request({**request, "startup": True})
    assert (await operations.activate(prepared["operation"]))["status"] == "unknown"
    return prepared["operation"]


async def run_host(root, monkeypatch):
    """Start and stop a real host on the new installation, with a fake runtime."""
    monkeypatch.setenv("AMPLIFIER_HOME", str(root / "shared"))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(root / "ownership"))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(root / "app"))
    app = await create_app(root / "app", workspace=root / "workspace", runtime=Runtime(), voice=False,
                           background_updates=False, preload_providers=False)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await runner.cleanup()
    assert (root / "app/app.sqlite3").is_file()


@linux_only
async def test_a_host_which_started_but_was_never_used_can_be_removed(fresh, user, monkeypatch):
    """Fake runtime: a real host which also provisions tools is kept, by design."""
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    await run_host(root, monkeypatch)
    result = operations.rollback(operation)
    assert result["rootRemoved"] and result["serviceRemoved"] and not root.exists()


@linux_only
async def test_unfinished_fresh_install_removes_its_unit_and_root(fresh, user, monkeypatch, tmp_path):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    user.calls.clear()
    # Runtime files are commonly hardlinked from a package cache or symlinked.
    cached = tmp_path / "package-cache"
    cached.write_text("shared bytes")
    os.link(cached, root / "bootstrap/hardlinked")
    (root / "bootstrap/linked").symlink_to(cached)
    result = await operations.request({"schemaVersion": 1, "action": "rollback", "operation": operation})
    assert result["ok"] and result["status"] == "rolled-back" and not result["canActivate"]
    assert result["serviceRemoved"] and result["rootRemoved"]
    assert not root.exists() and not unit.exists() and cached.read_text() == "shared bytes"
    assert ("stop", services.UNIT_NAME) in user.calls
    assert ("disable", services.UNIT_NAME) in user.calls
    # The same destination is a fresh installation again.
    assert (await operations.request(request))["status"] == "prepared"


@linux_only
async def test_failed_preparation_is_torn_down_without_a_service(fresh, user, monkeypatch):
    root, request = fresh
    async def broken(archive, destination, **kwargs):
        partial = Path(destination) / "bootstrap"
        partial.mkdir(mode=0o700)
        (partial / "half-downloaded").write_text("x")
        raise ValueError("download stopped")
    monkeypatch.setattr(installation, "prepare", broken)
    result = await operations.request(request)
    assert result["status"] == "failed"
    removed = operations.rollback(result["operation"])
    assert removed["rootRemoved"] and not removed["serviceRemoved"] and not root.exists()
    assert user.calls == []


@linux_only
async def test_another_installations_unit_and_unknown_files_are_kept(fresh, user):
    root, request = fresh
    prepared = await operations.request(request)
    unit = services.unit_path()
    unit.parent.mkdir(parents=True)
    other = f"{services.MARKER}\n[Service]\nExecStart=/opt/other/amplifier --data-dir /opt/other/app serve\n"
    unit.write_text(other)
    (root / "notes.txt").write_text("mine")
    result = operations.rollback(prepared["operation"])
    assert not result["rootRemoved"] and not result["serviceRemoved"] and "kept" in result["message"]
    assert tree(root) == ["notes.txt"] and unit.read_text() == other and user.calls == []


@linux_only
@pytest.mark.parametrize("change", ["customized-unit", "mounted-folder"])
async def test_uncertain_ownership_keeps_everything(fresh, user, monkeypatch, change):
    root, request = fresh
    prepared = await operations.request(request)
    if change == "customized-unit":
        unit = register(root)
        unit.write_text(unit.read_text().replace(" serve\n", " serve --port 9999\n"))
    else:
        from amplifier_web import consumer_uninstall
        real = consumer_uninstall._mount
        monkeypatch.setattr(consumer_uninstall, "_mount", lambda fd: "other" if
                            os.readlink(f"/proc/self/fd/{fd}").endswith("/workspace") else real(fd))
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="kept"):
        operations.rollback(prepared["operation"])
    assert tree(root) == before and user.calls == []


@linux_only
@pytest.mark.parametrize("work", ["session", "history", "workspace", "chat-file", "keys", "settings"])
async def test_saved_work_is_never_deleted(fresh, user, monkeypatch, work):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    user.calls.clear()
    if work == "session":
        await run_host(root, monkeypatch)  # The real database, plus one chat record.
        with closing(sqlite3.connect(root / "app/app.sqlite3")) as db, db:
            db.execute("INSERT INTO state_records (kind, id, value) VALUES ('session', 'one', '{}')")
    else:
        path = root / {"history": "shared/projects/p/sessions/s/transcript.jsonl",
                       "workspace": "workspace/report.md",
                       "chat-file": "app/chats/one/files/a.txt",
                       "keys": "shared/keys.env", "settings": "shared/settings.yaml"}[work]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep me")
    before = tree(root)
    refusal = "native session state" if work == "history" else "saved work or settings"
    with pytest.raises(ValueError, match=refusal):
        operations.rollback(operation)
    assert tree(root) == before and unit.exists() and user.calls == []


@linux_only
@pytest.mark.parametrize("journal", [
    {"kind": "script"}, {"kind": "consumer"}, {"kind": "consumer", "operationType": "remove"},
    {"operationType": "remove"}, {"phase": "ready"}, {"phase": "installed"}, {"phase": "starting"},
    {"installCompleted": True},
], ids=str)
async def test_only_an_unfinished_fresh_journal_can_delete(fresh, user, journal):
    root, request = fresh
    prepared = await operations.request(request)
    unit = register(root)
    user.calls.clear()
    saved = installation._read(root / operations.RECORD)
    installation._write(root / operations.RECORD, {**saved, **journal})
    before = tree(root)
    with pytest.raises((ValueError, OSError, KeyError)):
        operations.rollback(prepared["operation"])
    assert tree(root) == before and unit.exists() and user.calls == []


@linux_only
async def test_a_start_after_completed_setup_keeps_rollback_refused(fresh, user, monkeypatch):
    root, request = fresh
    prepared = await operations.request(request)
    assert (await operations.activate(prepared["operation"]))["status"] == "installed"
    async def start(_):
        raise TimeoutError("manager result was lost")
    monkeypatch.setattr(entry, "_start", start)
    assert (await operations.start(prepared["operation"]))["status"] == "unknown"
    before = tree(root)
    with pytest.raises(ValueError, match="unfinished new installation"):
        operations.rollback(prepared["operation"])
    assert tree(root) == before


def place(root, work):
    """One piece of saved work, where a used installation keeps it."""
    if work == "server-settings":
        path = root / "app/config/server.yaml"
        path.write_text(path.read_text().replace("linked_instances: false", "linked_instances: true"))
        return
    if work == "link-offer":
        path = root / "app/config/linked-instances/v1.json"
        ledger = json.loads(path.read_text())
        ledger["commands"]["cli-one"] = {"offer": {}}
        path.write_text(json.dumps(ledger))
        return
    path = root / work
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("keep me")


@linux_only
@pytest.mark.parametrize("work", [
    "app/workspaces/proj/file.txt", "app/backups/snap", "app/reset-backups/one/app.sqlite3",
    "app/artifacts/result.html", "app/attachments/one/photo.png", "app/unrecognized",
    "app/config/password.json", "app/config/services/instance-branding-a.json", "server-settings",
    "link-offer", "shared/routing/mine.yaml", "shared/bundles/mine/bundle.md", "shared/registry.json",
    "ownership/owner.json", "bin/my-script",
    "shared/projects/p/sessions/native/context-intelligence/events.jsonl",
])
async def test_any_unrecognized_file_keeps_the_whole_installation(fresh, user, monkeypatch, work):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    await run_host(root, monkeypatch)
    place(root, work)
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="saved work or settings"):
        operations.rollback(operation)
    assert tree(root) == before and unit.exists() and user.calls == []


@linux_only
async def test_a_link_among_the_data_folders_keeps_everything(fresh, user, monkeypatch, tmp_path):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    (tmp_path / "elsewhere").mkdir()
    (root / "workspace/project").symlink_to(tmp_path / "elsewhere")
    before = tree(root)
    with pytest.raises(ValueError, match="saved work or settings"):
        operations.rollback(operation)
    assert tree(root) == before


@linux_only
@pytest.mark.parametrize("statement", [
    "INSERT INTO commands VALUES ('one', 'f', '{}')",
    "INSERT INTO client_views VALUES ('one', '{}')",
    "INSERT INTO state_records (kind, id, value) VALUES ('runtime', 'one', '{}')",
    """INSERT INTO state_records (kind, id, value) VALUES ('global', 'unheardOf', '{"present": true, "value": 1}')""",
    ("global", "workspaces", lambda value: value + [{"id": "two", "name": "mine", "path": "/srv/mine"}]),
    ("global", "settings", lambda value: {**value, "updates": {**value["updates"], "autoInstall": False}}),
    ("global", "settings", lambda value: {**value, "bundle": "mine"}),
    ("global", "view", lambda value: {**value, "draft": "an unsent message"}),
    ("global", "conversationOrganization", lambda value: {**value, "collections": [{"name": "mine"}]}),
    ("global", "notificationSettings", lambda value: {**value, "topicConfigured": True}),
], ids=["command", "client-view", "record-kind", "unknown-global", "workspace-registration",
        "update-setting", "bundle-setting", "draft", "collection", "notifications"])
async def test_saved_database_rows_are_never_deleted(fresh, user, monkeypatch, statement):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    await run_host(root, monkeypatch)
    with closing(sqlite3.connect(root / "app/app.sqlite3")) as db, db:
        if isinstance(statement, str):
            db.execute(statement)
        else:
            kind, name, change = statement
            record = json.loads(db.execute("SELECT value FROM state_records WHERE kind=? AND id=?",
                                           (kind, name)).fetchone()[0])
            record["value"] = change(record["value"])
            db.execute("UPDATE state_records SET value=? WHERE kind=? AND id=?",
                       (json.dumps(record), kind, name))
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="saved work or settings"):
        operations.rollback(operation)
    assert tree(root) == before and unit.exists() and user.calls == []


@linux_only
async def test_a_failed_unit_is_reset_before_its_exact_registration_is_removed(fresh, user, monkeypatch):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    user.state["value"] = "failed"
    user.calls.clear()
    digests = []
    uninstall = services.uninstall
    def exact(home, *, expected_registration_sha256=None):
        digests.append(expected_registration_sha256)
        uninstall(home, expected_registration_sha256=expected_registration_sha256)
    monkeypatch.setattr(services, "uninstall", exact)
    expected = hashlib.sha256(unit.read_bytes()).hexdigest()
    assert operations.rollback(operation)["rootRemoved"] and not unit.exists()
    assert digests == [expected] and ("reset-failed", services.UNIT_NAME) in user.calls


@linux_only
@pytest.mark.parametrize("swap", ["folder", "root", "link", "new-work"])
async def test_a_path_changed_after_validation_is_not_deleted(fresh, user, monkeypatch, tmp_path, swap):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    elsewhere = tmp_path / "moved"
    def interfere(*args, **kwargs):
        """Runs after the service stopped and the locks were taken."""
        if swap == "root":
            root.rename(elsewhere)
            shutil.copytree(elsewhere, root, symlinks=True)
        elif swap == "new-work":
            (root / "workspace/late.txt").write_text("keep me")
        else:
            (root / "workspace").rename(elsewhere)
            if swap == "folder":
                (root / "workspace").mkdir(mode=0o700)
            else:
                (root / "workspace").symlink_to(elsewhere)
    monkeypatch.setattr(reset, "assert_no_processes", interfere)
    with pytest.raises(ValueError, match="kept|redirected"):
        operations.rollback(operation)
    assert (root / "app/app.sqlite3").exists() or (root / "app/config/server.yaml").exists()
    assert (root / operations.RECORD).exists() and services.unit_path().exists()


@linux_only
async def test_deletion_follows_the_validated_folder_not_its_name(fresh, user, monkeypatch, tmp_path):
    """A swap after the last check cannot redirect removal."""
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    outside = tmp_path / "outside"
    def uninstall(home, **kwargs):
        (root / "workspace").rename(outside)
        (root / "workspace").mkdir(mode=0o700)
        (root / "workspace/precious").write_text("keep me")
    monkeypatch.setattr(services, "uninstall", uninstall)
    with pytest.raises(ValueError, match="replacement was kept"):
        operations.rollback(operation)
    assert (root / "workspace/precious").read_text() == "keep me" and outside.is_dir()
    # A mismatch in the last folder is found before the first one is touched.
    assert (root / "bootstrap/bundle.json").is_file() and (root / "app/config/server.yaml").is_file()


@linux_only
@pytest.mark.parametrize("change, survivor", [
    ("new-file", "workspace/precious"), ("new-nested-file", "app/config/precious"),
    ("new-folder", "shared/precious/note"), ("new-link", "workspace/link"),
    ("new-program-file", "bootstrap/python/precious"), ("changed-file", "app/config/server.yaml"),
    ("changed-program-file", "bootstrap/bundle.json"),
])
async def test_only_validated_entries_are_deleted(fresh, user, monkeypatch, tmp_path, change, survivor):
    """Entries appearing or changing inside a pinned folder after validation are kept."""
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    await run_host(root, monkeypatch)
    def uninstall(home, **kwargs):
        target = root / survivor
        if change == "new-folder":
            target.parent.mkdir()
        if change == "new-link":
            target.symlink_to(tmp_path)
        else:
            target.write_text("keep me")
    monkeypatch.setattr(services, "uninstall", uninstall)
    with pytest.raises(ValueError, match="kept"):
        operations.rollback(operation)
    assert os.path.lexists(root / survivor) and (root / operations.RECORD).is_file()
    if change != "new-link":
        assert (root / survivor).read_text() == "keep me"


@linux_only
async def test_a_file_arriving_during_removal_keeps_its_folder(fresh, user, monkeypatch):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    real = os.unlink
    def unlink(name, *, dir_fd=None):
        real(name, dir_fd=dir_fd)
        if name == "identity.json":  # Inside app/portability, while it is being emptied.
            (root / "app/portability/precious").write_text("keep me")
    await run_host(root, monkeypatch)
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(ValueError, match="new files were kept"):
        operations.rollback(operation)
    assert (root / "app/portability/precious").read_text() == "keep me"


# Caches and database sidecars

def change_database(path, statement, *values):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement, values)


def edit_project(root, **changes):
    path = root / "app/native-catalog.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        value = json.loads(db.execute("SELECT value FROM native_projects").fetchone()[0])
        value["workspace"].update(changes)
        db.execute("UPDATE native_projects SET value=?", (json.dumps(value),))


def edit_captured_start(root, **changes):
    """Change the start marker's payload and keep its index entry consistent."""
    path = root / "app/diagnostics/events.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        reference = json.loads(db.execute("SELECT data FROM records").fetchone()[0])
        capture = Path(reference["$event"])
        record = json.loads(capture.read_bytes()[reference["offset"]:][:reference["bytes"]])
        record["data"].update(changes)
        raw = (json.dumps(record) + "\n").encode()
        capture.write_bytes(raw)
        reference.update(offset=0, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        db.execute("UPDATE records SET data=?", (json.dumps(reference),))


DIAGNOSTICS, CATALOG = "app/diagnostics/events.sqlite3", "app/native-catalog.sqlite3"
USED_CACHES = {
    "start-for-a-chat": lambda root: change_database(root / DIAGNOSTICS,
        "UPDATE records SET session='my-chat'"),
    "start-with-malformed-uuid": lambda root: change_database(root / DIAGNOSTICS,
        "UPDATE records SET session='unified-" + "-" * 36 + "'"),
    "start-elsewhere": lambda root: change_database(root / DIAGNOSTICS,
        "UPDATE records SET workspace='/srv/mine'"),
    "start-with-inline-payload": lambda root: change_database(root / DIAGNOSTICS,
        "UPDATE records SET data=?", json.dumps({"prompt": "keep me"})),
    "start-with-captured-payload": lambda root: edit_captured_start(root, prompt="keep me"),
    "start-with-extra-column": lambda root: change_database(root / DIAGNOSTICS,
        "ALTER TABLE records ADD COLUMN note TEXT DEFAULT 'mine'"),
    "project-metadata": lambda root: edit_project(root, pinned=True),
    "project-renamed": lambda root: edit_project(root, name="mine"),
    "project-extra-column": lambda root: change_database(root / CATALOG,
        "ALTER TABLE native_projects ADD COLUMN note TEXT DEFAULT 'mine'"),
    "action-record": lambda root: change_database(root / DIAGNOSTICS,
        "INSERT INTO records(id,stream,event) VALUES('one','app','app:action')"),
    "chat-record": lambda root: change_database(root / DIAGNOSTICS,
        "INSERT INTO records(id,stream,event) VALUES('one','conversation','prompt:submit')"),
    "delivery": lambda root: change_database(root / DIAGNOSTICS,
        "INSERT INTO deliveries(record_id,destination) VALUES('one','mine')"),
    "unknown-table": lambda root: (change_database(root / DIAGNOSTICS, "CREATE TABLE mine(value)"),
                                   change_database(root / DIAGNOSTICS, "INSERT INTO mine VALUES(1)")),
    "chat-row": lambda root: change_database(root / CATALOG,
        "INSERT INTO native_rows(namespace,project,identity,value) VALUES('n','p','i','{}')"),
    "other-project": lambda root: edit_project(root, path="/srv/mine"),
    "project-with-chats": lambda root: edit_project(root, sessionCount=1),
    "named-chat-file": lambda root: change_database(root / CATALOG,
        "UPDATE native_files SET value=?", json.dumps([[1, 2, 3], {"name": "mine"}, False])),
    "foreign-chat-file": lambda root: change_database(root / CATALOG,
        "UPDATE native_file_sources SET path=? WHERE path LIKE '%context-intelligence%'",
        str(root / "shared/projects/p/sessions/native/metadata.json")),
}


@linux_only
@pytest.mark.parametrize("use", USED_CACHES)
async def test_used_caches_are_never_deleted(fresh, user, monkeypatch, use):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    await run_host(root, monkeypatch)
    USED_CACHES[use](root)
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="saved work or settings"):
        operations.rollback(operation)
    assert tree(root) == before and unit.exists() and user.calls == []


@linux_only
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("database", [DIAGNOSTICS, CATALOG, "app/recall.sqlite3"])
async def test_an_orphan_sidecar_keeps_the_installation(fresh, user, monkeypatch, database, suffix):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    await run_host(root, monkeypatch)
    for path in (root / database).parent.glob(Path(database).name + "*"):
        path.unlink()
    (root / (database + suffix)).write_text("keep me")
    user.calls.clear()
    with pytest.raises(ValueError, match=f"saved work or settings.*{database}{suffix}"):
        operations.rollback(operation)
    assert (root / (database + suffix)).read_text() == "keep me" and unit.exists() and user.calls == []


# A rollback which already started stays retryable

def assert_rolling_back(root, observed):
    assert observed["status"] == "unknown" and "started but not finished" in observed["message"]
    assert not observed["canActivate"] and not observed["canStart"]
    saved = installation._read(root / operations.RECORD)
    assert saved["rollbackStarted"] is True and "installCompleted" not in saved


def fail_after_stop(monkeypatch):
    real = reset.assert_no_processes
    def busy(*args):
        raise RuntimeError("Amplifier is still closing")
    monkeypatch.setattr(reset, "assert_no_processes", busy)
    return lambda: monkeypatch.setattr(reset, "assert_no_processes", real)


@linux_only
async def test_a_failure_after_the_service_stop_can_be_retried(fresh, user, monkeypatch):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    recover = fail_after_stop(monkeypatch)
    with pytest.raises(RuntimeError, match="still closing"):
        operations.rollback(operation)
    assert user.state["value"] == "stopped"
    # The service that rollback stopped must not now read as a finished installation.
    monkeypatch.setattr(entry, "_observe", observation(False, "stopped"))
    assert_rolling_back(root, await operations.observe(operation))
    assert_rolling_back(root, await operations.discover(root))
    recover()
    result = operations.rollback(operation)
    assert result["rootRemoved"] and result["serviceRemoved"] and not root.exists()


@linux_only
async def test_a_started_rollback_is_never_activated_and_still_protects_data(fresh, user, monkeypatch):
    root, request = fresh
    prepared = await operations.request({**request, "startup": True})
    register(root)
    recover = fail_after_stop(monkeypatch)
    with pytest.raises(RuntimeError):
        operations.rollback(prepared["operation"])
    recover()
    monkeypatch.setattr(entry, "_start", lambda *a: pytest.fail("Activated a removal"))
    assert_rolling_back(root, await operations.activate(prepared["operation"]))
    assert_rolling_back(root, await operations.request(request | {"startup": True}))
    (root / "workspace").mkdir(exist_ok=True)
    (root / "workspace/late.txt").write_text("keep me")
    with pytest.raises(ValueError, match="saved work or settings"):
        operations.rollback(prepared["operation"])
    assert (root / "workspace/late.txt").read_text() == "keep me"


@linux_only
@pytest.mark.parametrize("refusal", ["user-data", "customized-unit"])
async def test_a_refused_rollback_records_nothing(fresh, user, monkeypatch, refusal):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    unit = register(root)
    if refusal == "user-data":
        (root / "workspace").mkdir(exist_ok=True)
        (root / "workspace/mine").write_text("keep me")
    else:
        unit.write_text(unit.read_text().replace(" serve\n", " serve --port 9999\n"))
    before = (root / operations.RECORD).read_bytes()
    with pytest.raises(ValueError, match="kept"):
        operations.rollback(operation)
    assert (root / operations.RECORD).read_bytes() == before


class Interrupted(BaseException):
    """The process ended: nothing may tidy up after it."""


@linux_only
@pytest.mark.parametrize("last", [
    "fixture.txt", "app.sqlite3-wal", "app.sqlite3", "consumer-network.json", "server.yaml",
    "events.jsonl", installation.RECORD,
])
async def test_an_interrupted_removal_is_finished_by_a_retry(fresh, user, monkeypatch, last):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    await run_host(root, monkeypatch)
    real = os.unlink
    def unlink(name, *, dir_fd=None):
        real(name, dir_fd=dir_fd)
        if name == last and dir_fd is not None:
            raise Interrupted
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(Interrupted):
        operations.rollback(operation)
    monkeypatch.setattr(os, "unlink", real)
    monkeypatch.setattr(entry, "_observe", observation(False, "stopped"))
    assert_rolling_back(root, await operations.observe(operation))
    assert operations.rollback(operation)["rootRemoved"] and not root.exists()


# Completion ends rollback authority

async def unknown_start(fresh, monkeypatch):
    root, request = fresh
    operation = await failed_start(request, monkeypatch)
    register(root)
    return root, operation


@linux_only
@pytest.mark.parametrize("ready, service", [(True, "running"), (False, "stopped")], ids=["ready", "installed"])
@pytest.mark.parametrize("through", ["observe", "discover"])
async def test_an_observed_installation_refuses_destructive_rollback(
        fresh, user, monkeypatch, ready, service, through):
    root, operation = await unknown_start(fresh, monkeypatch)
    monkeypatch.setattr(entry, "_observe", observation(ready, service))
    observed = await (operations.observe(operation) if through == "observe" else operations.discover(root))
    assert observed["status"] == ("ready" if ready else "installed") and not observed["canStart"]
    assert installation._read(root / operations.RECORD)["installCompleted"] is True
    monkeypatch.setattr(entry, "_observe", observation(False, "failed"))  # Later trouble changes nothing.
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="unfinished new installation"):
        operations.rollback(operation)
    assert tree(root) == before and user.calls == []


@linux_only
@pytest.mark.parametrize("phase", ["unknown", "activating"])
@pytest.mark.parametrize("evidence", ["ready", "healthy-unregistered", "unobservable"])
async def test_rollback_itself_looks_for_a_finished_installation(fresh, user, monkeypatch, phase, evidence):
    root, operation = await unknown_start(fresh, monkeypatch)
    saved = installation._read(root / operations.RECORD)
    installation._write(root / operations.RECORD, {**saved, "phase": phase})
    async def observe(_):
        if evidence == "unobservable":
            raise ValueError("no answer")
        return {"ok": evidence == "ready", "service": {"health": {"ok": True, "service": "running"}}}
    monkeypatch.setattr(entry, "_observe", observe)
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="kept"):
        operations.rollback(operation)
    assert tree(root) == before and user.calls == []
    completed = installation._read(root / operations.RECORD).get("installCompleted", False)
    assert completed is (evidence != "unobservable")


@linux_only
@pytest.mark.parametrize("phase", ["unknown", "activating"])
@pytest.mark.parametrize("record, state", [
    ("missing", "failed"), ("incomplete", "failed"), ("complete", "starting"),
    ("complete", "not configured"), ("complete", "unavailable"), ("complete", None),
])
async def test_an_inconclusive_observation_never_deletes(fresh, user, monkeypatch, phase, record, state):
    root, operation = await unknown_start(fresh, monkeypatch)
    saved = installation._read(root / operations.RECORD)
    installation._write(root / operations.RECORD, {**saved, "phase": phase})
    path = root / installation.RECORD
    if record == "missing":
        path.unlink()
    elif record == "incomplete":
        installation._write(path, {**installation._read(path), "phase": "preparing"})
    monkeypatch.setattr(entry, "_observe", observation(False, state))
    user.calls.clear()
    before = tree(root)
    with pytest.raises(ValueError, match="Could not confirm whether"):
        operations.rollback(operation)
    assert tree(root) == before and user.calls == []
    assert "rollbackStarted" not in installation._read(root / operations.RECORD)


@linux_only
async def test_success_is_not_reported_until_it_is_saved(fresh, user, monkeypatch):
    root, operation = await unknown_start(fresh, monkeypatch)
    monkeypatch.setattr(entry, "_observe", observation(True, "running"))
    monkeypatch.setattr(operations, "_COMPLETION_WAIT_SECONDS", .3)
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0):
        observed = await operations.observe(operation)
    assert observed["status"] == "unknown" and "could not save" in observed["message"]
    assert "installCompleted" not in installation._read(root / operations.RECORD)
    assert (await operations.observe(operation))["status"] == "ready"
    assert installation._read(root / operations.RECORD)["installCompleted"] is True


def fail_folder_flush(monkeypatch):
    """Every folder flush fails until the returned recovery is called."""
    real, attempts = os.fsync, []
    def fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            attempts.append(descriptor)
            raise OSError("flush failed")
        real(descriptor)
    monkeypatch.setattr(os, "fsync", fsync)
    return attempts, lambda: monkeypatch.setattr(os, "fsync", real)


@linux_only
async def test_an_unflushed_completion_is_flushed_again_before_success(fresh, user, monkeypatch):
    root, operation = await unknown_start(fresh, monkeypatch)
    monkeypatch.setattr(entry, "_observe", observation(True, "running"))
    attempts, recover = fail_folder_flush(monkeypatch)
    for count in (1, 2):  # The first observation renames; the second only finds it.
        observed = await operations.observe(operation)
        assert observed["status"] == "unknown" and "could not save" in observed["message"]
        assert len(attempts) == count
        assert installation._read(root / operations.RECORD)["installCompleted"] is True
    recover()
    flushed, real = [], operations._fsync_directory
    monkeypatch.setattr(operations, "_fsync_directory", lambda path: (flushed.append(path), real(path)))
    assert (await operations.observe(operation))["status"] == "ready" and flushed == [root]


@linux_only
async def test_an_unflushed_activation_is_not_reported_as_success(fresh, user, monkeypatch):
    root, request = fresh
    async def start(_):
        return {"requested": True, "registered": True, "ready": True}
    monkeypatch.setattr(entry, "_start", start)
    prepared = await operations.request({**request, "startup": True})
    _, recover = fail_folder_flush(monkeypatch)
    assert (await operations.activate(prepared["operation"]))["status"] == "unknown"
    recover()
    monkeypatch.setattr(entry, "_observe", observation(True, "running"))
    assert (await operations.observe(prepared["operation"]))["status"] == "ready"


@linux_only
async def test_an_unflushed_start_starts_nothing_and_can_be_retried(fresh, user, monkeypatch):
    root, request = fresh
    prepared = await operations.request({**request, "startup": False})
    assert (await operations.activate(prepared["operation"]))["status"] == "installed"
    started = []
    async def start(_):
        started.append(True)
        return {"requested": True, "registered": True, "ready": True}
    monkeypatch.setattr(entry, "_start", start)
    _, recover = fail_folder_flush(monkeypatch)
    with pytest.raises(OSError, match="flush failed"):
        await operations.start(prepared["operation"])
    assert not started and installation._read(root / operations.RECORD)["phase"] == "installed"
    recover()
    assert (await operations.start(prepared["operation"]))["status"] == "ready" and started == [True]


@linux_only
async def test_a_briefly_held_lock_is_waited_for(fresh, user, monkeypatch):
    root, operation = await unknown_start(fresh, monkeypatch)
    monkeypatch.setattr(entry, "_observe", observation(True, "running"))
    lock = FileLock(root / ".consumer-setup-operation.lock", timeout=0)
    lock.acquire()
    asyncio.get_running_loop().call_later(.3, lock.release)
    assert (await operations.observe(operation))["status"] == "ready"
    assert installation._read(root / operations.RECORD)["installCompleted"] is True


@linux_only
@pytest.mark.parametrize("change, status", [
    ({"message": "a newer note"}, "ready"), ({"id": "f" * 32}, "unknown"),
    ({"rollbackStarted": True}, "unknown"),
], ids=["same-operation", "another-operation", "rollback"])
async def test_completion_is_saved_over_a_changed_journal(fresh, user, monkeypatch, change, status):
    root, operation = await unknown_start(fresh, monkeypatch)
    async def observe(launcher):
        saved = installation._read(root / operations.RECORD)
        installation._write(root / operations.RECORD, {**saved, **change})
        return await observation(True, "running")(launcher)
    monkeypatch.setattr(entry, "_observe", observe)
    assert (await operations.observe(operation))["status"] == status
    saved = installation._read(root / operations.RECORD)
    assert saved.get("installCompleted", False) is (status == "ready")
    assert all(saved[key] == value for key, value in change.items())


@linux_only
async def test_confirmed_activation_is_saved_as_complete(fresh, user, monkeypatch):
    root, request = fresh
    async def start(_):
        return {"requested": True, "registered": True, "ready": True}
    monkeypatch.setattr(entry, "_start", start)
    prepared = await operations.request({**request, "startup": True})
    assert (await operations.activate(prepared["operation"]))["status"] == "ready"
    assert installation._read(root / operations.RECORD)["installCompleted"] is True


# Remote public origins

REMOTE = ["https://box.tailnet.ts.net:8941", "https://192.168.1.20:8941"]


def set_origins(home, change):
    import yaml
    path = deployment.config_path(home)
    config = yaml.safe_load(path.read_text())
    config["public_origins"] = change(config["public_origins"])
    path.write_text(yaml.safe_dump(config, sort_keys=False))


def test_exact_local_origins_still_pass(home):
    assert check_material(home)[0]["trust"] == "not_requested"


def test_additional_remote_origins_keep_local_trust(home):
    ca = (home / "config/tls/ca.crt").read_bytes()
    set_origins(home, lambda local: local + REMOTE)
    assert check_material(home)[0]["origin"].startswith("https://localhost:")
    assert (home / "config/tls/ca.crt").read_bytes() == ca


def test_a_remote_origin_never_gains_local_browser_trust(home):
    set_origins(home, lambda local: local + REMOTE)
    with pytest.raises(ValueError, match="own local address"):
        check_material(home, {**material_request(home), "origin": REMOTE[0]})


@pytest.mark.parametrize("drop", [0, 1])
def test_a_missing_local_origin_fails(home, drop):
    request = material_request(home)
    set_origins(home, lambda local: [value for index, value in enumerate(local) if index != drop] + REMOTE)
    with pytest.raises(ValueError, match="consumer HTTPS settings"):
        check_material(home, request)


@pytest.mark.parametrize("entry_value", [
    "box.tailnet.ts.net", "https://box.example/path", "https://user@box.example",
    "https://box.example:0", "http://box.example", "", 7,
])
def test_every_additional_entry_must_be_a_valid_https_origin(home, entry_value):
    request = material_request(home)
    set_origins(home, lambda local: local + [entry_value])
    with pytest.raises(ValueError):
        check_material(home, request)


# linked-instances offer CLI

def run_cli(monkeypatch, data_dir, *args):
    monkeypatch.setattr(sys, "argv", ["amplifier", "--data-dir", str(data_dir), "linked-instances", "offer", *args])
    try:
        cli.main()
    except SystemExit as error:
        return error.code
    return 0


def linked_host(root, origin, *, enabled=True, port=8941):
    root.mkdir(exist_ok=True)
    return tls.setup_local_ca(root, {"bind": ["127.0.0.1"], "port": port, "public_origins": [origin],
                                     "linked_instances": enabled})


def files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and path.suffix != ".lock"}


async def test_cli_offer_is_accepted_once_by_a_real_running_host(tmp_path, monkeypatch, capsys):
    issuer, first, second = [tmp_path / name for name in ("issuer", "first", "second")]
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    origin = f"https://127.0.0.1:{port}"
    config = linked_host(issuer, origin, port=port)
    app = await create_app(issuer, workspace=issuer, runtime=Runtime(), voice=False,
                           background_updates=False, preload_providers=False,
                           background_work=False, server_config=config)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.SockSite(runner, sock, ssl_context=tls.ssl_context(issuer, config)).start()
        saved_settings = deployment.config_path(issuer).read_bytes()
        capsys.readouterr()
        assert await asyncio.to_thread(run_cli, monkeypatch, issuer, "--origin", origin, "--json") == 0
        output = capsys.readouterr().out
        result = json.loads(output)
        assert set(result) == {"ok", "code", "origin", "expiresAt"} and result["ok"] is True
        assert result["code"].startswith("amp-link-v1.") and result["origin"] == origin
        assert _parse_offer(result["code"])["origin"] == origin
        for secret in (issuer / "config/auth/control-token", issuer / "config/tls/leaf.key"):
            if secret.is_file():
                assert secret.read_text().strip() not in output
        assert deployment.config_path(issuer).read_bytes() == saved_settings

        joiners = [LinkedInstances(root, linked_host(root, "https://127.0.0.1:1")) for root in (first, second)]
        joined = await joiners[0].join({"commandId": "join-1", "code": result["code"]})
        assert joined["direction"] == "outgoing" and joined["origin"] == origin
        with pytest.raises(AppError) as used:
            await joiners[1].join({"commandId": "join-2", "code": result["code"]})
        assert used.value.code == "link_offer_used"
    finally:
        await runner.cleanup()
        sock.close()


@pytest.mark.parametrize("override", [
    ["--public-origin", "https://spoof.example"],
    ["--public-origin", "https://spoof.example", "--port", "9999"],
], ids=["origin", "origin-and-port"])
def test_serving_overrides_cannot_widen_the_offered_origins(tmp_path, monkeypatch, capsys, override):
    root = tmp_path / "host"
    linked_host(root, "https://box.tailnet.ts.net:8941")
    before = files(root)
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["amplifier", "--data-dir", str(root), *override, "linked-instances",
                                      "offer", "--origin", "https://spoof.example", "--json"])
    with pytest.raises(SystemExit) as refused:
        cli.main()
    result = json.loads(capsys.readouterr().out)
    assert refused.value.code == 1 and result["code"] == "link_unsupported" and "amp-link" not in str(result)
    assert files(root) == before


def test_cli_offer_prints_only_the_code_without_json(tmp_path, monkeypatch, capsys):
    origin = "https://box.tailnet.ts.net:8941"
    linked_host(tmp_path / "host", origin)
    capsys.readouterr()
    assert run_cli(monkeypatch, tmp_path / "host", "--origin", origin) == 0
    first = capsys.readouterr().out.strip()
    assert run_cli(monkeypatch, tmp_path / "host", "--origin", origin) == 0
    second = capsys.readouterr().out.strip()
    assert _parse_offer(first)["secret"] != _parse_offer(second)["secret"]


@pytest.mark.parametrize("origin, code", [
    ("http://box.tailnet.ts.net:8941", "link_invalid"),
    ("https://box.tailnet.ts.net:8941/", "link_invalid"),
    ("https://box.tailnet.ts.net:8941/path", "link_invalid"),
    ("https://user@box.tailnet.ts.net", "link_invalid"),
    ("box.tailnet.ts.net", "link_invalid"),
    ("https://other.tailnet.ts.net:8941", "link_unsupported"),
])
def test_cli_offer_rejects_bad_origins_without_writing(tmp_path, monkeypatch, capsys, origin, code):
    root = tmp_path / "host"
    linked_host(root, "https://box.tailnet.ts.net:8941")
    before = files(root)
    capsys.readouterr()
    assert run_cli(monkeypatch, root, "--origin", origin, "--json") == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and result["code"] == code and "amp-link" not in result["message"]
    assert files(root) == before


@pytest.mark.parametrize("state", ["disabled", "unconfigured"])
def test_cli_offer_never_enables_or_creates_a_host(tmp_path, monkeypatch, capsys, state):
    root, origin = tmp_path / "host", "https://box.tailnet.ts.net:8941"
    if state == "disabled":
        linked_host(root, origin, enabled=False)
    else:
        root.mkdir()
    before = files(root)
    capsys.readouterr()
    assert run_cli(monkeypatch, root, "--origin", origin, "--json") == 1
    assert json.loads(capsys.readouterr().out)["code"] == "link_unsupported"
    assert files(root) == before and not (root / "config/linked-instances").exists()
