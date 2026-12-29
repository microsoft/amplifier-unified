# Cut a release

Amplifier uses a **two-track release model** so routine application updates
ship in minutes without rebuilding or re-signing desktop installers:

- **Track 1 — Application & web releases (routine, frequent):** Published from
  `microsoft/amplifier-unified` to `release-channels/channels.json`, reusing
  the currently promoted compatible native runtimes (`delivery_mode=auto-retain-runtime`).
  Existing installations auto-update and fresh thin-shell installs pull the newest
  release automatically. **No installer or runtime rebuilds needed.**
- **Track 1.5 — Packaged runtime refresh (when upstream providers, foundation,
  or default bundles change):** Cuts a release with `delivery_mode=defer-for-runtime-refresh`
  so automatic channel delivery defers cleanly without freezing an old runtime,
  rebuilds all 6 native runtimes (`consumer-host-candidates.yml` + Mac signing),
  and promotes them together via `scripts/refresh_runtimes.py`.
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
2. **Cut the release PR in one command** (save notes to a UTF-8 file with real
   newlines — first line is the title, remaining lines are bullet changes):

   ```sh
   python scripts/release_request.py cut \
     --version patch \
     --notes-file release-notes.txt
   ```

   This dispatches `release-request.yml` on `main`, waits for preparation and
   branch publication (~2 min), and automatically opens the draft PR with your
   `gh` auth (Microsoft org policy blocks `github-actions[bot]` from creating
   PRs directly, so `release-request.yml` finishes green with
   `branch-prepared-awaiting-open-pr` and `cut` invokes `open-pr` for you).

   | Input / flag | What to enter |
   | --- | --- |
   | `--version` / **Version** | `patch` normally, or `minor` / explicit `X.Y.Z` when needed |
   | `--notes-file` / **Notes** | One user-facing summary, or a title line followed by one change per line |
   | `--notice-assessment` | `none` (default), or `structured-entry` for a high-impact user notice |
   | `--notices` | Empty for `none`; otherwise the notice JSON described in the [release guide](validation/release-qualification.md) |
   | `--delivery-mode` | `auto-retain-runtime` (default Track 1) or `defer-for-runtime-refresh` (Track 1.5; required whenever upstream providers, foundation, bundles, or worker declarations must be rebuilt before promotion) |

   Review the **Advisory: Packaged runtime vs. upstream `main`** table in the
   `release-request.yml` step summary — it highlights any upstream repo ahead of
   the currently promoted runtime and any authored commit pin in `pyproject.toml`
   that lags upstream `main`.

   If you triggered **Actions → Request release → Run workflow** manually in the
   web UI instead of `cut`, open the draft PR afterward from its retained
   artifact (do not repeat preparation):

   ```sh
   python scripts/release_request.py open-pr --run-id RELEASE_REQUEST_RUN_ID
   ```

3. Review the draft PR's version, notes, bundled web assets, and **Fast release
   checks**, then mark ready, get approval, and merge (or enable auto-merge via
   `gh pr merge --auto --squash` once approved so GitHub merges automatically
   when `Fast release checks` finishes).
4. Watch the three automatic workflows complete (and verify `channels.json`) in
   one durable command instead of manual polling loops:

   ```sh
   python scripts/watch_release.py release X.Y.Z
   ```

   This tracks all three post-merge workflows (emitting JSON only on state
   transitions) and confirms `release-channels/channels.json` reflects `vX.Y.Z`
   on `experimental` (pass `--channel preview` or `--channel recommended` when
   watching a multi-channel promotion):
   - **Publish application release** (`release.yml`) — tags and uploads immutable assets.
   - **Release smoke and nightly verification** (`post-release.yml`) — verifies installed packages.
   - **Deliver application release** (`release-delivery.yml`) — composes and smoke-tests all six platforms (retaining compatible runtimes from `experimental`, falling back to `recommended` if `experimental` is empty), then promotes **Experimental** on `release-channels/channels.json` by default.
   - **Promote release channels** (`promote-release-channels.yml`) — advances an already-delivered release (`-f version=X.Y.Z -f channels=preview`, `-f channels=recommended`, or `-f channels=preview,recommended`) across all six platforms using a fresh `channels.json` compare-and-swap (leaving newer **Experimental** releases untouched), reusing its immutable recipes and verified smoke receipts, and automatically running `scripts/release.py advertise-composed` whenever **Recommended** is promoted. (You can also pass `-f channels=experimental,preview,recommended` on `release-delivery.yml` `workflow_dispatch` for an explicit single-pass multi-channel delivery, or use `scripts/promote_release_channel.py` for manual single-target catalog preparation.)

   (`watch_release.py` also supports `pr <PR_NUMBER>` and `run <RUN_ID>`. To inspect
   current channel versions across Unified, native shells in `shells.json`, and
   `components/web-client.source.json` drift or commit containment, run
   `python scripts/release_composition_status.py` — pass `--query-client-web-head`
   for live drift against `amplifier-client-web` `main`, and
   `--check-repo <owner/repo> --check-commit <merge-sha>` to check channel
   containment across composed repositories; GitHub ancestry checks expect the
   actual merge commit on the target branch rather than an unmerged pre-squash
   PR commit SHA.)

   A release is complete only when **Deliver application release** succeeds and
   writes its `delivery-completion.json` receipt.

---

## Track 1.5: Packaged runtime refresh (fresh upstream providers / foundation / bundles)

Use Track 1.5 whenever a release needs newly merged upstream changes (providers,
`amplifier-foundation`, `amplifier-bundle-work`, `amplifier-bundle-skills`,
`context-managed`, or changed worker/Reach/Sandbox declarations) baked into the
6 packaged native runtimes. Both `release-request.yml` (fast pre-PR check on
`pyproject.toml` `[project]` requires-python/dependencies/extras,
`amplifier_web/runtime_deps/pyproject.toml`, `components/reach.source.json`, and
`components/sandbox-engines.source.json`) and `release-delivery.yml` (exact
canonical `application.json["contract"]` comparison before freezing a delivery
plan) automatically reject `auto-retain-runtime` when the contract diverges from
the promoted runtime, preventing burned versions. If a published release is
refused before freezing a plan, no version is burned — recover directly by
running `python scripts/refresh_runtimes.py --publication-run <PUBLISHER_RUN_ID> --deliver`.
Select `delivery_mode=defer-for-runtime-refresh` up front whenever a runtime
refresh is needed.

1. **Align pinned host/runtime dependencies first (if needed):** If the drift
   report flags an authored 40-char Git pin (such as `amplifier-module-tool-skills`)
   lagging upstream `main`, bump it in **both** `pyproject.toml` and
   `amplifier_web/runtime_deps/pyproject.toml` plus `uv.lock`, and merge that PR
   before cutting the release.
2. **Cut the release with deferral enabled:** Run `cut` with
   `--delivery-mode defer-for-runtime-refresh` (or run `release-request.yml`
   with `-f delivery_mode=defer-for-runtime-refresh`):

   ```sh
   python scripts/release_request.py cut \
     --version patch \
     --notes-file release-notes.txt \
     --delivery-mode defer-for-runtime-refresh
   ```

   This stamps `runtime_refresh = { "<version>" = "required" }` in
   `[tool.amplifier.release]` in `pyproject.toml` so that after merge:
   - `release.yml` publishes the tag and immutable application assets normally.
   - Automatic `workflow_run` `release-delivery.yml` exits green with
     `status=deferred-for-runtime-refresh` without freezing a stale-runtime plan
     or writing to `release-channels`.
   - Note: because channels enforce monotonic versions, do not promote a newer
     ordinary release before delivering the deferred one (otherwise the deferred
     version cannot be promoted and a newer deferred release is needed).
3. **Build all 6 fresh runtimes, sign macOS, and deliver in one command**
   (requires existing `gh` auth with workflow-dispatch access on
   `microsoft/amplifier-unified` and `microsoft/amplifier-client-macos`; no new
   repository secrets are needed):

   ```sh
   # Optional non-mutating preflight (validates publisher, artifacts, and pins)
   python scripts/refresh_runtimes.py --publication-run PUBLISHER_RUN_ID --dry-run

   # Build all 6 targets (skipping duplicate unsigned macOS first-chat), sign
   # both Darwin targets from consumer-runtime-metadata-<target>, verify
   # cross-target source coherence, and deliver via release-delivery.yml
   python scripts/refresh_runtimes.py --publication-run PUBLISHER_RUN_ID --deliver
   ```

   - **Resuming after a transient target flake:** Re-run the exact command with
     `--state-file <path>` (printed on startup). It re-verifies every recorded
     run via GitHub API and retries only failed or missing targets.
   - **Unsigned Darwin optimization:** `--skip-darwin-first-chat` defaults to
     `true` because `signed-host-candidate.yml` immediately qualifies the
     **signed** macOS payload under `sandbox-exec`. Pass
     `--no-skip-darwin-first-chat` to also run the unsigned macOS first-chat
     check.
   - **Windows installed acceptance toggle:** `--windows-installed-acceptance`
     defaults to `true` (safe default). Per
     [Fast Release Guide](validation/release-qualification.md), setting this to
     `false` is not an installed Windows Setup pass — keep the default `true`
     whenever Windows Setup, services, or ACLs change. For routine upstream
     provider/bundle refreshes that do not touch Windows packaging, passing
     `--no-windows-installed-acceptance` trims `windows-x86_64` from ~53m to
     ~36m while keeping the sealed Work worker check, Defender scan, and graph
     probe intact.
   - **Manual fallback:** Dispatch `consumer-host-candidates.yml` once per target
     (passing `-f macos_engine_deployment_target=26.0` on `darwin-*`), sign each
     Darwin runtime via `microsoft/amplifier-client-macos`'s
     `signed-host-candidate.yml` using `producerSource` + `runtime.sha256` from
     the tiny `consumer-runtime-metadata-<target>` artifact, then dispatch
     `release-delivery.yml` with `-f publication_run_id=<ID>` and
     `-f native_candidates='<6-target JSON>'`. (Versions marked in
     `runtime_refresh` refuse fresh delivery plans unless all 6 targets are
     supplied.)

---

## Track 2: Thin native shell release (`shells.json` + downloads page)

Run this track only when the macOS app, Windows/Ubuntu native wrapper, or
bootstrapper changes. Legacy bundled-runtime fat-installer build workflows
(`consumer-host-candidates.yml` `windows_native_inputs`,
`consumer-windows-setup.yml`, and `amplifier-client-macos` `full_host_tag`) have
been retired; all public consumer installers are thin shells built via
`build-thin-shells.yml` and `thin-release.yml`.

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
   - **Mac (automatic):** The 15-minute `sync-mac-channel-feeds.yml` cron
     automatically syncs **both** the signed Mac Sparkle feeds **and**
     `release-channels/shells.json` (`darwin-aarch64` + `darwin-x86_64` with
     `preview: true`) on `experimental` from the release's
     `shell-build-receipt.json` (blocking legacy fat feeds from replacing thin
     feeds). You can also trigger it immediately without waiting 15 minutes:
     `gh workflow run sync-mac-channel-feeds.yml --repo microsoft/amplifier-unified --ref main -f tag=vX.Y.Z -f channels=experimental`.
   - **Windows / Ubuntu:** Run `publish-shells.yml` with `channels=experimental`
     **and `-f dry_run=false`** (`publish-shells.yml` defaults `dry_run=true`).

### 3. Promote to `preview` and `recommended`, then sync the downloads page

1. **Mac:** Promote both Mac Sparkle feeds **and** `shells.json` (`darwin-aarch64` + `darwin-x86_64`) in one atomic command:

   ```sh
   gh workflow run sync-mac-channel-feeds.yml \
     --repo microsoft/amplifier-unified --ref main \
     -f tag=vX.Y.Z \
     -f channels=experimental,preview,recommended \
     -f dry_run=false
   ```

2. **Windows / Ubuntu (or all targets):** Atomically promote verified entries
   from `experimental` to `preview,recommended` (preserving globally monotonic
   per-target sequence numbers and `preview` flags — remember `-f dry_run=false`):

   ```sh
   gh workflow run publish-shells.yml \
     --repo microsoft/amplifier-unified --ref main \
     -f targets=all \
     -f channels=preview,recommended \
     -f promote_from=experimental \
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
  before running `python scripts/release_request.py open-pr --run-id <RUN_ID>`
  (or opening one manually using `maintainer-pr-body.md` from the
  `request-result` artifact). Do not re-run the build or pick a new version.
- **Recovering a stopped delivery:** Always inspect the original run and public
  release before retrying. If the version tag was already published, do **not**
  start another release request. Fix the root cause (merging any tooling fix to
  `main`), then resume delivery with the original publisher run ID (and the same
  `native_candidates` JSON if a Track 1.5 refresh plan was frozen):

  ```sh
  gh workflow run release-delivery.yml \
    --repo microsoft/amplifier-unified --ref main \
    -f publication_run_id=ORIGINAL_PUBLISHER_RUN_ID
  ```

  Recovery reuses the original frozen plan, runtimes, and immutable assets.
  For full recovery and qualification details, see the
  [Fast Release Guide](validation/release-qualification.md).
