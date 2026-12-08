"""Probe real WSL2 boot and localhost TLS on a disposable hosted Windows runner.

Without a selected host artifact this is environment qualification only. With
one, the companion fixture runs its exact Linux installer and optional real API
proof. Neither case claims interactive Windows browser or OS trust acceptance.
Only the freshly imported task distro is terminated/unregistered. No Windows
feature, firewall, global WSL setting or certificate trust is changed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

ROOTFS_URL = "https://cloud-images.ubuntu.com/wsl/releases/24.04/20240423/ubuntu-noble-wsl-amd64-wsl.rootfs.tar.gz"
ROOTFS_SHA256 = "8251e27ffff381a4af5f41dcb94d867de3e0d9774a9241908ab34555d99315ea"


def decoded(raw):
    return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else
                      "utf-16-le" if b"\0" in raw else "utf-8", errors="replace").strip()


def registered_names(result):
    text = decoded(result.stdout)
    if result.returncode:
        # WSL returns -1 when no distros exist, including on a pristine runner.
        # Other errors are unknown and must not be mistaken for an empty list.
        combined = text + "\n" + decoded(result.stderr)
        if result.returncode in {-1, 4294967295} and "Windows Subsystem for Linux has no installed distributions." in combined:
            return set()
        raise RuntimeError("Cannot establish registered WSL distributions: " + combined[-4096:])
    return {line.strip() for line in text.splitlines() if line.strip()}


def main(output, host_artifact=None, startup_lifecycle=False, legacy_version=None,
         api_connection=None, legacy_revision=None, baseline_artifact=None, upgrade_closure_only=False):
    if (sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("AMPLIFIER_CONSUMER_WSL_TRIAL") != "hosted-disposable"):
        raise RuntimeError("Use the explicitly opted-in disposable hosted Windows runner")
    if api_connection is not None and host_artifact is None:
        raise ValueError("A real API proof needs the exact selected consumer host artifact")
    if upgrade_closure_only and (baseline_artifact is None or host_artifact is None
            or startup_lifecycle or legacy_version or legacy_revision or api_connection is not None):
        raise ValueError("Upgrade closure only requires exact candidate and baseline without other journey options")
    if baseline_artifact is not None:
        from consumer_wsl_update import baseline, payload, declared_configuration
        if host_artifact is None:
            raise ValueError("A sealed update baseline needs the exact newer host artifact")
        candidate = payload(host_artifact)
        baseline(baseline_artifact, candidate)  # Before any distro effect.
        if upgrade_closure_only and declared_configuration(host_artifact, candidate) is None:
            raise ValueError("Upgrade closure only requires the exact producer configuration declaration")
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    work = Path(tempfile.mkdtemp(prefix="amplifier-wsl-", dir=Path(tempfile.gettempdir()).resolve()))
    distro = "AmplifierQualification-" + uuid.uuid4().hex
    report = {"schemaVersion": 1, "ok": False, "distro": distro,
              "rootfs": {"url": ROOTFS_URL, "sha256": ROOTFS_SHA256},
              "productAcceptance": False, "observations": [], "cleanup": {}}
    selected_config = Path.home() / ".wslconfig"
    config_before = selected_config.read_bytes() if selected_config.exists() else None
    started = time.monotonic()
    prior = None
    import_attempted = False
    process = None
    log_stream = None

    def command(args, label, timeout=60, check=True, input=None):
        try:
            result = subprocess.run(["wsl.exe", *args], capture_output=True, timeout=timeout, input=input)
            text = decoded(result.stdout) + "\n" + decoded(result.stderr)
            (output / (label + ".log")).write_text(text[-65536:], encoding="utf-8")
            if check and result.returncode:
                raise RuntimeError(label + " failed: " + text[-4096:])
            return result
        except subprocess.TimeoutExpired as error:
            (output / (label + ".log")).write_text(
                "Observation timed out; operation outcome must be inspected.\n" +
                decoded(error.stdout or b"")[-32768:] + decoded(error.stderr or b"")[-32768:])
            raise

    def names(label):
        return registered_names(command(["--list", "--quiet"], label, check=False))

    def linux(args, label, **kwargs):
        # wsl --exec does not start a login shell; its inherited PATH can omit
        # /usr/sbin or include Windows tools. Use this distro's standard tools.
        return command(["--distribution", distro, "--user", "root", "--exec", "/usr/bin/env",
                        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", *args], label, **kwargs)

    def python(code, label):
        encoded = base64.b64encode(code.encode()).decode()
        return linux(["python3", "-B", "-c", "import base64;exec(base64.b64decode('" + encoded + "'))"], label)

    try:
        prior = names("registered-before")
        if distro in prior:
            raise RuntimeError("The task distro name is already registered")
        archive = work / "ubuntu-rootfs.tar.gz"
        with urllib.request.urlopen(ROOTFS_URL, timeout=60) as source, archive.open("xb") as destination:
            shutil.copyfileobj(source, destination)
        with archive.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != ROOTFS_SHA256:
            raise RuntimeError("Official rootfs differs from the selected digest")
        report["rootfs"]["verified"] = True
        import_attempted = True
        command(["--import", distro, str(work / "distro"), str(archive), "--version", "2"],
                "import", timeout=240)
        if names("registered-after-import") != prior | {distro}:
            raise RuntimeError("Registered distros changed unexpectedly")
        boot = linux(["uname", "-a"], "boot", timeout=90)
        if "microsoft" not in decoded(boot.stdout).lower():
            raise RuntimeError("The selected distro did not report a WSL kernel")
        report["kernel"] = decoded(boot.stdout)
        report["booted"] = True
        report["networkMode"] = decoded(linux(["wslinfo", "--networking-mode"], "network-mode", check=False).stdout)
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        marker = uuid.uuid4().hex
        python("from pathlib import Path; Path('/opt/amplifier-tls-probe').mkdir(mode=0o700)", "probe-folder")
        linux(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
               "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
               "-addext", "basicConstraints=critical,CA:TRUE",
               "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
               "-keyout", "/opt/amplifier-tls-probe/key.pem", "-out", "/opt/amplifier-tls-probe/cert.pem"],
              "probe-certificate")
        certificate = decoded(linux(["cat", "/opt/amplifier-tls-probe/cert.pem"], "public-certificate").stdout)
        context = ssl.create_default_context(cadata=certificate)
        server_code = f"""import http.server, ssl
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  body={json.dumps(marker)}.encode(); self.send_response(200); self.end_headers(); self.wfile.write(body)
 def log_message(self,*args): pass
server=http.server.HTTPServer(('127.0.0.1',{port}),Handler)
context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain('/opt/amplifier-tls-probe/cert.pem','/opt/amplifier-tls-probe/key.pem')
server.socket=context.wrap_socket(server.socket,server_side=True)
server.serve_forever()
"""
        for phase in ("first-boot", "after-distro-restart"):
            encoded = base64.b64encode(server_code.encode()).decode()
            log_stream = (output / (phase + "-server.log")).open("wb")
            process = subprocess.Popen(["wsl.exe", "--distribution", distro, "--user", "root", "--exec",
                "python3", "-B", "-c", "import base64;exec(base64.b64decode('" + encoded + "'))"],
                stdout=log_stream, stderr=subprocess.STDOUT)
            deadline = time.monotonic() + 60
            last = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("The selected WSL TLS probe exited")
                try:
                    with urllib.request.urlopen(f"https://localhost:{port}/", context=context, timeout=3) as response:
                        if response.read(1024).decode() != marker:
                            raise RuntimeError("The localhost endpoint belongs to a different listener")
                    break
                except (OSError, urllib.error.URLError) as error:
                    last = error
                    time.sleep(.5)
            else:
                raise RuntimeError("Windows could not reach the WSL localhost TLS endpoint: " + str(last))
            addresses = decoded(linux(["hostname", "-I"], phase + "-addresses").stdout)
            report["observations"].append({"phase": phase, "windowsLocalhostHttps": True,
                                            "certificateValidated": True, "addresses": addresses})
            command(["--terminate", distro], phase + "-terminate", timeout=60)
            process.wait(timeout=30)
            process = None
            log_stream.close(); log_stream = None
        report["addressChanged"] = report["observations"][0]["addresses"] != report["observations"][1]["addresses"]
        if host_artifact is not None:
            from consumer_wsl_host import qualify
            report["host"] = qualify(artifact=host_artifact, output=output, distro=distro,
                                     command=command, linux=linux, python=python, decoded=decoded,
                                     legacy_version=legacy_version, api_connection=api_connection,
                                     legacy_revision=legacy_revision, baseline_artifact=baseline_artifact,
                                     upgrade_closure_only=upgrade_closure_only)
        if startup_lifecycle:
            from consumer_wsl_startup import qualify as qualify_startup
            report["startup"] = qualify_startup(output=output, distro=distro, command=command,
                                               linux=linux, python=python, decoded=decoded)
        report["ok"] = True
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        # Registration may have succeeded even if import timed out. Inspect the
        # exact new name, then unregister only that task-owned distribution.
        try:
            current = names("registered-before-cleanup")
            if import_attempted and prior is not None and distro not in prior and distro in current:
                command(["--unregister", distro], "unregister", timeout=120)
            after = names("registered-after-cleanup")
            report["cleanup"]["taskDistroAbsent"] = distro not in after
            report["cleanup"]["earlierDistrosPreserved"] = prior is not None and after == prior
            if not all(report["cleanup"].values()):
                report["ok"] = False
            elif work.exists():
                shutil.rmtree(work)
        except Exception as error:
            report["cleanup"]["error"] = type(error).__name__ + ": " + str(error)
            report["cleanup"]["retained"] = str(work)
            report["ok"] = False
        if process is not None:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                report["cleanup"]["probeClientStillRunning"] = True
                report["ok"] = False
        if log_stream is not None:
            log_stream.close()
        report["globalWslConfigUnchanged"] = config_before == (selected_config.read_bytes() if selected_config.exists() else None)
        report["ok"] = report["ok"] and report["globalWslConfigUnchanged"]
        report["elapsedSeconds"] = round(time.monotonic() - started, 3)
        report["limits"] = [("Exact Linux consumer installation is recorded in the separate host result."
                             if host_artifact is not None else
                             "Hosted WSL2 kernel and synthetic localhost TLS probe only; not Amplifier installation."),
                            "No Windows certificate-store change, browser, companion, LAN or mirrored-network acceptance.",
                            "A distro restart does not guarantee its address changed; the actual addresses are recorded."]
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--host-artifact", type=Path, help="Exact Linux x64 candidate artifact containing linux-setup/*.run")
    parser.add_argument("--baseline-artifact", type=Path, help="Verified original older Linux x64 artifact for sealed update and rollback")
    parser.add_argument("--upgrade-closure-only", action="store_true",
                        help="Qualify rollback, managed upgrade and declared offline closure; omit repair and other journeys")
    parser.add_argument("--startup-lifecycle", action="store_true", help="Replay the production sign-in task with a synthetic keeper in the owned distro")
    parser.add_argument("--legacy-version", help="Also qualify migration from this exact published bash-install version")
    parser.add_argument("--api-connection", type=Path,
                        help="Optional existing private configured API file outside uploaded evidence; never a key argument")
    parser.add_argument("--legacy-revision", help="Exact published baseline revision required with API migration proof")
    args = parser.parse_args()
    raise SystemExit(main(args.output, args.host_artifact, args.startup_lifecycle, args.legacy_version,
                         args.api_connection, args.legacy_revision, args.baseline_artifact, args.upgrade_closure_only))
