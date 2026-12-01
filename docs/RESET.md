# Repair a broken installation

Choose the repair for the installation you already use. Keep its data folder;
you do not need to delete chats or uninstall to diagnose a failed update.

* **Windows Setup installation:** use the latest full Windows Setup under the same
  Windows account. Choose **Update or repair Amplifier and keep your chats and
  settings**, then choose whether to start it. This runs outside the installed
  updater. See [Windows repair steps](INSTALL-WINDOWS.md#repair-an-update-that-times-out).
  Repair-capable Setup can reinstall the same exact release or install a newer
  one, including when ordinary program files are damaged or missing. It requires
  intact installation identity metadata and records, and verifies the original
  account and registration. Keep
  its message and recovery files if those cannot be verified.
* **Earlier script installation on Mac, Linux or WSL:** use the reset command
  below. It installs the latest published application without running the
  failed in-app updater. It still downloads dependencies from package registries.
* **Full Linux or WSL installer:** run the matching full installer with
  `--repair`, as described below. It uses the program included in that download
  without running the broken updater or downloading its dependencies again.
* **Full Mac installer:** open a repair-capable full Setup and choose **Repair or
  update Amplifier**. It replaces the program using that download and keeps
  chats, settings and the connection. A healthy installation keeps **Open** as
  its primary choice. Older Setup downloads only observe an existing install;
  the separate Mac **Recovery** download fixes a specific startup-cache problem
  and is not a general repair. The script reset does not apply to full installs.

WSL and native Windows have separate installations and data. Repair WSL inside
the same distribution; Windows Setup does not move or repair its chats.

**Download availability:** the previews currently linked in the download table
predate the same-version and damaged-program repair improvements. Those require
new full installers; publishing a newer application alone does not add repair
to an old downloaded Setup file. Do not uninstall or delete data to work around
an older installer's refusal.

## Repair a full Linux or WSL installation

Download the full installer for the same platform and processor. Use the same
version or a newer version, then run it under the account that installed Amplifier:

```sh
sh "/path/to/the-downloaded-file.run" --repair
```

An older installer that does not recognize `--repair` cannot provide this path.
Keep the existing installation and obtain a newer full installer; do not remove
its data or installation record to force a fresh install.

Let active work finish first. Repair verifies the supplied program separately,
pauses the existing service normally and replaces only its program files.
Chats, settings, accounts, addresses, certificates, held messages and Stop
decisions stay in place. An already stopped service stays stopped; use its normal
start command when ready. A running service restarts after successful repair,
unless you add `--no-start`.

An interrupted repair retains its original operation and previous program files.
Reopening the installer checks that operation; it does not repeat an uncertain
stop, replacement or start. Keep its reported operation for recovery. Restoration
changes only the program and its launch selection, never a saved chat snapshot.
To request that restoration, run the same installer with `--restore-previous`.
It requires Amplifier to be stopped and leaves it stopped. If another service or
newer work now owns the installation, it refuses rather than overwriting it.
An unrecognized owner or ongoing update/configuration operation still needs its
original owner; repair does not discard it.

## Repair an earlier script installation

Use `amplifier-unified reset` when an update was interrupted, installed packages
were edited, or damaged runtime caches prevent Unified from starting. It repairs
the supported **uv tool installation** on Linux, WSL and macOS, preserving the
existing data folder. A full-installer binding, even a damaged one, stops reset
before service changes, downloads or cache retirement.

```sh
amplifier-unified reset --dry-run
amplifier-unified reset
```

Reset shows its plan and asks for confirmation. Use `--yes` for unattended repair.
Run it as the account that installed Unified, with the same `UV_TOOL_DIR` and
`UV_TOOL_BIN_DIR` if those were customized. For a custom data directory:

```sh
amplifier-unified reset --data-dir /path/to/unified-data
```

## What it does

1. Resolves the latest published stable Unified release to an exact Git commit.
   That is the highest stable version tag whose checksum file is public. It is
   not GitHub's "latest" marker, which stays on an earlier compatibility release
   while platforms are delivered independently. Reset looks at the newest five
   tags, because the newest publication can be unfinished. Git reads the tags,
   and one request without authentication asks GitHub for each release's
   checksum file; neither the GitHub CLI nor the GitHub REST API is used. A
   failed read stops reset with its reason: reset does not go on to an older
   release. No model/provider requests are made.
2. Stops the generated systemd/launchd service for this data directory. Stop
   manually launched hosts and workers first; reset refuses detected running
   processes. Do not run other installers or start hosts during repair.
3. Moves the old uv tool environment aside and installs a completely fresh app
   and dependencies, bypassing uv caches and project configuration. This removes
   local changes inside the managed installation. Development checkouts are left
   alone; reset installs the normal uv tool rather than repairing a checkout.
4. Checks the new app's imports, bundled web assets, authentication library and
   worker bootstrap. If installation or validation fails, restores the old
   environment and launcher.
5. Retires Unified's `updates`, `runtime`, `foundation`, and `source-store`
   directories to a recovery backup. This clears active version pointers,
   downloaded source edits, worker environments and failed update candidates.
   Before retirement, converts legacy saved conversation module sources from
   verified managed-cache paths to exact Git repository/commit/subdirectory
   references. Both saved overrides and effective snapshots are covered; external
   local sources and existing Git pins are unchanged. The freshly verified
   installation prepares this conversion, not the installation being repaired.
   It clears only the saved update status in the application database, including
   interrupted-update fences; a database backup is taken first.
6. Starts the generated service again, then runs `doctor` and `service status`.
   It waits up to one minute for the configured app to respond and only says
   “Unified is ready” after both checks pass. Use `--no-start` to leave it stopped;
   both checks still run, but a stopped service is expected in that mode.
   Installation verification, saved update-state changes and a passing `doctor`
   qualify an intentional `--no-start` reset as successful without a listener.
   The next message can take a few minutes while worker caches rebuild.

**Chats, credentials, settings, TLS certificates, attachments, bookmarks, workspace
files and unrecognized data are preserved.** The separate `~/.amplifier` data and
shared session store are untouched. Optional desktop/TUI features can be enabled
again in Settings after this base installation repair.

This is installation recovery, not a factory wipe or a database salvage tool.
Invalid user configuration or a corrupt chat database may still need separate
repair. Custom/unmanaged service definitions require separate attention. External
shared source stores are not cleared: unset `AMPLIFIER_SOURCE_STORE` before
reset, and repair an externally configured store separately if necessary.

### Saved plans and in-app cache reset

The in-app **cache** reset uses the same pre-retirement conversion when it keeps
conversations. Runtime-only reset does not convert plans. Selecting conversations
as well retires their plans with their existing private backup instead.

Conversion does not select today's bundle defaults, drop disabled modules or
rewrite module configuration. It requires verified source metadata and a clean
checkout at the recorded commit. An unreferenced damaged cache does not block
reset. A referenced source that is missing, modified or unverifiable does block
cache retirement; reset cannot reconstruct that source honestly. The error (in
the CLI's private repair report) names the saved plan that needs attention.
Redirected private configuration paths refuse conversion. Reset does not impose
a separate plan-size limit; reads use the existing file's size.

Reset checks module declaration `source` fields, including nested agents and
spawn tools, and explicit root/agent context-file maps. A context-file path still
inside a retiring directory stops reset before cache moves: module provenance
does not prove how to reconstruct that resource. Opaque module configuration
(including `tool-skills.config.cache_dir`), prompts and log paths are preserved,
not reinterpreted as executable sources or rewritten by the host.

Pending configuration requests with those declared source/resource dependencies
must be resolved through their original operation first. Successful application
and cancellation remove the queue file; retained finished operation records are
history and do not block reset. A remaining queue file is not proof of completion.
Reset never rewrites a retained request or sealed receipt, clears its hold, or
replays the change.

All conversions are prepared before saved plans are changed. Original plan bytes
are retained in the CLI recovery directory or the in-app private backup. If plan
application or cache retirement fails before logical state changes, the changed
plans and already moved cache directories are restored. Once the in-app reset
begins catalog, history or settings publication, a failure may follow a committed
database change. It retains the completed filesystem changes and recovery backup,
reports failure and does not attempt a file-only undo or claim reset success.
This is not a fallback that runs code from reset backups.
After a successful reset, normal runtime preparation fetches the exact saved
source revisions; unavailable repositories or credentials can still prevent that
preparation.

## If the launcher itself is broken

Reset normally works even when application dependencies or an active update
receipt are broken. If the Python environment or reset module itself is missing,
run a fresh copy of the same dependency-free recovery script with system Python:

```sh
repair_dir=$(mktemp -d)
curl --proto '=https' --tlsv1.2 -fsSL \
  https://raw.githubusercontent.com/microsoft/amplifier-unified/main/amplifier_web/reset.py \
   -o "$repair_dir/reset.py" &&
curl --proto '=https' --tlsv1.2 -fsSL \
  https://raw.githubusercontent.com/microsoft/amplifier-unified/main/amplifier_web/reset_retention.py \
  -o "$repair_dir/reset_retention.py" &&
curl --proto '=https' --tlsv1.2 -fsSL \
  https://raw.githubusercontent.com/microsoft/amplifier-unified/main/amplifier_web/app_optional_features.py \
  -o "$repair_dir/app_optional_features.py" && python3 "$repair_dir/reset.py"
```

Use Python 3.10+ for this recovery script. uv obtains Python 3.13 for the new app.
The script and the two files beside it use only the standard library, with
the same options and safeguards as the installed command. The script needs both
of those files: without one of them it stops at once and changes nothing. Keep
all three files from the same reviewed revision together; no ordinary app
dependencies are imported into the emergency script. Saved-plan conversion runs
only in the freshly verified installation's isolated interpreter.

### Public downloads on a device with restricted GitHub sign-in

An account's organization policy can deny authenticated requests even when the
repository is publicly readable. Release checks try public access first. To also
bypass personal Git credential helpers, injected headers, and HTTPS-to-SSH URL
rewrites during repair, use:

```sh
amplifier-unified reset --anonymous
# Or append --anonymous to the standalone recovery script above.
```

This applies to the repair's downloads, including its Git dependencies. It does
not sign you out or change your Git configuration. For future background updates
and bundle preparation, install the service with the same download policy:

```sh
AMPLIFIER_GITHUB_ACCESS=anonymous amplifier-unified service install --replace
```

This command backs up the generated service definition and restarts Unified;
wait for current work to finish first. Use the same `--data-dir` and `--workspace`
as your existing installation if customized. Both systemd and launchd retain the
choice across service replacement. Set `AMPLIFIER_GITHUB_ACCESS=auto` with the
same command to restore normal Git configuration and authenticated fallback.
For a foreground host, set the variable on `amplifier-unified serve` instead.

Anonymous mode is for public sources. Private sources still require authorized
access and will fail in this mode. Personal Git proxy/CA configuration is also
bypassed; configure necessary transport settings through the process environment.
This is a download compatibility option, not a sandbox for arbitrary Git sources.
For the older online script installation, `scripts/install.sh --anonymous` applies
this policy to dependency downloads and the new background service as well. See
[installer downloads](INSTALL.md#downloads) for full installers.

To reinstall a specific trusted release wheel or Git revision instead of looking
up the latest release:

```sh
amplifier-unified reset --source /path/to/amplifier_unified-VERSION-py3-none-any.whl
```

Only use sources you trust: installing a package can execute its build code.
The source must provide the `amplifier-unified` distribution.

## Recovery backups

Reset prints the path to a private repair report containing the exact backup locations.
Package lists and service-manager details go into this report by default. Use
`reset --verbose` to also display technical details. During longer steps, reset
prints elapsed time so you can see it is still working.

`doctor` and `service status` provide short summaries by default; use `--verbose`
for technical details. Both return a nonzero exit code when a check fails. Service
status checks the running app’s version and data directory, not just whether a
background process exists. A failed startup check leaves the fresh installation
in place and reports that it is not ready; it does not claim a successful repair.

Retired runtime directories and a copy
of the database are under `<data-dir>/reset-backups/<id>/`. The old app environment
is retained outside uv's tool directory, under the sibling
`<tool-directory-name>-amplifier-unified-recovery/<id>/previous`. Failed
replacement environments are retained in that same recovery folder as `failed`.
The backup manifest records the exact path. Keeping recovery copies and the
installation repair lock outside uv's tool directory prevents them from being
mistaken for installed tools by `uv tool list` and `uv tool upgrade`.
Older versions used hidden `.amplifier-unified-reset-<id>` and
`.amplifier-unified-failed-<id>` tool-directory siblings. The manifest in
the data backup records the paths. Backups can contain credentials or private
conversation data; keep them private. They are not active runtime paths.

### One shared reset recovery point

After a **successful** CLI or in-app reset, Unified automatically retains its
recovery set and deletes older validated successful reset sets for that same
data directory. The two entry points share one keep-one policy, not one backup
each. A set includes every paired recovery folder, including the previous tool
environment outside the data directory. For in-app resets,
`backups/<id>/private-state.tar.gz` and `backups/reset-<id>/` are one set with
the same operation ID. Recovery covers the latest reset, not a separate point
for each previously selected component. Archive contents and restore format
are unchanged.

CLI reset commits success only after installation verification, saved update
state, restart and passing `doctor` and service-status checks. With `--no-start`,
verified installation and passing `doctor` count as a successful, intentionally
stopped reset. A failing doctor, installation, rollback, startup or readiness
check does **not** prune earlier sets. In-app success requires both the applied
reset stores and its terminal action outcome to be durably saved.

Reset ownership and monotonic successful-completion order live in
`<data-dir>/reset-recovery/state.json`; modification times do not choose the
retained point. Do not edit this ledger or member ownership markers. Pending,
failed, cancelled, interrupted or unverified attempts are preserved as unresolved
recovery evidence; a later success does not silently discard them. Legacy CLI
manifests lack a reliable successful-completion witness, and legacy in-app
archives cannot reliably be paired with retained originals. Those copies are
reported for explicit review, never paired by timestamps or automatically
deleted. Independent manual private backups, migration backups, current data,
workspaces and shared CLI history are not reset-retention candidates. Storage
keeps the newest manual private backup separately and protects reset members.

If deletion fails, Unified reports **reset succeeded; older-backup cleanup
incomplete**, preserves the new point and saves retry progress. It does not
claim exactly one set remains. Resolve the reported access/I/O issue, then retry
without resetting again:

```sh
amplifier-unified reset --data-dir /path/to/unified-data --cleanup-only
```

The equivalent in-app/agent action is `maintenance.resetCleanup`. The next
successful reset also retries obsolete-member cleanup. Cleanup is awaited, runs
off the in-app event loop and outside database/runtime/publishing locks, and
does not replay reset changes. Unresolved attempts and ambiguous legacy material
still need explicit owner review. If committing the retention ledger itself
fails after a healthy reset, old copies remain; do not promote the unverified
record by hand or assume cleanup retry can establish missing success evidence.

Do not restore an old update pointer by itself: it refers to matching retired
runtime directories. Keep recovery copies private.

### Linux: background service manager unavailable

Reset reconnects to your existing user service manager when a terminal is missing its login environment. If Linux reports “Failed to connect to bus” or “No medium found” and no user service manager is available, sign in directly as the account that installed Unified and retry. On a machine without a desktop login, an administrator may need to enable background services for that account with `sudo loginctl enable-linger ACCOUNT`, then have that user sign in again. Run reset as the original user, never with `sudo`. Reset leaves the installation unchanged when it cannot safely stop the service.

Reset lists stable Git tags using the selected Git access mode, then checks
public checksum files anonymously. A missing checksum skips that tag; other
lookup failures stop discovery without falling back to GitHub's latest marker.
The error distinguishes HTTP failures (including reported rate limits), DNS,
timeouts and TLS certificate verification. It never disables TLS verification.
Use the private repair report for more detail.

If Git downloads work but release discovery is unavailable, you can bypass the
lookup with `amplifier-unified reset --anonymous --source git+https://github.com/microsoft/amplifier-unified@FULL_RELEASE_COMMIT`.
Replace `FULL_RELEASE_COMMIT` with the exact commit of a verified published
release; do not use a moving branch. This performs the normal repair, including
its backup and service restart. `--anonymous` alone does not bypass network,
certificate or rate-limit failures.

Public repository downloads automatically retry once without GitHub sign-in when
an account is rejected by organization SSO or authentication. The retry affects
only child downloads and leaves your saved sign-ins and Git configuration intact.
`--anonymous` remains available to force that mode immediately. Private sources
still need authorized access. This policy also applies to in-app update downloads;
see the [repository access contract](../contracts/repository-access.v1.md).
