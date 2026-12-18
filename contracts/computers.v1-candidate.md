# Computers through Amplifier Reach — v1 amendment (CANDIDATE)

- **Status:** CANDIDATE AMENDMENT (sibling proposal; locked target untouched)
- **Target locked contract:** [Computers through Amplifier Reach — v1](computers.v1.md) pinned at commit `3a3bafaa1` (`3a3bafaa1b2f1001a7414478d87881018c8f18da`)
- **Companion DRAFT contract:** [Execution environments — v1 (DRAFT)](execution-environments.v1-candidate.md) — single canonical owner of execution isolation, network policy, credential brokerage, and state-reset promises ([Component boundaries CB3](component-boundaries.v1.md))
- **Parent:** [Unified family vision](../docs/architecture/VISION.md) and [Client experience (CX8)](client-experience.v1.md)

No locked contract has been modified and no `amplifier-core` change is required.

## Evidence motivating this amendment

### Measured live

- **Fresh-install OOTB audit (`amplifier-unified 0.145.9`, stock consumer macOS):**
  On a fresh isolated `--data-dir` boot, `computers.status` returned `devices: []` even though Amplifier Reach (`120 MB`, v0.6.8) is already bundled in `runtime/reach/package`. Cold startup left `0` ready devices, `0` enabled environments, and `0` installed platform smart tools, forcing everyday users through manual setup and host OS Accessibility/Screen Recording dialogs even when an agent only needed a separate headless browser or an isolated local VM.
- **Apple Silicon HVF execution check (`runtime/sandbox/bin/qemu-system-aarch64`, QEMU 11.1.4):**
  Verified `com.apple.security.hypervisor: true` is already signed on the bundled QEMU binary; ran live HVF (`HVF cumulative execution time: 0.347s`, zero TCG fallback), booted UEFI, and suspended/resumed in `514 ms` (`1047.6 MiB/s`).

### Source-inspected as feasible (not yet demonstrated end-to-end)

- **Host-private Reach-in-Sandbox transport:** `sandbox-computer` (`src/sandbox_computer/engines/network_stream.py` and `src/sandbox_computer/engines/gateway.py`) implements a zero-NIC multiplexed virtio-serial gateway capable of hosting a host-private channel for Reach; end-to-end Reach-inside-Sandbox execution has not yet been demonstrated.
- **Forwarded-port host check in Reach:** `amplifier-smart-tool-reach` (`common/amplifier_reach/server.py:105-109`) currently returns `403 host_rejected` when the request `Host` port differs from `handler.server.server_port`, which must be updated before Reach operates over a forwarded guest-to-host transport.
- **Cross-platform Sandbox host support:** `sandbox-computer` (`src/sandbox_computer/engines/network.py:19-20`) is currently Linux-host-only (`platform.system() == "Linux"` + `ip` + `pidfd`), and `src/sandbox_computer/engines/qemu.py:66` probes `/dev/kvm` unconditionally on macOS; both require implementation before cross-platform VM acceptance is met.

## Proposed exact diffs against `contracts/computers.v1.md` at `3a3bafaa1`

### Change 1 — `## Setup and settings` (first paragraph): self-provisioned separate browser, private computer, and inline live-computer escalation

#### Current text

```markdown
A ready installation is reused without another dashboard or permission ceremony.
When setup is needed, Unified integrates Amplifier Reach's existing setup into
the guided journey for the selected computer. A fresh full native installation
configures local computer/browser use by default and guides required OS consent;
denied optional access leaves a usable installation with truthful capabilities.
Native installers share the selected released component and installation
owner. They preserve app identity and existing grants; they do not launch competing
helpers or register a second owner of the same browser extension.
```

#### Replacement text

```markdown
A ready installation is reused without another dashboard or permission ceremony.
When setup is needed, Unified integrates Amplifier Reach's existing setup into
the guided journey for the selected computer. A fresh full native installation
configures local computer/browser use by default and guides required OS consent;
denied optional access leaves a usable installation with truthful capabilities.
Without invoking **Link computer** or requesting host Accessibility or Screen
Recording permissions, Unified may automatically prepare two host-owned local
targets: (1) a **separate browser** (a host-local headless Amplifier Reach
browser that shares the host network and loopback, does not touch the person's
desktop or signed-in tabs, and is never labeled VM-isolated), and (2) a
**private computer** (**Amplifier's own computer**, an isolated local VM running
Amplifier Reach over a host-private channel). Execution isolation, network
policy, credential brokerage and reset semantics for these targets are owned
canonically by [Execution environments](execution-environments.v1-candidate.md)
rather than duplicated here. When a task genuinely requires the person's live
desktop or signed-in browser, Amplifier presents one concrete action in the
conversation that launches Amplifier Reach's guided setup for the required OS
consent steps; work resumes only after observed readiness and renewed target
validation, never replaying uncertain effects, and declining leaves separate-browser
and private-computer capabilities intact and truthful. Native installers share
the selected released component and installation owner. They preserve app
identity and existing grants; they do not launch competing helpers or register a
second owner of the same browser extension.
```

### Change 2 — `## Setup and settings` (second paragraph): unified **Settings → Computers** surface, **Forget this computer** confirmation, and peer headless-linking boundary

#### Current text

```markdown
**Settings → Computers** lists connections and their observed readiness. One
**Link computer** journey verifies the peer, presents monitoring/workspace and
supported computer/browser access together, and invokes each legitimate grant
owner. **Manage access** revisits capabilities for that same verified identity.
The composer selects among those computers. Setup reports the
specific unfinished OS step or unavailable session rather than exposing internal
transports, credentials or test evidence. A setup handoff is authenticated and
short-lived; bearer credentials never appear in browser URLs, transcript or tool
arguments. A linked Unified instance is not implicitly a control connection.
An approved subset remains usable when another capability is unavailable or
declined. Matching names never merge identities, and linking never copies
credentials or grants reverse control. Headless linking uses explicit operator
approval and does not install a display or expose control by default.
```

#### Replacement text

```markdown
**Settings → Computers** lists personal, linked and persistent private computers
(such as **Amplifier's own computer**) alongside their observed readiness using
plain, outcome-oriented labels rather than internal policy or runtime jargon.
Everyday computer selection does not require a separate buried `Environments`
settings tree, and per-run disposable clean-rooms remain internal execution
targets outside the user-facing computer picker. **Amplifier's own computer**
provides a **Forget this computer** control that requires explicit confirmation
and reports a clear reset and recovery state (per [Client experience CX8](client-experience.v1.md));
state-wipe, network and credential-isolation guarantees follow
[Execution environments](execution-environments.v1-candidate.md). One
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
```

### Change 3 — `## Acceptance` (append four acceptance items)

#### Current text

```markdown
- Installed dependency/import and frontend checks prove the retired controller is
  absent. Package smoke uses the published artifacts; source-only success is separate.
```

#### Replacement text

```markdown
- Installed dependency/import and frontend checks prove the retired controller is
  absent. Package smoke uses the published artifacts; source-only success is separate.
- A fresh consumer install exposes a ready local separate headless browser without
  requesting OS Accessibility or Screen Recording permissions, without touching the
  person's desktop or signed-in tabs, and without labeling that host browser
  VM-isolated.
- A task assigned to **Amplifier's own computer** operates Amplifier Reach inside
  an isolated local VM without disturbing the person's mouse, keyboard or open
  windows and without invoking **Link computer**; per-run disposable clean-rooms
  do not appear in the user-facing computer picker; **Forget this computer**
  requires explicit confirmation, shows clear reset/recovery state, and wipes
  persistent guest state per [Execution environments](execution-environments.v1-candidate.md).
- Escalating to the person's live desktop or signed-in browser starts from one
  Amplifier action in the conversation that guides the required OS consent steps,
  resumes only after observed readiness and renewed target validation without
  replaying uncertain effects, and leaves separate-browser and private-computer
  capabilities intact and truthful if declined.
- Linking a remote headless peer still refuses control until explicit operator
  approval is recorded; local private-computer provisioning never relaxes
  peer-linking or physical-desktop grants.
```

## What remains unchanged in `contracts/computers.v1.md`

- **One execution owner:** Amplifier Reach remains the single browser and desktop capability owner; Unified uses its public boundary and never copies its controller, extension, installer, or permission model. Provider credentials stay caller-side.
- **Physical desktop and personal browser consent:** Controlling the person's live desktop or signed-in browser still requires explicit OS/user grants; browser-only access can never gain desktop, file, or program authority through any fallback.
- **Linked-device boundaries:** A linked Amplifier instance is never implicitly a control connection; matching names never merge identities; linking never copies credentials or grants reverse control; remote/peer headless linking still requires explicit operator approval.
- **Work, interruption, view-only fallback, and retirement:** Conversation target isolation, human-activity yielding, Interrupt fencing, view-only **Share screen** fallback, and complete retirement of legacy built-in UI-use controllers remain strictly unchanged.

## Ratification decision

- **Decision requested from intent steward:** **ratified**, **ratified as edited**, or **declined (with reason)**.
- **Publication gate:** Sibling candidate only; `contracts/computers.v1.md` remains locked and unmodified at `3a3bafaa1` until explicit ratification and publication authorization. If ratified alongside promotion of `execution-environments.v1-candidate.md`, links to `execution-environments.v1-candidate.md` update to `execution-environments.v1.md`.

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-18 | Initial narrow amendment candidate adding self-provisioned private computers and inline personal-computer escalation. | Live `0.145.9` fresh-Mac OOTB audit and Apple Silicon HVF check; acceptance checks are proposed obligations, not yet release evidence. |
| 2026-12-18 | Revised to Converge §5 exact fenced `Current text` / `Replacement text` diffs pinned to `3a3bafaa1`; separated measured-live vs source-inspected-feasible evidence; distinguished separate browser (non-VM) vs private computer (VM-isolated); excluded disposable clean-rooms and internal jargon from user-facing picker; required explicit confirmation + recovery state on **Forget this computer**; scoped inline escalation to one Amplifier action guiding OS consent with post-readiness target revalidation; referenced `execution-environments` as single canonical owner. | Protocol-authority, Astra 6.3, and Fable 5.2 review findings against `contracts/computers.v1.md` (`3a3bafaa1`), `contracts/client-experience.v1.md` (CX8), and `contracts/component-boundaries.v1.md` (CB3). |
