# Vision and contracts that help delivery

Use these documents to make product intent and ownership clear, not to create
another approval workflow. Start with the relevant owners in the
[source map](source-context.md); a focused change does not require reading every
vision and contract in the repository.

## Give each document one job

| Document | Its job | What it is not |
| --- | --- | --- |
| Vision | Explain the destination, user benefit and important exclusions. | A claim that the destination has shipped. |
| Contract | State boundary promises and deliberate design commitments, their audience and failure behavior. | A task ledger or permission grant. |
| Design note | Explain diagnosis, alternatives, implementation choices and rollout. | Additional binding promises hidden outside the contract. |
| Implementation and evidence record | Identify actual source, checks, results and limitations. | A new product promise or a substitute for acceptance. |
| Contributor or agent guidance | Help developers find owners and perform the relevant work. | A prose reimplementation of runtime controls. |

Keep one canonical home for each promise. Link to its owner rather than copying
its rules into every contract, skill, starter or scratch file. A related repo or
newer document does not automatically govern Unified: establish the actual
dependency, boundary and accepted revision first.

Apply [Converge's writing guidance](https://github.com/microsoft/amplifier-converge/blob/main/docs/writing-guide.md):
aim for a narrative one-page vision and focused one- or two-page contracts,
without treating length as a quota. Split when responsibility, audience or a
decision needs separate attention. Keep exact interfaces and experience choices
when others rely on them; move implementation detail and evidence to their owners.

Label **draft**, **accepted direction**, **implemented**, **qualified** and
**published** distinctly. An accepted vision can describe intended behavior that
is not implemented yet. A passing test establishes only what it exercised on its
recorded inputs. Publication does not establish live adoption.

## Write contracts around observable behavior

Name who relies on the boundary and who implements it. Give a concrete example,
then a small related set of promises that can be disproved by a check or an
observed failure. Describe what failure looks like and what the caller can do
next. Put internal source maps, options and rollout details in a linked note.
Name a protocol, architecture, exact setting or interaction when others rely on
that choice; keep its reason, scope and important tradeoffs inspectable.

Use descriptive promise names and retain established identifiers and anchors.
When moving or retiring a promise, leave an explicit mapping; do not silently
renumber obligations or break their evidence links. Do not rewrite an accepted
contract merely to meet a line count or a preferred number of clauses. Split it
when distinct audiences or owners benefit, not to satisfy a formatting quota.

State scope and exclusions. Say what evidence or decision would justify extending
the boundary later. Bundled clients and server can evolve together; independently
released clients and public APIs retain their own compatibility owners and policy.
Do not add version negotiation where the existing coordinated release already
owns compatibility.

## Connect changes to evidence without adding ceremony

For a changed promise, explain the reason and identify the focused check that
could show it is false. Exercise the real consumer where the boundary requires
it. A source assertion, mock or document-format check is not runtime acceptance.
Prefer maintained checks; label missing or planned evidence honestly.

Use existing authorization, review and
[release policy](validation/release-qualification.md). This guidance adds no
ratification service or extra approval round for an already-authorized defect
fix. A substantive change in direction must be explicit and reviewed with the
affected owners; reorganizing documentation must preserve its meaning and status.
Keep evidence bound to the source and inputs actually checked.

## Keep guidance small and current

Apply [Converge's decomposition guidance](https://github.com/microsoft/amplifier-converge/blob/main/contracts/system-design-and-decomposition-contract.md):
prune and reshape within existing authority, keeping one home for each promise.
Challenge mechanisms within the changed path by their outcome, including their
internal complexity. Replace superseded code, checks and guidance together;
do not make unrelated redesign a delivery prerequisite or add a new workflow
merely to enforce this advice.

Record the principle behind a choice at its canonical owner: the user outcome,
the failure it prevents, and what evidence would justify changing it. Link that
short rationale from the relevant interface or contributor entrypoint so an agent
with limited context can find it while editing. Use a design note for alternatives
and history; do not copy the rationale into every bundle or task brief. Revise it
when the product direction, owner or supporting evidence changes, preserving the
reason for the change rather than accumulating contradictory instructions.

Use compiler/type checks, LSP references, dependency fixtures and concise structural
warnings to provide feedback during edits. Complexity and file-size thresholds
should be configurable, advisory and focused on changed source; generated assets
and retained evidence have different owners. A lower score is not proof of simpler
design, and warnings must not reward splitting one responsibility into many thin
wrappers. Preserve behavior through focused boundary tests and DTU/Reality Check
experience validation. These are engineering tools for the ecosystem, not a
mandatory governance engine or universal workflow inside the product.

Ship retirement of manual workarounds with the engineered mechanism that replaces
them. Keep historical diagnosis and incident receipts available on demand, not in
always-loaded instructions. Following the
[context contract](workspaces/contracts/context.v1.md), general orientation should
point to specialist procedures; load those procedures when the task needs them.
Do not turn contracts into a checklist that a manager repeats in every turn.

Run affected checks when their inputs change and reuse applicable evidence.
Broader coverage has its nightly or explicit investigation owner. Historical
acceptance notes do not silently expand today's release gates. Document formatting
can help discovery, but satisfying it is not proof of sound product design.
