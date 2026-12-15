# Cut a release

Releases run on GitHub-hosted runners. Maintainers only need repository access
and user-facing release notes—no local build machine, SSH session, or signing
keys are needed for routine application releases that reuse compatible public
runtimes.

## 1. Request, merge, watch

1. Merge the intended changes (and any component updates) into `main`. Make sure
   no other release request or delivery run is already in progress.
2. Start **Actions → Request release → Run workflow** on `main`:

   | Input | What to enter |
   | --- | --- |
   | **Version** | `patch` normally, or `minor` / explicit `X.Y.Z` when needed |
   | **Notes** | One user-facing summary, or a title line followed by one change per line |
   | **Notice assessment** | `none`, or `structured-entry` for a high-impact user notice |
   | **Notices** | Empty for `none`; otherwise the notice JSON described in the [release guide](validation/release-qualification.md) |

   Or from the CLI (save notes to a UTF-8 file with real newlines):

   ```sh
   gh workflow run release-request.yml \
     --repo microsoft/amplifier-unified --ref main \
     -f version=patch \
     -F notes=@release-notes.txt \
     -f notice_assessment=none
   ```

3. Open the draft PR linked in the run summary. GitHub prepares the version,
   notes, and bundled web assets and starts **Fast release checks**. Review the
   PR and check results, mark it ready, and merge through normal repository
   rules. (Do not add `--admin` to general release recipes.)
4. Watch the three automatic workflows complete:
   - **Publish application release** (`release.yml`) — tags and uploads immutable assets.
   - **Release smoke and nightly verification** (`post-release.yml`) — verifies installed packages.
   - **Deliver application release** (`release-delivery.yml`) — composes and smoke-tests all six platforms (Mac ARM64/x64, Linux ARM64/x64, Windows ARM64/x64), then promotes **Experimental**, **Preview**, and **Recommended** together on `release-channels`.

   A release is complete only when **Deliver application release** succeeds and
   writes its `delivery-completion.json` receipt. A published tag alone is not
   complete.

## 2. Update consumer download links (installer releases only)

**Routine service/web releases need no download-link changes:** existing installs
update automatically via `release-channels`, and new installs pull the current
channel release.

**Whenever a new native installer (`.exe`, `.dmg`, `.deb`) or `install.sh` is
published** (including Mac releases from `microsoft/amplifier-client-macos`),
update the single download manifest so all docs and
[microsoft.github.io/amplifier](https://microsoft.github.io/amplifier/) stay in
sync:

1. Edit [`docs/downloads.json`](downloads.json) with the new immutable GitHub
   release download URL (never `/releases/latest/download/`).
2. Sync Markdown docs and verify every link returns HTTP 200:

   ```sh
   python scripts/sync_downloads.py --check-urls
   pytest tests/test_installation_guidance.py
   ```

   This automatically updates the table in `docs/INSTALL.md` and the `install.sh`
   links in `docs/INSTALL.md` and `docs/DEPLOYMENT.md`.
3. Merge the PR to `main`.
4. Refresh the public website immediately (otherwise its scheduled workflow
   rebuilds automatically every 6 hours):

   ```sh
   gh workflow run consumer-site.yml --repo microsoft/amplifier --ref main
   ```

   Wait for the deploy job to finish, then confirm the updated links on
   <https://microsoft.github.io/amplifier/>.

> **Why this prevents drift:** `docs/downloads.json` is the single source of
> truth. CI in `amplifier-unified` (`test_installation_guidance.py`) fails if
> `docs/INSTALL.md` or `docs/DEPLOYMENT.md` drifts from it, and
> `microsoft/amplifier` builds the website straight from `docs/downloads.json`
> without manual commit/SHA pinning or Markdown scraping. Platform repos like
> `amplifier-client-macos` link to `https://microsoft.github.io/amplifier/`
> instead of duplicating versioned URLs.

## 3. Scope and limits of the routine path

- The routine workflow reuses compatible public runtimes; it does not rebuild or
  sign native desktop apps or refresh moving upstream dependencies.
- Native installer changes, runtime closure changes, or provider/dependency
  upgrades go through their [platform release owners](validation/release-qualification.md#online-installers-and-release-channels).
- Published tags and release assets are immutable and never replaced.
- Target turnaround is five minutes or less from preparation through
  published-package smoke; report preparation/CI/queue, publication/smoke, and
  all-platform delivery times separately when overruns happen.

## 4. Access and troubleshooting

- **Repository settings:** Actions must be allowed to create pull requests. If
  PR creation fails, check the run summary for an existing PR on that branch
  before opening one manually using `maintainer-pr-body.md` from the
  `request-result` artifact. Do not re-run the build or pick a new version.
- **Recovering a stopped delivery:** Always inspect the original run and public
  release before retrying. If the version tag was already published, do **not**
  start another release request. Fix the root cause (merging any tooling fix to
  `main`), then resume delivery with the original publisher run ID:

  ```sh
  gh workflow run release-delivery.yml \
    --repo microsoft/amplifier-unified --ref main \
    -f publication_run_id=ORIGINAL_PUBLISHER_RUN_ID
  ```

  Recovery reuses the original frozen plan, runtimes, and immutable assets.
  Never force-push `release-channels`, delete receipts, or overwrite assets.
  For full recovery and qualification details, see the
  [Fast Release Guide](validation/release-qualification.md).
