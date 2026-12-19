# Optional capability connections — v1

This experimental API retains generic client enrollment, identity and ping delivery.
It is not the computer-control interface. [Computers](computers.v1.md)
replaces the former browser execution domain and bundled extension. Native chat-client
pairing is separate from both APIs.

## Identity and enrollment

`GET /api/connections/v1` advertises supported version, relative paths and capability
descriptions without disclosing devices, credentials or conversation data. Clients
use proof-bound enrollment (`name`, `appId`, SHA-256 verifier challenge and requested
grants), then redeem an approved request with its verifier. Labels are not signed
application identity. Pending requests expire; a lost token reply can be retried with
the same proof while the request remains valid.

The signed-in owner approves the requested capability through the host's existing
connection setup. Session-bound CSRF proof protects cookie-authenticated changes.
Scoped `amd_` credentials address only the connection's own endpoints; they cannot
read chats, owner settings or credentials and do not fall through to an owner cookie.
Only credential hashes persist. Revocation removes access; credentials and grants
are never translated into computer-control authority.

## Capability and availability

`connection.ping` is the remaining built-in capability: a bounded connectivity check
with no local file, browser, desktop or chat access. Unsupported grants/actions are
rejected. Old `browser.observe`, `browser.act` and `browser.task` enrollments do not
execute browser work, advertise ready control targets or grant access to the selected
computer-control component. The bundled old control extension and its installation
route are retired.

A client heartbeat names its instance and bounded target inventory. Admission checks
the actual published grants/capabilities and exact target revision. Readiness expires
without contact; a restarted host keeps enrollments but requires fresh presence.
The owner can inspect and revoke connections. Saved configuration alone is not proof
that a client, target or capability is available.

## Delivery and recovery

An operation names a unique ID, device, target, revision, action and arguments.
Repeating its ID and identical input returns the same receipt; conflicting input is
rejected. A delivery lease binds the client's result to the accepted operation.
Admission is not completion. Receipt states distinguish queued, delivered, completed,
failed, cancelled and unknown outcomes.

Already delivered effects are not automatically redelivered. Client replacement,
transport loss, expiry or host restart can leave an outcome unknown; a matching late
receipt can resolve it. Retained historical browser-effect receipts remain evidence,
not permission to replay the retired operation. Revocation/cancellation stops queued
work and cannot undo completed effects or prove an in-flight effect did not happen.

Side-effect-free observations may use expiring in-memory receipts. They do not consume
the durable effect ledger or prove a prior action. Eviction never invents completion.
A missing observation may be requested again; an uncertain effect must be inspected.

## Transport and credential lifecycle

Clients keep credentials in private local storage. Rotation uses a durable random
request identity and a bounded previous-credential recovery window; a lost reply
cannot strand the caller or turn revocation into access. Trusted HTTPS is required
outside the development loopback exception. Origins and redirects are validated;
ordinary web pages gain no cross-origin owner authority.

This transport is neither a remote shell nor an alternative browser/desktop
controller. Chat connections and linked-instance discovery also do not implicitly
become computer-control channels.

## Acceptance

Qualify the independent ping client, proof-bound enrollment, lost-response recovery,
rotation/revocation, heartbeat expiry, instance replacement and credential isolation.
Explicitly test rejection of old browser grants/actions and preservation of existing
receipts without replay. Computer actions and their platform evidence belong to the
selected computer-control integration ([Computers](computers.v1.md)), not this legacy
generic transport.

The original browser PoC and its acceptance remain historical evidence in
[the pre-retirement contract](https://github.com/microsoft/amplifier-unified/blob/8054cfe27b15feb3b824292e559f5a3827461634/contracts/device-connections.v1.md).

## Changelog

- **2026-12-19:** Abstracted specific computer-control implementation references into the selected computer-control component governed by [Computers](computers.v1.md); all enrollment, non-translation, retirement and acceptance guarantees are unchanged.
