# Repair Amplifier

Use the latest installer to get Amplifier running again. Your chats, settings
and saved accounts are kept. You do not need to uninstall first.

[Windows](#windows) · [Mac](#mac) · [Linux and WSL](#linux-and-wsl) ·
[Still stuck?](#still-stuck) · [Older script installs](#older-script-installs)

[Download the installer for your computer](INSTALL.md#downloads).
Let running work finish, and use your usual computer account.

For an existing Mac, Linux or WSL installation, use the
[current repair script](https://github.com/microsoft/amplifier-unified/releases/download/v0.141.4/install.sh).
It downloads the Recommended release and keeps your existing data and address.
The older Mac disk images in the download table are fresh-install previews;
use the repair script to repair an existing installation.

## Windows

1. Open the downloaded installer. Do not use **Run as administrator**.
2. Choose **Yes** when Setup offers to update or repair Amplifier and keep your chats and settings.
3. When it finishes, choose **Yes** to **Start Amplifier now?**

## Mac

Download the repair script above, open Terminal, and follow the same steps as
Linux below. Use your usual account, without `sudo`.

## Linux and WSL

In a terminal, run the downloaded repair script:

```sh
sh "/path/to/install.sh" --repair --adopt-existing
```

Replace the path with your downloaded file. Confirm that you want to keep and
update your installation when asked. Use your usual account, without
`sudo`. For WSL, run this inside the distribution where Amplifier is installed.
When it finishes, open Amplifier as usual.

## Still stuck?

If repair was interrupted, reopen the **same installer** and follow its instructions.
If it still fails, keep the error message to share with your IT team or the person
helping you. Keep your Amplifier folders in place.

## Older script installs

The repair script above also recognizes older script installations. Run it under
the same account and, for WSL, inside the same distribution. You can also use
the installed command when it still starts:

```sh
amplifier-unified reset
```

Confirm the repair when asked. It installs the latest release and keeps your chats and settings.

[Command won't start?](DEPLOYMENT.md#if-the-launcher-itself-is-broken) ·
[Advanced recovery options](DEPLOYMENT.md#advanced-repair)
