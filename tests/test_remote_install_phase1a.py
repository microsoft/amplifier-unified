"""Linux remote-install prerequisites: linger, fresh rollback, remote origins, offer CLI."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import subprocess
import sys

import pytest
from aiohttp import web

from amplifier_web import cli, consumer_setup as entry, consumer_setup_operations as operations
from amplifier_web import consumer_installation as installation, consumer_setup_discovery as discovery
from amplifier_web import consumer_online, deployment, deployment_service as services, tls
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


async def test_headless_refusal_happens_before_any_installation_write(selected, monkeypatch):
    root, request, calls = selected
    def refuse():
        raise ValueError("sudo loginctl enable-linger someone")
    monkeypatch.setattr(operations, "ensure_linger", refuse)
    with pytest.raises(ValueError, match="enable-linger"):
        await operations.request({**request, "headless": True})
    assert not root.exists() and not calls


@pytest.mark.parametrize("choice", [{}, {"headless": False}, {"headless": True}])
async def test_only_an_explicit_headless_setup_checks_linger(selected, monkeypatch, choice):
    _, request, _ = selected
    checked = []
    monkeypatch.setattr(operations, "ensure_linger", lambda: checked.append(True))
    assert (await operations.request({**request, **choice}))["status"] == "prepared"
    assert len(checked) == int(choice.get("headless", False))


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
        if args[0] == "stop" or args[:2] == ("disable", "--now"):
            state["value"] = "stopped"
    monkeypatch.setattr(services, "_systemctl", systemctl)
    monkeypatch.setattr(discovery, "_manager", lambda path: state["value"])
    return type("Account", (), {"home": account, "calls": calls})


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


async def failed_start(request, monkeypatch):
    async def start(_):
        raise TimeoutError("manager result was lost")
    monkeypatch.setattr(entry, "_start", start)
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
    os.link(cached, root / "app/hardlinked")
    (root / "app/linked").symlink_to(tmp_path / "package-cache")
    result = await operations.request({"schemaVersion": 1, "action": "rollback", "operation": operation})
    assert result["ok"] and result["status"] == "rolled-back" and not result["canActivate"]
    assert result["serviceRemoved"] and result["rootRemoved"]
    assert not root.exists() and not unit.exists() and cached.read_text() == "shared bytes"
    assert ("stop", services.UNIT_NAME) in user.calls
    assert ("disable", "--now", services.UNIT_NAME) in user.calls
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
