# Repair Amplifier

**[Download the installer for your computer](INSTALL.md#downloads)** and run it
again. Your chats, settings and saved AI accounts stay in place. Do not uninstall
first.

1. Let running work finish.
2. Open the installer under your usual computer account. For WSL, use the same
   Ubuntu distribution.
3. Accept the offer to repair or update Amplifier, then open it as usual.

On Ubuntu, installing the `.deb` updates the setup package only — it does not
update or restart your account's running service by itself. After installing
the `.deb`, run `amplifier-setup --repair` in a terminal as your regular
account without `sudo` (add `--no-open` over SSH or on a headless machine).
On WSL, run `amplifier-setup --repair` inside Ubuntu (or rerun `install.sh`
with `--repair --adopt-existing` if installed with the shell script).

## If it still won't open

If installation was interrupted, reopen the same installer and follow its message.
Keep the error message to share with the person helping you. Leave your Amplifier
folders in place.

## Older script installations

The installers can keep a recognized earlier installation's data. If you prefer
the script, follow [script installation and repair](DEPLOYMENT.md#script-installation).

If your installed command still works on macOS or Linux, you can also run:

```sh
amplifier repair
```

Confirm the verified repair plan when asked. This uses your saved update channel
and keeps an already stopped installation stopped. For a custom data folder,
put `--data-dir /path/to/your/data` before `repair`.

An older installation may still use `amplifier-unified`; use its existing command
until you reinstall. The advanced `amplifier reset` command is only for uv-based
script installations. It recognizes an exact older `amplifier-unified` entry and
never replaces another program's `amplifier` command. If repair fails, it restores
the original owned commands and data; a command changed by another installation
is kept for you to resolve. See [Advanced recovery](DEPLOYMENT.md#advanced-repair).
Installations made by the full installer use the installer's **Repair**, including
on managed computers where direct Python package downloads are unavailable.

## Reset everyday preferences

On macOS or Linux, including WSL, open **Settings → Privacy & data → Reset**.
Choose **Preferences only**, review the changes, then choose **Reset preferences**
to restore:

- Global appearance defaults.
- Suggested messages, turned off.
- Notification presentation defaults.

This keeps chats, drafts, queued work, saved connections, computer access,
installation settings and the update channel. **This browser** appearance
profiles and saved looks also stay in place. It does not sign out accounts or
remove their access. Preference Reset is not yet available on native Windows.

Cancel leaves the preferences as they are. If the app cannot confirm the result,
it keeps the original recovery record and does not repeat the reset. Check that
original result before starting another reset.

Resetting these preferences is separate from Repair and from removing Amplifier
or its data. The advanced recovery command has different, broader choices; do
not use it when you only want to restore everyday preferences.

## Start fresh while keeping your chats

On the same Reset page, choose **Start fresh** and review the changes. Amplifier
names the saved settings, connections, local sign-ins and access it will clear.
Your chats, files, drafts, queued messages and installed software stay. Existing
chat choices, the update channel and this browser's appearance also stay.

If those connections are shared with other Amplifier apps or the command line,
the review names the shared folder and asks you to include it explicitly. Nothing
changes until you confirm the resulting review. Finish active work and other
settings operations first; Reset does not cancel them for you.

Start fresh signs you out. Sign in again to set up your connections. Provider
account keys, environment variables, custom credential files, native app
credentials and operating-system permissions can have separate owners; the review
names what remains. Clearing a local saved copy does not revoke a provider account
or another computer's access. Existing private backups are kept and can still
contain older credentials.

If the result is unknown, use **Check result**, or **Check Start fresh result** on
the sign-in page. That checks the original request without sending it again.
Keep the browser's saved receipt until the result is known. Start fresh is not
yet available on native Windows. If the result confirms that settings and access
were not changed, you can review a new Reset after current work finishes.

## Remove the per-user host

The following commands are implemented for consumer installations on macOS and
Linux, including WSL. Installed removal/reinstall acceptance is still pending;
this is not a claim that every published installer offers these commands. An
older script installation without a consumer binding is refused.

Use the installed `amplifier` command under the account that installed it,
without `sudo`. Review the exact paths first:

```sh
amplifier uninstall --plan --json
```

To remove this account's host program and service while keeping data, run:

```sh
amplifier uninstall
```

Confirm when asked. For a custom data folder, put `--data-dir /path/to/your/data`
before `uninstall`. Finish running work first; removal does not discard active
work to proceed. `--yes` confirms software removal only.

If you also want to delete the listed local app database and session settings,
use this alternative **instead of** the command above:

```sh
amplifier uninstall --delete-data
```

Review its paths and separate confirmation. This is not deletion of all Amplifier
data: shared history and connection files, certificates and workspace files stay.
The local database includes other app state as well as the chat index.

These commands do not remove the Mac app in Applications, its privileged helper,
or Ubuntu's system-installed `.deb` package. Those have separate native or
package-manager removal paths. Native Windows also uses its own removal entry.
On WSL, per-user removal does not remove or terminate the distribution.

## Install again after removal

Keep the retained installation and data folders. After a confirmed removal, run
the supported installer again under the same account, using the original
installation folder; for WSL, use the same distribution. Setup recognizes the
completed removal and keeps the retained roots, settings and update channel.
It leaves the host stopped until you explicitly choose Start/Open.

On Ubuntu or WSL, the retained setup package provides this command:

```sh
amplifier-setup --destination "/path/to/original/installation" --no-start
```

The destination is the original installation folder, not its data subfolder.
Confirm the offered plan. If removal or reinstall has an unknown result, keep
its original receipt and use the installer's original-result observation. Do not
repeat removal, delete the retained folders or treat an unknown result as success.
