# Realtime voice transport boundary

Status: extraction design, not a published Constellation protocol or package.
Unified implements the HTTP adapter below; a future `amplifier-platform-realtime`
can implement this boundary without importing Unified services or state.
The [five-role mapping](../architecture/VISION.md#constellation-boundaries)
remains authoritative: transport is not a new Conversation or Agent Instance.

## Responsibility

`RealtimeVoiceTransport` connects a client audio channel to a voice provider.
The Experience owns microphone permission, controls, playback, and presentation.
The Conversation owns shared messages; the Agent Instance owns accepted work.
The host owns credentials, authorization, and admission to those owners.
Provider events stay inside adapters rather than becoming application APIs.

## Operations

| Operation | Input | Result |
| --- | --- | --- |
| `connect` | conversation/client identity, media offer, provider preference, `micMode` | call identity, media answer, actual provider/model/mode |
| `ptt.begin` | active call identity | clear pre-hold audio, hold narration, interrupt active voice output |
| `ptt.commit` | active call identity | accepted control send, not a completed response |
| `ptt.cancel` | active call identity | discard buffered input/cancel voice generation where supported |
| `delegate` | call/conversation identity, request identity, user request | accepted input identity, then separately correlated progress/result |
| `end` | call or connecting-attempt identity | closed/finalized status; stops listening and pauses unfinished work |

Each control names its call; a delayed control must not affect a replacement.
Reject invalid input before provider I/O. Reject stale/closed calls with conflict.
Serialize manual turns with call replacement and response narration.
Do not retry an uncertain commit: a successful send may already have taken effect.
Report transport acceptance, provider completion, playback, and work separately.

## Microphone policy

`micMode` is exactly `push_to_talk` or `open_mic`.
An omitted `micMode` on `POST /api/voice/connect` always means `open_mic`,
even when saved `voice.mic_mode` is `push_to_talk`. Legacy web/mobile clients
omit the field and have no PTT controls, so their provider selection and VAD
remain unchanged. `GET /api/voice/config` and `voice.configuration` still
expose the saved preference as `micMode`; PTT-capable clients read it and
explicitly pass `micMode: "push_to_talk"` when connecting.
Desktop experiences should explicitly select `push_to_talk` by default;
open mic there requires deliberate opt-in. Saving a preference never changes
a running call or the omission rule. Clients must implement the selected mode
before offering or saving it.

For push-to-talk, the client starts with its local microphone track disabled,
enables it only while the user holds the control, and disables it immediately
on release, focus loss, cancellation, or teardown. The host cannot gate a remote
WebRTC track. Key-down sends `begin`, release commits buffered speech, and
cancel discards it.
Do not grant microphone permission, activate open mic, or register global
shortcuts merely because an agent or behavior requested a call.
In open mic, preserve provider VAD and existing interruption preferences.

## Provider adapters

Realtime retains input transcription and sets input `turn_detection: null`
for push-to-talk. Begin holds backend narration and sends `input_audio_buffer.clear`
to discard pre-hold ambient audio; it cancels active generation and clears playing
output only when present. Commit sends `input_audio_buffer.commit`, then
`response.create`, reserving the response slot until `response.created` or an
error arrives. A commit while responding or awaiting creation returns 409
`response_in_progress`; uncertain sends are not retried.
Cancel sends `input_audio_buffer.clear` and sends `response.cancel` only for an
active or awaiting response, releases the reservation, and lets deferred
narration resume when idle. Provider errors also release an awaiting reservation.
Open mic keeps `server_vad` and its existing auto-response settings.
Audio still travels over the primary media channel, not the host sideband.

GPT Live uses its documented continuous-audio startup schema without Realtime
turn-detection fields. Its documented sideband has mute/unmute, not manual
audio commit or frontend response cancellation. Explicit Live + push-to-talk
therefore fails closed before session creation; auto + push-to-talk selects
Realtime, without falling back to Live. Live + open mic remains unchanged.
Do not invent events or claim unsupported control was accepted.
See [Live server controls](https://developers.openai.com/api/docs/guides/voice-server-controls?api=live)
and [session configuration](https://developers.openai.com/api/docs/guides/live-conversations).

## Credentials and authority

Provider API keys remain on the host, isolated from browser/native payloads,
transcripts, shared state, delegation messages, errors, and diagnostic exports.
Authenticate controls through the serving host's existing origin/client rules.
This design does not widen restricted native companion permissions.
Adapters receive credential access through host injection, not Unified imports.
Call identity identifies a resource; it is not an authorization credential.
Interrupting voice does not cancel accepted agent work. Continuous listening is only while the voice session is active; explicit hangup stops listening and pauses unfinished work.
Delegated stop requests use the Agent Instance's existing authorized controls.

## Desktop Copilot delegation

Highlight/circle/annotate requests delegate to Amplifier, never a voice-side tool.
Amplifier discovers current Reach and `ink.*` schemas and checks permissions.
The opt-in Desktop Copilot behavior selects deterministic computer control;
it does not become a transport dependency or change ordinary chat defaults.
Observe only authorized targets, honor redaction, and keep secrets out of ink.
The host owns overlay exclusion and synchronized click-through input leases.
Persistent answer ink and transient progress remain distinct from voice playback.

## Unified binding and qualification

`POST /api/voice/connect` accepts `micMode`; connect/config responses report it.
`POST /api/voice/ptt` accepts `{id, action: "begin" | "commit" | "cancel"}`.
It returns `{accepted, id, action, micMode}` or a 400/409/502 error.
`voice.configure` persists mode independently of credential-source changes.
Focused tests cover adapter payloads, settings, authentication, stale calls,
and unchanged defaults. They do not establish live speech, microphone gating,
cross-channel audio/commit ordering, or provider account availability.
Real-call/device acceptance is still required before claiming those outcomes.