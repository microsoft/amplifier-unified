import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import windows_installation as setup
from amplifier_web import deployment, installation_health, windows_ports, windows_service, updates


@pytest.fixture
def installation(tmp_path, monkeypatch):
    calls = []
    state = {"task": {"exists": False}, "spec": None,
             "status": {"ok": False, "prepared": False}, "events": [],
             "runtime": {"ok": True, "prepared": True, "connectionRequired": True,
                         "workerReady": False},
             "health": {"ok": True, "responding": True, "processVerified": True}, "healthCalls": [],
             # No port saved yet, every address free, next selection 23456.
             "saved": None, "address": "free", "selected": 23456, "kinds": [],
             "config": {"port": 8942, "public_origins": ["https://127.0.0.1:8942"]}}
    monkeypatch.setattr(windows_service, "_read", lambda home: (state["task"], state["spec"]))
    monkeypatch.setattr(setup, "saved_port", lambda home: state["saved"])
    monkeypatch.setattr(setup, "address_kind", lambda port, spec=None:
                        state["kinds"].append((port, spec is not None)) or state["address"])
    monkeypatch.setattr(windows_ports, "select", lambda: state["selected"])
    monkeypatch.setattr(deployment, "load_server_config", lambda home: state["config"])

    async def health(home, wait):
        assert home == tmp_path / "app" and wait == 60
        state["healthCalls"].append((home, wait))
        if state.get("duringHealth"):
            state["duringHealth"]()
        return dict(state["health"])
    monkeypatch.setattr(installation_health, "status", health)

    async def command(*args, **kwargs):
        assert args[1:5] == ("--data-dir", str(tmp_path / "app"),
                             "--workspace", str(tmp_path / "workspace"))
        assert kwargs["env"] == {"PUBLIC": "only"} and kwargs["cwd"] == tmp_path
        action = args[5:]
        calls.append(action)
        state["events"].append(("command", action))
        if action[:2] in state.get("failing", ()):
            # The command ended with a failure status, as its caller gets it.
            from amplifier_web.update_diagnostics import CommandFailure
            raise CommandFailure({"exitCode": 1})
        if action[:2] == ("runtime", "status"):
            assert kwargs["timeout"] == 90
            if isinstance(state["status"], Exception):
                raise state["status"]
            return state["status"] if isinstance(state["status"], str) else json.dumps(state["status"])
        if action[:2] == ("runtime", "prepare"):
            assert kwargs["timeout"] == 1800
            return json.dumps(state["runtime"])
        if action[:2] == ("service", "status"):
            return json.dumps(state["health"])
        return ""
    monkeypatch.setattr(updates, "process", command)
    run = lambda environment=None: asyncio.run(setup.prepare_background(
        tmp_path, tmp_path / "host/Scripts/amplifier-unified.exe",
        {"PUBLIC": "only"} if environment is None else environment))
    return tmp_path, state, calls, run


def test_initial_setup_uses_cli_and_accountless_dependencies_before_registration(installation):
    _, _, calls, run = installation
    result = run()
    assert result["created"] and result["runtime"]["connectionRequired"]
    # The port is selected last and saved with its origin in ONE write, just
    # before the host's own listener claims it.
    assert calls == [
        ("config", "set", "bind", "[127.0.0.1]"),
        ("setup-tls",), ("runtime", "status", "--json"), ("runtime", "prepare", "--json"),
        ("config", "set", "port", "23456", "public_origins", "[https://127.0.0.1:23456]"),
        ("service", "install"), ("service", "status", "--wait", "60", "--json")]


def test_two_installations_save_different_selected_ports(installation):
    _, value, calls, run = installation
    run()
    value["selected"] = 31007  # A second installation's own selection.
    run()
    saved = [action[3] for action in calls if action[:3] == ("config", "set", "port")]
    assert saved == ["23456", "31007"]


def test_saved_port_and_settings_are_kept_when_the_task_is_registered_again(installation):
    # For example after "Remove Amplifier sign-in host": the browser already
    # knows this origin, so setup never selects or rewrites it.
    _, value, calls, run = installation
    value["saved"] = 8942
    result = run()
    assert result["created"] and value["kinds"] == [(8942, False)]
    assert calls == [("setup-tls",), ("runtime", "status", "--json"), ("runtime", "prepare", "--json"),
                     ("service", "install"), ("service", "status", "--wait", "60", "--json")]


@pytest.mark.parametrize("saved", [None, 8942])
def test_prepared_runtime_is_used_without_preparing_again(installation, saved):
    _, value, calls, run = installation
    value.update(saved=saved, status={"ok": True, "prepared": True, "generation": "kept"})
    result = run()
    assert result["runtime"] == value["status"] and result["created"]
    expected = ([("config", "set", "bind", "[127.0.0.1]")] if saved is None else [])
    expected += [("setup-tls",), ("runtime", "status", "--json")]
    if saved is None:
        expected += [("config", "set", "port", "23456", "public_origins", "[https://127.0.0.1:23456]")]
    expected += [("service", "install"), ("service", "status", "--wait", "60", "--json")]
    assert calls == expected


@pytest.mark.parametrize("status", [
    OSError("read"), ValueError("json"), RuntimeError("exit 1"), TimeoutError("wait"),
    "not json", [], {"ok": False, "prepared": True}, {"ok": True, "prepared": False},
    {"ok": 1, "prepared": True}, {"ok": True, "prepared": 1}])
def test_unprepared_or_unreadable_status_still_prepares(installation, status):
    _, value, calls, run = installation
    value["status"] = status
    assert run()["runtime"] == value["runtime"]
    assert calls[2:4] == [("runtime", "status", "--json"), ("runtime", "prepare", "--json")]
    assert calls[-2] == ("service", "install")


@pytest.mark.parametrize("prepared", [False, True])
def test_progress_is_reported_immediately_before_each_step(installation, prepared):
    root, value, _, _ = installation
    value["status"] = {"ok": True, "prepared": prepared}
    events = value["events"]
    asyncio.run(setup.prepare_background(
        root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"},
        identity=lambda: events.append(("identity",)),
        progress=lambda name: events.append(("progress", name))))
    expected = [
        ("progress", "address"), ("command", ("config", "set", "bind", "[127.0.0.1]")),
        ("progress", "tls"), ("identity",), ("command", ("setup-tls",)),
        ("command", ("runtime", "status", "--json"))]
    if not prepared:
        expected += [("progress", "prepare"), ("command", ("runtime", "prepare", "--json"))]
    expected += [
        ("progress", "address"),
        ("command", ("config", "set", "port", "23456", "public_origins", "[https://127.0.0.1:23456]")),
        ("progress", "task"), ("command", ("service", "install")),
        ("progress", "ready"), ("command", ("service", "status", "--wait", "60", "--json"))]
    assert events == expected


def test_a_failure_after_a_finished_preparation_is_not_reported_as_preparation(installation, monkeypatch):
    root, value, calls, _ = installation
    steps = []
    def no_port():
        raise RuntimeError("no free port")
    monkeypatch.setattr(windows_ports, "select", no_port)
    with pytest.raises(RuntimeError, match="no free port"):
        asyncio.run(setup.prepare_background(
            root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"}, progress=steps.append))
    assert calls[-1] == ("runtime", "prepare", "--json") and steps == ["address", "tls", "prepare", "address"]


def test_stopped_task_reports_start_then_health_without_preparation(installation):
    owned(installation, state=3, instances=0)
    root, value, _, _ = installation
    steps = []
    asyncio.run(setup.prepare_background(
        root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"}, progress=steps.append))
    assert steps == ["address", "task", "ready"]


def test_explicit_port_keeps_the_fixed_prototype_address(installation):
    root, _, calls, _ = installation
    asyncio.run(setup.prepare_background(
        root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"}, port=8942))
    assert ("config", "set", "port", "8942", "public_origins", "[https://127.0.0.1:8942]") in calls
    with pytest.raises(ValueError, match="TCP port"):
        asyncio.run(setup.prepare_background(root, root / "x.exe", {}, port=0))


def owned(installation, *, state=4, instances=1):
    root, value, _, _ = installation
    value.update(task={"exists": True, "state": state, "instances": instances},
                 spec=SimpleNamespace(python=str(root / "host/Scripts/python.exe"),
                                      workspace=str(root / "workspace")))


def test_owned_running_reopen_never_reconfigures_resolves_or_restarts(installation):
    owned(installation)
    root, value, calls, run = installation
    result = run()
    assert result["created"] is False and result["runtime"] is None
    assert calls == []
    assert value["healthCalls"] == [(root / "app", 60)]


def test_running_reopen_checks_health_afresh_without_preparing_an_unused_runtime(installation):
    owned(installation)
    root, value, calls, run = installation
    def unused():
        pytest.fail("A running host does not execute a new packaged runtime")
    assert run(unused)["health"]["ok"]
    value["health"]["responding"] = False
    with pytest.raises(RuntimeError, match="not ready"):
        run(unused)
    assert value["healthCalls"] == [(root / "app", 60)] * 2
    assert calls == []


@pytest.mark.parametrize("registered", [False, True], ids=["first setup", "stopped host"])
def test_commands_prepare_the_environment_once_before_the_first_command(installation, registered):
    if registered:
        owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    def environment():
        value["events"].append(("environment",))
        return {"PUBLIC": "only"}
    assert run(environment)["health"]["ok"]
    assert value["events"] == [("environment",)] + [("command", action) for action in calls]
    assert len(calls) >= 2 and value["healthCalls"] == []


def test_stopped_start_refuses_failed_payload_preparation_before_any_command(installation):
    owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    def environment():
        raise ValueError("The packaged host differs from its native setup selection")
    with pytest.raises(ValueError, match="packaged host"):
        run(environment)
    assert calls == [] and value["healthCalls"] == []


@pytest.mark.parametrize("change", ["registration", "xml", "instances", "state"])
def test_running_task_must_still_match_after_authenticated_health(installation, change):
    owned(installation)
    _, value, calls, run = installation
    value["task"]["xml"] = "owned task"
    def changed():
        if change == "registration":
            value["spec"] = SimpleNamespace(python="foreign", workspace="foreign")
        else:
            value["task"] = {**value["task"], change: {"xml": "different", "instances": 0, "state": 3}[change]}
    value["duringHealth"] = changed
    with pytest.raises(RuntimeError, match="task changed"):
        run(lambda: pytest.fail("A changed task must not execute a launcher child"))
    assert calls == []


@pytest.mark.parametrize("failure", [OSError("private read"), ValueError("identity"),
                                    RuntimeError("task"), TimeoutError("health")])
def test_running_health_failure_never_restarts_or_prepares(installation, failure):
    owned(installation)
    _, value, calls, run = installation
    def fail():
        raise failure
    value["duringHealth"] = fail
    with pytest.raises(RuntimeError, match="not ready") as refused:
        run(lambda: pytest.fail("A failed health read must not execute a launcher child"))
    assert refused.value.__cause__ is failure and calls == []


def test_cancelled_running_health_propagates_without_starting_a_child(installation):
    owned(installation)
    _, value, calls, run = installation
    def cancel():
        raise asyncio.CancelledError()
    value["duringHealth"] = cancel
    with pytest.raises(asyncio.CancelledError):
        run(lambda: pytest.fail("Cancelled reopen must not prepare a runtime"))
    assert calls == []


def test_owned_stopped_task_starts_once_without_reinstall(installation):
    owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    run()
    assert calls == [("service", "start"), ("service", "status", "--wait", "60", "--json")]
    assert value["kinds"] == [(8942, True)]  # The saved port, never a new selection.


@pytest.mark.parametrize("kind", ["in-use", "reserved"])
@pytest.mark.parametrize("registered", [False, True])
def test_taken_saved_address_is_refused_before_any_mutation(installation, kind, registered):
    _, value, calls, run = installation
    if registered:
        owned(installation, state=3, instances=0)
    else:
        value["saved"] = 8942
    value["address"] = kind
    with pytest.raises(setup.AddressUnavailable) as refused:
        run()
    assert (refused.value.kind, refused.value.port) == (kind, 8942)
    assert "adopted or stopped" in str(refused.value)
    assert calls == []  # No start, selection, reconfiguration or stop.


def test_own_host_outside_its_task_is_not_another_program(installation):
    owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    value["address"] = "own"
    with pytest.raises(RuntimeError, match="safe start") as refused:
        run()
    assert not isinstance(refused.value, setup.AddressUnavailable) and calls == []


def test_a_start_command_that_ends_with_a_failure_status_leaves_the_decision_to_the_status_step(installation):
    """The launcher gets the real exit status of its commands, also of one that an app version took over.

    `service start` waits up to a minute for the host itself and ends with a
    failure status when the host is not healthy then. Before the launcher
    got that status, it went on to the status step, which waits again. A
    host that needs longer keeps that time: the status step decides.
    """
    owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    value["failing"] = {("service", "start")}
    result = run()  # The status step finds the host healthy.
    assert result["health"] == {"ok": True, "responding": True, "processVerified": True}
    assert calls == [("service", "start"), ("service", "status", "--wait", "60", "--json")]


@pytest.mark.parametrize("kind,typed", [("in-use", True), ("reserved", True), ("own", False), ("free", False)])
@pytest.mark.parametrize("failing", [{("service", "status")}, {("service", "start"), ("service", "status")}],
                         ids=["status fails", "start and status fail"])
def test_a_status_command_that_ends_with_a_failure_status_names_a_taken_address_and_else_says_not_ready(
        installation, monkeypatch, kind, typed, failing):
    """A host that is not healthy makes `service status` end with a failure status.

    That is the same state as a status report that says "not ready": a taken
    address is named, and nothing else runs.
    """
    owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    value["failing"] = failing
    answers = iter(["free", kind])
    monkeypatch.setattr(setup, "address_kind", lambda port, spec=None: next(answers))
    with pytest.raises(RuntimeError) as failed:
        run()
    assert isinstance(failed.value, setup.AddressUnavailable) is typed
    if typed:
        assert (failed.value.kind, failed.value.port) == (kind, 8942)
    else:
        assert "not ready" in str(failed.value)
    assert calls == [("service", "start"), ("service", "status", "--wait", "60", "--json")]


def test_an_install_command_that_fails_ends_the_first_start_and_asks_nothing_about_the_address(installation, monkeypatch):
    """`service install` registers the task, asks Windows to start it, and does not wait for the host.

    Its failure ends the start. No status step follows, and the question
    about a taken address is not asked: the host's address had no part.
    """
    from amplifier_web.update_diagnostics import CommandFailure
    _, value, calls, run = installation  # No task yet: the first start of an installation.
    value["failing"] = {("service", "install")}
    monkeypatch.setattr(setup, "_conflict", lambda home: pytest.fail("A failed install command is not a taken address."))
    with pytest.raises(CommandFailure):
        run()
    assert calls[-1] == ("service", "install")
    assert not any(action[:2] == ("service", "status") for action in calls)


@pytest.mark.parametrize("kind,typed", [("in-use", True), ("reserved", True), ("own", False), ("free", False)])
def test_port_lost_between_check_and_listener_is_named_not_generic(installation, monkeypatch, kind, typed):
    # The earlier test bind is only a filter; the host's listener claims the port.
    owned(installation, state=3, instances=0)
    _, value, calls, run = installation
    value["health"]["responding"] = False
    answers = iter(["free", kind])
    monkeypatch.setattr(setup, "address_kind", lambda port, spec=None: next(answers))
    with pytest.raises(RuntimeError) as failed:
        run()
    assert isinstance(failed.value, setup.AddressUnavailable) is typed
    if typed:
        assert (failed.value.kind, failed.value.port) == (kind, 8942)
    else:
        assert "not ready" in str(failed.value)
    assert calls == [("service", "start"), ("service", "status", "--wait", "60", "--json")]


def test_confirmed_repair_moves_port_and_its_origins_in_one_write(installation):
    owned(installation, state=3, instances=0)
    root, value, calls, _ = installation
    value["config"] = {"port": 8942, "public_origins": [
        "https://127.0.0.1:8942", "https://pc.example.ts.net", "https://192.0.2.7:8942",
        "https://[2001:db8::7]:8942", "https://other.example:9000"]}
    result = asyncio.run(setup.change_address(
        root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"}))
    assert result == {"port": 23456, "previous": 8942}
    assert calls == [("config", "set", "port", "23456", "public_origins", json.dumps([
        "https://127.0.0.1:23456", "https://pc.example.ts.net", "https://192.0.2.7:23456",
        "https://[2001:db8::7]:23456", "https://other.example:9000"]))]


@pytest.mark.parametrize("state,instances", [(4, 1), (2, 0), (3, 1)])
def test_repair_never_moves_a_host_that_is_not_stopped(installation, state, instances):
    owned(installation, state=state, instances=instances)
    root, _, calls, _ = installation
    with pytest.raises(RuntimeError, match="stopped"):
        asyncio.run(setup.change_address(root, root / "host/Scripts/amplifier-unified.exe", {}))
    assert calls == []


def test_owner_text_names_the_cause_and_the_cost_of_the_repair():
    used = setup.address_message(setup.AddressUnavailable("in-use", 23456))
    reserved = setup.address_message(setup.AddressUnavailable("reserved", 23456))
    for text in (used, reserved):
        assert "port 23456" in text and "select Yes" in text.replace("Select", "select")
        assert "chats, settings and accounts stay" in text and "not carried over" in text
    assert "another program is using" in used and "Close that program" in used
    # No program holds a reserved port, so "close it" would be wrong advice.
    assert "Windows has reserved" in reserved and "nothing to close" in reserved
    assert "Close that program" not in reserved


@pytest.fixture
def private_home(tmp_path_factory):
    # Native Windows refuses a runner temp folder with a broad inherited ACL;
    # use a private profile child there instead of repairing or skipping.
    if os.name != "nt":
        yield tmp_path_factory.mktemp("home")
        return
    import shutil
    import uuid
    from amplifier_web.windows_files import address, directory
    root = address(Path.home() / (".unified-port-test-" + uuid.uuid4().hex))
    with directory(root, owned_root=root, create=True):
        pass
    try:
        yield root
    finally:
        shutil.rmtree(root)


def test_saved_port_is_the_one_whose_loopback_origin_setup_wrote(private_home):
    home = private_home
    assert setup.saved_port(home) is None  # Defaults are not a setup choice.
    config = deployment.load_server_config(home)
    deployment.save_server_config(home, {
        **config, "port": 23456, "public_origins": ["https://pc.example.ts.net", "https://127.0.0.1:23456"]})
    assert setup.saved_port(home) == 23456
    # The same file is what a restart and an update read: the port is unchanged.
    assert deployment.load_server_config(home)["port"] == 23456
    deployment.save_server_config(home, {**config, "port": 23457,
                                         "public_origins": ["https://127.0.0.1:23456"]})
    assert setup.saved_port(home) is None
    # An owner who lists only a remote address keeps the saved port: setup must
    # not select again and overwrite that owner's addresses.
    secure = {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"}
    deployment.save_server_config(home, {**config, "port": 23457, "tls": secure,
                                         "public_origins": ["https://pc.example.ts.net"]})
    assert setup.saved_port(home) == 23457
    # The default port was never a setup choice, even with HTTPS configured.
    deployment.save_server_config(home, {**config, "tls": secure,
                                         "public_origins": ["https://pc.example.ts.net"]})
    assert setup.saved_port(home) is None


def test_selected_port_and_origin_reach_the_private_config_through_the_real_command(private_home):
    # The exact two settings first setup saves, through the real CLI handler
    # and (on native Windows) the real private configuration boundary.
    from argparse import Namespace
    from amplifier_web import cli
    home = private_home
    cli._config(Namespace(config_command="set", key="bind", value="[127.0.0.1]"), home)
    assert setup.saved_port(home) is None
    cli._config(Namespace(config_command="set", key="port", value="23456",
                          more=["public_origins", "[https://127.0.0.1:23456]"]), home)
    saved = deployment.load_server_config(home)
    assert (saved["port"], saved["public_origins"], saved["bind"]) == (
        23456, ["https://127.0.0.1:23456"], ["127.0.0.1"])
    assert setup.saved_port(home) == 23456
    # The owner-confirmed repair writes the moved origins as JSON in the same way.
    cli._config(Namespace(config_command="set", key="port", value="31007", more=[
        "public_origins", json.dumps(["https://127.0.0.1:31007", "https://pc.example.ts.net"])]), home)
    assert setup.saved_port(home) == 31007
    assert deployment.load_server_config(home)["public_origins"] == [
        "https://127.0.0.1:31007", "https://pc.example.ts.net"]


def test_address_kind_recognizes_only_this_installations_recorded_listener(monkeypatch):
    from amplifier_web import windows_task_runtime
    monkeypatch.setattr(windows_ports, "state", lambda port: "in-use")
    assert setup.address_kind(23456) == "in-use"
    monkeypatch.setattr(setup.os, "name", "nt")
    spec, record = object(), {"pid": 77}
    monkeypatch.setattr(windows_task_runtime, "observe", lambda value: record if value is spec else None)
    owned_by = {"value": True}
    monkeypatch.setattr(windows_task_runtime, "listener_owned", lambda found, host, port:
                        found is record and (host, port) == ("127.0.0.1", 23456) and owned_by["value"])
    assert setup.address_kind(23456, spec) == "own"
    owned_by["value"] = False  # Another process holds the port: still a conflict.
    assert setup.address_kind(23456, spec) == "in-use"
    monkeypatch.setattr(windows_task_runtime, "observe", lambda value: None)
    assert setup.address_kind(23456, spec) == "in-use"
    monkeypatch.setattr(windows_ports, "state", lambda port: "reserved")
    assert setup.address_kind(23456, spec) == "reserved"


def test_other_installation_task_is_not_replaced(installation):
    owned(installation)
    _, value, calls, run = installation
    value["spec"].python = "/other/python.exe"
    with pytest.raises(RuntimeError, match="another installed"):
        run()
    assert calls == []


@pytest.mark.parametrize("state,instances", [(1, 0), (2, 0), (4, 2), (3, 1)])
def test_ambiguous_task_state_is_not_replayed(installation, state, instances):
    owned(installation, state=state, instances=instances)
    _, _, calls, run = installation
    with pytest.raises(RuntimeError, match="safe start"):
        run()
    assert calls == []


def test_dependency_failure_does_not_register_or_hide_cleanup(installation):
    _, value, calls, run = installation
    value["runtime"]["ok"] = False
    with pytest.raises(RuntimeError, match="no task"):
        run()
    assert not any(action[0] == "service" for action in calls)


@pytest.mark.parametrize("key", ["ok", "responding", "processVerified"])
def test_failed_health_is_not_host_success_or_automatic_force_cleanup(installation, key):
    owned(installation)
    _, value, calls, run = installation
    value["health"][key] = False
    with pytest.raises(RuntimeError, match="not ready"):
        run()
    assert calls == []


@pytest.mark.parametrize("result,expected", [(6, True), (7, False)])
def test_windowless_notice_uses_owner_dialog_without_shell_or_trust_change(monkeypatch, result, expected):
    import ctypes
    calls = []
    class Dialog:
        def __call__(self, parent, message, title, flags):
            calls.append((parent, message, title, flags))
            return result
    dialog = Dialog()
    monkeypatch.setattr(setup.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(MessageBoxW=dialog), raising=False)
    assert setup.owner_notice("Review the local certificate?", confirm=True) is expected
    # Information icon, Yes/No, and in front of other windows: a windowless
    # launcher's question must not wait behind the browser. The system-modal
    # flag (0x1000) is the one that achieves it; the native test measures that.
    assert calls == [(None, "Review the local certificate?", "Amplifier", 0x51044)]
    assert dialog.restype is ctypes.c_int


def test_windowless_notice_failure_is_not_approval(monkeypatch):
    import ctypes
    class Dialog:
        def __call__(self, *args):
            return 0
    monkeypatch.setattr(setup.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(MessageBoxW=Dialog()), raising=False)
    with pytest.raises(OSError, match="could not be displayed"):
        setup.owner_notice("Review?", confirm=True)


def test_owner_notice_releases_active_start_lock_before_showing_dialog(tmp_path, monkeypatch):
    import ctypes
    from contextlib import contextmanager
    from amplifier_web import windows_start
    events = []

    @contextmanager
    def only(root):
        events.append("lock")
        try:
            yield
        finally:
            events.append("unlock")

    @contextmanager
    def sign():
        events.append("sign")
        try:
            yield SimpleNamespace(step=lambda name: None)
        finally:
            events.append("sign gone")

    class Dialog:
        def __call__(self, parent, message, title, flags):
            events.append("dialog")
            return 1

    monkeypatch.setattr(windows_start, "only", only)
    monkeypatch.setattr(windows_start, "sign", sign)
    monkeypatch.setattr(setup.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(MessageBoxW=Dialog()), raising=False)
    with windows_start.session(tmp_path):
        assert setup.owner_notice("Message") is True
    assert events == ["lock", "sign", "sign gone", "unlock", "dialog"]


def test_repair_distinguishes_already_running_host_from_unsafe_task_states(installation):
    owned(installation, state=4, instances=1)
    root, _, calls, _ = installation
    with pytest.raises(setup.HostAlreadyRunning, match="stopped"):
        asyncio.run(setup.change_address(root, root / "host/Scripts/amplifier-unified.exe", {}))
    assert calls == []
    owned(installation, state=2, instances=0)
    with pytest.raises(RuntimeError, match="stopped") as failed:
        asyncio.run(setup.change_address(root, root / "host/Scripts/amplifier-unified.exe", {}))
    assert not isinstance(failed.value, setup.HostAlreadyRunning)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("exit_code", [0, 2])
async def test_captured_cli_children_never_need_a_windows_console(monkeypatch, native, exit_code):
    from amplifier_web.update_diagnostics import CommandFailure
    calls = []

    class Pipe:
        def __init__(self, data):
            self.chunks = [data] if data else []

        async def read(self, size):
            return self.chunks.pop() if self.chunks else b""

    class Child:
        # The process reads both pipes to their end and waits itself (#2307).
        # The exit status stays unset until the wait, so that a missing wait fails the case.
        def __init__(self):
            self.stdout, self.stderr, self.returncode = Pipe(b"fixture output"), Pipe(b""), None

        async def wait(self):
            self.returncode = exit_code
            return exit_code

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return Child()

    monkeypatch.setattr(updates, "os", SimpleNamespace(
        name="nt" if native else "posix", environ={}))
    monkeypatch.setattr(updates.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(updates.asyncio, "create_subprocess_exec", spawn)
    if exit_code:
        with pytest.raises(CommandFailure):
            await updates.process("fixture.exe", "status", env={})
    else:
        assert await updates.process("fixture.exe", "status", env={}) == "fixture output"
    args, kwargs = calls[0]
    assert args == ("fixture.exe", "status")
    assert kwargs["stdout"] == kwargs["stderr"] == asyncio.subprocess.PIPE
    assert kwargs["start_new_session"] is not native
    assert kwargs.get("creationflags", 0) == (0x08000000 if native else 0)


@pytest.mark.parametrize("trusted,match,expected", [
    (True, True, True), (False, True, False), (True, False, False)])
def test_browser_trust_requires_windows_roots_and_exact_private_leaf(monkeypatch, trusted, match, expected):
    import hashlib
    from contextlib import contextmanager
    events = []
    leaf = b"synthetic-leaf"
    pin = SimpleNamespace(fingerprint=hashlib.sha256(leaf if match else b"other").digest())
    class Context:
        def load_verify_locations(self, **kwargs):
            events.append(("roots", kwargs))

        @contextmanager
        def wrap_socket(self, transport, *, server_hostname):
            events.append(("tls", server_hostname))
            if not trusted:
                # What OpenSSL raises for a certificate it cannot verify (the
                # real-socket test in test_windows_trust.py confirms this).
                raise setup.ssl.SSLCertVerificationError("Untrusted")
            yield SimpleNamespace(getpeercert=lambda **kw: leaf)
    @contextmanager
    def connect(address, timeout):
        events.append(("connect", address, timeout))
        yield object()
    monkeypatch.setattr(setup.ssl, "SSLContext", lambda protocol: Context())
    monkeypatch.setattr(setup.ssl, "enum_certificates",
                        lambda store: [(b"root", "x509_asn", True)], raising=False)
    monkeypatch.setattr(setup.ssl, "DER_cert_to_PEM_cert", lambda value: "public-root")
    monkeypatch.setattr(setup.socket, "create_connection", connect)
    assert setup.browser_trust_ready(["https://127.0.0.1:8953/api/health"], pin) is expected
    assert events == [("roots", {"cadata": "public-root"}),
                      ("connect", ("127.0.0.1", 8953), 2), ("tls", "127.0.0.1")]
    # A listener that answered without a verified pinned leaf is untrusted, never unreachable.
    assert setup.trust_state(["https://127.0.0.1:8953/api/health"], pin) == (
        "trusted" if expected else "untrusted")


@pytest.mark.parametrize("failure", [ConnectionRefusedError("refused"), TimeoutError("timed out"),
                                     ConnectionResetError("reset"), "handshake-cut-off"])
def test_listener_that_gives_no_answer_is_unreachable_not_untrusted(monkeypatch, failure):
    from contextlib import contextmanager
    class Context:
        def load_verify_locations(self, **kwargs):
            pass

        @contextmanager
        def wrap_socket(self, transport, *, server_hostname):
            raise setup.ssl.SSLEOFError("The host closed the connection while it was shutting down")
            yield
    @contextmanager
    def connect(address, timeout):
        if failure != "handshake-cut-off":
            raise failure
        yield object()
    monkeypatch.setattr(setup.ssl, "SSLContext", lambda protocol: Context())
    monkeypatch.setattr(setup.ssl, "enum_certificates", lambda store: [], raising=False)
    monkeypatch.setattr(setup.socket, "create_connection", connect)
    pin = SimpleNamespace(fingerprint=b"\0" * 32)
    assert setup.trust_state(["https://127.0.0.1:8953/api/health"], pin) == "unreachable"
    assert setup.browser_trust_ready(["https://127.0.0.1:8953/api/health"], pin) is False
    with pytest.raises(ValueError, match="loopback"):
        setup.browser_trust_ready(["https://example.invalid/api/health"], pin)


def test_first_setup_creates_its_identity_once_before_the_cli_checks_tls(installation):
    root, value, calls, _ = installation
    events = []
    asyncio.run(setup.prepare_background(
        root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"},
        identity=lambda: events.append(list(calls))))
    assert events == [[("config", "set", "bind", "[127.0.0.1]")]]
    assert calls[1] == ("setup-tls",)
    # A registered installation keeps its identity: nothing is created again.
    owned(installation)
    asyncio.run(setup.prepare_background(
        root, root / "host/Scripts/amplifier-unified.exe", {"PUBLIC": "only"},
        identity=lambda: pytest.fail("An existing installation's identity is never replaced")))


def test_bounded_wait_ends_when_the_listener_answers_and_never_waits_on_an_answer(monkeypatch):
    clock = [0.0]
    sleeps = []
    monkeypatch.setattr(setup.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(setup.time, "sleep", lambda seconds: sleeps.append(seconds) or clock.__setitem__(0, clock[0] + seconds))
    answers = iter(["unreachable", "unreachable", "trusted"])
    monkeypatch.setattr(setup, "trust_state", lambda urls, pin: next(answers))
    assert setup.settled_trust(["u"], "p") == "trusted" and sleeps == [1.0, 1.0]
    # An answer, good or bad, is returned at once.
    sleeps.clear()
    monkeypatch.setattr(setup, "trust_state", lambda urls, pin: "untrusted")
    assert setup.settled_trust(["u"], "p") == "untrusted" and sleeps == []
    # A listener that stays away ends the wait after its bound.
    clock[0] = 0.0
    monkeypatch.setattr(setup, "trust_state", lambda urls, pin: "unreachable")
    assert setup.settled_trust(["u"], "p", wait=5, pause=1) == "unreachable"
    assert sum(sleeps) == 5


@pytest.fixture
def trust_step(tmp_path, monkeypatch):
    """The key-less trust step with every Windows effect recorded."""
    from amplifier_web import windows_trust
    state = {"ready": [False, True], "candidate": b"saved-root", "add": "added", "policy": False,
             "replaced": [], "held": False, "reads": []}
    events = []
    def settled(urls, pin):
        events.append(("check", urls, pin))
        value = state["ready"].pop(0)
        return {True: "trusted", False: "untrusted"}.get(value, value)
    monkeypatch.setattr(setup, "settled_trust", settled)
    def candidate(home, pin, fresh):
        events.append(("candidate", home, pin, fresh))
        return fresh if fresh is not None and state["candidate"] is not None else state["candidate"]
    monkeypatch.setattr(windows_trust, "candidate", candidate)
    monkeypatch.setattr(windows_trust, "user_roots_disabled", lambda: state["policy"])
    monkeypatch.setattr(windows_trust, "add_root", lambda der: events.append(("add", der)) or state["add"])
    monkeypatch.setattr(windows_trust, "thumbprint", lambda der: "71A44501 61589BA0 7236E01B 8BF48F15 5B4A7606")
    def contains(der):
        # Read-only: does Windows hold the new root already? Not an effect; kept apart in `reads`.
        state["reads"].append(der)
        if isinstance(state["held"], Exception):
            raise state["held"]
        return state["held"]
    monkeypatch.setattr(windows_trust, "contains", contains)
    def replaced(home, current):
        # The step names the root that it is about to add: that one is never a replaced root.
        assert home == tmp_path / "app" and current in {b"saved-root", b"root-created-by-this-process"}
        if isinstance(state["replaced"], Exception):
            raise state["replaced"]
        return [der for der in state["replaced"] if der != current]
    monkeypatch.setattr(windows_trust, "replaced", replaced)
    monkeypatch.setattr(windows_trust, "forget_roots", lambda roots: events.append(("forget", roots)) or "removed")
    monkeypatch.setattr(setup, "_export_certificate", lambda root: events.append(("export", root)))
    monkeypatch.setattr(setup, "owner_notice", lambda text, **kw: events.append(("notice", text, kw)) or True)
    run = lambda fresh=None: setup.review_browser_trust(tmp_path, ["verified-url"], "private-pin", fresh=fresh)
    return state, events, run


def test_trusted_connection_asks_nothing(trust_step):
    state, events, run = trust_step
    state["ready"] = [True]
    assert run() is True
    assert events == [("check", ["verified-url"], "private-pin")]


def test_trust_step_explains_then_windows_asks_once_for_the_exact_fresh_root(trust_step, tmp_path):
    state, events, run = trust_step
    fresh = b"root-created-by-this-process"
    assert run(fresh) is True
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "check"]
    assert events[1] == ("candidate", tmp_path / "app", "private-pin", fresh)
    assert events[3][1] is fresh  # Not a copy read back from a file.
    text, options = events[2][1:]
    assert options == {}  # One OK: the single extra click of the journey.
    assert "Windows will now ask one question" in text and "Select Yes" in text
    assert "this installation's local certificate" in text
    assert "only for the private connection between your browser and Amplifier on this PC" in text
    assert "71A44501 61589BA0 7236E01B 8BF48F15 5B4A7606" in text
    assert len(text) < 520


def test_after_force_one_message_names_both_questions_and_windows_is_asked_to_delete_the_replaced_root(
        trust_step, monkeypatch):
    from amplifier_web import windows_trust
    state, events, run = trust_step
    monkeypatch.setattr(windows_trust, "thumbprint", lambda der: "print of " + der.decode())
    state["replaced"] = [b"earlier-root"]
    assert run() is True
    # The deletion comes after the person's Yes to the new root, and before the browser opens.
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "forget", "check"]
    assert events[3] == ("add", b"saved-root") and events[4] == ("forget", [b"earlier-root"])
    text, options = events[2][1:]
    assert options == {}  # Still one Amplifier message with one OK.
    assert text.startswith("Windows will now ask 2 questions.") and "one question" not in text
    assert "First: whether to install this installation's local certificate. Select Yes." in text
    # The second question comes only after the person's Yes to the first, and the message says so.
    assert ("Then, after your Yes: whether to delete this installation's earlier local certificate. Amplifier "
            "made a new certificate and no longer uses the earlier one. Select Yes.") in text
    # Each thumbprint stands with its own question.
    assert text.index("print of saved-root") < text.index("Then, after") < text.index("print of earlier-root")
    assert state["reads"] == [b"saved-root"]


def test_several_replaced_roots_are_counted_in_the_message_and_all_are_asked_about(trust_step, monkeypatch):
    from amplifier_web import windows_trust
    state, events, run = trust_step
    monkeypatch.setattr(windows_trust, "thumbprint", lambda der: "print of " + der.decode())
    state["replaced"] = [b"one", b"two", b"three"]
    assert run() is True
    text = events[2][1]
    assert text.startswith("Windows will now ask 4 questions.") and "Then, after your Yes, 3 times:" in text
    assert "Select Yes each time." in text
    assert all("print of " + name in text for name in ("saved-root", "one", "two", "three"))
    assert ("forget", [b"one", b"two", b"three"]) in events and "more" not in text
    # A long list stays on the screen: five thumbprints and the number of the others. All are asked about.
    events.clear()
    many = [f"root-{index}".encode() for index in range(8)]
    state.update(replaced=many, ready=[False, True])
    assert run() is True
    text = events[2][1]
    assert text.startswith("Windows will now ask 9 questions.") and "Then, after your Yes, 8 times:" in text
    assert text.endswith("print of root-4\nand 3 more") and "print of root-5" not in text
    assert ("forget", many) in events


def test_the_longest_message_stays_inside_a_bound(trust_step):
    # The fixture's thumbprint has the real length: five groups of eight characters.
    state, events, run = trust_step
    state["replaced"] = [f"root-{index}".encode() for index in range(40)]
    assert run() is True
    text = events[2][1]
    assert text.startswith("Windows will now ask 41 questions.")
    assert text.count("71A44501 61589BA0 7236E01B 8BF48F15 5B4A7606") == 6 and text.endswith("\nand 35 more")
    assert len(text) < 1100, len(text)  # The message must stay on the screen.


@pytest.mark.parametrize("add", ["declined", "blocked", "present"])
def test_a_replaced_root_is_deleted_only_after_windows_added_the_new_one(trust_step, add):
    state, events, run = trust_step
    state.update(add=add, replaced=[b"earlier-root"], ready=[False, False])
    run()
    # No to the new root, a refusal, or no question at all: the earlier root is not touched.
    assert "add" in [event[0] for event in events] and "forget" not in [event[0] for event in events]


@pytest.mark.parametrize("held", [True, OSError("the store cannot be read")])
def test_no_deletion_is_announced_when_windows_asks_nothing_about_the_new_root(trust_step, held):
    # Windows holds the new root already (and the connection is still not trusted), or the store
    # cannot be read: the message stays the one about the new root, and no replaced root is touched.
    state, events, run = trust_step
    state.update(held=held, replaced=[b"earlier-root"], add="present" if held is True else "added")
    run()
    assert "Windows will now ask one question" in events[2][1] and "delete" not in events[2][1]
    assert "forget" not in [event[0] for event in events]


def test_a_record_that_cannot_be_read_does_not_stop_the_trust_step(trust_step):
    state, events, run = trust_step
    state["replaced"] = OSError("the record cannot be read")
    assert run() is True
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "check"]
    assert "Windows will now ask one question" in events[2][1]


def test_no_keeps_the_app_running_and_the_next_open_asks_again(trust_step, tmp_path):
    state, events, run = trust_step
    state.update(add="declined", ready=[False])
    assert run() is False
    # No second check and no exported file: nothing was changed.
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "notice"]
    assert "Open Amplifier again" in events[-1][1] and "Nothing on this PC was changed" in events[-1][1]
    # A later open is a new person-started attempt with the same steps.
    events.clear()
    state.update(add="added", ready=[False, True])
    assert run() is True
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "check"]
    assert events[3] == ("add", b"saved-root")


def test_windows_refusal_gives_one_plain_message_and_no_loop(trust_step, tmp_path):
    state, events, run = trust_step
    state.update(add="blocked", ready=[False])
    assert run() is False
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "export", "notice"]
    text = events[-1][1]
    assert "this PC's security settings" in text and "IT support" in text
    assert str(tmp_path / "export" / "local-ca.cer") in text
    assert "did not change any security setting" in text


@pytest.mark.parametrize("add", ["added", "present"])
def test_trust_that_has_no_effect_is_reported_without_claiming_nothing_changed(trust_step, tmp_path, add):
    state, events, run = trust_step
    state.update(add=add, ready=[False, False])
    assert run() is False
    assert [event[0] for event in events] == [
        "check", "candidate", "notice", "add", "check", "export", "notice"]
    text = events[-1][1]
    assert "Windows accepted its certificate" in text and "Open Amplifier again" in text
    assert "IT support" in text and str(tmp_path / "export" / "local-ca.cer") in text
    assert "did not change" not in text and "Nothing on this PC" not in text


def test_host_restart_during_the_dialogs_is_waited_for_not_called_a_trust_failure(trust_step):
    # The check itself waits for a listener that is away (see settled_trust).
    # When the host is back in time, the browser opens as usual.
    state, events, run = trust_step
    state.update(ready=["untrusted", "trusted"])
    assert run() is True
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "check"]


@pytest.mark.parametrize("add", ["added", "present"])
def test_host_still_away_after_yes_says_restarting_and_never_untrusted(trust_step, add):
    state, events, run = trust_step
    state.update(add=add, ready=["untrusted", "unreachable"])
    assert run() is False
    # No exported file and no IT advice: nothing is wrong with trust.
    assert [event[0] for event in events] == ["check", "candidate", "notice", "add", "check", "notice"]
    text = events[-1][1]
    assert "Windows accepted Amplifier's certificate" in text and "restarting" in text
    assert "Open Amplifier again in a minute" in text
    assert "does not trust" not in text and "IT support" not in text and "security settings" not in text


def test_host_away_at_the_start_asks_nothing_and_says_so(trust_step):
    state, events, run = trust_step
    state.update(ready=["unreachable"])
    assert run() is False
    # No certificate step at all: an absent listener says nothing about trust.
    assert [event[0] for event in events] == ["check", "notice"]
    text = events[-1][1]
    assert "still starting" in text and "Open Amplifier again in a minute" in text
    assert "Nothing on this PC was changed" in text and "certificate" not in text


def test_policy_that_disables_user_roots_is_reported_without_a_windows_question(trust_step):
    state, events, run = trust_step
    state.update(policy=True, ready=[False])
    assert run() is False
    assert [event[0] for event in events] == ["check", "candidate", "export", "notice"]
    assert "IT support" in events[-1][1]


@pytest.mark.parametrize("review,recheck,expected", [(False, False, False), (True, False, False), (True, True, True)])
def test_certificate_review_is_public_only_and_never_imports_trust(tmp_path, monkeypatch, review, recheck, expected):
    # An identity made by an earlier setup has its signing key on disk.
    # Amplifier never adds such a root; the person may review it themselves.
    from contextlib import contextmanager
    from cryptography import x509
    from amplifier_web import tls, windows_files, windows_trust
    monkeypatch.setattr(windows_trust, "candidate", lambda home, pin, fresh: None)
    monkeypatch.setattr(windows_trust, "add_root", lambda der: pytest.fail("never added"))
    monkeypatch.setattr(setup, "settled_trust", lambda *a: "untrusted")
    monkeypatch.setattr(setup, "browser_trust_ready", lambda *a: recheck)
    monkeypatch.setattr(tls, "exported_ca_bytes", lambda home: b"public-ca")
    monkeypatch.setattr(x509, "load_pem_x509_certificate",
                        lambda content: SimpleNamespace(fingerprint=lambda algorithm: b"\x12" * 32))
    events = []
    @contextmanager
    def directory(path, **kwargs):
        assert path == tmp_path / "export" and kwargs == {"owned_root": tmp_path, "create": True}
        yield SimpleNamespace(publish_private=lambda *a, **kw: events.append(("export", a, kw)))
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(setup.os, "startfile", lambda path: events.append(("viewer", path)), raising=False)
    notices = []
    monkeypatch.setattr(setup, "owner_notice", lambda text, **kw:
                        notices.append((text, kw)) or review)
    assert setup.review_browser_trust(tmp_path, ["verified-url"], "private-pin") is expected
    assert events[0] == ("export", ("local-ca.cer", b"public-ca"), {"replace": True})
    assert [row[0] for row in events] == ["export"] + (["viewer"] if review else [])
    assert "Current User" in notices[0][0] and notices[0][1] == {"confirm": True}
    assert "12:12:" in notices[0][0] and "will not import" in notices[0][0]
