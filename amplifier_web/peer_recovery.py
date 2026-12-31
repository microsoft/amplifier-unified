"""Fresh Full-access peer input may wake a chat that is no longer running.

The proof is captured with one new request and rechecked at admission. It never
revives an older request: a later Stop of either chat still wins, and the saved
objective stays paused or blocked until its own agent resumes it.
"""
from .completed_followup import full_pair, independent_authority, owner_assignment

STOPPED = {'stopped', 'interrupted', 'error', 'cancelled', 'failed'}
HELD_TASKS = {'paused', 'blocked'}


def authority(service, source, target):
    if source['id'] == target['id']:
        return None
    if owner_assignment(service, source, target):
        return full_pair(service, source, target)
    # Refuses another manager's commissioned worker: its owner recovers it.
    return independent_authority(service, source, target)


def matches(service, receipt, source, target):
    proof = receipt.get('peerRecovery')
    return bool(proof and receipt.get('mode') in {'queue', 'auto'}
                and receipt.get('sourceInterruptionRevision') == source.get('interruptionRevision', 0)
                and authority(service, source, target) == proof)
