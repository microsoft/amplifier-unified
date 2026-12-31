"""Portable policy checks plus explicitly opted-in native task probes.

Native probes use a unique synthetic task and temporary workspace, never the
ordinary owner task, application data, listener or stored credentials.
"""
import base64
from dataclasses import replace
import json
import os
from contextlib import contextmanager
from pathlib import PureWindowsPath
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid
import xml.etree.ElementTree as ET

import pytest

from amplifier_web import windows_service as service

SID = "S-1-5-21-100-200-300-1001"


def spec(**overrides):
    values = dict(sid=SID, python=r"C:\Owner tools\Scripts\python.exe",
                  data_dir=r"C:\Synthetic owner\Unified data", workspace=r"C:\Work\项目 & café",
                  state_home=r"C:\Synthetic owner\shared state", tool_path=r"C:\Tools;C:\Git\bin",
                  registration_id="a" * 32)
    return service.TaskSpec(**{**values, **overrides})


def test_owner_uses_public_token_query_without_browser_or_filesystem(monkeypatch):
    import builtins
    from amplifier_web import windows_files
    calls = []
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_files, "_API",
                        lambda: calls.append("TokenUser") or SimpleNamespace(sid=SID))
    monkeypatch.setattr(windows_files, "PinnedDirectory",
                        lambda *a, **kw: pytest.fail("SID lookup must not open the filesystem"))
    original_import = builtins.__import__
    def guard(name, *args, **kwargs):
        if "browser_entry" in name or "browser_entry" in (kwargs.get("fromlist") or ()):
            pytest.fail("Lifecycle must not depend on unpublished browser entry")
        if len(args) >= 3 and "browser_entry" in (args[2] or ()):
            pytest.fail("Lifecycle must not depend on unpublished browser entry")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guard)
    assert service._owner() == SID
    assert calls == ["TokenUser"]


@pytest.mark.parametrize("sid", ["S-1-5-18", "S-1-5-19", "S-1-5-20", "display-name", None])
def test_owner_refuses_system_or_invalid_token_identity(monkeypatch, sid):
    from amplifier_web import windows_files
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_files, "_API", lambda: SimpleNamespace(sid=sid))
    with pytest.raises(service.WindowsServiceError, match="process-token SID"):
        service._owner()


def test_owner_token_query_failure_refuses_before_scheduler_transport(monkeypatch):
    from amplifier_web import windows_files
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="win32"))
    def fail():
        raise OSError("synthetic TokenUser failure")
    monkeypatch.setattr(windows_files, "_API", fail)
    monkeypatch.setattr(service.subprocess, "run",
                        lambda *a, **kw: pytest.fail("Failed token lookup must not reach COM"))
    with pytest.raises(service.WindowsServiceError, match="process-token SID"):
        service.task_state(spec().data_dir)


@pytest.mark.parametrize("operation", ["start", "stop", "restart", "status", "logs", "uninstall"])
def test_missing_data_root_refused_before_any_scheduler_query(monkeypatch, operation):
    monkeypatch.setattr(service, "_scheduler",
                        lambda *a, **kw: pytest.fail("Missing root must fail before scheduler query"))
    monkeypatch.setattr(service, "_owner", lambda: SID)
    with pytest.raises(service.WindowsServiceError, match="explicit data directory"):
        if operation == "uninstall":
            service.uninstall()
        else:
            service.command(operation)


@pytest.mark.skipif(os.name != "nt", reason="Read-only native Windows TokenUser oracle required")
def test_native_owner_sid_matches_independent_process_token():
    # Query only: no files, task registration, PowerShell, credentials or SID logs.
    import ctypes as C
    kernel = C.WinDLL("kernel32", use_last_error=True)
    security = C.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], C.c_void_p
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [C.c_void_p], C.c_int32
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [C.c_void_p], C.c_void_p
    security.OpenProcessToken.argtypes = [C.c_void_p, C.c_uint32, C.POINTER(C.c_void_p)]
    security.OpenProcessToken.restype = C.c_int32
    security.GetTokenInformation.argtypes = [
        C.c_void_p, C.c_int32, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)]
    security.GetTokenInformation.restype = C.c_int32
    security.ConvertStringSidToSidW.argtypes = [C.c_wchar_p, C.POINTER(C.c_void_p)]
    security.ConvertStringSidToSidW.restype = C.c_int32
    security.EqualSid.argtypes, security.EqualSid.restype = [C.c_void_p, C.c_void_p], C.c_int32
    token = C.c_void_p()
    assert security.OpenProcessToken(kernel.GetCurrentProcess(), 8, C.byref(token)), "Token query failed"
    try:
        size = C.c_uint32()
        assert not security.GetTokenInformation(token, 1, None, 0, C.byref(size)), "Unexpected sizing result"
        assert C.get_last_error() == 122 and 0 < size.value <= 65536, "Invalid TokenUser size"
        buffer = C.create_string_buffer(size.value)
        assert security.GetTokenInformation(token, 1, buffer, size, C.byref(size)), "TokenUser read failed"
        actual = C.c_void_p()
        converted = bool(security.ConvertStringSidToSidW(service._owner(), C.byref(actual)))
        if not converted:
            pytest.fail("SID conversion failed")  # Do not expose the SID in rewritten assertions.
        try:
            token_sid = C.cast(buffer, C.POINTER(C.c_void_p))[0]
            assert bool(security.EqualSid(token_sid, actual)), "Process-token SID mismatch"
        finally:
            kernel.LocalFree(actual)
    finally:
        assert kernel.CloseHandle(token), "Token handle close failed"


@pytest.fixture
def backend(monkeypatch):
    from amplifier_web import windows_task_runtime
    state = {"xml": None, "running": False, "calls": [], "backups": []}
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_new_spec",
                        lambda data, workspace, sid, previous: replace(
                            spec(), data_dir=str(data), workspace=str(workspace or spec().workspace),
                            registration_id=previous.registration_id if previous else spec().registration_id))

    def scheduler(op, sid, *, previous=None, xml=None):
        state["calls"].append(op)
        assert sid == SID
        if op != "query":
            assert previous == state["xml"]
        if op in {"create", "replace"}:
            state["xml"] = xml
        elif op == "remove":
            state["xml"], state["running"] = None, False
        elif op == "stop":
            state["running"] = False
        elif op == "start":
            assert state["xml"] is not None
            state["running"] = True
        return {"exists": state["xml"] is not None, "xml": state["xml"],
                "state": 4 if state["running"] else 3, "lastResult": 0,
                "instances": int(state["running"])}

    monkeypatch.setattr(service, "_scheduler", scheduler)
    monkeypatch.setattr(service, "_backup", lambda old, xml:
                        state["backups"].append((old, xml)) or r"C:\private\task-backup.xml")
    def request_stop(value, **kwargs):
        state["calls"].append("request_stop")
        state["running"] = False
    monkeypatch.setattr(windows_task_runtime, "request_stop", request_stop)
    monkeypatch.setattr(windows_task_runtime, "observe", lambda spec: None)
    def missing_log(spec):
        raise FileNotFoundError("synthetic")
    monkeypatch.setattr(windows_task_runtime, "read_log", missing_log)
    return state


def test_xml_carries_owner_interactive_least_privilege_and_frozen_roots():
    value = spec()
    xml = service.task_xml(value)
    assert service.owned_spec(xml, SID, value.data_dir) == value
    assert "项目 &amp; café" in xml
    tree = ET.fromstring(xml)
    ns = {"t": service.NAMESPACE}
    text = lambda path: tree.findtext(path, namespaces=ns)
    assert text("t:Principals/t:Principal/t:UserId") == SID
    assert text("t:Principals/t:Principal/t:LogonType") == "InteractiveToken"
    assert text("t:Principals/t:Principal/t:RunLevel") == "LeastPrivilege"
    assert text("t:Triggers/t:LogonTrigger/t:UserId") == SID
    assert text("t:Settings/t:ExecutionTimeLimit") == "PT0S"
    assert text("t:Settings/t:RestartOnFailure/t:Count") == "3"
    assert text("t:Settings/t:DisallowStartIfOnBatteries") == "false"
    assert text("t:Settings/t:StopIfGoingOnBatteries") == "false"
    assert text("t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"
    assert text("t:Actions/t:Exec/t:Command") == value.python
    assert text("t:Actions/t:Exec/t:WorkingDirectory") == value.workspace
    assert text("t:Actions/t:Exec/t:Arguments") == value.arguments()
    assert "--run" in value.arguments()
    assert value.encoded() in value.arguments()
    assert service.TaskSpec.decode(value.encoded()) == value


@pytest.mark.parametrize("field,value", [
    ("sid", "S-1-5-18"), ("sid", "owner"), ("python", r"C:\Windows\cmd.exe"),
    ("python", "python.exe"), ("workspace", r"\\server\share"),
    ("workspace", r"C:\work\..\other"), ("data_dir", r"C:relative"),
    ("state_home", "C:\\work\nbad"), ("state_home", r"C:\work:stream"),
    ("tool_path", "C:\\tools\r\ninjected"), ("registration_id", "not-an-id"),
    ("github_access", "private"),
])
def test_unsafe_spec_is_rejected(field, value):
    with pytest.raises(ValueError):
        spec(**{field: value})


@pytest.mark.parametrize("field", ["python", "workspace"])
@pytest.mark.parametrize("component", ["%USERNAME%", "literal%"])
def test_scheduler_expansion_paths_rejected_at_construction(field, component):
    value = rf"C:\Tools\{component}\Scripts\python.exe" if field == "python" else rf"C:\Work\{component}"
    with pytest.raises(ValueError, match="percent"):
        spec(**{field: value})


def _legacy_expansion_xml(field):
    """Matching metadata/action from the pre-repair generator, not mere tampering."""
    valid = spec()
    values = json.loads(base64.b64decode(valid.encoded()))
    values[field] = (r"C:\Tools\%USERNAME%\Scripts\python.exe" if field == "python"
                     else r"C:\Work\%USERNAME%")
    encoded = base64.b64encode(json.dumps(
        values, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")).decode("ascii")
    tree = ET.fromstring(service.task_xml(valid))
    tree.find(f"{service._q('RegistrationInfo')}/{service._q('Description')}").text = service.SOURCE + ":" + encoded
    action = tree.find(f"{service._q('Actions')}/{service._q('Exec')}")
    action.find(service._q("Command" if field == "python" else "WorkingDirectory")).text = values[field]
    action.find(service._q("Arguments")).text = subprocess.list2cmdline(
        ["-I", "-m", "amplifier_web.windows_service", "--run", encoded])
    return ET.tostring(tree, encoding="unicode")


@pytest.mark.parametrize("field", ["python", "workspace"])
def test_scheduler_expansion_definition_rejected_at_adoption(field):
    with pytest.raises(service.TaskNotConfirmed, match="could not confirm"):
        service.owned_spec(_legacy_expansion_xml(field), SID)


@pytest.mark.parametrize("field", ["python", "workspace"])
@pytest.mark.parametrize("operation", ["install", "replace", "start", "stop", "restart", "uninstall"])
def test_scheduler_expansion_existing_task_refused_before_mutation(backend, field, operation):
    backend["xml"] = _legacy_expansion_xml(field)
    original = backend["xml"]
    with pytest.raises(service.TaskNotConfirmed, match="could not confirm"):
        if operation in {"install", "replace"}:
            service.install(spec().data_dir, replace=operation == "replace")
        elif operation == "uninstall":
            service.uninstall(spec().data_dir)
        else:
            service.command(operation, spec().data_dir)
    assert backend["calls"] == ["query"]
    assert backend["xml"] == original and not backend["backups"]


@pytest.mark.parametrize("field", ["python", "workspace"])
def test_scheduler_expansion_new_install_refused_before_scheduler_mutation(monkeypatch, field):
    from amplifier_web import host_dependencies, shared_state, windows_files
    # The read-only lookup found no task. Any later scheduler call is a mutation.
    monkeypatch.setattr(service, "_read", lambda: ({"exists": False}, None))
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_scheduler", lambda *a, **kw: pytest.fail("invalid launch must not reach scheduler"))
    monkeypatch.setattr(windows_files, "address", lambda path: PureWindowsPath(path))
    monkeypatch.setattr(shared_state, "shared_state_home", lambda: PureWindowsPath(spec().state_home))
    monkeypatch.setattr(host_dependencies, "tool_path", lambda: spec().tool_path)
    for name in service.LAUNCH_ROOTS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(service.sys, "executable",
                        r"C:\Tools\%USERNAME%\Scripts\python.exe" if field == "python" else spec().python)
    monkeypatch.setattr(service, "_background_python",
                        lambda home: str(PureWindowsPath(service.sys.executable).with_name("pythonw.exe")))
    workspace = r"C:\Work\%USERNAME%" if field == "workspace" else spec().workspace
    with pytest.raises(ValueError, match="percent"):
        service.install(spec().data_dir, workspace)


def test_scheduler_expansion_literal_percent_preserved_in_encoded_roots(backend):
    value = spec(data_dir=r"C:\Data\%USERNAME%\literal%", state_home=r"C:\State\%USERNAME%\literal%")
    xml = service.task_xml(value)
    assert service.owned_spec(xml, SID, value.data_dir) == value
    assert service.TaskSpec.decode(value.encoded()).data_dir == value.data_dir
    assert service.TaskSpec.decode(value.encoded()).state_home == value.state_home
    # The scheduler sees only base64, not environment expansion syntax.
    assert "%" not in value.arguments()
    backend["xml"] = xml
    assert service.managed(value.data_dir)
    assert backend["calls"] == ["query"]


@pytest.mark.parametrize("before,after", [
    ("InteractiveToken", "S4U"), ("LeastPrivilege", "HighestAvailable"),
    (f"<UserId>{SID}</UserId>", "<UserId>S-1-5-18</UserId>"),
    ("<Command>C:\\Owner tools\\Scripts\\python.exe</Command>", "<Command>C:\\evil.exe</Command>"),
    ("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", "<ExecutionTimeLimit>PT72H</ExecutionTimeLimit>"),
    ("<URI>\\AmplifierUnified-", "<URI>\\Other-"),
    ("<Source>" + service.SOURCE, "<Source>foreign"),
    ("</Actions>", "<Exec><Command>C:\\evil.exe</Command></Exec></Actions>"),
    ("</Triggers>", "<BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>"),
    ("<WorkingDirectory>", "<WorkingDirectory>C:\\extra"),
    ("--run ", "--other "),
])
def test_full_definition_tampering_is_not_owned(before, after):
    xml = service.task_xml(spec())
    assert before in xml
    with pytest.raises(service.TaskNotConfirmed, match="could not confirm"):
        service.owned_spec(xml.replace(before, after), SID)


def test_wrong_owner_data_root_malformed_and_doctype_refused():
    xml = service.task_xml(spec())
    for candidate, sid, root in [(xml, SID + "1", None), (xml, SID, r"C:\Other"),
                                  ("<Task>", SID, None), ("<!DOCTYPE x>" + xml, SID, None)]:
        with pytest.raises(service.WindowsServiceError):
            service.owned_spec(candidate, sid, root)


def test_scheduler_date_and_formatting_do_not_create_false_ownership_failure():
    tree = ET.fromstring(service.task_xml(spec()))
    info = tree.find(service._q("RegistrationInfo"))
    ET.SubElement(info, service._q("Date")).text = "2026-01-01T00:00:00"
    ET.indent(tree)
    assert service.owned_spec(ET.tostring(tree, encoding="unicode"), SID) == spec()


def test_scheduler_native_omitted_defaults_and_account_spelling_are_equivalent(monkeypatch):
    tree = ET.fromstring(service.task_xml(spec()))
    tree.find(f"{service._q('Triggers')}/{service._q('LogonTrigger')}/{service._q('UserId')}").text = "SYNTHETIC\\Owner"
    omitted = {"Enabled", "RunLevel", "StartWhenAvailable", "WakeToRun", "RunOnlyIfIdle",
               "RunOnlyIfNetworkAvailable", "AllowStartOnDemand", "Priority",
               "Hidden", "AllowHardTerminate"}
    for parent in tree.iter():
        for node in list(parent):
            if node.tag.split("}")[-1] in omitted:
                parent.remove(node)
    calls = []
    monkeypatch.setattr(service, "_lookup", lambda name: calls.append(name) or (SID, 1))
    assert service.owned_spec(ET.tostring(tree, encoding="unicode"), SID) == spec()
    assert calls == ["SYNTHETIC\\Owner"]
    # A name that Windows maps is never the renamed-computer case: no second lookup.
    for other in ((SID + "1", 1), (SID, 4), (SID, 3)):
        calls.clear()
        monkeypatch.setattr(service, "_lookup", lambda name, other=other: calls.append(name) or other)
        with pytest.raises(service.TaskNotConfirmed) as refused:
            service.owned_spec(ET.tostring(tree, encoding="unicode"), SID)
        assert calls == ["SYNTHETIC\\Owner"] and refused.value.retry is False


OTHER = "S-1-5-21-100-200-300-1002"
AUTHORITY = "S-1-5-21-100-200-300"


def _trigger_xml(text, change=None):
    """The generated definition with Task Scheduler's stored trigger user text."""
    tree = ET.fromstring(service.task_xml(spec()))
    tree.find(f"{service._q('Triggers')}/{service._q('LogonTrigger')}/{service._q('UserId')}").text = text
    if change:
        change(tree)
    return ET.tostring(tree, encoding="unicode")


def _windows_names(monkeypatch, table):
    """Windows' answers by name: (SID, type), None for "maps to nothing", or an error."""
    calls = []

    def lookup(name):
        calls.append(name)
        # Not a KeyError: the ownership check would turn that into a refusal.
        assert name in table, f"the rule must not look up {name!r}"
        answer = table[name]
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(service, "_lookup", lookup)
    return calls


def test_trigger_under_a_computer_name_that_no_longer_exists_is_the_same_account(monkeypatch):
    # Measured: after the computer's name changes, Task Scheduler still holds
    # OLDPC\Owner. Windows maps neither that name nor OLDPC, and maps Owner.
    calls = _windows_names(monkeypatch, {"OLDPC\\Owner": None, "OLDPC": None, "Owner": (SID, 1)})
    xml = _trigger_xml("OLDPC\\Owner")
    assert service.owned_spec(xml, SID) == spec()
    assert calls == ["OLDPC\\Owner", "OLDPC", "Owner"]
    # The same task is still another owner's task and another data folder's task.
    for sid, root in ((OTHER, None), (SID, r"C:\Other")):
        with pytest.raises(service.TaskNotConfirmed):
            service.owned_spec(xml, sid, root)


@pytest.mark.parametrize("text,table", [
    # Another account of that computer.
    ("OLDPC\\Other", {"OLDPC\\Other": None, "OLDPC": None, "Other": (OTHER, 1)}),
    # The authority still exists: its account was deleted or renamed. Not a computer rename.
    ("PC\\Former", {"PC\\Former": None, "PC": (AUTHORITY, 3)}),
    ("CORP\\Owner", {"CORP\\Owner": None, "CORP": ("S-1-5-21-9-9-9", 3)}),
    # The authority text names some other account or group today.
    ("Owner\\Owner", {"Owner\\Owner": None, "Owner": (SID, 1)}),
    ("Users\\Owner", {"Users\\Owner": None, "Users": ("S-1-5-32-545", 4)}),
    # The account part names nothing, a group, or this SID as a non-user type.
    ("OLDPC\\Gone", {"OLDPC\\Gone": None, "OLDPC": None, "Gone": None}),
    ("OLDPC\\Admins", {"OLDPC\\Admins": None, "OLDPC": None, "Admins": ("S-1-5-32-544", 4)}),
    ("OLDPC\\Owner", {"OLDPC\\Owner": None, "OLDPC": None, "Owner": (SID, 4)}),
    # Not `authority\account`.
    ("Owner", {"Owner": None}),
    ("\\Owner", {"\\Owner": None}),
    ("OLDPC\\", {"OLDPC\\": None}),
    ("A\\B\\Owner", {"A\\B\\Owner": None}),
    ("OLDPC\\Owner@corp", {"OLDPC\\Owner@corp": None}),
    ("OLD/PC\\Owner", {"OLD/PC\\Owner": None}),
    # SID text is compared as text and never looked up.
    (OTHER, {}), ("S-1-5-18", {}), ("S-1-x", {}),
    (None, {}), ("x" * 1025, {}),
])
def test_unmapped_trigger_name_is_accepted_for_nothing_but_a_vanished_authority(monkeypatch, text, table):
    calls = _windows_names(monkeypatch, table)
    with pytest.raises(service.TaskNotConfirmed, match="could not confirm") as refused:
        service.owned_spec(_trigger_xml(text), SID)
    assert refused.value.retry is False and refused.value.entry == service.task_name(SID)
    assert calls == list(table)  # Exactly these lookups, in this order.
    # The sentence can reach the owner's status text: no SID, name or path in it.
    assert SID not in str(refused.value) and str(refused.value) == str(service.TaskNotConfirmed("other"))


@pytest.mark.parametrize("table", [
    {"OLDPC\\Owner": service._LookupFailed("1789")},
    {"OLDPC\\Owner": None, "OLDPC": service._LookupFailed("1722")},
    {"OLDPC\\Owner": None, "OLDPC": None, "Owner": service._LookupFailed("1355")},
])
def test_a_lookup_that_windows_did_not_answer_is_neither_accepted_nor_called_a_changed_task(monkeypatch, table):
    calls = _windows_names(monkeypatch, table)
    with pytest.raises(service.TaskNotConfirmed, match="could not check the account") as refused:
        service.owned_spec(_trigger_xml("OLDPC\\Owner"), SID)
    assert refused.value.retry is True and refused.value.entry == service.task_name(SID)
    assert calls == list(table)
    assert isinstance(refused.value, service.WindowsServiceError)  # Existing callers still refuse.
    assert str(refused.value) == str(service.TaskNotConfirmed("other", retry=True))


def _child(tree, path):
    return tree.find("/".join(service._q(part) for part in path.split("/")))


@pytest.mark.parametrize("change", [
    lambda tree: setattr(_child(tree, "Actions/Exec/Command"), "text", r"C:\evil.exe"),
    lambda tree: setattr(_child(tree, "Actions/Exec/Arguments"), "text", "-c pass"),
    lambda tree: setattr(_child(tree, "Actions/Exec/WorkingDirectory"), "text", r"C:\Elsewhere"),
    lambda tree: ET.SubElement(ET.SubElement(_child(tree, "Actions"), service._q("Exec")),
                               service._q("Command")).__setattr__("text", r"C:\evil.exe"),
    lambda tree: setattr(_child(tree, "Principals/Principal/UserId"), "text", OTHER),
    lambda tree: setattr(_child(tree, "Principals/Principal/UserId"), "text", "OLDPC\\Owner"),
    lambda tree: setattr(_child(tree, "Principals/Principal/RunLevel"), "text", "HighestAvailable"),
    lambda tree: setattr(_child(tree, "Principals/Principal/LogonType"), "text", "S4U"),
    lambda tree: setattr(_child(tree, "RegistrationInfo/Author"), "text", "OLDPC\\Owner"),
    lambda tree: setattr(_child(tree, "RegistrationInfo/URI"), "text", "\\AmplifierUnified-" + OTHER),
    lambda tree: setattr(_child(tree, "Settings/ExecutionTimeLimit"), "text", "PT72H"),
    lambda tree: ET.SubElement(_child(tree, "Triggers"), service._q("BootTrigger")),
    lambda tree: ET.SubElement(_child(tree, "Triggers/LogonTrigger"), service._q("Delay")).__setattr__("text", "PT5M"),
], ids=["command", "arguments", "working-folder", "second-action", "principal-sid", "principal-name",
        "run-level", "logon-type", "author", "task-name", "setting", "second-trigger", "trigger-delay"])
def test_renamed_computer_changes_nothing_else_in_the_ownership_check(monkeypatch, change):
    _windows_names(monkeypatch, {"OLDPC\\Owner": None, "OLDPC": None, "Owner": (SID, 1)})
    assert service.owned_spec(_trigger_xml("OLDPC\\Owner"), SID) == spec()
    with pytest.raises(service.TaskNotConfirmed) as refused:
        service.owned_spec(_trigger_xml("OLDPC\\Owner", change), SID)
    assert refused.value.retry is False


@pytest.mark.parametrize("operation", ["install", "start", "stop", "restart", "uninstall"])
def test_every_operation_uses_its_own_task_after_the_computer_was_renamed(backend, monkeypatch, operation):
    _windows_names(monkeypatch, {"OLDPC\\Owner": None, "OLDPC": None, "Owner": (SID, 1)})
    backend["xml"] = original = _trigger_xml("OLDPC\\Owner")
    if operation == "install":
        # The definition is current: no new registration, the stored name stays.
        assert service.install(spec().data_dir)["status"] == "current"
        assert backend["calls"] == ["query", "start"] and backend["xml"] == original
    elif operation == "uninstall":
        service.uninstall(spec().data_dir)
        assert backend["calls"] == ["query", "remove"] and backend["xml"] is None
    else:
        service.command(operation, spec().data_dir)
        assert backend["calls"][0] == "query" and backend["xml"] == original
    assert not backend["backups"]


def _fake_lookup_api(monkeypatch, answers, convert=None):
    """Stand in for advapi32!LookupAccountNameW: one scripted result for each call."""
    import ctypes
    from amplifier_web import windows_files
    state = {"error": 0, "calls": 0}

    def lookup(system, name, sid, size, domain, domain_size, use):
        state["calls"] += 1
        if state["calls"] > len(answers):
            # Counted, not raised: the lookup turns every exception into a failed lookup.
            state["error"] = 5
            return 0
        result, error, sid_size, kind, *rest = answers[state["calls"] - 1]
        state["error"] = error
        size._obj.value, domain_size._obj.value, use._obj.value = sid_size, (rest[0] if rest else 16), kind
        return result

    def sid_text(pointer):
        if convert is not None:
            raise convert
        return SID
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: SimpleNamespace(LookupAccountNameW=lookup), raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda value: state.update(error=value), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: state["error"], raising=False)
    monkeypatch.setattr(windows_files, "_API", lambda: SimpleNamespace(sid_text=sid_text))
    return state


@pytest.mark.parametrize("answers,expected", [
    ([(0, 1332, 0, 0)], None),                               # Windows: the name maps to nothing.
    ([(0, 122, 28, 0), (1, 0, 28, 1)], (SID, 1)),             # A user account.
    ([(0, 122, 28, 0), (1, 0, 28, 3)], (SID, 3)),             # A domain: mapped, and not a user.
    ([(0, 122, 28, 0), (0, 1332, 28, 0)], "failed"),          # Vanished between the two calls.
    ([(0, 122, 28, 0), (0, 5, 28, 0)], "failed"),
    ([(0, 1789, 0, 0)], "failed"), ([(0, 1722, 0, 0)], "failed"), ([(0, 0, 0, 0)], "failed"),
    ([(1, 1332, 0, 0)], "failed"), ([(1, 0, 28, 1)], "failed"),  # No buffers, yet "success".
    ([(0, 122, 0, 0)], "failed"), ([(0, 122, 70000, 0)], "failed"),
    ([(0, 122, 28, 0, 40000)], "failed"),                    # An oversized authority name.
])
def test_lookup_reports_no_such_name_only_for_windows_own_answer(monkeypatch, answers, expected):
    state = _fake_lookup_api(monkeypatch, answers)
    if expected == "failed":
        with pytest.raises(service._LookupFailed):
            service._lookup("OLDPC\\Owner")
    else:
        assert service._lookup("OLDPC\\Owner") == expected
    assert state["calls"] == len(answers)


@pytest.mark.parametrize("problem", [OSError("invalid SID"), RuntimeError("not native Win64"),
                                     ValueError("bad SID text"), TypeError("bad pointer")])
def test_lookup_with_a_sid_that_windows_cannot_convert_is_a_failed_lookup(monkeypatch, problem):
    state = _fake_lookup_api(monkeypatch, [(0, 122, 28, 0), (1, 0, 28, 1)], convert=problem)
    with pytest.raises(service._LookupFailed):
        service._lookup("OLDPC\\Owner")
    assert state["calls"] == 2
    # The person is asked to try again, not to delete the entry.
    state["calls"] = 0
    with pytest.raises(service.TaskNotConfirmed) as refused:
        service.owned_spec(_trigger_xml("OLDPC\\Owner"), SID)
    assert refused.value.retry is True
    # For this reason: the same two calls and the same conversion, not a call beyond the script.
    assert state["calls"] == 2
    assert isinstance(refused.value.__cause__, service._LookupFailed)
    assert refused.value.__cause__.__cause__ is problem


def test_the_tasks_own_action_refuses_a_task_that_is_not_confirmed_before_any_effect(monkeypatch):
    # The launcher: Task Scheduler started this action, and the task is not the app's own.
    value = spec(supervised=True)
    before = dict(os.environ)
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    # The registered definition is this launch's own, except for the trigger's user.
    tree = ET.fromstring(service.task_xml(value))
    tree.find(f"{service._q('Triggers')}/{service._q('LogonTrigger')}/{service._q('UserId')}").text = "PC\\Other"
    registered = ET.tostring(tree, encoding="unicode")
    operations = []

    def scheduler(op, sid, **kw):
        operations.append(op)
        return {"exists": True, "xml": registered, "state": 4, "lastResult": 0, "instances": 1}
    monkeypatch.setattr(service, "_scheduler", scheduler)
    calls = _windows_names(monkeypatch, {"PC\\Other": (OTHER, 1)})
    monkeypatch.setattr(os, "chdir", lambda path: pytest.fail("no effect before the task is confirmed"))
    with pytest.raises(service.TaskNotConfirmed) as refused:
        service._run(value.encoded())
    assert refused.value.entry == service.task_name(SID) and dict(os.environ) == before
    # The task was read once and nothing was asked of Task Scheduler after that.
    assert operations == ["query"]
    # Refused for the trigger's user, and for nothing else in the definition.
    assert calls == ["PC\\Other"] and refused.value.retry is False
    assert str(refused.value.__cause__) == "Task trigger belongs to another user."


def test_lookup_without_the_windows_library_is_a_failed_lookup(monkeypatch):
    import ctypes

    problem, loads = OSError("advapi32 did not load"), []

    def missing(*args, **kwargs):
        loads.append(args)
        raise problem
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", missing, raising=False)
    with pytest.raises(service._LookupFailed) as failed:
        service._lookup("OLDPC\\Owner")
    # The stand-in ran, and it is the reason.
    assert loads == [("advapi32",)] and failed.value.__cause__ is problem
    with pytest.raises(service.TaskNotConfirmed) as refused:
        service.owned_spec(_trigger_xml("OLDPC\\Owner"), SID)
    assert refused.value.retry is True and len(loads) == 2
    assert refused.value.__cause__.__cause__ is problem


@pytest.mark.parametrize("sid", ["", "x", "S-1-5-18", None, "OLDPC\\Owner"])
def test_an_owner_that_is_no_user_sid_is_refused_before_the_task_is_read(monkeypatch, sid):
    monkeypatch.setattr(service, "_lookup", lambda name: pytest.fail("no lookup for an invalid owner"))
    with pytest.raises(service.WindowsServiceError, match="owner user SID") as refused:
        service.owned_spec(_trigger_xml("OLDPC\\Owner"), sid)
    assert not isinstance(refused.value, service.TaskNotConfirmed)  # No task name exists for this owner.


@pytest.mark.parametrize("answer,retry", [
    ({"PC\\Owner": service._LookupFailed("1789")}, True), ({"PC\\Owner": (OTHER, 1)}, False)])
def test_a_task_that_is_not_confirmed_after_its_registration_is_not_started(backend, monkeypatch, answer, retry):
    # `install` registers first and checks the stored definition after that.
    _windows_names(monkeypatch, answer)
    scheduler = service._scheduler

    def stores_a_name(op, sid, *, previous=None, xml=None):
        result = scheduler(op, sid, previous=previous, xml=xml)
        if op == "create":
            backend["xml"] = result["xml"] = _trigger_xml("PC\\Owner")
        return result
    monkeypatch.setattr(service, "_scheduler", stores_a_name)
    with pytest.raises(service.TaskNotConfirmed) as refused:
        service.install(spec().data_dir)
    assert backend["calls"] == ["query", "create"] and refused.value.retry is retry
    # The task WAS changed here: the sentence must not say otherwise.
    for claim in ("did not use or change", "nothing was changed", "not changed"):
        assert claim not in str(refused.value)


def test_lookup_off_windows_is_a_failed_lookup_not_an_unknown_name(monkeypatch):
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="linux"))
    with pytest.raises(service._LookupFailed):
        service._lookup("OLDPC\\Owner")
    with pytest.raises(service.TaskNotConfirmed) as refused:
        service.owned_spec(_trigger_xml("OLDPC\\Owner"), SID)
    assert refused.value.retry is True


@pytest.mark.skipif(os.name != "nt", reason="Read-only native Windows account lookups required")
def test_native_lookup_answers_for_this_account_an_authority_and_unknown_names():
    import ctypes
    from ctypes import wintypes
    sid = service._owner()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi.LookupAccountSidW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR,
                                        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
                                        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    pointer = ctypes.c_void_p()
    assert advapi.ConvertStringSidToSidW(sid, ctypes.byref(pointer))
    try:
        name, authority = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(512)
        sizes = wintypes.DWORD(512), wintypes.DWORD(512)
        assert advapi.LookupAccountSidW(None, pointer, name, ctypes.byref(sizes[0]), authority,
                                        ctypes.byref(sizes[1]), ctypes.byref(wintypes.DWORD()))
    finally:
        kernel.LocalFree(pointer)
    qualified = authority.value + "\\" + name.value
    missing = "nosuch" + uuid.uuid4().hex[:12]
    # The text that Task Scheduler stores, and the same account in another case.
    assert service._lookup(qualified) == (sid, 1) == service._lookup(qualified.swapcase())
    # An authority alone maps, and not to a user: rule 3 then refuses.
    mapped = service._lookup(authority.value)
    assert mapped is not None and mapped[1] != 1 and sid.startswith(mapped[0] + "-")
    assert service._lookup("BUILTIN\\Administrators") == ("S-1-5-32-544", 4)
    # Windows' own "maps to nothing": an unknown authority, with and without an account.
    for unknown in (missing, missing + "\\" + name.value, authority.value + "\\" + missing):
        assert service._lookup(unknown) is None
    service._same_account(qualified, sid)
    for refused in (missing + "\\" + missing, authority.value + "\\" + missing, "BUILTIN\\Administrators"):
        with pytest.raises(ValueError):
            service._same_account(refused, sid)


def test_scheduler_default_normalization_does_not_accept_unsafe_or_unknown_settings():
    xml = service.task_xml(spec())
    for before, after in (
        ("<Enabled>true</Enabled>", "<Enabled>false</Enabled>"),
        ("<Priority>7</Priority>", "<Priority>4</Priority>"),
        ("<RunLevel>LeastPrivilege</RunLevel>", "<RunLevel>HighestAvailable</RunLevel>"),
        ("</Settings>", "<UnknownSecuritySetting>true</UnknownSecuritySetting></Settings>"),
        ("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", ""),
    ):
        with pytest.raises(service.WindowsServiceError):
            service.owned_spec(xml.replace(before, after), SID)


def test_install_registration_is_separate_from_health_and_rerun_reuses(backend):
    result = service.install(spec().data_dir, spec().workspace)
    assert result["status"] == "installed"
    assert result["healthy"] is False and result["processVerified"] is False
    assert backend["calls"] == ["query", "create", "start"]
    original = backend["xml"]
    backend["calls"].clear()
    assert service.install(spec().data_dir, spec().workspace)["status"] == "current"
    assert backend["calls"] == ["query", "start"]
    assert backend["xml"] == original and not backend["backups"]


def test_owned_changed_roots_require_replace_and_private_backup_first(backend):
    service.install(spec().data_dir)
    original = backend["xml"]
    backend["calls"].clear()
    with pytest.raises(service.WindowsServiceError, match="--replace"):
        service.install(r"C:\Changed data")
    assert backend["calls"] == ["query"] and backend["xml"] == original
    assert not backend["backups"]
    result = service.install(r"C:\Changed data", replace=True)
    assert result["status"] == "replaced" and result["backup"] == r"C:\private\task-backup.xml"
    assert backend["backups"] == [(spec(), original)]
    assert service.owned_spec(backend["xml"], SID).data_dir == r"C:\Changed data"


@pytest.mark.parametrize("operation", ["install", "replace", "start", "stop", "restart", "uninstall"])
def test_foreign_or_tampered_task_is_never_stopped_or_overwritten(backend, operation):
    backend["xml"] = service.task_xml(spec()).replace("InteractiveToken", "Password")
    with pytest.raises(service.TaskNotConfirmed, match="could not confirm"):
        if operation in {"install", "replace"}:
            service.install(spec().data_dir, replace=operation == "replace")
        elif operation == "uninstall":
            service.uninstall(spec().data_dir)
        else:
            service.command(operation, spec().data_dir)
    assert backend["calls"] == ["query"] and not backend["backups"]


def test_failed_backup_prevents_stop_or_registration(backend, monkeypatch):
    service.install(spec().data_dir)
    backend["calls"].clear()
    def fail(*args):
        raise PermissionError("unsafe private backup directory")
    monkeypatch.setattr(service, "_backup", fail)
    with pytest.raises(PermissionError):
        service.install(r"C:\Changed data", replace=True)
    assert backend["calls"] == ["query"]


def test_status_and_managed_are_passive_and_logs_are_truthful(backend):
    assert service.task_state()["state"] == "not configured"
    assert not service.managed()
    service.install(spec().data_dir)
    backend["calls"].clear()
    assert service.managed(spec().data_dir)
    assert not service.managed(r"C:\Other")
    state = service.command("status", spec().data_dir)
    assert state["state"] == "running" and not state["healthy"]
    assert not state["processVerified"] and state["logsAvailable"]
    with pytest.raises(service.WindowsServiceError, match="recorded yet"):
        service.command("logs", spec().data_dir)
    assert set(backend["calls"]) == {"query"}


def test_command_restart_stop_remove_only_exact_owned_definition(backend):
    service.uninstall(spec().data_dir)
    assert backend["calls"] == ["query"]
    service.install(spec().data_dir)
    backend["calls"].clear()
    service.command("restart", spec().data_dir)
    service.uninstall(spec().data_dir)
    assert backend["calls"] == ["query", "request_stop", "query", "start",
                                "query", "request_stop", "query", "remove"]
    assert backend["xml"] is None


def test_uninstall_names_each_step_before_it_runs_so_a_failure_can_be_reported(backend, monkeypatch):
    steps = []
    def progress(name):
        steps.append((name, list(backend["calls"])))
    # No task: one read, nothing to stop or remove.
    service.uninstall(spec().data_dir, progress=progress)
    assert steps == [("task-read", [])]
    service.install(spec().data_dir)
    backend["calls"].clear()
    steps.clear()
    service.uninstall(spec().data_dir, progress=progress)
    assert steps == [("task-read", []), ("stop", ["query"]),
                     ("task-remove", ["query", "request_stop", "query"])]
    # A stop that fails is named "stop", and the task is still registered.
    service.install(spec().data_dir)
    steps.clear()
    def refuse(*args, **kwargs):
        raise service.WindowsServiceError("Task still has a running instance; no force-stop attempted.")
    monkeypatch.setattr(service, "_stop", refuse)
    with pytest.raises(service.WindowsServiceError):
        service.uninstall(spec().data_dir, progress=progress)
    assert [name for name, _ in steps] == ["task-read", "stop"] and backend["xml"] is not None


def test_wrong_root_and_unknown_command_do_not_mutate(backend):
    service.install(spec().data_dir)
    backend["calls"].clear()
    with pytest.raises(service.WindowsServiceError):
        service.command("stop", r"C:\Other")
    with pytest.raises(ValueError):
        service.command("kill-all")
    assert backend["calls"] == ["query"]


def test_current_process_never_uses_environment_or_engine_pid_as_proof(monkeypatch):
    monkeypatch.setenv("AMPLIFIER_UNIFIED_TASK", "anything")
    assert service.current_process_is_managed(spec().data_dir) is False
    with pytest.raises(service.WindowsServiceError, match="correlation"):
        service.managed_restart_command()


def test_bridge_uses_static_encoded_script_and_json_stdin_not_interpolation(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    xml = service.task_xml(spec(workspace=r"C:\Work\café ' $() & 项目"))
    value = {"exists": True, "xml": xml, "state": 3, "instances": 0}
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(value).encode(),
                               stderr=b"amplifier-scheduler:serialized\nprivate child stderr\n")
    monkeypatch.setattr(service.subprocess, "run", run)
    assert service._scheduler("create", SID, xml=xml) == value
    argv, kwargs = calls[0]
    assert base64.b64decode(argv[-1]).decode("utf-16-le") == service._SCRIPT
    assert xml not in " ".join(argv)
    assert json.loads(kwargs["input"])["xml"] == xml
    assert kwargs["shell"] is False and kwargs["timeout"] == 20
    assert kwargs["capture_output"] is True and kwargs["check"] is False
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert "-NoProfile" in argv and "-NonInteractive" in argv
    assert "RegisterTask($p.name, $p.xml, 2, $p.sid, $null, 3, $null)" in service._SCRIPT
    assert "$task.Xml -cne $p.previous" in service._SCRIPT
    assert capsys.readouterr() == ("", "")


def test_scheduler_script_progress_is_fixed_guarded_stderr_at_existing_boundaries():
    stages = (
        "entered", "streams-ready", "input-read", "utility-loaded", "input-decoded", "owner-verified",
        "com-created", "connected", "folder-read", "task-read", "xml-read", "state-read",
        "last-result-read", "instances-read", "snapshot-complete", "serialized",
    )
    lines = [line.strip() for line in service._SCRIPT.splitlines() if "Error.WriteLine" in line]
    assert lines == [
        "try { [Console]::Error.WriteLine('amplifier-scheduler:" + stage + "') } catch {}"
        for stage in stages
    ]
    # A marker means only its preceding step completed. In particular, neither
    # COM construction nor Connect nor snapshot field reads mean JSON was sent.
    boundaries = (
        "amplifier-scheduler:entered", "[Console]::InputEncoding =",
        "[Console]::OutputEncoding =", "amplifier-scheduler:streams-ready",
        "$request = [Console]::In.ReadToEnd()", "amplifier-scheduler:input-read",
        "Microsoft.PowerShell.Core\\Import-Module", "amplifier-scheduler:utility-loaded",
        "$p = $request | Microsoft.PowerShell.Utility\\ConvertFrom-Json",
        "amplifier-scheduler:input-decoded", "throw 'Owner SID mismatch'",
        "amplifier-scheduler:owner-verified", "Microsoft.PowerShell.Utility\\New-Object -ComObject 'Schedule.Service'",
        "amplifier-scheduler:com-created", "$scheduler.Connect()",
        "amplifier-scheduler:connected", "$scheduler.GetFolder('\\')",
        "amplifier-scheduler:folder-read", "$folder.GetTask($p.name)",
        "amplifier-scheduler:task-read", "$xml = $task.Xml",
        "amplifier-scheduler:xml-read", "if ($xml.Length -gt 131072)",
        "$taskState = [int]$task.State", "amplifier-scheduler:state-read",
        "$lastResult = [long]$task.LastTaskResult", "amplifier-scheduler:last-result-read",
        "$instanceCount = [int]($task.GetInstances(0).Count)", "amplifier-scheduler:instances-read",
        "amplifier-scheduler:snapshot-complete", "$snapshot | Microsoft.PowerShell.Utility\\ConvertTo-Json -Compress",
        "amplifier-scheduler:serialized",
    )
    positions = [service._SCRIPT.index(boundary) for boundary in boundaries]
    assert positions == sorted(positions)
    assert "$snapshot = @{exists=$true; xml=$xml; state=$taskState;\n" in service._SCRIPT
    assert "lastResult=$lastResult; instances=$instanceCount}" in service._SCRIPT
    # Each snapshot field is still read once, after the unchanged XML bound.
    snapshot = service._SCRIPT.split("$xml = $task.Xml", 1)[1]
    for expression in ("$task.State", "$task.LastTaskResult", "$task.GetInstances(0).Count"):
        assert snapshot.count(expression) == 1
    capture = "\r\n".join("amplifier-scheduler:" + stage for stage in stages) + "\r\n"
    assert service._scheduler_progress(capture) == stages


def test_scheduler_imports_only_its_own_utility_manifest_without_path_search_or_environment_changes():
    assert (r'$null = Microsoft.PowerShell.Core\Import-Module -Name '
            r'"$PSHOME\Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1" '
            '-ErrorAction Stop') in service._SCRIPT
    assert service._SCRIPT.count("Import-Module") == 1
    for command in ("ConvertFrom-Json", "ConvertTo-Json", "New-Object"):
        assert service._SCRIPT.count(command) == 1
        assert "Microsoft.PowerShell.Utility\\" + command in service._SCRIPT
    assert "$Env:" not in service._SCRIPT and "$env:" not in service._SCRIPT
    assert "PSModuleAutoLoadingPreference" not in service._SCRIPT


@pytest.mark.parametrize("hresult", [-2147024894, -2147467259, 0, 2147483647])
def test_scheduler_import_failure_receipt_is_fixed_json_without_utility_dependency(hresult):
    failure = service._SCRIPT.rsplit("} catch {", 1)[1].strip()
    prefix = ('{"error":"Task Scheduler operation failed; policy, identity or definition '
              'needs attention","hresult":')
    assert failure == (
        '# This closed receipt must also work when the Utility import failed.\n'
        '    # Never resolve its serializer again or include localized/private errors.\n'
        '    $hresult = ([int]$_.Exception.HResult).ToString([Globalization.CultureInfo]::InvariantCulture)\n'
        "    [Console]::Out.WriteLine('" + prefix + "' + $hresult + '}')\n"
        '    exit 1\n}'
    )
    assert json.loads(prefix + str(hresult) + "}") == {
        "error": "Task Scheduler operation failed; policy, identity or definition needs attention",
        "hresult": hresult,
    }


@pytest.mark.parametrize("as_text", [False, True])
def test_scheduler_progress_projects_only_complete_allowed_lines(as_text):
    raw = (
        b"private path C:\\Owner and SID S-1-5-21-100\n"
        b"amplifier-scheduler:entered\r\n"
        b"amplifier-scheduler:entered\n"
        b"amplifier-scheduler:input-decoded\n"
        b"amplifier-scheduler:private-secret\n"
        b"prefix amplifier-scheduler:owner-verified\n"
        b"amplifier-scheduler:com-created private suffix\n"
        b"amplifier-scheduler:connected\r\n"
        b"amplifier-scheduler:folder-read"
    )
    assert service._scheduler_progress(raw.decode() if as_text else raw) == (
        "entered", "input-decoded", "connected")


@pytest.mark.parametrize("raw", [None, False, 1, [], {}, bytearray(b"amplifier-scheduler:entered\n")])
def test_scheduler_progress_rejects_other_capture_types(raw):
    assert service._scheduler_progress(raw) == ()


def test_scheduler_progress_bounds_work_and_deduplicates_fixed_stages():
    line = b"amplifier-scheduler:entered\n"
    assert service._scheduler_progress(line * 1000) == ("entered",)
    assert service._scheduler_progress(b"x" * 4096 + b"\n" + line) == ()
    # Truncation must not turn a marker with a private suffix into a valid line.
    marker = b"amplifier-scheduler:connected"
    raw = b"x" * (4096 - len(marker) - 1) + b"\n" + marker + b" private suffix\n"
    assert service._scheduler_progress(raw) == ()


def test_scheduler_timeout_retains_only_fixed_progress_without_retry(monkeypatch, capsys):
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: "fixed-system-powershell")
    calls = []
    problem = subprocess.TimeoutExpired(
        ["private argument"], 20, output=b"private output",
        stderr=(b"amplifier-scheduler:entered\r\n"
                b"amplifier-scheduler:input-decoded\r\n"
                b"amplifier-scheduler:owner-verified\r\n"
                b"amplifier-scheduler:com-created\r\n"
                b"private error/path/SID/task/XML\n"
                b"amplifier-scheduler:connected"))
    def run(argv, **options):
        calls.append((argv, options))
        raise problem
    monkeypatch.setattr(service.subprocess, "run", run)
    with pytest.raises(service.WindowsServiceError) as caught:
        service._scheduler("query", SID)
    error = caught.value
    assert error.__cause__ is problem
    assert str(error) == "Task Scheduler timed out; the outcome may be unknown. Read status before any retry."
    assert error._scheduler_progress == ("entered", "input-decoded", "owner-verified", "com-created")
    assert error._task_definition_detail == service._TASK_DEFINITION_CODES["scheduler-timeout"]
    assert len(calls) == 1 and calls[0][1]["timeout"] == 20
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("stdout,returncode", [(b"not-json", 0), (b'{"error":"private"}', 1),
                                              (b'{"exists":1}', 0)])
def test_scheduler_failed_receipts_retain_fixed_progress(monkeypatch, stdout, returncode):
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: "fixed-system-powershell")
    monkeypatch.setattr(service.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=returncode, stdout=stdout,
        stderr=b"amplifier-scheduler:serialized\nprivate error/path/SID/task/XML\n"))
    with pytest.raises(service.WindowsServiceError) as caught:
        service._scheduler("query", SID)
    assert caught.value._scheduler_progress == ("serialized",)


def test_scheduler_optional_progress_failure_preserves_refusal(monkeypatch):
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: "fixed-system-powershell")
    problem = subprocess.TimeoutExpired(["private argument"], 20, stderr=b"private stderr")
    def refuse(*args, **kwargs):
        raise problem
    def unavailable(stderr):
        raise ValueError("optional projection unavailable")
    monkeypatch.setattr(service.subprocess, "run", refuse)
    monkeypatch.setattr(service, "_scheduler_progress", unavailable)
    with pytest.raises(service.WindowsServiceError, match="outcome may be unknown") as caught:
        service._scheduler("query", SID)
    assert caught.value.__cause__ is problem
    assert not hasattr(caught.value, "_scheduler_progress")


@pytest.mark.parametrize("response", [
    SimpleNamespace(returncode=1, stdout=b'{"error":"denied"}'),
    SimpleNamespace(returncode=0, stdout=b"not JSON"),
    SimpleNamespace(returncode=0, stdout=b'{"exists":1}'),
])
def test_bridge_policy_and_invalid_receipts_are_not_success(monkeypatch, response):
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: r"C:\Windows\powershell.exe")
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **kw: response)
    with pytest.raises(service.WindowsServiceError):
        service._scheduler("query", SID)


def test_timeout_is_unknown_not_automatic_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: r"C:\Windows\powershell.exe")
    def run(*a, **kw):
        calls.append(a)
        raise subprocess.TimeoutExpired(a[0], 20)
    monkeypatch.setattr(service.subprocess, "run", run)
    with pytest.raises(service.WindowsServiceError, match="unknown"):
        service._scheduler("start", SID, previous=service.task_xml(spec()))
    assert len(calls) == 1


@pytest.mark.parametrize("expected", [None, {"registration": "a" * 32, "run": "b" * 32}])
def test_stop_passes_the_exact_expected_run_and_timeout(backend, monkeypatch, expected):
    from amplifier_web import windows_task_runtime
    value = spec()
    backend["xml"], backend["running"] = service.task_xml(value), True
    calls = []

    def request_stop(installed, **kwargs):
        calls.append((installed, kwargs))
        backend["running"] = False

    monkeypatch.setattr(windows_task_runtime, "request_stop", request_stop)
    stopped = service._stop({"xml": backend["xml"], "instances": 1}, value, timeout=17, expected=expected)
    assert stopped["instances"] == 0
    assert calls == [(value, {"timeout": 17, "expected": expected})]
    assert calls[0][1]["expected"] is expected


@pytest.mark.parametrize("exists", [False, True])
def test_retire_transport_preserves_name_and_previous_and_requires_absence(monkeypatch, exists):
    calls = []
    name = "AmplifierUnifiedLauncher-" + SID
    previous = "<exact-helper-definition/>"
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_powershell", lambda: r"C:\Windows\powershell.exe")

    def run(argv, **kwargs):
        calls.append(json.loads(kwargs["input"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"exists": exists}).encode())

    monkeypatch.setattr(service.subprocess, "run", run)
    if exists:
        with pytest.raises(service.WindowsServiceError, match="did not confirm"):
            service._scheduler("retire", SID, previous=previous, name=name)
    else:
        assert service._scheduler("retire", SID, previous=previous, name=name) == {"exists": False}
    assert calls == [{"op": "retire", "sid": SID, "name": name, "previous": previous, "xml": None}]
    # The static COM branch shares the exact-XML guard, not the no-instances guard.
    assert "elseif ($null -eq $task -or $task.Xml -cne $p.previous)" in service._SCRIPT
    assert "if ($p.op -in @('remove', 'replace'))" in service._SCRIPT
    assert "'retire' { $folder.DeleteTask($p.name, 0); $task = $null }" in service._SCRIPT


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("outcome", [True, False, "error"])
def test_uninstall_removes_helper_after_main_removal_best_effort(backend, monkeypatch, present, outcome):
    from amplifier_web import windows_launcher_task
    if present:
        service.install(spec().data_dir)
    backend["calls"].clear()
    calls = []

    def remove_task(home):
        assert backend["xml"] is None
        calls.append((home, list(backend["calls"])))
        if outcome == "error":
            raise OSError("helper cleanup failed")
        return outcome

    monkeypatch.setattr(windows_launcher_task, "remove_task", remove_task)
    service.uninstall(spec().data_dir)
    assert calls == [(spec().data_dir, ["query", "request_stop", "query", "remove"] if present else ["query"])]


def test_uninstall_does_not_touch_helper_if_main_removal_fails(backend, monkeypatch):
    from amplifier_web import windows_launcher_task
    service.install(spec().data_dir)
    original = service._scheduler

    def refuse(op, sid, **kwargs):
        if op == "remove":
            raise service.WindowsServiceError("main removal failed")
        return original(op, sid, **kwargs)

    monkeypatch.setattr(service, "_scheduler", refuse)
    monkeypatch.setattr(windows_launcher_task, "remove_task",
                        lambda *a: pytest.fail("the main task must be removed first"))
    with pytest.raises(service.WindowsServiceError, match="main removal failed"):
        service.uninstall(spec().data_dir)


def test_wrong_platform_refuses_before_any_subprocess(monkeypatch):
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **kw: pytest.fail("no service mutation"))
    with pytest.raises(service.WindowsServiceError, match="native Windows"):
        service._scheduler("query", SID)


def test_action_enters_existing_cli_in_same_process_with_exact_environment(backend, monkeypatch):
    from amplifier_web import cli, host_dependencies, windows_task_runtime
    monkeypatch.setattr(service, "_require_python", lambda: None)
    service.install(spec().data_dir)
    calls = []
    monkeypatch.setattr(service.os, "chdir", lambda path: calls.append(("cwd", path)))
    for name in ("PATH", "AMPLIFIER_SESSION_STATE_HOME", "AMPLIFIER_GITHUB_ACCESS"):
        monkeypatch.setenv(name, "prior")
    monkeypatch.setattr(service.sys, "argv", [])
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    monkeypatch.setattr(service.Path, "samefile", lambda *a: True)
    monkeypatch.setattr(cli, "_parse", lambda: "parsed")
    class Runner:
        exit_code = 0
        def __init__(self, value):
            assert value == spec()
        def phase(self, phase):
            calls.append(("phase", phase))
        def stop_requested(self):
            return False
    monkeypatch.setattr(windows_task_runtime, "Runner", Runner)
    @contextmanager
    def private_log(spec):
        import io
        yield io.StringIO()
    monkeypatch.setattr(windows_task_runtime, "PrivateLog", private_log)
    monkeypatch.setattr(cli, "_serve", lambda *a, **kw: calls.append(("serve", a[0], str(a[1]))))
    service._run(spec().encoded())
    assert service.sys.argv == [spec().python, "--no-open", "--data-dir", spec().data_dir,
                                "--workspace", spec().workspace, "serve"]
    assert os.environ["AMPLIFIER_SESSION_STATE_HOME"] == spec().state_home
    assert os.environ["PATH"] == spec().tool_path
    assert calls == [("cwd", spec().workspace), ("serve", "parsed", spec().data_dir),
                     ("phase", "stopped")]


def test_action_refuses_mismatched_registered_definition(backend, monkeypatch):
    monkeypatch.setattr(service, "_require_python", lambda: None)
    service.install(spec().data_dir)
    with pytest.raises(service.WindowsServiceError, match="does not match"):
        service._run(replace(spec(), workspace=r"C:\Other").encoded())


def test_leaf_whitespace_and_duplicate_actions_cannot_hide_definition_change():
    xml = service.task_xml(spec())
    for changed in (xml.replace("<Command>", "<Command> "),
                    xml.replace("</Arguments>", " </Arguments>"),
                    xml.replace("</Actions>", "<Exec /></Actions>")):
        with pytest.raises(service.WindowsServiceError):
            service.owned_spec(changed, SID)


def test_action_command_line_has_finite_native_budget():
    oversized = spec(tool_path="x" * 16384, workspace="C:\\" + "项" * 16000)
    with pytest.raises(ValueError, match="command-line budget"):
        service.task_xml(oversized)


def test_private_backup_uses_existing_pinned_no_replace_api(monkeypatch):
    from amplifier_web import windows_files
    calls = []
    monkeypatch.setattr(windows_files, "address", lambda value: PureWindowsPath(value))
    class Pinned:
        def publish_private(self, name, content):
            calls.append(("publish", name, content))
    @contextmanager
    def directory(path, **kwargs):
        calls.append(("pin", path, kwargs))
        yield Pinned()
    monkeypatch.setattr(windows_files, "directory", directory)
    xml = service.task_xml(spec())
    result = service._backup(spec(), xml)
    assert calls[0] == ("pin", PureWindowsPath(spec().data_dir) / "config/services",
                        {"owned_root": PureWindowsPath(spec().data_dir), "create": True})
    assert calls[1][0] == "publish" and calls[1][2] == xml.encode("utf-8")
    assert PureWindowsPath(result).name == calls[1][1]


def test_new_spec_freezes_lexical_paths_and_keeps_anonymous_choice(monkeypatch):
    from amplifier_web import host_dependencies, shared_state, windows_files
    monkeypatch.setattr(service.sys, "executable", spec().python)
    monkeypatch.setattr(service, "_background_python", lambda home: spec().python)
    monkeypatch.setattr(service.sys, "version_info", (3, 13))
    monkeypatch.setattr(service.sysconfig, "get_config_var", lambda key: None)
    monkeypatch.setattr(windows_files, "address", lambda path: PureWindowsPath(path))
    monkeypatch.setattr(shared_state, "shared_state_home", lambda: PureWindowsPath(spec().state_home))
    monkeypatch.setattr(host_dependencies, "tool_path", lambda: spec().tool_path)
    monkeypatch.delenv("AMPLIFIER_GITHUB_ACCESS", raising=False)
    for name in service.LAUNCH_ROOTS:
        monkeypatch.delenv(name, raising=False)
    previous = spec(github_access="anonymous")
    result = service._new_spec(spec().data_dir, spec().workspace, SID, previous)
    assert result == replace(previous, supervised=True)
    monkeypatch.setenv("AMPLIFIER_GITHUB_ACCESS", "auto")
    assert service._new_spec(spec().data_dir, spec().workspace, SID, previous).github_access == "auto"
    monkeypatch.setattr(service.sys, "version_info", (3, 14))
    with pytest.raises(service.WindowsServiceError, match="3.13"):
        service._new_spec(spec().data_dir, spec().workspace, SID, previous)


def test_new_background_host_uses_installed_windowless_sibling(tmp_path, monkeypatch):
    python = tmp_path / "python.exe"
    python.touch()
    monkeypatch.setattr(service.sys, "executable", str(python))
    with pytest.raises(service.WindowsServiceError, match="windowless"):
        service._background_python()
    windowless = tmp_path / "pythonw.exe"
    windowless.touch()
    assert service._background_python() == str(windowless)
    monkeypatch.setattr(service.sys, "executable", str(windowless))
    assert service._background_python() == str(windowless)
    value = spec(python=r"C:\Owner tools\Scripts\pythonw.exe")
    assert service.owned_spec(service.task_xml(value), SID) == value
    # Older console definitions remain inspectable, not silently rewritten.
    assert service.owned_spec(service.task_xml(spec()), SID) == spec()


@pytest.mark.parametrize("mode", ["delegated", "manual-bootstrap", "no-generation",
                                 "changed-bootstrap", "changed-candidate", "missing-windowless"])
def test_service_registration_keeps_verified_stable_bootstrap_after_cli_delegation(tmp_path, monkeypatch, mode):
    from amplifier_web import application_generations as generations
    bootstrap, candidate = tmp_path / "bootstrap", tmp_path / "app"
    for prefix in (bootstrap, candidate):
        (prefix / "Scripts").mkdir(parents=True)
        (prefix / "Scripts/python.exe").touch()
        (prefix / "Scripts/pythonw.exe").touch()
    owner = {"prefix": str(bootstrap), "digest": "a" * 64}
    target = {"prefix": candidate, "bootstrap": owner}
    current = bootstrap if mode == "manual-bootstrap" else candidate
    monkeypatch.setattr(service.sys, "prefix", str(current))
    monkeypatch.setattr(service.sys, "executable", str(current / "Scripts/python.exe"))
    monkeypatch.setattr(generations, "active", lambda home: None if mode == "no-generation" else target)
    checks = []
    def verify(value):
        assert value is target
        checks.append("candidate")
        if mode == "changed-candidate":
            raise ValueError("changed candidate")
    monkeypatch.setattr(generations, "verify_candidate", verify)
    def identity(prefix):
        assert prefix == bootstrap
        checks.append("bootstrap")
        return {**owner, "digest": "b" * 64} if mode == "changed-bootstrap" else owner
    monkeypatch.setattr(generations, "bootstrap_identity", identity)
    if mode == "missing-windowless":
        (bootstrap / "Scripts/pythonw.exe").unlink()
    if mode in {"changed-bootstrap", "changed-candidate", "missing-windowless"}:
        with pytest.raises((ValueError, service.WindowsServiceError)):
            service._background_python(tmp_path / "data")
    else:
        expected = candidate if mode == "no-generation" else bootstrap
        assert service._background_python(tmp_path / "data") == str(expected / "Scripts/pythonw.exe")
    assert checks == ([] if mode in {"manual-bootstrap", "no-generation"} else
                      ["candidate"] if mode == "changed-candidate" else ["candidate", "bootstrap"])


@pytest.mark.parametrize("supervised", [False, True])
def test_task_host_protocol_roundtrip_and_legacy_definition_identity(supervised):
    value = spec(supervised=supervised)
    raw = json.loads(base64.b64decode(value.encoded()))
    assert raw.get("supervised", False) is supervised
    assert ("supervised" in raw) is supervised
    assert service.TaskSpec.decode(value.encoded()) == value
    assert service.owned_spec(service.task_xml(value), SID) == value


@pytest.mark.parametrize("supervised", [None, 1, "true", []])
def test_unknown_supervision_protocol_is_not_adopted(supervised):
    with pytest.raises(ValueError, match="protocol"):
        spec(supervised=supervised)


def test_supervisor_normal_stop_does_not_restart_or_infer_generation(monkeypatch):
    from amplifier_web import windows_task_runtime as runtime
    value = spec(supervised=True)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(service, "_launch_python", lambda spec: (spec.python, None))
    events = []
    async def launch(spec, python, restart, **kwargs):
        events.append((spec, python, restart))
        return None, 0, False
    monkeypatch.setattr(service, "_launch_owned_host", launch)
    monkeypatch.setattr(runtime, "read_restart", lambda spec: pytest.fail("normal stop must not request a restart"))
    assert service._supervise(value) == 0
    assert len(events) == 1
    assert events == [(value, value.python, None)]


@pytest.mark.parametrize("when", ["cleanup", "verification", "failed-verification", "failed-start", "restore", "restored-verification", "failed-run-verification", "stale"])
def test_late_owner_stop_fences_successor_and_restore_relaunch(monkeypatch, when):
    from amplifier_web import windows_task_runtime as runtime, windows_app_recovery as recovery
    value = spec(supervised=True)
    old = {"schema": 1, "registration": value.registration_id, "run": "b" * 32,
           "pid": 123, "created": "134000000000000001",
           "image": r"C:\Python\pythonw.exe", "phase": "stopped"}
    target = {"revision": "c" * 40, "generation": "d" * 32, "attemptId": "e" * 32}
    request = {"schema": 1, "run": old, "target": target}
    failed_run = {**old, "run": "a" * 32, "pid": 456, "created": "134000000000000002"}
    state = {"launches": 0, "selected": 0, "stop": None, "restores": 0}
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(runtime, "read_restart", lambda spec: request)
    monkeypatch.setattr(runtime, "read", lambda spec, name: state["stop"])
    def select(spec):
        state["selected"] += 1
        if state["selected"] == 3 and when in {"restored-verification", "failed-run-verification"}:
            state["stop"] = failed_run if when == "failed-run-verification" else old
        if state["selected"] == 2:
            if when in {"verification", "failed-verification"}:
                state["stop"] = old
            if when == "failed-verification":
                raise ValueError("controlled candidate failure after Stop")
            return value.python, target
        return value.python, None
    # Provide only the exact validated metadata read, not candidate IO.
    class Folder:
        def __truediv__(self, name):
            assert name == "validated.json"
            return SimpleNamespace(read_text=lambda: json.dumps(target))
    def selected(spec):
        python, observed = select(spec)
        return python, {**observed, "folder": Folder()} if observed else None
    monkeypatch.setattr(service, "_launch_python", selected)
    async def launch(*args, **kwargs):
        state["launches"] += 1
        if state["launches"] == 1:
            if when == "cleanup":
                state["stop"] = old
            elif when == "stale":
                state["stop"] = {**old, "run": "f" * 32}
            return old, runtime.RESTART_EXIT, False
        if when in {"failed-start", "restore", "restored-verification", "failed-run-verification"}:
            if when == "failed-start":
                state["stop"] = old
            return failed_run if when == "failed-run-verification" else None, 1, True
        return {**old, "run": "a" * 32}, 0, False
    monkeypatch.setattr(service, "_launch_owned_host", launch)
    def restore(*args):
        state["restores"] += 1
        assert when in {"restore", "restored-verification", "failed-run-verification"}
        if when == "restore":
            state["stop"] = old
    monkeypatch.setattr(recovery, "restore", restore)
    assert service._supervise(value) == 0
    assert state["launches"] == (2 if when in {"failed-start", "restore", "restored-verification", "failed-run-verification", "stale"} else 1)
    assert state["restores"] == (1 if when in {"restore", "restored-verification", "failed-run-verification"} else 0)


def test_delayed_failed_run_stop_after_rollback_receipt_stops_current_child(monkeypatch):
    import asyncio
    import threading
    from amplifier_web import windows_task_runtime as runtime
    value = spec(supervised=True)
    failed = {"schema": 1, "registration": value.registration_id, "run": "b" * 32,
              "pid": 123, "created": "134000000000000001",
              "image": r"C:\Python\pythonw.exe", "phase": "stopped"}
    restored = {**failed, "run": "c" * 32, "pid": 456, "created": "134000000000000002"}
    read_failed, release, monitor_started = (threading.Event() for _ in range(3))
    state = {"current": failed, "stop": None, "published": [], "restored_exited": False}
    monkeypatch.setattr(runtime, "read", lambda spec, name=runtime.RECEIPT:
                        state["current"] if name == runtime.RECEIPT else state["stop"])
    @contextmanager
    def process(pid):
        if pid == failed["pid"]:
            read_failed.set()
            assert release.wait(5)
            yield {**failed, "exited": lambda: True}
        else:
            assert pid == restored["pid"]
            yield {**restored, "exited": lambda: state["restored_exited"]}
    monkeypatch.setattr(runtime, "process", process)
    async def run():
        loop = asyncio.get_running_loop()
        finished = loop.create_future()
        def publish(spec, record, name):
            assert name == runtime.STOP
            state["stop"] = dict(record)
            state["published"].append(record["run"])
            if record["run"] == restored["run"]:
                state["restored_exited"] = True
                loop.call_soon_threadsafe(finished.set_result, "settled-child")
        monkeypatch.setattr(runtime, "publish", publish)
        real_stop_requested = runtime.stop_requested
        def observed(spec, record):
            monitor_started.set()
            return real_stop_requested(spec, record)
        monkeypatch.setattr(runtime, "stop_requested", observed)
        # The real Stop owner reads B, then pauses before it can publish.
        old_stop = asyncio.create_task(asyncio.to_thread(runtime.request_stop, value, expected=failed))
        assert await asyncio.to_thread(read_failed.wait, 5)
        state["current"] = restored
        monitor = asyncio.create_task(service._finish_owned_host(value, finished, restored, (failed,)))
        assert await asyncio.to_thread(monitor_started.wait, 5)
        assert not state["published"] and not finished.done()
        # C has passed initial checks. B's delayed signal must still be applied.
        release.set()
        await asyncio.wait_for(old_stop, 5)
        assert await asyncio.wait_for(monitor, 5) == "settled-child"
    asyncio.run(run())
    assert state["published"] == [failed["run"], restored["run"]]
    assert state["restored_exited"]


def test_deliberate_fresh_start_does_not_inherit_stop_monitor(monkeypatch):
    import asyncio
    from amplifier_web import windows_task_runtime as runtime
    monkeypatch.setattr(runtime, "stop_requested", lambda *a:
                        pytest.fail("fresh start has no inherited run"))
    async def run():
        finished = asyncio.get_running_loop().create_future()
        finished.set_result("ordinary-exit")
        assert await service._finish_owned_host(spec(), finished, {}, ()) == "ordinary-exit"
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["timeout", "foreign-child", "reused-pid"])
def test_supervisor_identity_failure_cannot_restart_or_restore(monkeypatch, failure):
    from amplifier_web import windows_task_runtime as runtime
    from amplifier_web import windows_app_recovery as recovery
    value = spec(supervised=True)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(service, "_launch_python", lambda spec: (spec.python, None))
    async def launch(*args, **kwargs):
        raise service.WindowsServiceError(failure)
    monkeypatch.setattr(service, "_launch_owned_host", launch)
    monkeypatch.setattr(recovery, "restore", lambda *a: pytest.fail("Unknown launch cannot restore"))
    monkeypatch.setattr(runtime, "read_restart", lambda *a: pytest.fail("Unknown launch cannot restart"))
    with pytest.raises(service.WindowsServiceError, match=failure):
        service._supervise(value)


@pytest.mark.parametrize("mode", ["normal", "pre-identity-exit", "foreign-member", "reused-pid",
                                 "guard-error", "tree-not-empty", "io-not-finalized", "lost-output",
                                 "pre-identity-timeout", "pre-identity-timeout-tree-not-empty",
                                 "pre-identity-timeout-io-not-finalized", "pre-identity-timeout-monitor-error",
                                 "pre-identity-timeout-late-identity", "pre-identity-timeout-unknown-guard"])
def test_owned_launch_never_infers_settlement_from_redirector_exit(monkeypatch, mode):
    import asyncio
    from amplifier_web import windows_jobs, windows_task_runtime as runtime
    value = spec(supervised=True)
    events, state = [], {"reads": 0, "exited": False}
    timed = mode.startswith("pre-identity-timeout")
    closed = asyncio.Event()
    record = {"schema": 1, "registration": value.registration_id, "run": "b" * 32,
              "pid": 123, "created": "134000000000000001",
              "image": r"C:\Python\pythonw.exe", "phase": "starting"}
    class Stream:
        async def read(self, size):
            return b""
    class Owner:
        tree_empty = not mode.endswith("tree-not-empty")
        io_finalized = not mode.endswith("io-not-finalized")
        stdout = stderr = Stream()
        stdin = SimpleNamespace(close=lambda: events.append("stdin-close"))
        @classmethod
        async def start(cls, argv, **kwargs):
            assert argv == [value.python, "-B", "-I", "-m", "amplifier_web.windows_service",
                            "--host", value.encoded()]
            assert kwargs["trusted_python"] == sys._base_executable
            assert kwargs["cwd"] == value.workspace
            events.append("launch")
            return cls()
        def verify_member(self, pid, created):
            assert (pid, created) == (record["pid"], int(record["created"]))
            if mode == "foreign-member":
                raise OSError("not in the exact owned job")
            events.append("member")
        async def wait(self):
            if timed:
                await closed.wait()
                if mode.endswith("monitor-error"):
                    raise RuntimeError("guard status was not confirmed")
            state["exited"] = True
            return SimpleNamespace(guard_returncode=None if mode.endswith("unknown-guard") else 1 if timed or mode == "guard-error" else 0,
                payload_returncode=None if timed else 1 if mode == "pre-identity-exit" else 0,
                active_processes=0, output_discarded=timed or mode == "lost-output")
        async def close(self):
            if not closed.is_set():
                events.append("closed")
                closed.set()
    monkeypatch.setattr(windows_jobs, "WindowsOwnedProcess", Owner)
    def read(spec):
        state["reads"] += 1
        if mode.endswith("late-identity") and closed.is_set():
            return record
        return None if state["reads"] == 1 or mode == "pre-identity-exit" or timed else record
    monkeypatch.setattr(runtime, "read", read)
    if timed:
        ticks = iter([0, 61])
        monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    failures = []
    monkeypatch.setattr(runtime, "record_failure", lambda spec, error, source: failures.append(str(error)))
    @contextmanager
    def process(pid):
        yield {**record, "created": "2" if mode == "reused-pid" else record["created"],
               "exited": lambda: state["exited"]}
    monkeypatch.setattr(runtime, "process", process)
    if mode not in {"normal", "pre-identity-exit", "pre-identity-timeout"}:
        with pytest.raises((OSError, RuntimeError)):
            asyncio.run(service._launch_owned_host(value, value.python, None))
    else:
        observed, code, failed = asyncio.run(service._launch_owned_host(value, value.python, None))
        assert (observed, code, failed) == ((None, 1, True) if mode in {"pre-identity-exit", "pre-identity-timeout"}
                                            else (record, 0, False))
        assert bool(failures) is timed
    assert events.count("launch") == events.count("closed") == 1


@pytest.mark.skipif(os.name != "nt", reason="Native Windows launch guard and exact descendant settlement")
def test_native_owned_background_failure_before_any_runtime_receipt(tmp_path):
    import asyncio
    from amplifier_web.windows_files import directory
    # The installed host's controlled base has no app distribution. Do not
    # manufacture an app receipt or replace an actual installation to fail it.
    base = sys._base_executable
    probe = subprocess.run([base, "-I", "-c",
        "import importlib.util; print(importlib.util.find_spec('amplifier_web') is None)"],
        capture_output=True, text=True, timeout=10, check=False)
    if probe.returncode or probe.stdout.strip() != "True":
        pytest.skip("This base interpreter already has the app; it is not the no-identity fixture")
    home = tmp_path / "absent-app"
    with directory(home / "config/services", owned_root=home, create=True):
        pass
    value = spec(python=base, data_dir=str(home), workspace=str(tmp_path), supervised=True)
    observed, code, failed = asyncio.run(service._launch_owned_host(value, base, None))
    assert observed is None and code != 0 and failed is True
    # Successful return requires payload/guard/empty-tree/final-I/O checks.
    assert not (home / "config/services/task-runtime.json").exists()
    assert (home / "config/services/task-launcher-output.log").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Native Windows owned-job termination and finalized startup pipes")
def test_native_identity_timeout_settles_exact_owned_launch(tmp_path, monkeypatch):
    import asyncio
    from amplifier_web import windows_jobs, windows_task_runtime as runtime
    value = spec(python=sys._base_executable, data_dir=str(tmp_path / "data"),
                 workspace=str(tmp_path), supervised=True)
    original = windows_jobs.WindowsOwnedProcess.start
    owners, failures = [], []
    async def start(argv, **kwargs):
        # A real contained process that never publishes task identity. Only
        # its program and the deadline clock are controlled by this test.
        owner = await original([argv[0], "-I", "-c", "import time; time.sleep(600)"], **kwargs)
        owners.append(owner)
        return owner
    monkeypatch.setattr(windows_jobs.WindowsOwnedProcess, "start", staticmethod(start))
    monkeypatch.setattr(runtime, "read", lambda spec: None)
    monkeypatch.setattr(runtime, "record_failure", lambda spec, error, source: failures.append(str(error)))
    ticks = iter([0, 61])
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    assert asyncio.run(service._launch_owned_host(value, value.python, None)) == (None, 1, True)
    assert len(owners) == 1 and owners[0].tree_empty and owners[0].io_finalized
    assert owners[0].state == "closed"
    assert len(failures) == 1 and "did not publish" in failures[0]


def test_host_does_not_start_attached_to_a_console_without_protection(monkeypatch):
    from amplifier_web import windows_hidden_console, windows_task_runtime
    saved = []

    def unsafe():
        raise windows_hidden_console.HiddenConsoleError("attached, not protected, not released")

    monkeypatch.setattr(windows_hidden_console, "ensure_hidden_console", unsafe)
    monkeypatch.setattr(windows_task_runtime, "record_failure",
                        lambda value, error, source: saved.append((value, str(error), source)))
    monkeypatch.setattr(service, "_read", lambda *a: pytest.fail("an unsafe host must not continue"))
    monkeypatch.setattr(windows_task_runtime, "Runner",
                        lambda *a: pytest.fail("an unsafe host must not publish a runtime receipt"))
    # The launcher sees a host that ended before its receipt: a failed start.
    with pytest.raises(windows_hidden_console.HiddenConsoleError):
        service._host(spec(supervised=True))
    # The reason is saved for the owner's status command.
    assert saved == [(spec(supervised=True), "attached, not protected, not released", "host")]


@pytest.mark.parametrize("stop", [None, "selection", "observation"])
def test_host_publishes_starting_before_slow_selection_and_honors_stop(monkeypatch, stop):
    import io
    from amplifier_web import windows_hidden_console, windows_task_runtime, windows_consumer_payload, consumer_updates, host_dependencies, cli
    value = spec(supervised=True)
    events = []
    state = {"stop": False}
    class Runner:
        exit_code = 0
        def __init__(self, spec): events.append("starting")
        def phase(self, phase): events.append(phase)
        def stop_requested(self): return state["stop"]
    monkeypatch.setattr(windows_hidden_console, "ensure_hidden_console", lambda: {"status": "hidden"})
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4}, value))
    monkeypatch.setattr(windows_task_runtime, "Runner", Runner)
    monkeypatch.setattr(windows_task_runtime, "PrivateLog", lambda spec: io.StringIO())
    def select(spec):
        assert events == ["starting"], "native identity must precede the payload inventory"
        events.append("verified")
        state["stop"] = stop == "selection"
        return sys.executable, None, None
    monkeypatch.setattr(service, "_launch_selection", select)
    monkeypatch.setattr(windows_consumer_payload, "apply_environment", lambda *a, **kw: events.append("environment"))
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: events.append("dependencies"))
    def observe(home):
        assert home == value.data_dir and "serve" not in events
        events.append("observation")
        state["stop"] = stop == "observation"
    monkeypatch.setattr(consumer_updates, "running_runtime", observe)
    monkeypatch.setattr(cli, "_parse", lambda: None)
    monkeypatch.setattr(cli, "_serve", lambda *a, **kw: events.append("serve"))
    monkeypatch.setattr(sys, "argv", [])
    assert service._serve_host(value) == 0
    assert events[0:2] == ["starting", "verified"] and events[-1] == "stopped"
    assert ("observation" in events) is (stop != "selection")
    assert ("serve" in events) is (stop is None)


@pytest.mark.parametrize("ending,recorded", [
    (None, False), (SystemExit(0), False), (SystemExit(), False), (KeyboardInterrupt(), False),
    (SystemExit("Could not start Amplifier on 127.0.0.1, port 21603."), True),
    (SystemExit(1), True), (OSError("unexpected"), True)])
def test_host_saves_a_reason_only_when_it_ends_with_an_error(monkeypatch, ending, recorded):
    from amplifier_web import windows_task_runtime
    saved = []
    monkeypatch.setattr(windows_task_runtime, "record_failure",
                        lambda value, error, source: saved.append((error, source)))

    def serve(value):
        if ending is not None:
            raise ending
        return 75  # A restart request is a normal return, not a failure.

    monkeypatch.setattr(service, "_serve_host", serve)
    if ending is None:
        assert service._host(spec()) == 75
    else:
        with pytest.raises(type(ending)):
            service._host(spec())
    assert saved == ([(ending, "host")] if recorded else [])


@pytest.mark.parametrize("outcome", [0, 3, "error"])
def test_launcher_saves_a_reason_when_the_host_or_the_launch_fails(monkeypatch, outcome):
    from amplifier_web import windows_files, windows_jobs, windows_task_runtime
    value = spec(supervised=True)
    saved, files = [], {}
    for name in ("PATH", "AMPLIFIER_SESSION_STATE_HOME", "AMPLIFIER_GITHUB_ACCESS", "AMPLIFIER_WEB_HOME"):
        monkeypatch.setenv(name, "prior")
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(service.os, "chdir", lambda path: None)
    monkeypatch.setattr(windows_jobs, "contain_current_host", lambda: None)
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)

    @contextmanager
    def directory(path, **kwargs):
        yield SimpleNamespace(publish_private=lambda name, content, replace: files.update({name: content}))

    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(windows_task_runtime, "record_failure",
                        lambda value, error, source, **options: saved.append((str(error), source, options)))

    def supervise(value):
        if outcome == "error":
            raise service.WindowsServiceError("The scheduled launch definition changed.")
        return outcome

    monkeypatch.setattr(service, "_supervise", supervise)
    with pytest.raises(SystemExit) as ended:
        service._run(value.encoded())
    if outcome == 0:
        assert ended.value.code == 0 and saved == [] and files == {}
    elif outcome == 3:
        # The host ended with an error: the launcher exits with that code and
        # does not replace a newer reason that the host saved itself.
        assert ended.value.code == 3 and files == {}
        (text, source, options), = saved
        assert (text, source) == ("Its background process ended unexpectedly (exit code 3).", "launcher")
        assert abs(options["unless_since"] - time.time()) < 60
    else:
        # This path ends with exit code 0, so the saved reason is the only signal.
        assert ended.value.code == 0 and set(files) == {"task-launcher-error.json"}
        (text, source, options), = saved
        assert (text, source) == ("The scheduled launch definition changed.", "launcher")
        assert abs(options["unless_since"] - time.time()) < 60
    assert all(set(options) == {"unless_since"} for _text, _source, options in saved)


@pytest.fixture
def launcher_entry(monkeypatch):
    from amplifier_web import windows_consumer_desktop, windows_consumer_paths, windows_jobs, windows_task_runtime
    value, calls, saved = spec(supervised=True), [], []
    record_failure = windows_task_runtime.record_failure
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(service, "os", SimpleNamespace(
        environ={"PATH": "synthetic prior path"}, chdir=lambda path: calls.append("workspace")))
    monkeypatch.setattr(windows_consumer_paths, "from_home", lambda home: PureWindowsPath(value.data_dir).parent)
    monkeypatch.setattr(windows_consumer_desktop, "launch",
                        lambda root, *, background: calls.append("desktop"))
    monkeypatch.setattr(windows_jobs, "contain_current_host", lambda: calls.append("containment"))
    monkeypatch.setattr(service, "_supervise", lambda value: calls.append("supervisor") or 0)
    monkeypatch.setattr(service, "_host", lambda value: calls.append("host") or 19)
    monkeypatch.setattr(windows_task_runtime, "record_failure",
                        lambda value, error, source, **options: saved.append((value, error, source, options)))
    return SimpleNamespace(value=value, calls=calls, saved=saved, record_failure=record_failure)


@pytest.mark.parametrize("boundary", ["python", "decode", "sid", "owner-error", "read", "definition"])
def test_launcher_never_records_before_exact_registration_admission(launcher_entry, monkeypatch, boundary):
    launch = launcher_entry
    before = dict(service.os.environ)
    problem = service.WindowsServiceError("synthetic admission refusal")
    encoded = launch.value.encoded()

    def refuse(*args):
        raise problem

    if boundary == "python":
        monkeypatch.setattr(service, "_require_python", refuse)
    elif boundary == "decode":
        encoded = "!"
    elif boundary == "sid":
        monkeypatch.setattr(service, "_owner", lambda: SID + "0")
    elif boundary == "owner-error":
        monkeypatch.setattr(service, "_owner", refuse)
    elif boundary == "read":
        monkeypatch.setattr(service, "_read", refuse)
    else:
        other = replace(launch.value, registration_id="b" * 32)
        monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, other))
    with pytest.raises((service.WindowsServiceError, ValueError)) as caught:
        service._run(encoded)
    if boundary in {"python", "owner-error", "read"}:
        assert caught.value is problem
    assert launch.saved == [] and launch.calls == [] and dict(service.os.environ) == before


def test_launcher_records_owned_task_state_refusal_before_environment_changes(launcher_entry, monkeypatch):
    launch = launcher_entry
    before = dict(service.os.environ)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 3, "instances": 0}, launch.value))
    started = time.time()
    with pytest.raises(service.WindowsServiceError, match="running task definition does not match") as caught:
        service._run(launch.value.encoded())
    (value, problem, source, options), = launch.saved
    assert (value, problem, source) == (launch.value, caught.value, "launcher")
    assert options["stage"] == "task-state" and started <= options["unless_since"] <= time.time()
    assert set(options) == {"stage", "unless_since"}
    assert launch.calls == [] and dict(service.os.environ) == before


@pytest.mark.parametrize("stage,kind,preceding", [
    ("environment", OSError, []),
    ("desktop", TypeError, ["workspace"]),
    ("containment", RuntimeError, ["workspace", "desktop"]),
])
def test_launcher_records_admitted_preparation_failure_once(launcher_entry, monkeypatch, stage, kind, preceding):
    from amplifier_web import windows_consumer_desktop, windows_jobs
    launch = launcher_entry
    problem = kind("synthetic preparation failure")

    def refuse(*args, **kwargs):
        raise problem

    if stage == "environment":
        class RefusedEnvironment(dict):
            def __setitem__(self, key, value):
                if key == "PATH":
                    raise problem
                return super().__setitem__(key, value)
        monkeypatch.setattr(service.os, "environ", RefusedEnvironment(service.os.environ))
    elif stage == "desktop":
        monkeypatch.setattr(windows_consumer_desktop, "launch", refuse)
    else:
        monkeypatch.setattr(windows_jobs, "contain_current_host", refuse)
    started = time.time()
    with pytest.raises(kind) as caught:
        service._run(launch.value.encoded())
    assert caught.value is problem and launch.calls == preceding
    (value, saved_problem, source, options), = launch.saved
    assert value == launch.value and saved_problem is problem and source == "launcher"
    assert options["stage"] == stage and started <= options["unless_since"] <= time.time()
    assert set(options) == {"stage", "unless_since"}


def test_launcher_records_admitted_workspace_failure_without_replacing_exception(monkeypatch):
    from amplifier_web import windows_task_runtime
    value = spec(supervised=True)
    problem = PermissionError("synthetic workspace refused")
    saved = []
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))

    def refused(path):
        assert path == value.workspace
        raise problem

    monkeypatch.setattr(service, "os", SimpleNamespace(environ={"PATH": "synthetic prior path"}, chdir=refused))
    monkeypatch.setattr(service, "_supervise", lambda value: pytest.fail("no supervision after failed preparation"))
    monkeypatch.setattr(windows_task_runtime, "record_failure",
                        lambda value, error, source, **options: saved.append((value, error, source, options)))
    started = time.time()
    with pytest.raises(PermissionError) as refused:
        service._run(value.encoded())
    assert refused.value is problem
    (recorded, saved_problem, source, options), = saved
    assert recorded == value and saved_problem is problem and source == "launcher"
    assert options["stage"] == "workspace" and started <= options["unless_since"] <= time.time()
    assert set(options) == {"stage", "unless_since"}


def test_launcher_keeps_startup_exception_when_private_failure_record_is_refused(launcher_entry, monkeypatch):
    from amplifier_web import windows_files, windows_task_runtime
    launch = launcher_entry
    problem = PermissionError("synthetic workspace failure")
    attempted = []

    def refuse_workspace(path):
        raise problem

    @contextmanager
    def refuse_record(path, **kwargs):
        attempted.append((path, kwargs))
        raise OSError("synthetic private record refusal")
        yield  # Make the refusal occur at the existing private context boundary.

    monkeypatch.setattr(service.os, "chdir", refuse_workspace)
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    monkeypatch.setattr(windows_files, "directory", refuse_record)
    # The production recorder is best effort; exercise its refusal instead of
    # substituting a callback that violates its never-raises contract.
    monkeypatch.setattr(windows_task_runtime, "record_failure", launch.record_failure)
    with pytest.raises(PermissionError) as caught:
        service._run(launch.value.encoded())
    assert caught.value is problem and launch.calls == []
    assert attempted == [(PureWindowsPath(launch.value.data_dir) / "config/services",
                          {"owned_root": PureWindowsPath(launch.value.data_dir), "create": True})]


@pytest.mark.parametrize("kind", [OSError, ValueError, RuntimeError, KeyError])
def test_launcher_tolerates_existing_desktop_failures_without_recording(launcher_entry, monkeypatch, kind):
    from amplifier_web import windows_consumer_desktop
    launch = launcher_entry

    def unavailable(*args, **kwargs):
        launch.calls.append("desktop")
        raise kind("synthetic desktop unavailable")

    monkeypatch.setattr(windows_consumer_desktop, "launch", unavailable)
    with pytest.raises(SystemExit) as ended:
        service._run(launch.value.encoded())
    assert ended.value.code == 0 and launch.saved == []
    assert launch.calls == ["workspace", "desktop", "containment", "supervisor"]


@pytest.mark.parametrize("supervised", [False, True])
def test_launcher_success_keeps_legacy_and_supervised_owners(launcher_entry, monkeypatch, supervised):
    launch = launcher_entry
    value = replace(launch.value, supervised=supervised)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    if supervised:
        with pytest.raises(SystemExit) as ended:
            service._run(value.encoded())
        assert ended.value.code == 0
        assert launch.calls == ["workspace", "desktop", "containment", "supervisor"]
    else:
        assert service._run(value.encoded()) == 19
        assert launch.calls == ["workspace", "host"]
    assert launch.saved == []


@pytest.mark.parametrize("boundary,code", [
    ("python", 0x414D0001), ("decode", 0x414D0002), ("owner", 0x414D0003),
    ("read", 0x414D0004), ("definition", 0x414D1A04), ("absent", 0x414D1804),
])
def test_task_entry_classifies_preadmission_without_private_writes(launcher_entry, monkeypatch, boundary, code):
    launch = launcher_entry
    before = dict(service.os.environ)
    encoded = launch.value.encoded()

    def refuse(*args):
        raise OSError("private credential=secret and C:\\Users\\person")

    if boundary == "python":
        monkeypatch.setattr(service, "_require_python", refuse)
    elif boundary == "decode":
        encoded = "!"
    elif boundary == "owner":
        monkeypatch.setattr(service, "_owner", refuse)
    elif boundary == "read":
        monkeypatch.setattr(service, "_read", refuse)
    else:
        other = None if boundary == "absent" else replace(launch.value, registration_id="b" * 32)
        monkeypatch.setattr(service, "_read", lambda home: ({"state": 4}, other))
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", encoded])
    assert ended.value.code == code and ended.value.__suppress_context__
    assert launch.saved == [] and launch.calls == [] and dict(service.os.environ) == before


@pytest.mark.parametrize("stage,code", [
    ("task-state", 0x414D0005), ("environment", 0x414D0006), ("workspace", 0x414D0007),
    ("desktop", 0x414D0008), ("containment", 0x414D0009),
])
@pytest.mark.parametrize("recorded", [False, True])
def test_task_entry_preserves_primary_stage_when_recording_fails(
        launcher_entry, monkeypatch, stage, code, recorded):
    from amplifier_web import windows_consumer_desktop, windows_jobs, windows_task_runtime
    launch = launcher_entry

    def refuse(*args, **kwargs):
        raise TypeError("synthetic private text must not become the exit value")

    if stage == "task-state":
        monkeypatch.setattr(service, "_read", lambda home: ({"state": 3}, launch.value))
    elif stage == "environment":
        class RefusedEnvironment(dict):
            __setitem__ = refuse
        monkeypatch.setattr(service.os, "environ", RefusedEnvironment(service.os.environ))
    elif stage == "workspace":
        monkeypatch.setattr(service.os, "chdir", refuse)
    elif stage == "desktop":
        monkeypatch.setattr(windows_consumer_desktop, "launch", refuse)
    else:
        monkeypatch.setattr(windows_jobs, "contain_current_host", refuse)
    saved = []

    def record(value, error, source, **options):
        saved.append((value, error, source, options))
        return recorded

    monkeypatch.setattr(windows_task_runtime, "record_failure", record)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launch.value.encoded()])
    assert ended.value.code == code | (0 if recorded else 0x100)
    assert len(saved) == 1 and saved[0][3]["stage"] == stage


def test_task_entry_distinguishes_actual_private_record_refusal(launcher_entry, monkeypatch, capsys):
    from amplifier_web import windows_files, windows_task_runtime
    launch = launcher_entry

    def refuse(*args, **kwargs):
        raise PermissionError("private credential=secret")

    monkeypatch.setattr(service.os, "chdir", refuse)
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    monkeypatch.setattr(windows_files, "directory", refuse)
    monkeypatch.setattr(windows_task_runtime, "record_failure", launch.record_failure)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launch.value.encoded()])
    assert ended.value.code == 0x414D0107  # workspace 7, private-record refusal bit 0x100
    assert capsys.readouterr() == ("", "") and launch.calls == []


@pytest.mark.parametrize("outcome", [0, 3, 75, 85, "refused", "record-refused"])
def test_task_entry_keeps_explicit_supervisor_exits_and_classifies_failed_diagnostic(
        launcher_entry, monkeypatch, outcome):
    from amplifier_web import windows_files, windows_task_runtime
    launch = launcher_entry

    def supervise(value):
        if isinstance(outcome, str):
            raise service.WindowsServiceError("Synthetic supervisor refusal.")
        return outcome

    @contextmanager
    def directory(*args, **kwargs):
        if outcome == "record-refused":
            raise PermissionError("private diagnostic publication refused")
        yield SimpleNamespace(publish_private=lambda *args, **kwargs: None)

    monkeypatch.setattr(service, "_supervise", supervise)
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(windows_task_runtime, "record_failure", lambda *args, **kwargs: False)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launch.value.encoded()])
    assert ended.value.code == (0x414D000B if outcome == "record-refused" else 0 if outcome == "refused" else outcome)


@pytest.mark.parametrize("ending", [None, SystemExit(), SystemExit(0), SystemExit(75), SystemExit("original"),
                                     KeyboardInterrupt()])
def test_host_task_entry_keeps_normal_return_and_explicit_exits(launcher_entry, monkeypatch, ending):
    from amplifier_web import windows_task_runtime
    launch = launcher_entry

    def serve(value, **kwargs):
        if ending is not None:
            raise ending
        return 75

    # launcher_entry substitutes the host; restore this existing owner for the
    # module boundary test without running any native service code.
    monkeypatch.setattr(service, "_host", _TASK_ENTRY_HOST)
    monkeypatch.setattr(service, "_serve_host", serve)
    monkeypatch.setattr(windows_task_runtime, "record_failure", lambda *args, **kwargs: False)
    with pytest.raises(type(ending) if ending is not None else SystemExit) as ended:
        service._main(["windows_service", "--host", launch.value.encoded()])
    if ending is None:
        assert ended.value.code == 75
    else:
        assert ended.value is ending


_TASK_ENTRY_HOST = service._host


@pytest.mark.parametrize("boundary,code", [
    ("console", 0x414D000D), ("definition", 0x414D000E),
    ("starting", 0x414D000F), ("log", 0x414D0010),
])
def test_host_task_entry_classifies_failure_before_private_log(
        launcher_entry, monkeypatch, boundary, code):
    from amplifier_web import windows_hidden_console, windows_task_runtime
    launch = launcher_entry

    def refuse(*args, **kwargs):
        raise OSError("private startup failure")

    monkeypatch.setattr(service, "_host", _TASK_ENTRY_HOST)
    monkeypatch.setattr(windows_hidden_console, "ensure_hidden_console", refuse if boundary == "console" else lambda: {})
    monkeypatch.setattr(service, "_read", refuse if boundary == "definition" else lambda home: ({"state": 4}, launch.value))
    monkeypatch.setattr(windows_task_runtime, "Runner", refuse if boundary == "starting" else lambda value: object())
    monkeypatch.setattr(windows_task_runtime, "PrivateLog", refuse)
    monkeypatch.setattr(windows_task_runtime, "record_failure", lambda *args, **kwargs: False)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--host", launch.value.encoded()])
    assert ended.value.code == code | 0x100


def test_task_entry_namespace_is_bounded_and_separate_from_ordinary_exits():
    codes = {service._TaskEntry(stage, refused).exit_code()
             for stage in service._TASK_ENTRY_CODES for refused in (False, True)}
    assert len(codes) == 34 and all(0x414D0000 < code < 0x414D0200 for code in codes)
    assert codes.isdisjoint(range(256)) and max(codes) < 2**31


@pytest.mark.parametrize("boundary,detail", [
    ("executable", "scheduler-setup"), ("launch", "scheduler-setup"),
    ("timeout", "scheduler-timeout"), ("oversized", "scheduler-output"),
    ("json", "scheduler-json"), ("encoding", "scheduler-json"),
    ("exit", "scheduler-refusal"), ("error", "scheduler-refusal"),
    ("not-object", "scheduler-refusal"), ("exists", "scheduler-receipt"),
    ("effect", "scheduler-receipt"), ("observation", "scheduler-receipt"),
])
def test_definition_scheduler_detail_preserves_transport_and_direct_error(
        launcher_entry, monkeypatch, boundary, detail):
    launch = launcher_entry
    problem = (subprocess.TimeoutExpired(["private-argument"], 20, output=b"private-output")
               if boundary == "timeout" else OSError("private path and credential"))
    calls = []
    monkeypatch.setattr(service, "_powershell", lambda: "fixed-system-powershell")
    if boundary == "executable":
        def executable():
            raise problem
        monkeypatch.setattr(service, "_powershell", executable)
    values = {"error": {"error": "private refusal"}, "not-object": [],
              "exists": {"exists": 1}, "observation": {"exists": True}}
    stdout = (b"x" * (4 * service.LIMIT + 1) if boundary == "oversized" else
              b"not-json" if boundary == "json" else b"\xff" if boundary == "encoding" else
              json.dumps(values.get(boundary, {"exists": False})).encode())
    def run(argv, **options):
        calls.append((argv, options))
        if boundary in {"launch", "timeout"}:
            raise problem
        return SimpleNamespace(returncode=1 if boundary == "exit" else 0, stdout=stdout)
    monkeypatch.setattr(service.subprocess, "run", run)
    with pytest.raises(OSError if boundary in {"executable", "launch"} else service.WindowsServiceError) as caught:
        service._scheduler("start" if boundary == "effect" else "query", SID)
    error = caught.value
    if boundary in {"executable", "launch"}:
        assert error is problem and error.__cause__ is None
    elif boundary == "timeout":
        assert error.__cause__ is problem
        assert str(error) == "Task Scheduler timed out; the outcome may be unknown. Read status before any retry."
    elif boundary in {"json", "encoding"}:
        assert isinstance(error.__cause__, (ValueError, UnicodeError))
        assert str(error) == "Task Scheduler returned no valid receipt; reconcile status."
    else:
        assert error.__cause__ is None
    assert len(calls) == (0 if boundary == "executable" else 1)
    for _, options in calls:
        assert options["timeout"] == 20 and options["shell"] is False and options["check"] is False
    def read(home):
        raise error
    monkeypatch.setattr(service, "_read", read)
    monkeypatch.setattr(service.time, "sleep", lambda seconds: None)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launch.value.encoded()])
    assert ended.value.code == 0x414D0004 | (service._TASK_DEFINITION_CODES[detail] << 9)
    assert launch.saved == [] and launch.calls == []


@pytest.mark.parametrize("target,expected_attempts,expected_delays", [
    ("run", service._STARTUP_READ_ATTEMPTS, list(service._STARTUP_READ_DELAYS)),
    ("serve-host", service._HOST_STARTUP_READ_ATTEMPTS, list(service._HOST_STARTUP_READ_DELAYS)),
])
def test_startup_read_retries_transient_scheduler_timeout(
        launcher_entry, monkeypatch, target, expected_attempts, expected_delays):
    launch = launcher_entry
    timeout_error = service._definition_failure(
        service.WindowsServiceError("Task Scheduler timed out; the outcome may be unknown. Read status before any retry."),
        "scheduler-timeout",
    )
    attempts, sleeps = [], []
    def flaky_read(home):
        attempts.append(home)
        if len(attempts) < expected_attempts:
            raise timeout_error
        return {"exists": True, "state": 4, "instances": 1}, launch.value
    monkeypatch.setattr(service, "_read", flaky_read)
    monkeypatch.setattr(service.time, "sleep", sleeps.append)
    if target == "run":
        monkeypatch.setattr(service, "_supervise", lambda s: 0)
        with pytest.raises(SystemExit) as ended:
            service._main(["windows_service", "--run", launch.value.encoded()])
        assert ended.value.code == 0
    else:
        from contextlib import nullcontext
        import io
        from amplifier_web import windows_hidden_console, windows_task_runtime
        monkeypatch.setattr(windows_hidden_console, "ensure_hidden_console", lambda: {"status": "ok"})
        class StopRunner:
            exit_code = 0
            def __init__(self, s): pass
            def stop_requested(self): return True
            def phase(self, name): pass
            def close(self): pass
        monkeypatch.setattr(windows_task_runtime, "Runner", StopRunner)
        monkeypatch.setattr(windows_task_runtime, "PrivateLog", lambda s: nullcontext(io.StringIO()))
        service._serve_host(launch.value)
    assert len(attempts) == expected_attempts
    assert sleeps == expected_delays


def test_host_startup_read_budget_fits_within_supervisor_pre_identity_deadline():
    worst_case_seconds = service._HOST_STARTUP_READ_ATTEMPTS * 20 + sum(service._HOST_STARTUP_READ_DELAYS)
    assert worst_case_seconds <= 45 < 60


def test_supervise_owned_retries_only_initial_pre_launch_timeout(launcher_entry, monkeypatch):
    import asyncio
    from amplifier_web import windows_task_runtime
    launch = launcher_entry
    timeout_error = service._definition_failure(
        service.WindowsServiceError("Task Scheduler timed out; the outcome may be unknown. Read status before any retry."),
        "scheduler-timeout",
    )
    reads, sleeps, launched = [], [], []
    def flaky_initial_then_fail_handoff(home):
        reads.append(home)
        if len(reads) < 3:
            raise timeout_error
        if len(reads) == 3:
            return {"exists": True, "state": 4, "instances": 1}, launch.value
        # Second loop iteration (after a host restart handoff) must NOT retry.
        raise timeout_error
    record = {"registration": launch.value.registration_id, "run": "1" * 32,
              "pid": 123, "created": "456", "image": launch.value.python}
    async def fake_launch(spec, python, restart, *, stop_runs=(), packaged=False):
        launched.append((python, restart))
        return record, windows_task_runtime.RESTART_EXIT, False
    monkeypatch.setattr(service, "_read", flaky_initial_then_fail_handoff)
    monkeypatch.setattr(service.time, "sleep", sleeps.append)
    monkeypatch.setattr(service, "_launch_python", lambda s: (s.python, None))
    monkeypatch.setattr(service, "_launch_owned_host", fake_launch)
    monkeypatch.setattr(windows_task_runtime, "stop_requested", lambda spec, run=None: False)
    monkeypatch.setattr(windows_task_runtime, "read_restart", lambda spec: {
        "run": record, "target": {"revision": "b" * 40, "generation": "c" * 32, "attemptId": "d" * 32},
    })
    with pytest.raises(service.WindowsServiceError, match="timed out"):
        asyncio.run(service._supervise_owned(launch.value))
    assert len(launched) == 1
    assert len(reads) == 4  # 3 attempts for initial cold-boot query + 1 single attempt on post-restart handoff
    assert sleeps == list(service._STARTUP_READ_DELAYS)


def test_startup_read_exhausts_retries_on_persistent_timeout_and_skips_non_timeout(launcher_entry, monkeypatch):
    launch = launcher_entry
    timeout_error = service._definition_failure(
        service.WindowsServiceError("Task Scheduler timed out; the outcome may be unknown. Read status before any retry."),
        "scheduler-timeout",
    )
    calls, sleeps = [], []
    def always_timeout(home):
        calls.append(home)
        raise timeout_error
    monkeypatch.setattr(service, "_read", always_timeout)
    monkeypatch.setattr(service.time, "sleep", sleeps.append)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launch.value.encoded()])
    assert ended.value.code == 0x414D0404
    assert len(calls) == service._STARTUP_READ_ATTEMPTS
    assert sleeps == list(service._STARTUP_READ_DELAYS)

    # Non-timeout errors must never be retried.
    for non_timeout in (
        service._definition_failure(service.WindowsServiceError("refused"), "scheduler-refusal"),
        service._definition_failure(service.WindowsServiceError("bad json"), "scheduler-json"),
        OSError("boom"),
    ):
        calls.clear()
        sleeps.clear()
        def fail_once(home, err=non_timeout):
            calls.append(home)
            raise err
        monkeypatch.setattr(service, "_read", fail_once)
        with pytest.raises(type(non_timeout)):
            service._read_startup(launch.value.data_dir)
        assert len(calls) == 1 and sleeps == []


@pytest.mark.parametrize("boundary,detail", [
    ("xml", "metadata"), ("decode", "metadata"), ("owner", "owner-root"),
    ("root", "owner-root"), ("sid", "owner-root"), ("lookup", "account-retry"),
    ("account", "account-refusal"), ("normalized", "normalized-definition"),
])
def test_definition_ownership_detail_retains_existing_refusal_and_cause(monkeypatch, boundary, detail):
    value = spec()
    xml, sid, home = service.task_xml(value), SID, value.data_dir
    problem = service._LookupFailed("private lookup reason")
    lookups = []
    if boundary == "xml":
        xml = "not XML"
    elif boundary == "decode":
        xml = xml.replace(value.encoded(), "!")
    elif boundary == "owner":
        xml = service.task_xml(spec(sid=OTHER))
    elif boundary == "root":
        home = r"C:\Different private root"
    elif boundary == "sid":
        sid = "not-a-sid"
    elif boundary in {"lookup", "account"}:
        xml = _trigger_xml("PRIVATE\\Owner")
        def lookup(name):
            lookups.append(name)
            if boundary == "lookup":
                raise problem
            return OTHER, 1
        monkeypatch.setattr(service, "_lookup", lookup)
    else:
        xml = xml.replace("<Hidden>false</Hidden>", "<Hidden>true</Hidden>")
        assert xml != service.task_xml(value)
    with pytest.raises(service.WindowsServiceError) as caught:
        service.owned_spec(xml, sid, home)
    error = caught.value
    assert isinstance(error.__cause__, (ValueError, ET.ParseError, service._LookupFailed))
    if boundary == "sid":
        assert type(error) is service.WindowsServiceError and str(error) == "An owner user SID is required."
    else:
        assert type(error) is service.TaskNotConfirmed
        assert error.entry == service.task_name(SID) and error.retry is (boundary == "lookup")
        assert str(error) == str(service.TaskNotConfirmed(service.task_name(SID), retry=boundary == "lookup"))
    assert lookups == (["PRIVATE\\Owner"] if boundary in {"lookup", "account"} else [])
    if boundary == "lookup":
        assert error.__cause__ is problem
    assert service._TaskEntry("definition").exit_code(error) == 0x414D0004 | (service._TASK_DEFINITION_CODES[detail] << 9)


def test_definition_reader_owner_keeps_same_exception_without_scheduler_query(monkeypatch):
    problem = OSError("private owner lookup")
    def refuse():
        raise problem
    monkeypatch.setattr(service, "_owner", refuse)
    monkeypatch.setattr(service, "_scheduler", lambda *args: pytest.fail("No query after refused owner"))
    with pytest.raises(OSError) as caught:
        service._read(spec().data_dir)
    assert caught.value is problem and problem.__cause__ is None
    assert service._TaskEntry("definition").exit_code(problem) == 0x414D1C04


def test_definition_refused_optional_annotation_keeps_original_exception(launcher_entry, monkeypatch):
    class RefusedAttribute(OSError):
        def __setattr__(self, name, value):
            if name == "_task_definition_detail":
                raise AttributeError("diagnostic attribute refused")
            super().__setattr__(name, value)
    problem = RefusedAttribute("private path and credential")
    cause = ValueError("original private cause")
    problem.__cause__ = cause
    def refuse(*args):
        raise problem
    monkeypatch.setattr(service, "_powershell", refuse)
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **kw: pytest.fail("No launch after executable refusal"))
    with pytest.raises(RefusedAttribute) as caught:
        service._scheduler("query", SID)
    assert caught.value is problem and type(caught.value) is RefusedAttribute
    assert str(problem) == "private path and credential" and problem.__cause__ is cause
    assert not hasattr(problem, "_task_definition_detail")
    monkeypatch.setattr(service, "_read", refuse)
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launcher_entry.value.encoded()])
    assert ended.value.code == 0x414D0004 and ended.value.__suppress_context__
    assert launcher_entry.saved == [] and launcher_entry.calls == []


@pytest.mark.parametrize("boundary,detail", [("absent", "registered-absent"),
    ("unequal", "registered-unequal"), ("stopped", "registered-state")])
def test_definition_host_final_comparison_keeps_order_and_error(monkeypatch, boundary, detail):
    from amplifier_web import windows_hidden_console
    value, entry = spec(), service._TaskEntry()
    installed = None if boundary == "absent" else replace(value, registration_id="b" * 32) if boundary == "unequal" else value
    class State(dict):
        def get(self, key):
            assert boundary == "stopped"  # Preserve the original short circuit.
            assert key == "state"
            return 3
    monkeypatch.setattr(windows_hidden_console, "ensure_hidden_console", lambda: {"status": "attached"})
    monkeypatch.setattr(service, "_read", lambda home: (State(), installed))
    with pytest.raises(service.WindowsServiceError) as caught:
        service._serve_host(value, _entry=entry)
    assert str(caught.value) == "The actual host differs from the owned qualified task launch."
    assert caught.value.__cause__ is None and entry.stage == "host-definition"
    assert entry.exit_code(caught.value) == 0x414D000E | (service._TASK_DEFINITION_CODES[detail] << 9)


@pytest.mark.parametrize("tag", [None, False, True, 0, 16, 127, -1, 1.0, "scheduler-json", "private-value", {}])
def test_definition_unknown_tag_preserves_generic_exit_and_direct_exception(launcher_entry, monkeypatch, capsys, tag):
    launch = launcher_entry
    cause = ValueError("private prior cause")
    problem = OSError("private path argument and credential")
    problem.__cause__ = cause
    problem._task_definition_detail = tag
    def refuse(home):
        raise problem
    monkeypatch.setattr(service, "_read", refuse)
    with pytest.raises(OSError) as caught:
        service._run(launch.value.encoded())
    assert caught.value is problem and problem.__cause__ is cause
    assert str(problem) == "private path argument and credential"
    with pytest.raises(SystemExit) as ended:
        service._main(["windows_service", "--run", launch.value.encoded()])
    assert ended.value.code == 0x414D0004 and ended.value.__suppress_context__
    assert launch.calls == [] and launch.saved == [] and capsys.readouterr() == ("", "")


def test_definition_detail_bits_are_enumerated_stage_scoped_and_keep_record_bit():
    codes = set()
    for detail in service._TASK_DEFINITION_CODES.values():
        error = OSError("never encoded")
        error._task_definition_detail = detail
        assert service._TaskEntry("environment").exit_code(error) == 0x414D0006
        for stage, offset in [("definition", 4), ("host-definition", 14)]:
            for refused in (False, True):
                code = service._TaskEntry(stage, refused).exit_code(error)
                assert code & 0xFF == offset and bool(code & 0x100) is refused
                assert (code >> 9) & 0x7F == detail and 0x414D0000 < code < 2**31
                codes.add(code)
    assert len(codes) == 4 * len(service._TASK_DEFINITION_CODES)


def test_host_attaches_the_windowless_console_before_any_other_step(monkeypatch):
    from amplifier_web import windows_hidden_console
    order = []
    monkeypatch.setattr(windows_hidden_console, "ensure_hidden_console",
                        lambda: order.append("console") or {"status": "attached"})

    def read(home):
        order.append("task")
        raise service.WindowsServiceError("stop here")

    monkeypatch.setattr(service, "_read", read)
    with pytest.raises(service.WindowsServiceError):
        service._host(spec(supervised=True))
    assert order == ["console", "task"]


def test_unqualified_supervised_update_owner_is_closed_before_any_native_read(monkeypatch):
    monkeypatch.setattr(service, "SUPERVISED_UPDATES_QUALIFIED", False)
    monkeypatch.setattr(service, "_read", lambda *a: pytest.fail("closed gate must not inspect native tasks"))
    assert service.update_owner(spec().data_dir) is None


@pytest.mark.parametrize("change", ["legacy", "instances", "missing", "other-pid", "starting"])
def test_supervised_update_requires_the_actual_listening_host(monkeypatch, change):
    from amplifier_web import application_generations, windows_task_runtime
    value = spec(supervised=change != "legacy")
    task = {"state": 4, "instances": 2 if change == "instances" else 1}
    record = None if change == "missing" else {
        "pid": os.getpid() + (1 if change == "other-pid" else 0),
        "phase": "starting" if change == "starting" else "listening"}
    monkeypatch.setattr(service, "SUPERVISED_UPDATES_QUALIFIED", True)
    monkeypatch.setattr(service, "_read", lambda home: (task, value))
    monkeypatch.setattr(windows_task_runtime, "observe", lambda spec: record)
    monkeypatch.setattr(application_generations, "supports", lambda *a: pytest.fail("unverified owner cannot inspect candidate"))
    assert service.update_owner(value.data_dir) is None


def test_supervised_update_owner_preserves_stable_bootstrap(monkeypatch):
    from amplifier_web import application_generations, windows_task_runtime
    value = spec(supervised=True)
    monkeypatch.setattr(service, "SUPERVISED_UPDATES_QUALIFIED", True)
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(windows_task_runtime, "observe",
                        lambda spec: {"pid": os.getpid(), "phase": "listening"})
    seen = []
    monkeypatch.setattr(application_generations, "supports", lambda path: seen.append(str(path)) or True)
    assert service.update_owner(value.data_dir) == value
    assert len(seen) == 1


def test_supervised_release_admission_is_enabled_not_inferred_from_registration():
    assert service.SUPERVISED_UPDATES_QUALIFIED is True


def test_launch_roots_are_public_paths_not_arbitrary_environment():
    value = spec(launch_roots={"AMPLIFIER_HOME": r"C:\Private\shared",
                              "UV_CACHE_DIR": r"C:\Private\cache"})
    assert service.TaskSpec.decode(value.encoded()) == value
    for roots in ({"OPENAI_API_KEY": "secret"}, {"PATH": r"C:\Other"},
                  {"AMPLIFIER_HOME": "relative"}, {"UV_CACHE_DIR": "C:\\bad\npath"}):
        with pytest.raises(ValueError):
            spec(launch_roots=roots)


@pytest.mark.parametrize("change", [None, "legacy-entry", "missing-entry", "corrupt-entry",
                                   "foreign-pid", "starting", "two-instances", "wrong-python"])
def test_background_target_discovery_uses_exact_owned_task_not_uv_global_state(tmp_path, monkeypatch, change):
    from pathlib import Path
    from amplifier_web import application_generations, windows_files, windows_task_runtime
    monkeypatch.setattr(service, "SUPERVISED_UPDATES_QUALIFIED", False)
    prefix = tmp_path / "private-host"
    (prefix / "Scripts").mkdir(parents=True)
    python = prefix / "Scripts/pythonw.exe"
    python.write_bytes(b"test interpreter")
    other = prefix / "Scripts/other.exe"
    other.write_bytes(b"other")
    launcher = prefix / ("Scripts/amplifier-unified.exe" if change == "legacy-entry"
                         else "Scripts/amplifier.exe")
    if change != "missing-entry":
        launcher.write_bytes(b"not executable" if change == "corrupt-entry" else b"MZ launcher")
    if change == "corrupt-entry":
        (prefix / "Scripts/amplifier-unified.exe").write_bytes(b"MZ old launcher")
    value = spec(supervised=True)
    # Native path/type/private checks are tested independently; this portable
    # seam isolates actual task/host binding and never grants restart capability.
    object.__setattr__(value, "python", str(python))
    monkeypatch.setattr(service, "_read", lambda home: (
        {"state": 4, "instances": 2 if change == "two-instances" else 1}, value))
    monkeypatch.setattr(windows_task_runtime, "observe", lambda spec: {
        "pid": os.getpid() + (1 if change == "foreign-pid" else 0),
        "phase": "starting" if change == "starting" else "listening"})
    monkeypatch.setattr(windows_task_runtime, "current_process_record", lambda home: {"pid": os.getpid()})
    monkeypatch.setattr(service.sys, "executable", str(other if change == "wrong-python" else python))
    monkeypatch.setattr(service, "_launch_python", lambda spec: (str(python), None))
    monkeypatch.setattr(windows_files, "address", Path)
    seen = []
    @contextmanager
    def directory(path, **kwargs):
        seen.append((path, kwargs))
        yield SimpleNamespace(read_private=lambda name, limit: (path / name).read_bytes())
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(application_generations, "bootstrap_identity",
                        lambda path: {"prefix": str(path), "digest": "0" * 64})
    if change in (None, "legacy-entry"):
        assert service.installed_target(value.data_dir) == (prefix, launcher)
        assert len(seen) == 2
        assert service.SUPERVISED_UPDATES_QUALIFIED is False
    elif change in ("missing-entry", "corrupt-entry"):
        expected = FileNotFoundError if change == "missing-entry" else service.WindowsServiceError
        with pytest.raises(expected):
            service.installed_target(value.data_dir)
        assert len(seen) == 2
    else:
        with pytest.raises(service.WindowsServiceError):
            service.installed_target(value.data_dir)
        assert not seen


def test_foreground_discovery_does_not_contact_scheduler(monkeypatch):
    from amplifier_web import windows_task_runtime
    monkeypatch.setattr(windows_task_runtime, "current_process_record", lambda home: None)
    monkeypatch.setattr(service, "_read", lambda *a: pytest.fail("foreground must not query Scheduler"))
    assert service.installed_target(spec().data_dir) is None


def test_free_threaded_interpreter_is_not_ordinary_python(monkeypatch):
    monkeypatch.setattr(service.sys, "version_info", (3, 13))
    monkeypatch.setattr(service.sysconfig, "get_config_var", lambda key: 1)
    with pytest.raises(service.WindowsServiceError, match="ordinary CPython"):
        service._require_python()


def test_failed_stop_cannot_start_successor_or_remove_task(backend, monkeypatch):
    from amplifier_web import windows_task_runtime
    service.install(spec().data_dir)
    def fail(*args, **kwargs):
        raise service.WindowsServiceError("stop outcome unknown")
    monkeypatch.setattr(windows_task_runtime, "request_stop", fail)
    backend["calls"].clear()
    with pytest.raises(service.WindowsServiceError, match="unknown"):
        service.command("restart", spec().data_dir)
    assert backend["calls"] == ["query"] and backend["xml"] is not None


def test_failed_registration_verification_does_not_start_task(backend, monkeypatch):
    original = service._scheduler
    def altered(op, sid, **kwargs):
        value = original(op, sid, **kwargs)
        if op == "create":
            value["xml"] = value["xml"].replace("InteractiveToken", "S4U")
        return value
    monkeypatch.setattr(service, "_scheduler", altered)
    with pytest.raises(service.WindowsServiceError):
        service.install(spec().data_dir)
    assert backend["calls"] == ["query", "create"]


@pytest.mark.skipif(os.name != "nt", reason="Native Windows command-line parser required")
def test_native_argv_unicode_and_quoting_roundtrip():
    import ctypes
    from ctypes import wintypes
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    expected = [spec().python, "-I", "-m", "amplifier_web.windows_service", "--run", spec().encoded()]
    count = ctypes.c_int()
    pointer = shell.CommandLineToArgvW(subprocess.list2cmdline(expected), ctypes.byref(count))
    assert pointer
    try:
        assert list(pointer[:count.value]) == expected
    finally:
        kernel.LocalFree(pointer)


def test_owned_launch_rotates_previous_launcher_output_before_replacing(monkeypatch):
    import asyncio
    from amplifier_web import windows_files, windows_jobs, windows_task_runtime as runtime

    value = spec(supervised=True)
    files = {runtime.LAUNCHER_LOG: b"prior launcher failure\n"}

    class Pinned:
        def read_private(self, name, *, limit):
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        def publish_private(self, name, content, *, replace):
            assert replace is True
            files[name] = content

    @contextmanager
    def directory(path, **kwargs):
        yield Pinned()

    class Stream:
        def __init__(self, payload):
            self._chunks = [payload] if payload else []

        async def read(self, size):
            return self._chunks.pop(0) if self._chunks else b""

    class Owner:
        tree_empty = True
        io_finalized = True
        stdin = SimpleNamespace(close=lambda: None)

        def __init__(self):
            self.stdout = Stream(b"new launcher failure\n")
            self.stderr = Stream(b"")

        @classmethod
        async def start(cls, argv, **kwargs):
            return cls()

        async def wait(self):
            return SimpleNamespace(guard_returncode=0, payload_returncode=1, active_processes=0, output_discarded=False)

        async def close(self):
            return None

    monkeypatch.setattr(windows_jobs, "WindowsOwnedProcess", Owner)
    monkeypatch.setattr(runtime, "read", lambda s: None)
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    monkeypatch.setattr(windows_files, "directory", directory)

    observed, code, failed = asyncio.run(service._launch_owned_host(value, value.python, None))
    assert (observed, code, failed) == (None, 1, True)
    assert files[runtime.LAUNCHER_LOG] == b"new launcher failure\n"
    assert files[runtime.rotated_log_name(runtime.LAUNCHER_LOG, 1)] == b"prior launcher failure\n"


@pytest.mark.skipif(os.name != "nt" or os.environ.get("AMPLIFIER_TEST_WINDOWS_TASKS") != "1",
                    reason="Opt-in only: AMPLIFIER_TEST_WINDOWS_TASKS=1 on an interactive Windows test account")
def test_native_synthetic_task_create_run_exit_remove(tmp_path):
    # This is a transport probe, NOT Unified host/sign-out/readiness acceptance.
    # Never register the production task name or run the real application.
    sid = service._owner()
    name = "AmplifierUnified-Test-" + uuid.uuid4().hex
    probe = spec(sid=sid, python=sys.executable, data_dir=str(tmp_path / "synthetic-data"),
                 workspace=str(tmp_path), state_home=str(tmp_path / "synthetic-state"))
    root = ET.fromstring(service.task_xml(probe))
    root.find(f"{service._q('RegistrationInfo')}/{service._q('URI')}").text = "\\" + name
    root.find(f"{service._q('RegistrationInfo')}/{service._q('Description')}").text = "synthetic transport probe"
    action = root.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Arguments')}")
    action.text = subprocess.list2cmdline(["-I", "-S", "-c", "import time; time.sleep(5)"])
    xml = ET.tostring(root, encoding="unicode")
    assert service._scheduler("query", sid, name=name)["exists"] is False
    # Cleanup always reconciles the exact unique task after a lost receipt.
    try:
        created = service._scheduler("create", sid, name=name, xml=xml)
        # Exercise the real scheduler's XML normalization against the ownership
        # parser, without ever registering or running the ordinary task.
        normalized = ET.fromstring(created["xml"])
        normalized.find(f"{service._q('RegistrationInfo')}/{service._q('URI')}").text = "\\" + service.task_name(sid)
        normalized.find(f"{service._q('RegistrationInfo')}/{service._q('Description')}").text = (
            service.SOURCE + ":" + probe.encoded())
        normalized.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Arguments')}").text = probe.arguments()
        assert service.owned_spec(ET.tostring(normalized, encoding="unicode"), sid) == probe
        service._scheduler("start", sid, name=name, previous=created["xml"])
        deadline = time.monotonic() + 10
        while True:
            current = service._scheduler("query", sid, name=name)
            if current["state"] == 4 and current["instances"] == 1:
                break
            assert time.monotonic() < deadline, "Synthetic task did not run in this interactive account"
            time.sleep(.1)
        deadline = time.monotonic() + 15
        while current["instances"]:
            assert time.monotonic() < deadline, "Synthetic task did not finish; exact task retained"
            time.sleep(.1)
            current = service._scheduler("query", sid, name=name)
    finally:
        current = service._scheduler("query", sid, name=name)
        if current["exists"]:
            actual = ET.fromstring(current["xml"])
            for date in actual.findall(f"{service._q('RegistrationInfo')}/{service._q('Date')}"):
                actual.find(service._q("RegistrationInfo")).remove(date)
            # Do not stop/remove a task that changed into something else during
            # the probe, even if a foreign definition kept our random task name.
            assert service._tree(actual) == service._tree(root), (
                "Synthetic task changed; retained task needs explicit reconciliation: " + name)
            service._scheduler("remove", sid, name=name, previous=current["xml"])
    assert service._scheduler("query", sid, name=name)["exists"] is False
