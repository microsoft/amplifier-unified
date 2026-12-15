# Repair Amplifier

If Amplifier won't open, won't update, or seems stuck, **[download the latest
installer](INSTALL.md#downloads)** (or get it from
[microsoft.github.io/amplifier](https://microsoft.github.io/amplifier/)) and run
it again. Your chats, settings and saved AI accounts stay in place. Do not
uninstall first.

1. Let running work finish.
2. Open the installer under your usual computer account. For WSL, use the same
   Ubuntu distribution.
3. Accept the offer to repair or update Amplifier, then open it as usual.

**Ubuntu & WSL note:** Installing a `.deb` updates the setup package without
restarting your running service. After installing the `.deb`, run
`amplifier-setup --repair` in a terminal as your regular account without `sudo`
(add `--no-open` over SSH or on a headless machine). On WSL, run
`amplifier-setup --repair` inside Ubuntu, or re-run `install.sh` with
`--repair --adopt-existing` if you used the shell script.

If setup was interrupted, open the same installer again and follow its prompt.
Keep any error message if you need to ask for help, and leave your Amplifier
folders in place.

## Reset preferences or start fresh

If Amplifier opens normally and you want to clear settings without reinstalling,
open **Settings → Privacy & data → Reset** (available on Mac, Ubuntu, and WSL;
coming to Windows):

- **Preferences only:** restores appearance, suggested messages, and
  notification defaults. Keeps your chats, AI accounts, and connections.
- **Start fresh:** clears saved settings, AI connections, and local sign-ins so
  you can set them up again. Keeps your chats, files, drafts, and installed app.

Amplifier shows a summary of what will change before you confirm. Finish active
work first.

## Uninstall Amplifier

- **Windows 11:** Open **Settings → Apps → Installed apps**, find
  **Amplifier**, and select **Uninstall**. Choose whether to keep or delete your
  chats and settings.
- **Mac:** Quit **Amplifier**, then drag **Amplifier** from **Applications** to
  the Trash. To also remove this account's local background service while keeping
  your chats, run `amplifier uninstall` in Terminal (without `sudo`).
- **Ubuntu & WSL:** Run `amplifier uninstall` as your regular account (without
  `sudo`) to remove the local service while keeping your data, or
  `amplifier uninstall --delete-data` to also remove the local app database. On
  Ubuntu desktop, remove the system package with `sudo apt remove amplifier`.

To reinstall later and keep your retained settings, run the installer again
under the same account.

## Older script and terminal installations

If you installed Amplifier with a shell script or `uv` on Mac, Linux, or WSL:

- **Recommended:** download the current installer or follow
  [script installation](DEPLOYMENT.md#script-installation) to upgrade while
  keeping your data.
- **Quick CLI repair** (when the command still works): run `amplifier repair`
  (or `amplifier-unified repair` on older installs) and confirm the plan.
- **Deep `uv` recovery:** for older `uv`-based installations only, see
  [Advanced repair](DEPLOYMENT.md#advanced-repair) (`amplifier reset`).
