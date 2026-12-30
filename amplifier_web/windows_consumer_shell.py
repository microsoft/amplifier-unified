"""Per-user Windows shell entries for one qualified consumer installation.

Native ShellLink COM and HKCU only: no PowerShell, administrator, machine PATH,
trust import or external runtime. Unknown/colliding effects are retained, not
silently overwritten. Removal unregisters this app and preserves user files.
It can be repeated: entries that are already gone are skipped.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes as C
from ctypes import wintypes as W
import hashlib
import json
import ntpath
import os
from pathlib import Path

from . import windows_consumer_paths as locations
import re
import stat
import struct
import subprocess
import sys
import time
import uuid

FILE = "consumer-shell.json"
NOTE = "apps-list-version.json"
SETTLE_SECONDS = 15  # Longest wait for a closing app to release the installation folder.
# The waits for another program to close a Start-menu shortcut add up to at
# most this many seconds: once for the step that pins the shortcuts, and once
# for the step that deletes them. The Windows calls of each attempt take their
# own time, so a step that waits can take longer than this.
# Measured on hosted Windows runners, about 3 seconds after the shortcuts were
# made: the pin was refused for 0.01 s, and the delete was refused for at most
# 0.25 s. Asked which program had the file open, Windows named explorer.exe
# after 7 of 92 refused pins, and no program after the others and after the
# refused deletes. The waits are twenty times the longest of those refusals.
# A shortcut that is still held then stops the uninstall as before.
HOLD_SECONDS = 5
LINKS = {"Amplifier.lnk": "", "Amplifier status.lnk": " --status",
         "Stop Amplifier.lnk": " --stop", "Uninstall Amplifier.lnk": " --uninstall"}
# Installed schema-1 records retain the names actually created by old setup.
# Only their exact record authorizes removal during the one-time reinstall.
LEGACY_LINKS = {"Amplifier Unified.lnk" if name == "Amplifier.lnk" else name: suffix
                for name, suffix in LINKS.items()}
REGISTRY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AmplifierUnified-"

# Official System.AppUserModel.* shell shortcut property keys (propkey.h).
# All Start-menu shortcuts launch the same pythonw.exe binary; without distinct
# AppUserModelIDs and ExcludeFromShowInNewInstall/StartPinOption on utility
# shortcuts, Windows 11 Start Menu "Recently added" deduplicates them onto one
# implicit pythonw.exe identity and can invoke a utility entry instead of
# Amplifier.lnk (skipping launch() and the local TLS certificate trust dialog).
_APP_USER_MODEL_FMTID = "9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3"
_IID_PROPERTY_STORE = "886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"
_PKEY_APP_USER_MODEL_ID = 5
_PKEY_EXCLUDE_FROM_NEW_INSTALL = 8
_PKEY_START_PIN_OPTION = 12
_VT_BOOL = 11
_VT_UI4 = 19
_VT_LPWSTR = 31
_VARIANT_TRUE = -1
_START_PIN_NO_PIN_ON_INSTALL = 1
_LINK_ROLES = {
    "Amplifier.lnk": ("App", False),
    "Amplifier status.lnk": ("Status", True),
    "Stop Amplifier.lnk": ("Stop", True),
    "Uninstall Amplifier.lnk": ("Uninstall", True),
}


class _GUID(C.Structure):
    _fields_ = [("bytes", C.c_ubyte * 16)]


class _PROPERTYKEY(C.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", C.c_uint32)]


class _PROPVARIANT_VALUE(C.Union):
    _fields_ = [
        ("boolVal", C.c_short),
        ("ulVal", C.c_uint32),
        ("pwszVal", W.LPWSTR),
        ("pad", C.c_void_p * 2),
    ]


class _PROPVARIANT(C.Structure):
    _fields_ = [
        ("vt", W.WORD),
        ("wReserved1", W.WORD),
        ("wReserved2", W.WORD),
        ("wReserved3", W.WORD),
        ("value", _PROPVARIANT_VALUE),
    ]


def _guid(text):
    return _GUID((C.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le))


def _property_key(fmtid, pid):
    return _PROPERTYKEY(_guid(fmtid), pid)


def _propvariant_lpwstr(text):
    pv = _PROPVARIANT()
    pv.vt = _VT_LPWSTR
    pv.value.pwszVal = text
    return pv


def _propvariant_bool(flag):
    pv = _PROPVARIANT()
    pv.vt = _VT_BOOL
    pv.value.boolVal = _VARIANT_TRUE if flag else 0
    return pv


def _propvariant_ui4(number):
    pv = _PROPVARIANT()
    pv.vt = _VT_UI4
    pv.value.ulVal = number
    return pv


def shortcut_properties(root, name):
    """Return (AppUserModelID, exclude_from_new_install) for one Start-menu entry."""
    role, exclude = _LINK_ROLES[name]
    return f"Amplifier.{role}.{identity(root)}", exclude


def programs():
    if sys.platform != "win32":
        raise OSError("Windows shell integration requires native Windows.")
    from .windows_files import address
    shell = C.WinDLL("shell32", use_last_error=True)
    shell.SHGetFolderPathW.argtypes = [W.HWND, C.c_int, W.HANDLE, W.DWORD, W.LPWSTR]
    shell.SHGetFolderPathW.restype = C.c_long
    path = C.create_unicode_buffer(32768)
    if shell.SHGetFolderPathW(None, 2, None, 0, path) != 0:  # CSIDL_PROGRAMS, current user
        raise OSError("The user's Start menu Programs directory is unavailable.")
    return address(path.value)


def identity(root):
    return hashlib.sha256(str(root).casefold().encode()).hexdigest()[:16]


def entries(root, *, legacy=False):
    python = Path(root) / "tools/amplifier-unified/Scripts/pythonw.exe"
    if (Path(root) / "host/python/pythonw.exe").is_file():
        from .windows_consumer_payload import read
        read(root)
        python = Path(root) / "host/python/pythonw.exe"
    flags = [*(["-B"] if python.parent == Path(root) / "host/python" else []), "-I"]
    args = subprocess.list2cmdline([*flags, "-m", "amplifier_web.windows_consumer", "--root", str(root)])
    return python, {name: args + suffix for name, suffix in (LEGACY_LINKS if legacy else LINKS).items()}

def _icon(root, python):
    # Use the stable launcher's shipped asset, never the active app generation:
    # application retention can remove an older generation after an update.
    prefix = python.parent if python.parent == Path(root) / "host/python" else python.parent.parent
    return prefix / "Lib/site-packages/amplifier_web/static/favicon.ico"


def registration_values(root, version):
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("The consumer app version is invalid.")
    python, _ = entries(root)
    return {"DisplayName": "Amplifier", "DisplayVersion": version,
            "InstallLocation": str(root), "DisplayIcon": f'"{_icon(root, python)}",0',
            "UninstallString": subprocess.list2cmdline(
                [str(python), *(["-B"] if python.parent == Path(root) / "host/python" else []), "-I", "-m", "amplifier_web.windows_consumer", "--root", str(root), "--uninstall"]),
            "NoModify": 1, "NoRepair": 1}


@contextmanager
def shell_link():
    """A small typed IShellLinkW/IPersistFile/IPropertyStore owner; no arbitrary script bridge."""
    ole = C.OleDLL("ole32")
    ole.CoInitializeEx.argtypes = [C.c_void_p, W.DWORD]
    ole.CoInitializeEx.restype = C.c_long
    status = ole.CoInitializeEx(None, 2)
    if status not in (0, 1):
        raise OSError("The Windows shell COM apartment could not be initialized.")
    def call(pointer, index, restype, types, *args):
        table = C.cast(pointer, C.POINTER(C.POINTER(C.c_void_p))).contents
        return C.WINFUNCTYPE(restype, C.c_void_p, *types)(table[index])(pointer, *args)
    pointer, persist, prop_store = C.c_void_p(), C.c_void_p(), C.c_void_p()
    try:
        ole.CoCreateInstance.argtypes = [C.POINTER(_GUID), C.c_void_p, W.DWORD, C.POINTER(_GUID), C.POINTER(C.c_void_p)]
        ole.CoCreateInstance.restype = C.c_long
        clsid = _guid("00021401-0000-0000-c000-000000000046")
        iid = _guid("000214f9-0000-0000-c000-000000000046")
        if ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(pointer)) != 0:
            raise OSError("The native Windows shortcut owner is unavailable.")
        ipersist = _guid("0000010b-0000-0000-c000-000000000046")
        if call(pointer, 0, C.c_long, [C.POINTER(_GUID), C.POINTER(C.c_void_p)], C.byref(ipersist), C.byref(persist)) != 0:
            raise OSError("The Windows shortcut persistence owner is unavailable.")
        iprops = _guid(_IID_PROPERTY_STORE)
        if call(pointer, 0, C.c_long, [C.POINTER(_GUID), C.POINTER(C.c_void_p)], C.byref(iprops), C.byref(prop_store)) != 0:
            raise OSError("The Windows shortcut property store is unavailable.")
        class Link:
            def create(self, path, python, args, cwd, *, icon=None, app_id=None, exclude_from_new_install=False):
                for slot, text in ((20, str(python)), (11, args), (9, str(cwd)),
                                   (7, "Amplifier - your Windows account")):
                    if call(pointer, slot, C.c_long, [W.LPCWSTR], text) != 0:
                        raise OSError("The Windows shortcut binding could not be set.")
                if icon is not None and call(pointer, 17, C.c_long, [W.LPCWSTR, C.c_int], str(icon), 0) != 0:
                    raise OSError("The Windows shortcut icon could not be set.")
                if app_id is not None or exclude_from_new_install:
                    props = []
                    if app_id is not None:
                        props.append((_property_key(_APP_USER_MODEL_FMTID, _PKEY_APP_USER_MODEL_ID),
                                      _propvariant_lpwstr(str(app_id))))
                    if exclude_from_new_install:
                        props.append((_property_key(_APP_USER_MODEL_FMTID, _PKEY_EXCLUDE_FROM_NEW_INSTALL),
                                      _propvariant_bool(True)))
                        props.append((_property_key(_APP_USER_MODEL_FMTID, _PKEY_START_PIN_OPTION),
                                      _propvariant_ui4(_START_PIN_NO_PIN_ON_INSTALL)))
                    for key, pv in props:
                        if call(prop_store, 6, C.c_long, [C.POINTER(_PROPERTYKEY), C.POINTER(_PROPVARIANT)],
                                C.byref(key), C.byref(pv)) != 0:
                            raise OSError("The Windows shortcut Start-menu properties could not be set.")
                    if call(prop_store, 7, C.c_long, []) != 0:
                        raise OSError("The Windows shortcut Start-menu properties could not be committed.")
                if call(persist, 6, C.c_long, [W.LPCWSTR, W.BOOL], str(path), True) != 0:
                    raise OSError("The Windows shortcut could not be saved.")
            def properties(self, path):
                if call(persist, 5, C.c_long, [W.LPCWSTR, W.DWORD], str(path), 0) != 0:
                    raise OSError("The Windows shortcut could not be read.")
                ole.PropVariantClear.argtypes = [C.POINTER(_PROPVARIANT)]
                ole.PropVariantClear.restype = C.c_long
                def get_prop(pid):
                    key = _property_key(_APP_USER_MODEL_FMTID, pid)
                    pv = _PROPVARIANT()
                    if call(prop_store, 5, C.c_long, [C.POINTER(_PROPERTYKEY), C.POINTER(_PROPVARIANT)],
                            C.byref(key), C.byref(pv)) != 0:
                        raise OSError("The Windows shortcut Start-menu property could not be read.")
                    try:
                        if pv.vt == _VT_LPWSTR:
                            return pv.value.pwszVal
                        if pv.vt == _VT_BOOL:
                            return bool(pv.value.boolVal)
                        if pv.vt == _VT_UI4:
                            return int(pv.value.ulVal)
                        return None
                    finally:
                        ole.PropVariantClear(C.byref(pv))
                return {
                    "appId": get_prop(_PKEY_APP_USER_MODEL_ID),
                    "excludeFromNewInstall": bool(get_prop(_PKEY_EXCLUDE_FROM_NEW_INSTALL)),
                    "startPinOption": get_prop(_PKEY_START_PIN_OPTION),
                }
            def read(self, path, *, with_icon=False):
                if call(persist, 5, C.c_long, [W.LPCWSTR, W.DWORD], str(path), 0) != 0:
                    raise OSError("The Windows shortcut could not be read.")
                target, args = C.create_unicode_buffer(32768), C.create_unicode_buffer(32768)
                if call(pointer, 3, C.c_long, [W.LPWSTR, C.c_int, C.c_void_p, W.DWORD], target, len(target), None, 4) != 0:
                    raise OSError("The Windows shortcut target could not be verified.")
                if call(pointer, 10, C.c_long, [W.LPWSTR, C.c_int], args, len(args)) != 0:
                    raise OSError("The Windows shortcut arguments could not be verified.")
                if with_icon:
                    icon, index = C.create_unicode_buffer(32768), C.c_int()
                    if call(pointer, 16, C.c_long, [W.LPWSTR, C.c_int, C.POINTER(C.c_int)],
                            icon, len(icon), C.byref(index)) != 0:
                        raise OSError("The Windows shortcut icon could not be verified.")
                    return target.value, args.value, icon.value, index.value
                return target.value, args.value
            def details(self, path):
                if call(persist, 5, C.c_long, [W.LPCWSTR, W.DWORD], str(path), 0) != 0:
                    raise OSError("The Windows shortcut could not be read.")
                target = C.create_unicode_buffer(32768)
                args = C.create_unicode_buffer(32768)
                cwd = C.create_unicode_buffer(32768)
                description = C.create_unicode_buffer(32768)
                icon, index = C.create_unicode_buffer(32768), C.c_int()
                hotkey, show = W.WORD(), C.c_int()
                if call(pointer, 3, C.c_long, [W.LPWSTR, C.c_int, C.c_void_p, W.DWORD], target, len(target), None, 4) != 0:
                    raise OSError("The Windows shortcut target could not be verified.")
                if call(pointer, 10, C.c_long, [W.LPWSTR, C.c_int], args, len(args)) != 0:
                    raise OSError("The Windows shortcut arguments could not be verified.")
                if call(pointer, 8, C.c_long, [W.LPWSTR, C.c_int], cwd, len(cwd)) != 0:
                    raise OSError("The Windows shortcut working directory could not be verified.")
                if call(pointer, 6, C.c_long, [W.LPWSTR, C.c_int], description, len(description)) != 0:
                    raise OSError("The Windows shortcut description could not be verified.")
                if call(pointer, 16, C.c_long, [W.LPWSTR, C.c_int, C.POINTER(C.c_int)],
                        icon, len(icon), C.byref(index)) != 0:
                    raise OSError("The Windows shortcut icon could not be verified.")
                if call(pointer, 12, C.c_long, [C.POINTER(W.WORD)], C.byref(hotkey)) != 0:
                    raise OSError("The Windows shortcut hotkey could not be verified.")
                if call(pointer, 14, C.c_long, [C.POINTER(C.c_int)], C.byref(show)) != 0:
                    raise OSError("The Windows shortcut window mode could not be verified.")
                return {
                    "target": target.value,
                    "args": args.value,
                    "cwd": cwd.value,
                    "description": description.value,
                    "icon": icon.value,
                    "iconIndex": index.value,
                    "hotkey": hotkey.value,
                    "show": show.value,
                }
        yield Link()
    finally:
        if prop_store: call(prop_store, 2, W.ULONG, [])
        if persist: call(persist, 2, W.ULONG, [])
        if pointer: call(pointer, 2, W.ULONG, [])
        ole.CoUninitialize()


def _registry_values(handle):
    import winreg
    if winreg.QueryInfoKey(handle)[0]:
        raise ValueError("The installed-app entry has unexpected children.")
    return {name: (value, kind) for name, value, kind in (
        winreg.EnumValue(handle, index) for index in range(winreg.QueryInfoKey(handle)[1]))}


def _typed_registry(values):
    # REG_SZ = 1, REG_DWORD = 4. Keep reads comparable on non-Windows test hosts.
    return {name: (value, 4 if type(value) is int else 1) for name, value in values.items()}


@contextmanager
def _registry_transaction(root, values, *, remove=False, version=None):
    """Prepare a conflict-detecting native registry transaction, then commit.

    A staged delete detects conflicting same-account edits/replacement on
    commit. Commit MUST precede other removals; no compare/close/path-delete gap.
    Unsupported KTM/registry transactions refuse; never fall back to path writes.
    """
    import winreg
    kernel = C.WinDLL("kernel32", use_last_error=True)
    ktm = C.WinDLL("ktmw32", use_last_error=True)
    adv = C.WinDLL("advapi32", use_last_error=True)
    signatures = {
        "CreateTransaction": (W.HANDLE, [C.c_void_p, C.c_void_p, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.LPWSTR]),
        "CommitTransaction": (W.BOOL, [W.HANDLE]),
        "RollbackTransaction": (W.BOOL, [W.HANDLE]),
    }
    for name, (result, args) in signatures.items():
        fn = getattr(ktm, name)
        fn.restype, fn.argtypes = result, args
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [W.HANDLE], W.BOOL
    adv.RegCreateKeyTransactedW.argtypes = [
        W.HKEY, W.LPCWSTR, W.DWORD, W.LPWSTR, W.DWORD, W.DWORD,
        C.c_void_p, C.POINTER(W.HKEY), C.POINTER(W.DWORD), W.HANDLE, C.c_void_p]
    adv.RegOpenKeyTransactedW.argtypes = [
        W.HKEY, W.LPCWSTR, W.DWORD, W.DWORD, C.POINTER(W.HKEY), W.HANDLE, C.c_void_p]
    adv.RegDeleteKeyTransactedW.argtypes = [
        W.HKEY, W.LPCWSTR, W.DWORD, W.DWORD, W.HANDLE, C.c_void_p]
    for name in ("RegCreateKeyTransactedW", "RegOpenKeyTransactedW", "RegDeleteKeyTransactedW"):
        getattr(adv, name).restype = W.LONG
    transaction = ktm.CreateTransaction(None, None, 0, 0, 0, 0, None)
    if not transaction or transaction == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    committed = False
    try:
        key = REGISTRY + identity(root)
        hive = W.HKEY(C.c_int32(int(winreg.HKEY_CURRENT_USER)).value)
        handle, disposition = W.HKEY(), W.DWORD()
        if remove or version is not None:
            error = adv.RegOpenKeyTransactedW(
                hive, key, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE | (0x10000 if remove else 0),
                C.byref(handle), transaction, None)
        else:
            error = adv.RegCreateKeyTransactedW(
                hive, key, 0, None, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE,
                None, C.byref(handle), C.byref(disposition), transaction, None)
        if error:
            raise C.WinError(error)
        # PyHKEY cannot be constructed from a native handle. winreg accepts the
        # integer handle directly; retain and close our original owner exactly.
        opened = handle.value
        try:
            if remove or version is not None:
                if _registry_values(opened) != _typed_registry(values):
                    raise ValueError("The installed-app entry changed; the write was refused.")
                if remove:
                    error = adv.RegDeleteKeyTransactedW(hive, key, 0, 0, transaction, None)
                    if error:
                        raise C.WinError(error)
                else:
                    winreg.SetValueEx(opened, "DisplayVersion", 0, winreg.REG_SZ, version)
            else:
                if disposition.value != 1:  # REG_CREATED_NEW_KEY, never adopt an existing key
                    raise ValueError("The installed-app entry already exists; nothing was overwritten.")
                for name, value in values.items():
                    winreg.SetValueEx(opened, name, 0,
                                     winreg.REG_DWORD if type(value) is int else winreg.REG_SZ, value)
            def commit():
                nonlocal committed
                if committed:
                    raise RuntimeError("The registry transaction is already committed.")
                if not ktm.CommitTransaction(transaction):
                    raise C.WinError(C.get_last_error())
                committed = True
            yield commit
        finally:
            winreg.CloseKey(opened)
    finally:
        try:
            if not committed and not ktm.RollbackTransaction(transaction):
                raise C.WinError(C.get_last_error())
        finally:
            if not kernel.CloseHandle(transaction):
                raise C.WinError(C.get_last_error())


@contextmanager
def registry_change(root, values, *, remove=False):
    """Stage an exact create or removal; the caller chooses when to commit."""
    with _registry_transaction(root, values, remove=remove) as commit:
        yield commit


def registry_version(root, earlier, version):
    """Change only the version, if the entire earlier key still matches."""
    registration_values(root, version)
    with _registry_transaction(root, earlier, version=version) as commit:
        commit()


def registry(root, values=None, *, remove=False):
    import winreg
    if values is not None or remove:
        with registry_change(root, values, remove=remove) as commit:
            commit()
        return
    key = REGISTRY + identity(root)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ) as handle:
            return _registry_values(handle)
    except FileNotFoundError:
        return None


def _receipt(root):
    from .windows_files import directory
    with directory(root, owned_root=root) as owned:
        return json.loads(owned.read_private(FILE, limit=65536))


def _valid_registry_record(root, values, *, legacy=False) -> bool:
    """True only when `values` matches setup's exact schema-1 Apps-list registry shape and types."""
    if not isinstance(values, dict):
        return False
    try:
        expected = registration_values(root, values.get("DisplayVersion"))
    except ValueError:
        return False
    if legacy:
        expected["DisplayName"] = "Amplifier Unified (unsigned preview)"
    # Earlier schema-1 receipts have exactly the same values without an icon.
    # Keep their exact shape for version updates/removal; never rewrite entries
    # to add branding, and never accept a different icon in a newer receipt.
    if "DisplayIcon" not in values:
        expected.pop("DisplayIcon")
    return (
        values == expected
        and all(type(values[name]) is type(value) for name, value in expected.items())
    )


def _entry_record(root):
    row = _receipt(root)
    menu = programs()
    legacy = isinstance(row, dict) and row.get("folder") == str(
        menu / ("Amplifier Unified - " + identity(root)))
    folder = menu / (("Amplifier Unified - " if legacy else "Amplifier - ") + identity(root))
    _, links = entries(root, legacy=legacy)
    if (not isinstance(row, dict) or set(row) != {"schema", "root", "folder", "status", "links", "registry"}
            or type(row["schema"]) is not int or row["schema"] != 1
            or row["root"] != str(root) or row["folder"] != str(folder)
            or row["status"] not in ("installed", "removed") or not isinstance(row["links"], dict)
            or set(row["links"]) != set(links)
            or any(not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                   for digest in row["links"].values())
            or not _valid_registry_record(root, row["registry"], legacy=legacy)):
        raise ValueError("The Windows app entry receipt is incomplete; inspect before removal.")
    return row


def _version_record(row, version):
    return {**row, "registry": {**row["registry"], "DisplayVersion": version}}


def _finish_version(home, result):
    try:
        (home / "config/services" / NOTE).unlink(missing_ok=True)
    except OSError:
        return {**result, "noteRetained": True}
    return result


def _restore_version(root, earlier):
    from .deployment import write_private
    try:
        write_private(root / FILE, json.dumps(earlier), owned_root=root)
    except (OSError, ValueError, RuntimeError):
        pass
    # A write returning (or raising) does not prove what is now on disk.
    try:
        return _receipt(root) == earlier
    except (OSError, ValueError, RuntimeError):
        return False


def set_version(root, version, *, home) -> dict:
    """Record a confirmed app version without changing shortcuts or other values."""
    from .deployment import write_private
    from .windows_files import address
    root, home = address(root), address(home)
    try:
        earlier = _entry_record(root)
    except (OSError, ValueError, RuntimeError):
        return {"changed": False, "reason": "invalid-record"}
    if earlier["status"] != "installed":
        return {"changed": False, "reason": "not-installed"}
    try:
        registration_values(root, version)
    except ValueError:
        return {"changed": False, "reason": "invalid-version"}
    previous = earlier["registry"]["DisplayVersion"]
    if previous == version:
        return {"changed": False, "reason": "current"}
    try:
        if registry(root) != _typed_registry(earlier["registry"]):
            return {"changed": False, "reason": "registry-changed"}
        note = {"schema": 1, "root": str(root), "from": previous, "to": version}
        write_private(home / "config/services" / NOTE, json.dumps(note), owned_root=home)
    except (OSError, ValueError, RuntimeError):
        return {"changed": False, "reason": "failed"}
    try:
        write_private(root / FILE, json.dumps(_version_record(earlier, version)), owned_root=root)
    except PermissionError:
        return _finish_version(home, {"changed": False, "reason": "refused"})
    except (OSError, ValueError, RuntimeError):
        return {"changed": False, "reason": "failed", "noteRetained": True}
    try:
        registry_version(root, earlier["registry"], version)
    except (OSError, ValueError, RuntimeError) as error:
        result = {"changed": False, "reason": "refused" if isinstance(error, PermissionError) else "failed"}
        if _restore_version(root, earlier):
            return _finish_version(home, result)
        return {**result, "noteRetained": True}
    return _finish_version(home, {"changed": True, "from": previous, "to": version})


def settle_version(root, *, home) -> dict | None:
    """Settle an interrupted record/key write from the files present at startup."""
    from .windows_files import address, directory
    root, home = address(root), address(home)
    try:
        with directory(home / "config/services", owned_root=home) as owned:
            note = json.loads(owned.read_private(NOTE, limit=65536))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RuntimeError):
        return _finish_version(home, {"changed": False, "state": "unreadable-note"})
    try:
        if (not isinstance(note, dict) or set(note) != {"schema", "root", "from", "to"}
                or type(note["schema"]) is not int or note["schema"] != 1
                or not isinstance(note["root"], str)):
            raise ValueError("The Apps-list version note is invalid.")
        registration_values(root, note["from"])
        registration_values(root, note["to"])
    except ValueError:
        return _finish_version(home, {"changed": False, "state": "invalid-note"})
    if note["root"] != str(root):
        return _finish_version(home, {"changed": False, "state": "foreign-note"})
    try:
        row = _entry_record(root)
        live = registry(root)
    except (OSError, ValueError, RuntimeError):
        return _finish_version(home, {"changed": False, "state": "unreadable-entries"})
    version = row["registry"]["DisplayVersion"]
    if row["status"] != "installed" or version not in (note["from"], note["to"]):
        return _finish_version(home, {"changed": False, "state": "discarded"})
    if live == _typed_registry(row["registry"]):
        state = "agreed-from" if version == note["from"] else "agreed-to"
        return _finish_version(home, {"changed": False, "state": state})
    if version == note["to"]:
        earlier = _version_record(row, note["from"])
        if live == _typed_registry(earlier["registry"]):
            try:
                registry_version(root, earlier["registry"], note["to"])
            except (OSError, ValueError, RuntimeError):
                pass
            else:
                return _finish_version(home, {"changed": True, "state": "completed",
                                              "from": note["from"], "to": note["to"]})
        if _restore_version(root, earlier):
            return _finish_version(home, {"changed": False, "state": "rolled-back"})
        return {"changed": False, "state": "rollback-pending", "noteRetained": True}
    return _finish_version(home, {"changed": False, "state": "discarded"})


def listed(root) -> bool:
    """The Start-menu entry that opens Amplifier exists, and the entry record says so.

    The record alone is not enough. The last write of an uninstall can be
    refused after every entry is gone, and a person can delete the folder.
    """
    from .windows_files import address
    try:
        row = _receipt(address(root))
        # The folder that the record names: setup's second run reads the same one.
        if (not isinstance(row, dict) or row.get("status") != "installed"
                or not isinstance(row.get("folder"), str)):
            return False
        return any((Path(row["folder"]) / name).is_file()
                   for name in ("Amplifier.lnk", "Amplifier Unified.lnk"))
    except (OSError, ValueError):
        return False


def _free(folder):
    """Setup can add its entries at this Start-menu folder's path: none of them is there.

    True when nothing has that name. True also for the folder that stayed
    after an uninstall, when it is this account's own private folder (the
    check that every later step makes again) and no entry directly in it has
    one of the names of LINKS. Such an entry counts whatever it is (a file, a
    folder, a link), and names are compared without letter case. The folder
    stays when the person put a file into it, and when another program still
    had a shortcut open. An entry of another name is the person's: it is not
    opened, changed or removed here.

    Private means: a real folder and no link, owned by this account, in which
    no access rule gives a right to anyone but this account, SYSTEM, the
    Administrators group and TrustedInstaller.

    Every doubt is False: a link or a file at that path, a folder that fails
    that check, a folder that cannot be listed, and a path that Windows does
    not let this program look at.
    """
    from .windows_files import directory
    from .windows_removal import same_name
    try:
        os.lstat(folder)  # The entry itself: a link that leads to nothing is an entry.
    except FileNotFoundError:
        return True
    except OSError:
        return False  # Windows refused the look. That does not say that nothing is there.
    ours = {same_name(name) for name in LINKS}
    try:
        with directory(folder, owned_root=folder), os.scandir(folder) as listing:
            return not any(same_name(entry.name) in ours for entry in listing)
    except (OSError, ValueError, RuntimeError):
        # OSError: the check refused the folder, Windows refused the listing,
        # or the folder went away after the look above (a later run then adds
        # the entries). ValueError: a path that the private-file boundary does
        # not take. RuntimeError: that boundary is not available here.
        return False


def _absent(path: Path) -> bool:
    """True only when lstat confirms nothing exists at this path (not even a broken link)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _recoverable_preparing_receipt(row, root: Path, folder: Path) -> bool:
    """True only for an unstarted schema-1 preparing receipt with no Start-menu folder."""
    return (
        isinstance(row, dict)
        and set(row) == {"schema", "root", "folder", "status", "links", "registry"}
        and type(row["schema"]) is int
        and row["schema"] == 1
        and row["root"] == str(root)
        and row["folder"] == str(folder)
        and row["status"] == "preparing"
        and row["links"] == {}
        and _valid_registry_record(root, row["registry"])
        and _absent(folder)
    )


def install(root, version):
    from .windows_files import address, directory
    from .deployment import write_private
    root = address(root)
    manifest = root / FILE
    folder = None
    if not _absent(manifest):
        # The entries can be added again over the record of a finished
        # removal, over a record that still says `installed` when its recorded
        # folder is gone (the last write of an uninstall can be refused after
        # every entry is removed), or over an exact unstarted `preparing`
        # record whose Start-menu folder was never created (`links == {}`,
        # valid schema-1 registry values, and nothing at that folder path).
        # "Gone" means the folder that this record names, so that a record of
        # entries in another place is not replaced. That holds for the record
        # that this step reads here. The step writes the record later and
        # compares nothing between the two: a private file that another program
        # of this account puts there meanwhile is written over. The check below
        # also refuses when the Apps-list entry exists, and in every case in
        # which `_free` answers False for today's Start-menu folder. Callers
        # with `home` (such as `preserve()`) own checking for an unsettled
        # Apps-list version note; `install()` itself has no `home` parameter.
        # Every other record is refused.
        try:
            row = _receipt(root)
            status = row.get("status") if isinstance(row, dict) else None
            if status == "removed":
                again = True
            elif (
                status == "installed"
                and isinstance(row.get("folder"), str)
                and not Path(row["folder"]).exists()
            ):
                again = True
            elif status == "preparing":
                folder = programs() / ("Amplifier - " + identity(root))
                again = _recoverable_preparing_receipt(row, root, folder)
            else:
                again = False
        except (OSError, ValueError):
            again = False
        if not again:
            raise ValueError("Windows shell integration already has a receipt; inspect it before retrying.")
    if folder is None:
        folder = programs() / ("Amplifier - " + identity(root))
    # Before the first write: a refusal here leaves the record as it was.
    if registry(root) is not None or not _free(folder):
        raise ValueError("The Windows app entries already exist; nothing was overwritten.")
    # Validate traversal ancestors (and any existing empty private folder)
    # without creating anything so an ancestor ACL refusal never strands a
    # `preparing` receipt, and a subsequent manifest-write failure never leaves
    # behind a newly created Start-menu folder.
    with directory(folder, owned_root=folder, allow_missing=True):
        pass
    python, links = entries(root)
    values = registration_values(root, version)
    row = {"schema": 1, "root": str(root), "folder": str(folder), "status": "preparing",
           "links": {}, "registry": values}
    write_private(manifest, json.dumps(row), owned_root=root)
    with directory(folder, owned_root=folder, create=True) as owned:
        for name, args in links.items():
            path = folder / name
            # The private directory is pinned, no pre-existing file is adopted:
            # the writer refuses a name that exists, also one that appeared
            # after the check above. From there to the end of this pass the
            # step works with the new shortcut by its name, in three separate
            # steps, and holds nothing open between them: the Windows shell
            # saves to the path, the shell reads the path back, and the bytes
            # for the record are read. Two moments are therefore not covered,
            # and a first installation has both. A program of this account
            # that puts something else at that path before the save gets it
            # written: the shell writes to whatever the path names then. One
            # that replaces the saved shortcut with a private file of its own
            # before the last read gets that file's bytes recorded as this
            # installation's shortcut.
            owned.publish_private(name, b"")
            with shell_link() as link:
                icon = _icon(root, python)
                app_id, exclude_from_new_install = shortcut_properties(root, name)
                link.create(path, python, args, locations.paths(root)["workspace"],
                            icon=icon, app_id=app_id,
                            exclude_from_new_install=exclude_from_new_install)
                if link.read(path, with_icon=True) != (str(python), args, str(icon), 0):
                    raise ValueError("The actual shortcut binding differs from its intended entry.")
            row["links"][name] = hashlib.sha256(owned.read_private(name, limit=65536)).hexdigest()
            write_private(manifest, json.dumps(row), owned_root=root)
    registry(root, values)
    row["status"] = "installed"
    write_private(manifest, json.dumps(row), owned_root=root)
    return {"startMenu": str(folder), "installedAppEntry": True, "shortcuts": len(links)}


def _can_recover_initial_entries(root: Path, home: Path) -> bool:
    """True only when no Start-menu folder/registry entry exists and no shortcuts were started."""
    from .windows_files import directory
    if _absent(root):
        return False
    folder = programs() / ("Amplifier - " + identity(root))
    manifest = root / FILE
    if _absent(manifest):
        unstarted = _absent(folder)
    else:
        try:
            raw_row = _receipt(root)
        except (OSError, ValueError):
            return False
        unstarted = _recoverable_preparing_receipt(raw_row, root, folder)
    if not unstarted or registry(root) is not None:
        return False
    services_dir = home / "config/services"
    if not _absent(services_dir):
        with directory(services_dir, owned_root=home) as services:
            try:
                services.read_private(NOTE, limit=65536)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("An earlier Apps-list version change needs its saved result checked.")
    return True


def preserve(root, version, *, home):
    """Keep current entries and update DisplayVersion; legacy branded entries still rename."""
    from .windows_files import address, directory
    root, home = address(root), address(home)
    try:
        row = _entry_record(root)
    except (FileNotFoundError, ValueError):
        if _can_recover_initial_entries(root, home):
            return {**install(root, version), "recovered": True, "version": version}
        raise
    if row['status'] != 'installed':
        raise ValueError('The Windows app entries are not a completed installation.')
    with directory(home / 'config/services', owned_root=home) as services:
        try:
            services.read_private(NOTE, limit=65536)
        except FileNotFoundError:
            pass
        else:
            raise ValueError('An earlier Apps-list version change needs its saved result checked.')
    if "Amplifier Unified.lnk" in row["links"]:
        # Reuse ordinary identity-bound removal and installation. An interrupted
        # replacement keeps the existing removal/install receipt for setup.
        if not _free(programs() / ("Amplifier - " + identity(root))):
            raise ValueError('The Amplifier Start-menu entries already exist; existing entries were kept.')
        remove(root)
        return {**install(root, version), "renamed": True, "version": version}
    folder = Path(row['folder'])
    python, links = entries(root)
    with ExitStack() as pins:
        owned = pins.enter_context(directory(folder, owned_root=folder))
        pin = _held(32)
        for name, args in links.items():
            # Pin each private shortcut read-only before COM inspects it so no
            # write or replacement can race between semantic verification and
            # the version transaction, while allowing non-binding .lnk metadata
            # updates that keep the exact private target and arguments intact.
            pin(lambda: pins.enter_context(owned.pin_private(name, limit=65536)))
            with shell_link() as link:
                if link.read(folder / name) != (str(python), args):
                    raise ValueError('A Windows shortcut target changed; its entries were kept.')
        if _entry_record(root) != row or registry(root) != _typed_registry(row['registry']):
            raise ValueError('The Windows app entries changed; nothing was overwritten.')
        result = set_version(root, version, home=home)
        if (result.get('changed') is not True and result.get('reason') != 'current'
                or result.get('noteRetained')):
            raise ValueError('The Apps-list version change has no confirmed completion.')
        expected = _version_record(row, version)
        if _entry_record(root) != expected or registry(root) != _typed_registry(expected['registry']):
            raise ValueError('The Windows app entries changed during the version update.')
    return {'startMenu': str(folder), 'installedAppEntry': True, 'shortcuts': len(links),
            'preserved': True, 'version': version}


def _held(code):
    """Try again, for a bounded time, while another program has a shortcut open.

    Windows refuses the pin of a shortcut with error 32 while another open of
    that file does not share deleting. On hosted runners, asked which program
    had the shortcut open, Windows named `explorer.exe` after 7 of 92 such
    refusals and no program after the others; how `explorer.exe` had opened
    the file was not observed. Windows refuses the delete through the pinned handle
    with error 5 while a view of the file is mapped. It gives the same error 5
    for a shortcut with a read-only attribute, which no wait cures: that one
    stops the uninstall after the wait. Only a PermissionError that carries
    exactly `code` is tried again. Every other refusal, and a shortcut that
    differs from setup's record, raises at once.

    The returned function counts its waits for all shortcuts of one step
    together: HOLD_SECONDS in all, a tenth of a second each. It limits the
    number of waits, not the time of the step: the Windows calls of each
    attempt take their own time.
    """
    waits = [HOLD_SECONDS * 10]
    def attempt(action):
        while True:
            try:
                return action()
            except PermissionError as refused:
                if getattr(refused, "winerror", None) != code or waits[0] <= 0:
                    raise
            waits[0] -= 1
            time.sleep(0.1)
    return attempt


_SHLLINK_CLSID = uuid.UUID("00021401-0000-0000-c000-000000000046").bytes_le
_SHLLINK_ALLOWED_FLAGS = (
    0x00000001  # HasLinkTargetIDList
    | 0x00000002  # HasLinkInfo
    | 0x00000004  # HasName
    | 0x00000008  # HasRelativePath
    | 0x00000010  # HasWorkingDir
    | 0x00000020  # HasArguments
    | 0x00000040  # HasIconLocation
    | 0x00000080  # IsUnicode
    | 0x00000100  # ForceNoLinkInfo
    | 0x00004000  # HasExpIcon (set by IShellLinkW with IconEnvironmentDataBlock)
    | 0x00040000  # ForceNoLinkTrack
    | 0x00080000  # EnableTargetMetadata (set by IShellLinkW on Vista+)
    | 0x00100000  # DisableLinkPathTracking
    | 0x00200000  # DisableKnownFolderTracking
    | 0x00400000  # DisableKnownFolderAlias
    | 0x00800000  # AllowLinkToLink
    | 0x01000000  # UnaliasOnSave
)
# Explicit allowlist of non-binding Windows Explorer/Start Menu ExtraData blocks
# (plus IconEnvironmentDataBlock, whose icon target paths are validated against
# the expected icon alongside COM details) and their MS-SHLLINK exact or minimum
# sizes. Unknown or customization/target-redirect blocks (Console, ConsoleFE,
# Darwin, EnvironmentVariable, Shim, etc.) are refused.
_SHLLINK_ALLOWED_EXTRA_EXACT = {
    0xA0000003: 0x60,   # TrackerDataBlock (96 bytes)
    0xA0000005: 0x10,   # SpecialFolderDataBlock (16 bytes)
    0xA0000007: 0x314,  # IconEnvironmentDataBlock (788 bytes)
    0xA000000B: 0x1C,   # KnownFolderDataBlock (28 bytes)
}
_SHLLINK_ALLOWED_EXTRA_MIN = {
    0xA0000009: 12,  # PropertyStoreDataBlock (>= 12 bytes)
    0xA000000C: 10,  # VistaAndAboveIDListDataBlock (>= 10 bytes)
}


def _has_utf16le_nul(raw: bytes, start: int, end: int) -> bool:
    for offset in range(start, end - 1, 2):
        if raw[offset] == 0 and raw[offset + 1] == 0:
            return True
    return False


def _decode_utf16le_z(raw: bytes, start: int, end: int) -> str | None:
    for offset in range(start, end - 1, 2):
        if raw[offset] == 0 and raw[offset + 1] == 0:
            try:
                return raw[start:offset].decode("utf-16-le")
            except UnicodeDecodeError:
                return None
    return None


def _expand_win_env(text: str) -> str:
    env = {key.casefold(): value for key, value in os.environ.items()}
    return re.sub(r"%([^%]+)%", lambda match: env.get(match.group(1).casefold(), match.group(0)), text)


def _norm_win_path(text: str, *, expand_env: bool = False) -> str:
    if not text:
        return ""
    value = (_expand_win_env(text) if expand_env else text).replace("/", "\\")
    if ".." in value.split("\\"):
        return "\x00"
    return ntpath.normpath(value).casefold()


def _valid_icon_env_block(raw: bytes, pos: int, expected_icon: str | None) -> bool:
    """Validate MS-SHLLINK §2.5.7 IconEnvironmentDataBlock (788 bytes)."""
    ansi_end = raw.find(b"\x00", pos + 8, pos + 268)
    if ansi_end == -1:
        return False
    target_unicode = _decode_utf16le_z(raw, pos + 268, pos + 788)
    if target_unicode is None:
        return False
    try:
        target_ansi = raw[pos + 8 : ansi_end].decode("mbcs" if sys.platform == "win32" else "latin-1")
    except UnicodeDecodeError:
        return False
    if expected_icon is None:
        return True
    if not expected_icon:
        return False
    expected_norm = _norm_win_path(expected_icon)
    if target_unicode:
        if _norm_win_path(target_unicode, expand_env=True) != expected_norm:
            return False
        if (
            target_ansi
            and target_unicode.isascii()
            and _norm_win_path(target_ansi, expand_env=True) != expected_norm
        ):
            return False
        return True
    return _norm_win_path(target_ansi, expand_env=True) == expected_norm


def _valid_link_info(raw: bytes, pos: int, total: int) -> int | None:
    """Validate MS-SHLLINK §2.3 LinkInfo header and internal offset bounds."""
    if pos + 28 > total:
        return None
    (
        size,
        header_size,
        flags,
        volume_id_offset,
        local_base_path_offset,
        common_net_offset,
        common_path_suffix_offset,
    ) = struct.unpack_from("<IIIIIII", raw, pos)
    if size < 28 or pos + size > total:
        return None
    if header_size < 28 or (28 < header_size < 36) or header_size > size:
        return None
    if flags & ~0x03:
        return None
    end = pos + size
    if flags & 0x01:
        if not (header_size <= volume_id_offset <= size - 16):
            return None
        vol_size = struct.unpack_from("<I", raw, pos + volume_id_offset)[0]
        if vol_size < 16 or volume_id_offset + vol_size > size:
            return None
        if not (header_size <= local_base_path_offset < size):
            return None
        if raw.find(b"\x00", pos + local_base_path_offset, end) == -1:
            return None
    elif volume_id_offset != 0 or local_base_path_offset != 0:
        return None
    if flags & 0x02:
        if not (header_size <= common_net_offset <= size - 20):
            return None
        net_size = struct.unpack_from("<I", raw, pos + common_net_offset)[0]
        if net_size < 20 or common_net_offset + net_size > size:
            return None
    elif common_net_offset != 0:
        return None
    if not (header_size <= common_path_suffix_offset < size):
        return None
    if raw.find(b"\x00", pos + common_path_suffix_offset, end) == -1:
        return None
    if header_size >= 36:
        local_unicode_offset, suffix_unicode_offset = struct.unpack_from("<II", raw, pos + 28)
        if flags & 0x01:
            if not (header_size <= local_unicode_offset <= size - 2):
                return None
            if not _has_utf16le_nul(raw, pos + local_unicode_offset, end):
                return None
        elif local_unicode_offset != 0:
            return None
        if suffix_unicode_offset != 0:
            if not (header_size <= suffix_unicode_offset <= size - 2):
                return None
            if not _has_utf16le_nul(raw, pos + suffix_unicode_offset, end):
                return None
    return end


def _valid_drifted_shortcut_bytes(raw: bytes, *, expected_icon: str | None = None) -> bool:
    """True only for a structurally intact MS-SHLLINK file with allowlisted metadata only.

    Accepts legitimate Windows OS metadata refreshes (target timestamps/size,
    LinkTargetIDList PIDL metadata, valid LinkInfo, and allowlisted Windows
    ExtraData blocks: TrackerDataBlock, SpecialFolderDataBlock,
    IconEnvironmentDataBlock validated against expected_icon,
    PropertyStoreDataBlock, KnownFolderDataBlock, VistaAndAboveIDListDataBlock)
    while rejecting non-shortcut files, truncated/trailing bytes, unsupported
    LinkFlags (elevation, shim, Darwin, target environment-path expansion, etc.),
    hotkey/window customizations, corrupt LinkInfo offsets, and any unknown or
    customization ExtraData block.
    """
    if not isinstance(raw, bytes) or len(raw) < 76:
        return False
    header_size = struct.unpack_from("<I", raw, 0)[0]
    if header_size != 0x4C or raw[4:20] != _SHLLINK_CLSID:
        return False
    link_flags = struct.unpack_from("<I", raw, 20)[0]
    if link_flags & ~_SHLLINK_ALLOWED_FLAGS:
        return False
    icon_index, show_cmd, hotkey, res1, res2, res3 = struct.unpack_from("<iIHHII", raw, 56)
    if icon_index != 0 or show_cmd != 1 or hotkey != 0 or (res1, res2, res3) != (0, 0, 0):
        return False
    pos = 76
    total = len(raw)
    # Optional LinkTargetIDList (HasLinkTargetIDList = 0x01).
    if link_flags & 0x01:
        if pos + 2 > total:
            return False
        idlist_size = struct.unpack_from("<H", raw, pos)[0]
        pos += 2
        end = pos + idlist_size
        if idlist_size < 2 or end > total:
            return False
        inner = pos
        terminated = False
        while inner + 2 <= end:
            item_size = struct.unpack_from("<H", raw, inner)[0]
            if item_size == 0:
                inner += 2
                terminated = True
                break
            if item_size < 2 or inner + item_size > end:
                return False
            inner += item_size
        if not terminated or inner != end:
            return False
        pos = end
    # Optional LinkInfo (HasLinkInfo = 0x02).
    if link_flags & 0x02:
        next_pos = _valid_link_info(raw, pos, total)
        if next_pos is None:
            return False
        pos = next_pos
    # Optional StringData in exact MS-SHLLINK order:
    # HasName (0x04), HasRelativePath (0x08), HasWorkingDir (0x10),
    # HasArguments (0x20), HasIconLocation (0x40).
    char_width = 2 if (link_flags & 0x80) else 1
    for bit in (0x04, 0x08, 0x10, 0x20, 0x40):
        if link_flags & bit:
            if pos + 2 > total:
                return False
            count = struct.unpack_from("<H", raw, pos)[0]
            pos += 2
            byte_len = count * char_width
            if pos + byte_len > total:
                return False
            pos += byte_len
    # ExtraData blocks ending with a 4-byte TerminalBlock (< 4) at exact EOF.
    terminated = False
    while pos + 4 <= total:
        block_size = struct.unpack_from("<I", raw, pos)[0]
        if block_size < 4:
            pos += 4
            terminated = True
            break
        if block_size < 8 or pos + block_size > total:
            return False
        signature = struct.unpack_from("<I", raw, pos + 4)[0]
        if signature in _SHLLINK_ALLOWED_EXTRA_EXACT:
            if block_size != _SHLLINK_ALLOWED_EXTRA_EXACT[signature]:
                return False
            if signature == 0xA0000007 and not _valid_icon_env_block(raw, pos, expected_icon):
                return False
        elif signature in _SHLLINK_ALLOWED_EXTRA_MIN:
            if block_size < _SHLLINK_ALLOWED_EXTRA_MIN[signature]:
                return False
        else:
            return False
        pos += block_size
    return terminated and pos == total


def _expected_shortcut_binding(root, row, python, args, *, legacy):
    icon = (str(_icon(root, python)), 0) if "DisplayIcon" in row["registry"] else ("", 0)
    descriptions = (
        ("Amplifier Unified - your Windows account", "Amplifier - your Windows account")
        if legacy else ("Amplifier - your Windows account",)
    )
    return {
        "target": str(python),
        "args": args,
        "cwd": str(locations.paths(root)["workspace"]),
        "descriptions": descriptions,
        "icon": icon[0],
        "iconIndex": icon[1],
        "hotkey": 0,
        "show": 1,
    }


def _verify_drifted_shortcut(path, raw, expected):
    if not _valid_drifted_shortcut_bytes(raw, expected_icon=expected["icon"]):
        raise ValueError("Owned private file changed; removal refused.")
    with shell_link() as link:
        actual = link.details(path)
    if (actual.get("target") != expected["target"]
            or actual.get("args") != expected["args"]
            or actual.get("cwd") != expected["cwd"]
            or actual.get("description") not in expected["descriptions"]
            or actual.get("icon") != expected["icon"]
            or actual.get("iconIndex") != expected["iconIndex"]
            or actual.get("hotkey") != expected["hotkey"]
            or actual.get("show") != expected["show"]):
        raise ValueError("A Windows shortcut binding changed; removal refused.")


def _prepare_shortcut_removal(owned, stack, root, row, path, name, python, args, *, legacy):
    # Pin the private shortcut read-only with full NTFS identity BEFORE any COM
    # inspection so no write, replacement, or symlink swap can race between
    # byte/structural validation and COM binding reads.
    with owned.pin_private(name, limit=65536, with_identity=True) as (raw, pinned_identity):
        live_digest = hashlib.sha256(raw).hexdigest()
        recorded_digest = row["links"][name]
        if live_digest == recorded_digest:
            # Fast path: exact install-time bytes match; verify COM target/args
            # while pinned, then re-pin for handle-based deletion bound to both
            # the recorded SHA-256 and observed file identity.
            with shell_link() as link:
                if link.read(path) != (str(python), args):
                    raise ValueError("A Windows shortcut target changed; no entries were removed.")
            target_digest = recorded_digest
        else:
            # Drift path: live bytes differ from the install-time SHA-256 (e.g.
            # Windows Explorer/Start Menu/link-tracking refreshed non-binding
            # .lnk metadata). Validate strict MS-SHLLINK structure and full COM
            # binding properties while still holding this read-only pin.
            expected = _expected_shortcut_binding(root, row, python, args, legacy=legacy)
            _verify_drifted_shortcut(path, raw, expected)
            target_digest = live_digest
    # Close the read-only pin first (COM and read-only handles cannot share
    # DELETE on Windows), then immediately acquire the handle-based removal pin
    # bound to BOTH the verified digest and the exact observed file identity.
    return stack.enter_context(
        owned.removal_private(name, target_digest, expected_identity=pinned_identity)
    )


@contextmanager
def removal(root, *, progress=None):
    """Prepare removal of this installation's own entries; `finish` removes them.

    Entering changes nothing. It checks and pins every entry that still exists,
    so the caller can stop the app first and remove the entries last. An entry
    that an earlier, interrupted removal already took away is skipped: a second
    uninstall completes. Each existing shortcut is pinned read-only with full
    NTFS identity before any COM inspection, then re-pinned for handle-based
    deletion bound to both the verified SHA-256 and exact file identity. An
    entry that differs from setup's record refuses, except a private Start-menu
    `.lnk` whose bytes drifted only in allowlisted non-binding Windows metadata
    while its intact MS-SHLLINK structure and COM binding (target, arguments,
    working directory, description, icon, hotkey and window mode) remain exact.
    A shortcut that another program has open is tried again, in the pin and in
    the delete, with waits of HOLD_SECONDS in all for each (`_held`).

    `progress(name)` names the step that is about to run: `apps-entry`,
    `shortcuts`, `receipt`. `finish` releases the pins itself, so the entries
    are gone before it records the removal.
    """
    from .windows_files import address, directory
    from .deployment import write_private
    step = progress or (lambda name: None)
    root = address(root)
    row = _entry_record(root)
    folder = Path(row["folder"])
    legacy = "Amplifier Unified.lnk" in row["links"]
    python, links = entries(root, legacy=legacy)
    result = {"shortcutsRemoved": True, "installedAppEntryRemoved": True, "userDataRetained": True}
    if row["status"] == "removed":
        # A completed earlier removal. A second removal changes nothing.
        yield lambda: dict(result)
        return
    with ExitStack() as stack:
        removers, commit = [], None
        try:
            owned = stack.enter_context(directory(folder, owned_root=folder))
        except FileNotFoundError:
            owned = None  # The whole Start-menu folder is already gone.
        # Keep ALL verified handles (deny WRITE/DELETE sharing) through effects.
        pin = _held(32)
        for name, args in links.items() if owned else ():
            path = folder / name
            try:
                entry_stat = os.lstat(path)
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(entry_stat.st_mode)
                    or getattr(entry_stat, "st_reparse_tag", 0)
                    or not stat.S_ISREG(entry_stat.st_mode)):
                raise PermissionError("private-file path is a reparse point, hardlink, or wrong type")
            removers.append(pin(lambda name=name, args=args, path=path: _prepare_shortcut_removal(
                owned, stack, root, row, path, name, python, args, legacy=legacy)))
        try:
            commit = stack.enter_context(registry_change(root, row["registry"], remove=True))
        except FileNotFoundError:
            pass  # The installed-app entry is already gone.
        def finish():
            # The commit can refuse because another program edited the key; it
            # runs before any shortcut is removed. Later genuine I/O failures
            # can leave partial effects, which the next removal completes.
            step("apps-entry")
            if commit is not None:
                commit()
            step("shortcuts")
            delete = _held(5)
            for remove_link in removers:
                delete(remove_link)
            stack.close()  # Release the pins: Windows removes the shortcuts now.
            try:
                os.rmdir(folder)  # Only when empty; a file the person added stays.
            except OSError:
                pass
            step("receipt")
            row["status"] = "removed"
            # Setup reads this status on a later run. Every entry is gone, so a
            # refused write does not fail the removal; it is reported instead.
            for attempt in range(max(1, SETTLE_SECONDS * 2)):
                try:
                    write_private(root / FILE, json.dumps(row), owned_root=root)
                    return dict(result)
                except PermissionError as refused:
                    # The app's worker programs end a moment after its task
                    # reports that it stopped. Until then Windows refuses a
                    # replaced file in the installation folder.
                    error = refused
                    if attempt < SETTLE_SECONDS * 2 - 1:
                        time.sleep(0.5)
                except (OSError, ValueError, RuntimeError) as failed:
                    error = failed
                    break
            return {**result, "receiptError": error}
        yield finish


def remove(root):
    with removal(root) as finish:
        return finish()
