"""Passive, bounded facts for the retained native workspace child only.

No captions, process paths, input, activation or desktop switching. Desktop
names can be compared within the caller's observed station/session but are
not object identities. This does not qualify an ordinary foreground launch.
"""
import ctypes as C
from ctypes import wintypes as W
import os
import subprocess
import time


class Win32Desktop:
    def __init__(self):
        self.user = C.WinDLL("user32", use_last_error=True)
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        for name, args, result in (
            ("EnumWindows", [self.callback, W.LPARAM], W.BOOL),
            ("GetWindowThreadProcessId", [W.HWND, C.POINTER(W.DWORD)], W.DWORD),
            ("GetForegroundWindow", [], W.HWND), ("GetShellWindow", [], W.HWND),
            ("IsWindowVisible", [W.HWND], W.BOOL), ("IsWindowEnabled", [W.HWND], W.BOOL),
            ("IsIconic", [W.HWND], W.BOOL),
            ("GetThreadDesktop", [W.DWORD], W.HANDLE),
            ("GetProcessWindowStation", [], W.HANDLE),
            ("OpenInputDesktop", [W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
            ("CloseDesktop", [W.HANDLE], W.BOOL),
            ("GetUserObjectInformationW", [W.HANDLE, C.c_int, C.c_void_p, W.DWORD,
                                            C.POINTER(W.DWORD)], W.BOOL),
        ):
            function = getattr(self.user, name)
            function.argtypes, function.restype = args, result
        self.kernel.ProcessIdToSessionId.argtypes = [W.DWORD, C.POINTER(W.DWORD)]
        self.kernel.ProcessIdToSessionId.restype = W.BOOL
        self.kernel.GetCurrentThreadId.argtypes = []
        self.kernel.GetCurrentThreadId.restype = W.DWORD

    def session(self, pid):
        value = W.DWORD()
        if not self.kernel.ProcessIdToSessionId(pid, C.byref(value)):
            raise C.WinError(C.get_last_error())
        return value.value

    def owner(self, window):
        pid = W.DWORD()
        thread = self.user.GetWindowThreadProcessId(window, C.byref(pid))
        if not thread or not pid.value:
            raise C.WinError(C.get_last_error())
        return thread, pid.value

    def name(self, handle):
        if not handle:
            raise C.WinError(C.get_last_error())
        # Do not allocate from an OS-supplied length or export an unknown name.
        value, needed = C.create_unicode_buffer(512), W.DWORD()
        if not self.user.GetUserObjectInformationW(handle, 2, value, C.sizeof(value), C.byref(needed)):
            raise C.WinError(C.get_last_error())
        return value.value.casefold()

    def station(self):
        return self.name(self.user.GetProcessWindowStation())

    def desktop(self, thread=None):
        # GetThreadDesktop's borrowed handle must not be closed.
        return self.name(self.user.GetThreadDesktop(thread or self.kernel.GetCurrentThreadId()))

    def input_desktop(self):
        handle = self.user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS only
        if not handle:
            raise C.WinError(C.get_last_error())
        try:
            return self.name(handle)
        finally:
            if not self.user.CloseDesktop(handle):
                raise C.WinError(C.get_last_error())

    def foreground(self):
        return self.user.GetForegroundWindow() or 0

    def shell(self):
        return self.user.GetShellWindow() or 0

    def windows(self):
        values = []
        def collect(window, _):
            if len(values) == 2048:
                return False
            values.append(window)
            return True
        completed = self.user.EnumWindows(self.callback(collect), 0)
        if not completed and len(values) != 2048:
            raise C.WinError(C.get_last_error())
        return values, bool(completed)

    def flags(self, window):
        return {"visible": bool(self.user.IsWindowVisible(window)),
                "enabled": bool(self.user.IsWindowEnabled(window)),
                "minimized": bool(self.user.IsIconic(window))}


def error_code(error):
    value = getattr(error, "winerror", None)
    return value if type(value) is int and 0 <= value <= 0xffffffff else None


def relation(left, right, *, names=False):
    if left is None or right is None:
        return "unknown"
    return ("name-match" if names else "same") if left == right else ("name-different" if names else "different")


def desktop_kind(value):
    return "unknown" if value is None else value if value in ("default", "winlogon") else "other"


def snapshot(api, pid):
    """Project OS facts, never names/handles/PIDs or arbitrary exception text."""
    errors = {}
    def read(operation, function, *args):
        try:
            return function(*args)
        except Exception as error:
            errors[operation] = {"status": "unavailable", "winerror": error_code(error)}
            return None
    caller = os.getpid()
    caller_session = read("caller-session", api.session, caller)
    target_session = read("target-session", api.session, pid)
    station = read("caller-station", api.station)
    caller_desktop = read("caller-desktop", api.desktop)
    input_desktop = read("input-desktop", api.input_desktop)
    foreground = read("foreground-window", api.foreground)
    foreground_owner = read("foreground-owner", api.owner, foreground) if foreground else None
    shell = read("shell-window", api.shell)
    shell_owner = read("shell-owner", api.owner, shell) if shell else None
    category = "unknown" if foreground is None else "none" if not foreground else "unknown"
    foreground_session = None
    if foreground_owner:
        foreground_pid = foreground_owner[1]
        category = ("target" if foreground_pid == pid else "caller" if foreground_pid == caller
                    else "shell" if shell_owner and foreground_pid == shell_owner[1] else "other")
        foreground_session = read("foreground-session", api.session, foreground_pid)
    enumeration = read("window-enumeration", api.windows)
    windows = []
    count = 0
    if enumeration is not None:
        for window in enumeration[0]:
            owner = read("window-owner", api.owner, window)
            if owner is None or owner[1] != pid:
                continue
            count += 1
            if len(windows) == 8:
                continue
            flags = read("target-flags", api.flags, window)
            target_desktop = read("target-desktop", api.desktop, owner[0])
            # A disappearing/reused HWND must not acquire the child's identity.
            confirmed = read("target-owner-confirmation", api.owner, window) == owner
            windows.append({"binding": "exact-child-pid" if confirmed else "changed",
                "visible": flags["visible"] if confirmed and flags else None,
                "enabled": flags["enabled"] if confirmed and flags else None,
                "minimized": flags["minimized"] if confirmed and flags else None,
                "foreground": window == foreground if confirmed and foreground is not None else None,
                "desktop": desktop_kind(target_desktop) if confirmed else "unknown",
                "desktopToCaller": relation(target_desktop, caller_desktop, names=True) if confirmed else "unknown",
                "desktopToInput": relation(target_desktop, input_desktop, names=True) if confirmed else "unknown"})
    return {"callerInteractiveSession": caller_session > 0 if caller_session is not None else None,
        "targetSessionToCaller": relation(target_session, caller_session),
        "callerStation": "unknown" if station is None else "interactive" if station == "winsta0" else "other",
        "callerDesktop": desktop_kind(caller_desktop), "inputDesktop": desktop_kind(input_desktop),
        "callerDesktopToInput": relation(caller_desktop, input_desktop, names=True),
        "desktopComparison": "names-only-not-object-identity",
        "foreground": {"category": category, "sessionToCaller": relation(foreground_session, caller_session)},
        "enumerationScope": "caller-desktop-only",
        "enumeration": "unknown" if enumeration is None else "complete" if enumeration[1] else "limited",
        "targetWindowCount": count if enumeration is not None else None, "windows": windows, "errors": errors}


def run(command, *, cwd, timeout, observation):
    """Same child/streams/deadline, with passive sampling while it is alive."""
    observation.update(status="observing", ordinaryLaunch=False, sampleCount=0,
                       first=None, firstTarget=None, latestTarget=None, last=None)
    try:
        api = Win32Desktop()
    except Exception as error:
        api = None
        observation.update(status="unavailable", winerror=error_code(error))
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
        started = time.monotonic()
        try:
            while child.poll() is None:
                if time.monotonic() - started >= timeout:
                    raise subprocess.TimeoutExpired(command, timeout)
                if api is not None and observation["sampleCount"] < 181:
                    try:
                        facts = snapshot(api, child.pid)
                    except Exception as error:
                        # An observer fault must not interrupt or retry the
                        # original check. Retain prior samples and keep waiting.
                        observation.update(status="observation-error", winerror=error_code(error))
                        api = None
                    else:
                        item = {"elapsedMs": round((time.monotonic() - started) * 1000), **facts}
                        observation["sampleCount"] += 1
                        if observation["first"] is None:
                            observation["first"] = item
                        observation["last"] = item
                        if any(window["binding"] == "exact-child-pid" for window in facts["windows"]):
                            if observation["firstTarget"] is None:
                                observation["firstTarget"] = item
                            observation["latestTarget"] = item
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    child.wait(timeout=min(1, remaining))
                except subprocess.TimeoutExpired:
                    pass
            observation["childCompletion"] = "exited"
            return subprocess.CompletedProcess(command, child.returncode)
        except BaseException as error:
            # Like subprocess.run: kill/wait only this owned child on timeout or
            # interruption. Existing process-reference cleanup remains separate.
            child.kill()
            child.wait()
            observation["childCompletion"] = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "interrupted"
            raise
        finally:
            if observation["status"] == "observing":
                observation["status"] = "observed" if observation["sampleCount"] else "exited-before-observation"
