"""Canonical local browser completion after qualified Linux setup.

The shared online entry and retained .run wrapper use these same functions.
This owner exports only the existing public CA; it never changes browser trust.
"""
from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from urllib.parse import urlsplit


def _desktop_contents(launcher: Path, destination: Path):
    """One definition of this owner's current and earlier generated shortcuts."""
    if any(ord(char) < 32 or ord(char) == 127 for path in (launcher, destination) for char in str(path)):
        raise ValueError("The installed launcher or shortcut has an invalid path")
    # Desktop Exec is not a shell command. Escape its own quoted-argument and
    # field-code syntax rather than relying on shell quoting.
    command = str(launcher).replace("\\", "\\\\").replace('"', '\\"')
    command = command.replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    previous = ("[Desktop Entry]\nType=Application\nName=Amplifier\n"
               "Comment=Open your local Amplifier host\n"
               f'Exec="{command}" open\nTerminal=false\n'
               "Icon=applications-development\nCategories=Development;\n")
    # Keep the icon beside the stable per-user entry, independent of whichever
    # application generation supplies this unchanged official image today.
    icon = destination.with_suffix(".png").absolute()
    branded = previous.replace("Icon=applications-development\n",
                               "Icon=" + str(icon).replace("\\", "\\\\") + "\n")
    # An explicit click uses the ordinary launcher: start the owned service,
    # wait for its health, then open it. `open` alone leaves a stopped host down.
    content = branded.replace(f'Exec="{command}" open\n', f'Exec="{command}"\n')
    return icon, content, {previous, branded, content}


def desktop_entry(launcher: Path, destination: Path):
    """Add a per-user shortcut; never replace a different existing entry."""
    icon, content, recognized = _desktop_contents(launcher, destination)
    existed = destination.exists()
    if existed or destination.is_symlink():
        if destination.is_symlink() or destination.read_text() not in recognized:
            raise ValueError("An existing Amplifier shortcut differs; it was preserved")
    artwork = (Path(__file__).parent / "static/branding/icons/amplifier-icon-128.png").read_bytes()
    if icon.exists() or icon.is_symlink():
        if icon.is_symlink() or icon.read_bytes() != artwork:
            raise ValueError("An existing Amplifier shortcut icon differs; it was preserved")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not icon.exists():
        with icon.open("xb") as stream:
            stream.write(artwork)
        icon.chmod(0o600)
    with destination.open("r+" if existed else "x") as stream:
        current = stream.read() if existed else None
        if existed and current not in recognized:
            raise ValueError("An existing Amplifier shortcut differs; it was preserved")
        if current != content:
            stream.seek(0)
            stream.write(content)
            stream.truncate()
    destination.chmod(0o600)
    return str(destination)


def retire_browser_shortcut(launcher: Path, destination: Path):
    """Native setup retires only this owner's unedited ordinary desktop entry."""
    _icon, _content, recognized = _desktop_contents(launcher, destination)
    try:
        fd = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o022 or before.st_nlink != 1 or before.st_size > 16384):
            return False
        if stream.read() not in {text.encode() for text in recognized}:
            return False
        try:
            current = destination.lstat()
        except OSError:
            return False
        fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
        if any(getattr(current, key) != getattr(before, key) for key in fields):
            return False
        try:
            destination.unlink()
        except OSError:
            return False
    # Keep the public icon: a person's separate shortcut may also use it.
    return True


def browser_guidance(result):
    """Offer the local public certificate without importing trust or private keys."""
    from .consumer_setup_discovery import _directory, _read
    from .deployment import validate_origin, write_private
    network = result["network"]
    origin = network["origin"]
    address = urlsplit(origin)
    if network.get("mode") == "retained-loopback-http":
        # Only the canonical retained loopback response omits CA metadata.
        # No certificate guide or trust-store work belongs to this address.
        if (set(network) != {"mode", "origin"} or address.scheme != "http" or not address.hostname
                or not ipaddress.ip_address(address.hostname).is_loopback
                or address.username is not None or address.password is not None
                or address.path or address.query or address.fragment
                or address.port is None or not 1 <= address.port <= 65535):
            raise ValueError("Setup did not return the existing local address")
        return None
    if "mode" in network or address.scheme != "https":
        raise ValueError("Setup did not return a supported connection address")
    root = Path(result["root"])
    folder = root / "browser-setup"
    folder.mkdir(mode=0o700, exist_ok=True)
    _directory(folder)
    home = Path(result["home"])
    certificate = Path(result["network"].get("caCertificate", home / "config/tls/ca.crt"))
    if certificate.resolve() != home / "config/tls/ca.crt":
        raise ValueError("The public certificate does not belong to this installation")
    selected = certificate.read_bytes()
    exported = folder / "amplifier-ca.crt"
    if exported.exists() or exported.is_symlink():
        if _read(exported) != selected:
            raise ValueError("The earlier exported certificate differs; it was preserved")
    else:
        with exported.open("xb") as stream:
            stream.write(selected)
        exported.chmod(0o644)
    # Fingerprint is the ordinary TLS owner's certificate fingerprint, not a
    # hash of the PEM transport formatting. The guide is created on this host.
    fingerprint = result["network"]["caFingerprint"]
    guide = folder / "index.html"
    text = _guide_text(origin, fingerprint, exported)
    previous = _read(guide).decode("utf-8") if guide.exists() or guide.is_symlink() else None
    if previous is not None and previous != text:
        # This file is generated guidance, not installation identity. A normal
        # address change may update its link, but never replace a person's edits
        # or a guide naming a different certificate.
        before, marker, rest = previous.rpartition('<p><a href="')
        previous_origin, ending, _ = rest.partition('">Open Amplifier</a> after setup.')
        previous_origin = html.unescape(previous_origin)
        if not before or not marker or not ending or urlsplit(previous_origin).scheme != "https":
            raise ValueError("The existing browser setup guide differs; it was preserved")
        validate_origin(previous_origin)
        if previous not in {_guide_text(previous_origin, fingerprint),
                            _guide_text(previous_origin, fingerprint, exported)}:
            raise ValueError("The existing browser setup guide differs; it was preserved")
    if previous != text:
        if previous is not None and _read(guide).decode("utf-8") != previous:
            raise ValueError("The browser setup guide changed; it was preserved")
        write_private(guide, text)
    return {"guide": str(guide), "publicCertificate": str(exported), "caFingerprint": fingerprint,
            "trustChanged": False, "browserVerified": False}


def _guide_text(origin, fingerprint, public_certificate=None):
    # Without a path, retain the exact earlier authored text for recognition.
    # New guides use only the public export already checked by this owner.
    ubuntu = ""
    if public_certificate is not None:
        if re.fullmatch(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", fingerprint) is None:
            raise ValueError("The public certificate fingerprint is not SHA-256")
        destination = "/usr/local/share/ca-certificates/amplifier-" + fingerprint.replace(":", "").lower() + ".crt"
        inspect = ("ca_file=" + shlex.quote(str(public_certificate)) + "\n"
                   'openssl x509 -in "$ca_file" -noout -fingerprint -sha256')
        install = ("ca_dest=" + shlex.quote(destination) + "\n"
                   'if [ -e "$ca_dest" ] || [ -L "$ca_dest" ]; then\n'
                   '  printf \'%s\\n\' "Stop: $ca_dest already exists; do not replace it." >&2\n'
                   '  false\n'
                   'else\n'
                   '  sudo install -d -m 0755 /usr/local/share/ca-certificates &&\n'
                   '  sudo install -m 0644 -- "$ca_file" "$ca_dest" &&\n'
                   '  sudo update-ca-certificates\n'
                   'fi')
        verify = 'openssl verify -CAfile /etc/ssl/certs/ca-certificates.crt "$ca_file"'
        ubuntu = ("<h2>Ubuntu: allow Amplifier’s secure connection</h2>"
                  "<p>Open Terminal on this Ubuntu computer and run:</p><pre><code>" + html.escape(inspect) + "</code></pre>"
                  "<p>Compare the SHA-256 fingerprint with the value above. Continue only if they match.</p>"
                  "<p>In the same Terminal, add this public certificate to Ubuntu’s certificate store:</p><pre><code>" + html.escape(install) + "</code></pre>"
                  "<p>Enter your Ubuntu password when asked; no characters appear as you type. Stop on an error. "
                  "If the certificate file already exists, leave it in place and check trust below.</p>"
                  "<p>Check that Ubuntu trusts the certificate:</p><pre><code>" + html.escape(verify) + "</code></pre>"
                  "<p>The result should end with <strong>OK</strong>. If it does not, ask this computer’s administrator for help.</p>"
                  "<p>Save your work, fully quit Amplifier, then reopen it from Applications and sign in. "
                  "If you use a browser, quit and reopen that too; it may have separate certificate settings. "
                  "These steps inside WSL apply to Linux apps in that distribution, not a Windows browser.</p>")
    return ("<!doctype html><meta charset=utf-8><title>Amplifier browser setup</title>"
            "<h1>Your Amplifier host uses HTTPS</h1><p>The host is installed. This installer has not changed your computer's certificate trust.</p>"
            '<p><a href="amplifier-ca.crt">Open or save this host’s public certificate</a> and use your operating system or browser certificate settings to trust it for websites. '
            "Your system may ask you to approve that change. Linux browsers differ in which certificate store they use.</p>"
            "<p>Compare the certificate’s SHA-256 fingerprint with this value before adding it:</p><pre>" + html.escape(fingerprint) + "</pre>" + ubuntu +
            '<p><a href="' + html.escape(origin, quote=True) + '">Open Amplifier</a> after setup. Do not bypass a certificate warning. '
            "PWA installation is available when your browser accepts the secure connection.</p>"
            "<p>This file contains public certificate material only. It does not sign you in or establish that another device can reach this host.</p>")


def open_browser_setup(guide):
    """Show the existing local trust instructions before the HTTPS entry."""
    return open_browser(Path(guide).as_uri())


def open_browser(address):
    opened = subprocess.run([
        sys.executable, "-B", "-I", "-c",
        "import sys, webbrowser; sys.exit(0 if webbrowser.open(sys.argv[1]) else 1)",
        address], timeout=60)
    return opened.returncode == 0


def finish(result, *, no_open=False, native_client=False, headless=False):
    """Complete ordinary Linux entry; headless and stopped hosts stay quiet."""
    if sys.platform != "linux" or result.get("ok") is not True or result.get("status") not in {"ready", "installed"}:
        return result
    result = dict(result)
    guidance = browser_guidance(result)
    if guidance is not None:
        result["browserSetup"] = guidance
        result["browserTrustVerified"] = False
    display = not headless and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if display or native_client:
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        if not data.is_absolute():
            raise ValueError("The desktop data folder must be absolute")
        destination = data / "applications/amplifier-unified.desktop"
        if native_client:
            result["browserShortcutRetired"] = retire_browser_shortcut(Path(result["launcher"]), destination)
        else:
            result["shortcut"] = desktop_entry(Path(result["launcher"]), destination)
    if display and not no_open and not native_client and result["status"] == "ready" and result.get("service", {}).get("ready") is True:
        result["browserLaunchRequested"] = (open_browser_setup(guidance["guide"]) if guidance is not None
                                           else open_browser(result["network"]["origin"]))
        result["browserEntry"] = "setup-guide" if guidance is not None else "local-address"
    if native_client:
        from .consumer_online_setup import bind_linux_native
        bind_linux_native(Path(result['home']))
        result["nativeClient"] = True
        result["message"] = "Amplifier is installed. Open Amplifier from Applications."
        return result
    message = result.get("message", "Amplifier is installed.")
    if result["status"] == "ready" and result.get("service", {}).get("ready") is True:
        message += "\nOpen Amplifier: " + result["network"]["origin"]
    else:
        message += "\nStart Amplifier: " + shlex.join([str(result["launcher"])])
    if guidance is not None:
        message += "\nBrowser setup: " + guidance["guide"]
    result["message"] = message
    return result


def main(argv=None):
    """The bare .run entry delegates completion to its verified full package."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args(argv)
    result = json.load(sys.stdin)
    try:
        result = finish(result, no_open=args.no_open, headless=args.headless)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        result = {**result, "ok": False, "completion": {"status": "failed"},
                  "message": "Amplifier is installed, but its shortcut or browser guidance needs attention: " + str(error)}
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
