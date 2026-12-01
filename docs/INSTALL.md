# Install or update Amplifier

Choose the computer that will run Amplifier. Installers become available
separately for each platform, so their current versions can differ.

## Downloads

Use a download marked **Ready**, then follow the steps for your computer below.
Windows and Mac previews are also available, with the limits described below. A pending row
has no installer link yet.

| Computer | Version | Download |
| --- | --- | --- |
| Windows 11, Intel or AMD | 0.138.10 | **Preview:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.10/AmplifierUnifiedSetup-0.138.10-windows-x64.exe) |
| Mac, Apple silicon | 0.138.9 | **Preview:** [Download disk image](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-setup-0.138.9-darwin-aarch64.dmg) |
| Mac, Intel | 0.138.9 | **Preview:** [Download disk image](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-setup-0.138.9-darwin-x86_64.dmg) |
| Linux, Intel or AMD (x86-64) | 0.138.9 | **Ready:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-0.138.9-linux-x86_64.run) |
| Linux, ARM64 | 0.138.9 | **Ready:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-0.138.9-linux-aarch64.run) |
| WSL 2, Intel or AMD (x86-64) | 0.138.9 | **Ready:** [Download installer](https://github.com/microsoft/amplifier-unified/releases/download/v0.138.9/amplifier-unified-0.138.9-linux-x86_64.run) |

Already using Amplifier? Use **Settings → Updates** for routine updates. To move
an earlier script installation to the full installer, follow
[Keep your existing chats](#keep-your-existing-chats).

If an update fails, follow [Repair a broken installation](RESET.md) for your
installation type. A newer Windows Setup can repair the program while keeping
its data, and earlier Mac/Linux/WSL script installations have a separate reset
command. Full Linux/WSL installers with `--repair` can replace their program
without using the failed updater. The current native Mac preview still lacks a
general external repair choice. Keep your chats and installation folders in place.

### Windows

Open the downloaded `.exe` under your usual Windows account and follow Setup.
Do not use **Run as administrator**. When Amplifier opens, connect an AI account.
Later, open **Amplifier Unified** from the Start menu.

If an older Windows installation times out while checking an update's files,
use the **0.138.10 Windows installer** above to repair it and keep your chats.
See [Repair an update that times out](INSTALL-WINDOWS.md#repair-an-update-that-times-out).

The Windows preview is unsigned. Microsoft Edge may mark it as an uncommon
download. If your computer permits it, open Downloads, choose the file's
**More actions (…) → Keep**, and confirm the download.

On first launch, Windows may ask to install **Amplifier Unified (this PC only)**.
This certificate secures the connection between your browser and Amplifier on
this PC. Follow Amplifier's setup message. Download and certificate policies on a
managed computer still apply; ask IT for help if they block a step.

To uninstall, use **Settings → Apps → Installed apps** in Windows. Choose **No**
when asked whether to delete your chats, settings, and saved accounts if you want
to keep them. Deleting that data requires a separate confirmation. For the complete choices,
file locations, and setup limits, see [Windows installation details](INSTALL-WINDOWS.md).

### Mac

Both downloads are signed and notarized previews. Fresh setup, updates that
preserve chats, and recovery of a partially completed script installation have
passed on an Apple-silicon Mac. The Intel package has passed package checks;
testing on a physical Intel Mac is still pending.

Open the downloaded disk image, then open the Amplifier Setup app inside and
follow its instructions. Connect an AI account when Amplifier opens.

Choose the full **Setup** download for installation or migration. A download
named **Recovery** repairs an existing installation; it is not the full installer.

### Linux

Download the file for your processor. Linux files are named
`amplifier-unified-VERSION-linux-x86_64.run` or
`amplifier-unified-VERSION-linux-aarch64.run`. Run your download in a terminal:

```sh
sh "/path/to/the-downloaded-file.run"
```

Use your regular account, without `sudo`. For a new desktop installation, Setup
opens a local certificate setup guide. Follow that guide to configure browser
trust, then choose **Open Amplifier**. Setup does not install certificate trust
for you. If the guide does not open, its file location is printed in the terminal.

If you are updating an earlier installation that uses its default local HTTP
address, Setup keeps that address and opens Amplifier without a certificate guide.
An installation already using HTTPS keeps its existing certificate identity.

Background startup needs your account's systemd service manager. Setup reports
what is available on your system. A headless installation prints the address and,
for HTTPS, the guide location without opening a browser.

### WSL

Run the matching Linux installer **inside the WSL 2 distribution** where
Amplifier will run. Use the same command as Linux and open the address Setup gives
you. For HTTPS, follow the printed certificate guidance first: trust configured
inside WSL does not automatically configure the Windows browser. An earlier
installation using its default local HTTP address keeps that address and needs
no certificate setup. Background startup needs systemd in that distribution.

WSL and native Windows are separate installations. The Windows `.exe` does not
move a WSL installation or its chats into Windows.

## Keep your existing chats

For an earlier script installation, use the matching installer for your operating
system and account, noting any preview limits above. When Setup recognizes your
installation, choose **Update** or confirm its migration prompt.

Your original data and workspace folders stay in place. Setup preserves saved
chats, accounts, connection settings, the app's sign-in and certificate identity,
queued messages, and your decisions to stop work. It installs the new program
separately; you do not need to copy chat folders or reconnect your AI account.

On Mac, Linux, and WSL, a recognized installation using its default local HTTP
address keeps that address. Update does not create a certificate or ask you to
set up certificate trust for it. Existing HTTPS installations retain their
certificate identity. New installations use HTTPS.

Let active work finish before continuing. On Mac, Linux, and WSL, choosing
**Update** asks the existing service to stop normally. On Windows, confirming
Setup's offer does this for a recognized installation before migration. If the
installation is left stopped, use **Start Amplifier** when you are ready.

A custom background service or changed installation folders may not be recognized.
If Setup cannot confirm ownership, it leaves the existing installation in place
and explains what needs attention. Keep using its original installation method
until that is resolved.

If Setup cannot confirm a change, keep its recovery information and follow its
message. Restoring the previous program keeps the original data; it does not
replace your chats with an older copy or replay messages.

For an earlier WSL installation, run the Linux installer inside the **same WSL
distribution**. Native Windows Setup cannot perform that migration.

## Network access

Full installers and their packaged updates include Python and the dependencies
for the included Work configuration. Installing that included package does not
require PyPI or `files.pythonhosted.org`.

Downloads and update checks still need GitHub and its download servers. An AI
connection needs access to its provider. Component refreshes and custom bundles
may need their own download services. If your organization blocks a
required connection or certificate, share the address and Setup's message with IT.

For manual package installation or a custom service, see
[deployment and recovery](DEPLOYMENT.md).
