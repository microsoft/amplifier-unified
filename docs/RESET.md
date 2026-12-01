# Repair Amplifier

Use the latest installer to get Amplifier running again. Your chats, settings
and saved accounts are kept. You do not need to uninstall first.

[Windows](#windows) · [Mac](#mac) · [Linux and WSL](#linux-and-wsl) ·
[Still stuck?](#still-stuck) · [Older script installs](#older-script-installs)

[Download the installer for your computer](INSTALL.md#downloads).
Let running work finish, and use your usual computer account.

**Availability:** the updated repair installers described below are not yet published.

## Windows

1. Open the downloaded installer. Do not use **Run as administrator**.
2. Choose **Yes** when Setup offers to update or repair Amplifier and keep your chats and settings.
3. When it finishes, choose **Yes** to **Start Amplifier now?**

## Mac

1. Open the downloaded disk image, then the Amplifier Setup app inside.
2. Choose **Repair or update Amplifier** and follow the prompts.
3. When it finishes, open Amplifier.

## Linux and WSL

In a terminal, run your downloaded installer with `--repair`:

```sh
sh "/path/to/the-downloaded-file.run" --repair
```

Replace the path with your downloaded file. Use your usual account, without
`sudo`. For WSL, run this inside the distribution where Amplifier is installed.
When it finishes, open Amplifier as usual.

## Still stuck?

If repair was interrupted, reopen the **same installer** and follow its instructions.
If it still fails, keep the error message to share with your IT team or the person
helping you. Keep your Amplifier folders in place.

## Older script installs

If you used the old installation script on Mac, Linux or WSL, open a terminal and run:

```sh
amplifier-unified reset
```

Confirm the repair when asked. It installs the latest release and keeps your chats and settings.

[Command won't start?](DEPLOYMENT.md#if-the-launcher-itself-is-broken) ·
[Advanced recovery options](DEPLOYMENT.md#advanced-repair)
