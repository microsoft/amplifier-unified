# Install Amplifier

Choose how you want to use Amplifier:

- **Native app:** install Amplifier on Windows, Mac or Ubuntu and open its app window.
- **Shell/headless:** run the service on a server, in WSL or from a terminal, and
  use the same web workspace in a browser. This does not install a native desktop app.

The complete packages include the service, web workspace and built-in tools.
Their default install and first-use setup do not fetch Python dependencies.
Connect your AI account when Amplifier opens.

## Downloads

| Computer | Download |
| --- | --- |
| Windows 11, Intel or AMD | [Amplifier Setup](https://github.com/microsoft/amplifier-unified/releases/download/v0.144.12/AmplifierSetup-0.144.12-windows-x86_64.exe) |
| Windows 11, ARM64 | [Amplifier Setup](https://github.com/microsoft/amplifier-unified/releases/download/v0.144.12/AmplifierSetup-0.144.12-windows-aarch64.exe) |
| Mac, Apple silicon | [Amplifier for Mac (.dmg)](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.20/Amplifier-macOS-full-darwin-aarch64.dmg) |
| Mac, Intel | [Amplifier for Mac (.dmg)](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.20/Amplifier-macOS-full-darwin-x86_64.dmg) — preview. |
| Ubuntu, Intel or AMD | [Ubuntu desktop package (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.20/amplifier_0.142.20_amd64.deb) — preview. |
| Ubuntu, ARM64 | [Ubuntu desktop package (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.20/amplifier_0.142.20_arm64.deb) |
| Ubuntu in WSL 2 | Use the [shell/headless installer](#wsl) inside your WSL distribution. |

The native installers are previews.

### Windows

Use Windows 11. Open the downloaded setup file under your usual Windows account
and follow its steps. Approve the local certificate prompt if shown. You do not
need WSL, Python or Git. Later, open **Amplifier** from the Start menu.

The preview installer is unsigned. If Edge or Windows holds the download,
follow the short [Windows guide](INSTALL-WINDOWS.md#windows-or-edge-holds-the-download).

### Mac

The native app requires macOS 26 or later. Open the downloaded `.dmg`, drag
**Amplifier** into **Applications**, then open **Amplifier** from there. The app
is signed and notarized. Approve the normal macOS security and local-certificate
prompts when shown. Signing in still requires your Mac account.

For this Mac preview, use the latest installer for updates while automatic app
updates are finalized.

### Linux

Open the downloaded `.deb` with Ubuntu's package installer. It checks the required
system desktop libraries. Then open **Amplifier** from the app menu and follow
its setup prompts.

If Amplifier shows a certificate guide, follow its steps to approve the local
certificate before signing in. Ubuntu may ask for your administrator password.
Save any work, then quit and reopen **Amplifier** from the app menu.

You can also install the package from a terminal with
`sudo apt install ./<downloaded-file>.deb`. Installing the `.deb` places the
setup package on the system without changing your account's running service:
for a new desktop install, open **Amplifier** from the app menu; from a
terminal or over SSH, run `amplifier-setup` as your regular account without
`sudo` (use `amplifier-setup --repair` to update or repair an existing
installation, and add `--no-open` when there is no local browser).
For shell-only use, choose the [installation script](#script-installation).
For access from another computer,
see the [network setup guide](DEPLOYMENT.md).

### WSL

Run the [shell installer](#script-installation) **inside the WSL 2 distribution**
where you want Amplifier, as your normal Linux account. It chooses the matching
Intel/AMD or ARM64 package. The distribution needs systemd.

Open the address Setup provides in your Windows browser and follow its
certificate guidance. WSL and native Windows keep separate installations and
chats. This route does not install the native Windows or Ubuntu desktop app.

## Keep your existing chats

Install the complete package once to move from an older installation. Run Setup
under the same computer account; for WSL, use the same distribution. Follow its
normal update or repair prompts. Your chats, saved AI accounts, settings and
workspace folders stay in place. You do not need to uninstall first.

For scripts, use the `amplifier` command in place of `amplifier-unified`.

[Something went wrong? Repair Amplifier](RESET.md).

## Updates

Use **Settings → Updates & repair**. In the Windows and Ubuntu native apps, one
Update action handles the desktop app and its local service. In a browser,
updates apply to the connected service; they do not install software on the
computer running the browser. Check the computer named in Settings before
changing its setup.

Choose the channel that suits you:

- **Recommended:** the release selected for everyday use; the default.
- **Preview:** releases that have passed their published-package checks.
- **Experimental:** newest releases; further testing may still be underway.

Updates and repair keep your chats and settings. If Amplifier will not open,
run its installer again under the same account. Your channel choice is preserved.

## Network access

Downloads and updates use public GitHub links; no GitHub sign-in is needed.
The default install and first-use setup of the included service and tools need
no access to PyPI or pythonhosted.org. Extra tools or components you add may
require their own downloads. Ubuntu may still need system packages from its
configured Ubuntu repositories. AI connections and tools need access to the
services you choose.

If your organization blocks a download or certificate step, share the message
with IT.

## Script installation

For a server, Mac, Ubuntu or WSL without a native desktop app, use the shell
installer as your normal account, without sudo. It downloads the prepared
service and web workspace from GitHub. It does not build Python dependencies.
Use `--no-open` when there is no local browser. Open the address Setup prints
from your browser; for another computer, follow the [network setup guide](DEPLOYMENT.md).

Download [install.sh](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.20/install.sh),
then run the downloaded file as your normal account:

```sh
sh "/path/to/install.sh"
```

For an existing installation, use the same script with `--repair --adopt-existing`.
It preserves your update channel; a new installation uses Recommended.

For custom services or other manual setups, see the
[deployment guide](DEPLOYMENT.md#manual-installation).
