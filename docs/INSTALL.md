# Install Amplifier

**Easiest option:** visit **[microsoft.github.io/amplifier](https://microsoft.github.io/amplifier/)**,
download Amplifier for your computer, and open it. First-time setup downloads
the latest Amplifier automatically over the internet—no Python, Git, or
developer tools required. Connect your AI account when Amplifier opens.

## Downloads

<!-- downloads-table:start -->
| Computer | Download |
| --- | --- |
| Windows 11, Intel or AMD | [Amplifier Setup](https://github.com/microsoft/amplifier-unified/releases/download/v0.144.14/AmplifierSetup-0.144.14-windows-x86_64.exe) |
| Windows 11, ARM64 | [Amplifier Setup](https://github.com/microsoft/amplifier-unified/releases/download/v0.144.14/AmplifierSetup-0.144.14-windows-aarch64.exe) |
| Mac, Apple silicon | [Amplifier for Mac (.dmg)](https://github.com/microsoft/amplifier-client-macos/releases/download/v0.1.29/Amplifier-macOS-full-darwin-aarch64.dmg) |
| Mac, Intel | [Amplifier for Mac (.dmg)](https://github.com/microsoft/amplifier-client-macos/releases/download/v0.1.29/Amplifier-macOS-full-darwin-x86_64.dmg) — preview. |
| Ubuntu, Intel or AMD | [Ubuntu desktop package (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.24/amplifier_0.142.24_amd64.deb) |
| Ubuntu, ARM64 | [Ubuntu desktop package (.deb)](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.24/amplifier_0.142.24_arm64.deb) |
| Ubuntu in WSL 2 | Use the [shell/headless installer](#wsl) inside your WSL distribution. |
<!-- downloads-table:end -->

Amplifier is in early preview.

### Windows

Use Windows 11. Open the downloaded setup file under your usual Windows account
and follow the prompts. Approve the local certificate prompt if shown. You do
not need WSL, Python, or Git. Later, open **Amplifier** from the Start menu.

The preview installer is unsigned. If Edge or Windows holds the download,
see the short [Windows guide](INSTALL-WINDOWS.md#windows-or-edge-holds-the-download).

### Mac

Requires macOS 26 or later. Open the downloaded `.dmg`, drag **Amplifier** into
**Applications**, then open **Amplifier** from Applications. The app is signed
and notarized; approve the normal macOS security and local-certificate prompts
when shown.

### Linux

Open the downloaded `.deb` with Ubuntu's package installer, then open
**Amplifier** from your app menu and follow setup. If Amplifier shows a
certificate prompt, follow its steps (Ubuntu may ask for your administrator
password), then quit and reopen **Amplifier**.

From a terminal, you can install with `sudo apt install ./<downloaded-file>.deb`,
then open **Amplifier** from the app menu. On a headless machine or over SSH,
run `amplifier-setup` as your regular account without `sudo` (use
`amplifier-setup --repair` to update or repair an existing install, and add
`--no-open` when there is no local browser). For access from another computer,
see the [network setup guide](DEPLOYMENT.md).

### WSL

Run the [shell/headless installer](#script-installation) **inside the WSL 2
distribution** where you want Amplifier, as your normal Linux account (systemd
must be enabled). Open the address Setup prints in your Windows browser and
follow its certificate prompt. WSL and native Windows keep separate
installations and chats.

## Keep your existing chats

Upgrading from an older version? Just run the current installer under the same
computer account (or the same WSL distribution) and accept the update or repair
prompt. Your chats, saved AI accounts, settings, and workspaces stay in place—no
need to uninstall first.

If you use terminal scripts, the command is now `amplifier` (replacing
`amplifier-unified`).

[Something went wrong? Repair Amplifier](RESET.md).

## Updates

Open **Settings → Updates & repair** to check for and install updates. Updates
keep your chats and settings. You can choose an update channel there:

- **Recommended** (default): tested for everyday use.
- **Preview**: newer releases that have passed automated package checks.
- **Experimental**: newest builds while testing is still underway.

If Amplifier won't open, re-run the installer from
[microsoft.github.io/amplifier](https://microsoft.github.io/amplifier/) under
the same account. Your chats, settings, and channel choice stay intact.

## Network access

Downloads and updates come from public GitHub links—no GitHub sign-in is needed.
The default installation needs no PyPI access; AI accounts and optional tools
connect to the services you choose. If your organization blocks a download or
certificate step, share the message with IT.

## Script installation

For a server, WSL, or terminal-only Mac/Ubuntu machine without a desktop app,
download [install.sh](https://github.com/microsoft/amplifier-unified/releases/download/v0.142.20/install.sh)
and run it as your normal account (without `sudo`):

```sh
sh "/path/to/install.sh"
```

Add `--no-open` when there is no local browser, or `--repair --adopt-existing`
to repair an existing installation while keeping its data and update channel.
Open the address Setup prints in your browser; to connect from another computer,
see the [network setup guide](DEPLOYMENT.md).

For manual `uv` installation or custom services, see the
[deployment guide](DEPLOYMENT.md#manual-installation).
