# Computers — v1

Parent: [Unified family vision](../docs/architecture/VISION.md). Approved direction:
replace Unified's browser and desktop controller with one selected computer-control
component. This contract describes the intended behavior; recorded package and host
checks establish which component releases and platforms have demonstrated it.
[Component projects](../components/README.md) records the current selected default
delivery.

## One execution owner

One selected computer-control component owns device connections, browser profiles,
desktop/browser actions, access modes, human-activity handling, setup and optional
decision inference. Unified uses its public interfaces and does not copy its
controller, extension, installer, permission model or action catalog. Ordinary
operations require no model provider. Optional intelligence runs in the selected
component's caller over those same operations; provider credentials stay caller-side,
outside the model and browser client.

Unified owns the conversation's selected computer, compact activity presentation,
optional preview and the connection to its existing tool system. A computer selected
in one conversation does not retarget another. Selection is a preference, not proof
that a device is ready or an input effect occurred. Changing it never silently
redirects already accepted work. Unavailable targets remain identified and recoverable.

## Setup and settings

A ready installation is reused without another dashboard or permission ceremony.
When setup is needed, Unified integrates the selected computer-control component's
existing setup into the guided journey for the selected computer. A fresh full
native installation configures local computer/browser use by default and guides
required OS consent; denied optional access leaves a usable installation with
truthful capabilities. Without invoking **Link computer** or requesting host
Accessibility or Screen Recording permissions, Unified may automatically prepare
two host-owned local targets: (1) a **separate browser** (a host-local headless
browser operated by the selected computer-control component that shares the host
network and loopback, does not touch the person's desktop or signed-in tabs, and
is never labeled VM-isolated), and (2) a **private computer** (**Amplifier's own
computer**, an isolated local VM running the selected computer-control component
over a host-private channel). Private computers use host-enforced isolation
(blocking host and local networks outside the guest by default) and never copy
host or provider credentials into the guest; model inference stays caller-side.
Destructive reset of a private computer requires explicit confirmation, reports a
clear reset and recovery state, and wipes persistent guest state (informative
cross-reference only, pending ratification: the companion `execution-environments`
draft covers broader multi-class execution policy). When a task genuinely requires
the person's live desktop or signed-in browser, Amplifier presents one concrete
action in the conversation that launches the selected computer-control component's
guided setup for the required OS consent steps; work resumes only after observed
readiness and renewed target validation, never replaying uncertain effects, and
declining leaves separate-browser and private-computer capabilities intact and
truthful. Native installers share
the selected released component and installation owner. They preserve app
identity and existing grants; they do not launch competing helpers or register a
second owner of the same browser extension.

**Settings → Computers** lists personal, linked and persistent private computers
(such as **Amplifier's own computer**) alongside their observed readiness using
plain, outcome-oriented labels rather than internal policy or runtime jargon.
Everyday computer selection does not require a separate buried `Environments`
settings tree, and per-run disposable clean-rooms remain internal execution
targets outside the user-facing computer picker. **Amplifier's own computer**
provides a **Forget this computer** control that requires explicit confirmation,
reports a clear reset and recovery state (per [Client experience CX8](client-experience.v1.md)),
and wipes persistent guest state without exposing host or provider credentials. One
**Link computer** journey verifies the peer, presents monitoring/workspace and
supported computer/browser access together, and invokes each legitimate grant
owner. **Manage access** revisits capabilities for that same verified identity.
The composer selects among those user-facing computers. Setup reports the
specific unfinished OS step or unavailable session rather than exposing internal
transports, credentials or test evidence. A setup handoff is authenticated and
short-lived; bearer credentials never appear in browser URLs, transcript or tool
arguments. A linked Unified instance is not implicitly a control connection.
An approved subset remains usable when another capability is unavailable or
declined. Matching names never merge identities, and linking never copies
credentials or grants reverse control. Remote or peer headless linking uses
explicit operator approval and does not install a display or expose control by
default; local host-owned separate browsers and private computers provisioned by
this host are exempt from the peer headless-linking ceremony and never relax
peer-linking or physical-desktop grants.

## Work, interruption and recovery

The chat shows what is being used and offers **Interrupt**; preview is optional and
collapsed initially. Screenshots and observations preserve source identity, geometry,
timestamps and partial results through the model/tool boundary. Visible indicators
must not obscure the pixels the agent needs. An agent's requested target remains
bound to its device/window/tab; UI presentation does not grant broader access.

The selected computer-control component yields when the person uses the computer and can retry after idle.
Interrupt cancels current work and fences its queued input. It does not create a
persistent stopped state or require human Resume before a new attempt. A later
attempt observes current state and uses a fresh work identity. It never revives
old input or blindly repeats effects whose outcomes are unknown.

Interrupt has an independent delivery path while a long operation or model call is
pending. Cancellation preserves completed effects and reports uncertainty about an
already dispatched effect. Long useful tasks are not cut off by generic short
request timeouts; connection failures and genuinely stalled transport still produce
recoverable errors. Neither success prose nor an accepted dispatch proves the
application result: observation/readback does.

Browser content is data, not authority. Model-specific tool results, image geometry,
action order and requested confirmation signals survive the adapter. An actual
required decision is asked concretely in the conversation; there is no additional
Unified approval ritual for ordinary authorized computer work. Browser-only and full
computer access follow the selected computer-control component's active mode through
every fallback.

## View-only fallback

**Share screen** remains available in a browser without a helper. It shares pictures
for the conversation, not keyboard, mouse, DOM or machine access. The browser's own
source chooser and sharing indicator remain authoritative. Sharing ends when the
person stops it, its source ends, or its owning client/conversation closes; no
application timer requires renewal every fifteen minutes. Switching to control
uses the selected computer-control component, never an alternate built-in controller.

## Delivery and retirement

Unified selects a tested released computer-control caller and uses capability/version
readiness to describe its compatible helpers. A new independent release of the
selected component is usable through that public boundary without copying its
behavior into Unified. Packaging selects exact defaults and preserves independent
update ownership; [Component projects](../components/README.md) records the current
selected default.

The old UI-use tools, computer-use bundle, browser-control extension, controller
hooks and their setup/settings routes are removed from Unified's default runtime and
package. Retained generic accounts, chat/native-client pairing and non-control
capability delivery do not imply old control access or become computer-control grants.
Old browser grants do not migrate silently. Unified removes retired built-in
controller modules, their owned instructions and operator children from composed
work plans, including transitive declarations, so they cannot reinstall or direct
work through the removed stack. It preserves
user-authored bundle files and unrelated tools. A new explicit request for a retired
controller explains the selected computer-control replacement; it does not silently
select another controller or replay old work.

Upgrade compatibility may retain inert import names and isolated health checks
required by already-published updaters. These expose no control tools, grants or
services and do not reactivate retired capabilities. Old update records retain
their original evidence while the new host recognizes only current features.

## Acceptance

- A fresh installed Unified package selects and operates the configured
  computer-control component through its actual agent connection; listing tools
  alone is insufficient.
- Mac, Windows and Linux checks record the installed artifacts, connection, selected
  target and observed browser/native result. Headless/private Linux coverage is
  distinguished from a physical desktop; unsupported OS/session surfaces stay explicit.
- An existing installation is reused; unfinished setup opens only the needed step.
  Two conversations keep distinct targets, including reconnect and unavailable devices.
- Human activity yields, idle permits fresh work, and Interrupt reaches a pending
  operation without reviving queued input. Unknown effects are inspected before retry.
- Preview and model responses retain real images; browser-only access cannot gain
  desktop/file/program authority through a fallback. Shared-screen fallback stays
  view-only and does not expire solely because fifteen minutes passed.
- Installed dependency/import and frontend checks prove the retired controller is
  absent. Package smoke uses the published artifacts; source-only success is separate.
- A fresh consumer install exposes a ready local separate headless browser without
  requesting OS Accessibility or Screen Recording permissions, without touching the
  person's desktop or signed-in tabs, and without labeling that host browser
  VM-isolated.
- A task assigned to **Amplifier's own computer** operates the selected
  computer-control component inside an isolated local VM without disturbing the
  person's mouse, keyboard or open windows and without invoking **Link computer**;
  per-run disposable clean-rooms do not appear in the user-facing computer picker;
  **Forget this computer** requires explicit confirmation, shows clear reset/recovery
  state, and wipes persistent guest state; guest probes confirm host and local
  networks are blocked outside the guest and zero host or provider credentials are
  copied into the guest.
- Escalating to the person's live desktop or signed-in browser starts from one
  Amplifier action in the conversation that guides the required OS consent steps,
  resumes only after observed readiness and renewed target validation without
  replaying uncertain effects, and leaves separate-browser and private-computer
  capabilities intact and truthful if declined.
- Linking a remote headless peer still refuses control until explicit operator
  approval is recorded; local private-computer provisioning never relaxes
  peer-linking or physical-desktop grants.

## Changelog

- **2026-12-19:** Abstracted specific computer-control implementation references into one selected computer-control component while preserving single execution ownership, retired legacy-stack removal, host-enforced private-computer isolation, caller-side inference, explicit confirmation, and peer-link invariants; current default delivery remains recorded in [Component projects](../components/README.md), and [computers.v1-candidate.md](computers.v1-candidate.md) stays intact as the historical 2026-12-18 decision record.
- **2026-12-18:** Ratified [computers.v1-candidate.md](computers.v1-candidate.md) amendment (PR #3164) adding Amplifier-provisioned separate browsers and private computers to the Computers model with host-enforced isolation, caller-side inference, explicit confirmation for **Forget this computer**, and one-action Amplifier escalation guiding OS consent steps.
