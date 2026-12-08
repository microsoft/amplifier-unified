"""Bind one original Linux baseline and reuse the sealed lifecycle in owned WSL."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import zipfile

REPOSITORY = "microsoft/amplifier-unified"
TARGET = "linux-x86_64"


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError("Select an exact stable payload version")
    return tuple(map(int, value.split(".")))


def selected(selection):
    if (set(selection) != {"run", "source", "artifact", "sha256"}
            or not all(re.fullmatch(r"[0-9]+", str(selection.get(key, ""))) for key in ("run", "artifact"))
            or not re.fullmatch(r"[a-f0-9]{40}", selection.get("source", ""))
            or not re.fullmatch(r"[a-f0-9]{64}", selection.get("sha256", ""))):
        raise ValueError("Select the baseline's original run, source, artifact and digest together")


def provenance(selection, run, artifact):
    selected(selection)
    if (run.get("id") != int(selection["run"]) or run.get("run_attempt") != 1
            or run.get("head_sha") != selection["source"] or run.get("status") != "completed"
            or run.get("conclusion") != "success" or run.get("repository", {}).get("full_name") != REPOSITORY
            or run.get("path") != ".github/workflows/consumer-host-candidates.yml"
            or artifact.get("id") != int(selection["artifact"]) or artifact.get("expired") is not False
            or artifact.get("name") != "consumer-host-" + TARGET
            or artifact.get("digest") != "sha256:" + selection["sha256"]
            or artifact.get("workflow_run", {}).get("id") != int(selection["run"])
            or artifact.get("workflow_run", {}).get("head_sha") != selection["source"]):
        raise ValueError("The baseline is not the selected successful original native artifact")


def payload(folder, *, source=None):
    folder = Path(folder)
    value = json.loads((folder / "candidate.json").read_bytes())
    version(value.get("version"))
    if (value.get("target") != TARGET or not re.fullmatch(r"[a-f0-9]{40}", value.get("revision", ""))
            or (source is not None and value["revision"] != source)
            or not all(re.fullmatch(r"[a-f0-9]{64}", value.get(key, "")) for key in ("sha256", "manifestSha256"))):
        raise ValueError("The baseline source, target or payload digests differ")
    stem = "amplifier-unified-" + value["version"] + "-" + TARGET
    archive = folder / "archive" / (stem + ".zip")
    manifest = folder / "archive" / (stem + ".manifest.json")
    if sha(archive) != value["sha256"] or sha(manifest) != value["manifestSha256"]:
        raise ValueError("The selected payload bytes changed")
    raw = manifest.read_bytes()
    model = json.loads(raw)
    with zipfile.ZipFile(archive) as zipped:
        if zipped.namelist().count("bundle.json") != 1 or zipped.read("bundle.json") != raw:
            raise ValueError("The archive differs from its selected manifest")
    if any(model.get(key) != expected for key, expected in
           (("target", TARGET), ("source", value["revision"]), ("version", value["version"]))):
        raise ValueError("The payload manifest identity differs")
    return {**value, "archive": str(archive.resolve()), "manifest": str(manifest.resolve())}


def baseline(folder, candidate=None):
    folder = Path(folder)
    proof = json.loads((folder / "original-baseline.json").read_bytes())
    provenance(proof["selection"], proof["run"], proof["artifact"])
    result = payload(folder, source=proof["selection"]["source"])
    if candidate is not None and (version(result["version"]) >= version(candidate["version"])
                                  or result["revision"] == candidate["revision"]):
        raise ValueError("Use an older, distinct exact baseline payload")
    return result


def installer(folder, receipt):
    name = receipt.get("installer")
    if (receipt.get("kind") != "linux-user-installer" or receipt.get("target") != TARGET
            or not isinstance(name, str) or Path(name).name != name or not name.endswith(".run")):
        raise ValueError("Select the original Linux installer for repair qualification")
    path = Path(folder) / "linux-setup" / name
    if path.is_symlink() or sha(path) != receipt.get("sha256"):
        raise ValueError("The original repair installer changed")
    return path


def declared_configuration(folder, candidate):
    """Use the native producer's exact optional declaration, never saved settings."""
    folder = Path(folder)
    path, proof = folder / "runtime-configuration.json", folder / "producer-inputs.json"
    if not os.path.lexists(proof) and not os.path.lexists(path):
        return None  # Older originals have no explicit full-configuration claim.
    if proof.is_symlink():
        raise ValueError("The producer declaration binding must be an ordinary file")
    inputs = json.loads(proof.read_bytes())
    expected = inputs.get("configurationSha256")
    if expected is None and not os.path.lexists(path):
        return None
    if (not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)
            or inputs.get("source") != candidate["revision"]
            or inputs.get("applicationSource") != candidate["revision"]
            or inputs.get("target") != TARGET):
        raise ValueError("The declared configuration differs from the selected native producer")
    reader = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/collect_consumer_inputs.py"))
    reader["read_configuration"](path, expected_sha256=expected)
    return {"path": path, "sha256": expected}


def acquire(output, selection):
    # gh owns authentication. No credential enters an argument or saved proof.
    selected(selection)
    def api(suffix):
        return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPOSITORY}/actions/{suffix}"]))
    run = api("runs/" + selection["run"])
    artifact = api("artifacts/" + selection["artifact"])
    provenance(selection, run, artifact)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    zipped = output / "original-artifact.zip"
    with zipped.open("xb") as stream:
        subprocess.run(["gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{selection['artifact']}/zip"],
                       stdout=stream, check=True)
    if sha(zipped) != selection["sha256"]:
        raise ValueError("The downloaded original GitHub artifact digest differs")
    with zipfile.ZipFile(zipped) as source:
        def copy(name, limit):
            if source.namelist().count(name) != 1 or source.getinfo(name).file_size > limit:
                raise ValueError("The selected original artifact member is absent, duplicated or too large")
            destination = output / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with source.open(name) as reader, destination.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
        copy("candidate.json", 1024 * 1024)
        candidate = json.loads((output / "candidate.json").read_bytes())
        version(candidate.get("version"))
        stem = "archive/amplifier-unified-" + candidate["version"] + "-" + TARGET
        copy(stem + ".zip", 2 * 1024 ** 3)
        copy(stem + ".manifest.json", 16 * 1024 ** 2)
    (output / "original-baseline.json").write_text(json.dumps(
        {"selection": selection, "run": run, "artifact": artifact}, indent=2) + "\n")
    baseline(output)
    zipped.unlink()  # Verified inner originals and finite remote receipt remain.


def retain_update_diagnostics(destination, linux, decoded, output):
    """Keep a bounded original sanitized receipt before the owned distro exits."""
    receipt = {"path": destination + "/result/installed/app/updates/diagnostics.jsonl",
               "limitBytes": 65536, "scope": "original sanitized updater diagnostic tail"}
    try:
        saved = linux(["tail", "-c", "65536", receipt["path"]],
                      "sealed-update-diagnostics", check=False, timeout=30)
        receipt["exitCode"] = saved.returncode
        if saved.returncode == 0:
            raw = decoded(saved.stdout).encode("utf-8")
            if len(raw) > receipt["limitBytes"]:
                raise ValueError("The updater diagnostic tail exceeded its bound")
            path = Path(output) / "sealed-update-diagnostics.jsonl"
            with path.open("xb") as stream:
                stream.write(raw)
            receipt.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    except Exception as error:
        receipt["errorType"] = type(error).__name__
    try:
        with (Path(output) / "diagnostic-retention.json").open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt, indent=2) + "\n")
    except OSError:
        pass  # Diagnostic storage cannot replace the original update failure.


def qualify(*, baseline_artifact, artifact, receipt, home, user, resource, linux, decoded, output,
            upgrade_closure_only=False):
    older = baseline(baseline_artifact, receipt)
    newer = payload(artifact, source=receipt["revision"])
    if any(newer[key] != receipt["delivery"][key] for key in ("sha256", "manifestSha256")):
        raise ValueError("The installer and selected update payload differ")
    selected_installer = installer(artifact, receipt)
    configuration = declared_configuration(artifact, newer)
    if upgrade_closure_only and configuration is None:
        raise ValueError("Upgrade closure only requires the exact producer configuration declaration")
    if (resource.get("home") != home or resource.get("kind") != "owned-consumer-installation-trial"
            or not isinstance(resource.get("uid"), int) or resource["uid"] < 20000
            or not re.fullmatch(r"[a-f0-9]{32}", resource.get("taskId", ""))):
        raise ValueError("Use the original owned WSL account and task identity")
    fixtures = Path(__file__).parent
    destination = home + "/sealed-update"
    copies = {"baseline.zip": Path(older["archive"]), "candidate.zip": Path(newer["archive"]),
              "installer.run": selected_installer,
              "consumer_installed_lifecycle.py": fixtures / "consumer_installed_lifecycle.py",
              "consumer_wsl_service_update.py": fixtures / "consumer_wsl_service_update.py",
              "consumer_script_migration.py": fixtures / "consumer_script_migration.py",
              "consumer_api_model.py": fixtures / "consumer_api_model.py",
              "consumer_linux_network.py": fixtures / "consumer_linux_network.py",
              "consumer_bundles.py": fixtures.parents[1] / "amplifier_web/consumer_bundles.py"}
    if configuration is not None:
        # Keep the helper's existing repository-relative reader; no copied
        # validator or second declaration format belongs to this fixture.
        copies.update({"runtime-configuration.json": configuration["path"],
            "closure-source/tests/fixtures/consumer_first_chat.py": fixtures / "consumer_first_chat.py",
            "closure-source/scripts/collect_consumer_inputs.py": fixtures.parents[1] / "scripts/collect_consumer_inputs.py"})
    linux(["install", "-d", "-m", "700", "-o", user, "-g", user, destination], "update-owned-directory")
    if configuration is not None:
        for relative in ("closure-source/tests/fixtures", "closure-source/scripts"):
            linux(["install", "-d", "-m", "700", "-o", user, "-g", user, destination + "/" + relative],
                  "update-closure-source-directory")
    for name, path in copies.items():
        label = name.replace("/", "-")
        mapped = decoded(linux(["wslpath", "-a", str(path.resolve())], "update-source-" + label).stdout)
        linux(["install", "-m", "400", "-o", user, "-g", user, mapped, destination + "/" + name],
              "update-copy-" + label, timeout=120)
    # The installed old updater and both exact payloads run offline. Only the
    # source of the selected download and readiness failure are fixture inputs.
    code = ("import sys; sys.path.insert(0,sys.argv[1]); import consumer_bundles as b; "
            "b.stage_archive(sys.argv[1]+'/'+sys.argv[4],sys.argv[1]+'/'+sys.argv[5],"
            "expected_archive_sha256=sys.argv[2],expected_sha256=sys.argv[3],target='linux-x86_64')")
    linux(["runuser", "--user", user, "--", "python3", "-B", "-c", code, destination,
           older["sha256"], older["manifestSha256"], "baseline.zip", "seed"], "update-stage-old-interpreter", timeout=240)
    # The observer must not execute from B or name B's program path in argv:
    # either would correctly protect B from the cleanup being qualified.
    linux(["runuser", "--user", user, "--", "python3", "-B", "-c", code, destination,
           newer["sha256"], newer["manifestSha256"], "candidate.zip", "controller"], "update-stage-external-controller", timeout=240)
    original_namespace = decoded(linux(["readlink", "/proc/self/ns/net"], "update-original-network-namespace").stdout)
    if not re.fullmatch(r"net:\[[0-9]+\]", original_namespace):
        raise ValueError("The owning fixture could not observe its original network namespace")
    args = ["runuser", "--user", user, "--", destination + "/seed/python/bin/python3.13", "-B", "-I",
            destination + "/consumer_installed_lifecycle.py", "--archive", destination + "/candidate.zip",
            "--archive-sha256", newer["sha256"], "--manifest-sha256", newer["manifestSha256"],
            "--source", newer["revision"], "--version", newer["version"], "--target", TARGET,
            "--baseline-archive", destination + "/baseline.zip", "--baseline-sha256", older["sha256"],
            "--baseline-manifest-sha256", older["manifestSha256"], "--baseline-source", older["revision"],
            "--baseline-version", older["version"], "--output", destination + "/result",
            "--linux-host-network-namespace", original_namespace, "--stage-service-update"]
    if upgrade_closure_only:
        args.append("--upgrade-closure-only")
    try:
        linux(["unshare", "--net", "sh", "-c", 'ip link set lo up; exec "$@"', "consumer-wsl-update", *args],
              "sealed-update-lifecycle", timeout=600)
    except Exception:
        retain_update_diagnostics(destination, linux, decoded, output)
        raise
    finally:
        # A later success-stage failure must not erase the earlier rollback.
        saved = linux(["cat", destination + "/result/rollback-result.json"],
                      "sealed-rollback-observation", check=False)
        if saved.returncode == 0:
            (Path(output) / "sealed-rollback-observation.json").write_text(
                json.dumps(json.loads(decoded(saved.stdout)), indent=2) + "\n")
    result = json.loads(decoded(linux(["cat", destination + "/result/result.json"], "sealed-update-result").stdout))
    if (result.get("source") != newer["revision"] or result.get("archiveSha256") != newer["sha256"]
            or result.get("baselineVersion") != older["version"] or result.get("candidateVersion") != newer["version"]
            or result.get("finalActiveGeneration") is not None
            or result.get("upgradeClosureOnly", False) is not upgrade_closure_only
            or (upgrade_closure_only and any(result.get(key) != {"status": "not-run", "reason": "upgrade-closure-only"}
                for key in ("stableLauncherAfterPromotion", "runtimeObservationSeconds")))
            or result.get("ordinaryUpdaterRollback") != "verified original payload restored; work gate reopened"):
        raise RuntimeError("The original sealed update and rollback did not complete")
    result["baselineProvenance"] = json.loads((Path(baseline_artifact) / "original-baseline.json").read_bytes())
    (Path(output) / "sealed-update-result.json").write_text(json.dumps(result, indent=2) + "\n")
    staged = json.loads(decoded(linux(["cat", destination + "/result/service-update-stage.json"],
                                     "service-update-stage").stdout))
    if (staged.get("source") != newer["revision"] or staged.get("version") != newer["version"]
            or staged.get("baselineSource") != older["revision"]
            or staged.get("baselineVersion") != older["version"]
            or staged.get("root") != destination + "/result/installed"
            or any(staged.get("delivery", {}).get(key) != newer[key] for key in ("sha256", "manifestSha256"))
            or not staged.get("python", "").startswith(staged["root"] + "/app/updates/")):
        raise ValueError("The successful service update differs from the selected originals")
    (Path(output) / "service-update-stage.json").write_text(json.dumps(staged, indent=2) + "\n")
    service_result = destination + "/result/service-update/result.json"
    scope_args = ["--upgrade-closure-only"] if upgrade_closure_only else []
    observed = None
    try:
        linux(["runuser", "--user", user, "--", "env",
            "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + resource["taskId"],
            "XDG_RUNTIME_DIR=/run/user/" + str(resource["uid"]),
            "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/" + str(resource["uid"]) + "/bus",
            "AMPLIFIER_WEB_HOME=" + staged["root"] + "/app",
            "AMPLIFIER_HOME=" + staged["root"] + "/shared",
            "AMPLIFIER_SESSION_STATE_HOME=" + staged["root"] + "/ownership",
            destination + "/controller/python/bin/python3.13", "-B", "-I", destination + "/consumer_wsl_service_update.py",
            "--resource", home + "/migration-resource.json", "--stage", destination + "/result/service-update-stage.json",
            "--installer", destination + "/installer.run", "--installer-sha256", receipt["sha256"],
            "--output", destination + "/result/service-update", *scope_args], "sealed-service-update", timeout=1200)
    finally:
        saved = linux(["cat", service_result], "sealed-service-update-result", check=False)
        if saved.returncode == 0:
            observed = json.loads(decoded(saved.stdout))
            (Path(output) / "sealed-service-update-result.json").write_text(json.dumps(observed, indent=2) + "\n")
    if (not isinstance(observed, dict) or observed.get("ok") is not True or observed.get("source") != newer["revision"]
            or observed.get("before") != observed.get("after")
            or observed.get("stableSettlement", {}).get("ok") is not True
            or observed.get("upgradeClosureOnly", False) is not upgrade_closure_only
            or (not upgrade_closure_only and observed.get("repair", {}).get("ok") is not True)
            or (upgrade_closure_only and any(observed.get(key) != {"status": "not-run", "reason": "upgrade-closure-only"}
                for key in ("repair", "unusedCopyRetirement")))
            or observed.get("cleanup") != {"ownedServiceStopped": True, "unitAbsent": True}):
        raise RuntimeError("The original service update did not finish and preserve its saved state")
    result["successfulServiceUpdate"] = observed
    if configuration is not None:
        closure_result = destination + "/result/service-update/configuration-closure/result.json"
        closure = None
        try:
            # The prior command confirmed stable-slot settlement and stopped
            # its owned service. Reuse the same privileged namespace boundary,
            # then drop back to the same user before any module import.
            linux(["unshare", "--net", "sh", "-c", 'ip link set lo up; exec "$@"', "consumer-wsl-closure",
                "runuser", "--user", user, "--", "env",
                "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + resource["taskId"],
                "AMPLIFIER_WEB_HOME=" + staged["root"] + "/app",
                "AMPLIFIER_HOME=" + staged["root"] + "/shared",
                "AMPLIFIER_SESSION_STATE_HOME=" + staged["root"] + "/ownership",
                staged["root"] + "/bootstrap/python/bin/python3.13", "-B", "-I",
                destination + "/consumer_wsl_service_update.py", "--phase", "configuration-closure",
                "--resource", home + "/migration-resource.json", "--stage", destination + "/result/service-update-stage.json",
                "--output", destination + "/result/service-update",
                "--configuration", destination + "/runtime-configuration.json",
                "--configuration-sha256", configuration["sha256"],
                "--linux-host-network-namespace", original_namespace, *scope_args], "sealed-upgrade-configuration", timeout=240)
        finally:
            saved = linux(["cat", closure_result], "sealed-upgrade-configuration-result", check=False)
            if saved.returncode == 0:
                closure = json.loads(decoded(saved.stdout))
                (Path(output) / "sealed-upgrade-configuration-result.json").write_text(json.dumps(closure, indent=2) + "\n")
        if (not isinstance(closure, dict) or closure.get("ok") is not True
                or closure.get("source") != newer["revision"]
                or closure.get("version") != newer["version"]
                or closure.get("upgradeClosureOnly", False) is not upgrade_closure_only
                or closure.get("configurationSha256") != configuration["sha256"]
                or closure.get("manifestSha256") != newer["manifestSha256"]
                or closure.get("retainedStateEqual") is not True
                or closure.get("sharedSettingsIdentityUnchanged") is not True
                or closure.get("externalNetworkBlocked") is not True
                or closure.get("temporaryStateRemoved") is not True
                or closure.get("dependencyInstallCount") != 0):
            raise RuntimeError("The installed candidate did not qualify its declared closure after upgrade")
        result["configurationClosureAfterUpgrade"] = closure
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    acquire(args.output, {key: os.environ[environment] for key, environment in
            (("run", "BASELINE_RUN_ID"), ("source", "BASELINE_SOURCE"),
             ("artifact", "BASELINE_ARTIFACT_ID"), ("sha256", "BASELINE_ARTIFACT_SHA256"))})
