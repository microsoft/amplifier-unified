"""Compare saved client views without their retention clock.

`updatedAt` on a client view record drives 30-day pruning of disconnected tabs.
Every genuine save refreshes it, including a later save that only persists state
the record already held, and so does a reattach. It is not anything a person
chose or typed, so preservation checks compare every other field exactly.
"""
import copy


def without_activity_clock(record):
    """A detached copy of one client record without `updatedAt`."""
    return copy.deepcopy({key: value for key, value in record.items() if key != 'updatedAt'})


def without_activity_clocks(records):
    """The same, for a mapping of client identity to record."""
    return {identity: without_activity_clock(record) for identity, record in records.items()}
