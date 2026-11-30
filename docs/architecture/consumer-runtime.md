# Runtime updates for an existing complete installation

An existing POSIX installation can select a complete application payload through
the ordinary [update owner](../UPDATES.md). Its native installer remains the owner
of the completed installation record, stable bootstrap and launcher. The runtime
reads those records; it does not repeat setup or adoption. This boundary supports
an upgrade from an already installed bootstrap without moving the person's data.

[`consumer_installation`](../../amplifier_web/consumer_installation.py) verifies
the completed record, exact launcher bytes, bootstrap identity and initial
qualification. When the installation uses external home, shared, ownership or
workspace folders, their saved adoption identity must still match. A changed or
incomplete binding stops the operation. The existing data roots, TLS identity,
history, queued input and Stop state remain with their current owners.

The selected release binds the archive and manifest digests, application version,
source revision and platform. [`consumer_bundles`](../../amplifier_web/consumer_bundles.py)
checks the full inventory before staging. [`consumer_runtime`](../../amplifier_web/consumer_runtime.py)
binds each packaged source to its exact commit and selected wheel. The private
interpreter and source policy prepare included profiles without fetching sources,
building packages or installing dependencies. Incomplete or changed payloads fail
closed; they do not trigger a replacement download during worker preparation.
Manifest coverage alone does not establish that a profile has passed a real chat.

Independently selected component generations keep their existing preparation and
qualification. Custom profiles, extension sources and edited session configuration
also keep the ordinary runtime owner. Provider model settings alone do not require
another dependency environment. Optional features come from the selected payload's
declaration and use the current public feature names.

[`consumer_updates`](../../amplifier_web/consumer_updates.py) qualifies a candidate's
installed package, worker imports and exact component graph. Staging publishes no
active pointer. [`application_generations`](../../amplifier_web/application_generations.py)
owns promotion and launcher handoff; the existing updater owns idle admission,
restart and failure recovery. A failed replacement restores only the verified
previous target and retains the failure outcome. Returning to a legacy generation
clears inherited consumer selection. Subprocess probes and packaged workers use
`-B` to avoid writing bytecode into the immutable payload.

The source regressions run in the existing Linux job of
[`update-states.yml`](../../.github/workflows/update-states.yml). They cover payload
validation, installed-record readback, worker selection, handoff and update
recovery with synthetic state. They do not establish a live macOS upgrade. That
requires the exact retained bootstrap and newly built payload, with observed
service health, served assets, worker behavior and preserved installation identity.
This runtime change supplies no fresh installer, adoption operation or Windows
setup integration. Native acceptance remains attached to the exact produced payload.


## Release the original update payload

The ordinary publisher owns the complete immutable release. A source that declares
`tool.amplifier.release.native_delivery = true` cannot publish without every
`native_targets` payload. Automatic publication waits for an explicit successful
producer selection; it cannot publish a wheel-only version and append Mac assets
later. Existing installations require both the canonical ZIP and manifest digests
in the initial `SHA256SUMS`.

Dispatch `release.yml` at the exact accepted source with `prepare_only: true` to
produce the original `release-distributions` and `host-source-resolution` artifacts.
This path runs ordinary package, frontend and runtime checks but creates no release
or tag. The native producer takes those original artifacts, freezes its Work/source
inputs once, and builds and signs the final update ZIP. Producer code may have its
own exact source; its `producer-inputs.json` must bind the packaged application's
source, original wheel, host graph, worker declaration, frozen sources and seed lock.
The signing owner must retain final-archive notarization and its actual network-blocked
first-chat result. These facts are distinct from the publisher's broader runtime suite.

The final `release.yml` dispatch supplies `consumer_selection` with `schemaVersion: 1`,
`kind: "runtime-update"`, application `version` and `source`, an `application`
`{runId, source, attempt}`, and `hosts` rows `{target, host, signedHost}`. The latter
run selections have the same three identity fields. The update handoff consumes
only successful allowlisted original artifacts; it does not build or sign anything.
The Mac `signedHost` is from `signed-host-candidate.yml`, not a fresh setup producer.

Preparation reuses the exact original wheel, source archive and host-resolution
files; it installs and verifies those recorded host dependencies without refreshing
them. These same recorded selections constrain shared dependencies in the runtime
qualification and Windows installation without adding Linux-only packages there.
Runtime-only dependencies retain their separately recorded graph. After the ordinary
three-file package receipt is verified, the release job
adds the signed original payload and its finite input/signing evidence. The normal
publisher revalidates that handoff and appends native hashes after recreating the
package checksum base, before any tag or publication mutation. The existing Windows
consumer path and previous-updater package checks remain in the same workflow.

A published update is not proof that an existing Mac has adopted it. Installed
acceptance still uses the retained bootstrap and ordinary safe update owner, then
checks the original data identity, health, served assets and a real chat operation.
