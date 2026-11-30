# Recovering a sealed Mac installation

A new verified recovery package can repair the known startup-bytecode problem
without launching the damaged application. This is an explicit recovery action,
not an update or a fresh installer. Close the existing app first.

The native recovery window invokes its **own verified new package's** interpreter:

```sh
NEW_PACKAGE/python/bin/python3.13 -B -I -m amplifier_web.consumer_recovery \
  --installation EXISTING_INSTALLATION_ROOT
```

Do not run this through the old launcher or use its interpreter. Its installation
validation may refuse the damaged payload before a command can run.

Recovery binds the completed private installation record and active application
selection. It checks each selected manifest against the digest recorded by release
delivery, and verifies every original file's bytes and mode. The verified package
or signed native recovery window supplies the executable trust boundary; this
command does not turn a self-authored manifest into a signed release.

Only unlisted `__init__.cpython-313.pyc`, `aliases.cpython-313.pyc` and
`utf_8.cpython-313.pyc` directly under `python/lib/python3.13/encodings/__pycache__`
are eligible. They must be ordinary, single-link, account-owned CPython 3.13 cache
files. Any other addition, missing original, changed byte/mode or invalid identity
refuses recovery before removal. Listed cache files remain original release files.

The command verifies a private backup under the installation's `recovery-backups`
folder, removes only those additions, and repeats normal strict full-inventory
validation. It does not change the manifest, original files, active pointer,
credentials, conversations, Stop state or service registration. It does not start
or stop services. Keep the backup and its receipt until recovery is confirmed.
Concurrent changes cause refusal; the receipt records any removal already made.

Exit status 0 returns JSON with `schemaVersion: 1`, `ok: true`, and status
`repaired` or `unchanged`, plus bound payload identities and backup location.
Exit status 1 returns `ok: false`, status `refused`, and a message. A native wrapper
can then use the existing launcher's ordinary setup observation; successful repair
alone does not claim the host is running, connected or updated.
