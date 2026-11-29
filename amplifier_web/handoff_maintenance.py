"""Cooperative maintenance hints for the exact work already admitted.

This asks work to return its saved progress. It does not suspend a native job,
declare unfinished work complete, cancel a tool, or redispatch a delegate.
"""
import copy

from amplifier_core import HookResult


def install(worker, marker):
    if marker.get('maintenanceInstalled') or not marker.get('saveAndYield'):
        return
    marker['maintenanceInstalled'] = True
    runtime, epoch = worker.runtime, worker.stop_revision
    generation = (runtime.generation or {}).get('id')
    registry = worker.session.coordinator.get_capability('live.children')
    registrations = []
    installed = set()

    def current():
        return (worker._handoff_boundary is marker and worker.runtime is runtime
                and worker.stop_revision == epoch and not worker.shutdown.is_set()
                and not getattr(runtime, 'closed', False)
                and not getattr(runtime, 'stop_requested', False)
                and marker['updateCurrent']())

    def child_current(child, entry):
        return (current() and registry.admissions.get(entry['runId']) is entry
                and not entry['task'].done()
                and registry.sessions.get(entry['sessionId']) is child
                and not getattr(getattr(child.coordinator, 'cancellation', None), 'is_cancelled', False)
                and child.coordinator.get_capability('web.worker_run') == entry['runId'])

    def ready(child):
        if not current() or child is worker.session or id(child.coordinator) in installed:
            return
        entry = next((entry for entry in marker['drain']['children'].values()
                      if entry['sessionId'] == child.session_id
                      and child_current(child, entry)), None)
        if entry is None:
            return
        installed.add(id(child.coordinator))
        coordinator = child.coordinator
        hinted = False

        async def request_return(event, data):
            nonlocal hinted
            if not child_current(child, entry):
                return HookResult()
            # Tool results cause another request; they do not consume the
            # parent's still-current request to save and return control.
            hinted = True
            return HookResult(action='inject_context', ephemeral=True, context_injection_role='system',
                context_injection='A safe app update is waiting. Finish the current operation, '
                    'save your progress and return control to your parent now. State what is '
                    'finished and what remains, with the saved work and any outstanding operation '
                    'identities needed to continue. This is a maintenance handback, not a claim '
                    'that your whole assignment is complete. Do not start additional task work or another delegate.')

        async def finish_goal_turn(event, data):
            goal = coordinator.session_state.get('goal')
            if (child_current(child, entry) and hinted and goal
                    and data.get('state') == 'continuing'
                    and data.get('session_id', coordinator.session_id) == coordinator.session_id
                    and data.get('condition') == goal.get('condition')
                    and data.get('turn') == goal.get('turns_used')):
                coordinator.session_state['goal'] = copy.deepcopy(goal)
                checkpoint = coordinator.get_capability('live.checkpoint')
                try:
                    if checkpoint:
                        await checkpoint()
                except BaseException:
                    coordinator.session_state['goal'] = goal
                    raise
            return HookResult()

        registrations.append(coordinator.hooks.register('provider:request', request_return,
            name='unified-safe-update-child-yield', priority=6))
        registrations.append(coordinator.hooks.register('orchestrator:goal_progress', finish_goal_turn,
            name='unified-safe-update-child-goal', priority=0))

    previous_ready = getattr(registry, 'maintenance_ready', None) if registry else None
    def child_ready(child):
        if previous_ready:
            previous_ready(child)
        ready(child)
    if registry:
        registry.maintenance_ready = child_ready
        for entry in tuple(marker['drain']['children'].values()):
            child = registry.sessions.get(entry['sessionId'])
            if child:
                ready(child)
    previous_unregister = marker['unregister']
    def unregister():
        for remove in reversed(registrations):
            remove()
        if registry and registry.maintenance_ready is child_ready:
            registry.maintenance_ready = previous_ready
        clear = getattr(runtime, 'clear_maintenance', None)
        if callable(clear):
            clear(marker['id'])
        previous_unregister()
    marker['unregister'] = unregister
    marker['maintenanceCurrent'] = current
    marker['maintenanceGeneration'] = generation


async def wake(worker, marker):
    if (not marker.get('maintenanceInstalled') or marker.get('maintenanceWake')
            or not marker['maintenanceCurrent']()):
        return
    request = getattr(worker.runtime, 'request_maintenance', None)
    if callable(request):
        marker['maintenanceWake'] = await request(marker['id'], marker['maintenanceGeneration'])
