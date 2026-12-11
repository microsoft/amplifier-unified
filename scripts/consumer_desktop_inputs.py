"""Bind native composition to completed, exact host and client build runs."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.request import Request, urlopen

CLIENTS = {
    "darwin-aarch64": ("microsoft/amplifier-client-macos", "Amplifier-macOS-development"),
    "darwin-x86_64": ("microsoft/amplifier-client-macos", "Amplifier-macOS-development"),
    "windows-x86_64": ("bkrabach/amplifier-client-windows", "unsigned-windows-preview-x64"),
}


def validate_run(run: dict, *, repository: str, source: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError("Choose an exact committed source.")
    if (run.get("repository", {}).get("full_name") != repository or run.get("head_sha") != source
            or run.get("status") != "completed" or run.get("conclusion") != "success"):
        raise ValueError("The selected build has not passed for this repository and exact source.")


def validate_application_run(run: dict, *, source: str, attempt: str) -> dict:
    """Bind original release preparation, independently of native tooling."""
    validate_run(run, repository="microsoft/amplifier-unified", source=source)
    if (not re.fullmatch(r"[1-9][0-9]*", str(attempt))
            or str(run.get("run_attempt")) != str(attempt)
            or not re.fullmatch(r"[1-9][0-9]*", str(run.get("id")))
            or run.get("path") != ".github/workflows/release.yml"):
        raise ValueError("Select the exact original application release preparation attempt.")
    return {"repository": "microsoft/amplifier-unified", "revision": source,
            "run_id": str(run["id"]), "run_attempt": str(attempt),
            "workflow": run["path"], "status": run["status"], "conclusion": run["conclusion"]}


def validate_host_run(run: dict, jobs: list[dict], *, source: str, target: str) -> None:
    """A failed unrelated architecture is not evidence about this download."""
    if target not in CLIENTS or run.get("conclusion") not in {"success", "failure"}:
        raise ValueError("The selected host build was not completed normally.")
    validate_run({**run, "conclusion": "success"}, repository="microsoft/amplifier-unified", source=source)
    selected = [job for job in jobs if job.get("name", "").startswith(f"native ({target},")]
    freeze_name = "freeze"
    if target.startswith("windows-") and any(job.get("name") == "freeze-windows" for job in jobs):
        freeze_name = "freeze-windows"
    freezes = [job for job in jobs if job.get("name") == freeze_name]
    if (len(selected) != 1 or len(freezes) != 1
            or any(job.get("status") != "completed" or job.get("conclusion") != "success"
                   for job in [*selected, *freezes])):
        raise ValueError("This exact host target and its source collection have not passed.")


def validate_materialized_host_run(run: dict, jobs: dict, artifacts: dict, *,
                                   source: str, target: str, run_id: str, attempt: str) -> dict:
    """Select retained Mac build inputs, never a qualified or publishable host.

    A separate signing run must still qualify its actual signed Work worker.
    Keep an interrupted original's conclusions in that run's input provenance.
    """
    if target not in {"darwin-aarch64", "darwin-x86_64"}:
        raise ValueError("Materialized-only admission is limited to the Mac signing inputs.")
    selection, evidence = _retained_host_input(run, jobs, artifacts, source=source,
        target=target, run_id=run_id, attempt=attempt)
    return {**selection, "materialization": {"scope": "materialized-runtime-only", **evidence}}


def validate_successful_host_target(run: dict, jobs: dict, artifacts: dict, *,
                                    source: str, target: str, run_id: str, attempt: str) -> dict:
    """Admit acquisition of one successful target without relabeling its run.

    Work fixture cleanup is part of the required platform step. The downloaded
    candidate still needs its full graph and actual first-chat/cleanup receipts
    verified before publication; Actions metadata cannot supply them.
    """
    selection, evidence = _retained_host_input(run, jobs, artifacts, source=source,
        target=target, run_id=run_id, attempt=attempt)
    if evidence["targetConclusion"] != "success":
        raise ValueError("Successful-target acquisition requires the whole selected job to pass.")
    work_name = {
        "linux": "Run actual Work first chat with all external networking disabled",
        "darwin": "Run actual Work first chat under macOS loopback-only policy",
        "windows": "Check the sealed Windows Work worker without installing a service",
    }[target.split("-", 1)[0]]
    steps = evidence["steps"]
    work = [step for step in steps if step["name"] == work_name]
    if (len(work) != 1 or work[0]["status"] != "completed" or work[0]["conclusion"] != "success"
            or type(work[0]["number"]) is not int or work[0]["number"] <= 0):
        raise ValueError("The exact platform Work and owned cleanup step must have passed.")
    materialized, uploaded = (next(step["number"] for step in steps if step["name"] == name)
        for name in ("Materialize native wheels and seal the complete payload",
                     "Retain exact candidate assets and finite producer evidence"))
    if not materialized < work[0]["number"] < uploaded:
        raise ValueError("The platform Work check must follow materialization and precede upload.")
    return {**selection, "successfulTarget": {
        "scope": "successful-target-acquisition-only", **evidence}}


def _retained_host_input(run: dict, jobs: dict, artifacts: dict, *,
                         source: str, target: str, run_id: str, attempt: str) -> tuple[dict, dict]:
    """Bind a terminal original and retained artifact without declaring readiness."""
    repository = "microsoft/amplifier-unified"
    terminal = {"success", "failure", "cancelled"}
    if (target not in {f"{system}-{machine}" for system in ("darwin", "linux", "windows")
                      for machine in ("aarch64", "x86_64")}
            or not re.fullmatch(r"[a-f0-9]{40}", source)
            or not re.fullmatch(r"[1-9][0-9]*", str(run_id))
            or not re.fullmatch(r"[1-9][0-9]*", str(attempt))
            or str(run.get("id")) != str(run_id)
            or str(run.get("run_attempt")) != str(attempt)
            or run.get("head_sha") != source
            or run.get("repository", {}).get("full_name") != repository
            or run.get("head_repository", {}).get("full_name") != repository
            or run.get("path") != ".github/workflows/consumer-host-candidates.yml"
            or run.get("status") != "completed" or run.get("conclusion") not in terminal):
        raise ValueError("Select the exact terminal native materialization source and attempt.")

    def listing(page, key):
        rows = page.get(key)
        if (not isinstance(rows, list) or type(page.get("total_count")) is not int
                or page["total_count"] != len(rows) or any(not isinstance(row, dict) for row in rows)):
            raise ValueError("Complete original job and artifact listings are required.")
        return rows

    rows = listing(jobs, "jobs")
    selected = [job for job in rows if job.get("name", "").startswith(f"native ({target},")]
    freeze_name = "freeze-windows" if target.startswith("windows-") else "freeze"
    freezes = [job for job in rows if job.get("name") == freeze_name]
    if len(selected) != 1 or len(freezes) != 1:
        raise ValueError("Select one exact native target and source collection.")
    native, freeze = selected[0], freezes[0]
    for job in (native, freeze):
        if (str(job.get("run_id")) != str(run_id) or str(job.get("run_attempt")) != str(attempt)
                or job.get("head_sha") != source or type(job.get("id")) is not int or job["id"] <= 0
                or job.get("status") != "completed" or job.get("conclusion") not in terminal):
            raise ValueError("Native job evidence belongs to another source or attempt.")
    if freeze["conclusion"] != "success":
        raise ValueError("The original source collection has not passed.")
    steps = native.get("steps")
    if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
        raise ValueError("Original materialization and upload steps are required.")
    required = []
    for name in ("Materialize native wheels and seal the complete payload",
                 "Retain exact candidate assets and finite producer evidence"):
        matches = [step for step in steps if step.get("name") == name]
        if (len(matches) != 1 or matches[0].get("status") != "completed"
                or matches[0].get("conclusion") != "success"
                or type(matches[0].get("number")) is not int or matches[0]["number"] <= 0):
            raise ValueError("The exact native materialization and artifact upload must have passed.")
        required.append(matches[0]["number"])
    if required[0] >= required[1]:
        raise ValueError("The original artifact upload must follow materialization.")
    assets = [asset for asset in listing(artifacts, "artifacts")
              if asset.get("name") == "consumer-host-" + target]
    if len(assets) != 1:
        raise ValueError("Select one original materialized runtime artifact.")
    asset = assets[0]
    try:
        started, created, ended, job_started, job_ended = (
            datetime.fromisoformat(value.replace("Z", "+00:00")) for value in
            (run["run_started_at"], asset["created_at"], run["updated_at"],
             native["started_at"], native["completed_at"]))
        within_attempt = (all(value.tzinfo is not None for value in
                              (started, created, ended, job_started, job_ended))
                          and started <= job_started <= created <= job_ended <= ended)
    except (KeyError, AttributeError, TypeError, ValueError):
        within_attempt = False
    if (asset.get("expired") is not False or type(asset.get("id")) is not int or asset["id"] <= 0
            or asset.get("workflow_run", {}).get("id") != int(run_id)
            or asset.get("workflow_run", {}).get("head_sha") != source
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", str(asset.get("digest", "")))
            or not within_attempt):
        raise ValueError("The retained artifact does not belong to this original materialization attempt.")
    return {"repository": repository, "revision": source, "run_id": str(run_id),
            "run_attempt": str(attempt), "artifactId": asset["id"], "artifact": asset["name"],
            "transportSha256": asset["digest"].removeprefix("sha256:")}, {
                "runConclusion": run["conclusion"],
                "targetConclusion": native["conclusion"], "freezeJobId": freeze["id"],
                "nativeJobId": native["id"],
                "steps": [{key: step.get(key) for key in ("name", "number", "status", "conclusion")}
                          for step in steps]}


def selected_host(folder: Path, *, target: str, source: str, signed_source: str = "",
                  signed_run: str = "", original_run: str = "") -> dict:
    if target not in CLIENTS or not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError("Choose a supported native target and exact host source.")
    if signed_source or signed_run:
        return selected_signed_host(folder, target=target, source=source,
                                    producer_source=signed_source, producer_run=signed_run,
                                    original_run=original_run)
    candidate = json.loads((folder / "candidate.json").read_bytes())
    version = candidate.get("version", "")
    if (candidate.get("target") != target or candidate.get("revision") != source
            or not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or any(not isinstance(candidate.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", candidate[key])
                   for key in ("sha256", "manifestSha256"))):
        raise ValueError("The host artifact differs from the selected build.")
    # Never reuse an absolute build-machine path from a downloaded receipt.
    archive = folder / "archive" / f"amplifier-unified-{version}-{target}.zip"
    if archive.is_symlink() or not archive.is_file():
        raise ValueError("The canonical host archive is missing.")
    return {**candidate, "archive": str(archive.resolve())}


def selected_signed_host(folder: Path, *, target: str, source: str, producer_source: str,
                         producer_run: str, original_run: str) -> dict:
    """Use the original signed ZIP, never sign or reseal an inventoried payload.

    The caller verifies the producer run through GitHub before downloading. This
    binds that run's finite receipt to its original inputs and actual bytes; the
    canonical bundle verifier still checks the complete payload at composition.
    """
    if (target not in {"darwin-aarch64", "darwin-x86_64"}
            or not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, producer_source))
            or not all(re.fullmatch(r"[0-9]+", value) for value in (producer_run, original_run))):
        raise ValueError("Select the exact signed producer and original host build.")
    receipt = json.loads((folder / "SIGNED-HOST-INFO.json").read_bytes())
    version = receipt.get("version", "")
    original = receipt.get("original_inputs", {})
    reuse = receipt.get('runtimeReuse')
    signing = receipt.get("signing", {})
    qualification = receipt.get("qualification", {})
    if (receipt.get("schema_version") != 1 or receipt.get("product") != "amplifier-unified"
            or receipt.get("source") != source or receipt.get("target") != target
            or not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or receipt.get("producer") != {"repository": "microsoft/amplifier-client-macos",
                                           "revision": producer_source, "run_id": producer_run}
            or original.get("repository") != "microsoft/amplifier-unified"
            or (reuse is None and original.get("source") != source) or original.get("run_id") != original_run
            or signing.get("kind") != "DeveloperID"
            or any(signing.get(key) is not True for key in
                   ("nativeSignaturesVerified", "notarized", "archiveUnchanged"))
            or qualification.get("firstChatNetworkBlocked") is not True):
        raise ValueError("The signed host receipt differs from its selected, qualified producer.")
    chosen = {}
    for key, suffix in (("archive", ".zip"), ("manifest", ".manifest.json")):
        item = receipt.get(key, {})
        name = f"amplifier-unified-{version}-{target}{suffix}"
        checksum = item.get("sha256", "")
        path = folder / "archive" / name
        if (item.get("name") != name or not isinstance(checksum, str)
                or not re.fullmatch(r"[a-f0-9]{64}", checksum)
                or path.is_symlink() or not path.is_file()):
            raise ValueError("The signed host's original asset is missing or substituted.")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise ValueError("The signed host's original asset bytes changed.")
        chosen[key] = (path, checksum)
    manifest = json.loads(chosen["manifest"][0].read_bytes())
    if any(manifest.get(key) != receipt[key] for key in ("product", "version", "source", "target")):
        raise ValueError("The signed manifest differs from its selected host.")
    if receipt["archive"].get("bytes") != chosen["archive"][0].stat().st_size:
        raise ValueError("The signed host archive size changed.")
    if reuse is not None:
        from consumer_native_qualification import load, verify
        from amplifier_web.consumer_bundles import MAX_MANIFEST_BYTES
        candidate = load(folder / 'candidate.json')
        retained = load(folder / 'inputs/original-manifest.json', limit=MAX_MANIFEST_BYTES)
        if (not isinstance(reuse, dict) or candidate.get('qualification', {}).get('runtimeReuse') != reuse
                or candidate.get('manifestSha256') != chosen['manifest'][1]
                or retained.get('source') != original.get('source')
                or reuse.get('producer', {}).get('run_id') != original_run
                or receipt.get('host_producer') != {key: reuse.get('producer', {}).get(key)
                    for key in ('repository', 'revision', 'run_id', 'run_attempt')}):
            raise ValueError('The signed host lost its retained runtime provenance')
        verify(candidate['qualification'], manifest=manifest,
               manifest_sha256=chosen['manifest'][1], inputs=folder / 'inputs')
    return {"version": version, "revision": source, "target": target,
            "archive": str(chosen["archive"][0].resolve()), "sha256": chosen["archive"][1],
            "manifestSha256": chosen["manifest"][1], "signedProducer": receipt["producer"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=CLIENTS, required=True)
    parser.add_argument("--host-source", required=True)
    parser.add_argument("--host-run", required=True)
    parser.add_argument("--client-source", required=True)
    parser.add_argument("--client-run", required=True)
    parser.add_argument("--baseline-source", default="")
    parser.add_argument("--baseline-run", default="")
    parser.add_argument("--signed-source", default="")
    parser.add_argument("--signed-run", default="")
    args = parser.parse_args()
    if bool(args.baseline_source) != bool(args.baseline_run):
        raise ValueError("Select both the baseline source and its original build run.")
    if (bool(args.signed_source) != bool(args.signed_run)
            or args.signed_run and not args.target.startswith("darwin-")):
        raise ValueError("Select both the original Mac signing source and its passing run.")
    token = os.environ["GH_TOKEN"]
    client, artifact = CLIENTS[args.target]
    selections = [("microsoft/amplifier-unified", args.host_source, args.host_run),
                  (client, args.client_source, args.client_run)]
    if args.baseline_run:
        selections.append(("microsoft/amplifier-unified", args.baseline_source, args.baseline_run))
    if args.signed_run:
        selections.append(("microsoft/amplifier-client-macos", args.signed_source, args.signed_run))
    for repository, source, run in selections:
        if not re.fullmatch(r"[0-9]+", run):
            raise ValueError("Choose a numeric original build run.")
        request = Request(f"https://api.github.com/repos/{repository}/actions/runs/{run}",
                          headers={"Authorization": "Bearer " + token,
                                   "Accept": "application/vnd.github+json"})
        with urlopen(request, timeout=30) as response:
            observed = json.load(response)
        if repository == "microsoft/amplifier-unified":
            request = Request(f"https://api.github.com/repos/{repository}/actions/runs/{run}/jobs?per_page=100",
                              headers=dict(request.header_items()))
            with urlopen(request, timeout=30) as response:
                jobs = json.load(response)
            if jobs["total_count"] > len(jobs["jobs"]):
                raise ValueError("The complete selected host job evidence was not returned.")
            validate_host_run(observed, jobs["jobs"], source=source, target=args.target)
        else:
            validate_run(observed, repository=repository, source=source)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"client_repository={client}\nclient_artifact={artifact}\n")
        output.write("host_repository=" + ("microsoft/amplifier-client-macos" if args.signed_run else "microsoft/amplifier-unified") + "\n")
        output.write("host_artifact=" + ("amplifier-unified-signed-host-" if args.signed_run else "consumer-host-") + args.target + "\n")
        output.write("host_run=" + (args.signed_run or args.host_run) + "\n")


if __name__ == "__main__":
    main()
