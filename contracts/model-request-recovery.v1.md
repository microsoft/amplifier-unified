# Recovery of an interrupted model request

The host's portable provider boundary may retry an unreturned model request in
its still-running execution. Browser reconnect restores views; it never sends a
new turn or triggers this policy. Other clients observe the same host-owned work.

- Retry only `LLMTimeoutError` / `ProviderUnavailableError` with `retryable is True`.
  Wait 5, 10, 20, then 30 seconds between host attempts, at most 22 retries.
  This tries soon after a short interruption, then avoids a tight request loop.
  A 600-second elapsed budget starts when the first retryable failure of that
  request reaches the host. The initial call keeps its provider-owned timeout:
  a long healthy call must not consume the time for recovery from a later loss.
  The budget includes host waits and all later provider/SDK calls and retries.
  If the next wait would reach or pass the deadline, fail at once with the last
  provider error instead of waiting without sending again. No request starts at
  or after the deadline.
  Valid provider retry-after values up to 30 seconds are minimum waits; if the
  budget ends sooner, stop without another request.
- After a retryable connection failure starts recovery, a retried call that has
  not exposed output is cancelled at that same deadline. A permanent outage
  therefore fails within about ten minutes after the first failure reaches the
  host; the initial provider call's time comes before that window. Scheduling
  and cooperative provider cancellation can add cleanup time. Quiet generation
  alone does not start recovery.
  Once any output is exposed, the host recovery deadline no longer cuts off the
  response. The recovery window adds no token or money limit. Each host retry can
  include the provider's own retries and can incur additional inference charges.
  Attempt numbers count host retries, not physical API requests. The event's
  `max_retries=22` is a defensive count cap, not a promised number of attempts:
  with these waits even immediate failures fit only 21 retries before the time limit.
- Retain the exact prepared request, selected connection/model, options, current
  generation and completed tool results. Never restart the orchestrator, repeat
  a tool or append the human message again. Changed requests or authority decline
  retry, as do a closed runtime and a request bound to available Work requirements.
  User Stop cancels the current request or its backoff.
- Any yielded streaming event, exposed response/output hook, or tool invocation
  prevents generic retry. Stateful native transports retain their provider-owned
  reconciliation policy. They are never resubmitted through this wrapper.
- A dictionary-only `llm:response` with `status=error` is a failure diagnostic,
  not model output, only when its fields are within this exact set: `status`,
  `error`, `error_type`, `error_message`, `provider`, `model`, `duration_ms`, `request_id`, `unified_call_id`,
  `session_id`, `parent_id`, `timestamp`. A non-dictionary response or any extra
  field blocks retry. Diagnostic values are not inspected or displayed by this
  policy. A later diagnostic never clears exposure from any attempt of the
  same request, including output from a task started by an earlier attempt.
  The handler marks exposure before inspecting a payload,
  because Core can isolate handler errors and continue.
- The exposure hooks are `content_block:start`, `content_block:delta`,
  `content_block:end`, `llm:stream_block_start`, `llm:stream_block_delta`,
  `llm:stream_block_end`, `thinking:delta`, `thinking:final`, `llm:content_block`,
  `orchestrator:goal_progress`, `provider:response`, `llm:response` and `tool:pre`.
  These hooks, and every yielded stream event, block retry even if a metadata-only
  failure diagnostic follows. Start/end hooks are conservative even without text.
- The existing retry status says, "The model service did not answer; sending the
  same request again (attempt 3)." It does not promise a maximum count or blame
  the person's network. Diagnostic attempt, maximum and delay fields remain.
  Only that unreturned model call is retried;
  a goal run inside the window keeps its current turn rather than starting over.
- Authentication, invalid input, unknown errors, cancellation and exhausted retries
  keep the existing truthful failure/recovery path. Attempt diagnostics contain
  metadata only, never request or response bodies.

### Connection coverage of this host policy

These are source findings for a failure before any output, not live service
tests. All the guards above still apply. Other error fields still block retry.

The host retries only `LLMTimeoutError` and `ProviderUnavailableError` (with
its subclass `NetworkError`). A provider module that raises the base class
`LLMError` for a connection error gets no host retry for it, even with
`retryable=True`.

Measured on November 28, 2026 through this host's wrapper with the locked
OpenAI and Anthropic modules, the real SDKs, local servers and both completion
modes (the OpenAI module at a custom address): a refused connection, a
connection that the far side closed before any answer, a name that did not
resolve and a cut TLS handshake reached the host as `NetworkError` and were
sent again; the SDK's connect time-out and the module's own request time limit
reached it as `LLMTimeoutError` and were sent again; an unsupported protocol,
an invalid URL, an untrusted certificate and a proxy error stayed the base
class `LLMError` and were not sent again.

This promotion of an SDK connection or time-out error is new in these two
module revisions. It applies only when the HTTP transport itself reported the
failure for a step before any response, for every request of that module try.
An SDK connection or read error after final response headers or any body data
keeps its earlier class. So does such an error of a request that holds an image
or other media, of an OpenAI request with the image generation tool, and on an
HTTP/2 connection. The modules' own request time limit and their handling of
status errors are unchanged: a request time limit, which is off by default, can
still raise a retryable `LLMTimeoutError` after response headers arrived
(a reviewer measured it with both locked modules: two host calls). The host's output guard
then decides whether the request is sent again.

Measured on November 27, 2026 and unchanged: a connected request that gets no
answer has no time limit in these two modules (no read limit is set by
default; the probe waited 8 seconds); an HTTP 503 answer (both modules) and an
HTTP 529 answer (Anthropic) are retried. The OpenAI and ChatGPT modules set TCP
keep-alive on their connections (idle 30 seconds, interval 10 seconds, 3
probes), so the operating system can end a connection whose far side no longer
answers at all; that time was not measured with real unanswered probes. The
Anthropic module sets none of its own; the locked Anthropic SDK sets TCP
keep-alive on the connections of its default client (60 seconds idle, 60
seconds interval, 5 probes, where the operating system has these options).

Costs of this coverage: a request that was cut after it was sent and before
any answer arrived can be processed twice by a paid service. A name that does
not resolve now ends after about eleven minutes, not after about half a minute
(a reviewer measured 647 seconds against 31 seconds with a faked name
failure); a wrong port or scheme at a custom address can cost the same. An OpenAI `complete` call can still spend that window retrying its internal
pre-dispatch size check. A standalone `request_budget` check does not: it uses
only the provider’s finite counting retries, as described below.

| Connection | Does the host retry? | Source behavior |
| --- | --- | --- |
| ChatGPT subscription | Yes | Metadata-only error response. A time-out is `LLMTimeoutError`; a transport error is `ProviderUnavailableError`. |
| Anthropic | Yes: after an unavailable answer (HTTP 5xx or 529, or a Cloudflare challenge page with HTTP 403), or after the module's own request time limit, which is off by default. For a request without an image, also after a connection failure or the SDK's connect time-out before any response (measured). A connection failure of a request that holds an image is not sent again | Same allowed error fields. A connection failure that the HTTP transport reported for a step before any response is `NetworkError`; a time-out before any response is `LLMTimeoutError`. Every other SDK connection or time-out error stays the base class `LLMError` with `retryable=True`, which the host does not retry: after a response head or body data, with an untrusted certificate, a proxy error, an invalid URL, an HTTP/2 connection, or an image in the request. The module's own request time limit is apart from this rule: when it is set, it raises `LLMTimeoutError`, also after response headers. |
| Gemini | With module revision `1dba4d5e` (this repository's locks do not hold this module; an installation takes it from the module's `main`). For a streamed request without images, which is the default for a turn's requests: after an unavailable answer before the first received chunk (HTTP 5xx, or a Cloudflare challenge page with HTTP 403; measured with local servers). For a request that does not stream: after an unavailable answer. In both paths: after the module's own request time limit, which is off by default. Host output guards still apply. Not after a lost connection: for a streamed request a Wi-Fi drop still ends the turn. Not after an unavailable answer that follows any received chunk, also a heartbeat; not for a streamed request with images | Same allowed error fields. Before the first chunk, and for a request without images, the streaming path uses the status mapping of the non-streaming path: an unavailable answer becomes `ProviderUnavailableError`. After any received chunk, and for a streamed request with images, SDK status errors keep their earlier class. No connection error is promoted: when streaming it stays the HTTP library's own error (aiohttp or HTTPX), which is not a kernel class; when not streaming it becomes base `LLMError(retryable=True)`, which the host does not retry. |
| OpenAI API (`api.openai.com`) | Yes, with the locked module `59ac0592` and with no returned/billed response: after a lost connection or a time-out of the size check inside `complete` before generation starts (measured with local sockets and simulated waits: after a loss of 60 seconds the size check answers and one model request is sent); after a connection failure or the SDK's connect time-out of the model request before any response, as in the row below; after an unavailable answer (HTTP 5xx, or a Cloudflare challenge page with HTTP 403); or after the module's own request time limit, which is off by default. Not after a size check that fails when a model request of the same call was already sent | At this address the module asks the service for the size of each request first. With the locked module `59ac0592` a failure of that size check is `NetworkError` or `LLMTimeoutError` only when the HTTP transport itself reported the failure for a step before any response (also when the size check's own time limit ended that step); the host may retry that `complete` call under the generation rules above. Standalone `request_budget` calls follow the separate counting boundary below. Its class name stays `TokenCountError` for released readers. A fault of a caller's hook (it raises or it hangs), an untrusted certificate, an invalid URL, an HTTP error answer to the size check and a malformed answer get no host recovery, as before. When the size check answers, the model request follows the row below. Allowed error fields when no billing evidence exists. Error responses with `usage`, `known_cost_usd` or `response_details` block host retry. |
| OpenAI API with a custom base URL | Yes, with no returned/billed response: after an unavailable answer, or after the module's own request time limit, which is off by default. For a request without media and without the image generation tool, also after a connection failure or the SDK's connect time-out before any response (measured). A connection failure of a request with media or the image generation tool is not sent again | The size check of the standard address is not used. A connection failure that the HTTP transport reported for a step before any response is `NetworkError`; a time-out before any response is `LLMTimeoutError`. Every other `openai.APIConnectionError` or `openai.APITimeoutError` stays the base class `LLMError` with `retryable=True`, which the host does not retry: after a response head or body data, with an untrusted certificate, a proxy error, an invalid URL, an HTTP/2 connection, media in the request, or the image generation tool. The module's own request time limit is apart from this rule: when it is set, it raises `LLMTimeoutError`, also after response headers. The same extra fields block host retry. |
| Azure OpenAI | By reading, not run: as OpenAI API with a custom base URL | Inherits the OpenAI completion/error path and does not use the standard address's size check. The same extra fields block host retry. |
| GitHub Copilot | By reading, not run: after a recognized connection failure or time-out, including the module's own time limit (off by default). Not for every closed connection or HTTP 5xx; not for HTTP 429 | The error response's `error_type` and `error_message` are allowed diagnostic fields. Ordered type-name/message matching maps connection refused to `ProviderUnavailableError(retryable=True)` and time-outs to `LLMTimeoutError(retryable=True)`. A process exit maps to `NetworkError(retryable=True)`. A reset/broken pipe maps to `StreamError(retryable=True)`; an unmatched closed connection or HTTP 5xx falls back to `ProviderUnavailableError(retryable=False)`. An actual SDK `CAPIError` with no earlier match becomes `InvalidRequestError(retryable=False)`, even for HTTP 5xx. A session error loses its original exception type and matches by message. HTTP 429 maps to `RateLimitError(retryable=True)`, which the host does not retry. |
| Chat-completions / OpenAI-compatible API | By reading, not run: after connection refused, connection closed before a response, connect time-out, the module's own time limit (off by default), or HTTP 5xx. Not for HTTP 429 | Its error response's `error_type` is an allowed diagnostic field. SDK connection failures become `ProviderUnavailableError(retryable=True)`; SDK and module time-outs become `LLMTimeoutError(retryable=True)`; HTTP 5xx becomes `ProviderUnavailableError(retryable=True)`. HTTP 429 becomes `RateLimitError(retryable=True)`, which the host does not retry. Earlier output still blocks host retry. |

Inspected source revisions: ChatGPT `fdd6c1c8`, Anthropic `72a418cc`,
OpenAI `59ac0592` (installed locked modules); Gemini `1dba4d5e`, Azure
`f4b612ef`, Copilot `e9401fdb` and chat-completions `850d6b42` (read-only
cached sources). Optional/custom versions and preflight errors can differ.
Stateful native operations remain excluded, regardless of connection name.

This is recovery of a surviving worker after transient transport loss (including
host suspension). It does not infer process death was sleep, automatically start
terminated workers, resume partial output, or replay requests from diagnostic
recordings. A terminated process or provider-owned native request needs a durable
checkpoint/receipt qualified by its execution owner before automatic continuation.
A provider may have performed and billed inference before a response was lost;
retry does not promise exactly-once remote inference or unchanged generated text.

Tests exercise the real subscription provider's terminal error hook, the full
selected-provider adapter chain, elapsed exhaustion, Stop, changed authority,
partial output, provider opt-out, exact input retention and root/child adapter
installation. Synthetic transport in the real Live and Streaming goal loops
recovers a five-minute outage, retains the completed tool result and continues
the goal. Physical Wi-Fi loss, sleep and paid inference need separate evidence.

## A size check before generation

The optional `request_budget` call keeps the counting provider's own bounded
retries and cancellation. The host does not repeat it through the generation
recovery window: an oversized source must reach Context's smaller-request
preparation without minutes of repeated size checks. Failure remains available
to that caller; it does not authorize an unmeasured generation or replay a turn.

This replaces the earlier shared 600-second policy for size checks. The selected
OpenAI provider retains its count-only retries and exact error. A count refresh
after a generation attempt still cannot authorize replay of that generation.
Generation recovery and its separate transport-evidence rules are unchanged.

## A changed fitted request before transport

At the prepared dispatch boundary, Streaming may request one new measurement
through the optional provider `refit_request(request, error=...)` capability.
SurfaceProvider returns a budget decision only for its exact retained local
content/binding refusal, before any provider transport began. The existing
explicit budget preparation stabilizes stale visual warnings before measurement.
The loop validates the normal hard-fit decision and sends that newly measured
request once, without repeating a tool, hook, input, turn or context compaction.

Selected-model wrappers preserve this optional capability through the execution
adapter. They retain the exact refused selected request and error for that adapter,
including the measured model, effort and output reservation; a copied request or
changed selection cannot stand in for it. Native regression coverage traverses
the selected-model wrapper as well as the surface adapter and real loop boundary.

The one refit retains its original request-scoped preparation observation instead
of fetching all sections again. Ask refreshes the required Work version through
the canonical currentness check after refit/measurement and before transport.
Full retains its standing authorization to act with incomplete Work assurance;
a refit does not reintroduce that optional gate. The current Full policy is
rechecked at native admission. Each new model request obtains its own
observation. Required Ask currentness reads use the bridge's response deadline
and cancellation; optional context collection's shorter deadline must not cancel
an otherwise valid required check. Stop and input/generation identity are checked
again after the await. An unavailable observation is not evidence of changed
authority and must be reported separately.

The original native generation, complete inputs and Stop revision must remain
valid; Ask also retains its required Work version. Revoked policy, changed native
scope, unavailable required Ask assurance, unknown/sent calls,
ordinary provider errors, any stream event, an unavailable/oversized measurement
or a second refusal remain terminal. This is not the timeout retry policy above.
Local diagnostic reasons distinguish missing/changed binding, changed request
components, changed native scope and changed/unavailable authority; they contain
only fixed reason/component names, never prompt text, image data or request hashes.
Correlated terminal diagnostics retain whether the bridge timed out, failed,
returned malformed data, or reported unavailable required Work. Only a refusal
observed at the adapter's local pretransport boundary may identify the request as
unsent; a provider exception with the same type cannot make that claim.
The recovery event is metadata only and does not prove provider admission.

## A follow-up while an earlier summary is running

Streaming may ask the host for a single-use view of the ordinary text request
with its selected model, output allowance, tools and current host observations.
When Context Managed can use that view while an earlier summary is running,
dispatch rechecks the same request, selection and required Work. An unused view
releases its provisional state and preserves other prepared requests. Images,
an unavailable view or insufficient room use the existing fit and recovery path.
The original summary retains ownership of its checkpoint.

## Current context and reasoning continuity

Unified prepares current host observations before measurement, without saving a
second provider transcript or retaining superseded authority, memory or pixels.
Ambient observations have a stable position after the latest ordinary accepted
input, before its assistant/tool continuation. Explicitly acquired evidence stays
after its owning complete tool-result batch; it must not appear before acquisition
or split a parallel call/result batch. Focus without an acquiring receipt retains
request-time placement. This placement does not authenticate input or grant authority.

Unchanged current observations reproduce the same provider-visible prefix during
an ordinary tool loop. Known observation-sampling clocks are omitted from prompt
presentation, not from the source records; semantic revisions, expiry, grants,
source identities and fresh private request bindings remain intact. Each request
still reads current context, and existing final revocation/currentness checks and
exact-fit refusal/refit rules still apply.

A real context change, acquired evidence, new input, lost receipt, resume or
compaction may deliberately replace that prefix. The provider owns native
reasoning validity and selective invalidation against its actual system, tools
and message envelope. Unified neither edits signed thinking nor replays old
observations to make it valid. This is not append-only continuity across turns:
necessary invalidation can lose reasoning and incur provider latency/token costs.
Host and provider qualification must distinguish unchanged-prefix preservation
from successful requests that discarded incompatible reasoning.

## A deliberate model change in an existing conversation

The ordinary measured, after-turn Context policy owns continuation across model
changes. A saved checkpoint for another model stays inactive; it does not make
rebuilding or counting the entire archive a prerequisite for answering. Context
selects complete bounded exchanges from the preserved originals and measures the
actual target request. When exchanges are omitted, the agent receives explicit
incomplete-history guidance and must inspect saved history before relying on
missing evidence or repeating an action. An estimate chooses what to measure;
only the exact request's measured fit permits dispatch.

Ordinary Send does not rearm an earlier failed or uncertain recovery, spend its
remaining allowance, or activate its candidate. Its journal remains unchanged.
A fresh explicit recovery command or the existing one-Send recovery allowance
still uses the recovery protocol below. An uncertain installation still prevents
restoring or replacing its candidate; it does not erase canonical history.

Normal later Context maintenance may save a complete checkpoint for the current
model through the existing writer. The target export must validate against the
current originals, model and configuration, and the retained source file must
still match. Until then the old checkpoint stays intact. No historical recovery
is relabeled successful, and reopening the chat uses the newly saved target
checkpoint without repeating the old transition.

The picker records only the final saved intent. Browsing a conversation's models
uses the local catalog. Explicit Refresh can query that connection's model list.
Neither browsing nor changing a choice admits a turn or prepares history.
For large prior input, the client can describe a known cache or history cost
before a change takes effect. The hint uses completed foreground usage, cached
or mounted provider capabilities and, when available, a verified native-only
history size. Saving requires no extra confirmation. Hints grant no authority.

On a genuinely admitted foreground turn the same ordinary fitting path applies to
an already active or newly started worker. Opening the chat, steering and
automatic job or scheduled continuation do not create a fresh recovery grant.
Saving and resubmitting an edited human message also admits a new foreground
turn. Only after the canonical history revision commits may its exact new input
use the already saved, verified model choice for transition preparation. The
worker binds that human edit to its original operation, selection revision and
Stop boundary; the actual delivered generation must still match. Merely opening
an editor, changing history through another control, or observing an interrupted
edit grants no transition and never resubmits the earlier input.
Identity includes the mounted connection, model and applicable options. During
explicit recovery the target provider can locally qualify a complete native checkpoint for reuse.
The standalone OpenAI Responses window stays intact across qualified Astra
and Sol switches; the direct Anthropic adapter preserves the signed block
across qualified Claude switches. The source boundary, scope and target fit
must validate before installation. Reuse consumes zero additional compactions.

A completed plain-text summary can also travel with an explicit model change
on the same verified connection when the destination lacks an exact request
counter. Unified binds the saved summary to the connection that produced it.
On a fresh ordinary Send, it checks that binding, the saved source prefix and
configuration, and the selected destination. The source checkpoint stays on
disk while the destination receives the verified note and its retained history.
Only a successful foreground response to the request carrying that note permits
the writer to save it for the new model. The input, selection, source and Stop
state must still match at that point. A later worker can then reopen the new
model's checkpoint without regenerating the covered history.

A failed or interrupted request leaves the original checkpoint available.
An older complete text checkpoint without connection provenance can travel as
readable conversation history on a fresh Send with an explicitly selected
connection and model. Its saved provider instance must match that selection,
and its digest, canonical source prefix and summary configuration must validate.
This does not assert which account originally generated the note: the new Send
authorizes its use as history on the current verified connection. Absence of an
old origin marker alone must not trigger a full-history rebuild. The original
checkpoint stays intact until a confirmed target reply actually used the note;
only then may the writer bind it to the target for later continuation.
Partial notes, opaque provider state and present but invalid or mismatched
origin proofs retain their existing recovery paths.

When native reuse is unavailable, ordinary Context uses original messages that
fit, or a validated readable checkpoint and its recent suffix that fit. If
explicit recovery requests summarization, it budgets for the target's instructions, tools, output
and intact recent exchanges. The resulting ordinary history summary identifies
older context; original messages remain available. An opaque vendor carrier
never substitutes for readable history on a different provider. A legacy
adapter can use the shared portable preparation path without implementing
a native method. The existing call allowance bounds work when a very large
prefix needs more than one request. Target preparation never falls back to a
different model or a larger cost tier.

For explicit recovery and hosts using foreground reconstruction, the existing
recovery journal binds the source checkpoint, canonical prefix,
selection revision, target options, execution input and Stop/configuration
boundaries. Target work is detached from the accepted source state. Native and
supported portable compaction share the configured `summary_max_calls` allowance
(default 16) for the whole transition, with a durable reservation before each
logical paid call. Repeated preparation and restarts do not reset it. Provider
SDK retries retain their own bounded policy: a logical-call bound is not a claim
about physical HTTP requests or exactly-once billing. Completed acknowledged
progress survives; unknown paid calls never automatically replay.

After every base reservation is confirmed as native compaction and its native
checkpoint is saved, an exhausted model transition can offer one additional
allowance for that exact transition.
The `context.recovery.status` action (every origin) and a `runtime.control`
`context.recovery.status` call from any origin other than a person (`ui` or
`user`) are passive reads. They never prepare, start, retire or replace a
runtime. Without a current ready worker they return the saved record with
`workerActive: false` and no offer.
A person's `runtime.control` `context.recovery.status` call is different. It
applies pending configuration and prepares the chat's runtime when necessary, so
a cold or stale paused chat can still show "Continue preparing this chat". It
runs no model and submits no input.
That `runtime.control` read and a passive read of a ready worker return
`allowanceOffer` with an
opaque `offerId`, `expectedInterruptionRevision` and `maxAdditionalCalls` (32).
A fresh ordinary human `conversation.send` can include the original `sessionId`,
that Stop revision and `recoveryAllowance: {offerId, additionalCalls}`. The amount
must be an integer from 1 to 32. The native owner verifies the offer, source
checkpoint and original prefix, selected model and account, tool configuration,
idle admission, and the new Send. It records the authorization with that input
before reserving a paid call. A changed Stop or selection requires a current offer.
Duplicate delivery returns the original receipt. A retry, steering input, peer
message, schedule or later Send cannot use the authorization.

Status includes the number of unresolved logical calls in `unconfirmedCalls`
when that number is positive. If a native transition stopped with one
unconfirmed final reservation and an intact checkpoint for its previous
completed parts, the same approval can resume from that checkpoint. Its
`maxAdditionalCalls` is limited to the unused part of the original allowance.
Unified keeps the uncertain reservation and counts it against that allowance.
The new Send can reprocess the remaining source; the uncertain call's outcome
stays unknown. The bound is single-use and the rest of the original allowance
does not carry over to another Send. Missing progress, an ambiguous install, or
additional unresolved reservations suppress the offer.

The original `maxCalls` stays in the journal. Status reports the additional calls
authorized and used separately. The extension covers native compaction for
that input. Portable summarization keeps its configured allowance.
An opted-in component advertises version 2 via
`context.recovery.additional_call_allowance` and validates the separate grant.
The host keeps the previous confirmed calls and the last written partial result.
Reading status, opening the chat, and restarting consume zero calls.
An uncertain target call without an installation candidate does not prevent
ordinary continuation under the fully revalidated source identity. Its journal
and target-call fence remain intact. Source validation is passive after the
necessary restore; repeated preparation must not reset paid progress, a failure
latch or its retry cooldown. With no source checkpoint, a different safe empty
canonical identity may continue ordinarily without rearming the uncertain target.
A known refused preparation with no call
reservations, no progress and no installation effect may be prepared again only
on a new genuine foreground input under the same binding and cumulative budget.
That effect-free retry may use a newly authorized tool/request contract, retaining
the prior failed preparation's provenance in the existing journal. Paid progress
and uncertain effects cannot use this exception.
A human can request a separate one-Send comparison when a qualified worker
generation moved the host-selected skill cache. Supply `cacheMoveFromGeneration`
to `context.recovery.status`. The worker substitutes that qualified generation's
canonical `foundation/cache/skills` path into only the tool-skills defaults
injected on the current mount. The reconstructed full raw contract must hash to
the saved legacy digest. Both qualified generations must select the same verified
skill package and tracked source contents. The current POSIX verifier accepts
empty cache directories or identical sets of at most 64 empty private lock
files. Links, populated caches and ambiguous evidence suppress this option.

The separate `cacheMoveOffer` supplies the previous and current generation
IDs, both contract digests, the slot count, cache comparison and a
`cacheMoveId`. A new ordinary Send acknowledges that particular change by
including `cacheMove: {cacheMoveId, fromGeneration, toGeneration}` inside
`recoveryAllowance`. The worker verifies the evidence again at admission and
when binding the new input. It retains the complete prior contract digest and
stores the verified move together with the existing one-use grant, before any
additional reservation. The actual worker uses the current cache. Historical
effective contracts record the former physical path without recording whether
a user or the host originally supplied it. This separate choice authorizes the
observed change in either case. A budget-only acknowledgment permits only the
ordinary identical-contract continuation.

Reusing paid progress or a candidate still requires its exact canonical prefix.
A known failed/refused preparation with no reserved calls, progress, candidate
or installation effect may instead prepare the current source after a genuinely
new human input, including edit-and-resubmit. Validate the accepted checkpoint
against current canonical history first, retain the former source and admission
in the existing preparation provenance, and keep the same cumulative allowance.
An obsolete source that contributes no work must not block that new preparation.
This does not authorize changing originals, replaying uncertain calls or renewing
spending after a failure that had effects.

Eligible confirmed-progress continuation and exact candidate readback on a
genuinely new authorized foreground input bind the current interruption epoch
after current ownership, selection, contract and canonical-source guards. They
retain prior epoch/provenance and cumulative paid reservations. A newer Stop
counter alone never renews an old input, clears Stop, or permits UNKNOWN replay.

The complete target request must fit under the unchanged allowance. Immediately
before installing its derived checkpoint, recheck source, selection, options,
configuration, execution ownership and Stop. One atomic checkpoint write and
exact digest readback precede activation. A lost installation acknowledgement
requires a new legitimate foreground input and exact candidate-digest
reconciliation; it cannot repeat a paid call or rewrite the candidate.
If original history already fits, report **prepared originals**, not checkpoint
installation: buy no compaction, preserve the old checkpoint inactive, and
activate only the guarded measured target view. Later ordinary target
compaction retains its normal trigger policy.
The settled zero-paid disposition is reusable after cold startup or within a
tool continuation without another selection or new transition campaign.
Current identity, saved choice/account, exact retained checkpoint, canonical
prefix and an empty derived unit must verify; an old identity-only marker cannot
hide changed source/configuration or a foreign active summary/paid partial.
Current ordinary request fitting still applies, with ordinary target compaction
and persistence enabled. An ordinary target failure/cooldown latch without a
derived result is not a foreign derived unit: preserve that latch and let the
ordinary retry policy decide, without rearming the settled transition.

Model-transition preparation does not expand image-input eligibility. In the
selected OpenAI generic-image route, a provider-owned native compaction carrier
prevents stored-image projection, including after target-side native regeneration.
The request uses the existing **Image unavailable** warning and supplies no stored
pixels; canonical history and image references remain intact. Fitting original
history may retain supported image projection. Successful text continuation does
not mean the model saw those images: continue only work that does not need their
pixels, or use a separately supported image workflow. Do not edit opaque native
state or automatically change compaction strategy, model, endpoint or cost tier
to restore images. A checkpoint installation acknowledgement and Foundation's
canonical-image acknowledgement are separate boundaries; neither proves the other.

An invalid same-identity checkpoint may be reconstructed from canonical
originals through ordinary preparation. It is never transition provenance.
Older saved explicit model selections without a revision acquire one stable
revision only after verification of the mounted connection; restoring a default,
an absent selection or an explicit null fork revision does not grant admission.
Bundle conversion must retain that explicit null after resetting bundle controls,
including a later in-place bundle change that keeps the fork's inherited model
pin; account-binding fields from the source execution are not copied as admission.
If an older fork or portable control schema omitted the revision, retained canonical
fork metadata still prevents the inherited pin from being migrated as a legacy
choice. A new ordinary human Send can recover a choice explicitly applied on
that fork when its host selection has a saved connection binding created by a
local choice. Fork creation and transfer do not copy this binding. The idle worker verifies
the selected options and mounted account again and restores one stable revision.
A fork with only an inherited pin or missing account binding still needs a new
explicit selection. This admission
rule does not claim portable transfer of the recovery journal or its paid ledger.
Historical explicit-recovery dispositions are not fresh recovery commands, and
must not skip a separate model-transition check. An effect-free failed or refused
generic recovery may coexist with an eligible new transition. A new ordinary
human Send, including a committed human edit-and-resubmit, with an explicitly
chosen different model may also supersede a recognized manual recovery in a
failed, refused or unknown terminal state when
its accepted source checkpoint validates against current canonical history,
and it has no candidate or installation receipt. The unused earlier attempt's
prefix need not match: none of its work supplies the new preparation. The new transition durably
binds that decision to the exact retained attempt, source, selected connection,
input and current Stop/configuration boundaries before preparing the target.
The earlier attempt, partial progress and unknown paid outcomes remain unchanged
as evidence; none is replayed, declared successful or installed by this decision.
The new target preparation has its own ordinary bounded allowance, which retries
and restarts cannot renew. This does not authorize bypassing another unresolved
model transition, an active recovery, an uncertain checkpoint installation or an
invalid source. Users need no recovery copy or extra confirmation for this
eligible model change. An unreadable journal may
allow ordinary fitting from canonical history, never derived-state activation,
journal replacement or renewed transition spending. A selected model alone does
not make that ordinary fallback an explicit recovery or a successful transition.
Missing transition intent tells the person to choose an explicit connection/model
and send a new ordinary message. When the installed Context lacks transition
support, ordinary sends and explicit recovery identify that capability gap. The
user can reselect the previous connection and model or update Managed Context
and send again. The host retains the original checkpoint. A rejected foreign
checkpoint needs a compatible validated source and preserved originals. Generic explicit recovery
is not a salvage path for that rejected foreign provenance, and known rejection
cannot arm a new generic recovery command. Returning to the previous model works
only if its source still validates; choosing a model does not repair corruption
or changed history. Default drift, peer/control input, schedules
and retries do not authorize a new paid transition campaign. This is not general
self-repair for every historical conversation or input route.

Only participating roots declare the host-managed transition policy. Other
Context consumers retain supported ordinary preparation, including one-window
native or existing portable generation when no durable writer participates.
A nonparticipating durable host with only a zero-argument checkpoint writer
cannot atomically retain old and staged target units: fitting originals remains
zero-paid, but oversized replacement is refused before generation with an
actionable persistence limitation. This is not an automatic memory-only
downgrade, native batching fallback, or permission to discard uncertain progress.

An unchanged full fork may carry a prefix-bound accepted checkpoint, but never
the source recovery journal, execution ownership or call reservations. Partial,
readable-recovery and configuration-converted forks retain originals only.
Forking itself runs no provider work. A checkpointless historical fork needs
its own explicit saved target choice and new foreground input for bounded
canonical-originals preparation; it cannot invent a valid old checkpoint.
These are offline-qualified mechanisms, not a claim of live device recovery,
complete archive migration, or model summary quality.

The host publishes the read command ID as `readCommandId` on the `runtime.control` projection of `context.recovery.status`. A client can use it with the command receipt to identify the result when other activity reads the same control.
