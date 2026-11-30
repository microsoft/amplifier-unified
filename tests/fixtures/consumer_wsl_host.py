"""Run the canonical Linux installer and real Work worker in the owned WSL distro.

Called by consumer_wsl_boot only after that fixture has proved the distro and
Windows localhost TLS. No Windows trust/global WSL configuration is changed.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
import ssl
import urllib.request
import uuid


def qualify(*, artifact, output, distro, command, linux, python, decoded, legacy_version=None):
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
    uid, user = 20071, "amplifierfixture"
    home = "/home/" + user
    root = home + "/Amplifier Host"
    launcher = root + "/bin/amplifier-unified"
    payload = root + "/bootstrap"
    private_python = payload + "/python/bin/python3.13"
    report = {"ok": False, "source": receipt["revision"], "version": receipt["version"],
              "installerSha256": receipt["sha256"], "archiveSha256": receipt["delivery"]["sha256"],
              "manifestSha256": receipt["delivery"]["manifestSha256"], "phases": []}

    def selected_user(args, label, timeout=120, check=True):
        return command(["--distribution", distro, "--user", user, "--exec", "env",
                        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                        "XDG_RUNTIME_DIR=/run/user/" + str(uid),
                        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/" + str(uid) + "/bus", *args],
                       label, timeout=timeout, check=check)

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

        # Run the unchanged maintained Work fixture with all external networking
        # disabled. The installed user owns it, and its synthetic state is kept
        # separate from the actual scheduled host's app state.
        fixtures = Path(__file__).parent
        for filename in ("consumer_first_chat.py", "consumer_fixture_diagnostics.py", "consumer_linux_network.py"):
            source = decoded(linux(["wslpath", "-a", str(fixtures / filename)], "host-source-" + filename).stdout)
            linux(["cp", source, home + "/" + filename], "host-copy-" + filename)
        original_namespace = decoded(linux(["readlink", "/proc/self/ns/net"], "host-original-network-namespace").stdout)
        chat_args = ["runuser", "--user", user, "--", private_python, "-B", "-I", home + "/consumer_first_chat.py",
                     "--payload", payload, "--manifest-sha256", receipt["delivery"]["manifestSha256"],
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
        if legacy_version:
            # Reuse this fixture's account and immutable payload. Normal
            # uninstall removes only its just-qualified fresh service; the
            # package remains as the verified interpreter for the next case.
            selected_user([launcher, "service", "uninstall"], "host-fresh-service-uninstall")
            task_id = uuid.uuid4().hex
            resource = {"kind": "owned-consumer-installation-trial", "uid": uid,
                        "home": home, "taskId": task_id, "distro": distro}
            for source in (fixtures / "consumer_script_migration.py", fixtures.parents[1] / "scripts/install.sh"):
                mapped = decoded(linux(["wslpath", "-a", str(source)], "migration-source-" + source.name).stdout)
                python("from pathlib import Path; import shutil,os; " +
                       f"p=Path({home!r})/{source.name!r}; shutil.copyfile({mapped!r},p); " +
                       f"os.chown(p,{uid},{uid}); p.chmod(0o500)", "migration-copy-" + source.name)
            resource_file = home + "/migration-resource.json"
            python("from pathlib import Path; import os; " +
                   f"p=Path({resource_file!r}); p.write_text({json.dumps(resource)!r}); " +
                   f"os.chown(p,{uid},{uid}); p.chmod(0o600)", "migration-resource")
            try:
                selected_user(["env", "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + task_id,
                    private_python, "-B", "-I", home + "/consumer_script_migration.py", "--resource", resource_file,
                    "--private-python", private_python, "--installer", home + "/install.run",
                    "--legacy-script", home + "/install.sh", "--legacy-version", legacy_version,
                    "--output", home + "/script-migration", "--port", str(port)],
                    "host-script-migration", timeout=1500)
            finally:
                migration = json_file(home + "/script-migration/result.json", "host-script-migration-result")
            if migration.get("ok") is not True or not migration.get("cleanup", {}).get("ownedServiceStopped"):
                raise RuntimeError("The WSL public-script migration did not finish and stop its owned service")
            report["scriptMigration"] = migration
        report["ok"] = True
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
        raise
    finally:
        report["limits"] = ["Actual Linux installer and systemd user host inside a hosted WSL2 distro.",
                            "Work first chat has real runtime/provider code with synthetic loopback inference and no external network.",
                            "Windows HTTPS uses the exact public CA in this process; no OS trust, PWA/companion pairing or browser launch.",
                            "Distro restart is explicit; Windows startup and unattended WSL lifetime are not established.",
                            "No LAN/mirrored-network/Tailscale or physical Windows device acceptance."]
        (output / "host-result.json").write_text(json.dumps(report, indent=2) + "\n")
    return report
