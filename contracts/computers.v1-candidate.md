# Computers through Amplifier Reach — v1 amendment (RATIFIED DECISION RECORD)

- **Status:** RATIFIED on `2026-12-18` (PR `#3164`; applied to [contracts/computers.v1.md](computers.v1.md) and retained as the amendment decision record)
- **Target locked contract:** [Computers through Amplifier Reach — v1](computers.v1.md) (baseline pinned at commit `3a3bafaa1`, `3a3bafaa1b2f1001a7414478d87881018c8f18da`)
- **Non-normative companion DRAFT cross-reference:** [Execution environments — v1 (DRAFT)](execution-environments.v1.md) — informative reference only; this amendment carries self-contained baseline obligations inside `contracts/computers.v1.md` and does not normatively delegate locked obligations to a `DRAFT`
- **Parent:** [Unified family vision](../docs/architecture/VISION.md) and [Client experience (CX8)](client-experience.v1.md)

Ratified and published to `contracts/computers.v1.md` on `2026-12-18` (PR `#3164`); no `amplifier-core` change is required.

## Evidence motivating this amendment

### Measured live

- **Fresh-install OOTB audit (`microsoft/amplifier-unified` at `3a3bafaa1`, packaged `0.145.9`, stock consumer macOS):**
  On a fresh isolated `--data-dir` boot, `computers.status` returned `devices: []` even though Amplifier Reach (`120 MB`, v0.6.8) is already bundled in `runtime/reach/package`. Cold startup left `0` ready devices, `0` enabled environments (`amplifier_web/default_environment_bootstrap.py:110,188` vs `amplifier_web/sandbox_environments.py:256,263`), and `0` installed platform smart tools (`amplifier_web/smart_tools.py:799,807,814-815`), while the new-chat composer hid the computer option (`microsoft/amplifier-client-web` at `93dbc7e`, `src/computers.jsx:192-199`), forcing everyday users through manual setup and host OS Accessibility/Screen Recording dialogs even when an agent only needed a separate headless browser or an isolated local VM. Phase 1 bootstrap/picker fixes landed in `microsoft/amplifier-unified#3162` (`0286d3e54`) and `microsoft/amplifier-client-web#275` (`e23d279`).
- **Apple Silicon HVF execution and suspend/resume check (`bkrabach/amplifier-smart-tool-sandbox` `116fce7` against bundled `runtime/sandbox/bin/qemu-system-aarch64`, QEMU 11.1.4):**
  Verified `com.apple.security.hypervisor: true` is signed on the bundled QEMU binary; ran live HVF (`HVF cumulative execution time: 0.347s`, zero TCG fallback), booted UEFI, and suspended/resumed in `514 ms` (`1047.6 MiB/s`), codified in `bkrabach/amplifier-smart-tool-sandbox` `116fce7` (`tests/test_macos_hvf_and_reach_bridge.py:298`, `test_live_apple_silicon_hvf_boot_suspend_and_resume`).

### Source-inspected as feasible (not yet demonstrated end-to-end)

- **Host-private Reach-in-Sandbox transport:** `bkrabach/amplifier-smart-tool-sandbox` (`b84bbbb` baseline `src/sandbox_computer/engines/network_stream.py` and `src/sandbox_computer/engines/gateway.py`, extended in `116fce7` with `src/sandbox_computer/engines/reach_bridge.py`) implements a zero-NIC multiplexed virtio-serial gateway capable of hosting a host-private channel for Reach; full end-to-end Reach-inside-Sandbox execution has not yet been demonstrated.
- **Forwarded-port host check in Reach:** `bkrabach/amplifier-smart-tool-reach` at `25e3b2f` (`common/amplifier_reach/server.py:105-109`) returns `403 host_rejected` when the request `Host` port differs from `handler.server.server_port`, which must be updated before Reach operates over a forwarded guest-to-host transport.
- **Baseline Sandbox cross-platform gaps:** Prior to `116fce7`, `bkrabach/amplifier-smart-tool-sandbox` at `b84bbbb` gated restricted internet to Linux (`src/sandbox_computer/engines/network.py:20,27-28`, `platform.system() == "Linux"` + `ip` + `_pidfd_api`) and probed `/dev/kvm` unconditionally (`src/sandbox_computer/engines/qemu.py:66,109-110`); cross-platform VM acceptance across macOS, Linux, and Windows remains to be demonstrated end-to-end.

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
Amplifier Reach over a host-private channel). Private computers use host-enforced
isolation (blocking host and local networks outside the guest by default) and never
copy host or provider credentials into the guest; model inference stays caller-side.
Destructive reset of a private computer requires explicit confirmation, reports a
clear reset and recovery state, and wipes persistent guest state (informative
cross-reference only, pending ratification: the companion `execution-environments`
draft covers broader multi-class execution policy). When a task genuinely requires the person's live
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
  persistent guest state; guest probes confirm host and local networks are blocked
  outside the guest and zero host or provider credentials are copied into the guest.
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

- **Decision:** **Ratified** by intent steward on `2026-12-18` (PR `#3164`).
- **Publication record:** Applied verbatim to [contracts/computers.v1.md](computers.v1.md) on `2026-12-18` with dated changelog entry; this file is retained as the historical decision record. Because all private-computer isolation, credential, and destructive-reset obligations are self-contained inside the replacement blocks above, this amendment was ratified independently of `FROZEN` promotion of the companion `execution-environments` draft.

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-18 | Initial narrow amendment candidate adding self-provisioned private computers and inline personal-computer escalation. | Live `0.145.9` fresh-Mac OOTB audit and Apple Silicon HVF check; acceptance checks are proposed obligations, not yet release evidence. |
| 2026-12-18 | Revised to Converge §5 exact fenced `Current text` / `Replacement text` diffs pinned to `3a3bafaa1`; separated measured-live vs source-inspected-feasible evidence; distinguished separate browser (non-VM) vs private computer (VM-isolated); excluded disposable clean-rooms and internal jargon from user-facing picker; required explicit confirmation + recovery state on **Forget this computer**; scoped inline escalation to one Amplifier action guiding OS consent with post-readiness target revalidation; referenced `execution-environments` as single canonical owner. | Protocol-authority, Astra 6.3, and Fable 5.2 review findings against `contracts/computers.v1.md` (`3a3bafaa1`), `contracts/client-experience.v1.md` (CX8), and `contracts/component-boundaries.v1.md` (CB3). |
| 2026-12-18 | Removed normative delegation from locked `computers.v1` replacement blocks to the mutable `execution-environments.v1-candidate.md` draft; inlined self-contained private-computer isolation, credential, and destructive-reset obligations directly into Changes 1–3 with `execution-environments` kept strictly as a non-normative cross-reference pending ratification; updated evidence citations with exact repo commits, PRs, and test receipts (`microsoft/amplifier-unified#3162` / `0286d3e54`, `microsoft/amplifier-client-web#275` / `e23d279`, `bkrabach/amplifier-smart-tool-sandbox` `116fce7`, `bkrabach/amplifier-smart-tool-reach` `25e3b2f`). | Protocol-authority final polish review on `microsoft/amplifier-unified#3164` against Converge §5. |
| 2026-12-18 | Ratified and applied verbatim to `contracts/computers.v1.md` (PR `#3164`); retained as decision record and updated cross-reference to published `contracts/execution-environments.v1.md` (`DRAFT`). | Intent-steward ratification authorization following `converge:protocol-authority` PASS on `microsoft/amplifier-unified#3164`. |
