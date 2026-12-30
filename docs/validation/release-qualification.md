# Amplifier Unified — Fast Release Guide

**Release path:** prepare one PR → review while required CI runs → merge →
verify automatic publication and installed-package smoke → compose, check and
promote the same app version for every declared platform.

Maintainers use [Cut a release](../RELEASING.md): **Request release** prepares
the PR on GitHub, and **Deliver application release** owns all-platform delivery
after normal merge/publication. No contributor's machine is part of that path.
The detailed commands below remain the canonical owners and exceptional repair
procedures, not additional manual steps for the hosted workflow.

**Target:** five minutes or less from routine version/notes preparation through
published-package smoke, once behavior is qualified. Include required CI and runner
queues. Record setup, orchestration, queue and required-check overruns separately;
the target is not a waiver or a claim that every release meets it.

## Establish the release owner and scope

Read `AGENTS.md` and this guide. Use a task-owned branch and preserve unrelated work.
Coordinate **one publisher and one selected version before preparing it**. Check
the latest published tag, current main, existing release PRs, publication runs and
other release owners. A free version check alone is not cross-session coordination.

Include all intended changes since the latest published tag. Qualify affected
behavior and obtain independent review before release preparation; reuse accepted
review and passing tests when their relevant inputs are unchanged. Hand off the
exact source, concise results, material limitations and retained evidence links or
hashes. Do not reconstruct a large evidence packet or commission another reviewer
solely because a contribution reached the release owner.

If another owner takes the version, reconcile that release with its owner. Do not
race it, replace its artifacts or automatically cut a second version. If releases
land between your releases, fetch current main and re-evaluate the unpublished
scope and selected version before preparation. Refresh dependencies only when
their inputs changed. Preserve authored source when resolving generated-asset
conflicts; rebuild once for the selected version rather than merging bundles by hand.

## Routine release

Use the hosted entry in [Cut a release](../RELEASING.md) for already-merged work.
Supply the authored notes and notice assessment, inspect the generated draft and
ordinary Fast result, then mark ready and merge through repository rules. The
remaining steps run on GitHub. The workflow does not bypass required approval,
alter permissions, or solicit a reviewer. When preparing an existing change PR
or repairing an exceptional producer failure, the equivalent owner steps are:

1. Choose the version and author the entry below, outside the source checkout.
2. In the owned prepared isolated environment, run the single preparation/build
   and locked dependency dry-run under [Preparing a version change](#preparing-a-version-change).
   Commit the four metadata files and generated assets in the change PR. A separate
   release PR is useful for batching already-merged contributions, not mandatory.
3. Push as soon as the candidate is ready. State the version rationale, user-facing
   scope, affected validation and limitations. **While required CI runs**, review
   only the remaining integration, version, notes and generated-output risks.
   Reuse independent feature review; add review only for risks not already covered.
4. Pass required CI, including **Fast release checks**, and satisfy repository review
   requirements. Merge the exact reviewed head promptly through authorized controls.
   When a release and an unrelated PR are both ready, merging the release first
   preserves its tested tree and lets the publisher reuse matching frontend checks.
   Investigate relevant failures; do not bypass protections. Recheck unexpected main
   changes, but do not rebuild merely because unrelated files moved.
5. Verify the automatic release, then return the concise receipt under
   [Release completion and follow-up](#release-completion-and-follow-up).

Keep unnecessary work off the critical path: no fresh environment, repeated feature
review, broad suite, second manual build, large evidence archive or additional
reviewer by default. Use the maintained staging/build/output-transfer path rather
than authoring a new wrapper for every version. Keep evidence with its owner;
do not add acknowledgment loops, repeated status polling or waits for unrelated work.
After a timeout, inspect the saved operation or actual effect before retrying.

For owned Azure or local build capacity, use the [warm build machine plan](build-runners.md).
Keep public-PR isolation and the separate read-only build / write-enabled publisher
boundary when selecting runners. A warm machine changes where a job executes;
it does not replace qualification or immutable-artifact checks.

### Online installers and release channels

The [channel design](../design/release-channels.md) uses one common application
archive and reusable platform runtimes. Native installers download one exact
recipe anonymously from public HTTPS URLs. Rebuild the common application when
its contents change, the runtime when its compatibility inputs change, and the
installer only when its own behavior changes. Signing precedes runtime splitting;
never substitute an unsigned native build for the signed runtime.

Every application release covers all `tool.amplifier.release.native_targets` at
the same application version and source. The current targets are Apple silicon,
Intel Mac, Linux ARM64, Linux x64 (also WSL), Windows x64 and Windows ARM64. Runtime versions and
per-target recipe sequences need not match. An OS-specific app fix still receives
a recipe and native smoke on every target; compatible runtime packages keep their
exact existing bytes and signing proof.

The routine hosted delivery freezes its public runtime selections (retaining
compatible runtimes from **Experimental**, falling back to **Recommended** if
Experimental is empty) and sequence once, publishes the six compositions, and
runs the same native package checks against their exact public recipes before
changing any channel. On all-target and original installed-package smoke
success, it updates **Experimental** across all declared platforms in one
fast-forward and verifies ordinary public readback. **Preview** and
**Recommended** advance afterward through staged promotion
(`.github/workflows/promote-release-channels.yml` /
`scripts/release_delivery.py promote-staged` or
`scripts/promote_release_channel.py`) — reusing the release's immutable recipes
and public-package smoke receipts with a fresh `channels.json` compare-and-swap
so newer Experimental deliveries stay untouched — or together via an explicit
`channels` override on `workflow_dispatch`. The following manual staged path
remains useful for an explicitly scoped native/installer qualification or a
diagnostic; those effects are not repeated by the hosted routine.

1. Run the existing `package_consumer_composition.py release` for every declared
   target, selecting each qualified runtime and its input digest. Publish their
   immutable packages and recipes without advertising an incomplete transition
   to installed users. Reuse the one original common archive across all targets.
   Choose each sequence above both the current channel selection and any recipe
   already published for that target, including releases never promoted to a
   channel. Publication consumes the sequence: a later app version cannot reuse
   it for different packages. Keep the exact prior recipe in the preparation
   receipt; a channel listing alone does not establish the next sequence.
2. Verify public downloads, then prepare every Experimental selection with
   `scripts/promote_release_channel.py`. Commit its output to the
   `release-channels` branch in one normal fast-forward; never force a raced pointer.
   For a native-app recipe, this also downloads and verifies the exact native
   installer. Experimental makes that real offer available for installed update
   trials; it does not claim that those trials have passed.
3. Run `post-release.yml` with `composed_version` and `composed_revision` to check
   all declared targets from one captured Experimental listing. Each native job
   checks its exact recipe; a failure leaves the other jobs running and the release
   incomplete. Use every passing result to prepare one Preview catalog update.
   Promote the complete set to Recommended only after the release owner's explicit
   recommendation. The single-recipe inputs remain useful for a focused diagnostic
   or runtime-only correction; that result does not complete an app release.
   For native-app recipes, the release owner also assesses actual installed
   replacement evidence before Preview or Recommended, reusing it when its
   relevant inputs are unchanged. The package smoke checks the host, not native
   consent, replacement or window restoration; it cannot supply that evidence.
4. Qualify actual setup and repair separately. A package smoke or compiled shell
   does not prove certificate approval, service startup or preserved conversations.

Use the maintained publisher for composition and installer assets:

```sh
python scripts/release.py publish-composition \
  --repository microsoft/amplifier-unified --tag vX.Y.Z --revision FULL_SOURCE_SHA \
  --dist /owned/original-assets --recipe-receipt /owned/recipe-result.json \
  --native-original /owned/original-native-artifact
```

The recipe result comes from `package_consumer_composition.py release`. A runtime
being published for the first time needs its original native qualification. That
producer may name an earlier application: retain its unchanged candidate, full
host, locked inputs and composition receipts, plus the exact original common
application archive under `composition/` by its recorded name. The publisher
verifies that original split before binding the unchanged runtime to the new
compatible application; it does not rewrite the original producer's identity.

The Mac signing producer may separately select an exact **materialized runtime**
from a terminal native run whose later worker check did not finish successfully. This admission
requires the original successful source freeze, materialization and artifact upload,
plus exact source, run, attempt and artifact bindings. It preserves the original
run, target and step conclusions; it is not qualified-host or publication evidence.
The existing signer verifies the retained graph and bytes, signs without rebuilding
dependencies, and must then pass its actual network-denied Work check, cleanup and
notarization. Only that successful signed producer supplies the final host proof.
Ordinary qualified-host readers retain their stricter successful-run/target rules.

A separately named **successful-target acquisition** may select a target from a
terminal run interrupted in another target. It shares the exact original
run/source/attempt, group-specific freeze and artifact checks above, and additionally
requires the selected target's whole job and actual platform Work step to pass.
That step includes its fixture's owned cleanup; cancelled or failed Work never
qualifies through this path. Keep the literal run and target conclusions in the
acquisition record. Before composition or publication, the downloaded candidate
still passes the existing native graph and locked-input validators, and the
publisher must separately verify its retained actual first-chat/cleanup receipts.
`qualify_native` checks the graph and inputs, not those actual Work receipts.
Metadata admission alone does not qualify an artifact. This boundary
does not widen materialized-only Mac inputs into successful targets or change the
ordinary host readers.

Reuse of an already public runtime instead verifies its existing public bytes.
When only the split metadata changes,
replace `--native-original` with `--runtime-origin-recipe /owned/original-assets/amplifier-release-X.Y.Z-TARGET.json`.
Keep that earlier public recipe and its original application, runtime and composed
manifest together. Before uploading, the publisher confirms all four against
their official public assets, reconstructs that exact payload and verifies the new
split against it. Runtime files and signing facts stay unchanged; the new asset
does not claim a new native build. The two proof options are mutually exclusive.
To append an online installer, add
`--bootstrap-receipt` and one `--installer-receipt` per original build result.
Keep these private build receipts in Actions or local evidence. The publisher
uploads only the selected consumer files, checks public bytes before exposing the
recipe, and never replaces assets or promotes a channel. For Mac, split after
signing and notarization; the `.pkg` needs a matching Developer ID Installer
identity as well as the existing Developer ID Application identity.

For a combined Windows native installer, use the existing
`windows-private-shell.yml` workflow's `native_inputs` JSON. Select `target` and
the `bootstrap` and `client` originals, each with `runId`, `source`, `attempt` and
`artifactId`. The job verifies their successful runs and retained bytes, then
passes the native app, its manifest and the verified WebView2 prerequisite to
the existing Inno composer. It compiles only the selected target, retains its
original installer and receipts, and rebuilds neither the bootstrap nor client.
The ordinary empty-input check still compiles both shell sources. Neither mode
executes Setup or establishes installed acceptance.
Only an explicit manual run with `native_inputs` uses the existing
`CONSUMER_ARTIFACTS_READ_TOKEN` for cross-repository artifacts, falling back to
`github.token`. Ordinary pull-request compilation receives only `github.token`.

During transition, keep the full-form bridge that older launchers understand.
Advertise the new application only when every declared target has its verified
Recommended recipe and the bridge is complete. The installed bootstrap must read the selected candidate; a compatible bootstrap
can launch it directly without a second copy-back or restart. Package assets,
channel promotion and installer readiness remain separate receipts.

For reused runtimes, `release.py advertise-composed` validates the complete
archives through their distinct composition, public-byte, native-smoke and
Recommended-selection evidence. It does not manufacture a new original native
producer receipt. Hosted delivery (when **Recommended** is selected) and staged
promotion (`.github/workflows/promote-release-channels.yml` whenever
**Recommended** is promoted) invoke this existing advertisement owner last;
Experimental-only and Preview-only promotions defer legacy advertisement until
Recommended is promoted, and an unconfirmed bridge keeps Recommended completion
open. The original `advertise` path for original complete native producers
remains unchanged.

Fence a channel write with its exact Git parent and retained catalog. Do not
refresh the ordinary public URL solely to recheck an unchanged parent immediately
before writing. After the fast-forward, verify that URL through the normal reader;
if it still serves the prior catalog, retain its cache expiry and check after that
expiry. No cache-busting URL or API-only result substitutes for consumer readback.

Record common-app build, native runtime build, shell compilation, signing,
public smoke and real installation times separately. The initial Windows online
shell qualification compiled both x64 and ARM in **29 seconds** from dispatch to
terminal result ([46753876614](https://github.com/microsoft/amplifier-unified/actions/runs/46753876614));
it executed no Setup and proves no installation or runtime-build time.
The initial Ubuntu ARM `.deb` build took **13.27 seconds**, followed by **1.21
seconds** to extract it and run its real embedded Python/bootstrap. Those timings
exclude installation, online downloads and browser trust.

The unchanged 0.141.4 Windows shell compiled in **26 seconds**
([46871138583](https://github.com/microsoft/amplifier-unified/actions/runs/46871138583)).
Its later standard-account acceptance installed the then-current 0.141.12 app:
**5m53s fresh**, **6m57s repair**, and **22m47s for the whole hosted run**
([46876188306](https://github.com/microsoft/amplifier-unified/actions/runs/46876188306)).
That run exercised two real API replies in one preserved chat and certificate
approval on Windows Server; it did not qualify the Windows 11 wizard or rendered
browser. Keep shell-build, installed-journey and full-run clocks distinct. Reuse
the same installer while qualifying application fixes; do not rebuild it simply
to advance its version.

Application 0.141.31 took **11m08.7s** from preparation at **06:13:44.347 UTC**
through [installed-package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47049744977)
at **06:24:53 UTC** on December 3, 2026. The five-minute target was missed by
**6m08.7s**: preparation took **153.7s**, PR creation to Fast start **18s**,
[required Fast checks](https://github.com/microsoft/amplifier-unified/actions/runs/47048775218)
**198s**, post-check merge work **39s**, automatic publisher startup **4s**, and
[publication through smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47049303236)
**256s**. The later [six-platform composition smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47051658483)
passed once in **5m29s**, including runner queues; compatible runtime bytes were
reused. Its six result archives totaled **3,526 bytes**. These are separate clocks
and establish neither a full installer journey nor live device adoption.

### Publish platforms in parallel

The application and each native platform have separate delivery records. Follow
[independent platform publication](../architecture/consumer-runtime.md#publish-platforms-independently)
and [installer acceptance](../design/consumer-installation.md#acceptance-and-independent-publication).
Use independent uploads and parallel qualification to finish the shared application
release; they do not authorize leaving a platform on an older app version. A pending
or failed target stays explicit and keeps delivery open. Installer-only corrections
and broader device qualification remain separate from the all-target app package
checks.

| Lane | Before declaring it delivered | Work that can proceed separately |
| --- | --- | --- |
| Common application package | Affected checks, required PR checks, immutable publication and installed-package smoke | Native builds, signing, installer journeys and live adoption |
| Native package | Exact application/producer binding, complete locked dependencies, sealed payload, offline worker exit and cleanup; platform signing/scan requirements | Other platforms and unchanged historical scenarios |
| Installer | The affected real installation or migration journey, including preserved chats/settings and a real response when that path changed | Broader hardware, managed-device and provider coverage, with gaps stated |
| Running installation | Assigned operator verifies the normal update and preserved work | Publication of other qualified targets |

Dispatch `consumer-host-candidates.yml` once per selected target, reusing the same
successful original application run and attempt. Native jobs run concurrently;
serialize only the brief dispatch/readback needed to identify each original.
Keep the application revision and producer revision explicit when they differ.
For Windows, `windows_installed_acceptance=false` retains packaging, scan and
contained offline-worker checks while omitting the long hosted install/upgrade
matrix. Its default is `true`. Selecting `false` is not an installation pass:
assign the affected real Setup journey separately before advertising that installer
as ready. Preserve skipped and failed cases in the result.

For a Setup-only correction, run source/native checks and the Setup-only build in
parallel when neither needs the other's output. Bind both to the same immutable
producer and reuse the unchanged application and native package. Before
publication, retain the exact source/artifact comparison. Reuse actual repair,
preservation and model-response evidence only where the relevant runtime, repair
code, fixtures and dependencies are unchanged; qualify the changed Setup behavior
separately. Identify which installer each result exercised, and preserve earlier
failures and their timings. Do not present reused evidence as a new device run or
a shorter build time.

Exercise live Windows Setup acceptance through a normal launch from the signed-in
desktop. A short-lived remote harness can leave process ancestry that Setup cannot
verify and cause a refusal before Stop. Preserve the original error and record
whether the running app, chats and settings stayed unchanged. Use supported
cleanup or recovery before a distinct normal desktop trial. When evidence confines
the defect to the operator's launch route, keep the ancestry guards and reuse
unaffected package qualification; do not repeat unrelated builds or checks.

### Application replacement and external repair

A fix that the outgoing updater cannot reach needs a new full installer. Do not
close that delivery with only an application release or repair one user's state
and assume other users can update. Qualify the external same-account installation
path, preserving chats, settings, certificates, held input and Stop. Include a
same-release repair, a failed replacement followed by explicit recovery, and the
next ordinary update when those paths changed. Run affected native jobs in parallel
and reuse their exact unchanged package inputs.

After confirmed startup and old-process exit, verify one complete application at
the stable installed location and cleanup of its unreferenced staging/rollback
copies. Small original diagnostics remain. Referenced agent environments and
unverifiable or unexpected files are protected; report such retention separately.
Update the download table only after the corresponding installer is published and
qualified, keeping the repair guide's availability note accurate.

Reuse a prior passing scenario only when its relevant implementation, fixture and
dependencies are unchanged; retain the exact comparison and original result.
A passing scenario inside a failed run remains reusable at that scope, but never
relabel the whole run. Inspect a cheap probe against the composed package before
signing or paid GUI checks when a missing command or input caused the defect.
Download each original artifact once and share its verified location. Keep it
until the publisher releases its dependency; never recreate an original transport
from extracted files.

Have that same download owner immediately run the maintained canonical assembler
against the already-staged application inputs. Hand the sole publisher the ready
distribution and verification receipts at their verified shared location. Publish
from those files to avoid duplicate downloads and transfer copies. This removes
another handoff between download and assembly while retaining verification and
publication authority.

Use the maintained release assembler and publisher. If real Setup needs its
canonical download URL, stage only its verified runtime inputs first and withhold
installer readiness until that journey passes. Do not replace public bytes or
advance the complete-release pointer for an incomplete platform set.

Unrelated findings belong to an assigned follow-up, not another release gate.
Candidate defects in the affected path still require a fix. State which broader
checks are deferred; package smoke does not establish their outcome. Update
`docs/INSTALL.md` and the release description when each platform becomes ready,
without restarting an already-running source build for prose alone.
When changing download states or link types, run the existing
`tests/test_installation_guidance.py` check. Keep **Ready**, **Preview** and
**Pending** distinct; an available preview is not a completed installer claim.

### Measure the whole release

Keep one clock from the first version/notes preparation through published-package
smoke, including dependency setup, orchestration, queues, failed attempts and
corrections. Record native packaging, signing, installer acceptance and live
adoption separately, with their actual overlap. Do not restart the clock after a
failure or present publishing already-built assets as native build time.

On December 3, 2026, the retained clocks for 0.141.42 and 0.141.43 began at
**15:02:47 UTC** and **15:49:00 UTC**, respectively, without a reset:

| Application | Preparation → package smoke | Five-minute target missed by | Full six-target, three-channel delivery |
| --- | --- | --- | --- |
| 0.141.42 ([package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47142191116), [native smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47144239869)) | **42m16s** | **37m16s** | **59m09.8s** |
| 0.141.43 ([package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47147128750), [native smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47149122896)) | **20m42s** | **15m42s** | **37m46.4s** |
| 0.141.44 ([package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47162169633), [native smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47163235293)) | **34m07.8s** | **29m07.8s** | **45m17.1s** |
| 0.141.45 ([package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47171786633), [native smoke](https://github.com/microsoft/amplifier-unified/actions/runs/47173946622)) | **27m01.1s** | **22m01.1s** | **45m48.8s** |

Full delivery ends at the ordinary public reader's confirmation of all 18
selections, after six native package checks; it does not include live adoption or
installer acceptance. Preparation and diagnosis before the PR took **14m42s**
and **11m25s**; required Fast execution took **13m21s across three heads** and
**4m28s**, respectively. Ordinary Experimental cache propagation added
**5m26.6s** and **5m17.6s** to full delivery. Local builds took only **9.365s** and
**9.200s**, with compatible runtimes reused. Keep these waits and corrections on
the total clock rather than presenting build time as release time.

The 0.141.44 clock began at **16:51:37.237538 UTC** and reached package smoke at
**17:25:45 UTC**, then all 18 ordinary selections at **17:36:54.344702 UTC**.
Its corrected Fast check took **4m54s**; automatic publication through package
smoke took **3m40s** from **17:22:05 UTC**. Original documentation/assertion
failures, their corrections and the installed Wait defect integration remain
on the same clock. The five-minute target was missed; installed Repair, Reset
and live adoption remain separate outcomes.

The 0.141.45 clock began at **17:49:18.909018 UTC**, reached package smoke at
**18:16:20 UTC**, and all 18 ordinary selections at **18:35:07.753085 UTC**.
It retains the three original canonical-client test failures and their one
corrected source selection. Corrected Fast took **3m57s**, automatic publication
through package smoke **3m17s**, and the six native checks **4m04s**. Ordinary
Experimental cache propagation added **4m57.4s**. The two local builds took
**9.241s** and **9.266s**, with identical production client bytes. Source checks
ended with **49 passes and three declared skips**. Signed Mac 0.1.19 remained
separate from installation verification on the offline test host; package and
channel delivery did not claim that installed result.

The 0.141.43 local nightly-checker run retained **82 passes and three failures**
on unchanged inputs: its fake commands were bypassed and real dependency checks
ran. The original cause remains unresolved; neither a preexisting failure nor a
product defect is established. Later source CI (**46 passed, three skipped**)
and package delivery do not erase that separate local outcome.

Application 0.141.16 took **37m36.5s** from routine preparation through package
smoke, including the original GitHub 504 failure and its retry. The five-minute
target was missed. The successful runtime-install step took **6 seconds**; that
single step does not establish a compilation saving or a shorter total release.
Native delivery, installer acceptance and live adoption have separate clocks.

On November 30, 2026, application 0.138.3 took **8m21s** from preparation through
smoke; its automatic publication workflow through smoke took **3m23s**. The local
build took **10.981s** using prepared dependencies. This missed the five-minute
total target. The originals are [publication 46527739885](https://github.com/microsoft/amplifier-unified/actions/runs/46527739885)
and [package smoke 46528218234](https://github.com/microsoft/amplifier-unified/actions/runs/46528218234).
Record later measurements alongside their originals instead of replacing this
baseline with an estimate.

For application 0.138.12, opening PR #2641 through terminal package smoke took
**19m21s**, excluding local preparation. The critical path contained **13m08s of
runner queues**, **4m58s of running jobs** (including setup), and **1m15s of merge
and workflow handoffs**. Python and frontend checks ran concurrently; their
durations are not added together. The separate required-summary job waited
**6m01s** for a runner and then ran for **3s**. Publication preparation and the
isolated publisher waited another **2m40s** between them. The distribution build
step took **16s**, and the published-package installation/check step took **8s**.
These are observed job timestamps, not proof of an organization concurrency limit.
The originals are [required checks 46627164611](https://github.com/microsoft/amplifier-unified/actions/runs/46627164611),
[publication 46629349381](https://github.com/microsoft/amplifier-unified/actions/runs/46629349381)
and [package smoke 46630268326](https://github.com/microsoft/amplifier-unified/actions/runs/46630268326).
Keep this queue-heavy baseline when measuring changes to runner allocation;
do not claim its entire queue delay is a guaranteed saving on another run.

Application 0.138.4 took **11m38.4s** (698.382587 seconds) from preparation through
smoke, including a stale Windows progress-message assertion, its correction and
the repeated required checks. Its automatic publication workflow through smoke
took **3m21s**. This was slower than 0.138.3 and also missed the five-minute total
target. The originals are [publication 46531499385](https://github.com/microsoft/amplifier-unified/actions/runs/46531499385)
and [package smoke 46531935282](https://github.com/microsoft/amplifier-unified/actions/runs/46531935282).

Application 0.138.5 took **9m33.9s** (573.914176 seconds) from preparation through
smoke. Local preparation took **66.23s**, the required Fast check **3m40s**, and
automatic publication through smoke **3m9s**; the total also includes handoffs
and queues. This saved **2m4.5s** versus 0.138.4, but was **1m12.8s slower** than
0.138.3 and still missed the five-minute target. The originals are
[publication 46536957304](https://github.com/microsoft/amplifier-unified/actions/runs/46536957304)
and [package smoke 46537357575](https://github.com/microsoft/amplifier-unified/actions/runs/46537357575).
Windows qualification and Mac fresh-setup checks proceeded independently;
neither was reported as passed by the application smoke.

Application 0.138.6 took **8m46.7s** (526.693465 seconds) from preparation through
smoke; automatic publication through smoke took **2m51s**. This saved **47.2s**
versus 0.138.5, but was **25.6s slower** than 0.138.3 and still missed the
five-minute goal. It still used serial Fast checks (**3m6s**). Another **1m39s**
elapsed between Fast completion and merge, including **33.1s** before the
successful result was observed. The originals are
[publication 46541515032](https://github.com/microsoft/amplifier-unified/actions/runs/46541515032)
and [package smoke 46541854753](https://github.com/microsoft/amplifier-unified/actions/runs/46541854753).
Native packaging, installer journeys and live adoption remain separately
qualified; application smoke does not establish those results.

Application 0.138.7 took **40m24s** from the original **01:02:16 UTC** preparation
start through **01:42:40 UTC** package smoke on December 1, 2026. Preparation,
the publication hold and source/test corrections stayed on that same clock; it
was not reset at a correction. The five-minute total target was missed. Source
acceptance to publication took **2m33s**, followed by **35s** to package smoke:
**3m08s** from acceptance through smoke. Most elapsed time preceded acceptance.
The final [required Fast check](https://github.com/microsoft/amplifier-unified/actions/runs/46554325455)
took **128s**. The originals are
[publication 46555088954](https://github.com/microsoft/amplifier-unified/actions/runs/46555088954)
and [package smoke 46555436242](https://github.com/microsoft/amplifier-unified/actions/runs/46555436242).

The eight affected native Windows database cases subsequently
[passed with no skips](https://github.com/microsoft/amplifier-unified/actions/runs/46554325429/job/142325483294).
That regression coverage ran independently of application publication; actual
Setup and migration acceptance remained a separate installer requirement.

Application 0.138.8 took **6m24.5s** (384.496477 seconds), from **02:25:55.504 UTC**
preparation through **02:32:20 UTC** package smoke on December 1, 2026. This saved
**2m22.2s (27%)** versus 0.138.6, but still missed the five-minute total target.
The [required Fast checks](https://github.com/microsoft/amplifier-unified/actions/runs/46561135720)
took **136s** from workflow creation through completion, including queues
(**135s** from first job creation). Source acceptance at **02:29:31 UTC** through
smoke took **2m49s**; [publication](https://github.com/microsoft/amplifier-unified/actions/runs/46561468972)
at **02:31:41 UTC** was followed by **39s** to
[package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/46561772536).
Native packaging, actual installer journeys and live adoption were still pending
separately; these application timings do not establish a whole-installer speedup.

Application 0.138.9 took **8m57.3s** (537.311 seconds), from **03:57:47.689 UTC**
preparation through **04:06:45 UTC** package smoke on December 1, 2026. This was
**2m32.8s slower** than 0.138.8 and missed the five-minute total target. The clock
includes the original failed documentation assertions, their single test-only
correction and the corrected required checks. Those assertions assumed every
available download was marked Ready and did not recognize the published Mac
previews; no application or installer behavior changed in that correction.

The [corrected Fast checks](https://github.com/microsoft/amplifier-unified/actions/runs/46572699624)
completed at **04:03:31 UTC**, followed by source acceptance at **04:03:49 UTC**.
Acceptance through smoke took **2m56s**;
[publication](https://github.com/microsoft/amplifier-unified/actions/runs/46573025326)
at **04:06:07 UTC** was followed by **38s** to
[package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/46573315723).
Native packaging and actual installation checks remained separate; the failed
0.138.8 Windows migration was retained as failed, not covered by this smoke pass.

Application 0.138.10 took **11m5.5s** (665.544 seconds), from **05:56:23.456 UTC**
preparation through **06:07:29 UTC** terminal package smoke on December 1, 2026,
missing the five-minute total target. The clock includes both original fixture
failures (the guide-heading assertion and Windows path fixture), their corrections,
and the corrected [Fast](https://github.com/microsoft/amplifier-unified/actions/runs/46587242449)
and [native CI checks](https://github.com/microsoft/amplifier-unified/actions/runs/46587242385),
including queues; it was not reset after a correction. The local build took
**9.116s**. Source acceptance at **06:03:57 UTC** through terminal smoke took
**3m32s (212s)**; [publication](https://github.com/microsoft/amplifier-unified/actions/runs/46587587161)
at **06:06:56 UTC** was followed by **33s** to
[package smoke](https://github.com/microsoft/amplifier-unified/actions/runs/46587979262).
These are application-release timings only; Windows native packaging and actual
repair acceptance remained pending separately.

The [0.138.10 Setup-only correction](https://github.com/microsoft/amplifier-unified/actions/runs/46601297110)
started at **07:47:40 UTC**, **1m45s** before source acceptance at **07:49:25 UTC**.
That overlap did not make the run successful: it ended after **10m18s** with an
inconclusive Defender receipt because definitions changed during the **177.892s**
scan. All **4,627 native assertions** and the three individual file scans passed.
The [unchanged-source retry](https://github.com/microsoft/amplifier-unified/actions/runs/46603165267)
reuses the original application and host package; the first failed run and the
diagnosis interval remain part of the delivery clock. Neither overlap nor reused
device evidence is counted as a shorter successful build.
The retry passed in **11m21s**, with stable Defender definitions. Its single owner
acquired only the **291,540-byte** new Setup artifact and reused the original host
and application inputs: canonical assembly took **20.098s**, and the verified
publisher handoff was ready **41.179s** after the run ended. These timings exclude
the earlier failed attempt, which remains recorded above.

For the [0.138.9 Windows original](https://github.com/microsoft/amplifier-unified/actions/runs/46573465053),
the same owner acquired the artifacts and completed canonical assembly in
**43.4s**, from **04:19:44 UTC**. The earlier 0.138.6 path took **6m14s** for
acquisition and handoff plus **14s** for assembly. Reusing the prepared application
inputs and removing that extra handoff saved about **5m45s** at this stage; this
is not a native-build timing. Actual Arcade Setup ran separately: it launched at
**04:22:47 UTC**, completed installation at **04:28:20 UTC**, and its retained-chat
response was confirmed at **04:31:26 UTC**. All 95 original chats and protected
settings were preserved. The response transport timed out, so the original saved
completion was inspected without resubmitting the input. Managed-device update
and Mac migration acceptance remained separate.

On a real Apple-silicon Mac, the [0.138.9 Setup](https://github.com/microsoft/amplifier-client-macos/actions/runs/46575463693)
recovered a partially completed script installation: **37.9s** from Update to
ready, then **17.5s** for one new real-model reply in the retained chat. Fresh
preflight through cleanup took **6m36s**, including **2m19s** between the pre-model
preservation check and model start for credential coordination. These actual-host
timings are separate from application publication, smoke, native packaging and
signing. Next, arrange temporary credential delivery as soon as the verified
installation preflight is ready, keeping its private lifetime and cleanup bounded.
That improvement has not yet been measured.

The first [parallel Fast run](https://github.com/microsoft/amplifier-unified/actions/runs/46541456157)
took **2m24s (144 seconds)** from workflow creation to required-check completion,
including queues, versus **3m45s (225 seconds)** for the
[serial 0.138.5 run](https://github.com/microsoft/amplifier-unified/actions/runs/46536271653).
This saved **1m21s (36%)** with every existing check retained. The earlier
220-second serial figure excluded its initial queue. This is one measured
required-CI result, not a whole-release timing or a guarantee for later runs.

The 0.138.6 Windows native run took **11m22s**; acquiring, verifying and staging
its public runtime inputs added **6m14s**, although canonical assembly itself took
only **13.68s**. Both actual Setup attempts subsequently failed during unpacking,
so these are package-path measurements, not completed installer delivery. Keep
that failure and the remaining installation work explicit while reducing handoff
delays.

The corrected [Setup-only producer](https://github.com/microsoft/amplifier-unified/actions/runs/46548770990)
took **10m45s** from creation to terminal success. One owner acquired and
canonically assembled its output in **16.76s**, including **1.95s** for the new
artifact download, reusing the unchanged original 0.138.6 runtime. Total time
from producer creation to the distribution being ready was **12m07.98s**.
These measurements cover a Setup correction and handoff; the runtime was not
rebuilt, so they do not establish a comparable native-build speedup.

The producer remains the main bottleneck. Its native checks took **288.909s**,
including **209.867s** to extract the original runtime alone. Another **82.98s**
elapsed after producer completion, including acquisition and assembly, leaving
observation and orchestration overhead to reduce. Actual installation acceptance
was still pending at this handoff; the extraction checks did not run Setup's UI
or qualify an installation.

## Version choice and release notes

The release owner chooses the version from the combined changes since the last
published tag, and records the bump type and reason in the PR.

- **Patch (`0.y.z` → `0.y.z+1`)**: repairs, performance, dependency/security
  maintenance, documentation and refinements to an existing workflow, preserving
  the supported contracts. Patch count and elapsed time do not force a minor bump.
- **Minor (`0.y.z` → `0.y+1.0`)**: a meaningful new user capability or workflow,
  a new supported client/integration surface, or a public-contract addition or
  deprecation. While on `0.x`, an intentional incompatible contract change also
  requires a minor bump, explicit owner review and migration guidance; do not
  hide it in a patch. Batch a coherent feature when useful, not one minor per PR.
- **1.0 and later**: declaring the stable supported public contracts is an
  explicit product decision, not a patch-count milestone. Thereafter follow
  [Semantic Versioning](https://semver.org/spec/v2.0.0.html): compatible fixes are
  patches, compatible functionality/deprecations are minors, and incompatible
  public-contract changes require a major. Bundled client/server edits still
  ship together; independently released clients retain their own contracts.

For **every release**, including fixes-only, dependency, packaging and test-only
maintenance releases:

1. Review the actual shipped diff/merged PRs since the previous published tag.
   Add its exact version to `amplifier_web/release-notes.json` with a short title
   and at least one useful plain-language change. Say what changed for users;
   if it is maintenance only, say so and identify the area. Do not copy a commit
   list, claim unmerged work, or describe an earlier pass as current verification.
2. Separately assess high-impact `notices`: changed defaults/permissions,
   migrations, existing workflows, automatic behavior or required action. State
   the effect and what the person should do. Ordinary fixes need an entry, not
   an attention badge; `notices: []` is valid. Preserve existing notice IDs and
   acknowledgments. Substantive wording corrections may require review again.
3. Check that skipped releases' high-impact guidance remains represented and that a person can tell
   what they are installing. Backfill omissions under the version that actually
   shipped the behavior, using verified source/release evidence. Deliver those
   corrections in the next package; never rewrite published tags or assets.
   The full older ordinary changelog remains archived in Git and GitHub releases.
4. In the prepared PR, state the version rationale and whether high-impact
   guidance is included (or why none is needed). Use the existing release-notes
   tests, Fast release checks and package validation; no extra broad gate.

Keep the JSON schema wrapper and one complete release object per line, with
literal UTF-8 text and compact separators inside each object. Preserve that format
when adding an entry; expanding every nested field onto separate lines needlessly
consumes the bounded history budget. Formatting changes must preserve all parsed
values, including notice IDs, wording, aliases and release order.

The same data supplies installed/offline history and GitHub release text.
The publisher puts **Download Amplifier** and **Help repairing Amplifier** first,
linking to the maintained [install](../INSTALL.md) and [repair](../RESET.md)
guides. These links stay useful when a platform's installer arrives after the
application release. Do not point people at GitHub's `latest` download alias or
ask them to choose among the raw Assets list.

Keep the release page to useful changes, required action and those entry links.
Prefer a few short outcome-focused bullets. Put test logs, source hashes,
producer IDs, timings and qualification narratives in the existing workflow
artifacts or contributor evidence, not the ordinary release description.
Keep a user-impacting limitation next to the affected download in the install
guide; do not hide it in technical evidence. Preserve high-impact notices.

Publish only the installers and files required by the supported installation,
update and verification paths. Retain diagnostic-only reports in the producing
workflow's artifacts; do not add public assets merely to record that a check ran.
Existing archive, manifest, readiness and signing inputs remain required until
their actual readers and governing contracts change. The existing publisher
prunes only superseded discovery advertisements after its retention window;
never delete or rename released installers or immutable verification inputs to
tidy a page. GitHub's generated source links and Assets list cannot be hidden
by release Markdown. The install guide is the consumer download entry, not a
second release catalogue.

The original application distribution now includes
`amplifier-application-<version>.zip` alongside its wheel, source archive and
checksums. Native handoff reuses that exact common archive and verifies it against
the selected wheel and source revision; it must not recreate installed metadata
using a later machine's wheel path. The public-package smoke downloads and
verifies the common archive when its checksum is declared. Historical releases
with only the wheel and source archive remain valid inputs.

Entries may include a calendar `date` (`YYYY-MM-DD`) for daily changelog grouping;
unknown historical dates stay absent. Preparation stamps a new entry with the
current UTC cut day unless an explicit date was authored, and preserves it on
retries. This is the preparation day, which may differ from actual publication
if the release crosses UTC midnight. Historical backfills use stable GitHub
releases' actual `published_at` UTC days, never commit dates or version inference.
The validator requires the current entry and a nonempty changes list, and
rejects invalid, duplicate or future versions; it cannot judge whether the words
cover the shipped behavior. One shared `release_notes.retain` policy serves
normal preparation and runtime merged/cached history: protect every complete
notice-bearing record, regardless of age, and keep the newest 256 ordinary
records. Remove the oldest ordinary records further if necessary to fit the
unchanged hard limits of 512 entries and 512,000 UTF-8 bytes, including the exact
package-format overhead. Preserve retained values, notice IDs, wording and
`previousTitles` aliases; never rewrite acknowledgement records.

Validate all input rows before selection. Protected guidance that cannot fit
fails explicitly, never silently drops notices or returns empty-success history.
A newly prepared current entry must fit beside that guidance; otherwise preparation
fails before any metadata write. Identical repeated preparation is a no-op.
Malformed history still fails validation; oversized saved/package input reports
a capacity error instead of hiding protected loss as the damaged-app fallback.
Cached input is checked in compact UTF-8 form; valid JSON spacing/escaping does
not age out rows. Installed entries retain whole-version precedence over cached
conflicts, including notice corrections and aliases, before runtime retention.
The bounded package/cache is displayed history, not the full archive: Git and
immutable GitHub releases preserve older ordinary entries. Do not edit published
assets, session history or live notice acknowledgements to compact this view.

Write one entry JSON file outside the source checkout, replacing the sample values:

```json
{
  "version": "X.Y.Z",
  "title": "Short user-facing title",
  "changes": ["Explain what changed for users."],
  "notices": []
}
```

## Preparing a version change

Measure the five-minute routine release target from the start of version, notes
and build preparation through publication and the installed-package smoke,
including required CI and runner queues.

Prepare releases in an already-owned prepared isolated release environment,
or in a qualified author environment through its owner. Keep candidate source
and package checks isolated, but do not provision and finalize a fresh test
environment for each release when the existing dependencies and toolchain match.
The publication workflow owns the fresh exact-candidate installed-package proof;
a version change alone does not require rebuilding the local environment.
The in-app `workspace.tests.submit` path still freezes each new source; its
existing manual execute action does not refresh that source for a later
candidate. Queued callers reuse dependency layers until their owner provides a
supported prepared-source update path; do not invent a raw-host workaround.

Browser fixture launchers honor `AMPLIFIER_TEST_PYTHON` as one executable path.
Use the prepared environment's Python path when source and dependencies live
separately; a checkout-local `.venv` is not required. Pass the path as an environment
value without shell quoting inside the value or additional command arguments.
Existing per-fixture `FIXTURE_PYTHON` / `UNIFIED_TEST_PYTHON` overrides remain
fallbacks when the common setting is unset or empty, followed by the existing
checkout-local path. New launchers should use `fixturePython` from
`tests/web/fixture-python.mjs`. This chooses only the interpreter; readiness,
fixture arguments, browser installation and product assertions stay separate.

Use Python 3.13, uv and Node.js 22 with npm. Establish environment ownership and a
supported source-update path once; reuse the environment and matching dependencies
across releases. A new agent can take an explicit handoff instead of provisioning
again. Stage fresh task-owned source without overwriting another task's files or
running processes. New toolchains, changed lockfiles or missing dependencies require
preparation; a version bump alone does not. The dry-run below validates the lock,
not that every optional package is already installed or tested.

With the version coordinated and entry authored, prepare and build in one operation:

```sh
python scripts/release.py prepare \
  --version X.Y.Z \
  --notes-file /path/to/entry.json \
  --build

uv sync --locked --dry-run --group dev --group artifacts
```

It validates the notes and three version owners before changing them, preserves
unrelated edits and historical notice identities, and refuses conflicting notes
already saved for that version. An identical retry changes nothing. It neither
installs dependencies nor commits, tags or publishes. `--help` describes the notes
input; JSON output includes the remaining steps and a link to this guidance.
Expected preparation failures report a concise error and a nonzero exit status.
Without `--build`, the command emits the build step for the environment owner;
this split is for a necessary handoff, not the routine path. Avoid separate
model/tool turns for each version field, hash or repeated readback. A failed build
retains prepared metadata: fix the reported failure and rerun that build, rather
than reconstructing the candidate by hand or treating the failed attempt as passed.

The extracted frontend embeds its own package version in its JavaScript bundle
and `static/build.json`; it need not equal Unified's version. The normal build
verifies the selected client and records its source/input/build provenance in
`static/client-component.json`. See [client assembly](../../components/README.md).
Verify `uv sync --locked --dry-run --group dev --group artifacts`
in the owned environment. Reuse installed dependencies that match the current
lockfiles and toolchain; prepare the selected client with
`python scripts/web_client_build.py prepare`, then use
`npm ci --prefix .build/web-client` and `npm ci --prefix tests/web` only when the
respective dependencies are missing or stale. Include the four prepared metadata
files and all resulting
`amplifier_web/static` changes in the release commit. A host-only version change
does not restamp the client identity. Commit:

- `amplifier_web/__init__.py`
- `pyproject.toml`
- `uv.lock`
- `amplifier_web/release-notes.json`
- Generated changes under `amplifier_web/static/`

Review generated output through the maintained source/build manifest and hash
checks, not manual bundle inspection. Do not commit `release-source.json`; publication
generates it. The command does not replace scope review or version coordination.
Automatic publication watches the dedicated `amplifier_web/__init__.py` version
owner. Dependency or release-tool edits alone do not start a publisher; explicit
manual dispatch remains available with the same immutable identity checks.
Ordinary publisher pushes fetch only the candidate tree and its exact version
tag. An explicitly selected older manual target retains full ancestry to prove
that it was merged; remote lookup failures and conflicting tags remain failures.

Reuse focused behavior evidence for unchanged tested inputs. Do not add a local
full frontend suite or a second manual build solely for a version change.
Reuse independent review of the exact accepted feature source; the release
owner reviews the new integration/version/notes/assets delta rather than reading
every unchanged feature file and artifact again. Keep downloaded releases,
source archives and earlier test evidence outside the release source checkout:
snapshots correctly include untracked, nonignored files, so old output packets
otherwise become inputs to every later preparation. Preserve genuine untracked
source edits; use a clean task-owned release checkout when necessary.
**Fast release checks** still tests, builds and compares committed assets for the
candidate. A semantically verified version-only PR runs the maintained asset/build
smoke tests; source/dependency changes and unknown or manual comparisons run all
frontend unit tests. The proof names its actual test scope, never a skipped full suite. The publisher reuses only its verified exact-source PR proof, or runs
the frontend checks itself when that proof is unavailable; an earlier version's
proof does not qualify the new version. Package/native qualification and candidate
receipts remain fresh under the existing publication workflow.

Frontend proof reuse or the canonical build validates the staged
`amplifier_web/static` tree **before** packaging. Both the wheel and source archive
must contain its complete exact file set and bytes, including runtime-loaded
vendor files, build metadata and licenses. A published source archive is ready to
build into a wheel using Python build dependencies alone; installation never
downloads or builds the frontend. Raw Git development checkouts may require Node
and npm to produce updated assets; see [development setup](../../CONTRIBUTING.md#development-setup).
The source-archive round-trip regression exercises the real package backend with
Node absent and network/process creation denied. It is an affected packaging
check, not an additional universal release campaign.

For candidates declaring `/amplifier_web/release-source.json` in Hatch's global
`artifacts` list, the existing release tool stages that ignored file immediately
before packaging, after verifying the selected candidate receipt. Its deterministic
`schema: 1`, GitHub `repository` (`owner/repo`), full `revision` and package `version`
describe the clean source candidate. Wheel and sdist must carry identical bytes
matching those facts. The publication runner derives them again from its selected
checkout; it does not trust the package's own assertion. The sdist retains the file
when rebuilt without Git, Node or network access. Older manually selected candidates
without that declaration keep their original unstamped packaging contract.

Ordinary local/editable builds do not generate this record and require no release
setup. A retained record states source facts only: it does not prove publication,
unchanged delivery bytes, installed provenance or update eligibility. Those remain
separate qualification and runtime concerns. No build hook or runtime reader is added.

Routine release verification ends after the hosted published-package smoke.
Absent a concrete failure, do not repeat its exact-candidate wheel, source or
asset checks manually after publication. Record the workflow result and finish
owned cleanup; live adoption remains a separate authorized operation.

The installed-wheel probe also loads worker-owned app packages in a fresh
`-I -S` child outside the checkout. A successful host import is not worker
qualification: sibling app packages must be exposed by the explicit bootstrap
without adding host site-packages or distribution metadata to the runtime.

When adding or changing optional runtime packages, refresh their entries in the
committed lock against accepted public sources and run the installed probe with
the affected extras. A default-host lock check does not qualify optional imports;
keep locked-install evidence distinct from fresh public-source resolution.

### Recovering a successful frontend build after asset parity fails

Fast release checks retains `frontend-build-output-<attempt>` immediately after
the build succeeds, before comparing the committed static files. It contains all
generated static files and a manifest of their hashes and exact non-static source
inputs. A stale-assets failure therefore does not require another owner to rebuild
and transfer the same output. Failed or cancelled builds do not supply this bundle.

Use the repository's exact run and attempt to download that artifact with `gh run
download`. Inspect the run's repository, source and successful **Build frontend**
step first; an artifact's own manifest is not independent workflow provenance.
In the task-owned checkout, run:

```sh
python scripts/frontend_build_artifact.py verify --directory /path/to/downloaded/frontend-build-output
```

Verification is read-only. It rejects changed non-static inputs, changed local
environment files, corrupt/missing/extra output, links and oversized bundles.
Build inputs with Git's `assume-unchanged` or `skip-worktree` flags must have those
flags cleared first so local edits cannot be hidden from verification.
To import it into an inactive task-owned checkout, run:

```sh
python scripts/frontend_build_artifact.py apply --directory /path/to/downloaded/frontend-build-output
```

Apply repeats verification, stages a complete replacement and removes obsolete
generated files. It refuses staged, unstaged, untracked or ignored local static
work, including empty directories. Already identical output is a no-op, preserving
the index. Review and commit the resulting asset diff yourself; apply does neither.

Rerun the same command after an interruption. One recovery directory under this
checkout's Git metadata retains the original files until replacement verification
succeeds, then is removed. A small reusable lock file remains. Recovery checks the
source, index and both trees; conflicting edits stop it with the recovery path so
you can preserve and resolve them. The `new/` tree inside that directory is
disposable staging, not a place to edit files. Keep the downloaded artifact until
apply completes. Checkout and Git metadata must share a filesystem. This is an
offline source repair command, not a live deployment or concurrent-editor protocol;
do not build or edit this checkout while it runs. Recovery covers process
interruption, not power-loss durability.
If the source has changed, build that source again instead of importing old output.
This repair artifact never supplies release qualification or skips checks. The
existing successful-run proof and committed-assets requirement still apply.

Review generated assets through exact source identity, the verified file/hash
manifest and the resulting diff. Do not read every minified bundle into model
context before importing verified build output. A tool's read-before-edit rule
still applies when editing source through that tool; it is not a requirement to
read each generated file before a checked archive import. Preserve local changes
and reject changed inputs, unexpected paths or links before copying.

### Verify automatic publication

Merging the version change starts **`release.yml`**, which qualifies, packages,
verifies and publishes immutable artifacts. Do not also create a tag, upload assets
or dispatch a competing publisher.

Confirm the publication succeeded at the intended merged commit, the release tag
and wheel/source-archive checksums match that commit and version, and automatic
**`post-release.yml`** installed-package smoke succeeded. Use those exact run/attempt
and candidate records; a green unrelated workflow or a saved build manifest is not
publication evidence. After an uncertain outcome, reconcile the existing operation
before considering a retry. Never move a published tag or replace release assets.

### Release completion and follow-up

For a publisher, installed-package smoke or nightly verification run, read its
status with `python scripts/post_release_checks.py status RUN_ID`. To inspect an
earlier attempt, add `--attempt N`. The output links to the run and its jobs,
names running or failed steps, gives finished job times, and counts skipped jobs.
Open a failed job for its original evidence. The displayed commit belongs to the
workflow. Use the candidate receipt for the packaged revision.

Successful preparation-only runs explicitly report **not published** when their
publication job was skipped. They do not run or pass package smoke; nightly
verification looks past them to a real publisher and still checks its candidate
against the latest public release. Package smoke validates the canonical checksum
inventory and verifies the downloaded wheel and sdist bytes. Additional native
checksums are listed separately, without claiming native byte or platform
verification; the native producer and publication receipts own that evidence.

Routine application delivery ends after immutable publication, installed-package
smoke and the all-target composed-package checks and channel promotion above.
Record wheel publication and full platform delivery separately; a published wheel
does not finish the requested release. Do not create a per-release model monitor,
full-suite task or broad acceptance campaign. GitHub records conclusions and tracks failures;
assign an owner only when a failure needs investigation. A skipped nightly suite
is not evidence that it passed, and a smoke success cannot close its failure issue.
Return a concise receipt: **version · commit · release URL · publisher result ·
smoke result · material limitations**, with measured total time and any material
overrun. Absent a concrete failure, do not repeat the hosted package probe locally.
Reconcile owned resources, retaining prepared environments only with explicit
custody and cleanup responsibility.

Publication does not update running installations. Only the assigned live-update
operator performs adoption and verifies the new runtime identity without losing or
replaying work. Publication need not wait for adoption; the overall task stays open
when adoption is part of the request.

## Qualification policy

The routine graph consists of affected-feature qualification, required PR checks,
automatic publication and installed-package smoke. Keep exhaustive coverage with
its nightly/manual owner; moving hours of testing into the background for every
release is not the fast path.

Before requesting merge, qualify affected backend/frontend behavior and changed
user flows in an owned DTU with synthetic state. Reuse dependencies and exact
qualified inputs; do not rerun unrelated suites or paid acceptance solely for a
version change. Select specific checks for material risks such as destructive
migrations or authorization changes. Fix candidate-related failures before
publication and retain source, commands, outcomes and limits. A green CI check
is not a substitute for focused qualification. Follow workspace DTU rules.

Broad coverage runs once nightly around **01:00 America/Los_Angeles** from the
single schedule in `post-release.yml`, or by explicit manual investigation. It
must not also run automatically per release, PR or main push. Affected integration
lanes on PRs remain path-scoped. Remove duplication only with an identified
coverage owner; retain distinct installed-package, platform and media boundaries.

For changes affecting repeated reads, publication, persistence or preparation,
apply [performance validation](performance.md) to the affected workload. Retain
measured budgets and semantic checks; this adds no blanket benchmark or exhaustive
suite requirement to merge or publication.

Illustrative local commands, selected as needed inside the owned test environment;
this is not a mandatory every-release checklist:

```sh
# Prepare dependencies only when the existing environment does not match.
uv sync --locked --group dev --group artifacts
python scripts/web_client_build.py prepare
npm ci --prefix .build/web-client
npm ci --prefix tests/web
# Qualify changed behavior; reuse matching prior evidence for unchanged inputs.
uv run --no-sync pytest -q --tb=short tests/test_affected_feature.py
node --test .build/web-client/tests/affected-feature.test.mjs
# Host integration/producer units live in tests/web/*.test.mjs.
# For release version/notes/assets, use prepare --build above; do not build twice.
# Select relevant browser scripts from tests/web/package.json.
# Full suites and committed-assets comparison remain with their CI owners.
```

Replace the illustrative test filenames with the actual affected suites. Real
runtime checks require their declared runtime dependencies; report host-only
skips accurately. Keep source, state, services and ports isolated and clean up
owned temporary resources after evidence is retained.

### Find at the change what only the nightly would find

No pull-request check runs the readiness, browser and full Python lanes, so a
change can pass every required check and break tests that only those lanes
run. Within one day in December 2026 four releases in a row did: a client
selection (50 browser and readiness scripts), a rewritten test file that other
files import (two of six Python parts had no result, and 46 more cases failed),
and two changes of behavior that other test files assert (3 and 27 items).
Each was found hours later, and two repairs were overtaken by the next release.

The author of a change finds these with the four rules below. None of them is a
merge condition, and none adds an automatic lane run to a pull request or a
release.

1. **Every test file must import.** The Fast check collects every test file
   while its Python tests run (`pytest --collect-only`; no case runs). A file
   that pytest cannot import fails the required check, and the log names the
   file and the name that is missing. About half of the test files import a
   helper from another test file. Before you remove, rename or rewrite such a
   file, find its importers, here for `tests/test_example.py`:

   ```sh
   git grep -n -E '^(from|import) (tests\.)?test_example\b' tests/
   ```

2. **Run the tests that use what you changed, not only the tests you edited.**
   A test of another feature can assert the behavior that you change. Search
   `tests/` and `tests/web/` for the function, the record field or the visible
   text, and run the files that the search finds.

3. **Start the affected lane on the branch when a search cannot bound the
   change.** A client selection must account for all changed client inputs and
   their integrated journeys; a shared update, handoff or checkpoint rule may
   affect several features. Use focused checks when those consumers are known,
   and the relevant browser, readiness or Python lane when they are not.
   Start needed manual work while the change is reviewed. Broader lanes take
   15 to 25 minutes; they are a scoped investigation, not an automatic campaign
   for every backend change or a new per-release gate.

   ```sh
   gh workflow run browser-checks.yml --ref <branch>
   gh workflow run public-readiness.yml --ref <branch>
   gh workflow run python-checks.yml --ref <branch> -f suite=full
   gh run download <run id> -p 'nightly-verdict-*'
   ```

   Each `verdict.json` has `outcome` and `problems`. A problem absent from the
   latest nightly needs investigation; that difference alone does not prove
   the change caused it. Compare the original failure, relevant inputs and,
   when needed, the unchanged baseline. Repair an introduced regression in
   the change. Record independent debt with its evidence and an actionable
   reason, never just to turn the lane green.

4. **Demonstrate the repair before removing a known failure.** Reproduce the
   original failing condition where practical, then check the corrected path
   in the relevant hosted environment. For intermittent failures, use repeated
   observations or a controlled comparison that distinguishes a causal fix
   from chance; two green runs alone are not proof. Reuse applicable evidence
   when inputs are unchanged. `work-ux-visible-entry` passed one hosted run,
   lost its name in 0.141.1, and failed twice on that release; its later
   comparison reproduced the focus race and tested the explicit wait.

### Real filesystem-permission browser checks

`native-history-error-browser.mjs` and `standard-ux-storage-denial-browser.mjs`
require actual OS read/write refusal. Run their existing assertions as an
unprivileged fixture owner. On Linux, a root-owned disposable environment may
instead launch only the test process and descendants with `setpriv
--bounding-set=-dac_override,-dac_read_search
--inh-caps=-dac_override,-dac_read_search
--ambient-caps=-dac_override,-dac_read_search --no-new-privs --`.
Do not change the container's or shared service's privileges.

Before execution, prove that the exact child identity cannot read an owned
mode-000 file, then can restore its mode and read the unchanged bytes. Record
UID/GID, effective/permitted/bounding/ambient capabilities and `NoNewPrivs`.
Also prove that this identity can traverse and import the exact interpreter,
installed dependencies, browser binaries and evidence adapters. If a shared
dependency lives behind a private home, use task-owned byte-verified copies;
never broaden shared permissions. Keep source/package identities unchanged and
disable bytecode writes when reusing dependency directories.

A privileged read succeeding, a missing prerequisite or a startup error is not
permission-denial acceptance. Preserve those failed attempts separately. Retain
the ordinary browser assertions and strict process-owner cleanup result: both
cases must pass without residual-process retirement. This prerequisite applies
to local and CI owners; it does not add a universal release gate or establish
Windows/macOS permission behavior.

### Focused default-capability qualification

For changes to default composition, forwarding, desktop permissions or routing,
select these opt-in checks in an **owned isolated environment**. This is the
affected-feature check under the policy above, not a new universal CI/merge gate.
The ordinary broad workflow does not currently provision these prerequisites;
a skipped opt-in probe is not acceptance.

Prepare a noneditable candidate wheel and its pinned Python 3.13/Core/Foundation
runtime before testing. Record the wheel hash and dependency commits. Under
`UNIFIED_BEHAVIOR_REPOS`, retain checkouts named exactly as their repositories:
Foundation; bundles `context-intelligence`, `computer-use`, `routing-matrix`,
`imagegen`, `skills`, `modes`; modules `hooks-approval`, `loop-live`,
`loop-streaming`, `context-simple`, `tool-filesystem`, `tool-search`,
`tool-bash`, `tool-todo`. Install the packages declared by those manifests from
matching sources. The probe preflight lists missing agent-only declarations
rather than dropping agents or downloading dependencies.

Copy the candidate's `tests/` tree outside the application source checkout, then
run from another directory, with no provider credentials or host display:

```sh
export UNIFIED_RUNTIME_PYTHON=/opt/qualification/venv/bin/python
export UNIFIED_BEHAVIOR_REPOS=/opt/qualification/repos
export WARM_FOUNDATION_PATH="$UNIFIED_BEHAVIOR_REPOS/amplifier-foundation"
export WARM_ROUTING_PATH="$UNIFIED_BEHAVIOR_REPOS/amplifier-bundle-routing-matrix"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
"$UNIFIED_RUNTIME_PYTHON" -I -m pytest --import-mode=prepend \
  -p pytest_asyncio.plugin -p pytest_aiohttp.plugin -rA \
  /opt/qualification/tests/test_builtin_behaviors.py \
  /opt/qualification/tests/test_default_capability_policy.py \
  /opt/qualification/tests/test_default_behaviors_integration.py \
  /opt/qualification/tests/test_default_runtime_safety.py \
  /opt/qualification/tests/test_default_mount_runtime.py \
  /opt/qualification/tests/test_default_routing_runtime.py \
  /opt/qualification/tests/test_default_export_literals.py
```

The finite routing probe loads the installed upstream hook, so stage the
unchanged `routing/` resource directory at
`Path(hooks_module.__file__).parents[3] / "routing"` **inside that isolated
runtime only**, recording and verifying its source hashes. This fixture layout
is not production packaging evidence. The separate full-mount probe uses actual
Foundation source activation and `ComponentResolver`, retains every agent,
substitutes exact existing skill directories for offline Git transport, and
checks shipped matrix discovery and real export without a bundle-root override.

Retain named results, skips, package/source identities and the negative-control
failure evidence. The suite checks actual CI target selection, real ComputerTool
write denial with a fake backend, nested/resumed desktop ceilings, real
Core/DelegateTool routing with finite providers, and preparation/mount/export.
It does not qualify live accounts, provider transport, real host desktop input,
browser consent or all desktop platforms. Do not substitute this suite for those
boundaries when a change affects them.

GitHub's required **Fast release checks** runs on every PR in one runner allocation.
It shares checkout and tool/dependency preparation, then runs Python and frontend
tests concurrently through `integration_checks.py fast-check`. Either lane failing
fails the required check. While its tests run, the Python lane also collects
every test file (`collection_command`), and a file that pytest cannot import
fails the lane; a version-only preparation collects nothing. The collection
runs at the lowest priority, so that it takes only the processor time that the
tests of both lanes leave, and its output is printed after the tests. Each lane has its own output pipe, drained in bounded
chunks by the parent: Node's nonblocking pipe mode must not affect Python's
output. A lane's exit ends its output after the queued bytes are drained;
background descendants cannot keep the required check waiting for pipe closure.
Both lanes must settle before the asset build rewrites
the shared static output. Successful frontend output may be retained for diagnosis
when Python fails, but cannot qualify publication. There is no separately queued
summary job. Only superseded runs of the same PR are cancelled; manual runs remain
independent.
The Python lane keeps the release/handoff, script-installer, agent/reset and access
checks; the frontend lane keeps both unit suites, a fresh build and committed-asset
verification. Only the existing
release-only comparison can select the small identity/notes and asset/build smoke:
it must prove all three application versions agree and no dependency, build
metadata or executable source changed. It then avoids repeating unchanged
release/reporting-harness and access tests. Other PRs, manual runs and unknown
comparisons retain those checks and the full frontend suite. All paths rebuild
and compare committed assets; package/native/publication proof stays unchanged.
The unfiltered nightly/manual browser owner also runs the full frontend suite
once, using its already-required frontend dependencies.
Path-scoped contract workflows remain available for affected components. The
publication graph uses one read-only qualification runner for preparation, package,
frontend and native-runtime checks, then an isolated write-enabled publisher.
The publisher downloads the three original input artifacts together into separate
directories and verifies them before publication; it never shares the build job's
machine or write credentials. Artifact names and original-byte checks are unchanged.
Matching candidate/dependency receipts, fresh installed-wheel probing,
immutable tags, checksums and the short real-runtime regression suite still gate
publication. Exhaustive readiness belongs to nightly/manual verification, not PRs
or main pushes.

**Release smoke** starts after a successful publisher, including publishers using
`GITHUB_TOKEN`. It verifies that run's retained candidate and actual published
stable tag. The installed-package lane downloads both distributions, verifies
checksums, then installs and probes the wheel outside the source checkout. These
are the only automatic per-release checks after publication. Identity resolution
and installation share one read-only runner. Successful automatic smoke writes
its summary there and finishes; issue reporting gets a separate write-enabled
runner only for failures or explicit manual/nightly verification. Manual smoke
can resolve a previously reported smoke failure; broad and smoke failures remain
separate.

Nightly/manual broad lanes require the verified immutable release identity, not
successful installation. They can diagnose an install failure independently;
cancelled or unresolved runs stay skipped and unverified in the report.

**Nightly verification** freezes the latest actual published release and verifies
the latest successful canonical publisher's candidate/attempt against it. That
release is the stable published one with the highest version. It is not GitHub's
"latest" marker, which stays on the compatibility bridge while platforms are
delivered independently. A
historical rerun mismatch fails visibly and can be corrected by dispatching the
matching publisher explicitly; it never silently tests an older release or moving
main. All broad lanes receive the same verified immutable revision. Manual
`post-release.yml` dispatch defaults to smoke; `broad: true` explicitly requests
readiness, full Python, registered browsers and owned integrations as well.

Readiness retains its distinct browser and installed-media checks. Source-unit
Python coverage belongs to the full Python lane. Full frontend units belong to
the unfiltered browser lane; readiness does not repeat them. The [integration ownership
checklist](integration-coverage.md) assigns optional dependencies and rejects
unexpected skips. The short publication runtime group is not duplicated there.

Every item of the readiness, browser and full Python lanes has its own result,
and one failing item does not stop the items after it. After a lane's run,
`scripts/nightly_results.py` compares each result with
`tests/nightly-known-failures.json`:

- An unnamed assertion failure fails the lane unless its one diagnostic run
  completes and passes. That pair is **unstable**, never a clean pass.
- An item named under `fails` that passes is reported as recovered. Review and
  remove its stale debt entry; a warning and summary keep it visible, but recovery
  never fails the lane or triggers a rerun.
- An item named under `unstable` may pass or fail.
- Setup/teardown errors, timeouts, cleanup intervention, an item without a result,
  and a name that matches no item fail the lane, even with a named debt.

An unnamed readiness or browser failure can run once more for diagnosis, with
a fresh evidence folder (`scripts/nightly_second_run.py`). Both results remain
visible. A failed-then-passed pair is reported as unstable and needs investigation;
failed twice stays red. No result is rewritten and no debt entry is added
automatically. More than 20 unexpected failures do not run again.
The runner stops when cleanup is unresolved. No diagnostic rerun, later
readiness phase or remaining scenario starts on that same host; missing results
stay red. An error on a diagnostic run also stays red. The full Python lane has
no second run. These rules distinguish a named assertion debt from a usable
test environment; a debt never excuses setup, teardown or unresolved cleanup.

Each name has a reason. A name is a debt and not an acceptance: repair the test
or the product, and remove the name with evidence of that repair
([rule 4](#find-at-the-change-what-only-the-nightly-would-find)). The file is beside the
tests and not in a workflow because the nightly checks out a release: a release
is compared with the names of its own revision. A revision without the file
names nothing. The comparison is in the job summary and in `verdict.json` of the
lane's results.

The existing post-release report reads small verdict-only artifacts, without
downloading browser captures or Python logs. It names newly unstable and recovered
items and links the original verification run containing both results. A newly
unstable result keeps the existing per-release issue open (or creates that one
issue), without making the lane red or calling it passed. Recovered-only items
create no issue. Missing verdict detail remains visible as incomplete reporting.
On a partial rerun, the report uses each part's latest verdict for the same release;
other parts retain their original results. Package-smoke reports remain separate.

Readiness runs its scripts through the browser runner from two plans:
`tests/web/readiness-checks.json`, and after the package reinstall
`tests/web/readiness-after-install-checks.json`. Each script has its own
evidence folder. A revision without these plans has no script results, and its
readiness lane fails.

The full Python lane runs as six jobs. Each job runs one part of the test files:
`scripts/pytest_parts.py` gives a file its part from a hash of its path, so the
parts together collect exactly what one plain pytest run collects, and
`python scripts/pytest_parts.py 6 tests/<file>` prints the part of a file. A
test file that cannot be imported is one error with the file's module name
(`tests.test_example`), and the job runs the other files of its part
(`--continue-on-collection-errors`). A name cannot excuse that error. Each
job has a 90-minute limit and prints each test's identity as it
runs, so a timeout does not conceal failed or unfinished test identities.
It retains the verbose log and, when pytest completes, JUnit results. A partial
log or absent JUnit file is not a successful or complete suite.
The full-Python runner retains XML up to 8 MiB as `junit.xml`. Larger reports
use lossless `junit.xml.gz`, still capped at 8 MiB retained, with a streaming
validation pass capped at 32 MiB of source XML and a checked five-second scan
deadline. The 32 MiB scan budget accommodates the observed multi-megabyte
parameter identities plus ordinary suite cases without building a larger XML
tree. Unfinished XML tokens are bounded to 8 MiB plus one 64 KiB read; parser
attributes can temporarily occupy that bound. The receipt names the encoding,
file, retained hash and, for gzip, exact source bytes/hash. Compression omits
no identities, outcome elements or diagnostic content; it is not a summary
promoted to full JUnit. Declared counts must match observed structure through
valid EOF, with one allowance: the declared number of tests may be larger than
the number of testcase entries, because pytest counts every subtest there and
writes one entry for the test that holds them. The counts in the receipt are
the observed entries. Invalid, incomplete, over-budget or unsafe evidence never supplies
authoritative counts. Exit, interruption and cleanup still determine session
completion independently. The deadline is checked between bounded operations,
not hard preemption of filesystem/parser calls. These are finalization and
retention bounds, not limits on pytest's existing in-process XML construction
or pending-file growth. The verbose log retains its separate head/tail bound.

Extended browser checks use the explicit `tests/web/browser-checks.json`
plan, preserving distinct flags and modes. Scenarios run serially in separate
process groups, with a complete intended-coverage record written before execution.
A failed scenario remains failed while later independent scenarios run. The
runner retires only its owned process group and uniquely tagged descendants
(including detached Chromium processes) before proceeding; leaked processes
fail that scenario, and uncertain cleanup, cancellation or the bounded run budget
leaves the remainder explicitly unrun. The full plan runs as four jobs. A
scenario's part comes from a hash of its name (`name_part` in
`scripts/pytest_parts.py`), so a scenario keeps its part when others are added
or removed, and the parts together hold every scenario once. A fixed manual
selection runs as one job. Each job's run budget is 75 minutes, enough for
every scenario of a plan of 200 to start. Any unrun scenario fails the job. In
a fixed manual selection any failed scenario fails it too; in the full plan a
failed scenario fails it unless the known-failure file names that scenario.
Per-scenario logs, durations, commands, declared environment, source/tree,
plan/runner hashes and build-metadata digest are retained with the run/attempt.
These are observations for that exact source, not reusable release receipts.
Fixtures must continue owning their synthetic state and cleaning resources;
runner process cleanup does not authorize access to real/shared installations.
Each scenario records existing PID/start-time pairs and starts in a new process
session. Unchanged pre-existing processes are outside its inherited-token
ownership. An unreadable process is also outside that ownership only when fresh
identity checks prove it remains in a session led by a still-live, exact
prelaunch process; a scenario's descendants cannot join that session. A transient
environment-read denial may be observed again for the same PID, birth and account
within the existing cleanup deadline. Only ordinary ownership or exit evidence
settles it; persistent denial or a changed identity still stops cleanup. Neither
permission denial nor elapsed time proves that a process is safe to ignore.

Identical source-mode browser journeys have one background owner: extended
browser checks runs interim replies, draft reload, draft switch, activity feedback
and conversation navigation. Readiness does not repeat those five commands. Both
lanes check out the exact release, use Python 3.13 / Node 22, install the same
locked development dependencies and rebuild the frontend; these five invocations
have no distinct flags or environment. Their original assertions remain unchanged.

Other overlaps are retained for distinct setup: readiness runs feedback, message
outbox and canonical Work **after** reinstalling the package in its environment,
whereas the extended lane keeps its source environment. This is additional
package-install interaction coverage, not a claim of an isolated installed-wheel
probe (that has its own lane). Canonical Work explicitly selects multiprocess
Chromium there; its extended default is also multiprocess. Empty-host failure and
lost-response modes and the four session-health modes in the extended plan remain
separate because their arguments exercise different behavior. The full Python
lane owns source-unit coverage; readiness does not repeat its Python subsets.

Do not infer complete history from DOM Work-group counts. The reusable
`scripts/browser_dom_recorder.js` probe reports grouped headers and standalone
single-turn headers separately, excluding embedded turns inside expanded groups.
Schema 5 records the messages pane's canonical `data-session-id` separately from
optimistic navigation selection. Content milestones require that exact target
identity; an unpinned chat can therefore qualify after its workspace list
unmounts, without requiring a selected sidebar row. Older bundles without the
pane marker leave those milestones unqualified, and an old pane never qualifies
merely because its navigation/header changed.
Its minimum-header and settled-DOM milestones are visibility observations only.
Canonical turn/event completeness needs an explicit source oracle; regrouping
can raise or lower header counts without adding or losing work. Historical
captures made with older counting semantics must retain that limitation.

The reporting job writes a run summary and opens or updates one tracked issue per
release and scope (smoke or broad) when any expected lane fails, is cancelled, is skipped or is missing.
A successful rerun closes its existing failure issue; green releases create no
issue. Test jobs have read-only repository access; only the isolated reporting
job can write issues. A failure does not withdraw the release, change its bytes,
replay work or modify installed hosts. Investigate it and ship a corrective release
when needed. Published and exhaustively verified remain distinct states.

Publication plus installed-package smoke is the routine handoff. Broad suites
belong to the nightly/manual owner, without per-release model polling. Follow up
on actionable failures, combining corrections with the next release when
appropriate; urgent regressions still warrant prompt attention. Reusing evidence
requires matching tested inputs; affected checks rerun when those inputs change.
The frontend lane implements the exact-input reuse described below; other passing
runs are not blanket waivers for a later candidate.

The broad suites also remain manually runnable. Changing this policy requires an
explicit decision and an update to this document, tests and repository rules.
The repository's dedicated required-check ruleset names **Fast release checks**;
other review, deletion and history protections remain separate and unchanged.

## Execution and identity

The publication workflow's `prepare` job selects the immutable merged application commit,
resolves current host dependencies once, and records their exact requirements.
Package, frontend and runtime checks share this read-only runner and host graph,
retaining separate candidate-bound receipts. Package bytes are built and recorded
before native checks prepare their separate environment; later source or dependency
changes still fail receipt verification. The isolated publication job requires
qualification to succeed and checks all three receipts plus the original
wheel/source/checksum bytes before immutable-tag publication. Build/test code
never receives repository-write credentials.

Qualification tools come from the workflow revision, copied before selecting a
historical application commit. They are transferred as an artifact within this
run. Package/native qualification and candidate receipts remain fresh.

The `windows-consumer` job installs the built wheel in a new Windows environment
without pins. So each branch requirement takes the head of that moment, after the
host graph and the runtime checks resolved it. That installation becomes the plan
that the setup file carries. Before publication, `release_qualification.py
verify-consumer` compares each row of the plan except the app. When the plan or
the host graph has the component from Git, it must be the same commit of the same
repository and subdirectory in the plan, in the host graph and in the runtime
graph. On a difference the run stops before it publishes. The message has one
line for each difference. A line names the component, the graph that differs
and each commit that the tool knows.

When a branch moved during the run, run all jobs again. A new run resolves all
three again. A re-run of only the failed jobs does not run the jobs that
succeeded, so it resolves nothing again. A new run does not help in three cases. The wheel requires an exact commit that the run's checks
did not use. The Windows installation has a Git component that the host graph
does not have. The runtime project does not install a Git component of the wheel
from Git. Each of these needs a change of what a release run qualifies. Registry
versions are not compared. No step of a release run starts the app that the
`windows-consumer` job installed.

The frontend lane may reuse an immutable artifact from successful **Fast release
checks** for the same-repository PR whose merge commit is this publishing main
commit. Reuse binds the entire tracked Git tree (a conservative superset of
frontend code, tests, scripts, lockfiles, version and build configuration), the
actual committed-assets digest, exact Node/npm, OS/architecture and runner image
family. Hosted-image patch versions are recorded separately for both runs but do
not invalidate frontend-only proof reuse; native build/cache identity is unchanged.
GitHub's
run, attempt, PR association, tested merge commit/tree, job/step success and
artifact archive digest are independently checked; the qualifying workflow and
proof helper and release-only classifier must match the release checkout. A green
check name or a JSON claim
of success alone is insufficient. The proof is emitted only after both test lanes,
build and committed-assets verification in the shared Fast job, then retained
seven days. Reuse requires that exact job and its dependency/check/build steps to
have succeeded in the selected attempt; an uploaded frontend proof cannot qualify
a failed or still running workflow. It records `full` or
`release-smoke` explicitly; publisher reuse preserves that scope and never claims
full units ran for a version-only preparation.

When GitHub explicitly returns an empty run PR-association list, the verifier may
confirm the exact run-head commit's associated PR instead. That independently
returned PR must match the merged PR, selected main merge commit, repository,
head and base commits, and main branch. Missing, malformed, or conflicting run
associations do not use this fallback. All other proof checks still apply; the
additional request shares the same lookup budget. Rejection diagnostics contain
only fixed reason codes and bounded counts, never raw API or exception text.

Lookup has a 20-second network budget and small archive/JSON limits. Missing,
expired, changed, fork, tampered or unrecognized proofs run the ordinary frontend
installation, tests, build and assets comparison. Historical release selections
always use that fallback. Backend-only changes can also cause a conservative
whole-tree mismatch; avoiding duplicated work never takes priority over exact
evidence. The frontend lane still issues a fresh receipt for the current release
candidate and retains a separate artifact stating whether and which proof was
reused. Broad coverage remains in the nightly/manual owner.

The runtime checks use the declared loop-live source and current recipe source.
They resolve a new runtime lock with refresh and upgrade before any build-cache
lookup. Test dependencies, including tool-delegate, are part of this lock.
The cache key includes the lock and project digests, loop-live commit, OS/image,
architecture, Python version/ABI, uv, Rust/C toolchain, Maturin version, and hashes
of relevant build flags. The recorded Maturin version also constrains isolated
builds. The exact cache key keeps that complete identity. A partial Actions cache
restore is restricted to the same OS/image, architecture, Python/ABI, toolchain
and build flags. It restores uv build material only; uv still validates each
package against the freshly resolved lock with `uv sync --locked`. There is no
standing main-branch pin. A later candidate resolves moving sources again.

An editable app-version or source change therefore does not discard otherwise
reusable dependency builds, but it still changes the exact cache and qualification
identities. No prior graph or qualification receipt is reused. Successful builds
are saved before runtime tests so that a test failure does not force a repeat
compilation. Cache contents are pruned with uv's CI policy, retaining source-built wheels. Runtime
graph and source identities are checked again after tests. The private loop-live
package is explicitly removed from this job's cache before saving it; access to
the dedicated-key checkout does not grant other cache readers its package build.

After the ordinary worker startup probes, the surface/recipe suite and the
goal/peer suite run concurrently against that same frozen runtime. Each owns
its temporary files, pytest cache, JUnit and traces. Both groups settle, and each
must pass its existing no-skip validator, before the unchanged-graph receipt can
be written. Cancellation settles the same owned process groups used by Fast;
an existing output directory is refused rather than accepting an older report.
Historical publication retains this scheduler from the workflow revision while
using tests and validators from the explicitly selected source.

For [0.141.47](https://github.com/microsoft/amplifier-unified/actions/runs/47291274919),
those two sequential groups took **29s** and **23s** within a **122s** preparation
job. Their overlap can save at most **23s** at that workload; a later ordinary
publication must measure the actual result. This alone does not meet the
five-minute target: 0.141.47 took **11m44.2s** through package smoke and **20m13.9s**
through all six targets and final channel readback. Its required Fast job took
**251s**, including **194.85s** for 2,870 Python cases; frontend tests and complete
test collection already ran alongside those cases. No checks are removed here.

## Coverage map

| Boundary | Coverage owner |
|---|---|
| Full pytest suite | Affected local checks, explicit manual and nightly workflows |
| Distribution verification, isolated wheel install and import/assets/login probe | Package |
| npm tests, frontend build and committed-assets comparison | Frontend |
| Browser scenarios and their conditional file guards | Affected local checks, explicit manual and nightly workflows |
| Real Core/loop-live surface, child, component and cache tests | Runtime |
| Immutable tag/asset checks and publication | Release, after all jobs |

In the manual workflow, the active-client performance check runs once; independent live-client behavior
is checked separately. All four session-health invocations remain, including context-limit and context-limit with an active
worker. Browser fixtures retain their serial ordering within an isolated runner;
fixed-port fixtures and performance checks do not compete with other lanes.

Artifacts explicitly enumerate tools, dependency records, lock/build identities,
qualification receipts and distributions. No service home, environment directory,
Git config, SSH key, or general environment-variable dump is uploaded. Build
flags are represented by hashes, not their potentially private values. Only the
publication job has repository write permission; the existing dedicated read-only
loop-live key is confined to its checkout step.

## Release mechanism checks

Regression tests reject changed app commits, dependency records, mixed lane
receipts, altered wheel bytes and changed worker graphs. Cache tests require
exact-key invalidation when sources, ABI, architecture, toolchain or build flags
change, and forbid partial restore across platform/Python/toolchain/flag families.
Workflow tests require independent lanes, fresh resolution before cache selection,
and all matching receipts before publication. Actionlint validates the workflow.

For an explicitly needed publication-mechanism investigation, manual dispatch can
select an already published tag's full original merged commit SHA. Qualification
executes while the publisher leaves that tag and its published assets unchanged.
A newer main commit with an already released package version is rejected at
planning. This guard does not exercise downstream jobs. Routine releases use their
own coordinated version and automatic publication, not a second diagnostic dispatch.

The narrow frontend proof reuse described above does not promote an entire
previous release candidate. Reusing package/native qualification or shared
prebuilt wheels remains a separate proposal.

## Published Core binaries

The app host, worker project and Work acceptance project require
`amplifier-core>=2.0.2` from PyPI. This is a minimum supported release, not a
standing exact-version pin. App-owned declarations do not override Core with Git. The uv
`no-build-package` policy forbids compiling Core; other source dependencies can
still build. The worker uses the same explicit public index as the host so an
outdated local mirror cannot silently keep it on an older Core release.

An existing worker's old app-owned Core Git-main default migrates only in a new
qualified environment generation. Its previous base manifest must prove that
default, and the installed source must match it. Forks, fixed refs and edited or
local sources are preserved; they are never treated as that default. Existing
locks and rollback receipts are unchanged. Installed-source augmentation must
not reintroduce the retired app-owned Core Git override.

The release's fresh source resolution, exact cache key and frozen runtime graph
checks remain intact. Rust/Maturin identity and build constraints remain because
other moving-source packages may require native builds. A Core policy/lock
change changes the cache key; no old Git-Core cache can make the registry
selection sticky. Core wheel metadata and its native extension hash are part of
the runtime receipt, and qualification fails if amplifier-app-cli is installed.
No CLI companion is needed by Unified's runtime qualification.

To independently qualify a dependency change on both Linux architectures, run
the existing **Python checks (on demand)** workflow on the reviewed branch with
`core_wheels=true`. Its default remains the full Python suite. The Core mode
runs focused migration/receipt tests and all 24 real runtime checks unchanged
on Linux x86_64 and aarch64, using fresh moving-source resolution and published
Core wheels. It records the tested app revision, full lock, resolved source
identities, installed graph, wheel tags and native binary hashes. It has read-only
repository permissions, no publisher, and no production app access. The private
loop-live key remains confined to explicitly dispatched qualification; automatic
PR jobs do not receive it. macOS and Windows require separate platform evidence.
