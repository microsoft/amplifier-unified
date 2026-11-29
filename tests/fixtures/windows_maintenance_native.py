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
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile

FIXTURE_VERSION = "0.999.0"


def stamp_wheel(source, target, revision, seam):
    """A distinct unpublished fixture release, never new bytes at an old version."""
    with zipfile.ZipFile(source) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    old_info = next(name.split("/")[0] for name in entries if name.endswith(".dist-info/RECORD"))
    new_info = "amplifier_unified-" + FIXTURE_VERSION + ".dist-info"
    entries = {new_info + name[len(old_info):] if name.startswith(old_info + "/") else name: raw
               for name, raw in entries.items()}
    stamp = json.loads(entries["amplifier_web/release-source.json"])
    stamp.update(revision=revision, version=FIXTURE_VERSION)
    entries["amplifier_web/release-source.json"] = json.dumps(stamp).encode()
    init, count = re.subn(r'(?m)^__version__\s*=\s*["\'][^"\']+["\']',
                          '__version__ = "' + FIXTURE_VERSION + '"',
                          entries["amplifier_web/__init__.py"].decode())
    assert count == 1
    entries["amplifier_web/__init__.py"] = init.encode()
    metadata, count = re.subn(r"(?m)^Version: [^\r\n]+", "Version: " + FIXTURE_VERSION,
                              entries[new_info + "/METADATA"].decode())
    assert count == 1
    entries[new_info + "/METADATA"] = metadata.encode()
    entries["w8_selected_maintenance.pth"] = seam.encode()
    record = new_info + "/RECORD"
    import base64
    rows = [[name, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("="), str(len(raw))]
            for name, raw in sorted(entries.items()) if name != record]
    stream = io.StringIO()
    csv.writer(stream, lineterminator="\n").writerows([*rows, [record, "", ""]])
    entries[record] = stream.getvalue().encode()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, raw in entries.items():
            archive.writestr(name, raw)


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
    wheel = folder / ("amplifier_unified-" + FIXTURE_VERSION + "-py3-none-any.whl")
    # Keep the source wheel immutable. RECORD is rebuilt for the fixture-only
    # source stamp and selection input; no checked-out version file is edited.
    stamp_wheel(source_wheel, wheel, fixture_revision, seam)
    value = {"go": True, "wheel": str(wheel), "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
             "version": FIXTURE_VERSION, "revision": fixture_revision, "sourceHead": prepared["revision"]}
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
    python = Path(selected["prefix"]) / "Scripts/python.exe"
    refreshed = again.execute([python, "-I", "-B", __file__, str(home)], cwd=root, timeout=1200)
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


async def observed_refresh(home):
    from amplifier_web import windows_launcher_refresh as refresh, application_generations as generations
    from amplifier_web import app_component_graph as components
    from amplifier_web.updates import process
    from amplifier_web.update_diagnostics import probe_record
    target = generations.active(home)
    validated = json.loads((target["folder"] / "validated.json").read_text())
    wanted = {row["name"]: row for row in validated["componentGraph"]}
    observations = []

    async def observed(*args, **kw):
        output = await process(*args, **kw)
        if args[1:3] == ("-I", "-c"):
            probe = probe_record(output)
            if probe:
                observations.append({"probeOk": probe.get("ok"), "version": probe.get("version")})
            else:
                try:
                    actual = components.normalized(json.loads(output), artifact=validated["artifact"])
                    fields = ("name", "version", "revision", "delivery")
                    observations.append({"graphDiff": [
                        {"name": row["name"], "actual": {k: row.get(k) for k in fields},
                         "expected": {k: wanted.get(row["name"], {}).get(k) for k in fields}}
                        for row in actual if row != wanted.get(row["name"])][:20]})
                except (TypeError, ValueError, KeyError):
                    pass
        return output

    result = await refresh.refresh(refresh.TaskService(home), home, process=observed)
    return {**result, "fixtureObservations": observations}


if __name__ == "__main__":
    import asyncio
    result = asyncio.run(observed_refresh(Path(sys.argv[1])))
    print(json.dumps(result), flush=True)
    raise SystemExit(0 if result["ok"] else 1)