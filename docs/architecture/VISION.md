# Amplifier Unified family — Vision (RATIFIED 2026-10-02)

This vision describes the intended destination of the Unified family.
It is not a description of the currently released implementation.
The architecture direction was requested on 2026-10-02.
The linked contracts were approved for implementation on 2026-10-02.
Evidence and adoption records determine what has been demonstrated.
Change this destination before deriving work that changes its meaning.

## What Amplifier Unified is

Amplifier Unified is a way to continue agent-assisted work across clients and
devices through a durable host. Its Amplifier defaults are useful on their own,
and its public protocol boundaries let people choose other agents, clients and
optional capabilities. Work and its history outlive the interface viewing them.

A session is a conversation with participants, usually a person and an agent,
sometimes many people and agents. The experience owns that conversation and its
shared transcript. An agent's participation is separate from its native execution
session and memory. Workspaces group conversations and shared context/files.
These November 7 clarifications describe the destination, not shipped support for
every participant or process arrangement.

Within [Constellation](https://github.com/microsoft/amplifier-constellation/blob/main/docs/VISION.md),
Amplifier is one Experience among others. A person can work here with agents that
also participate elsewhere, or use Unified's native execution behind an agent's
existing boundary. Products can expose several roles together. The
[five-boundary mapping](#constellation-boundaries)
connects this family to the shared agreements; Unified retains its own clients,
host design and runtime composition.

## Constellation boundaries

The [umbrella contracts](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/README.md)
own these external roles. They map onto existing owners, not five required
repositories or services.

| Boundary | Unified's part |
| --- | --- |
| [Agent Instance](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/agent-instance.md) | Native execution can sit behind a continuing agent or be offered through an agent entrypoint. [ACP support](../../contracts/agent-protocol.v1.md) alone does not establish every participant and accepted-work promise. |
| [Conversation](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/conversation.md) | Unified's shared conversations and connected sources own their exchanges; participating agents retain separate execution identities. |
| [Connection](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/connection.md) | Existing attachments and participation adapters connect declared endpoints; they do not become another conversation or work owner. |
| [Experience](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/experience.md) | Web, native and terminal clients present conversations, work and controls through their existing interfaces. |
| [Tool](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/tool.md) | Callable capabilities use MCP or supported service APIs. An internal library does not become an external Tool merely by being extracted. |

[Composition](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/composition.md),
[interaction](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/interaction.md),
[work authority](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/work-authority.md)
and [continuity](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/work-continuity.md)
remain the shared promise owners. Unified contracts govern its own product and
component behavior. Exact APIs and supported coverage stay with their serving
owners; this mapping adds no wire method, implementation layout or adoption claim.
The family's AHP/client/host choices remain internal to Unified's design.

## Principles

### 1. Protocols make parts independent
Clients talk AHP to hosts; hosts talk ACP to agents. Upstream definitions own
their semantics. Independent implementations can join without copying Unified
internals. Optional extensions expose a capability without making it mandatory
for ordinary conversation, tools, approvals and cancellation.

### 2. Amplifier earns its place
Amplifier is the default through useful behavior, not a private transport
requirement. Its composable providers, bundles, tools, hooks, contexts and loops
remain available behind its agent boundary. People can adopt the host or a
client first, then choose Amplifier for new work when its value is demonstrated.

### 3. Attention determines the working set
Running work and viewed resources deserve memory. Historical existence alone
does not. Catalogs are filtered and paged before details are loaded. A host
with thousands of historical projects remains responsive when only a few
existing workspaces and conversations are relevant to the person using it.

### 4. Private interaction stays with the client
Unsent drafts and presentation state belong to their originating client.
Local persistence survives its restart without backend synchronization.
Shared drafting or agent access to an editor is explicit and bounded.
Accepted work belongs to the conversation and reaches authorized subscribers.

### 5. History is durable without being resident
Native conversation records and retained events remain on disk. Rebuildable
indexes make them discoverable without loading them into every process.
Opening a historical conversation loads a view, not an agent runtime.
Losing a derived cache does not lose accepted work or replay its effects.

<a id="6-one-conversation-has-one-execution-authority"></a>

### 6. Conversation and execution have distinct owners
The experience keeps the shared conversation, participants and transcript. Each
native execution identity has one writer and retains its engine and continuation
semantics. Another agent can participate without converting that native history.
Agents retrieve connected conversations through their adapters and choose their
own memory/context strategy; the platform does not require a copied transcript or
private context for every relationship. Leaving a view does not cancel accepted
work. A workspace container does not become another orchestrator or history owner.

An agent owns how its accepted work continues, including its delegated work.
Experiences and maintenance use its supported controls without depending on its
private execution strategy. That independence lets agents evolve and move
between Constellation experiences.

### 7. Small updates perform small work
A change visits its resource, dependencies and subscribers. It does not copy,
serialize or hash unrelated historical state. Slow subscribers have bounded
queues and recover through the protocol. A local input responds immediately;
durable acknowledgement and model readiness remain distinct outcomes.

Performance claims name the workload and the inputs that grow. Validation measures
the work needed to construct, persist and deliver an update, as well as its size,
while preserving history and action meaning. The [performance guidance](../validation/performance.md)
applies this principle to implementation and review in the current application.

### 8. Separate ownership enables parallel work
Web, TUI, host, agent adapters, discovery and optional capabilities have explicit
repository boundaries. Each can run against a fixture peer. Cross-repo changes
name their producer, consumers, contract clauses and integration evidence.
Packaging many components together never restores private runtime coupling.

Components release independently. Unified packages a tested default set with a
simple installation; people can configure other implementations at the public
boundaries. Independent ownership and experimentation are the reasons to split,
not repository count or reuse alone. Repository, process and language boundaries
need not coincide. Packaging absorbs prerequisites and assembly work for users.

### 9. Recovery tells the truth
Clients distinguish local intent, confirmed shared state and unknown outcomes.
Reconnect restores state through upstream rules and never assumes tool work is
safe to repeat. Old sessions remain native-resumable when qualified, otherwise
inspectable with a clear limitation. Saved configuration is not mounted behavior.

Recovery starts from current valid state. People can move forward without
repairing obsolete attempts; only work that depends on an unresolved outcome
waits for it. [Work continuity](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/work-continuity.md)
defines that boundary.

Update health has one current authority: the update owner's operation, desired
sources and verified active installation. Historical failed attempts remain
inspectable but are not a second health registry. A healthy current installation
does not rewrite an earlier failure as success; partial or uncertain activation,
newer failures and unverified source choices remain explicit. Deterministic
unchanged conflicts wait for changed inputs or deliberate retry rather than
repeating expensive preparation on a timer. This direction was approved for the
Updates simplification on November 7, 2026; [Updates](../UPDATES.md) owns its
current-state and retry contract.

### 10. Standing authorization enables unattended work
An operator can accept the risks of Full access once and authorize agents to use
all supported capabilities without recurring human approvals. That choice covers
delegation, collaboration, files, configuration, review, publication and recovery,
including work initiated by trusted systems with no human in the loop. Clients
offer a direct way to set it, inspect it and revoke it. Ask when needed remains
available. A missing browser or human message is not a permission boundary.

Full access follows trusted work relationships across turns and restarts. Actual
Stop, revoked authority, execution ownership and honest effect receipts still
govern work. These are controls and correctness requirements, not substitute
approval ceremonies. The [standing authorization contract](../workspaces/configuration-authority.md#unattended-full-access-direction)
defines this direction separately from demonstrated implementation.

The [autonomous-progress proposal](../workspaces/contracts/autonomous-progress.v1-candidate.md)
applies this principle first to own-task settings waits and continuation. It is a
draft, not implemented behavior; diagnosis and delivery live in its linked design note.

### 11. Available resources govern throughput
Ordinary work has no default turn, member, queued-work or retained-resource count
ceiling. Planning estimates are not reasons to stop an unfinished task. Actual
machine and provider capacity governs admission; temporary pressure queues work
and automatically reconsiders it when capacity returns. Machine accounting follows
the machine doing the work, not an unrelated workspace or viewing device.

Operators may deliberately choose limits and change them through visible settings
and supported controls. Existing saved limits are not silently reclassified or
deleted on upgrade. Standing authorization supports revising them without another
approval ceremony. Stop, ownership, resource conflicts and honest unknown-effect
receipts still apply. Bounded reads and storage retention are implementation
controls, not limits on how much useful work an assignment can complete.

### 12. Context serves the current work
Give the model the smallest useful orientation and the relevant task context.
Keep specialist procedures and historical evidence discoverable on demand;
installation alone is not a reason to inject every workflow into every request.
Workspace scratch is a current shared index, not another task or authority store.
One manager can commission many independently owned, complete deliverables and
review their results without routine acknowledgement or permission loops.

Enforce correctness and permissions in their canonical owners. Prompt reminders
explain those mechanisms without reconstructing them as competing procedures.
When a new mechanism replaces an old workaround, retire the workaround's guidance
too. Measure composed requests and actual behavior, not just individual file size.
The [workspace context contract](../workspaces/contracts/context.v1.md) applies
this principle to provenance, freshness, personal memory and validation.

## What this deliberately resists

Every mechanism must earn its place through a user outcome. Prefer fewer states
and independent decisions, including within necessary mechanisms. Useful
automations make frequent work easier while leaving agents free to choose other
supported approaches. Retire the workarounds their replacements make unnecessary.

- A global application snapshot as the default read, update or persistence unit.
- Loading dormant agents to fill a sidebar or make a session selectable.
- A private fork of a standard hidden behind a compatible-looking endpoint.
- Multiple stores claiming to be the same session's canonical history.
- A browser session becoming the lifetime or permission boundary of an agent.
- A mandatory agent workflow, memory layout or central collaboration service
  imposed by the conversation hub.
- Requiring a new client to embed the Amplifier runtime to participate.
- Treating a repository extraction as proof of modularity or performance.

## How you can tell it is working

- A person types 100 characters in a private draft and causes 0 backend writes.
- A user with 4,000 historical projects sees only relevant existing workspaces.
- A person pages 25,000 stored sessions without initializing 1 dormant agent.
- Two web clients and two TUIs follow 1 conversation while keeping private drafts.
- A reviewer runs 1 external agent through our host and our agent in 1 external client.
- Three teams build against fixture peers in 3 repos before integrated acceptance.
- Two agents join one conversation without sharing a native writer or moving its
  transcript into the broker; either can retrieve that conversation when needed.
- An operator substitutes one component and can identify the actual composition
  and return to the tested default without losing newer work.
- An operator clears 1 derived index and recovers accepted history without replay.
- A release reviewer sees 0 claims that source inspection proves deployed behavior.

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-19 | Abstract the computer-control owner in the vision to one selected independent component while preserving single ownership, assembled distribution and legacy-stack retirement. | Modularity cleanup matching [Component boundaries](../../contracts/component-boundaries.v1.md); current default delivery recorded in [Component projects](../../components/README.md). |
| 2026-11-07 | Separate experience conversations, agent participation and native execution; package independently released components with configurable alternatives. | Product-owner clarification; [ownership design](state-and-storage.md#conversation-participation-and-execution) and [incremental delivery](delivery-plan.md#next-bounded-batches). No runtime adoption claimed. |
| 2026-11-06 | Keep context task-relevant, discoverable and subordinate to canonical controls. | User-approved audit and simplification of instructions, scratch and memory. |
| 2026-10-30 | Use resource-based throughput instead of arbitrary default work-count ceilings. | User-requested removal of artificial limits and optional adjustable controls. |
| 2026-10-30 | Make operator-selected Full access cover unattended and system-delegated work. | User-requested standing authorization and removal of recurring human gates. |
| 2026-10-29 | Make scaling and semantic preservation explicit in performance evidence. | [Implementation and review guidance](../validation/performance.md); user-requested regression safeguards. |
| 2026-10-02 | Initial destination for protocol adoption and decomposition. | [Design packet and source assessment](README.md). |

## Computer control direction

One selected independent computer-control component is the single browser and desktop
capability owner. Unified provides a computer choice in chat, compact activity with
Interrupt, optional preview, and a Computers list that hands setup to that selected
component. Already-ready installations are reused. Native distribution assembles the
selected independent component instead of reimplementing its installer, controller or
permissions; [Component projects](../../components/README.md) records the current
selected default. View-only browser sharing remains available without a helper. The old
UI-use/control-extension stack is retired. The [Computers contract](../../contracts/computers.v1.md)
owns this approved direction; platform and release receipts establish implemented coverage.
