"""D+ mechanisms in the maintained guarded standard-user fixture.

Reuses the saved exact-name/previous-XML transport. Two synthetic tasks only.
The main definition is never changed. This is not installed-product acceptance.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import ctypes as C
from ctypes import wintypes as W
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET

PREFIX = "AmplifierStandardTaskProbe-"
SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$p = [Console]::In.ReadToEnd() | ConvertFrom-Json
if ($p.name -notmatch '^AmplifierStandardTaskProbe-[0-9a-f]{32}-(main|helper)$') { throw 'Not a probe task' }
if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -cne $p.sid) { throw 'Wrong account' }
$s = New-Object -ComObject 'Schedule.Service'; $s.Connect(); $f = $s.GetFolder('\')
function Find {
    try { return $f.GetTask($p.name) }
    catch {
        $e=$_.Exception
        while ($null -ne $e.InnerException) { $e=$e.InnerException }
        if ($e.HResult -ne -2147024894) { throw }
        return $null
    }
}
$t=Find
if ($p.op -ne 'query') {
    if ($null -eq $p.previous) {
        if ($null -ne $t) { throw 'Task appeared' }
    } elseif ($null -eq $t -or $t.Xml -cne $p.previous) { throw 'Task changed' }
}
$effect = 'read'
switch ($p.op) {
    'create' { $t=$f.RegisterTask($p.name,$p.xml,2,$p.sid,$null,3,$null); $effect='created' }
    'replace' { $t=$f.RegisterTask($p.name,$p.xml,4,$p.sid,$null,3,$null); $effect='replaced' }
    'run' { $null=$t.Run($null); $effect='requested' }
    'auto' {
        if ($null -ne $t -and $t.Enabled -and [int]$t.State -eq 3 -and $t.GetInstances(0).Count -eq 0) {
            $null=$t.Run($null); $effect='requested'
        } else { $effect='no-request' }
    }
    'remove' {
        if ($null -ne $t) {
            if ($t.GetInstances(0).Count -ne 0) { throw 'Still running' }
            $f.DeleteTask($p.name,0)
        }
        $effect='removed'
    }
    'query' {}
    default { throw 'Bad operation' }
}
$t=Find
$process=[Diagnostics.Process]::GetCurrentProcess()
$cost=@{pid=$process.Id; cpuMs=$process.TotalProcessorTime.TotalMilliseconds; peakWorkingSet=$process.PeakWorkingSet64}
if ($null -eq $t) { @{exists=$false; effect=$effect; powershell=$cost} | ConvertTo-Json -Depth 4 -Compress }
else {
    @{exists=$true; effect=$effect; xml=$t.Xml; enabled=[bool]$t.Enabled;
      state=[int]$t.State; instances=[int]$t.GetInstances(0).Count;
      lastResult=[long]$t.LastTaskResult; nextRun=$t.NextRunTime.ToString('o'); powershell=$cost} |
        ConvertTo-Json -Depth 4 -Compress
}
"""


def load(path):
    spec = importlib.util.spec_from_file_location("dplus_probe_transport", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wait(read, accept, seconds, why):
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if accept(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(why + ": " + json.dumps(value, default=str)[-1800:])
        time.sleep(.4)


def atomic(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def own_process():
    from amplifier_web.windows_task_runtime import process
    with process(__import__("os").getpid()) as record:
        return {key: record[key] for key in ("pid", "created", "image")}


def in_job(process, job_name):
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes, kernel.OpenJobObjectW.restype = [W.DWORD, W.BOOL, W.LPCWSTR], W.HANDLE
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    kernel.IsProcessInJob.argtypes = [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    job = kernel.OpenJobObjectW(4, False, job_name)
    target = kernel.OpenProcess(0x1000, False, process["pid"])
    if not job or not target:
        raise C.WinError(C.get_last_error())
    try:
        # Identity must match through a retained handle before membership counts.
        from amplifier_web.windows_task_runtime import process as observe
        with observe(process["pid"]) as actual:
            assert actual and actual["created"] == process["created"]
            answer = W.BOOL()
            if not kernel.IsProcessInJob(target, job, C.byref(answer)):
                raise C.WinError(C.get_last_error())
            return bool(answer.value)
    finally:
        kernel.CloseHandle(target)
        kernel.CloseHandle(job)


def new_job(child, name):
    # Only a fresh child's handle can be assigned. No process-table walk.
    from ctypes import wintypes as W
    class Basic(C.Structure):
        _fields_ = [("processTime", C.c_int64), ("jobTime", C.c_int64), ("flags", W.DWORD),
                    ("minimum", C.c_size_t), ("maximum", C.c_size_t), ("active", W.DWORD),
                    ("affinity", C.c_size_t), ("priority", W.DWORD), ("scheduling", W.DWORD)]
    class Extended(C.Structure):
        _fields_ = [("basic", Basic), ("io", C.c_uint64 * 6), ("processMemory", C.c_size_t),
                    ("jobMemory", C.c_size_t), ("peakProcess", C.c_size_t), ("peakJob", C.c_size_t)]
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes, kernel.CreateJobObjectW.restype = [C.c_void_p, W.LPCWSTR], W.HANDLE
    kernel.SetInformationJobObject.argtypes = [W.HANDLE, C.c_int, C.c_void_p, W.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
    job = kernel.CreateJobObjectW(None, name)
    limits = Extended()
    limits.basic.flags = 0x2000
    if (not job or not kernel.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits))
            or not kernel.AssignProcessToJobObject(job, int(child._handle))):
        raise C.WinError(C.get_last_error())
    return job


def cost():
    class Counters(C.Structure):
        _fields_ = [(name, C.c_uint64) for name in ("readOps", "writeOps", "otherOps", "readBytes", "writeBytes", "otherBytes")]
    class Memory(C.Structure):
        _fields_ = [("size", W.DWORD), ("faults", W.DWORD)] + [(n, C.c_size_t) for n in
            ("peakWorkingSet", "workingSet", "pagedPeak", "paged", "nonpagedPeak", "nonpaged", "pagefile", "peakPagefile")]
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = W.HANDLE
    kernel.GetProcessIoCounters.argtypes = [W.HANDLE, C.POINTER(Counters)]
    psapi = C.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [W.HANDLE, C.c_void_p, W.DWORD]
    io, memory = Counters(), Memory()
    memory.size = C.sizeof(memory)
    assert kernel.GetProcessIoCounters(kernel.GetCurrentProcess(), C.byref(io))
    assert psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), C.byref(memory), C.sizeof(memory))
    return {"cpuMs": time.process_time() * 1000, "peakWorkingSet": memory.peakWorkingSet,
            "io": {n: getattr(io, n) for n, _ in Counters._fields_}, "imports": sorted(sys.modules)}


def payload(base, role, binding):
    import os
    settings = json.loads((base / "settings.json").read_text())
    assert base.name.startswith("dplus-probe-") and settings["base"] == str(base)
    started = time.perf_counter()
    if role == "cut":
        # A disposable controller ends itself, never a PID-based end of a task.
        assert binding in {"before", "after"}
        request = json.loads((base / "retarget.json").read_text())
        if binding == "before":
            os._exit(21)
        answer = load(Path(settings["transport"])).powershell(SCRIPT, request)
        assert answer["exitCode"] == 0, answer
        os._exit(22)  # The parent gets no operation receipt; it must query.
    if role == "main":
        # Hold a real child in a named kill-on-close job; end cooperatively only.
        child = subprocess.Popen([sys.executable, "-I", "-B", __file__, "payload", str(base), "child", binding],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        job = new_job(child, settings["job"])
        atomic(base / ("main-" + uuid.uuid4().hex + ".json"), {**own_process(), "at": time.time(), "role": role, "job": settings["job"]})
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline and not (base / "main.stop").exists():
            time.sleep(.2)
        child.wait(timeout=10)
        assert job
        return
    if role == "child":
        atomic(base / ("child-" + uuid.uuid4().hex + ".json"), {**own_process(), "at": time.time(), "role": role})
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline and not (base / "main.stop").exists():
            time.sleep(.2)
        return
    assert role == "helper" and binding in {"A", "B"}
    record = {**own_process(), "at": time.time(), "binding": binding}
    # Remain alive for the one Job-separation measurement.
    if (base / "helper.hold").exists():
        atomic(base / "helper-live.json", record)
        wait(lambda: (base / "helper.hold").exists(), lambda exists: not exists, 35, "helper was not released")
    pointer = json.loads((base / "pointer.json").read_text())
    choice = json.loads((base / "choice.json").read_text())
    record.update(pointer=pointer, choice=choice)
    if pointer != binding:
        record["effect"] = "stale-no-request"
    elif choice != "allowed":
        record["effect"] = choice + "-no-request"
    else:
        fixture = load(Path(settings["transport"]))
        answer = fixture.powershell(SCRIPT, {"op": "auto", "name": settings["mainName"],
                                           "sid": settings["sid"], "previous": settings["mainXml"]})
        assert answer["exitCode"] == 0, answer
        observed = answer["json"]
        observed["xmlSha256"] = hashlib.sha256(observed.pop("xml", "").encode()).hexdigest()
        record.update(answer=observed, effect=observed["effect"])
    record.update(elapsedMs=(time.perf_counter() - started) * 1000, cost=cost(),
                  wallFromProcessBirthMs=(time.time() -
                      (int(record["created"]) - 116444736000000000) / 10_000_000) * 1000)
    atomic(base / ("helper-" + uuid.uuid4().hex + ".json"), record)


def run(stage, exchange, account, token, *, second=False):
    from amplifier_web import windows_service as service, windows_task_runtime as runtime
    from amplifier_web.windows_files import directory, address
    assert not token["elevated"] and not token["memberOfAdministrators"]
    # Use the installation's private temp ancestry, NOT the administrator-owned exchange.
    install = Path(sys.prefix).parents[1]
    base = install / "temp" / ("dplus-probe-" + account["schedulerProbe"].removeprefix(PREFIX))
    with directory(address(base), owned_root=address(base), create=True):
        pass
    fixture = load(Path(stage) / "tests/fixtures/windows_standard_account_native.py")
    program = Path(stage) / "tests/fixtures/windows_scheduler_rights.py"
    names = {key: account["schedulerProbe"] + "-" + key for key in ("main", "helper")}
    previous = {"main": None, "helper": None}
    facts = []

    def call(which, op, xml=None):
        answer = fixture.powershell(SCRIPT, {"op": op, "name": names[which], "sid": token["sid"],
                                           "previous": previous[which], "xml": xml})
        fixture.need(answer["exitCode"] == 0 and isinstance(answer["json"], dict),
                     "The standard-user two-task operation failed: " + which + " " + op, answer)
        value = answer["json"]
        if value.get("exists"):
            if op == "query" and previous[which]:
                assert value["xml"] == previous[which]
            previous[which] = value["xml"]
        else:
            previous[which] = None
        public = dict(value)
        if "xml" in public and op not in {"create", "replace"}:
            public["xmlSha256"] = hashlib.sha256(public.pop("xml").encode()).hexdigest()
        facts.append({"task": which, "op": op, "at": time.time(), **public})
        return value

    def samples(prefix):
        return sorted([v for p in base.glob(prefix + "-*.json")
                       if len(p.stem) == len(prefix) + 33 and (v := fixture.read_json(p))],
                      key=lambda v: v["at"])

    def settle(which):
        return wait(lambda: call(which, "query"), lambda s: s.get("instances", 0) == 0, 40, which + " did not settle")

    if second:
        # D+ no longer needs a disabled-task-across-sign-in measurement.
        return {"finished": True, "multipleSameSidSessions": "not measured; fixture creates one desktop per owner"}

    keep = False
    try:
        for which in names:
            assert not call(which, "query")["exists"], "No task may be adopted"
        atomic(base / "pointer.json", "A")
        atomic(base / "choice.json", "allowed")
        spec = service.TaskSpec(sid=token["sid"], python=str(Path(sys.executable).with_name("pythonw.exe")),
            data_dir=str(base), workspace=str(base), state_home=str(base), tool_path=str(Path(sys.executable).parent),
            registration_id=uuid.uuid4().hex, supervised=True)
        root = ET.fromstring(service.task_xml(spec))
        root.find(f"{service._q('RegistrationInfo')}/{service._q('URI')}").text = "\\" + names["main"]
        args = root.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Arguments')}")
        args.text = subprocess.list2cmdline(["-I", "-B", str(program), "payload", str(base), "main", "A"])
        main = call("main", "create", ET.tostring(root, encoding="unicode"))
        main_xml = main["xml"]
        settings = {"base": str(base), "mainName": names["main"], "mainXml": main_xml,
                    "sid": token["sid"], "transport": str(Path(stage) / "tests/fixtures/windows_standard_account_native.py"),
                    "job": "Local\\" + account["schedulerProbe"]}
        atomic(base / "settings.json", settings)
        # Exercise main's reader after only the two deliberate fixture substitutions.
        normalized = ET.fromstring(main_xml)
        normalized.find(f"{service._q('RegistrationInfo')}/{service._q('URI')}").text = "\\" + service.task_name(spec.sid)
        normalized.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Arguments')}").text = spec.arguments()
        assert service.owned_spec(ET.tostring(normalized, encoding="unicode"), spec.sid) == spec
        helper_root = ET.fromstring(service.task_xml(spec))
        helper_root.find(f"{service._q('RegistrationInfo')}/{service._q('URI')}").text = "\\" + names["helper"]
        triggers = helper_root.find(service._q("Triggers"))
        triggers.clear()
        timer = ET.SubElement(triggers, service._q("TimeTrigger"))
        repeat = ET.SubElement(timer, service._q("Repetition"))
        ET.SubElement(repeat, service._q("Interval")).text = "PT5M"
        ET.SubElement(timer, service._q("StartBoundary")).text = (datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat(timespec="seconds")
        helper_args = helper_root.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Arguments')}")

        def helper_xml(binding):
            helper_args.text = subprocess.list2cmdline(["-I", "-B", str(program), "payload", str(base), "helper", binding])
            return ET.tostring(helper_root, encoding="unicode")

        call("main", "run")
        wait(lambda: samples("main"), lambda r: len(r) == 1, 30, "main did not publish")
        wait(lambda: samples("child"), lambda r: len(r) == 1, 30, "child did not publish")
        with ExitStack() as stack:
            main_process = samples("main")[0]
            child_process = samples("child")[0]
            retained_main = stack.enter_context(runtime.process(main_process["pid"]))
            retained_child = stack.enter_context(runtime.process(child_process["pid"]))
            assert retained_main["created"] == main_process["created"]
            assert retained_child["created"] == child_process["created"]
            assert in_job(child_process, settings["job"])
            (base / "helper.hold").touch()
            call("helper", "create", helper_xml("A"))
            # Timer, not direct Popen, creates this independent action.
            live = wait(lambda: fixture.read_json(base / "helper-live.json"), bool, 35, "helper timer did not fire")
            retained_helper = stack.enter_context(runtime.process(live["pid"]))
            assert retained_helper["created"] == live["created"]
            assert in_job(live, settings["job"]) is False
            facts.append({"jobProof": {"childInMainOwnedJob": True, "helperInMainOwnedJob": False,
                                        "main": main_process, "child": child_process, "helper": live}})
            (base / "main.stop").touch()
            settle("main")
            assert retained_main["exited"]() and retained_child["exited"]()
            assert not retained_helper["exited"](), "Independent action did not survive normal main Stop"
            atomic(base / "choice.json", "stopped")
            (base / "helper.hold").unlink()
            settle("helper")
        wait(lambda: samples("helper"), lambda r: len(r) >= 1, 10, "first helper receipt absent")
        assert samples("helper")[-1]["effect"] == "stopped-no-request"
        # Stale A cannot act on pointer B, and replacement changes only helper XML.
        atomic(base / "pointer.json", "B")
        atomic(base / "choice.json", "allowed")
        count = len(samples("helper"))
        call("helper", "run")
        settle("helper")
        assert len(samples("helper")) > count and samples("helper")[-1]["effect"] == "stale-no-request"
        target_xml = helper_xml("B")
        atomic(base / "retarget.json", {"op": "replace", "name": names["helper"],
               "sid": token["sid"], "previous": previous["helper"], "xml": target_xml})
        before_xml = previous["helper"]
        for point, exit_code in (("before", 21), ("after", 22)):
            child = subprocess.run([sys.executable, "-I", "-B", str(program), "payload", str(base), "cut", point],
                                   capture_output=True, timeout=45, creationflags=subprocess.CREATE_NO_WINDOW)
            assert child.returncode == exit_code, child.stderr[-1200:]
            observed = fixture.powershell(SCRIPT, {"op": "query", "name": names["helper"], "sid": token["sid"]})
            assert observed["exitCode"] == 0
            actual = observed["json"]["xml"]
            if point == "before":
                assert actual == before_xml
            else:
                desired, exported = ET.fromstring(target_xml), ET.fromstring(actual)
                service._scheduler_defaults(desired, spec.sid)
                service._scheduler_defaults(exported, spec.sid)
                assert service._tree(desired) == service._tree(exported), "Retarget read-back differs"
                previous["helper"] = actual
            facts.append({"controllerSelfExit": point, "exitCode": exit_code,
                          "queriedDefinition": actual})
        assert call("main", "query")["xml"] == main_xml
        (base / "main.stop").unlink()
        count = len(samples("helper"))
        call("helper", "run")
        settle("helper")
        wait(lambda: samples("main"), lambda r: len(r) == 2, 30, "helper did not Run main")
        assert samples("helper")[-1]["effect"] == "requested"
        # Two concurrent checker processes request the same main while healthy.
        children = [subprocess.Popen([sys.executable, "-I", "-B", str(program), "payload", str(base), "helper", "B"],
                    creationflags=subprocess.CREATE_NO_WINDOW) for _ in range(2)]
        for child in children:
            assert child.wait(timeout=30) == 0
        assert len(samples("main")) == 2
        # Raw concurrent Run requests prove native IgnoreNew, independent of policy.
        requests = [subprocess.Popen([service._powershell(), "-NoProfile", "-NonInteractive", "-Command",
            "$s=New-Object -ComObject Schedule.Service;$s.Connect();$null=$s.GetFolder('\\').GetTask('" + names["main"] + "').Run($null)"],
            creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for _ in range(2)]
        for child in requests:
            assert child.wait(timeout=30) == 0
        assert len(samples("main")) == 2
        # Real PT5M interval: the same main remains healthy through a helper timer.
        before = len(samples("helper"))
        wait(lambda: samples("helper"), lambda r: len(r) > before, 330, "five-minute helper tick did not arrive")
        assert len(samples("main")) == 2
        timer_receipt = samples("helper")[-1]
        assert timer_receipt["effect"] == "no-request"
        facts.append({"healthyFiveMinuteTick": timer_receipt, "duplicateMainActions": 0})
        # Rebind pointer back to A without retargeting B; B must now do nothing.
        atomic(base / "pointer.json", "A")
        call("helper", "run")
        settle("helper")
        assert samples("helper")[-1]["effect"] == "stale-no-request"
        atomic(base / "pointer.json", "B")
        for mode in ("stopped", "budget-paused", "unknown"):
            atomic(base / "choice.json", mode)
            call("helper", "run")
            settle("helper")
            assert samples("helper")[-1]["effect"] == mode + "-no-request"
        assert call("main", "query")["xml"] == main_xml
        facts.append({"mainXmlUnchanged": True, "receipts": samples("helper"),
                      "limits": ["starting/queued state not forced; native Running before app receipt is a later product case",
                                 "controller self-exit measured before and after native replacement; power loss inside registration is not measured",
                                 "two same-SID desktop sign-ins not measured; fixture creates one desktop per owner",
                                 "no continuous screen capture; no-flash is not proved",
                                 "synthetic pointer is not accepted app-generation policy"]})
        return {"finished": True, "facts": facts, "mainActionCount": len(samples("main")), "token": token}
    finally:
        atomic(base / "choice.json", "stopped")
        (base / "helper.hold").unlink(missing_ok=True)
        (base / "main.stop").touch(exist_ok=True)
        for which in ("helper", "main"):
            current = call(which, "query")
            if current.get("exists"):
                settle(which)
                assert call(which, "remove")["exists"] is False
        atomic(base / "cleanup.json", {"exactNames": names, "confirmedAbsent": True})


if __name__ == "__main__":
    assert len(sys.argv) == 5 and sys.argv[1] == "payload"
    payload(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
