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
This runtime change supplies no fresh installer, adoption operation, Windows setup
integration, native release assets or additional platform acceptance.
