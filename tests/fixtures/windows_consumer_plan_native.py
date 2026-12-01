"""Native check for a Windows runner of CI: the release gate reads a plan that the real producer made there.

One installation of a published release wheel, made as the release job
`windows-consumer` makes it: `uv pip install <wheel>` with no pins. The real
producer `scripts/windows_consumer_release.py build` makes the plan from that
installation. Then the release tool's own command line `verify-consumer` runs
three times against that plan:

1. Evidence with the installation's commits: the command accepts the plan (a control).
2. The host resolution has Amplifier Foundation at another commit: the command refuses.
3. The runtime graph has Amplifier Foundation at another commit: the command refuses.

Stand-ins: in a release run the host resolution and the runtime graph come from
two Linux environments of that run. Here both come from this one Windows
installation. The host rows are the plan's rows. The runtime graph is the
tool's own reading of the install records.

Not shown here: a release run, the artifact downloads of its job `release`, and
that job's step condition. The installation is of the published wheel, so a
change of the app's own requirements reaches this check only with a newer
RELEASE. The installation resolves those requirements at its moment: for a
component that the wheel requires at a branch, the plan has the branch's commit
of that moment.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts/release_qualification.py"
SOURCE = "https://github.com/microsoft/amplifier-unified"
# The publisher's release file, by its published digest. Move this block to a newer
# release when this wheel no longer installs or the producer no longer reads it.
RELEASE = {"version": "0.106.0", "sha256": "5d89c247b7ba19aa0264516036d17a26e314a17ea05de05d9683a2f84e97b94c",
           "revision": "89de72c3a635f9e000cbb049c6bca3d525ade6e6"}
NAME = "amplifier-foundation"
# Any commit other than the one that the plan has for Amplifier Foundation. Nothing installs it; the gate
# compares text.
OTHER = "e37a946b64854eb39c09a3857ce2bc366ff297e0"
# Each command that this file starts itself (see started) gets a time limit: its own, and at most what
# is left of this time, counted from the import of this file. This time is below the workflow step's
# limit of 15 minutes. The purpose: a timeout is recorded in result.json and not cut off by that limit.
# The step's limit can still end the check without result.json:
# - Not limited as a whole: the download (its timeout is for single socket operations); the commands
#   that the release tool starts in this process (in receipts and in prepare: it reads the checkout's
#   commit and the installation's packages); the file work.
# - Python on Windows waits for the output of a command that it ended. A program that the command
#   started can hold that output open.
LIMIT = 12 * 60
STARTED = time.monotonic()
# The last line of a refusal, after one line for each difference.
STOP = "\nThis run stops before it publishes. If a branch moved during this run, run all jobs again."


def load(path):
    spec = importlib.util.spec_from_file_location("release_qualification_under_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def left(limit):
    """The seconds that one command may take: its own limit, and at most what is left of the check's time."""
    remaining = LIMIT - (time.monotonic() - STARTED)
    if remaining <= 0:
        raise RuntimeError(f"The check did not end in {LIMIT // 60} minutes.")
    return min(limit, remaining)


def span(seconds):
    return f"{seconds} second" if seconds == 1 else f"{seconds} seconds"


def started(name, arguments, limit, **options):
    """Run one command with a time limit and give its result.

    The limit is for the command and its output together. When they do not end in that time, Python calls
    kill() for the command's own process, which can have ended already. It does not end a program that the
    command started.
    """
    seconds = left(limit)
    try:
        return subprocess.run([*map(str, arguments)], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=seconds, **options)
    except subprocess.TimeoutExpired:
        if seconds == limit:
            raise RuntimeError(f"{name} or its output did not end in {span(limit)}.") from None
        raise RuntimeError(f"{name} or its output did not end in what was left of the check's "
                           f"{LIMIT // 60} minutes (at most {span(math.ceil(seconds))}).") from None


def command(tool, *arguments):
    """The release workflow's command line, with the checkout as the working directory."""
    return started(f"{Path(tool).name} {arguments[0]}", [sys.executable, tool, *arguments], 120, cwd=ROOT)


def evidence(tool, folder, resolved):
    """Host evidence in the form of the job `prepare`, bound by the tool's own `candidate` command."""
    folder.mkdir(parents=True)
    load(tool).write(folder / "resolution.json", {"ok": True, "resolved": resolved})
    (folder / "qualified-overrides.txt").write_text("native check\n", encoding="utf-8")
    (folder / "development.lock").write_text("native check\n", encoding="utf-8")
    result = command(tool, "candidate", "--evidence", folder)
    if result.returncode != 0:
        raise RuntimeError(f"The tool's candidate command ended with exit status {result.returncode}: "
                           + result.stderr[-2000:])
    return result.stdout.strip().splitlines()[-1]


def receipts(tool, folder, candidate, graph):
    """The runtime graph and the receipt that binds it to the candidate."""
    module = load(tool)
    folder.mkdir(parents=True)
    snapshot = {"build": "native-check", "graph": graph}
    module.write(folder / "qualified-runtime.json", snapshot)
    module.write(folder / "runtime.json", {"schema": 1, "candidate": candidate, "lane": "runtime",
                                           "revision": module.identity(ROOT)["revision"],
                                           "runtime": module.digest(snapshot)})


def normal(name):
    """A package name in the gate's form. An install record has the name as the package's metadata writes it."""
    return re.sub(r"[-_.]+", "-", name.lower())


def moved(rows, owner):
    """The same rows with the one row of Amplifier Foundation at the other commit, in either row form.

    That row must be from Git: the gate compares no commit of a row from another source.
    """
    result = json.loads(json.dumps(rows))
    found = [row for row in result if normal(row["name"]) == NAME]
    if len(found) != 1:
        raise RuntimeError(f"{owner} does not have exactly one row of {NAME}.")
    row = found[0]
    if "direct" in row:
        origin, key = (row["direct"] or {}).get("vcs_info") or {}, "commit_id"
        git = origin.get("vcs") == "git"
    else:
        origin, key, git = row, "revision", bool(row.get("url"))
    if not git:
        raise RuntimeError(f"{owner} does not have {NAME} from Git.")
    origin[key] = OTHER
    return result


def cases(work, plan_path, records, tool=TOOL):
    """Run the gate three times against one plan. Each case records what it required."""
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    host = [{key: value for key, value in row.items() if key != "delivery"}
            for row in plan["graph"] if row["name"] != "amplifier-unified"]
    installed = {normal(row["name"]): row["revision"] for row in host if row.get("url")}
    if installed.get(NAME) == OTHER:
        raise RuntimeError("The plan has Amplifier Foundation at the fixture's other commit. Change OTHER.")
    # Before the tool runs: the plan and the installation each have the one row of Amplifier Foundation, from Git.
    host_other, records_other = moved(host, "The plan"), moved(records, "The installation")
    same = evidence(tool, work / "host-same", host)
    other = evidence(tool, work / "host-other", host_other)
    receipts(tool, work / "runtime-same", same, records)
    receipts(tool, work / "runtime-same-for-other-host", other, records)
    receipts(tool, work / "runtime-other", same, records_other)
    first = f"The Windows setup file has {NAME} at {installed[NAME]}. "
    wanted = [
        ("control: the evidence has the installation's commits", "host-same", same, "runtime-same", None),
        ("the host resolution has Amplifier Foundation at another commit", "host-other", other,
         "runtime-same-for-other-host", first + f"This run's host resolution has it at {OTHER}." + STOP),
        ("the runtime graph has Amplifier Foundation at another commit", "host-same", same, "runtime-other",
         first + f"The environment of this run's runtime tests has it at {OTHER}." + STOP),
    ]
    results = []
    for label, host_folder, candidate, receipt_folder, refusal in wanted:
        result = command(tool, "verify-consumer", "--evidence", work / host_folder, "--candidate", candidate,
                         "--plan", plan_path, "--receipts", work / receipt_folder)
        lines = result.stdout.splitlines()
        if refusal is None:
            passed = (result.returncode == 0
                      and all(any(line.startswith(f"{item} {commit}: the same commit") for line in lines)
                              for item, commit in installed.items())
                      and lines[-1:] == [f"{len(installed)} Git components of the Windows setup file "
                                         "were compared. None differs."])
        else:
            passed = result.returncode != 0 and refusal in result.stderr
        results.append({"case": label, "required": "accepted" if refusal is None else "refused: " + refusal,
                        "returncode": result.returncode, "passed": passed,
                        "output": (result.stdout + result.stderr)[-3000:]})
    return {"gitComponents": installed, "cases": results, "ok": all(item["passed"] is True for item in results)}


def run(*arguments, limit, **options):
    name = f"{Path(str(arguments[0])).name} {arguments[1]}"
    result = started(name, arguments, limit, **options)
    if result.returncode != 0:
        raise RuntimeError(f"{name} failed: " + (result.stdout + result.stderr)[-3000:])


def wheel(work):
    """The publisher's release file. Only the bytes with the published digest are kept."""
    path = work / f"amplifier_unified-{RELEASE['version']}-py3-none-any.whl"
    with urllib.request.urlopen(f"{SOURCE}/releases/download/v{RELEASE['version']}/{path.name}",
                                timeout=left(120)) as response:
        raw = response.read(64 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != RELEASE["sha256"]:
        raise RuntimeError("The downloaded wheel is not the published release file.")
    path.write_bytes(raw)
    return path


def prepare(work):
    """One installation, as the release job makes it, and the real producer's plan of it."""
    # A real installation and a compiler run. A guard against accidental use: GitHub Actions sets
    # GITHUB_ACTIONS to "true" in a workflow run. The line does not prove that the machine is a runner
    # of CI. The producer requires Windows.
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError('GITHUB_ACTIONS is not "true". This check installs a wheel and runs a compiler; '
                           "it does neither without that setting.")
    release = wheel(work)
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is not on PATH.")
    environment = work / "windows-consumer-app"
    python = environment / "Scripts/python.exe"
    run(uv, "venv", "--python", "3.13", environment, limit=300)
    run(uv, "pip", "install", "--python", python, release, limit=600)
    run(uv, "pip", "check", "--python", python, limit=120)
    run(sys.executable, ROOT / "scripts/windows_consumer_release.py", "build", "--wheel", release,
        "--python", python, "--revision", RELEASE["revision"], "--output", work / "windows-consumer",
        limit=300, cwd=ROOT)
    return work / "windows-consumer/windows-consumer-plan.json", load(TOOL).graph(python)


def subject_temp():
    # The uploaded evidence may live on ReFS. The installed release reads its
    # payload through the native NTFS reader, so its subject must not live there.
    return load(Path(__file__).with_name("manual_app_handoff_native.py")).canonical_temp()


def main():
    temporary = Path(os.environ["RUNNER_TEMP"]).resolve()
    folder = temporary / "consumer-plan-evidence"
    report = {"release": RELEASE, "stage": "installation", "ok": False}
    subject = None
    try:
        subject = tempfile.TemporaryDirectory(prefix="consumer-plan-", dir=subject_temp())
        work = Path(subject.name)
        report.update(subjectRoot=str(work), subjectParent="checked-user-TEMP", subjectRemoved=False)
        plan_path, records = prepare(work)
        # The real installed producer's successful probe read its payload with
        # windows_read_files.open_file, including its local NTFS volume check.
        report["subjectFilesystem"] = "NTFS"
        raw = plan_path.read_bytes()
        plan = json.loads(raw)
        if (plan.get("version"), plan.get("source")) != (RELEASE["version"], RELEASE["revision"]):
            has = " and ".join(f"{key} {plan[key]}" if key in plan else f"no {key}" for key in ("version", "source"))
            raise RuntimeError(f"The plan has {has}. This check's release has version {RELEASE['version']} "
                               f"and revision {RELEASE['revision']}.")
        # The control must cover a component that is in a subdirectory of its repository.
        if not any(row.get("subdirectory") for row in plan["graph"]):
            raise RuntimeError("The plan has no component in a subdirectory of its repository.")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / plan_path.name).write_bytes(raw)
        report.update(stage="cases", planSha256=hashlib.sha256(raw).hexdigest(), packages=len(plan["graph"]))
        report.update(cases(work / "cases", plan_path, records))
        report["stage"] = "complete"
    except Exception as error:  # the report must say where the check ended
        report.update(ok=False, error=f"{type(error).__name__}: {error}"[:4000])
    finally:
        if subject is not None:
            try:
                subject.cleanup()
                report["subjectRemoved"] = not Path(subject.name).exists()
            except Exception as error:
                report.update(ok=False, cleanupError=type(error).__name__)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2))
    return 0 if report["ok"] is True and report["stage"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
