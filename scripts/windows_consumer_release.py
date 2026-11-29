"""Build/bind the unsigned consumer setup from one installed Windows release wheel.

Build tooling only, not target prerequisites or publication authority. The normal
release owner supplies its already-built wheel; this never rebuilds that wheel,
changes a trust store, starts the app or enables supervised updates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_bootstrap_native import consumer_plan, prepare, sources

REPORT = "windows-consumer-release.json"
PLAN = "windows-consumer-plan.json"
SUMS = "WINDOWS_SHA256SUMS"
COMMAND_SOURCE = "build-command/ConsumerCommand.cs"
# The same setup bytes under a name without a version, so that one link always
# gives the current file: releases/latest/download/<STABLE>. It is a copy, not
# another build: it still embeds exactly its own release's plan.
STABLE = "AmplifierUnifiedSetup-windows-x64.exe"

# The selected installation owns archive/RECORD and installed graph observation.
# Run isolated from the checkout, without editing its installed source or receipts.
INSTALLED_PROBE = r'''
import json,platform,sys
from pathlib import Path
from amplifier_web.manual_app_handoff import _payload
from amplifier_web.app_component_graph import GRAPH_PROBE,normalized
from amplifier_web.app_release_artifacts import source_revision
from importlib import metadata
import subprocess
wheel,version,revision,digest=sys.argv[1:]
d=metadata.distribution('amplifier-unified')
assert d.version==version and source_revision(d)==revision
assert Path(d.locate_file('amplifier_web')).resolve().is_relative_to(Path(sys.prefix).resolve())
a={'url':'https://github.com/microsoft/amplifier-unified/releases/download/v'+version+'/'+Path(wheel).name,
   'sha256':digest,'path':wheel}
_payload({'artifact':a,'binding':{'version':version,'revision':revision}})
p=subprocess.run([sys.executable,'-I','-c',GRAPH_PROBE],capture_output=True,text=True,check=True,timeout=30,
                 creationflags=subprocess.CREATE_NO_WINDOW)
graph=normalized(json.loads(p.stdout),artifact=a)
assert sys.platform=='win32' and sys.version_info[:2]==(3,13) and platform.machine().lower() in ('amd64','x86_64')
print(json.dumps({'python':platform.python_version(),'graph':graph,'payloadVerified':True}))
'''


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate_compiler(value):
    if (not isinstance(value, dict) or set(value) != {"path", "sha256", "bytes", "fileVersion", "productVersion"}
            or not isinstance(value["path"], str) or not value["path"].lower().endswith("\\csc.exe")
            or not isinstance(value["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", value["sha256"])
            or type(value["bytes"]) is not int or not 0 < value["bytes"] <= 32 * 1024 * 1024
            or any(not isinstance(value[key], str) or not re.fullmatch(r"[ -~]{1,160}", value[key])
                   for key in ("fileVersion", "productVersion"))):
        raise ValueError("The native build requires its exact compiler hash and version.")
    return value


def compiler_identity(compiler):
    """Observe the build runner's inbox compiler before using it, without executing it."""
    compiler = Path(compiler)
    before = sha(compiler)
    path = str(compiler).replace("'", "''")
    command = ("$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
               "$v=[Diagnostics.FileVersionInfo]::GetVersionInfo('" + path + "'); "
               "@{fileVersion=$v.FileVersion;productVersion=$v.ProductVersion}|ConvertTo-Json -Compress")
    powershell = Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
                            check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    value = {**json.loads(result.stdout), "path": str(compiler), "sha256": before,
             "bytes": compiler.stat().st_size}
    if sha(compiler) != before:
        raise ValueError("The compiler changed while its identity was observed.")
    return validate_compiler(value)


def command_source(script_dir):
    """One compiler input regardless of the checkout's newline convention."""
    return (Path(script_dir) / "windows_consumer_command.cs").read_text(encoding="utf-8").encode("utf-8")


def stage_command_source(script_dir, output):
    path = Path(output) / COMMAND_SOURCE
    path.parent.mkdir()
    path.write_bytes(command_source(script_dir))
    return path


def names(version):
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("A stable selected release version is required.")
    return f"AmplifierUnifiedSetup-{version}-windows-x64.exe"


def wheel_identity(wheel, revision):
    if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("An exact selected source revision is required.")
    with zipfile.ZipFile(wheel) as archive:
        if archive.testzip() is not None:
            raise ValueError("The selected wheel has corrupt payload bytes.")
        stamp = json.loads(archive.read("amplifier_web/release-source.json"))
    if (not isinstance(stamp, dict) or set(stamp) != {"schema", "repository", "version", "revision"}
            or type(stamp["schema"]) is not int or stamp["schema"] != 1
            or stamp["repository"] != "microsoft/amplifier-unified" or stamp["revision"] != revision):
        raise ValueError("The wheel source does not match the selected release.")
    names(stamp["version"])
    if Path(wheel).name != f"amplifier_unified-{stamp['version']}-py3-none-any.whl":
        raise ValueError("The wheel filename differs from its selected version.")
    return stamp


def build(wheel, python, revision, output):
    if sys.platform != "win32":
        raise ValueError("Consumer setup compilation requires the Windows build runner.")
    wheel, python, output = Path(wheel).resolve(), Path(python).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError("Build output must be absent; retain earlier artifacts.")
    stamp = wheel_identity(wheel, revision)
    result = subprocess.run([str(python), "-I", "-B", "-c", INSTALLED_PROBE, str(wheel),
                             stamp["version"], revision, sha(wheel)],
                            cwd=wheel.parent, capture_output=True, text=True, timeout=120,
                            creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    installed = json.loads(result.stdout)
    if installed.get("payloadVerified") is not True:
        raise ValueError("Installed payload verification did not complete.")
    plan = {"schema": 1, "kind": "windows-consumer-preview", "source": revision,
            "version": stamp["version"], "python": installed["python"],
            "artifact": {"url": f"https://github.com/microsoft/amplifier-unified/releases/download/v{stamp['version']}/{wheel.name}",
                         "sha256": sha(wheel), "bytes": wheel.stat().st_size}, "graph": installed["graph"]}
    raw_plan = consumer_plan(plan)
    output.mkdir(parents=True)
    (output / PLAN).write_bytes(raw_plan)
    inputs = prepare(Path(__file__).resolve().parent, output / "build", consumer=plan)
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    compiler_proof = compiler_identity(compiler)
    executable = output / names(stamp["version"])
    subprocess.run([str(compiler), *inputs["compilerOptions"], "/out:" + str(executable),
                    *["/reference:" + name for name in inputs["references"]],
                    *[str(output / "build" / name) for name in inputs["sources"]]],
                   capture_output=True, text=True, timeout=120, check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    (output / STABLE).write_bytes(executable.read_bytes())
    if sha(compiler) != compiler_proof["sha256"]:
        raise ValueError("The compiler changed during native setup compilation.")
    report = {"schema": 1, "source": revision, "version": stamp["version"],
              "wheelSha256": sha(wheel), "planSha256": sha(output / PLAN),
              "exe": {"name": executable.name, "bytes": executable.stat().st_size, "sha256": sha(executable)},
              "buildInputs": inputs["sources"], "compiler": compiler_proof, "installedPayloadVerified": True,
              "signed": False, "publicAcceptance": False}
    (output / REPORT).write_text(json.dumps(report, indent=2) + "\n")
    (output / SUMS).write_text("".join(f"{sha(path)}  {path.name}\n" for path in
                                      [executable, output / STABLE, output / PLAN, output / REPORT]))
    verify(output, wheel, revision, stamp["version"])
    return report


def build_packaged(archive, revision, version, output, *, archive_sha256, manifest_sha256):
    """Compile native setup around the independently delivered complete host.

    The producer runs the ordinary package/graph probe in the selected private
    Windows Python. It never runs pip/uv, mutates the sealed payload, registers
    a service or grants publication/signing approval.
    """
    if sys.platform != "win32":
        raise ValueError("Packaged consumer setup requires its native Windows build runner.")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.consumer_updates import validate_delivery
    archive, output = Path(archive).resolve(), Path(output).resolve()
    names(version)
    if not re.fullmatch("[a-f0-9]{40}", revision) or output.exists():
        raise ValueError("Select an exact source and a new build output directory.")
    if archive.name != f"amplifier-unified-{version}-windows-x86_64.zip":
        raise ValueError("Select the original canonical Windows host archive.")
    delivery = validate_delivery({"url": f"https://github.com/microsoft/amplifier-unified/releases/download/v{version}/{archive.name}",
                                  "sha256": archive_sha256, "manifestSha256": manifest_sha256,
                                  "target": "windows-x86_64"}, version=version, target="windows-x86_64")
    output.mkdir(parents=True)
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    compiler_proof = compiler_identity(compiler)
    script_dir = Path(__file__).resolve().parent
    command = output / "amplifier-unified.exe"
    command_input = stage_command_source(script_dir, output)
    subprocess.run([str(compiler), "/nologo", "/target:exe", "/platform:x64", "/optimize+",
                    "/out:" + str(command), str(command_input)],
                   capture_output=True, text=True, timeout=120, check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    from amplifier_web.windows_consumer_payload import MAX_LAUNCHER_BYTES
    if not 0 < command.stat().st_size <= MAX_LAUNCHER_BYTES:
        raise ValueError("The native command exceeds its private-reader size bound.")
    with tempfile.TemporaryDirectory(prefix="native-host-probe-", dir=output) as work:
        payload = Path(work) / "host"
        stage_archive(archive, payload, expected_archive_sha256=archive_sha256,
                      expected_sha256=manifest_sha256, target="windows-x86_64")
        probe = r'''
import asyncio,json,sys
from pathlib import Path
from amplifier_web.consumer_runtime import load_runtime
from amplifier_web.consumer_updates import qualify_runtime
runtime=load_runtime(Path(sys.argv[1]),expected_sha256=sys.argv[2])
assert runtime.manifest['source']==sys.argv[3] and runtime.manifest['version']==sys.argv[4]
assert runtime.manifest['target']=='windows-x86_64' and sys.platform=='win32'
assert Path(sys.prefix).resolve()==runtime.folder/'python'
result=asyncio.run(qualify_runtime(runtime))
print(json.dumps(result))
'''
        qualified = subprocess.run([str(payload / "python/python.exe"), "-B", "-I", "-c", probe,
                                   str(payload), manifest_sha256, revision, version],
                                  cwd=payload, capture_output=True, text=True, timeout=180, check=True,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        qualification = json.loads(qualified.stdout)
        if qualification.get("probe", {}).get("ok") is not True:
            raise ValueError("The selected complete Windows host did not qualify.")
    plan = {"schema": 2, "kind": "windows-consumer-packaged", "source": revision, "version": version,
            "delivery": delivery, "bytes": archive.stat().st_size}
    (output / PLAN).write_bytes(consumer_plan(plan))
    inputs = prepare(script_dir, output / "build", consumer=plan, command=command.read_bytes())
    executable = output / names(version)
    subprocess.run([str(compiler), *inputs["compilerOptions"], "/out:" + str(executable),
                    *["/reference:" + name for name in inputs["references"]],
                    *[str(output / "build" / name) for name in inputs["sources"]]],
                   capture_output=True, text=True, timeout=120, check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    (output / STABLE).write_bytes(executable.read_bytes())
    if sha(compiler) != compiler_proof["sha256"]:
        raise ValueError("The compiler changed during native setup compilation.")
    report = {"schema": 2, "kind": "windows-consumer-packaged", "source": revision, "version": version,
              "archiveSha256": archive_sha256, "manifestSha256": manifest_sha256,
              "planSha256": sha(output / PLAN), "buildInputs": inputs["sources"], "compiler": compiler_proof,
              "commandSourceSha256": sha(command_input),
              "commandSha256": sha(command), "qualification": qualification,
              "exe": {"name": executable.name, "bytes": executable.stat().st_size, "sha256": sha(executable)},
              "installedPayloadVerified": True, "signed": False, "publicAcceptance": False}
    (output / REPORT).write_text(json.dumps(report, indent=2) + "\n")
    (output / SUMS).write_text("".join(f"{sha(path)}  {path.name}\n" for path in
                                      [executable, output / STABLE, output / PLAN, output / REPORT]))
    from scan_windows_consumer import REPORT as SCAN_REPORT, scan
    scanned = scan(output, archive, output / SCAN_REPORT)
    if scanned["status"] != "clean":
        raise ValueError("Complete Windows delivery did not pass its exact-artifact Defender scan; retain the scan receipt.")
    verify_packaged(output, archive, revision, version, archive_sha256=archive_sha256,
                    manifest_sha256=manifest_sha256)
    return report


def verify_packaged(directory, archive, revision, version, *, archive_sha256, manifest_sha256,
                    script_dir=None):
    """Bind the retained native outputs to the exact standalone host release."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.app_component_graph import digest, validate_graph
    directory, archive = Path(directory), Path(archive)
    script_dir = Path(script_dir or Path(__file__).resolve().parent)
    plan = json.loads((directory / PLAN).read_bytes())
    canonical = consumer_plan(plan)
    if (plan.get("kind") != "windows-consumer-packaged" or plan["source"] != revision or plan["version"] != version
            or (directory / PLAN).read_bytes() != canonical or plan["delivery"]["sha256"] != archive_sha256
            or plan["delivery"]["manifestSha256"] != manifest_sha256 or plan["bytes"] != archive.stat().st_size
            or archive.name != f"amplifier-unified-{version}-windows-x86_64.zip"):
        raise ValueError("The native setup plan differs from the selected standalone host.")
    # Hosted Windows TEMP can use an 8.3 account alias or a junction spelling.
    # Create our private extraction under its canonical directory; retain the
    # archive stager's refusal of linked destination paths.
    temporary_parent = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="verify-native-host-", dir=temporary_parent) as temporary:
        verified = Path(temporary) / "host"
        stage_archive(archive, verified, expected_archive_sha256=archive_sha256,
                      expected_sha256=manifest_sha256, target="windows-x86_64")
        manifest = json.loads((verified / "bundle.json").read_bytes())
        if manifest["version"] != version or manifest["source"] != revision:
            raise ValueError("The selected archive differs from the native setup identity.")
    report = json.loads((directory / REPORT).read_bytes())
    fields = {"schema", "kind", "source", "version", "archiveSha256", "manifestSha256", "planSha256", "buildInputs",
              "commandSourceSha256", "commandSha256", "qualification", "exe", "compiler", "installedPayloadVerified", "signed", "publicAcceptance"}
    if (not isinstance(report, dict) or set(report) != fields or type(report["schema"]) is not int or report["schema"] != 2
            or any(report[key] != plan[key] for key in ("kind", "source", "version"))
            or report["archiveSha256"] != archive_sha256 or report["manifestSha256"] != manifest_sha256
            or report["planSha256"] != sha(directory / PLAN) or report["installedPayloadVerified"] is not True
            or report["signed"] is not False or report["publicAcceptance"] is not False):
        raise ValueError("The native setup build receipt differs from the selected host.")
    validate_compiler(report["compiler"])
    qualified = report["qualification"]
    graph = validate_graph(qualified["componentGraph"])
    flags = ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")
    if (digest(graph) != qualified["componentDigest"] or any(qualified["probe"].get(flag) is not True for flag in flags)
            or qualified["probe"].get("version") != version or qualified["probe"].get("stage") != "complete"
            or qualified.get("extras") != manifest.get("features", [])
            or [row for row in graph if row["name"] == "amplifier-unified"] != [{
                "name": "amplifier-unified", "version": version, "url": "https://github.com/microsoft/amplifier-unified", "revision": revision}]):
        raise ValueError("The native setup qualification differs from the selected host.")
    command = directory / "amplifier-unified.exe"
    command_input = directory / COMMAND_SOURCE
    from amplifier_web.windows_consumer_payload import MAX_LAUNCHER_BYTES
    if (command.is_symlink() or not 0 < command.stat().st_size <= MAX_LAUNCHER_BYTES
            or sha(command) != report["commandSha256"]
            or command_input.is_symlink() or command_input.parent.is_symlink()
            or command_input.read_bytes() != command_source(script_dir)
            or sha(command_input) != report["commandSourceSha256"]):
        raise ValueError("The native command differs from its selected build.")
    inputs = sources(script_dir, consumer=plan, command=command.read_bytes())
    if report["buildInputs"] != {name: {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                                 for name, raw in inputs.items()}:
        raise ValueError("The native setup compiler inputs changed.")
    executable = directory / names(version)
    item = report["exe"]
    if (not isinstance(item, dict) or set(item) != {"name", "bytes", "sha256"} or item["name"] != executable.name
            or type(item["bytes"]) is not int or not 0 < item["bytes"] <= 16 * 1024 * 1024
            or executable.is_symlink() or executable.stat().st_size != item["bytes"]
            or not executable.read_bytes().startswith(b"MZ") or sha(executable) != item["sha256"]):
        raise ValueError("The native setup executable changed.")
    stable = directory / STABLE
    if stable.is_symlink() or sha(stable) != item["sha256"]:
        raise ValueError("The stable native setup download differs from this build.")
    assets = [executable, stable, directory / PLAN, directory / REPORT]
    if (directory / SUMS).read_text() != "".join(f"{sha(item)}  {item.name}\n" for item in assets):
        raise ValueError("The native setup checksums changed.")
    from scan_windows_consumer import REPORT as SCAN_REPORT, verify as verify_scan
    verify_scan(directory, archive, directory / SCAN_REPORT)
    return [*assets, directory / SUMS]


def verify(directory, wheel, revision, version, *, script_dir=None):
    """Bind retained executable/plan to the exact package before publication."""
    directory, wheel = Path(directory), Path(wheel)
    stamp = wheel_identity(wheel, revision)
    if stamp["version"] != version:
        raise ValueError("Consumer artifact version differs from the selected package.")
    report = json.loads((directory / REPORT).read_bytes())
    if (not isinstance(report, dict) or set(report) != {
            "schema", "source", "version", "wheelSha256", "planSha256", "exe", "buildInputs",
            "installedPayloadVerified", "compiler", "signed", "publicAcceptance"}
            or type(report["schema"]) is not int or report["schema"] != 1
            or report["source"] != revision or report["version"] != version
            or report["wheelSha256"] != sha(wheel) or report["installedPayloadVerified"] is not True
            or report["signed"] is not False or report["publicAcceptance"] is not False):
        raise ValueError("Consumer build receipt differs from the selected package.")
    validate_compiler(report["compiler"])
    plan_path = directory / PLAN
    plan = json.loads(plan_path.read_bytes())
    canonical = consumer_plan(plan)
    if (plan_path.read_bytes() != canonical or report["planSha256"] != sha(plan_path)
            or plan["source"] != revision or plan["version"] != version
            or plan["artifact"]["sha256"] != sha(wheel)
            or plan["artifact"]["bytes"] != wheel.stat().st_size):
        raise ValueError("Consumer build plan differs from the selected wheel.")
    selected = sources(Path(script_dir or Path(__file__).resolve().parent), consumer=plan)
    expected_inputs = {name: {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                       for name, raw in selected.items()}
    if report["buildInputs"] != expected_inputs:
        raise ValueError("Consumer compiler inputs differ from the selected source.")
    expected = names(version)
    record = report["exe"]
    path = directory / expected
    if (not isinstance(record, dict) or set(record) != {"name", "bytes", "sha256"}
            or record["name"] != expected or type(record["bytes"]) is not int
            or not 0 < record["bytes"] <= 16 * 1024 * 1024 or path.is_symlink()
            or path.stat().st_size != record["bytes"] or sha(path) != record["sha256"]
            or path.read_bytes()[:2] != b"MZ"):
        raise ValueError("Consumer setup bytes differ from the original build.")
    stable = directory / STABLE
    if (stable.is_symlink() or not stable.is_file() or stable.stat().st_size != record["bytes"]
            or sha(stable) != record["sha256"]):
        raise ValueError("The version-less setup file is not a copy of this release's setup file.")
    assets = [path, stable, plan_path, directory / REPORT]
    expected_sums = "".join(f"{sha(item)}  {item.name}\n" for item in assets)
    if (directory / SUMS).read_text() != expected_sums:
        raise ValueError("Consumer checksums differ from the original build.")
    return [*assets, directory / SUMS]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["build", "verify", "build-packaged", "verify-packaged"])
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--host-archive", type=Path)
    parser.add_argument("--archive-sha256")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--version")
    parser.add_argument("--python", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command in {"build-packaged", "verify-packaged"}:
        if not all((args.host_archive, args.version, args.archive_sha256, args.manifest_sha256)):
            parser.error("build-packaged requires --host-archive, --version and both selected SHA256 digests")
        if args.command == "build-packaged":
            result = build_packaged(args.host_archive, args.revision, args.version, args.output,
                archive_sha256=args.archive_sha256, manifest_sha256=args.manifest_sha256)
        else:
            result = [str(path) for path in verify_packaged(args.output, args.host_archive, args.revision, args.version,
                archive_sha256=args.archive_sha256, manifest_sha256=args.manifest_sha256)]
        print(json.dumps(result))
    elif args.wheel is None:
        parser.error("build and verify require --wheel")
    elif args.command == "build":
        if args.python is None:
            parser.error("build requires the selected installed Windows --python")
        print(json.dumps(build(args.wheel, args.python, args.revision, args.output)))
    else:
        if args.version is None:
            parser.error("verify requires --version")
        print(json.dumps([str(p) for p in verify(args.output, args.wheel, args.revision, args.version)]))


if __name__ == "__main__":
    main()
