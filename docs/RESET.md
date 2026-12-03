# Repair Amplifier

**[Download the installer for your computer](INSTALL.md#downloads)** and run it
again. Your chats, settings and saved AI accounts stay in place. Do not uninstall
first.

1. Let running work finish.
2. Open the installer under your usual computer account. For WSL, use the same
   Ubuntu distribution.
3. Accept the offer to repair or update Amplifier, then open it as usual.

On Ubuntu, open **Set up Amplifier** after installing the downloaded package.
On WSL, run `amplifier-setup` inside Ubuntu.

## If it still won't open

If installation was interrupted, reopen the same installer and follow its message.
Keep the error message to share with the person helping you. Leave your Amplifier
folders in place.

## Older script installations

The installers can keep a recognized earlier installation's data. If you prefer
the script, follow [script installation and repair](DEPLOYMENT.md#script-installation).

If your installed command still works on macOS or Linux, you can also run:

```sh
amplifier-unified repair
```

Confirm the verified repair plan when asked. This uses your saved update channel
and keeps an already stopped installation stopped. For a custom data folder,
put `--data-dir /path/to/your/data` before `repair`.

The older `amplifier-unified reset` command remains available for
[Advanced recovery](DEPLOYMENT.md#advanced-repair).

## Reset everyday preferences

On macOS or Linux, including WSL, open **Settings → Privacy & data → Reset
preferences**. Review the changes, then choose **Reset preferences** to restore:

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
