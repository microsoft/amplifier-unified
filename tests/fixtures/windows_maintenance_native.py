"""Selected app activation and normal launcher refresh as the disposable user.

The local candidate artifact is stamped with a distinct fixture revision and a
selection .pth. Its code is the tested head. Only release HTTP acquisition and
the update preference/selection are fixture inputs, not production paths.
"""
import csv
from dataclasses import replace
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
import zipfile


def wait(read, accept, seconds, label):
    end = time.monotonic() + seconds
    while True:
        value = read()
        if accept(value):
            return value
        if time.monotonic() >= end:
            raise AssertionError(label + ": " + str(value)[-5000:])
        time.sleep(1)


def run(stage, root, prepared, again):
    from amplifier_web import windows_service as service, windows_service_lifetime as life
    from amplifier_web import windows_recovery_task as recovery, windows_app_recovery as app
    from amplifier_web.windows_files import directory
    from amplifier_web.deployment import write_private
    home = root / "app"
    before, main = service._read(home)
    assert main and before["instances"] == 1
    original_main = before["xml"]
    original_port = __import__("amplifier_web.windows_installation", fromlist=["saved_port"]).saved_port(home)
    manifest = home / "config/services/w8-maintenance.json"
    seam = "import sys; sys.path.insert(0, " + repr(str(stage / "tests/fixtures")) + "); import windows_selected_maintenance\n"
    source_wheel = root / prepared["wheel"]
    fixture_revision = hashlib.sha256((prepared["revision"] + ":selected-maintenance").encode()).hexdigest()[:40]
    folder = root / "temp/maintenance-artifact"
    with directory(folder, owned_root=root, create=True):
        pass
    wheel = folder / source_wheel.name
    # Keep the source wheel immutable. RECORD is rebuilt for the fixture-only
    # source stamp and selection input; no checked-out version file is edited.
    with zipfile.ZipFile(source_wheel) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    stamp = json.loads(entries["amplifier_web/release-source.json"])
    stamp["revision"] = fixture_revision
    entries["amplifier_web/release-source.json"] = json.dumps(stamp).encode()
    entries["w8_selected_maintenance.pth"] = seam.encode()
    record = next(name for name in entries if name.endswith(".dist-info/RECORD"))
    rows = []
    import base64
    for name, raw in sorted(entries.items()):
        if name != record:
            rows.append([name, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("="), str(len(raw))])
    stream = io.StringIO()
    csv.writer(stream, lineterminator="\n").writerows([*rows, [record, "", ""]])
    entries[record] = stream.getvalue().encode()
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, raw in entries.items():
            archive.writestr(name, raw)
    value = {"go": True, "wheel": str(wheel), "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
             "version": prepared["version"], "revision": fixture_revision, "sourceHead": prepared["revision"]}
    write_private(manifest, json.dumps(value), owned_root=home)
    life.SELECTED = True
    # This explicit test enrollment seam is not the production accepted-start
    # hook. F will qualify adoption from an old installation separately.
    with life.store(main) as pinned:
        now = int(time.time())
        life.write(pinned, main, {"schema": 1, "registration": main.registration_id, "ownerSid": main.sid,
            "enrolled": True, "intent": uuid.uuid4().hex, "stopped": False, "manual": True,
            "starts": [], "lastTime": now})
    site = Path(main.python).parent.parent / "Lib/site-packages"
    (site / "w8_selected_maintenance.pth").write_text(seam, encoding="utf-8")
    service.command("restart", home)
    wait(lambda: manifest.with_suffix(".loaded").is_file(), bool, 45,
         "selected fixture startup did not pass protected-account admission")

    def accepted():
        error = manifest.with_suffix(".error")
        assert not error.exists(), error.read_text() if error.exists() else ""
        receipt = app.read(main)
        return receipt

    receipt = wait(accepted, lambda r: r and r["status"] == "acknowledged"
                   and r.get("ownerIntent"), 1200, "selected ordinary app activation did not acknowledge")
    ready = again.cli(root, "service", "status", "--wait", "60", "--json", timeout=120)
    assert again.healthy(ready), ready
    assert service._read(home)[0]["xml"] == original_main
    from amplifier_web import application_generations as generations
    selected = generations.active(home)
    assert selected["revision"] == fixture_revision
    assert receipt["restart"]["target"]["generation"] == selected["generation"]
    # Refresh copies the artifact to the canonical top-level filename. The
    # original candidate wheel there has a different digest; retain it safely.
    source_wheel.rename(folder / ("original-" + source_wheel.name))
    python = Path(selected["prefix"]) / "Scripts/python.exe"
    refreshed = again.execute([python, "-I", "-B", "-m", "amplifier_web.windows_launcher_refresh",
                              "--data-dir", home], cwd=root, timeout=1200)
    assert refreshed["exitCode"] == 0 and refreshed["json"]["ok"], refreshed
    assert refreshed["json"].get("state") == "refreshed", refreshed
    final = again.cli(root, "service", "status", "--wait", "60", "--json", timeout=120)
    assert again.healthy(final), final
    assert service._read(home)[0]["xml"] == original_main
    assert __import__("amplifier_web.windows_installation", fromlist=["saved_port"]).saved_port(home) == original_port
    with life.store(main, writing=False) as pinned:
        choice = life.read(pinned, main)
    assert not choice["stopped"] and 1 <= len(choice["starts"]) <= 3
    # Retire the feature helper before the inherited synthetic-rights and
    # ordinary consumer journey continue; leave main up and choice wanted.
    recovery.remove(main)
    return {"ordinaryAppActivation": "PASS", "ordinaryLauncherRefresh": "PASS",
            "sameMainXml": True, "samePort": original_port, "selectedFixtureOnly": True,
            "automaticReservations": choice["starts"], "ownerIntent": choice["intent"],
            "artifactSourceHead": prepared["revision"], "fixtureRevision": fixture_revision,
            "appReceipt": receipt["status"], "refreshResult": refreshed["json"]["state"],
            "limits": "Local artifact acquisition and explicit enrollment/selection seam; not old-install F acceptance"}