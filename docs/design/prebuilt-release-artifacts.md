# Prebuilt releases without generated files in Git

Status: implementation proposal, November 9, 2026. Source review uses
`c184826828c27c058edbf4a1d03f0ec4cc03961c` (0.68.5). This proposal changes no
installed application, release requirement or source-selection policy.

## Intended result

Keep authored frontend inputs in Git and ship the complete built UI in both
published Python distributions. Normal installation, updating and rebuilding a
published source distribution into a wheel need no Node or frontend download.
Building the UI from a raw Git checkout requires Node and locked frontend
dependencies. Backend-only iteration can reuse an existing built UI.

This removes generated review/context churn without splitting the currently
bundled client/server contract. Authored client `public/` files in `amplifier-client-web`, upstream inputs
and licenses remain source; published artifacts remain immutable release output.
The [family vision](../architecture/VISION.md), [update contract](../UPDATES.md)
and [focused release policy](../validation/release-qualification.md) retain their
authority.

## Why deletion must follow the updater change

The initial installer downloads a published wheel, but `app_updates.stage` and
the older-bootstrap replacement path still install `git+SOURCE@revision`.
Removing `amplifier_web/static` would leave that active update path without the
UI. Optional-feature installation uses the same installer and exact app revision.

The dependency is wider than an install URL: `app_component_graph` currently
accepts Git provenance for direct dependencies, `app_features` requires that
source identity, and `update_readiness.running_identity` obtains the revision
only from installed Git metadata. Generation promotion, replacement qualification
and restart acknowledgement rely on those identities. Treating a wheel as an
unidentified package would lose existing recovery guarantees.

## One source identity, explicit artifact delivery

Keep repository, full source commit and package version as the application source
identity. Record delivery URL and SHA-256 separately in the existing component
graph/qualification receipt. An archive is not a Git checkout, and its hash is
not a source revision. Preserve existing Git receipts for already installed and
staged generations; do not rewrite historical evidence.

The release build should embed a small source-identity record in the package.
The release owner derives it from the selected clean candidate, checks it against
the existing candidate receipt, and includes identical bytes in wheel and sdist.
A wheel rebuilt from the published sdist keeps that record without Git or Node.
Raw source builds cannot claim to be a verified published artifact merely by
writing the same record. Runtime identity must also match the serving package and
its observed installation provenance; desired update state is not proof.

The current first installer verifies a downloaded wheel and installs it from a
local path, so its `direct_url.json` need not contain the remote release URL.
Qualification must cover this supported first-install path as well as uv's remote
archive provenance. A wheel rebuilt from a published sdist retains the source
identity but has its own delivery bytes; define its update/feature eligibility
explicitly rather than equating its hash with the published wheel. Neither case
justifies accepting arbitrary local sources or a source stamp alone as proof.

Use the existing installer and resolver. Preserve explicit verification of the
downloaded wheel before installation; a hash in a URL is not sufficient evidence
that the selected installer checks it. Do not introduce another download cache,
application registry or activation owner.
Resolve the selected release tag to its exact source commit and bind the official
asset name, version, URL and digest before staging. Keep the artifact identity
with the qualified generation so activation and recovery do not select a newer
asset or silently fall back to source installation.

Extend the existing graph/identity validation only for this supported archive
case. Keep custom, editable and explicitly selected sources under their existing
owners. Feature installation must preserve the same app and every existing
component; it must not turn a custom source into the packaged default. Existing
Git candidates may finish under their recorded contract. Keep cancellation,
uncertain replacement, idle admission, generation promotion and restart
acknowledgement with their current owners.
For a same-app feature addition, resolve the artifact for the serving app's exact
release identity, not the latest available release, and preserve its baseline
components and transitive extras through the existing qualification checks.

## Reviewable delivery sequence

### Observed installer limitation

An isolated Linux ARM64 check of uv 0.13.6 rejected the initial assumption above:
ordinary `uv tool install` accepted a deliberately incorrect SHA-256 URL fragment
with a fresh tool directory and cache. Its installed `direct_url.json` retained
the URL but an empty `archive_info`. `uv pip install` rejected the incorrect
fragment, but also omitted the installed archive hash, including for the official
0.68.5 wheel. That real-package check used no dependencies or application startup;
it establishes metadata behavior, not a qualified application update.

The [tagged tool implementation](https://github.com/astral-sh/uv/blob/0.13.6/crates/uv-tool-commands/src/install.rs#L1026)
uses the default hash strategy on its ordinary path. Experimental tool locks and
the separate pip hash-verification path do not establish the needed maintained
tool-install behavior.

Keep the current verified local-wheel installation until A/B has a qualified
delivery/provenance design. Do not fabricate installed hash metadata, infer it
from the source stamp, or add a parallel installation registry. The source record
can ship independently; graph schema, archive feature eligibility and readiness
must follow the supported delivery path. Preserve exact existing Git receipts.

### Reuse the existing installation records

The proposed path is explicit download verification, installation of that local
wheel through uv, and observation of the resulting installation. The existing
update owner already has records for each transition:

| Transition | Existing owner | Artifact information to retain |
| --- | --- | --- |
| Prepare a candidate | Generation `validated.json` | Selected official URL/checksum and source, actual local install origin, observed app and dependency graph |
| Replace or promote | `pendingReplacement.qualification` | The same qualified artifact and target installation; failure or interruption remains unknown |
| Await the successor | `pendingRestart.qualification` | Exact candidate identity; a successful installer call is not restart acknowledgement |
| Confirm the serving app | `applicationResult` | The confirmed qualification bound to the actual installation; later component attempts do not replace it |

Keep the canonical app graph independent of a generation's temporary pathname.
Its optional delivery fields describe the official URL and independently checked
SHA-256. Check uv's observed local origin against the qualification context, but
do not copy that changing path into the canonical row: adding a feature creates
a new generation and must still compare as the same app. Metadata continues to
describe what uv actually installed; no writer patches `direct_url.json`.

Public version/revision remain source facts, with the same accessor used by the
host, owner-browser entry and installation-health checks. A source stamp alone
does not qualify an artifact-backed feature install or establish delivery
qualification. Keep that eligibility private to the update manager and bind it
to the actual serving prefix and observed package metadata. A manual replacement
must not inherit stale artifact eligibility. Preserve an earlier truthful restart
acknowledgement and legacy Git source/listener semantics; do not turn this into a
new universal package-tamper or approval gate.

The initial installer can retain its current verified local-wheel path. It has
no update-generation receipt, and its existing optional-feature limitation must
remain explicit until an ordinary owned update qualifies that installation.
This bounded step does not claim first-install feature parity or require a new
bootstrap enrollment registry.

Installed-payload comparison is useful qualification evidence. A local Linux
ARM64 check of the published 0.68.5 wheel preserved all 930 shipped non-RECORD
files; generated metadata and launchers stayed with their existing checks.
That release predates the source stamp, and this check installed no dependencies
or running application. It does not qualify the updater. Do not put full payload
hashing into routine status or browser-entry reads, or expand the existing Git
contract into continuous integrity monitoring.

Discard incomplete downloads on cancellation or failure. A completed artifact
belongs to its candidate and any current, previous or explicit recovery consumer.
The existing retention sweep covers ecosystem releases, not application
generations; do not claim automatic app-generation cleanup or delete a live
generation on that assumption. Define and test those holds before extending
retention. No extra cache or permanent per-file inventory is needed.

### Batches

| Batch | Change | Evidence before the next batch |
| --- | --- | --- |
| A: artifact identity | Embed and verify release source identity; represent supported archive delivery in the existing app graph/readiness owners | Real wheel and sdist build, Node-free sdist-to-wheel rebuild, installed provenance and exact revision checks; malformed/mismatched identities rejected; existing Git receipts remain readable |
| B: published-package updater | Stage verified release wheels through uv; carry their identity through feature additions, older-bootstrap replacement, generation promotion and recovery | Owned DTU update journey with no Node; same-app feature preservation; interrupted staging/replacement, restart acknowledgement and rollback-source checks; no replay or adoption of a different app |
| C: source-only Git tree | Explicitly package staged ignored static output; remove tracked generated assets; update canonical build, proof reuse, artifact application and active CI consumers | Fresh Git build, clear missing-UI packaging failure, complete wheel/sdist byte parity, Node-free rebuild, installed browser entry and affected login/PWA/vendor checks; measure routine release cost |

Each batch can be reviewed independently. A and B retain generated static in Git.
They may proceed while C remains held for an old-client transition decision and
qualification. Reliable ordinary in-app updating remains the consumer goal.
Unrelated releases continue normally. Release publication and live adoption remain
separate operations owned by the release/deployment operator.

### Older updaters can skip the bridge release

Shipping B alone does not make C safe: an older running updater selects the latest
release and could jump directly to a source-only revision using its old Git path.
Before C, decide and qualify a supported user-visible transition. Adopting the
bridge through the current updater or requiring a one-time terminal/package
installer upgrade are options for that later decision, not approved defaults.
In particular, this proposal does not authorize replacing ordinary in-app updating
with a required installer step. Any selected transition must explain and qualify
what older clients encounter; a missing UI must not become an apparently successful
installation.

C remains held until the supported transition is decided and qualified, including
any requirement for uninterrupted updating from older supported releases.
A new minimum-updater field cannot change already shipped code that ignores it.
Spark-1 adoption of the bridge is a separately authorized deployment, not a
development test or sufficient evidence about all other installations.

### Platform delivery transition (November 30, 2026)

Independent platform delivery uses a complete compatibility release to preserve
the older updater's actual selection behavior. The initial reader-capable release
still includes every declared platform and remains GitHub's latest release. Its
immutable `platform-bridge.json` binds the source, version and targets. A later
release can enable independent delivery only after the publisher verifies that
complete bridge. Keeping new independent releases `latest=false` prevents an old
updater from skipping directly to a version whose platform has not finished.

Each later application version publishes its original wheel and source archive
once. Windows, Linux and Mac then publish their qualified platform assets as they
become ready, without replacing shared checksums or another platform's files.
An immutable readiness record published last binds each platform to that exact
application and its original production evidence. The publisher then appends a
unique availability advertisement to the complete bridge. Updated readers use
that bounded catalogue to select ready deliveries for their own installation;
they do not scan the project's historical releases or assume their list order.
Interrupted publication remains unavailable until its matching assets, readiness
record and discovery advertisement are complete. The bridge's original assets
and checksums are preserved. The publisher removes a superseded advertisement
only after every saved listing that can still name it has expired, so the
catalogue stays within its bound.

This transition is implemented by the existing release and update owners, with no
additional channel service or installation registry. The
[runtime delivery guide](../architecture/consumer-runtime.md#publish-platforms-independently)
defines the source policy, original-producer handoff and late-platform workflow.
Publication still requires the affected platform's checks and preserves all
existing update, history and recovery ownership. This platform transition does
not itself settle the earlier source-only Git packaging proposal.

## Build and qualification ownership

The canonical frontend build continues to produce `amplifier_web/static`.
Hatch packaging must explicitly include that ignored output in wheel and sdist;
editable development setup must remain possible before the first frontend build.
Published archives include all generated assets, licenses and browser entrypoints.

Prefer building once on the existing read-only release runner, then using exact
PR evidence to avoid repeating unchanged frontend tests. Proof lookup must bind
the newly staged asset bytes as well as source/toolchain inputs. Reusing test
evidence never supplies missing UI bytes. Measure dependency preparation and build
time within the existing release budget before adding artifact-transfer machinery.

`frontend_build_artifact.apply` needs an explicit empty-destination path before
generated output is ignored. Preserve recovery and local-work checks when a
destination exists. Replace active committed-static parity checks with staged
build/package checks; keep historical frozen-revision comparisons intact.
Review platform/bootstrap jobs that currently depend on checked-in login/PWA
assets, including their path filters and actual setup order.

Concrete consumers include `scripts/cold_restore_checks.py`, which currently
derives its nonempty asset inventory from `git ls-files`; it needs a separately
bound generated-output inventory. Fast and general browser checks currently run
asset-consuming tests before the build, while the full Python and two Windows
installed-package jobs rely on static output arriving with the checkout. Stage
output before those consumers, preserve early failure/deadline evidence, and
keep unrelated source-only checks narrow. Tests of shipped bootstrap bytes must
continue inspecting built or installed files rather than only authored inputs.

This proposal does not claim the updater transition, static deletion or installed
journeys have been implemented or qualified. Retire the temporary transition
instructions after the supported old-updater window closes; keep lasting source,
package and recovery promises with their existing contract owners.
