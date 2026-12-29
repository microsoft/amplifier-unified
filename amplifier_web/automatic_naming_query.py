"""Disposable read-only discovery for automatic names, outside the host loop.

Only a bounded candidate page returns. The host still owns eligibility checks,
attempt receipts and naming; this worker never admits or executes a chat.
"""
import asyncio
import sqlite3
import sys

from .history_projection_process import ProcessProjector
from .performance_diagnostics import count, measure
from .shell_query_model import durable_stamp, file_id
from .shell_query_worker import INPUT_LIMIT, OUTPUT_LIMIT


_CANDIDATE_FIELDS = (
    'id', 'native_id', 'history_managed', 'native_project', 'session_kind',
    'auto_name', 'available', 'name_source', 'title_source', 'recent',
    'created', 'ordinal',
)


def candidate_page(directory, state, cursor):
    where = ("history_managed AND native_project IS NOT NULL AND session_kind='root' "
        "AND COALESCE(auto_name,1) AND available "
        "AND COALESCE(name_source,'') NOT IN ('manual','generated') "
        "AND COALESCE(title_source,'') NOT IN ('manual','generated')")
    order = 'COALESCE(recent,created,0) DESC,ordinal,id'
    sql, params = directory.effective(state, roots_only=True, fields=_CANDIDATE_FIELDS)
    total = directory.db.execute(sql + ' SELECT COUNT(*) FROM directory_rows WHERE ' + where, params).fetchone()[0]
    if not total:
        return []
    start, size = cursor % total, min(32, total)
    keys = directory.db.execute(
        sql + f' SELECT id, native_project, native_id FROM directory_rows WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?',
        (*params, size, start),
    ).fetchall()
    if len(keys) < size:
        keys.extend(directory.db.execute(
            sql + f' SELECT id, native_project, native_id FROM directory_rows WHERE {where} ORDER BY {order} LIMIT ?',
            (*params, size - len(keys)),
        ).fetchall())
    if not keys:
        return []
    public_ids = list(dict.fromkeys(row[0] for row in keys))
    from .session_identity import native_id, project
    by_key = {
        (row['id'], project(row), native_id(row)): row
        for row in directory.select(where, (), limit=-1, offset=0, order=order, state=state, public_ids=public_ids)
    }
    return [by_key[key] for key in keys if key in by_key]


def _stamp(service, directory):
    return (service._state['revision'], service.db.total_changes,
            directory._native_path, directory._native_namespace,
            service.db.execute('PRAGMA main.data_version').fetchone()[0],
            durable_stamp(directory.db, directory._native_namespace,
                          'naming_candidates', directory._live_values),
            [file_id(service.data_dir / 'app.sqlite3'),
             file_id(directory._native_path) if directory._native_path else None])


async def read_candidates(service, cursor, *, projector_factory=ProcessProjector, query_model=None, status_out=None):
    """No main-loop SQL scan, shared connection, or child survives this read."""
    if status_out is not None:
        status_out['ok'] = False
    if service.db.in_transaction:
        return []
    directory = service.directory
    # Freeze only admitted scalar facts. No workspace registry or history body
    # belongs in this background read's input.
    directory._sync_live(service._state)
    from .shell_query_owner import InputBudget, InputLimit
    try:
        stamp = _stamp(service, directory)
        inputs = InputBudget().copy({
            'operation': 'naming_candidates', 'args': {'cursor': cursor},
            'live': directory._live_values, 'liveExternal': sorted(getattr(directory, '_live_external', ())),
            'notices': [row[:5] for row in directory._live_notices],
            'native': {'path': directory._native_path, 'namespace': directory._native_namespace},
            'durable': stamp[-2], 'files': stamp[-1],
            'state': {key: service._state[key] for key in (
                'attentionRead', 'hiddenNativeSessions', 'hiddenNativeWorkspaces') if key in service._state}})
    except (InputLimit, OSError, sqlite3.Error):
        return []
    if projector_factory is ProcessProjector:
        # Run the bounded read-only SQLite query off the event loop in a worker
        # thread instead of spawning and tearing down a fresh Python subprocess
        # and disk spool every 15 seconds. Reuse caller's persistent read-only
        # model when provided so temp.effective_root_index stays warm across ticks.
        from .shell_query_model import ShellQueryModel
        model = query_model if query_model is not None else ShellQueryModel(service.data_dir)
        try:
            with measure(service, 'naming.candidates.read'):
                result = await asyncio.to_thread(model.project, inputs)
            if (service.closed or service.db.in_transaction or _stamp(service, directory) != stamp
                    or result.get('status') != 'complete' or result.get('durable') != stamp[-2]):
                count(service, 'naming.candidates.deferred')
                return []
            for field in ('vmSteps', 'decodedRows'):
                value = result.get('stats', {}).get(field, 0)
                if type(value) is int and value >= 0:
                    count(service, 'naming.candidates.' + field, value)
            if status_out is not None:
                status_out['ok'] = True
            return result['value']
        except asyncio.CancelledError:
            raise
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
            return []
    projector = projector_factory(service.data_dir,
        _command=(sys.executable, '-B', '-s', '-m', 'amplifier_web.shell_query_worker'),
        _timeout=12, _input_limit=INPUT_LIMIT, _output_limit=OUTPUT_LIMIT,
        _spool_limit=16*1024*1024, _max_jobs=1)
    try:
        with measure(service, 'naming.candidates.read'):
            result = await projector.project(inputs, key='automatic-naming-candidates')
        if (service.closed or service.db.in_transaction or _stamp(service, directory) != stamp
                or result.get('status') != 'complete' or result.get('durable') != stamp[-2]):
            count(service, 'naming.candidates.deferred')
            return []
        for field in ('vmSteps', 'decodedRows'):
            value = result.get('stats', {}).get(field, 0)
            if type(value) is int and value >= 0:
                count(service, 'naming.candidates.' + field, value)
        return result['value']
    except asyncio.CancelledError:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError):
        return []
    finally:
        # The history owner's canceled loop also comes through here. EOF and
        # exact child ownership are handled by the shared bounded transport.
        await projector.close()
