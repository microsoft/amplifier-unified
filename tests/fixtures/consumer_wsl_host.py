"""Run the canonical Linux installer and real Work worker in the owned WSL distro.

Called by consumer_wsl_boot only after that fixture has proved the distro and
Windows localhost TLS. No Windows trust/global WSL configuration is changed.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import urllib.request
import uuid


def committed_script(repository, revision, output):
    """Copy the selected public Git blob, never Windows checkout line endings."""
    repository, output = Path(repository), Path(output)
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Select the exact public script revision")

    def git(*arguments, check=True):
        return subprocess.run(["git", "-C", str(repository), *arguments],
                              capture_output=True, check=check, timeout=60)

    fetched = False
    if git("cat-file", "-e", revision + "^{commit}", check=False).returncode:
        # A hosted checkout is shallow. Fetch this exact public object only;
        # never move the fixture checkout or infer a baseline from a branch.
        git("fetch", "--no-tags", "--depth=1",
            "https://github.com/microsoft/amplifier-unified.git", revision)
        fetched = True
    if git("rev-parse", revision + "^{commit}").stdout.decode().strip() != revision:
        raise ValueError("The selected public script commit differs")
    blob = git("rev-parse", revision + ":scripts/install.sh").stdout.decode().strip()
    if not re.fullmatch(r"[a-f0-9]{40}", blob):
        raise ValueError("The selected public script blob is invalid")
    size = int(git("cat-file", "-s", blob).stdout)
    if not 0 < size <= 1024 * 1024:
        raise ValueError("The public script blob exceeds the fixture limit")
    raw = git("cat-file", "blob", blob).stdout
    if len(raw) != size or b"\r" in raw:
        raise ValueError("The public Bash script must retain its committed LF bytes")
    folder = output / "legacy-script"
    folder.mkdir(exist_ok=False)
    path = folder / "install.sh"
    with path.open("xb") as stream:
        stream.write(raw)
    proof = {"revision": revision, "path": "scripts/install.sh", "blob": blob,
             "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
             "fetchedExactRevision": fetched,
             "selection": "exact committed public script bytes; no EOL conversion"}
    (folder / "source.json").write_text(json.dumps(proof, indent=2) + "\n")
    return path, proof


def migration_diagnostics(*, home, uid, linux, decoded, output):
    """Retain bounded bootstrap output before the owned distro is removed.

    These files precede provider setup. Never collect the API connection,
    configuration, model logs, or the rest of the disposable home.
    """
    code = r"""from pathlib import Path
import json,stat,sys
folder=Path(sys.argv[1])/'script-migration'; uid=int(sys.argv[2]); limit=65536
info=folder.lstat()
if not stat.S_ISDIR(info.st_mode) or info.st_uid!=uid or info.st_mode & 0o022:
    raise ValueError('The migration output directory is not owned and ordinary')
result={}
for name in ('actual-script-install.stdout','actual-script-install.stderr'):
    path=folder/name
    try: info=path.lstat()
    except FileNotFoundError:
        result[name]={'missing':True}; continue
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=uid or info.st_nlink!=1 or info.st_mode & 0o022:
        result[name]={'refused':'not an owned ordinary file'}; continue
    with path.open('rb') as stream:
        stream.seek(max(0,info.st_size-limit)); raw=stream.read(limit)
    after=path.lstat()
    if any(getattr(info,key)!=getattr(after,key) for key in ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns')):
        raise ValueError('The installer output changed while being read')
    result[name]={'bytes':info.st_size,'truncated':info.st_size>limit,'text':raw.decode('utf-8','replace')}
print(json.dumps(result))
"""
    completed = linux(["python3", "-B", "-c", code, home, str(uid)],
                      "host-script-migration-diagnostics", timeout=30)
    result = json.loads(decoded(completed.stdout))
    (output / "host-script-migration-diagnostics.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def qualify(*, artifact, output, distro, command, linux, python, decoded, legacy_version=None,
            api_connection=None, legacy_revision=None, baseline_artifact=None, upgrade_closure_only=False):
    if upgrade_closure_only and (baseline_artifact is None or legacy_version or legacy_revision
                                 or api_connection is not None):
        raise ValueError("Upgrade closure only requires a baseline without other journey options")
    artifact = Path(artifact).resolve()
    receipt = json.loads((artifact / "linux-setup/linux-installer.json").read_bytes())
    name = receipt["installer"]
    if (receipt.get("kind") != "linux-user-installer" or receipt.get("target") != "linux-x86_64"
            or Path(name).name != name or not name.endswith(".run")):
        raise ValueError("Select the canonical Linux x64 installer artifact")
    installer = artifact / "linux-setup" / name
    with installer.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != receipt["sha256"]:
            raise ValueError("The selected Linux installer changed")
    if api_connection is not None:
        api_connection = Path(api_connection)
        if (api_connection.is_symlink() or not api_connection.is_file()
                or api_connection.resolve().is_relative_to(Path(output).resolve())):
            raise ValueError("Keep the existing private API connection outside uploaded evidence")
        api_connection = api_connection.resolve()
        if legacy_version and (not isinstance(legacy_revision, str) or not re.fullmatch(r"[a-f0-9]{40}", legacy_revision)):
            raise ValueError("Select the baseline's exact revision for actual API migration proof")
    uid, user = 20071, "amplifierfixture"
    home = "/home/" + user
    root = home + "/Amplifier Host"
    launcher = root + "/bin/amplifier-unified"
    payload = root + "/bootstrap"
    private_python = payload + "/python/bin/python3.13"
    task_id = uuid.uuid4().hex
    resource_file = home + "/migration-resource.json"
    resource = {"kind": "owned-consumer-installation-trial", "uid": uid,
                "home": home, "taskId": task_id, "distro": distro}
    fixtures = Path(__file__).parent
    report = {"ok": False, "source": receipt["revision"], "version": receipt["version"],
              "installerSha256": receipt["sha256"], "archiveSha256": receipt["delivery"]["sha256"],
              "manifestSha256": receipt["delivery"]["manifestSha256"], "phases": []}
    legacy_script = None
    if legacy_version:
        legacy_script, report["legacyScriptSource"] = committed_script(
            fixtures.parents[1], legacy_revision or receipt["revision"], output)

    def selected_user(args, label, timeout=120, check=True, input=None):
        return command(["--distribution", distro, "--user", user, "--exec", "env",
                        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                        "XDG_RUNTIME_DIR=/run/user/" + str(uid),
                        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/" + str(uid) + "/bus", *args],
                       label, timeout=timeout, check=check, input=input)

    def api(phase):
        request = {"schemaVersion": 1, "operation": phase, "resource": resource_file,
            "case": "wsl-fresh-" + task_id, "privateDirectory": home + "/fresh-api-proof",
            "expectedVersion": receipt["version"], "expectedRevision": receipt["revision"],
            "installationRoot": root}
        if phase == "initialize":
            request.update(connectionFile=home + "/api-connection.json", nonce="WSL-FRESH-" + task_id.upper())
        completed = selected_user(["env", "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + task_id,
            private_python, "-B", "-I", home + "/consumer_linux_api_state.py"], "host-api-" + phase,
            timeout=420, input=json.dumps(request).encode())
        result = json.loads(decoded(completed.stdout).splitlines()[-1])
        if result.get("ok") is not True:
            raise RuntimeError("The original WSL API phase did not complete; inspect its private receipts")
        return result

    def json_file(path, label):
        value = json.loads(decoded(linux(["cat", path], label).stdout))
        (output / (label + ".json")).write_text(json.dumps(value, indent=2) + "\n")
        return value

    def host_observation(label):
        result = selected_user([launcher, "--consumer-setup-observe"], label, timeout=120)
        value = json.loads(decoded(result.stdout).splitlines()[-1])
        if value.get("ok") is not True or value["service"].get("ready") is not True:
            raise RuntimeError("The installed WSL host did not pass authenticated readiness")
        return value

    def windows_https(certificate, port):
        context = ssl.create_default_context(cadata=certificate)
        with urllib.request.urlopen(f"https://localhost:{port}/", context=context, timeout=30) as response:
            content = response.read(1024 * 1024)
            if response.status != 200 or b"<html" not in content.lower():
                raise RuntimeError("The installed WSL host did not serve its browser entry")
            return {"url": response.url, "status": response.status, "certificateValidated": True,
                    "browserEntryBytes": len(content), "browserLaunched": False}

    try:
        # systemd is a setting of this new test distro only. Do not modify the
        # person's global .wslconfig or terminate any other distribution.
        init = decoded(linux(["cat", "/proc/1/comm"], "host-init-before").stdout)
        if init != "systemd":
            python("""from pathlib import Path
import configparser
p=Path('/etc/wsl.conf'); c=configparser.ConfigParser(); c.read(p)
if not c.has_section('boot'): c.add_section('boot')
c.set('boot','systemd','true')
with p.open('w') as stream: c.write(stream)
""", "host-enable-owned-systemd")
            command(["--terminate", distro], "host-systemd-restart", timeout=60)
        if decoded(linux(["cat", "/proc/1/comm"], "host-init", timeout=90).stdout) != "systemd":
            raise RuntimeError("The selected WSL distro did not start systemd")
        linux(["useradd", "--create-home", "--user-group", "--uid", str(uid), "--shell", "/bin/bash", user], "host-create-user")
        linux(["loginctl", "enable-linger", user], "host-user-linger")
        linux(["systemctl", "start", f"user@{uid}.service"], "host-user-manager")
        if api_connection is not None or legacy_version or baseline_artifact is not None:
            python("from pathlib import Path; import os; " +
                   f"p=Path({resource_file!r}); p.write_text({json.dumps(resource)!r}); " +
                   f"os.chown(p,{uid},{uid}); p.chmod(0o600)", "migration-resource")
        if baseline_artifact is not None:
            from consumer_wsl_update import qualify as qualify_update
            report["sealedUpdate"] = qualify_update(baseline_artifact=baseline_artifact, artifact=artifact,
                receipt=receipt, home=home, user=user, resource=resource,
                linux=linux, decoded=decoded, output=output, upgrade_closure_only=upgrade_closure_only)
            if upgrade_closure_only:
                report.update(ok=True, upgradeClosureOnly=True)
                return report
        if api_connection is not None:
            for filename in ("consumer_linux_api_state.py", "consumer_api_model.py", "consumer_script_migration.py"):
                source = decoded(linux(["wslpath", "-a", str(fixtures / filename)], "api-source-" + filename).stdout)
                python("from pathlib import Path; import shutil,os; " +
                       f"p=Path({home!r})/{filename!r}; shutil.copyfile({source!r},p); " +
                       f"os.chown(p,{uid},{uid}); p.chmod(0o500)", "api-copy-" + filename)
            source = decoded(linux(["wslpath", "-a", str(api_connection)], "api-private-file-path").stdout)
            # The key is never a command argument, stdin payload, log or artifact.
            # Only this owned distro receives a private file, removed with it.
            python("from pathlib import Path; import shutil,os; " +
                   f"p=Path({home!r})/'api-connection.json'; shutil.copyfile({source!r},p); " +
                   f"os.chown(p,{uid},{uid}); p.chmod(0o600)", "api-private-file-copy")
        staged = decoded(linux(["wslpath", "-a", str(installer)], "host-installer-source").stdout)
        python("from pathlib import Path; import shutil,os; " +
               f"p=Path({home!r})/'install.run'; shutil.copyfile({staged!r},p); " +
               f"os.chown(p,{uid},{uid}); p.chmod(0o500)", "host-copy-installer")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0)); port = available.getsockname()[1]
        setup_args = ["sh", home + "/install.run", "--headless", "--no-open", "--destination", root,
                      "--port", str(port)]
        selected_user([*setup_args, "--result", home + "/first-setup.json"], "host-first-setup", timeout=600)
        first = json_file(home + "/first-setup.json", "host-first-setup-result")
        if (first.get("ok") is not True or first.get("status") != "ready"
                or first["service"].get("registered") is not True or first["service"].get("ready") is not True):
            raise RuntimeError("The actual WSL installer did not finish with a ready background host")
        if first["network"]["origin"] != f"https://localhost:{port}":
            raise RuntimeError("WSL installation needs a stable localhost origin")
        ca_path = first["home"] + "/config/tls/ca.crt"
        ca = decoded(linux(["cat", ca_path], "host-public-certificate").stdout)
        report["firstSetup"] = first
        report["windowsHttps"] = windows_https(ca, port)
        observation = host_observation("host-authenticated-observation")
        report["authenticatedHealth"] = observation
        selected_user([*setup_args, "--result", home + "/repeat-setup.json"], "host-repeat-setup", timeout=600)
        repeated = json_file(home + "/repeat-setup.json", "host-repeat-setup-result")
        if (repeated.get("ok") is not True or repeated.get("status") != "ready"
                or repeated.get("operation") != first.get("operation")):
            raise RuntimeError("Repeating the WSL installer did not reuse its installation")
        report["repeatSetup"] = "observed ready; same saved setup operation"
        if api_connection is not None:
            report["freshApi"] = api("initialize")

        # The canonical home cannot have two AppService owners. Stop through
        # its existing launcher before direct offline Work; leave the service
        # enabled for the already-planned distro restart below.
        selected_user([launcher, "service", "stop", "--json"], "host-offline-service-stop")
        stopped = selected_user(["systemctl", "--user", "show", "amplifier-unified.service",
                                "--property=MainPID,ActiveState,UnitFileState"], "host-offline-service-state")
        state = dict(line.split("=", 1) for line in decoded(stopped.stdout).splitlines() if "=" in line)
        report["offlineServiceState"] = state
        if (state.get("MainPID") != "0" or state.get("ActiveState") != "inactive"
                or state.get("UnitFileState") != "enabled"):
            raise RuntimeError("Confirm the owned host stopped with startup preserved before offline Work")
        # The installed user's actual home supplies runtime ownership. Synthetic
        # provider settings and output remain separate from installed settings.
        for filename in ("consumer_first_chat.py", "consumer_fixture_diagnostics.py", "consumer_linux_network.py"):
            source = decoded(linux(["wslpath", "-a", str(fixtures / filename)], "host-source-" + filename).stdout)
            linux(["cp", source, home + "/" + filename], "host-copy-" + filename)
        original_namespace = decoded(linux(["readlink", "/proc/self/ns/net"], "host-original-network-namespace").stdout)
        chat_args = ["runuser", "--user", user, "--", private_python, "-B", "-I", home + "/consumer_first_chat.py",
                     "--payload", payload, "--manifest-sha256", receipt["delivery"]["manifestSha256"],
                     "--qualified-home", first["home"],
                     "--linux-host-network-namespace", original_namespace,
                     "--output", home + "/first-chat"]
        # Pass argv separately to the fixed shell prologue; no path is shell code.
        try:
            linux(["unshare", "--net", "sh", "-c", 'ip link set lo up; exec "$@"', "consumer-wsl", *chat_args],
                  "host-offline-first-chat", timeout=420)
        finally:
            chat = json_file(home + "/first-chat/first-chat-result.json", "host-first-chat-result")
        if not all(chat.get(key) is True for key in ("ok", "externalNetworkBlocked", "workersExited", "payloadUnchanged")):
            raise RuntimeError("The installed WSL Work worker did not finish its offline trial")
        report["firstChat"] = {key: chat[key] for key in ("ok", "isolation", "elapsedSeconds", "completedGenerations",
                                                         "externalNetworkBlocked", "workersExited", "payloadUnchanged")}
        before = decoded(linux(["hostname", "-I"], "host-address-before-restart").stdout)
        command(["--terminate", distro], "host-distro-terminate", timeout=60)
        # Starting this exact distro again is explicit in the fixture; this does
        # not claim Windows auto-launch or persistent WSL lifetime ownership.
        linux(["true"], "host-distro-boot", timeout=90)
        observed = selected_user([launcher, "service", "status", "--json", "--wait", "60"],
                                 "host-after-distro-restart", timeout=120)
        health = json.loads(decoded(observed.stdout).splitlines()[-1])
        if health.get("ok") is not True or health.get("responding") is not True:
            raise RuntimeError("The WSL user service did not recover after its distro restarted")
        if decoded(linux(["cat", ca_path], "host-certificate-after-restart").stdout) != ca:
            raise RuntimeError("WSL restart replaced the host's TLS identity")
        report["windowsHttpsAfterRestart"] = windows_https(ca, port)
        after = decoded(linux(["hostname", "-I"], "host-address-after-restart").stdout)
        report["addresses"] = {"before": before, "after": after, "changed": before != after}
        report["distroRestart"] = {"authenticatedHealth": health, "sameTlsIdentity": True}
        if api_connection is not None:
            report["freshApiAfterRestart"] = api("observe")
            report["freshApiCleanup"] = api("cleanup")
        if legacy_version:
            # Reuse this fixture's account and immutable payload. Normal
            # uninstall removes only its just-qualified fresh service; the
            # package remains as the verified interpreter for the next case.
            selected_user([launcher, "service", "uninstall"], "host-fresh-service-uninstall")
            for source in (fixtures / "consumer_script_migration.py", legacy_script):
                mapped = decoded(linux(["wslpath", "-a", str(source)], "migration-source-" + source.name).stdout)
                python("from pathlib import Path; import shutil,os; " +
                       f"p=Path({home!r})/{source.name!r}; shutil.copyfile({mapped!r},p); " +
                       f"os.chown(p,{uid},{uid}); p.chmod(0o500)", "migration-copy-" + source.name)
            model_args = []
            if api_connection is not None:
                model_args = ["--connection-file", home + "/api-connection.json", "--legacy-revision", legacy_revision,
                    "--candidate-version", receipt["version"], "--candidate-revision", receipt["revision"],
                    "--api-case", "wsl-migration-" + task_id, "--before-nonce", "WSL-BEFORE-" + task_id.upper(),
                    "--after-nonce", "WSL-AFTER-" + task_id.upper()]
            try:
                selected_user(["env", "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + task_id,
                    private_python, "-B", "-I", home + "/consumer_script_migration.py", "--resource", resource_file,
                    "--private-python", private_python, "--installer", home + "/install.run",
                    "--legacy-script", home + "/install.sh", "--legacy-version", legacy_version,
                    "--output", home + "/script-migration", "--port", str(port), *model_args],
                    "host-script-migration", timeout=2100 if model_args else 1500)
            finally:
                try:
                    report["scriptMigrationDiagnostics"] = migration_diagnostics(
                        home=home, uid=uid, linux=linux, decoded=decoded, output=output)
                except Exception as error:
                    # Keep the original failure if collection also fails. The
                    # distro owner still performs its normal cleanup.
                    report["scriptMigrationDiagnostics"] = {"collectionError": type(error).__name__}
                migration = json_file(home + "/script-migration/result.json", "host-script-migration-result")
            if migration.get("ok") is not True or not migration.get("cleanup", {}).get("ownedServiceStopped"):
                raise RuntimeError("The WSL public-script migration did not finish and stop its owned service")
            if migration.get("scriptSha256") != report["legacyScriptSource"]["sha256"]:
                raise RuntimeError("WSL did not execute the selected public script bytes")
            report["scriptMigration"] = migration
        report["ok"] = True
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
        raise
    finally:
        report["limits"] = (["Sealed rollback, managed upgrade, stable-slot settlement and declared offline closure only.",
                            "Exact local payload selection; no public discovery acceptance.",
                            "Repair and unused-copy retirement were not run.",
                            "No fresh/repeat installation, Work/model request or public-script migration was run.",
                            "No Amplifier Windows HTTPS, OS trust, browser, startup or physical-device acceptance."]
                            if upgrade_closure_only else
                            ["Actual Linux installer and systemd user host inside a hosted WSL2 distro.",
                            ("Separate sealed rollback and successful managed update use exact local payload selection; public discovery is not claimed."
                             if baseline_artifact is not None else "No older sealed payload was supplied; update activation was not tested."),
                            "Work first chat has real runtime/provider code with synthetic loopback inference and no external network.",
                            ("Separate online phases record actual configured API replies and retained chat continuity."
                             if api_connection is not None else "No live API model request; no private connection file was supplied."),
                            "Windows HTTPS uses the exact public CA in this process; no OS trust, PWA/companion pairing or browser launch.",
                            "Distro restart is explicit; Windows startup and unattended WSL lifetime are not established.",
                            "No LAN/mirrored-network/Tailscale or physical Windows device acceptance."])
        (output / "host-result.json").write_text(json.dumps(report, indent=2) + "\n")
    return report
