"""Exercise the real Windows startup transport against the caller's owned distro.

The keeper here is a synthetic process, not an installed Amplifier host. This
qualifies the production Task Scheduler registration/action and stop behavior;
it does not relabel an earlier sealed host artifact or simulate a Windows logon.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import uuid


def qualify(*, output, distro, command, linux, python, decoded):
    if (sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("AMPLIFIER_CONSUMER_WSL_TRIAL") != "hosted-disposable"):
        raise RuntimeError("Use the owned imported distro on the explicitly opted-in hosted Windows runner")
    if not distro.startswith("AmplifierQualification-"):
        raise ValueError("This fixture only accepts the outer fixture's task distro")
    source = Path(__file__).resolve().parents[2] / "amplifier_web/consumer_wsl.py"
    spec = importlib.util.spec_from_file_location("qualified_wsl_startup", source)
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    identity = uuid.uuid4().hex
    user = "amplifierstartup"
    marker = "/home/" + user + "/started"
    launcher = "/home/" + user + "/keeper"
    report = {"schemaVersion": 1, "ok": False, "installationId": identity,
              "distro": distro, "installedHostQualified": False, "actualLogonQualified": False,
              "observations": [], "cleanup": {}}
    windows = None
    attempted = False
    payload = None
    try:
        linux(["useradd", "--create-home", "--uid", "20072", "--shell", "/bin/bash", user], "startup-user")
        # The launcher records its ordinary Linux account and remains attached.
        # It is deliberately a fixture, not an edit to the sealed host payload.
        body = "#!/bin/sh\nset -eu\nid -u > " + marker + "\nwhile :; do sleep 1; done\n"
        python("from pathlib import Path; import os; p=Path(" + repr(launcher) + "); p.write_text(" + repr(body)
               + "); p.chmod(0o755); os.chown(p,20072,20072)", "startup-keeper")
        value = {"installationId": identity, "distro": distro, "user": user, "uid": 20072, "launcher": launcher}
        windows = owner.call({"op": "probe"})
        payload = {"installationId": identity, "sid": windows["sid"]}
        attempted = True
        registered = owner.call({**payload, "op": "register", "binding": json.dumps(value, sort_keys=True),
                                 "xml": owner.task_xml(value, windows), "helper": owner.SCRIPT})
        if registered.get("registered") is not True:
            raise RuntimeError("The exact production task did not register")
        report["taskName"] = registered["taskName"]
        command(["--terminate", distro], "startup-before-replay-stop", timeout=60)
        status = owner.call({**payload, "op": "status"})
        if status["state"] != "distro-stopped":
            raise RuntimeError("Reading startup status booted or misidentified the stopped distro")
        report["observations"].append({"phase": "stopped-before-start", "state": status["state"], "hostReady": status["hostReady"]})
        owner.call({**payload, "op": "start"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = owner.call({**payload, "op": "status"})
            if status["state"] == "keepalive-running":
                break
            time.sleep(1)
        else:
            raise RuntimeError("The registered task never held its selected WSL invocation")
        # Only after the task has started the distro do we enter it to inspect
        # the marker; an inspection command cannot make the startup test pass.
        account = decoded(linux(["cat", marker], "startup-account").stdout)
        if account != "20072":
            raise RuntimeError("The task used a different Linux account")
        report["observations"].append({"phase": "explicit-task-replay", "state": status["state"], "linuxUid": 20072})
        command(["--terminate", distro], "startup-explicit-stop", timeout=60)
        deadline = time.monotonic() + 20
        samples = 0
        while time.monotonic() < deadline:
            status = owner.call({**payload, "op": "status"})
            if status["state"] != "distro-stopped":
                raise RuntimeError("Startup revived the explicitly stopped distro")
            samples += 1
            time.sleep(1)
        report["observations"].append({"phase": "after-explicit-stop", "state": "distro-stopped", "samples": samples,
                                        "automaticRestart": False})
        report["ok"] = True
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        if attempted:
            try:
                # The outer fixture owns this exact imported distro. Ending
                # its synthetic keeper leaves every preexisting distro alone.
                command(["--terminate", distro], "startup-cleanup-stop", timeout=60, check=False)
                deadline = time.monotonic() + 30
                while owner.call({**payload, "op": "status"})["keeperRunning"]:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("The exact task has not settled after its distro stopped")
                    time.sleep(1)
                removed = owner.call({**payload, "op": "remove"})
                report["cleanup"]["taskAbsent"] = removed.get("registered") is False
                report["cleanup"]["helperAbsent"] = not Path(removed["helper"]).exists()
            except Exception as error:
                report["cleanup"]["error"] = type(error).__name__ + ": " + str(error)
        report["ok"] = report["ok"] and report["cleanup"].get("taskAbsent") is True and report["cleanup"].get("helperAbsent") is True
        report["limits"] = ["Production task transport with a synthetic Linux keeper; not packaged host acceptance.",
                            "Explicit task replay, not an actual Windows sign-in or unattended pre-login service.",
                            "No personal distro, global WSL setting, trust store or Windows protection change."]
        (Path(output) / "startup-result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not report["ok"]:
        raise RuntimeError("WSL startup transport qualification failed; inspect startup-result.json")
    return report
