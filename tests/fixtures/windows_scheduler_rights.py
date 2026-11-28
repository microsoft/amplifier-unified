"""Synthetic task rights under the maintained standard-user fixture.

No real installation task is touched. Replacement with an instance is measured
here only; the product's no-instance replacement rule is not changed.
"""
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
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
if (-not $p.name.StartsWith('AmplifierStandardTaskProbe-')) { throw 'Not a probe task' }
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
    'disable' { $t.Enabled=$false; $effect='disabled' }
    'enable' { $t.Enabled=$true; $effect='enabled' }
    'run' {
        try { $null=$t.Run($null); $effect='requested' }
        catch { $effect='refused'; $runError=$_.Exception.HResult }
    }
    'remove' {
        if ($t.GetInstances(0).Count -ne 0) { throw 'Still running' }
        $f.DeleteTask($p.name,0); $effect='removed'
    }
    'query' {}
    default { throw 'Bad operation' }
}
$t=Find
if ($null -eq $t) { @{exists=$false; effect=$effect} | ConvertTo-Json -Compress }
else {
    @{exists=$true; effect=$effect; xml=$t.Xml; enabled=[bool]$t.Enabled;
      state=[int]$t.State; instances=[int]$t.GetInstances(0).Count;
      lastResult=[long]$t.LastTaskResult; nextRun=$t.NextRunTime.ToString('o');
      runError=$runError} | ConvertTo-Json -Compress
}
"""


def wait(read, accept, seconds, why):
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if accept(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(why + ": " + json.dumps(value, default=str)[-1500:])
        time.sleep(.4)


def run(stage, exchange, account, token, *, second=False):
    from amplifier_web import windows_service as service
    from amplifier_web import windows_task_runtime as runtime
    from amplifier_web.windows_files import directory, address
    # The caller admitted the immutable administrator-owned account record.
    assert not token["elevated"] and not token["memberOfAdministrators"]
    name = account["schedulerProbe"]
    assert name.startswith(PREFIX) and len(name) == len(PREFIX) + 32
    base = Path(exchange) / "scheduler-probe"
    with directory(address(base), owned_root=address(base), create=True):
        pass
    own = base / "own.json"
    previous = json.loads(own.read_text()) if own.exists() else None
    facts = []
    helper = Path(stage) / "tests/fixtures/windows_standard_account_native.py"
    # The standard fixture exposes its safe JSON-to-PowerShell transport.
    import importlib.util
    module_spec = importlib.util.spec_from_file_location("rights_transport", helper)
    fixture = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fixture)

    def call(op, xml=None):
        nonlocal previous
        if op != "query" and previous:
            assert previous["name"] == name and previous["sid"] == token["sid"]
        result = fixture.powershell(SCRIPT, {
            "op": op, "name": name, "sid": token["sid"], "xml": xml,
            "previous": previous["xml"] if previous else None,
        })
        fixture.need(result["exitCode"] == 0 and isinstance(result["json"], dict),
                     "The standard-user Scheduler operation failed: " + op, result)
        value = result["json"]
        if value.get("exists"):
            if op == "query" and previous:
                assert value["xml"] == previous["xml"], "Synthetic task changed"
            previous = {"name": name, "sid": token["sid"], "xml": value["xml"]}
            own.write_text(json.dumps(previous), encoding="utf-8")
        elif op == "remove":
            previous = None
        facts.append({"op": op, "at": time.time(), **value})
        return value

    def samples():
        return sorted([row for p in base.glob("payload-*.json")
                       if (row := fixture.read_json(p))], key=lambda row: row["at"])

    def actions():
        return [s for s in samples() if s["role"] == "action"]

    def stop(label):
        (base / (label + ".stop")).touch(exist_ok=True)
        return wait(lambda: call("query"), lambda s: s["instances"] == 0, 30,
                    "Synthetic programs did not stop normally")

    keep = False
    try:
        if second:
            initial = call("query")
            assert initial["enabled"] is False and initial["instances"] == 0
            count = len(actions())
            # A complete one-minute interval in the new desktop session.
            until = time.monotonic() + 65
            while time.monotonic() < until:
                assert len(actions()) == count
                time.sleep(.5)
            assert call("query")["instances"] == 0
            facts.append({"disabledAcrossSignInAndTick": True, "newActions": 0})
            (base / "B.stop").unlink(missing_ok=True)
            enabled = call("enable")
            assert enabled["enabled"] is True
            assert call("run")["effect"] == "requested"
            wait(actions, lambda rows: len(rows) > count, 30, "Enable and Run did not start")
            stop("B")
            assert call("remove")["exists"] is False
            return {"finished": True, "facts": facts}

        assert not call("query")["exists"], "No task is adopted"
        payload = base / "payload.py"
        # Only the run's exact action/child execute this code. Cooperative stop.
        payload.write_text(
            "import json,os,pathlib,subprocess,sys,time,uuid\n"
            "base=pathlib.Path(sys.argv[1]); label=sys.argv[2]; role=sys.argv[3]\n"
            "child=None\n"
            "if role=='action':\n"
            " child=subprocess.Popen([sys.executable,'-I','-B',__file__,str(base),label,'child'],"
            "creationflags=subprocess.CREATE_NO_WINDOW)\n"
            "(base/('payload-'+uuid.uuid4().hex+'.json')).write_text(json.dumps({"
            "'pid':os.getpid(),'parent':os.getppid(),'label':label,'role':role,'at':time.time()}))\n"
            "end=time.monotonic()+600\n"
            "while time.monotonic()<end and not (base/(label+'.stop')).exists(): time.sleep(.2)\n"
            "if child is not None: child.wait(timeout=10)\n", encoding="utf-8")
        spec = service.TaskSpec(
            sid=token["sid"], python=str(Path(sys.executable).with_name("pythonw.exe")),
            data_dir=str(base), workspace=str(base), state_home=str(base), tool_path=str(Path(sys.executable).parent),
            registration_id=uuid.uuid4().hex, supervised=True,
            repeat_start=(datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat(timespec="seconds"))
        root = ET.fromstring(service.task_xml(spec))
        root.find(f"{service._q('RegistrationInfo')}/{service._q('URI')}").text = "\\" + name
        root.find(f"{service._q('RegistrationInfo')}/{service._q('Description')}").text = "Synthetic rights probe " + name
        root.find(f"{service._q('Triggers')}/{service._q('TimeTrigger')}/{service._q('Repetition')}/{service._q('Interval')}").text = "PT1M"
        arguments = root.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Arguments')}")

        def definition(label):
            arguments.text = subprocess.list2cmdline(["-I", "-B", str(payload), str(base), label, "action"])
            return ET.tostring(root, encoding="unicode")

        created = call("create", definition("A"))
        assert created["enabled"] is True
        assert call("query")["xml"] == created["xml"]
        assert call("run")["effect"] == "requested"
        wait(samples, lambda rows: len(rows) == 2, 30, "Action and child did not start")
        with ExitStack() as stack:
            retained = []
            for sample in samples():
                native = stack.enter_context(runtime.process(sample["pid"]))
                assert native and not native["exited"]()
                retained.append((sample, native))
            disabled = call("disable")
            assert disabled["enabled"] is False and disabled["instances"] == 1 and disabled["state"] == 4
            assert call("run")["effect"] == "refused"
            # Cross the first due tick while both exact processes are retained.
            until = time.monotonic() + 22
            while time.monotonic() < until:
                assert all(not n["exited"]() for _, n in retained)
                assert len(samples()) == 2
                time.sleep(.5)
            facts.append({"disablePreservesProcesses": [dict(s, created=n["created"]) for s, n in retained],
                          "newActionsWhileDisabled": 0})
            # Raw Scheduler measurement only. The product still refuses this.
            changed = ET.fromstring(definition("B"))
            changed.find(f"{service._q('Settings')}/{service._q('Enabled')}").text = "false"
            replaced = call("replace", ET.tostring(changed, encoding="unicode"))
            assert replaced["enabled"] is False
            facts.append({"runningActionSurvivesReplace": all(not n["exited"]() for _, n in retained),
                          "instancesAfterReplace": replaced["instances"]})
            assert all(not n["exited"]() for _, n in retained)
            stop("A")
            assert all(n["exited"]() for _, n in retained)
        enabled_at = time.time()
        assert call("enable")["enabled"] is True
        next_action = wait(actions, lambda rows: len(rows) == 2, 85, "The next regular tick did not start")
        assert next_action[-1]["label"] == "B"
        facts.append({"afterEnableDelaySeconds": next_action[-1]["at"] - enabled_at,
                      "newActionLabel": next_action[-1]["label"]})
        assert call("disable")["enabled"] is False
        stop("B")
        keep = True  # Deliberately retained disabled across the fixture's sign-out.
        return {"finished": True, "facts": facts, "retainedDisabledTask": name}
    finally:
        if previous and not keep:
            # Reconcile only the exact registered task; no prefix sweep.
            observed = call("query")
            if observed.get("exists"):
                call("disable")
                for label in ("A", "B"):
                    (base / (label + ".stop")).touch(exist_ok=True)
                wait(lambda: call("query"), lambda s: s["instances"] == 0, 30, "Probe cleanup did not settle")
                assert call("remove")["exists"] is False