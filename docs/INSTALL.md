# Install or update Amplifier

Download the installer for your computer, then follow its steps below.
Versions can differ by platform.

## Downloads

| Computer | Version | Download |
| --- | --- | --- |
| Windows 11, Intel or AMD | 0.138.10 | **Preview:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.10/AmplifierUnifiedSetup-0.138.10-windows-x64.exe) |
| Mac, Apple silicon | 0.138.9 | **Preview:** [Download disk image](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-setup-0.138.9-darwin-aarch64.dmg) |
| Mac, Intel | 0.138.9 | **Preview:** [Download disk image](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-setup-0.138.9-darwin-x86_64.dmg) |
| Linux, Intel or AMD (x86-64) | 0.138.9 | **Ready:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-0.138.9-linux-x86_64.run) |
| Linux, ARM64 | 0.138.9 | **Ready:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-0.138.9-linux-aarch64.run) |
| WSL 2, Intel or AMD (x86-64) | 0.138.9 | **Ready:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-0.138.9-linux-x86_64.run) |

Windows and Mac are previews; see their limits below.
For routine updates, use **Settings → Updates** in Amplifier.

### Windows

1. Open the downloaded installer under your usual Windows account. Do not use **Run as administrator**.
2. Follow Setup, then choose **Yes** to start Amplifier.
3. Follow the certificate prompt and connect an AI account when Amplifier opens.

The preview is unsigned, so Microsoft Edge may ask you to keep the download.
See [Windows installation steps](INSTALL-WINDOWS.md) for that prompt and the
first-start certificate question. Later, open **Amplifier Unified** from the Start menu.

### Mac

1. Open the downloaded disk image, then the Amplifier Setup app inside.
2. Follow Setup and approve its certificate prompt when asked.
3. Open Amplifier and connect an AI account.

Both previews are signed and notarized. Installation and migration have been
tested on Apple silicon. The Intel download has passed package checks; testing
on a physical Intel Mac is still pending. Use **Setup**, not the separate
startup-cache **Recovery** download, to install Amplifier.

### Linux

Run your downloaded file in a terminal, using your usual account without `sudo`:

```sh
sh "/path/to/the-downloaded-file.run"
```

For a new installation, follow the certificate guide Setup opens, then choose
**Open Amplifier**. Setup does not add browser trust automatically. If the guide
doesn't open, use the location printed in the terminal.

Background startup requires systemd for your account. On a computer without a
desktop, Setup prints the address and guide location instead.

### WSL

Run the Linux installer **inside your WSL 2 distribution**, using the command above.
That distribution needs systemd for background startup. Open the address Setup
provides in your Windows browser. Follow any certificate guidance there; trusting
a certificate inside WSL does not also trust it in Windows.

WSL and native Windows are separate installations. Windows Setup does not move
or repair chats from WSL.

## Keep your existing chats

Let running work finish. Use the matching installer under the **same computer
account**; for WSL, use the **same distribution**. When Setup recognizes your
installation, accept its offer to update it and keep your chats.

Your chats, saved accounts, settings and workspace folders stay in place.
Existing addresses and certificates are kept, as are queued messages and Stop
choices. You do not need to copy data folders or reconnect your AI account.
If Setup leaves Amplifier stopped, choose **Start Amplifier** when ready.

If Setup cannot recognize the installation or finish a change, keep its message
and your folders intact. Follow [Repair Amplifier](RESET.md). A current repair
script is available there for Mac, Linux and WSL, including older script
installations. The linked Windows 0.138.10 preview fixes an older
update-verification timeout but does not provide general same-version repair.

## Network access

Full installers include Python and the standard dependencies; initial installation
does not need PyPI or `files.pythonhosted.org`. Downloads and updates still need
GitHub, and your AI account needs its provider. Additional tools may need other
downloads. If your organization blocks a step, share its message with IT.

## Advanced installation

For older scripts, manual packages or custom services, use the
[deployment guide](DEPLOYMENT.md#manual-installation).
