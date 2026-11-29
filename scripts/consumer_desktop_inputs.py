"""Bind native composition to completed, exact host and client build runs."""
from __future__ import annotations

import argparse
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


def validate_host_run(run: dict, jobs: list[dict], *, source: str, target: str) -> None:
    """A failed unrelated architecture is not evidence about this download."""
    if target not in CLIENTS or run.get("conclusion") not in {"success", "failure"}:
        raise ValueError("The selected host build was not completed normally.")
    validate_run({**run, "conclusion": "success"}, repository="microsoft/amplifier-unified", source=source)
    selected = [job for job in jobs if job.get("name", "").startswith(f"native ({target},")]
    freezes = [job for job in jobs if job.get("name") == "freeze"]
    if (len(selected) != 1 or len(freezes) != 1
            or any(job.get("status") != "completed" or job.get("conclusion") != "success"
                   for job in [*selected, *freezes])):
        raise ValueError("This exact host target and its source collection have not passed.")


def selected_host(folder: Path, *, target: str, source: str) -> dict:
    if target not in CLIENTS or not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError("Choose a supported native target and exact host source.")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=CLIENTS, required=True)
    parser.add_argument("--host-source", required=True)
    parser.add_argument("--host-run", required=True)
    parser.add_argument("--client-source", required=True)
    parser.add_argument("--client-run", required=True)
    parser.add_argument("--baseline-source", default="")
    parser.add_argument("--baseline-run", default="")
    args = parser.parse_args()
    if bool(args.baseline_source) != bool(args.baseline_run):
        raise ValueError("Select both the baseline source and its original build run.")
    token = os.environ["GH_TOKEN"]
    client, artifact = CLIENTS[args.target]
    selections = [("microsoft/amplifier-unified", args.host_source, args.host_run),
                  (client, args.client_source, args.client_run)]
    if args.baseline_run:
        selections.append(("microsoft/amplifier-unified", args.baseline_source, args.baseline_run))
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


if __name__ == "__main__":
    main()
