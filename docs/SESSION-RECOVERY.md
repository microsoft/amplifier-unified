# Conversation diagnosis and recovery

`session.inspect {id}` returns the app and runtime IDs, workspace, bundle, current status and a bounded, classified failure. Provider failures are captured at the public provider boundary before loop-live replaces the exception with its no-replay wrapper. Raw SDK requests, exception bodies and credentials are not copied into diagnostics. Older conversations can be diagnosed from their own saved provider error events; a missing cause stays explicitly unknown.

`session.recover {id}` creates an idle independent root conversation. It retains readable user/assistant history, voice references, artifact references and configuration. Native tool calls/results become labelled historical text, and image/provider-specific blocks are excluded from the new model context. The original transcript and UI history remain untouched. Goals, approvals, jobs and ownership are not inherited. No message is sent and no tool work is replayed. Computer-use safety stops remain in effect. Reattach images needed for future work.

Both actions are shared by the UI and agent action surface. Details and copyable IDs remain available under the conversation settings after an error notice is dismissed. Recovery is disabled while work or configuration changes are active.

## Model changes and context-preparation failures

The chat notice and Details & reporting use `failure.summary` and `guidance`.
Unified keeps context failure codes only when they match `[a-z_]{1,80}`. It never
uses an exception message as the explanation. Known codes have fixed guidance;
an unknown fixed code stays in diagnostics with a request to share those details.

Some loop versions omit newer context codes from `generation.failed`. Unified
can supplement the saved failure from the real immediate exception, bound to the
same failed generation and input IDs. It does not rewrite the native event,
infer a cause for older saved failures, or promote a different handled error.
Stop and stale-generation checks still apply.

`model_transition_required` means the selected model needs history preparation
that the participating host did not admit. To continue with the previous model,
the notice advises selecting that model and connection, then sending a new
message. Trying the new model again may rebuild history and use extra model
calls. It is not a promise that the next send will work or begin a rebuild.
If it fails again, copy the chat diagnostics from Details & reporting and
report the problem. Do not delete the checkpoint or reset a preparation record.

The exact-count transition path and the uncounted ordinary path are different:
the pinned streaming loop invokes `context.measured_request_view` only when the
provider advertises an exact counter. The pinned context module invokes the
host's journaled transition entry there, but not from `context.request_retention`.
An uncounted warm model change with an older checkpoint that cannot be safely
carried can therefore still refuse. Handling that route requires coordinated
context/loop support, not a synthetic exact count or removal of the host's paid
call guards. This diagnostic change does not claim to repair that limitation.

Offline tests use the real runtime manager and worker subprocesses with
synthetic model replies. At the failure notice, a send can still reach the
closing worker and be refused. After that process exits, a fresh send starts a
new worker. The tested history then completes with 12 summary calls and one
foreground reply. Saving and reopening the app state, or retiring the source
worker before the change, also retains the chosen target and admits only the
new input. These results do not promise success for a different history.

With a Context module that registers `context.summary_journal.version`, an
uncounted cold rebuild saves each summary reservation and validated result in
the existing recovery journal. Confirmed note pieces are reused locally for free.
Their identity binds the exact piece text, canonical source records, partition,
instructions, previous note, options and selected connection. Journaled source is
rendered canonically before partitioning, so JSON key order is not new work.
Its request text can differ from the old rendering; no-journal text is unchanged.

A reserved request without a confirmed result stops that message. Nothing sends
it again without a new ordinary message from the person. That new message may
buy one more attempt of the unknown call; the service may count both attempts.
The allowance is per admitted message (16 new summary calls by default), not a
lifetime cap on the rebuild. Free cached pieces do not consume it. A worker
change for the same input ID does not renew the allowance or retry an unknown
request. Unknown saves use the same rule. A message that was admitted before
never gets a second allowance, also after other saved work replaced its record:
it gets `uncounted_rebuild_changed`, and a new message is needed.
If the saved admissions of an earlier rebuild cannot be read (a damaged or
hand-edited journal row), no message buys summary calls for the new model in
that chat: unreadable accounting refuses. The previous model and connection
still work.

The notices `uncounted_rebuild_unknown`, `uncounted_rebuild_save_unconfirmed`
and `uncounted_rebuild_paused` name that next message and its possible cost.
`uncounted_rebuild_unknown` is also raised for an answer that was cut at the
output limit or had no text; a new message then pays for that call again.
Incompatible source, model, connection, policy or journal-version work stays
on disk but is set aside on a new message. A fresh rebuild then starts from the
accepted source. Saved work for another model never fences the chat: a change
to a connection with an exact size counter works as it did before this journal.
Selecting the previous model and connection restores use of
its old summary without replacement summary calls. No file deletion is needed.
A change back to the previous model and then to the new model again sets the
saved work aside and pays the whole rebuild again. Set-aside work is kept
without a size limit: each such model change adds one row to the journal.
An ordinary chat with no model change does not read this journal here, so a
journal file that cannot be read does not stop it.
The source is not replaced by partial target work. Final target installation and
warm transition admission remain separate work; this is not an automatic restart.
Without the callback, the earlier unjournaled behavior remains unchanged.
Accepted Context `1626d548` can refuse to resume saved journal pieces in the same
context manager after interruption (`summary_progress_incompatible`); Unified closes the
worker for these stops, but a host that keeps it needs the canonical `old_source`
resume fix before memo step 3 can use that path.

`summary_work_paused` still has two distinct meanings outside this new journal.
The loop's notice reports this
attempt's limit of model calls. The original history and saved summary are kept,
but some new summary work may need to be done again. A larger synthetic
uncounted rebuild reached the default limit of 16 summary calls with no
foreground reply and no saved transition record. The limit does not guarantee
that a later attempt can finish. Copy the chat diagnostics from Details &
reporting and report the problem before trying again.

The host's distinct `ContextRecoveryError` reports a saved native transition
with an unconfirmed call and an offered continuation, even before the limit is
used. Its notice still says “Review preparation”; that control checks the
current offer before the person can approve more calls. These text changes do
not repair the model change itself or grant more calls.

The pinned live loop ends execution after a failed manager turn, including a
context-preparation refusal. Unified preserves the cause and closes that worker;
the next message can need a cold start. This change does not restart the loop,
reuse its closed runtime, or automatically send the failed input again.

## Bundle ID casing and legacy Work chats

New standalone bundle registrations use lowercase IDs with dashes, separate from
display labels such as **Work**. For a bare registered ID, an exact match wins;
a unique case-insensitive match is accepted when there is no exact registration
or local bundle. Ambiguous matches require an exact ID. Paths, URLs and existing
custom aliases are not rewritten.

`maintenance.canonicalizeBundleReferences {apply:false}` previews the explicit
legacy `Work` → `work` repair. `{apply:true}` changes only root-chat bundle
metadata and its Unified view, without mounting workers, sending messages,
replacing instructions or resetting model choices, controls or customizations.
Archived, unopened and zero-turn roots are included. Active writers are deferred;
missing/corrupt metadata, local bundles and conflicting aliases are reported
instead of silently substituted. Inspect `maintenance.bundleReferences` for
per-session outcomes; partial application is not completion. An interrupted
repair can be explicitly repeated to reconcile already-canonical metadata.

Preparation failures before a worker exists now settle runtime-controls startup
as an error, retain a private startup receipt, and classify bundle-resolution
failures with actionable guidance. Background preparation records `unavailable`
without changing a previous turn's failure or replaying its input.

## Context Intelligence library assessment

Reviewed Microsoft `amplifier-bundle-context-intelligence` at `9d9759d6357ffc99fdbfb9e040136996b6c4ca9c`:

- `context_intelligence.read_native_transcript(CaptureLocator, TranscriptRequest)` reads bounded, lossless pages of captured prompt/response text, with explicit partial/error states. Use it for recovering conversation text when the canonical transcript is missing; do not implement another parser for those events.
- `extract_transcript`, `extract_events`, `extract_metadata`, and `discover_sessions` reconstruct session history from a configured CI server. They need server access and captured content. Reconstruction must remain a separate explicit operation with source/completeness evidence.
- `context-intelligence-recover` durably delivers native captures that have not reached a configured server. It repairs telemetry delivery, not a model's conversation context.

The reported Spark failure has an intact canonical transcript. CI's local reader was exercised against a private capture copy: it returned five captured conversational messages, while the canonical context had 65 rows including tool exchanges. Reconstructing or re-uploading those records would not repair a provider that encodes a computer-tool halt message as image bytes. Unified therefore uses Foundation's existing `SessionHistoryStore` for this recovery copy, retains the original evidence, and supplies only the host-specific portable-context policy. No CI networking or telemetry replay is triggered by inspection or recovery.

## Known limit

This change makes failed sessions diagnosable and provides a safe continuation path. It does not change the OpenAI provider's native computer-result encoder. That encoder must separately reject non-image strings and preserve safety-stop/error semantics without manufacturing a screenshot. A new computer failure can therefore still stop a future turn until the provider/computer-use integration is corrected.

## Update source warnings

Unregistered bundle names on unselected imported history appear under older conversation settings, with workspace, native session ID and an Open conversation action. They do not raise an application configuration error or disable cached-source updates. A current selected conversation, enabled app bundle, module source or unreadable settings file still produces an actionable warning. All original bundle choices and transcripts are kept.
