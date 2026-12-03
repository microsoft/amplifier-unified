# Install Amplifier

Download the setup file for your computer. It downloads the current release and
keeps your existing chats and settings. An internet connection is required.

## Downloads

| Computer | Download |
| --- | --- |
| Windows 11, Intel or AMD | [Amplifier Setup](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.27/AmplifierSetup-0.141.27-windows-x86_64.exe) |
| Windows 11, ARM64 | Not available yet. |
| Mac, Apple silicon | [Amplifier Installer (.pkg)](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.21/Amplifier-Installer.pkg) |
| Mac, Intel | [Amplifier Installer (.pkg)](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.21/Amplifier-Installer.pkg) — preview. |
| Ubuntu, Intel or AMD | [Ubuntu desktop package (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.39/amplifier-setup_0.141.39_amd64.deb) — preview. |
| Ubuntu, ARM64 | [Ubuntu desktop package (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.39/amplifier-setup_0.141.39_arm64.deb) |
| Ubuntu in WSL 2 | Use the shell-only [Ubuntu package matching your computer](#wsl). |

The Mac and Windows installers are previews.

### Windows

This preview includes the desktop app and has been verified for repair of an
existing Amplifier installation.

Open the downloaded setup file under your usual Windows account and follow its
steps. Approve the local certificate prompt if shown. You do not need WSL,
Python or Git. Later, open **Amplifier Unified** from the Start menu.

The preview installer is unsigned. If Edge or Windows holds the download,
follow the short [Windows guide](INSTALL-WINDOWS.md#windows-or-edge-holds-the-download).

### Mac

Open the downloaded `.pkg`, follow Installer, and approve its security prompts.
The package is signed and notarized. New installations trust Amplifier's local
certificate for the computer; signing in still requires your account.
After setup, open **Amplifier** from Applications.

### Linux

Open the downloaded `.deb` with Ubuntu's package installer. On either
architecture, open **Amplifier** from the app menu and follow its setup prompts.
The Intel or AMD desktop preview has been verified for setup over an existing
installation.

If Amplifier shows a certificate guide, follow its steps to approve the local
certificate before signing in. Ubuntu may ask for your administrator password.
Save any work, then quit and reopen **Amplifier** from the app menu.

You can also install the package from a terminal with
`sudo apt install ./<downloaded-file>.deb`, then follow the app-menu steps above.
For shell-only use, choose the [packages below](#wsl) or the
[installation script](#script-installation). For access from another computer,
see the [network setup guide](DEPLOYMENT.md).

### WSL

Choose the shell-only Ubuntu package matching your computer:
[Intel or AMD (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.15/amplifier-setup_0.141.15_amd64.deb)
or [ARM64 (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.15/amplifier-setup_0.141.15_arm64.deb).

Install it **inside the WSL 2 distribution** where you
want Amplifier, then run `amplifier-setup` there. The distribution needs systemd.
Open the address it provides in your Windows browser and follow its certificate
guidance. WSL and native Windows keep separate installations and chats.

## Keep your existing chats

Let running work finish. Run Setup under the same computer account; for WSL,
use the same distribution. Accept its offer to update or repair the existing
installation. Your chats, saved AI accounts, settings and workspace folders stay
in place. You do not need to uninstall first.

[Something went wrong? Repair Amplifier](RESET.md).

## Updates

Use **Settings → Updates**. Choose the channel that suits you:

- **Recommended:** the release selected for everyday use; the default.
- **Preview:** releases that have passed their published-package checks.
- **Experimental:** newest releases; further testing may still be underway.

The installer version can be older than the app it installs. Reinstalling keeps
your channel choice.

## Network access

Setup downloads Amplifier from public GitHub links; no GitHub sign-in is needed.
Connect an AI account when Amplifier opens. If your organization blocks a download
or certificate step, share the message with IT.

## Script installation

Bash remains available for Mac, Ubuntu and WSL:
[download install.sh](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.15/install.sh)
and follow the [script steps](DEPLOYMENT.md#script-installation).

For custom services or other manual setups, see the
[deployment guide](DEPLOYMENT.md#manual-installation).
