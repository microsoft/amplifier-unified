"""Read-only local execution placement resolver.

Reports which local execution surfaces are currently available without starting
VMs, probing daemons, mutating configuration, or duplicating state owned by
Computers or Task Environments.
"""
from __future__ import annotations

PLACE_KINDS = ("separate_browser", "host_docker", "sandbox_vm", "personal_computer")

_INTENT_PREFERENCES: dict[str, tuple[str, ...]] = {
    "verify_web": ("separate_browser", "sandbox_vm", "personal_computer"),
    "untrusted_file": ("sandbox_vm",),
    "clean_install": ("sandbox_vm",),
    "app_preview": ("host_docker", "sandbox_vm"),
    "container_build": ("host_docker", "sandbox_vm"),
    "desktop_control": ("personal_computer",),
}


def _local_device_flags(computers) -> dict[str, bool]:
    rows_fn = getattr(computers, "rows", None)
    if not callable(rows_fn):
        return {}
    try:
        rows = rows_fn()
    except Exception:
        return {}
    if not isinstance(rows, list):
        return {}
    flags: dict[str, bool] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("id") is not None:
            flags[str(row["id"])] = row.get("reachLocal") is True
    return flags


def _resolve_computers(app, session_id: str | None) -> tuple[dict, dict]:
    computers = getattr(app, "computers", None)
    project = getattr(computers, "project", None)
    devices: list[dict] = []
    if callable(project):
        try:
            projected = project(session_id)
            if isinstance(projected, dict) and isinstance(projected.get("devices"), list):
                devices = [d for d in projected["devices"] if isinstance(d, dict)]
        except Exception:
            devices = []

    local_flags = _local_device_flags(computers)

    def _is_local(device: dict) -> bool:
        device_id = device.get("id")
        if device_id is not None and str(device_id) in local_flags:
            return local_flags[str(device_id)] is True
        return device.get("reachLocal") is True

    # Restrict local surfaces strictly to reachLocal=True rows (matching computers.py:409)
    # so local URLs (file://, 127.0.0.1) can never route to a linked remote peer.
    local_devices = [d for d in devices if _is_local(d)]

    browser_only = next(
        (
            d
            for d in local_devices
            if d.get("state") == "ready"
            and d.get("accessMode") == "browser-only"
            and d.get("browserReady") is True
        ),
        None,
    )
    any_browser = browser_only or next(
        (d for d in local_devices if d.get("state") == "ready" and d.get("browserReady") is True),
        None,
    )
    if any_browser is not None:
        separate_browser = {
            "available": True,
            "status": "ready",
            "deviceId": any_browser.get("id"),
            "accessMode": any_browser.get("accessMode"),
            "reason": "Ready local browser automation is available.",
        }
    else:
        configured_browser = next(
            (
                d
                for d in local_devices
                if d.get("accessMode") == "browser-only" or d.get("browserReady") is False
            ),
            None,
        )
        separate_browser = {
            "available": False,
            "status": "configured" if configured_browser is not None else "unavailable",
            "deviceId": configured_browser.get("id") if configured_browser is not None else None,
            "accessMode": configured_browser.get("accessMode") if configured_browser is not None else None,
            "reason": (
                "A local browser controller is configured, but browser automation is not ready."
                if configured_browser is not None
                else "No ready local browser controller is connected."
            ),
        }

    personal = next(
        (
            d
            for d in local_devices
            if d.get("state") == "ready"
            and d.get("accessMode") == "full-computer"
            and (d.get("desktopReady") is True or d.get("browserReady") is True)
        ),
        None,
    )
    if personal is not None:
        personal_computer = {
            "available": True,
            "status": "ready",
            "deviceId": personal.get("id"),
            "desktopReady": personal.get("desktopReady") is True,
            "browserReady": personal.get("browserReady") is True,
            "reason": "Authorized personal computer access is ready.",
        }
    else:
        configured_personal = next(
            (d for d in local_devices if d.get("accessMode") == "full-computer"),
            None,
        )
        personal_computer = {
            "available": False,
            "status": "configured" if configured_personal is not None else "unavailable",
            "deviceId": configured_personal.get("id") if configured_personal is not None else None,
            "desktopReady": False,
            "browserReady": False,
            "reason": (
                "Full computer access is configured, but not ready."
                if configured_personal is not None
                else "Full computer access is not connected or ready."
            ),
        }

    return separate_browser, personal_computer


def _ready_guest_reach_bridge(app, *, session_id: str | None = None):
    """Return the best ready local Sandbox VM Reach bridge for ``session_id`` via passive lstat (zero network I/O)."""
    computers = getattr(app, "computers", None)
    bridges_fn = getattr(computers, "guest_bridges", None)
    if not callable(bridges_fn):
        return None
    try:
        bridges = bridges_fn()
    except Exception:
        return None
    fallback = None
    for bridge in bridges or ():
        bridge_sid = getattr(bridge, "session_id", None)
        if bridge_sid is not None and bridge_sid != session_id:
            continue
        ready_fn = getattr(bridge, "socket_ready", None)
        if not callable(ready_fn):
            continue
        try:
            if ready_fn() is not True:
                continue
        except Exception:
            continue
        if getattr(bridge, "browser_ready", False) is True:
            return bridge
        if fallback is None:
            fallback = bridge
    return fallback


def _resolve_environments(app, *, session_id: str | None = None) -> tuple[dict, dict]:
    from . import task_environments as owner

    if getattr(app, "data_dir", None) is None:
        unavailable = {"available": False, "status": "unavailable", "reason": "App data directory is unavailable."}
        host_docker = dict(unavailable)
        sandbox_vm = {**unavailable, "guestKind": None}
    else:
        try:
            local_cfg, local_status, local_reason = owner.local_configuration(app)
        except Exception:
            local_cfg, local_status, local_reason = None, "unavailable", "Local container environment status is unavailable."

        is_docker = bool(local_cfg and local_cfg.get("backend", "docker") == "docker")
        docker_ready = is_docker and local_status == "ready"
        docker_status = (
            "ready"
            if docker_ready
            else ("configured" if (is_docker and local_status == "configured") else "unavailable")
        )
        host_docker = {
            "available": docker_ready,
            "status": docker_status,
            "reason": local_reason if is_docker else "Local Docker environment is not enabled.",
        }

        try:
            sb_cfg, sb_status, sb_reason = owner.sandbox_configuration(app)
        except Exception:
            sb_cfg, sb_status, sb_reason = None, "unavailable", "Sandbox environment status is unavailable."

        is_sandbox = bool(sb_cfg and sb_cfg.get("backend") == "sandbox")
        sandbox_ready = is_sandbox and sb_status == "ready"
        sandbox_status = (
            "ready"
            if sandbox_ready
            else ("configured" if (is_sandbox and sb_status == "configured") else "unavailable")
        )
        sb_settings = sb_cfg.get("sandbox") if isinstance(sb_cfg, dict) and isinstance(sb_cfg.get("sandbox"), dict) else {}
        sb_kind = (
            "windows-desktop"
            if (is_sandbox and sb_settings.get("kind") == "windows-desktop")
            else ("linux-vm" if is_sandbox else None)
        )
        sandbox_vm = {
            "available": sandbox_ready,
            "status": sandbox_status,
            "guestKind": sb_kind,
            "reason": sb_reason,
        }

    bridge = _ready_guest_reach_bridge(app, session_id=session_id)
    if bridge is not None:
        socket_ready = True
        browser_ready = getattr(bridge, "browser_ready", False) is True and socket_ready
        vm_isolated = getattr(bridge, "vm_isolated", False) is True
        disposable = getattr(bridge, "disposable", False) is True
        network_policy = getattr(bridge, "network_policy", None)
        sandbox_vm = {
            "available": True,
            "status": "ready",
            "guestKind": sandbox_vm.get("guestKind") or "linux-vm",
            "socketReady": socket_ready,
            "browserReady": browser_ready,
            "deviceId": bridge.device_id,
            "instanceId": getattr(bridge, "instance_id", None),
            "accessMode": getattr(bridge, "access_mode", "browser-only"),
            "vmIsolated": vm_isolated,
            "disposable": disposable,
            "networkPolicy": network_policy,
            "reason": (
                "Ready isolated Sandbox VM browser bridge."
                if browser_ready
                else "Sandbox VM Reach socket is ready, but browser readiness has not been observed."
            ),
        }
    return host_docker, sandbox_vm


def resolve_local_surfaces(app, *, session_id: str | None = None) -> dict:
    """Return a read-only snapshot of available local execution surfaces."""
    separate_browser, personal_computer = _resolve_computers(app, session_id)
    host_docker, sandbox_vm = _resolve_environments(app, session_id=session_id)
    surfaces = {
        "separate_browser": separate_browser,
        "host_docker": host_docker,
        "sandbox_vm": sandbox_vm,
        "personal_computer": personal_computer,
    }
    return {
        "surfaces": surfaces,
        "available": [kind for kind in PLACE_KINDS if surfaces[kind]["available"]],
    }


def _sandbox_vm_matches_intent(intent: str, entry: dict) -> bool:
    if intent == "verify_web":
        return entry.get("socketReady") is not False and entry.get("browserReady") is True
    has_instance_attrs = bool(
        entry.get("deviceId") or any(key in entry for key in ("vmIsolated", "disposable", "networkPolicy"))
    )
    if intent == "untrusted_file":
        if not has_instance_attrs:
            return True
        return (
            entry.get("vmIsolated") is True
            and entry.get("disposable") is True
            and entry.get("networkPolicy") == "none"
        )
    if intent == "clean_install":
        if not has_instance_attrs:
            return True
        return (
            entry.get("vmIsolated") is True
            and entry.get("disposable") is True
            and entry.get("networkPolicy") == "internet-only"
        )
    return True


def recommend_surface(intent: str, inventory: dict) -> dict | None:
    """Pick the best already-ready local surface for a task intent, or None."""
    surfaces = inventory.get("surfaces") if isinstance(inventory, dict) else None
    if not isinstance(surfaces, dict):
        return None
    for kind in _INTENT_PREFERENCES.get(intent, ()):
        entry = surfaces.get(kind)
        if not isinstance(entry, dict) or not entry.get("available") or entry.get("status") != "ready":
            continue
        if kind == "sandbox_vm" and not _sandbox_vm_matches_intent(intent, entry):
            continue
        if intent == "verify_web" and kind == "personal_computer" and entry.get("browserReady") is not True:
            continue
        return {**entry, "surface": kind}
    return None
