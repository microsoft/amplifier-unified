# Cut a release

Releases run on GitHub-hosted runners. A maintainer needs repository access and
authored release notes; no access to a contributor's computer, SSH session, local
build environment or signing keys is needed for an application release that
reuses compatible public runtimes.

## Request, merge, watch

1. Merge the intended changes and their exact component selections into `main`.
   Check that another release request or delivery is not already in progress.
   Open **Actions → Request release → Run workflow**, choose `main`, and enter:

   | Input | What to enter |
   | --- | --- |
   | Version | `patch` normally; `minor` or an explicit `X.Y.Z` when appropriate |
   | Notes | One user-facing summary, or a title on the first line followed by one change per line |
   | Notice assessment | `none`, or `structured-entry` for an authored high-impact notice |
   | Notices | Leave empty for `none`; otherwise supply the notice array described in the [release guide](validation/release-qualification.md) |

2. Follow the draft PR link in the run summary. GitHub prepares the version,
   notes and selected web assets and starts **Fast release checks**. Inspect the
   changes and check results, mark the PR ready, and merge through the normal
   repository rules. No local preparation or second build is needed.
3. Watch **Publish application release**, its automatic **Release smoke and
   nightly verification** (`post-release.yml`), and **Deliver application release**. Delivery finishes only
   when its final completion receipt is successful. A published tag alone is
   not a completed release.

For an agent or command-line maintainer, save the notes as a UTF-8 text file with
actual newlines, then run the same request:

```sh
gh workflow run release-request.yml \
  --repo microsoft/amplifier-unified --ref main \
  -f version=patch \
  -F notes=@release-notes.txt \
  -f notice_assessment=none
```

Use the Actions run link returned/listed by GitHub to find the exact prepared PR
and Fast run. An agent follows the same source inspection, required checks and
normal merge rules as a person. Do not add `--admin` to a general release recipe:
an individual's existing exception is not authority for other maintainers.

## What GitHub does

The request freezes the selected `main` commit, chooses an unused version,
validates the authored notes, builds the selected client once, and checks locked
dependencies. Its write job accepts only the resulting release metadata and
generated assets. It creates one recoverable request branch and draft PR. It
explicitly starts the ordinary Fast workflow because a PR created with
`GITHUB_TOKEN` does not automatically trigger pull-request workflows.

After the normal merge, the existing publisher creates immutable application
assets. The automatic installed-package smoke verifies those public bytes.
Delivery freezes one plan, reuses each compatible public runtime and composes
the same application/source for all six declared targets: Apple silicon and Intel
Mac, Linux ARM64 and x64, and Windows ARM64 and x64. Native runner jobs check the
exact public packages in parallel. A failed target leaves the delivery open.

Only after every target and the original package smoke pass does the delivery
owner move Experimental, Preview and Recommended together in one catalog update.
Merging the release request is the maintainer's recommendation, conditional on
these checks. Public readback and the complete-payload advertisements used by
older installations are part of the final result. Published tags and assets are
never replaced.

This routine path does not rebuild native applications, sign changed native code,
or silently retain an incompatible runtime. A changed runtime closure or a recipe
with a native installer binding needs its qualified producer inputs through the
existing [platform release owners](validation/release-qualification.md#online-installers-and-release-channels).
Reusing a runtime retains its qualified dependency/provider snapshot; it does not
refresh moving upstream branches. A requested provider or dependency upgrade
needs its own qualified runtime selection before it can be included.
Cross-repository signing and environment approvals remain with those repositories;
a Unified token does not grant access to their secrets. Installed-machine
adoption, real model/installer journeys and the broad nightly remain separate
operations, not routine per-release campaigns.

## Access and repository settings

Current maintainers can trigger the workflows. The workflows use GitHub's
short-lived repository token with job-specific permissions; maintainers do not
need personal release credentials. Preparation is read-only, publication jobs
receive the required write permission, and native smoke receives no publication
token in its process environment.

The repository must allow Actions to create pull requests. If that setting is
disabled, the request retains its exact prepared branch and reports the refusal;
a maintainer can open that branch's PR in GitHub. An administrator can enable
the normal Actions setting. The workflow never changes repository permissions,
required checks, review rules or merge settings. Existing approvals still apply,
and normal maintainer merge is the deliberate final source approval.

If PR creation fails, inspect the run summary and check for an existing PR from
its exact branch first. If none exists, use the summary's prepared-branch link
and `maintainer-pr-body.md` in the request-result artifact to open it. Ordinary
PR checks then start automatically. Keep the failed original; do not repeat the
build or request a new version. A CLI/API error is not by itself proof that the
repository setting is disabled; the retained failure includes the HTTP status
when GitHub supplies one.

## Find the result or recover a stopped run

The **Request release** summary links the prepared-source and request-result
artifacts, including the exact source, PR and original Fast check. **Deliver
application release** retains its frozen plan, each platform's composition/archive
and smoke receipts, and the final `delivery-completion.json`. Keep the original
run/attempt when reporting a failure or success.

Before repeating anything, inspect the original run and public result. If the
version was published, do not create another release request for it. Fix the
concrete cause, then use **Deliver application release → Run workflow** with
the original application publisher's run ID:

```sh
gh workflow run release-delivery.yml \
  --repo microsoft/amplifier-unified --ref main \
  -f publication_run_id=ORIGINAL_PUBLISHER_RUN_ID
```

Recovery keeps the original plan, selected runtimes, sequence and immutable
assets. It must refuse changed bytes, a different source, missing qualification
or a raced channel parent. Do not force the catalog, delete a receipt, replace
an asset, or retry an uncertain request without checking its effect. A request
whose `main` changed before publication stops with its prepared evidence; start
a new request from the intended accepted source after reconciling the old one.

For an automation defect, merge its checked tooling correction into `main`, then
dispatch recovery with the same original publisher ID. The new run records its
tooling revision separately and still checks out the immutable application source.
Retrying failed jobs of an existing run keeps that run's original tooling; use it
only when the cause does not require a source correction.

Report preparation/CI/queue, application publication/smoke, and all-platform
delivery times separately. The [five-minute routine target](validation/release-qualification.md)
covers preparation through package smoke; record overruns rather than omitting
waits. Native signing, when needed, has its own clock.
