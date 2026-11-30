"""User-owned Linux installer entry; runs with the included bootstrap Python."""
from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path
import platform
import runpy
import shlex
import subprocess
import sys


def desktop_entry(launcher: Path, destination: Path):
    """Add a per-user shortcut; never replace a different existing entry."""
    if any(ord(char) < 32 or ord(char) == 127 for char in str(launcher)):
        raise ValueError("The installed launcher has an invalid path")
    # Desktop Exec is not a shell command. Escape its own quoted-argument and
    # field-code syntax rather than relying on shell quoting.
    command = str(launcher).replace("\\", "\\\\").replace('"', '\\"')
    command = command.replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    content = ("[Desktop Entry]\nType=Application\nName=Amplifier\n"
               "Comment=Open your local Amplifier host\n"
               f'Exec="{command}" open\nTerminal=false\n'
               "Icon=applications-development\nCategories=Development;\n")
    if destination.exists():
        if destination.is_symlink() or destination.read_text() != content:
            raise ValueError("An existing Amplifier shortcut differs; it was preserved")
        return str(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x") as stream:
        stream.write(content)
    destination.chmod(0o600)
    return str(destination)


def browser_guidance(result):
    """Offer the local public certificate without importing trust or private keys."""
    root = Path(result["root"])
    folder = root / "browser-setup"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("The browser setup folder must be ordinary")
    certificate = Path(result["network"]["caCertificate"])
    if certificate.resolve() != root / "app/config/tls/ca.crt":
        raise ValueError("The public certificate does not belong to this installation")
    selected = certificate.read_bytes()
    exported = folder / "amplifier-ca.crt"
    if exported.exists():
        if exported.is_symlink() or exported.read_bytes() != selected:
            raise ValueError("The earlier exported certificate differs; it was preserved")
    else:
        with exported.open("xb") as stream:
            stream.write(selected)
        exported.chmod(0o644)
    # Fingerprint is the ordinary TLS owner's certificate fingerprint, not a
    # hash of the PEM transport formatting. The guide is created on this host.
    fingerprint = result["network"]["caFingerprint"]
    origin = result["network"]["origin"]
    guide = folder / "index.html"
    text = ("<!doctype html><meta charset=utf-8><title>Amplifier browser setup</title>"
            "<h1>Your Amplifier host uses HTTPS</h1><p>The host is installed. This installer has not changed your computer's certificate trust.</p>"
            '<p><a href="amplifier-ca.crt">Open or save this host’s public certificate</a> and use your operating system or browser certificate settings to trust it for websites. '
            "Your system may ask you to approve that change. Linux browsers differ in which certificate store they use.</p>"
            "<p>Compare the certificate’s SHA-256 fingerprint with this value before adding it:</p><pre>" + html.escape(fingerprint) + "</pre>"
            '<p><a href="' + html.escape(origin, quote=True) + '">Open Amplifier</a> after setup. Do not bypass a certificate warning. '
            "PWA installation is available when your browser accepts the secure connection.</p>"
            "<p>This file contains public certificate material only. It does not sign you in or establish that another device can reach this host.</p>")
    if guide.exists() and (guide.is_symlink() or guide.read_text() != text):
        raise ValueError("The existing browser setup guide differs; it was preserved")
    if not guide.exists():
        with guide.open("x") as stream:
            stream.write(text)
        guide.chmod(0o600)
    return {"guide": str(guide), "publicCertificate": str(exported), "caFingerprint": fingerprint,
            "trustChanged": False, "browserVerified": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install the included Amplifier host for your Linux account.")
    parser.add_argument("--destination", type=Path, help="Private installation folder (default: ~/.local/share/amplifier-host)")
    parser.add_argument("--headless", action="store_true", help="No browser or desktop shortcut")
    parser.add_argument("--foreground", action="store_true", help="Run in this terminal without background registration")
    parser.add_argument("--no-start", action="store_true", help="Install only; do not start a service or host")
    parser.add_argument("--no-open", action="store_true", help="Do not open the browser")
    parser.add_argument("--windows-sign-in", action="store_true",
                        help="In WSL, keep this host available after Windows sign-in; not before sign-in")
    parser.add_argument("--port", type=int, default=8941)
    parser.add_argument("--result", type=Path, help="Write a finite setup result to this new file")
    args = parser.parse_args(argv)
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("Run the Linux installer as your regular account, without sudo")
    if args.foreground and args.no_start:
        raise ValueError("Choose either foreground operation or installation without starting")
    if args.windows_sign_in and (args.foreground or args.no_start or not os.environ.get("WSL_DISTRO_NAME")):
        raise ValueError("Windows sign-in startup requires WSL background operation, not foreground or no-start")
    if not 1 <= args.port <= 65535:
        raise ValueError("Choose a port from 1 to 65535")
    base = Path(__file__).resolve().parent
    selected = json.loads((base / "delivery.json").read_bytes())
    architecture = {"arm64": "aarch64", "amd64": "x86_64"}.get(platform.machine().lower(), platform.machine().lower())
    if selected["target"] != "linux-" + architecture:
        raise ValueError("This download is for another kind of computer")
    destination = (args.destination or Path.home() / ".local/share/amplifier-host").expanduser().absolute()
    if any(ord(char) < 32 or ord(char) == 127 for char in str(destination)):
        raise ValueError("The installation folder has an invalid path")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The verifier is copied byte-for-byte from the selected host bundle by the
    # producer. It remains the only archive/inventory owner used by this wrapper.
    bundles = runpy.run_path(str(base / "consumer_bundles.py"))
    staged = bundles["stage_archive"](base / "host.zip", base / "verified-host",
        expected_archive_sha256=selected["delivery"]["sha256"],
        expected_sha256=selected["delivery"]["manifestSha256"], target=selected["target"])
    request = {"schemaVersion": 1, "archive": str(base / "host.zip"),
               "destination": str(destination), "delivery": selected["delivery"],
               "revision": selected["revision"], "version": selected["version"],
               "target": selected["target"], "port": args.port,
               "startup": not (args.foreground or args.no_start)}
    request_path = base / "setup-request.json"
    request_path.write_text(json.dumps(request))
    command = [staged["python"], "-B", "-I", "-m", "amplifier_web.consumer_setup", "--request", str(request_path)]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=600)
    try:
        result = json.loads(completed.stdout.splitlines()[-1])
    except (ValueError, IndexError) as error:
        raise RuntimeError("Setup did not return its expected result: " + completed.stderr[-2048:]) from error
    if result.get("schemaVersion") != 1:
        raise RuntimeError("Setup returned an unknown result")
    result["installer"] = "linux-user-self-extracting"
    if result.get("ok") is True:
        result["browserSetup"] = browser_guidance(result)
        launcher = Path(result["launcher"])
        if args.windows_sign_in:
            try:
                startup = subprocess.run([str(launcher), "--consumer-wsl-startup", "register"],
                                         capture_output=True, text=True, timeout=90)
                if startup.returncode or len(startup.stdout) > 131072:
                    raise ValueError("Windows startup did not confirm registration")
                confirmed = json.loads(startup.stdout.splitlines()[-1])
                if confirmed.get("schemaVersion") != 1 or confirmed.get("registered") is not True:
                    raise ValueError("Windows startup returned no confirmed registration")
                result["windowsStartup"] = confirmed
            except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, AttributeError):
                result["windowsStartup"] = {"registered": None, "outcome": "unknown"}
                result["ok"] = False
                result["message"] = "The host is installed. Windows sign-in startup needs inspection before retrying."
        if not args.headless:
            data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            if not data.is_absolute():
                raise ValueError("The desktop data folder must be absolute")
            result["shortcut"] = desktop_entry(launcher, data / "applications/amplifier-unified.desktop")
        if not (args.headless or args.no_open or args.foreground or args.no_start):
            opened = subprocess.run([str(launcher), "open"], timeout=60)
            result["browserLaunchRequested"] = opened.returncode == 0
        result["browserTrustVerified"] = False
        print("Amplifier is installed. " + ("The background host is ready." if result["service"].get("ready") else "Start it when you are ready."))
        print("Secure address: " + result["network"]["origin"])
        print("Browser trust is a separate operating-system step; this installer has not changed the system trust store.")
        print("Browser setup guide: " + result["browserSetup"]["guide"])
        print("Launch again: " + shlex.quote(str(launcher)))
        if args.windows_sign_in and result["windowsStartup"].get("registered") is True:
            print("Windows sign-in startup keeps this WSL host available while you are signed in. It does not run before sign-in.")
            print("Stopping the distro or Linux service ends that run; Amplifier does not start it again automatically.")
        elif args.windows_sign_in:
            print(result["message"], file=sys.stderr)
    else:
        print(result.get("message") or result.get("service", {}).get("message") or "Amplifier setup needs attention.", file=sys.stderr)
        print("Your installed files and setup evidence are preserved.", file=sys.stderr)
    if args.result:
        with args.result.expanduser().absolute().open("x") as stream:
            json.dump(result, stream, indent=2)
            stream.write("\n")
    print(json.dumps(result, sort_keys=True))
    if completed.returncode or result.get("ok") is not True:
        return 1
    if args.foreground:
        command = [result["launcher"]]
        if args.headless or args.no_open:
            command.append("--no-open")
        command.append("serve")
        return subprocess.run(command).returncode
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Amplifier setup: " + str(error), file=sys.stderr)
        raise SystemExit(1)
