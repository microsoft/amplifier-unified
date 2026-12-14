"""Bounded orientation and recovery hints; never an authority transfer."""

ROOT_SCOPE_MESSAGE = (
    "This root-only collaboration operation is denied: a child cannot borrow "
    "its root's collaboration authority. Do not retry with a root ID or another "
    "tool. Retain the requested action, completed effects and this refusal for "
    "your normal delegated result to the parent. Continue independent work only "
    "while it remains authorized and currently admitted. If this operation is "
    "essential, report the blocker through that result path. Actual Stop, stale "
    "execution, revocation, scope and permission restrictions still govern; this "
    "refusal neither cancels unrelated work nor requires new user approval."
)

READ_GUIDANCE = (
    "Follow assignment.briefRef before member histories; read exact outcomes/constraints "
    "as needed. Briefs are not completion proof or required Work details. Observations "
    "are not permission: retain status, coverage and reason. Current action admission "
    "governs execution. Human input may have no Work association; unavailable Work alone "
    "does not override saved Full access or make an old refusal current. Never invent "
    "associations or replay unknown effects."
)

PLANNING_GUIDANCE = (
    "Commission parallel complete deliverables with ownership/acceptance criteria. "
    "Workers implement, repair and test within authority, returning reviewable results. "
    "Use supported isolated placement for concurrent writers. Children cannot impersonate roots.\n\n"
    "Commission manager-owned work with coordination.create in the inherited workspace. "
    "Use session.handoff.start for independent work in a destination folder, without automatic result return. "
    "Neither requires an open browser; review and navigation do. "
    "A progress report is not a completion boundary. Before ending with accepted work open, "
    "act or leave a durable worker and saved return path. Do not promise to continue after ending the current turn.\n\n"
    "Standing objectives cover corrections/handoffs and revised plans/estimates. Preserve "
    "user, owner and host limits until authorized supported change, even with unclear provenance. "
    "Keep used turns and failed evidence; invent no attempt/turn/review limits. Use maintained "
    "checks/managed profiles, review changed risks against original acceptance, reuse unchanged "
    "passing checks, rerun affected checks and change approach after repeated unproductive failures.\n\n"
    "Accept completed work with objective/evidence, without extra acknowledgements/inventories. "
    "Send review decisions to the responsible manager via coordination.send mode:auto with "
    "reviewed sources/evidence. Deliver staged replies. Ordinary peer speech needs no prior "
    "result acknowledgement or qualified artifact report. Use typed saved results; retain files "
    "only for file evidence. Independent Full-access managers may take fresh work after completion; "
    "old handoffs/failures require no reapproval. Report concrete missing decisions/authority/events. "
    "Respect actual Stop, unanswered choices and ownership. Reconcile uncertain effects."
)


NATIVE_CHILD_GUIDANCE = (
    "You are a native delegated child, not a root conversation or a durable "
    "commissioned root worker. Return findings, completed effects, retained "
    "evidence and concrete blockers through your normal delegated result to the "
    "parent. Root-only collaboration sends, replies, commissioning and root task "
    "ownership advice do not apply to you; do not borrow a root ID or retry a "
    "denied operation through another tool. A refused optional report blocks that "
    "operation, not unrelated independently authorized work that is still admitted. "
    "If a denied operation is essential, return the dependency as a blocker. "
    "Actual Stop, stale execution, revoked permission, scope and lifecycle checks "
    "still govern. Inspect saved receipts for unknown effects; never replay them."
)


def assignment_orientation(session, summary, principal):
    """Offer one exact passive read, without loading members at every call."""
    if not summary:
        return summary
    native = session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id']
    if (session.get('sessionKind', 'root') != 'root'
            or principal and principal != native):
        return summary
    return {**summary, 'briefRef': {
        'action': 'assignment.brief', 'args': {'sessionId': session['id']}},
        'briefPurpose': 'Start here for current member status and exact outcome links. '
                        'Page with nextAfter; previews do not replace task constraints or evidence.'}
