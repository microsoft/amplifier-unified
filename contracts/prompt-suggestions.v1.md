# App-level prompt suggestions — v1

Owner: Unified host; consumers: bundled clients. This opt-in utility is separate
from every conversation participant and execution runtime.

## Behavior

- Chat & input presents one everyday **Suggested messages** setting for the
  installation owner, initially off. It applies after an immediate save
  acknowledgement, without a separate Save button, and syncs to that owner's
  other clients on the same host. Reloads, new client attachments, later
  sign-ins and host restarts read the same saved setting. This is not a
  browser-only choice or cross-host/cloud account federation.
  Host availability and saved model configuration remain separate prerequisites.
  If the host is ready, turning this preference on needs no repeated setup.
  If setup is missing or host availability is disabled, the same entry offers
  one staged setup with **Save and enable**, not two competing enable controls.
  A failed save does not turn on suggestions or imply readiness. A confirmed
  Off stops new suggestion work and withdraws pending assistance across clients.
  During a failed/disconnected Off save, the initiating client may immediately
  hide/suspend locally for safety, but must say the synced setting was not saved
  rather than claim other clients or future visits are off.
- The everyday entry shows actual readiness, the saved connection/model summary
  and a plain privacy/cost explanation outside Advanced: bounded conversation
  text is sent to that selected connection; unsent drafts and private agent
  context are excluded; requests may incur provider charges. Disabled, missing
  selection, unavailable provider and failed requests do not hide behind a
  misleading on/ready state. Composing always remains available.
- **Advanced prompt suggestions** is one destination, linked from Chat & input
  and from Advanced's AI group. The everyday Settings landing is not a raw
  prompt editor. Advanced contains saved connection/model/optional effort
  and deeper prompt customization; it adds no transcript sharing selector,
  generation button, speculative Smart context/summarization, or new
  budget/cache controls. A custom prompt has a visible active indicator.
  Editing or Reset to default stages that exact text for the existing Save
  operation; neither action silently changes the saved prompt. Leaving without
  saving does not apply staged instructions.
- App-global configuration selects an enabled saved connection, explicit model
  and optional reasoning effort. Effort `null` means the provider's own default:
  neither a chat selection nor saved connection reasoning/thinking overrides
  are silently inherited. Explicit effort uses the portable `reasoning_effort`
  request field and ordinary provider call option, not a host model-name map.
  No selection, ambient credential, chat model, routing role or provider failure
  authorizes a fallback. Saving does not start a conversation or make a model call.
  Suggestion choices, validation and readiness use the ordinary configured
  chat-provider inventory, not the broader Settings account roster. Dedicated
  decision-only accounts stay with their decision owner, even when their public
  alias matches a chat account. An obsolete saved suggestion selection with no
  eligible ordinary provider remains unavailable (`missing_selection`) without
  changing the saved account, enabling chat or routing through a decision backend.
- An interested browser may request after a new completed assistant display tail
  becomes idle, or when visiting/refocusing an eligible displayed chat with an
  empty composer, including external and shared multi-agent conversations.
  Client interest/visibility owns those triggers; the host proves cookie-backed
  selected-chat authority, not the document's physical visibility. Reconnect and
  status reads never start inference. Request/source deduplication still forbids
  replay of a prior attempt merely because a chat is revisited. Confirmed enable
  followed by closing Settings reconciles the current eligible chat immediately;
  an assistant source predating enable is not itself ineligible. The same
  reconciliation runs when selected old history becomes ready, on focus and on
  reconnect. Only the current interested chat creates demand, not a history-wide
  backfill. Saved On remains separate from request status: pending has a quiet
  composer loading indication, EMPTY means no suggestion this time, and failed,
  unsupported or unavailable prior attempts have content-free feedback rather
  than misleading silence. Ordinary composing remains
  available when the utility is disabled, busy, unsupported or unsuccessful.
  The existing update owner also fences utility admission while draining,
  replacing or releasing saved input, including final transport grants and
  cached-result reads. A newer queued, failed or unconfirmed saved input after
  the last completed public assistant fences that older tail even though the
  input is excluded from the utility prompt. This uses the same bounded suffix,
  not a new history scan, delivery owner or retry permission.
- A fresh request deferred before provider dispatch reports its finite readiness
  reason and `dispatchState: not_started`. This is different from an unsupported
  connection/model or an attempted completion. The interested client may make
  one new request after a relevant conversation/history/update-readiness transition,
  with the same explicit account/model and fresh ordinary admission. Rerenders,
  focus, navigation and timers alone do not grant a retry. Stop and withdrawal
  still revoke interest. Another positive deferral waits for another relevant
  transition; each positive receipt can be consumed once and unchanged state
  never creates a retry loop. Retention
  expiry does not turn positive no-dispatch proof into an unknown model outcome.
  The client keeps bounded private receipts and always re-enters current
  authentication, selected-chat and configuration admission. Paid claims, provider
  failures, timeouts, unknown outcomes and historical hash-only records never
  acquire this proof or have their deduplication records removed. Finite status,
  reason and dispatch stage may use existing metadata diagnostics, without
  transcript, prompt, provider response or credentials.
- The host obtains its own authorized display transcript. It never accepts
  transcript text, native model context, private files, system/developer blocks,
  reasoning, tool payloads, recovery/service inputs or unsent drafts from a client.
  The provider receives only chronological human/assistant text, with fixed role
  labels, no speaker identifiers, markup added by the host, or source metadata.
  `inputActor.kind` is human, agent, system or unknown from canonical saved
  provenance; role=user alone never establishes a human. ACP/shared accepted
  conversation inputs do not require native generation receipts. Native inputs
  retain their own progress checks, exact peer receipt attribution and public
  voice-input projection: spoken requests do not include reference-history envelopes.
- Automatically fit recent complete messages to an estimated input budget up to
  about 100,000 tokens. Only cached metadata for the exact selected account and
  model may increase the conservative unknown-model budget. Smaller windows and
  input limits reduce the budget with room for instructions, framing and output.
  This is an estimate, not a tokenizer, cost guarantee or discovery request.
  Keep the latest usable whole reply with a human exchange; do not clip it,
  replace an oversized usable reply with older text, summarize, or jump across unvalidated gaps. An
  omitted older prefix is not itself a failure. Peer inputs and replies known to
  answer only nonhuman inputs are excluded, as are private/control envelopes
  and encoded media. If there is no usable exchange, or it cannot fit, return
  `empty` (`no_usable_exchange`) without contacting a provider. A settled
  nonhuman continuation may be excluded while using the latest verified human
  exchange; do not cross newer human, unattributed, or unsettled input.
  The true visible tail still fences the result, even if excluded from inference.
  `busy` with `input_not_settled` is temporary; `unsupported` with
  `transcript_unavailable` describes unreadable history, not a provider failure.
  Internal/worker/scheduled-only sources and update-activation pauses are ineligible.
- One tool-free utility `provider.complete` call uses the selected account/model,
  requests 512 output tokens and is subject to a 15-second overall host deadline
  including preparation. The provider owns its actual thinking/output budget:
  some implementations may raise it for reasoning effort. The host request is
  not an attested provider-output or billing cap. Higher reasoning effort can
  increase tokens and cost; the host adds no automatic budget scaling.
  The standard isolated provider-probe constructor is reused, not a second SDK
  route, orchestrator, native cursor, context module or conversation worker.
  Installed providers only: no request-time installation or `Bundle.prepare`.
  Custom source selections without a qualified installed utility binding return
  unsupported rather than loading another implementation.
  A saved branch such as `@main` may match its qualified exact installed commit
  only when the recorded source policy and its provenance agree on repository,
  ref, subdirectory and that installed revision, with the frozen manifest bound
  to the same install. Shared-build commit markers are not branch policy.
  Missing preparation reports `runtime_not_prepared`; mismatched/unproven source
  evidence reports `qualified_source_mismatch`, without Git discovery, receipt
  rewriting, preparation or fallback.
- Utility-local provider configuration disables `max_retries`, overload fallback
  and refusal fallback. Opaque `extra_request_params`, `extra_body` and `raw`
  overrides are stripped for this isolated utility only, without changing saved
  connection credentials, endpoint or transport headers. Provider/SDK-specific
  one-wire-attempt enforcement still requires qualification of that installed
  implementation; arbitrary third-party providers are not attested by this host.
  No host repair, retry or fallback call
  occurs after malformed, empty, cancelled, timed-out or uncertain output.
- Model output is exactly `{"suggestion": string|null}`. A string is nonempty,
  single-line, at most 240 Unicode code points, without controls or surrounding
  whitespace. Additional/duplicate fields, Markdown wrappers, malformed JSON and
  tool/action/unknown blocks are rejected, not repaired. Known private
  thinking/redacted-thinking/reasoning blocks are ignored without reading or
  projecting their payload; strict parsing still applies to the public text,
  and reasoning-only responses are unavailable output, not invented text.
- The saved prompt is literal instruction text (no format substitutions), defaults
  to the original suggestion instruction, and must be nonblank and at most 16 KiB
  of UTF-8, allowing newlines/tabs but not other control characters or invalid
  Unicode surrogates. A separate fixed output/privacy/no-tools contract follows it in the
  system message. Editing instructions grants no tools, hidden context, recipient
  change or send authority; strict parsing, the host's 512-token output request
  and 15-second deadline remain unchanged. Provider-owned reasoning may require
  more tokens than requested; no bounded-billing or universal output-cap promise,
  host budget increase, repair call or fallback is implied.

## Synced owner setting and host configuration

The existing app `settings` record is the canonical preference owner, persisted
in the installation's private SQLite database and published to connected clients.
`settings.suggestedMessages` is one boolean, default false. There is no separate
browser storage value or fallback. Old local/session-storage On choices must
not silently opt in the synced owner; no browser preference migration occurs.
Absent, malformed or not-yet-loaded state is treated as off.
`settings.suggestedMessagesRevision` is a nonnegative integer, initially zero,
which advances for every explicit saved choice, including Off when already off.

Today's host authenticates one installation owner. Sync means that owner's
clients and sign-ins using the same installation/data root, not individual
members of a hypothetical multi-user host or independent hosts. A different app
data root has its own preference. No new principal registry, account federation,
cookie claim, auth scope or multi-user ACL is introduced. Existing authentication
and action/configuration authority still apply; an agent interpretation of this
contract does not grant permission to change a user's setting.

Clients use the existing `settings.update` action with
`{patch:{suggestedMessages:boolean},expectedSuggestedMessagesRevision?:integer}`,
with that setting submitted alone. The saved receipt is
`{result:{settings:{suggestedMessages:boolean,suggestedMessagesRevision:integer},
scope:"installation-owner"}}`
within the ordinary accepted/revision envelope; ordinary state includes the
same value. The receipt and changed settings commit together before cross-client
publication. A failed commit leaves the prior saved/projected preference and
revision intact. Reusing a command ID with different contents is a conflict.
Turning the setting on/off is not a provider/model call or a chat message.
The bundled control sends the captured setting revision. Initial setup captures
it before saving host model configuration; a newer choice in another client,
even an explicit Off-to-Off write, makes delayed enable fail with 409 before
changing anything. Host model setup does not advance this preference revision.
Replaying the exact saved command ID does not increment it twice.
The existing whole-state expected-revision barrier still flushes pending
progress before CAS and before returning current state with a duplicate.
If notification/projection fails after a successful commit, the saved choice
and receipt remain authoritative: committed Off must stay Off in the host gate,
and its pending-work withdrawal still occurs. A notification error is not proof
that the setting write was rolled back.

Once Off commits, the host refuses new suggestion requests even if a stale
client still thinks it is on. Pending utility cancellation retains physical
occupancy until cleanup settles. Off hides saved assistance and denies restore
without deleting that assistance or the paid/uncertain claims. Re-enabling does
not authorize replay.
Private candidate access remains cookie/client/selected-chat bound. Sharing a
nonsecret preference between the owner's sign-ins does not share private
request IDs or weaken candidate authorization.

The host's `suggestionModels.enabled` and saved configuration retain their
existing app-global scope. The everyday UI combines their actual receipt with
the synced setting instead of presenting duplicate switches.
Old enabled configurations, including both recent-turn and full-transcript
choices, do not consent to the new policy. They read as unavailable until an
explicit Save and enable under the new disclosure, with `shareRecentConversation:true`.
An omitted sharing confirmation or a prompt-only save cannot activate it. The host preserves the
saved account, model, prompt, effort and separately synced preference.
Save and enable first completes the normal authorized global configuration
write, then commits `settings.suggestedMessages:true`. Neither local draft UI
state nor a stale browser value can substitute for either acknowledgement.

## Wire

`providers.suggestionModels {}` returns
`{suggestionModels:{enabled,provider,model,effort,prompt,defaultPrompt,revision,
takesEffect:"next_request"},providers:[existing nonsecret connection rows]}`.
Each provider row includes `sharedCatalogKey`, derived by the ordinary discovery
catalog identity owner from that app-global connection and qualified runtime.
Clients may hydrate cached choices only by this exact key, never by connection
ID alone or a workspace override/mounted fork. Reading this roster does not
discover models, prepare a runtime or change settings.

Each row also carries `suggestionRecommendation:null|{model,provenance,
basis:"provider-purpose"}`. The host projects the first ranked exact ID present
unambiguously in that connection's current cached inventory from the **new
optional** `get_model_list_info()` version-1 extension
`purpose_recommendations:{"prompt-suggestions":[ordered exact model IDs]}`.
There are at most 32 distinct nonblank IDs, each at most 200 characters.
Existing model-list discovery already carries this metadata; no additional probe
or SDK is required. This is an extension point, not a claim existing modules
advertise it. The module owns ranking, current families and aliases. The host
does not infer a family from names or copy a vendor's model policy. In particular
Luna/Haiku preferences cannot fabricate IDs or eligibility when a module does not
establish them. A module without this metadata, unknown version, stale/failed,
unsupported, simulated or absent catalog, disabled connection or required sign-in
has no recommendation. Unknown/custom modules can use the same extension.
`provenance` stays `provider-api`, `configured` or `static`; the latter two are
not live account inventories. Recommendation is neither strict suggestion-output
support nor a cost, latency or availability guarantee. Refreshing a catalog uses
its existing explicit owner; focus/save never probes merely for recommendations.
Clients reread this projection after relevant catalog hydration/refresh and
discard it when its exact catalog identity or freshness changes. No saved model,
prompt or connection is silently replaced; manual
exact IDs remain unverified choices, never inferred recommendations. Another
account, including one using the same module, cannot donate a recommendation.
The catalog owner projects this bounded scalar hint synchronously, without
copying or encoding model bodies or hydrating a second inventory. Absent purpose
metadata needs no model-row walk; an advertised ranking inspects only exact IDs
in the existing bounded catalog. Normal cache retention/freshness still applies.

`providers.configureSuggestions {enabled?,provider?,model?,effort?,prompt?,shareRecentConversation?:true,
expectedSuggestionModelsRevision?,scope:"global",configurationTarget:{kind:"global"}}` saves the same
selection and returns `suggestionModels`, `configurationChanged:true`,
`takesEffect:"next_request"` and the updated `configurationRevision`.
Existing configuration authority applies. No setting changes a chat's model.
`effort` is null or the ordinary provider effort identifier; existing model catalog
metadata supplies choices. Cached choices, when available, use the same validation
as ordinary model selection without a save-time discovery or model call. Every
omitted preference preserves its saved/effective value (or its default for old
settings). Independent prompt-only/reset or model-only forms therefore do not
disable the currently enabled utility or clear its account/model.
The complete merged value is validated before one atomic settings write;
invalid partial edits change neither settings nor the configuration revision.
Bundled setup/model/Advanced saves submit `expectedSuggestionModelsRevision`,
the exact 64-character lowercase hex `suggestionModels.revision` associated with
the sharing disclosure the person reviewed. The raw action's optional comparison
does not authorize a bundled form to omit it or fall back after conflict.
Comparison, omitted-field merge and validation occur inside the existing global
settings file's writer lock immediately before the write, using fresh current
global settings and selected connection binding, never an earlier inventory
snapshot. A mismatch returns 409 (`suggestion_configuration_changed`) without
changing settings, configuration/preference revisions, success cache or paid
claims. The client retains staged account/model edits, rereads current settings
and shows the new sharing disclosure for review before an explicit save. It does
not silently replay or treat an earlier render check as commit-time consent.
A refreshed successful model-only save still preserves omitted settings.
Each actual save retains
the existing new intent witness, so A→B→A is not the original confirmation.
`defaultPrompt` is read-only metadata; Reset sends its exact value as `prompt`.
Effort/prompt edits change the settings/configuration witness and invalidate pending
or ready candidates like other app configuration edits; no existing paid claim is
rewritten or retried.

`session.suggestion.request {sessionId,requestId,expectedLastMessageId}` returns
promptly with `pending` or a typed terminal result.
`session.suggestion.restore {sessionId,requestId,expectedLastMessageId}` only
reads a matching saved READY or model-EMPTY under the current selected-chat
authority. A hit binds that browser's request ID for status/cancel, with
`reused:true` and the original `generationId`. A miss returns `empty` with
`restore_no_match` and no generation. It does not claim work or permit retry.
Readiness failures from this cache-only action never carry `not_started` retry
proof. Ordinary requests resolve their durable request-ID claim before any
readiness deferral, including when the old transient receipt is unavailable.
For an expired known attempt, use restore with a **fresh request ID**, not a
replacement generation request. Restore cannot overwrite an existing inference
receipt or reuse a claimed request ID after its receipt is retired. Repeating
restore on an existing restore binding reads that same binding with fresh
authorization and source checks, without replacing it or extending its expiry.
`session.suggestion.status|cancel {sessionId,requestId}` targets that exact private
request. All return `{requestId,sessionId,status,suggestion,sourceKey,
configRevision,usage,cost,reason,expiresAt,retention,reused,generationId,dispatchState}`;
unavailable fields are null. `reused` is a boolean on admitted request records.
Request/restore/status require that browser to display the intended chat. Cancellation
alone may target its exact authenticated principal/device/client/session/request
owner after navigation selects another chat. A foreign owner or unknown request
gets only an empty `expired` receipt and cannot cancel another request, start a
call, expose a candidate or create a new claim. It does not bypass authentication.
For pending and ordinary terminal records, `expiresAt` is admission wall time
plus 60 seconds, expressed as epoch **milliseconds**, and `retention` is null.
Successful READY instead has exactly `retention:"source", expiresAt:null`: no
short wall-clock validity limit. Successful results also have a private
SQLite cache, described below, independently of request-memory retention.
Null without this explicit READY retention mode is not a validity grant.
Pending work still has its independent 15-second overall deadline; clients do
not renew finite expiry when receiving responses. Fresh source/authority checks
remain mandatory for READY status and acceptance.
Clients retain bounded private dispositions for the exact request/source/config
identity, not only READY text. Revisit/refocus can read that exact pending or
terminal receipt, never reset a spent attempt because it was empty, failed,
cancelled, expired or the transport outcome was unknown. Lost/expired pending
recovery does not authorize another inference. Terminal status/reason describes
the original attempt, not current setup readiness or proof of zero billing;
clients suppress its presentation after source/config/principal/Stop changes.

Statuses: `pending`, `ready`, `empty`, `disabled`, `missing_selection`,
`unsupported`, `stale`, `failed`, `timeout`, `cancelled`, `expired`,
`duplicate_source`, `busy`, `deferred`. Only ready carries candidate text. Usage contains
reported finite token counters only; missing usage and unknown cost stay null.
`deferred` requires fresh `dispatchState:"not_started"` proof and one of the
finite reasons `conversation_unavailable`, `conversation_busy`,
`transcript_unavailable`, `input_not_settled`, or `capture_source_changed`.
An admitted paid-source claim uses `dispatchState:"claimed"`, including refusal
or an unknown outcome after that boundary; it never authorizes a new attempt.
Null/absent state, prior hash-only claims and old `unsupported` outcomes do not
establish that no inference started. Ineligible internal/scheduled conversations
retain terminal `unsupported` with `conversation_ineligible`, not a model error.
Cancellation requests process cleanup but never claim to undo provider effects.
Only a still-PENDING owned request transitions to `cancelled`; repeated
cancellation does not interrupt its already-running cleanup. Late provider
failure/success cannot overwrite that cancellation. A best-effort cancellation
of a terminal record preserves its original status, sanitized reason and other
receipt facts within existing retention; it is not model abstention, retry
permission, dismissal or completion acknowledgement. A still-current READY
remains READY with its existing source retention/cache. The client owns local
suppression/dismissal while composing or viewing Settings. Before returning a
READY body, cancellation also performs the existing currentness checks despite
allowing withdrawal after navigation: changed selection, source, Stop, account,
configuration or authentication makes that candidate stale with no body, not
freshly cancelled or newly authorized. Cache rebinding and invalidation retain
their existing fresh authority/source checks; no saved claim is cleared.
The occupied slot remains held until the physical request/cleanup settles.
That occupancy covers the same principal/session across clients, not just the
tab which originally requested the utility.

An automatic request first reuses a saved READY or EMPTY for the exact same
principal, conversation, saved configuration/account, canonical bounded public
input, logical source/Stop identity and saved sign-out epoch. A new request
still captures and validates its own current selected-chat authority. The
old tab need not remain selected. Only text and reported usage/cost are copied
into the new privately owned record; no other client's request identity or
authentication callback is returned. `reused:true` and the original opaque
`generationId` identify this as the same completion, not new token consumption
or a second accounting event. Unknown original cost stays null.

There is no Generate/Regenerate control or manual retry flag. The superseded
`regenerate` argument is rejected, including false. Historical explicit-intent
claims remain inert and undeleted; this change does not use them as permission
to repeat a paid request. Every new attempt retains its exact request tombstone
before capture/effects and the existing automatic input claim before transport.
An additional stable content-free input anchor prevents future discovery-process
incarnations from authorizing another call after success-cache eviction.
Old claims are never deleted, purged or reclassified. Failed, cancelled,
timed-out or uncertain attempts are never cached as EMPTY or automatically retried.

After request-memory loss, even an already-claimed exact request may perform a
fresh bounded cache lookup, never another inference. A claimed input without
an eligible saved result returns `duplicate_source` with
`reason:"prior_attempt_unavailable"` (or `expired` for that lost exact request).
This is not model abstention.
When a matching terminal record is still in private memory, a duplicate may
instead report `prior_attempt_empty`, `prior_attempt_failed`,
`prior_attempt_timeout`, `prior_attempt_cancelled`, `prior_attempt_stale` or
`prior_attempt_unsupported`. These finite dispositions reveal no foreign
request IDs, pending bodies or error prose. The durable claim has no outcome;
legacy outcomes must remain unknown. Hash-only successes lost before this cache
existed cannot be reconstructed; they remain unavailable, without a retry button.
On first upgrade with existing hash-only claims, a content-free policy record
captures the current command-receipt row boundary. An unprojectable old current
source fails closed with `migration_prior_attempt_unavailable`; a changed
discovery-process salt is not permission to infer again. A demonstrable old
source match may acquire a stable alias without rewriting its original claim.
The explicit opt-in to the plain-transcript policy establishes new configuration
intent, not a replay of an old prompt. Existing request IDs, claims and any
pre-existing hash-only migration fence remain intact; the policy change does
not introduce a second installation-wide hold on previously unused chats.

This is not a permanent hold on the conversation. A newly observed host
assistant message for an exact post-boundary ordinary UI input can prove new
work: its indexed command receipt must carry the host-authored UI navigation
admission fence and matching input/session identity. A bounded (128 latest
conversation proofs) private table retains only the hashed assistant display
ID. The newly captured final assistant must match that identity and pass the
normal currentness/public-input checks. No timestamp supplied by message text,
an imported native row, label or wall-clock guess establishes this proof.
Host-observed native and exclusive external responses use the canonical message
insertion hook. A completed shared response can supply its exact delivery/turn
pair to that observer without adding a human `inputId` to the published assistant.
Its direct source must be an unambiguous, accepted UI human input in the retained
100-row suffix, with matching source/display/input/participant/Stop identities,
an accepted exact command receipt and the same navigation fence. Supplied receipt
action labels must be `conversation.send`; legacy unlabelled receipts remain
eligible. Partial, unknown, missing/pruned and peer/agent sources fail closed;
there is no ancestor-human lookup or change to subsequent shared capture IDs.
This optional shared observer uses a local SQLite savepoint: a failed lookup,
proof insert or retention trim leaves no new partial proof and does not roll back
the conversation transaction. Its failure cannot change the accepted reply into
UNKNOWN or prevent ordinary peer capture. It starts no retry or inference;
canonical conversation publication still owns its own errors and commit.
Inputs without a durable command ID/receipt, or responses
imported without that observation, conservatively remain unavailable after
legacy migration until qualifying new work occurs; no history scan is added.
Eligible saved successes recover before this migration check.

Failed utility calls may carry a static allowlisted `reason:"<stage>_<category>"`.
Stages are
`construction` (including import/configuration/metadata), `transport` (inside the
provider call; not proof that a network request occurred), `parse` (JSON syntax)
and `output` (response blocks/schema/usage). Categories come from closed host
exception-class/status allowlists (authentication, permission, rate_limit,
not_found, invalid_request, timeout, connection, service, configuration,
missing_dependency, value_error, type_error, internal, invalid_output).
Unknown exception classes yield only `provider_failed`; there is no arbitrary
diagnostic dictionary or error-type passthrough. No SDK error prose,
body, endpoint, module name, prompt or credential is copied. `not_found` does not
assert a missing model rather than a missing endpoint. These facts share candidate
ownership/expiry and never enter shared state, action status or durable claims.
Earlier failed receipts without diagnostics remain unattributed. No failure
authorizes a retry, fallback or assumption of zero provider cost.
Currentness refusal uses only a first-failed-gate reason: `current_closed`,
`current_auth`, `current_epoch`, `current_audience`, `current_selected`,
`current_config`, `current_preference`, `current_session`, `current_archived`, `current_deleting`,
`current_eligibility`, `current_busy` or `current_sourcewitness`. Exceptions at an
existing gate report that gate, without error text or values. A changed capture
key reports `capture_source_changed`; explicit invalidation without a failed gate
reports `current_invalidated`. These observations do not change gate order,
authorization, status, deduplication or retries. A denied final transport grant
retains its first observed dimension even if a later check would succeed.
When the total source witness fails, admission-time private component
fingerprints identify the first mismatch using a finite `current_source_` suffix:
`owner_native`, `runtime_session`, `created`, `status`, `stop`, `archive`,
`deleting`, `storage_mode`, `cold_resource`, `cold_stamp`, `rows_count`, `rows_id`,
`rows_role`, `rows_text`, `rows_actor` or `rows_label`. Unknown/unavailable
breakdowns retain `current_sourcewitness`. Sixteen fixed-size fingerprints borrow
the same bounded projection already used by the total witness, without another
source read; they do not replace or relax that witness. They live only in the
bounded private request record and are removed at expiry. No fingerprint values,
row values or arbitrary component keys enter wire/shared state/durable claims.

## Privacy, freshness and cost admission

The authenticated HTTP adapter supplies a live cookie-backed principal alongside
device-owner and client identities; a bearer credential plus a spoofed `web`
registration does not authorize private suggestions. Callers cannot supply a
principal or audience. Requesting/reading a suggestion requires displaying the
intended conversation; withdrawing an exact owned request after navigation does
not require continuing to display it. Today's host has one authenticated user:
this is not a new multi-user ACL system. A future multi-user host must bind these operations to
its real principal-specific display authorization before enabling the feature.

Candidate bodies are private assistance, never draft text, shared session state,
action status, agent readback, history, native storage or durable command receipts.
The existing private `app.sqlite3` storage owner (directory mode 0700, database
0600) contains a separate success-cache table, not `client_views` or
`state_records`. It stores only READY/EMPTY, the <=240-code-point candidate or
null, reported scalar usage/cost, opaque original generation ID, and hashed
principal/input identity. No raw transcript, model prompt or credential is saved.
Storage is limited to one latest result (READY or model-EMPTY) per
principal/conversation and <=4096 UTF-8 bytes per result. Visiting other chats
or recording their abstentions does not evict still-current assistance.
Fresh capture and current authorization precede cache lookup and publication.
Corrupt/oversized or confirmed superseded entries are removed, never shown or
repaired by another model call. Temporary busy, unreadable history, or a
changed catalog input estimate alone does not remove a saved result.
A successful result commits before READY/EMPTY is published;
a failed storage commit does not pretend success or repeat inference.

Cache validity uses canonical public input, stable logical session identity,
persisted interruption/Stop revision, saved sign-out value, saved preference
intent and effective account/source binding. It does not depend on a reader
cursor, cold resource, file mtime, worker incarnation or unqualified discovery
process salt. These remain immediate fresh-read witnesses, not durable validity.
Canonical session deletion/archive/Stop writes clear saved bodies in the same
SQLite transaction; configuration/sign-out invalidation clears success cache.
Later changed-source lookup removes a mismatched conversation result. Cache
eviction removes assistance only, never the paid claims.

The 128-record request LRU remains independent; ordinary terminal records retain
their 60-second admission expiry. Accessing an exact record at capacity does not
evict it prematurely. Reload/new client/host restart can recover READY or EMPTY
from the private cache after the same fresh checks, without inference/rebilling;
the old request may no longer exist. Cache loss/eviction never buys a new call.
Separate cookie principals cannot read another principal's
candidate. Client IDs provide presentation partitioning, **not a security boundary
between tabs sharing the same login cookie**: that authenticated user can choose
another client ID in an HTTP header. No cross-tab secret isolation is claimed.
Same-cookie/principal cached assistance may therefore be rebound to a freshly
authorized selected browser client; status/cancel still address only the exact
new audience-owned request. This is not a future multi-user ACL policy.

Before dispatch, after provider construction and before publishing/reading a
candidate, recheck current client/audience, saved sign-out witness, source owner,
display content/source revision, archive/delete/idle state and the exact model,
connection, credential and settings witness. A same-ID edit is not unchanged
source. The provider process requests a final host grant immediately before its
one completion; changed authority sends no grant. Already sent requests may finish
and be billed even when their result is discarded.
Freshness binds the bounded public model input, not a generic presentation-cache
fence, raw resident row count or idle/ready spelling. Native primary/backup/append
stamps invalidate reuse and require a fresh bounded public-tail projection; their
change alone does not invalidate identical public input. The existing bounded
page cache avoids rereading unchanged files on status polls. Real public appends,
same-ID edits, provenance/acceptance changes and owner/Stop changes remain fenced;
no whole-history hydration, event-log scan or provider retry is introduced.
Resident and cold saved messages use the same bounded public projection and
selection in that witness. Cooling or hydrating unchanged saved content therefore
does not invalidate a suggestion. The existing page cache reuses a cold suffix
only for its exact owner, indexed resource and fresh backing-file signature;
a changed identity/signature rereads through `read_saved_window` under its existing
8 MiB raw-read / 4 MiB record / 512 raw-record safeguards, then applies the
independent model-input estimate. Generic browser pages retain their own limits.
Missing, malformed or unreadable backing sources
fail closed. No full resource read or new cache owner is introduced.
As with native freshness, a cold cache miss/change performs this bounded read
synchronously at currentness admission; repeated unchanged polls only validate
the signature/cache and bounded projected rows. This is not a latency guarantee
for slow storage and does not change the host's 15-second overall deadline.

The client additionally fences draft/outbox/voice changes and navigation, validates
`configRevision == suggestionModels.revision` and the request's source key, and
invalidates/rereads settings when existing global `configurationRevision` changes.
No candidate is inserted or sent without an explicit user acceptance.

An already-ready suggestion is an uncommitted placeholder/Tab-completion preview,
visually distinct from the person's draft and outside the editable document.
Ordinary typing or pasting hides it without dismissing that exact candidate.
When the composer becomes genuinely empty again, including after clearing an
accepted draft or Undo, an eligible view restores the same still-valid candidate
after an exact status-only check. Leaving and returning to the chat does not
consume a ready candidate hidden by an ordinary draft. Restoration never starts
inference, renews expiry, writes draft text, or retargets a candidate to another
chat. Escape or an explicit dismissal keeps that candidate dismissed.
Existing source, configuration, authentication, Stop, archive, memory-retention and
eligibility checks still apply; a delayed acceptance cannot insert after the
composer changes. Pending work cancelled while composing or leaving is not
restarted when the box becomes empty.

Content-free durable request/source hashes are claimed before inference, preventing
same-request replay and automatic same-source replay after reconnect or restart.
There is no manual new-attempt escape path or settlement of an older uncertain
operation. Each claim retains two
fixed-size SHA-256 hashes in indexed SQLite columns, not an in-memory journal.
An exact-request tombstone commits before bounded capture. After capture, fresh
authorization/currentness is rechecked under admission exclusion and the paid
source claim commits from the exact bounded canonical model input plus
principal/conversation/configuration identity, before provider dispatch. The stable
anchor also binds the latest complete reply to that disclosed configuration so a
changed catalog budget alone cannot buy another call for the same reply. Resident,
native and cold-storage stamps remain freshness checks, not paid identity:
unchanged captured input cannot pay again merely because its storage retired.
Duplicate automatic input can therefore report `pending` while capture runs,
then a privately rebound READY or `duplicate_source` without inference.
Storage grows with distinct admitted requests; there is no lifetime request-count
quota or automatic age-based deletion that could reauthorize an uncertain paid
effect. Candidate memory remains independently bounded to 128 records. Claims
contain neither prompts, candidate bodies nor credentials. This is durable local
deduplication, not exactly-once remote billing or a general job queue.

## Qualification boundary

Focused offline regressions cover private request ownership, source/config/sign-out
races, request deduplication, cancellation occupancy, strict output, public native
block filtering and bounded history work. Parent integration owns real installed
provider, DTU, browser journey and independent review evidence. Passing source
tests alone is not live model, future multi-user, browser or release qualification.

## Persistent lightbulb and explicit draft assistance amendment

This amendment updates the v1 promises above for the simplified Chat helpers
surface and persistent interactive composer lightbulb. Specifically, it
supersedes the earlier v1 prohibitions on: (a) a manual request/retry control,
(b) rejecting all suggestion work while **Suggested next messages** is Off
(Off now governs automatic background work only), (c) refusing unsent drafts
from the client (unsent drafts remain excluded from automatic background calls,
and may be sent only on an explicit user click of the lightbulb), and
(d) single-line-only output (preserved for ghost follow-ups, relaxed to
sanitized multi-line Markdown for explicit draft assistance).

### Behavior

- **Automatic vs. manual availability (Option A):** Turning off **Suggested next
  messages** stops automatic background requests after assistant replies while
  keeping the composer lightbulb visible and clickable for explicit on-demand
  requests whenever a helper model is configured.
- **Blank composer (restore or generate):** Clicking the lightbulb restores a
  previously dismissed suggestion for the current turn from local cache without
  calling a model, or requests a fresh suggestion on demand if none exists.
- **Visible ghost suggestion (cycle):** Clicking the lightbulb while an
  unaccepted ghost suggestion is showing sends `manual:true` with bounded
  previously declined suggestions for that turn (up to 5 items, 1,000 chars each)
  so the helper generates a different follow-up without clobbering the prior
  usable cached suggestion on empty, repeated, or failed responses.
- **Composer with user text (explicit draft assistance):** Clicking the lightbulb
  with unsent text in the composer explicitly sends that draft (up to 6,000
  chars, never automatically while typing) together with bounded recent public
  conversation context when inside an existing chat (supporting Turn 0 new chats
  and busy chats) to generate a refined or newly drafted message. Draft
  assistance uses a dedicated owner/request-ID-scoped in-memory store separate
  from `suggestion_cache`, allows sanitized multi-line Markdown output
  (normalizing line endings and stripping unsafe control/format/bidi/tag
  characters while preserving `\n`, `\t`, ZWNJ, ZWJ, and emoji variation
  selectors), and presents results in a non-destructive preview bar with explicit
  acceptance (`Tab` on desktop when not in a list or selection, `Space` on touch,
  or **Use**), durable one-tap **Undo / Restore my draft**, and **×** / `Esc`
  dismissal. Inline quote-bearing drafts are excluded from draft replacement so
  attributed quote blocks are never duplicated or moved.
- **In-flight cancellation:** While any automatic or manual suggestion request is
  pending, the lightbulb pulses and clicking it cancels the in-flight request.

### Wire additions

- `session.suggestion.request`: `sessionId` is optional (omitted for Turn 0
  explicit draft assistance; required for ghost suggestions). Optional fields
  `manual` (boolean), `draft` (string, max 6,000 chars, ignored unless
  `manual:true`), and `declined` (array of up to 5 strings, max 1,000 chars each,
  ignored unless `manual:true`).
- `session.suggestion.status` and `session.suggestion.cancel`: `sessionId` is
  optional. Private draft-assistance records require exact matching `requestId`,
  authenticated browser/client owner, and `sessionId` (including `None`), are
  bounded to 64 LRU entries with a 300-second settled TTL, never enter SQLite
  `suggestion_cache`, and are never exposed to session-only status reads.
- Active and settled manual requests remain pollable via `session.suggestion.status`
  even when automatic suggestions are Off. Draft-assistance completions request
  4,096 output tokens with a 60-second deadline (ghost completions keep 2,048
  output tokens / 30 seconds).

### Warm helper worker and automatic lowest-effort resolution

- **Warm helper worker:** `PromptSuggestions` owns a single lazily-started
  `HelperWorkerPool` (`provider_probe.py --helper-worker` over 4-byte
  length-prefixed binary JSON frames) scoped to the app data directory (`cwd`),
  binding every provider/config/credential/source/runtime/environment input, with
  a 10-minute idle timeout and 30-minute maximum age. Concurrent helper calls
  while the warm slot is occupied fall back immediately to one-shot `probe()`.
  Caller cancellation drains the single in-flight reply under its original
  deadline so the worker stays warm when typing cancels an automatic suggestion;
  post-dispatch EOF or crash never replays an ambiguous model completion.
  Ephemeral `SetupManager` instances remain one-shot.
- **Automatic lowest-effort default:** When no explicit Chat Helpers reasoning
  effort (`cfg['effort']`) is saved, `resolve_helper_model()` selects the lowest
  capability-declared effort in `('none', 'minimal', 'low')` (or `'minimal'` when
  per-model efforts are undeclared and the model advertises `'thinking'` or
  `'reasoning'`). If a provider rejects an automatic effort with a structured
  `ConfigurationError`/`InvalidRequestError` or HTTP 400, the completion retries
  once without `reasoning_effort` within the same deadline and records the
  rejection per `(connection_binding, model, effort)` only when that fallback
  succeeds. Explicit user `effort` is never overridden or retried. Only explicit
  `cfg['effort']` participates in `suggestion_cache` `sourceKey` so catalog
  refreshes do not unnecessarily invalidate cached suggestions.
