"""Optional native observation attached to the existing provider lifecycle owner."""
from __future__ import annotations

import asyncio
import inspect

from .context_inspection import snapshot_request, finalize_projection, number
from .context_inspection_store import InspectionStore, preferences


def provider_policy(provider):
    """Respect explicit raw opt-outs through host wrappers; never enable raw."""
    seen, opted_in = set(), False
    while provider is not None and id(provider) not in seen and len(seen) < 8:
        seen.add(id(provider))
        config = getattr(provider, 'config', {})
        if isinstance(config, dict):
            if config.get('raw') is False or config.get('raw_debug') is False:
                return False, False
            opted_in = opted_in or config.get('raw') is True or config.get('raw_debug') is True
        provider = getattr(provider, 'original', None)
    return True, opted_in


class ContextInspection:
    def __init__(self, coordinator, directory, home):
        self.coordinator, self.home = coordinator, home
        self.store = InspectionStore(directory)
        self.pending = {}
        cleanup = getattr(coordinator, 'register_cleanup', None)
        if callable(cleanup):
            cleanup(self.drain)

    def begin(self, row, request, provider, options, provider_defaults=None, captured_budget=None):
        config = preferences(self.home)
        metadata, bodies = provider_policy(provider)
        enabled = config['enabled'] and metadata
        # Auxiliary and child calls never enter this root's ring; caller also
        # scopes the observer to the exact coordinator/session identity.
        if row.get('purpose') or row.get('lifecycle') == 'background':
            return
        if len(self.pending) >= 4:
            return  # Observation pressure never limits model execution.

        if captured_budget is not None:
            budget = captured_budget['budget']
            budget_status = captured_budget['status']
            binding_evidence = {
                'association': 'fitted_owner_ticket' if budget_status in {'captured', 'not_reported'} else 'unproven',
                'fitTicket': {'observed': True, 'status': budget_status,
                              'reason': captured_budget.get('reason')},
            }
        else:
            budget = {}
            budget_status = 'unsupported' if not callable(getattr(provider, 'request_budget', None)) else 'not_captured'
            binding_evidence = {'association': 'none'}

        context = self.coordinator.get('context')
        context_config = getattr(context, 'config', {}) or {}
        context_limit = number(getattr(context, 'max_tokens', None))
        if context_limit is None and isinstance(context_config, dict):
            context_limit = number(context_config.get('max_tokens'))
        threshold = context_config.get('summarize_trigger') if isinstance(context_config, dict) else None
        threshold = (int(context_limit * threshold) if context_limit and type(threshold) in (int, float)
                     and 0 < threshold <= 1 else None)

        provider_defaults = provider_defaults or {}
        same_model = row['model'] == (provider_defaults.get('model') or provider_defaults.get('default_model'))
        budget_window = budget.get('context_window_tokens')
        default_window = number(provider_defaults.get('context_window')) if same_model else None
        input_allowance = budget.get('input_limit_tokens')
        contradictory_default = (
            budget_window is None
            and default_window is not None
            and input_allowance is not None
            and default_window < input_allowance
        )
        window = budget_window if budget_window is not None else (None if contradictory_default else default_window)
        window = window if type(window) is int and window > 0 else None

        reserve = budget.get('max_output_tokens')
        if reserve is None:
            reserve = number((options or {}).get('max_output_tokens'))
        if reserve is None:
            reserve = number(getattr(request, 'max_output_tokens', None))

        def evidence(value, source, reason_code):
            return {
                'status': 'captured' if value is not None else 'unavailable',
                'source': source if value is not None else None,
                'reasonCode': reason_code,
            }

        window_reason = (
            'captured_exact_model' if window is not None
            else 'contradictory_provider_default' if contradictory_default
            else 'different_default_model' if not same_model
            else 'no_model_window'
        )
        limit_evidence = {
            'modelWindow': evidence(window, 'provider_budget' if budget_window else 'provider_defaults', window_reason),
            'requestInputAllowance': evidence(
                input_allowance, 'provider_budget',
                'provider_input_allowance' if input_allowance is not None else budget_status,
            ),
            'reservedOutput': evidence(
                reserve, 'provider_budget' if budget.get('max_output_tokens') is not None else 'request',
                'captured_reserve' if reserve is not None else 'no_output_reserve',
            ),
            'providerCount': evidence(
                budget.get('measurement', {}).get('input_tokens'), 'provider_count',
                'preflight_count' if budget.get('measurement') else ('no_count_receipt' if budget else budget_status),
            ),
            'providerEstimate': evidence(
                budget.get('estimated_input_tokens'), 'provider_budget',
                'provider_fit_decision' if budget.get('estimated_input_tokens') is not None else budget_status,
            ),
        }
        limits = {
            'modelWindow': window,
            'requestInputAllowance': input_allowance,
            'reservedOutput': reserve,
        }
        # Only include legacy static budget/threshold fields when actually configured.
        if context_limit is not None:
            limits['configuredContextBudget'] = context_limit
            limit_evidence['configuredContextBudget'] = evidence(context_limit, 'mounted_context', 'mounted_context_budget')
        if threshold is not None:
            limits['compactionThreshold'] = threshold
            limit_evidence['compactionThreshold'] = evidence(threshold, 'mounted_context', 'mounted_compaction_threshold')

        if window and row.get('promptCostBasis'):
            row['promptCostBasis']['modelWindow'] = window
        header = {key: row.get(key) for key in ('sessionId', 'provider', 'model', 'startedAt', 'phase')}
        if row.get('promptCostBasis'):
            header['promptCostBasis'] = row['promptCostBasis']
        header.update(
            callId=row['id'], usage={}, limits=limits,
            budget=budget, budgetStatus=budget_status, budgetBinding=binding_evidence,
            limitEvidence=limit_evidence,
            bodyRecording=enabled and bodies and config['bodies'],
        )
        # Synchronously snapshot immutable references before any await can mutate the request.
        # Redaction, SHA-256 hashing, and disk I/O all run inside the existing background thread.
        snapshot = snapshot_request(request, bodies=header['bodyRecording']) if enabled else None

        def persist():
            if snapshot is not None:
                manifest, texts = finalize_projection(snapshot)
            else:
                manifest, texts = ({
                    'categories': [], 'items': [], 'estimatedTextTokens': None, 'coverage': 'unavailable',
                    'reason': 'Diagnostic capture is disabled or this provider explicitly opted out.',
                }, {})
            self.store.begin(header, manifest, texts, days=config['days'])

        task = asyncio.create_task(asyncio.to_thread(persist))
        self.pending[row['id']] = task

        def consume_failure(done):
            if not done.cancelled():
                done.exception()
        task.add_done_callback(consume_failure)

    def finish(self, row):
        task = self.pending.get(row['id'])
        if task is None:
            return

        async def settle():
            try:
                await asyncio.shield(task)
                await asyncio.to_thread(self.store.finish, row['id'], row['phase'], row.get('usage', {}))
            finally:
                self.pending.pop(row['id'], None)

        settled = asyncio.create_task(settle())
        self.pending[row['id']] = settled
        settled.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def drain(self):
        if self.pending:
            await asyncio.gather(*(asyncio.shield(task) for task in tuple(self.pending.values())), return_exceptions=True)


def safe_begin(observer, *args):
    """The bundled begin boundary cannot suspend after final validation."""
    if observer is None:
        return
    try:
        method = observer.begin
        if inspect.iscoroutinefunction(method):
            return  # Unsupported observer, never open an execution validation gap.
        result = method(*args)
        if inspect.iscoroutine(result):
            result.close()
    except Exception:
        return


async def safe_observe(observer, method, *args):
    """Diagnostic failure never changes provider execution or cancellation."""
    if observer is None:
        return
    try:
        result = getattr(observer, method)(*args)
        if inspect.isawaitable(result):
            await result
    except Exception:
        return
