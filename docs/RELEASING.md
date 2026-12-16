# Cut a release

Amplifier uses a **two-track release model** so routine application updates
ship in minutes without rebuilding or re-signing desktop installers:

- **Track 1 — Runtime & web releases (routine, frequent):** Published from
  `microsoft/amplifier-unified` to `release-channels/channels.json`. Existing
  installations auto-update and fresh thin-shell installs automatically pull the
  newest runtime. **No installer rebuilds or website link edits needed.**
- **Track 2 — Thin native shell releases (rare, only when a native app or
  bootstrap changes):** Built independently per OS, verified end-to-end, soaked
  on `experimental`, promoted in `release-channels/shells.json` (and Mac Sparkle
  feeds), then synced to `docs/downloads.json` and
  [microsoft.github.io/amplifier](https://microsoft.github.io/amplifier/).

All releases run on GitHub-hosted runners. Published tags and release assets are
immutable and never overwritten.

---

## Track 1: Routine runtime & web release (`channels.json`)

No local build machine, SSH session, or signing keys are needed for routine
application releases that reuse compatible public runtimes.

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

3. Open the draft PR linked in the run summary. Review the version, notes,
   bundled web assets, and **Fast release checks**, then mark ready and merge
   through normal repository rules.
4. Watch the three automatic workflows complete:
   - **Publish application release** (`release.yml`) — tags and uploads immutable assets.
   - **Release smoke and nightly verification** (`post-release.yml`) — verifies installed packages.
   - **Deliver application release** (`release-delivery.yml`) — composes and smoke-tests all six platforms, then promotes **Experimental**, **Preview**, and **Recommended** on `release-channels/channels.json`.

   A release is complete only when **Deliver application release** succeeds and
   writes its `delivery-completion.json` receipt.

---

## Track 2: Thin native shell release (`shells.json` + downloads page)

Run this track only when the macOS app, Windows/Ubuntu native wrapper, or
bootstrapper changes. Legacy bundled-runtime fat-installer build paths remain
retained during the initial soak cycle and require explicit opt-in.

### 1. Build, sign, and upload immutable shell artifacts

- **Mac (universal `.dmg` + `.zip` + signed Sparkle feeds):**
  1. Bump `CFBundleShortVersionString` and strictly increment `CFBundleVersion`
     in `microsoft/amplifier-client-macos/Info.plist`, update `RELEASE_NOTES.md`,
     merge to `main`, and push the matching `vX.Y.Z` tag.
  2. Run `thin-release.yml` on `microsoft/amplifier-client-macos` with the exact
     40-char `unified_ref` commit SHA and `download_prefix`
     (`https://github.com/microsoft/amplifier-client-macos/releases/download/vX.Y.Z/`).
  3. Create the `vX.Y.Z` GitHub release on `microsoft/amplifier-client-macos`
     uploading `Amplifier-macOS-thin.dmg`, `Amplifier-macOS-thin.zip`,
     `appcast.xml`, `appcast-full-darwin-aarch64.xml`,
     `appcast-full-darwin-x86_64.xml`, `SHA256SUMS`, and `shell-build-receipt.json`.
- **Windows (x64, ARM64) & Ubuntu (x64, ARM64):**
  1. Run `build-thin-shells.yml` on `microsoft/amplifier-unified` with the new
     `shell_version` and pinned client artifact JSON inputs.
  2. Upload the four installers and `SHA256SUMS` to a new immutable tag on
     `microsoft/amplifier` (never replace assets on an existing tag).

### 2. Verify end-to-end and soak on `experimental`

1. Run **Verify thin native shells** (`verify-thin-shells.yml`) against the new
   tag to exercise fresh installs, live `channels.json` bootstrap, and prior-version
   in-place upgrades on `ubuntu-24.04`, `ubuntu-24.04-arm`, `windows-2025`, and
   `windows-11-arm` (under a real non-admin standard Windows account).
2. Publish each updated target to `experimental` first:
   - `publish-shells.yml` (`channels=experimental`, preserving `preview=true` on
     `darwin-x86_64`).
   - `sync-mac-channel-feeds.yml` (`tag=vX.Y.Z`, `channels=experimental`; the
     15-minute scheduled sync also targets `experimental` only and blocks fat
     feeds from replacing thin feeds).

### 3. Promote to `preview` and `recommended`, then sync the downloads page

1. Atomically promote all six targets from `experimental` to `preview,recommended`
   (preserving globally monotonic per-target sequence numbers and `preview` flags):

   ```sh
   gh workflow run publish-shells.yml \
     --repo microsoft/amplifier-unified --ref main \
     -f targets=all \
     -f channels=preview,recommended \
     -f promote_from=experimental \
     -f dry_run=false
   ```

2. Promote Mac Sparkle feeds to `preview,recommended`:

   ```sh
   gh workflow run sync-mac-channel-feeds.yml \
     --repo microsoft/amplifier-unified --ref main \
     -f tag=vX.Y.Z \
     -f channels=preview,recommended \
     -f dry_run=false
   ```

3. Refresh `docs/downloads.json` and `docs/INSTALL.md` directly from
   `release-channels/shells.json`, verify every URL returns HTTP 200, and merge:

   ```sh
   gh api "repos/microsoft/amplifier-unified/contents/shells.json?ref=release-channels" \
     --jq '.content' | base64 -d > /tmp/shells.json
   python scripts/sync_downloads.py --from-shells /tmp/shells.json --check-urls
   pytest tests/test_installation_guidance.py
   ```

4. Rebuild [microsoft.github.io/amplifier](https://microsoft.github.io/amplifier/)
   immediately (otherwise its scheduled rebuild runs every 6 hours) and verify
   the live page once the deploy job finishes:

   ```sh
   gh workflow run consumer-site.yml --repo microsoft/amplifier --ref main
   ```

> **Why this prevents drift:** `release-channels/shells.json` feeds
> `docs/downloads.json`, `test_installation_guidance.py` enforces sync with
> `docs/INSTALL.md` and `docs/DEPLOYMENT.md`, and `microsoft/amplifier` builds
> the public downloads page straight from `docs/downloads.json`. Platform repos
> link to `https://microsoft.github.io/amplifier/` instead of duplicating URLs.

---

## Rollback playbook

Rollback has two independent levers because installed shells enforce monotonic
Sparkle builds and shell sequence numbers (restoring an older entry will not
downgrade already-updated machines):

1. **Stop new downloads immediately:**
   - Revert the `docs/downloads.json` / `docs/INSTALL.md` PR on
     `microsoft/amplifier-unified` `main` (pointing back to the prior immutable
     release URLs).
   - Run `gh workflow run consumer-site.yml --repo microsoft/amplifier --ref main`
     and confirm the live site reverted.
2. **Stop in-app update offers & recover already-updated users:**
   - **Windows / Ubuntu (`shells.json`):** Remove the affected target from the
     `recommended` map in `release-channels/shells.json` (clients treat an absent
     target as "no shell update available"), then publish a corrected forward
     shell release at a higher sequence once fixed.
   - **Mac (Sparkle feeds):** Restore the previous `macos/{channel}/appcast-full-*.xml`
     bytes on `release-channels` to stop new offers; for users who already
     installed the bad build, publish a corrected Mac release with a strictly
     higher `CFBundleVersion` (`sparkle:version`) and promote it forward.
   - **Runtime (`channels.json`):** Never force-push `release-channels` or
     overwrite published assets. Ship a forward patch release via Track 1.

---

## Access and troubleshooting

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
  For full recovery and qualification details, see the
  [Fast Release Guide](validation/release-qualification.md).
