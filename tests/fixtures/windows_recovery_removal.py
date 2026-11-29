"""Selected native uninstall boundary in the guarded standard-user installation.

The helper's task and action are real, but its generation is a fixture venv.
Its scheduled action retains production selection off. Full enrolled recovery
and its in-flight binding races belong to the later acceptance slice.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
import uuid
import venv
from unittest.mock import patch


@contextmanager
def prepared(home, report, label):
    from amplifier_web import windows_recovery_task as recovery
    from amplifier_web import windows_service as service, windows_service_lifetime as lifetime
    value, main = service._read(home)
    assert main and value["instances"] == 1
    before = value["xml"]
    observed, existing = recovery.query(main)
    assert existing is None  # This disposable user has no pre-existing helper.
    generation = uuid.uuid4().hex
    prefix = Path(home) / "updates/a" / generation / "tools/amplifier-unified"
    # Private inherited ancestry under the fixture's installation only.
    venv.EnvBuilder(with_pip=False).create(prefix)
    site = prefix / "Lib/site-packages"
    (site / "fixture-installed-app.pth").write_text(str(Path(sys.prefix) / "Lib/site-packages"), encoding="utf-8")
    definition = recovery.RecoverySpec(main.encoded(), "b" * 40, generation,
        str(prefix / "Scripts/pythonw.exe"),
        (datetime.now(timezone.utc) + timedelta(seconds=3)).isoformat(timespec="seconds"))
    real_stop = service._stop
    checks = {"helperRemovedBeforeMainStop": False, "mainXmlUnchangedBeforeRemoval": False,
              "boundary": definition.registered, "selection": "on in this fixture process only",
              "scheduledAction": "production selection off; no accepted-generation recovery claim"}

    def verify_stop(value, spec, **kw):
        helper_now, helper_spec = recovery.query(main)
        assert not helper_now["exists"] and helper_spec is None
        checks["helperRemovedBeforeMainStop"] = True
        assert value["xml"] == before
        checks["mainXmlUnchangedBeforeRemoval"] = True
        with lifetime.store(main, writing=False) as pinned:
            assert lifetime.read(pinned, main)["stopped"]
        return real_stop(value, spec, **kw)

    try:
        recovery.ensure(main, definition)
        installed, actual = recovery.query(main)
        assert actual == definition
        checks["helperRegistered"] = True
        # Overlap the due boundary with the ordinary consumer's uninstall work.
        with patch.object(lifetime, "SELECTED", True), patch.object(service, "_stop", verify_stop):
            yield checks
        assert checks["helperRemovedBeforeMainStop"]
        checks["helperConfirmedAbsent"] = True
        checks["absenceObservedAt"] = "before main Stop; no child is started after data deletion"
        checks["finishedAt"] = time.time()
        report[label] = checks
        print("Recovery removal: " + json.dumps(checks), flush=True)
    finally:
        # Once observed absent before main Stop, no query/cleanup subprocess is
        # needed. Starting PowerShell after delete can recreate this process's
        # installation-bound TEMP folder and obstruct the after-exit removal.
        if not checks["helperRemovedBeforeMainStop"]:
            recovery.remove(main)