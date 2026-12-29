"""Bounded private config files on native Windows local fixed NTFS.

This is not a general filesystem, settings migration, or durable authority
checkpoint backend. ACL validation, not sharing, blocks foreign
WRITE_ATTRIBUTES/reparse conversion. Trusted OS administrators and other
processes running as the current TokenUser remain inside the trust boundary.
Publication flushes the file, not a directory/power-loss durability promise.

A pin is an open handle on every folder of a path, down to the folder that
the caller named. Each handle asks for attributes and security information
only. A pin does not keep that last folder in its place: on hosted Windows
runners another program of this account renamed it, and removed it when it
was empty, while a pin was open. The pin's next check (`_check`) then
refused, and nothing was written. Windows refused a rename of the two folders
above it. So a pin covers what goes through its handles and its checks. It
does not cover an act by a path, while the pin is open or after it: the path
can name another folder then. The measurements are described in the design
("Private config and credential boundary",
docs/design/native-windows-installation.md).
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as C
import errno
import io
import os
from pathlib import Path, PureWindowsPath
import re
import sys
import time
import uuid

DWORD, WORD, BYTE = C.c_uint32, C.c_uint16, C.c_ubyte
BOOL, HANDLE, PVOID = C.c_int32, C.c_void_p, C.c_void_p
PDWORD = C.POINTER(DWORD)


class SECURITY_ATTRIBUTES(C.Structure):
    _fields_ = [("length", DWORD), ("descriptor", PVOID), ("inherit", BOOL)]


class FILETIME(C.Structure):
    _fields_ = [("low", DWORD), ("high", DWORD)]


class FILE_INFO(C.Structure):
    _fields_ = [
        ("attributes", DWORD), ("creation", FILETIME), ("access", FILETIME),
        ("write", FILETIME), ("volume", DWORD), ("size_high", DWORD),
        ("size_low", DWORD), ("links", DWORD), ("index_high", DWORD), ("index_low", DWORD),
    ]


class FILE_RENAME_INFO(C.Structure):
    # FileRenameInfoEx selects the DWORD Flags union arm. WCHAR is UTF-16,
    # including on POSIX hosts checking this Win64 layout.
    _fields_ = [("Flags", DWORD), ("RootDirectory", HANDLE),
                ("FileNameLength", DWORD), ("FileName", WORD * 1)]


class ACL_INFO(C.Structure):
    _fields_ = [("count", DWORD), ("used", DWORD), ("free", DWORD)]


class ACE(C.Structure):
    _fields_ = [("kind", BYTE), ("flags", BYTE), ("size", WORD), ("mask", DWORD)]


# Explicit Win64 pointer returns and fixed-width scalar arguments. Do not use
# ctypes.wintypes' host-dependent c_ulong when testing layouts on POSIX.
_SIGNATURES = {
    "CreateFileW": (HANDLE, [C.c_wchar_p, DWORD, DWORD, C.POINTER(SECURITY_ATTRIBUTES), DWORD, DWORD, HANDLE]),
    "CreateDirectoryW": (BOOL, [C.c_wchar_p, C.POINTER(SECURITY_ATTRIBUTES)]),
    "CloseHandle": (BOOL, [HANDLE]),
    "GetCurrentProcess": (HANDLE, []),
    "GetFileInformationByHandle": (BOOL, [HANDLE, C.POINTER(FILE_INFO)]),
    "GetFinalPathNameByHandleW": (DWORD, [HANDLE, C.c_wchar_p, DWORD, DWORD]),
    "GetVolumeInformationByHandleW": (BOOL, [HANDLE, C.c_wchar_p, DWORD, PDWORD, PDWORD, PDWORD, C.c_wchar_p, DWORD]),
    "GetDriveTypeW": (DWORD, [C.c_wchar_p]),
    "ReadFile": (BOOL, [HANDLE, PVOID, DWORD, PDWORD, PVOID]),
    "WriteFile": (BOOL, [HANDLE, PVOID, DWORD, PDWORD, PVOID]),
    "FlushFileBuffers": (BOOL, [HANDLE]),
    "SetFileInformationByHandle": (BOOL, [HANDLE, C.c_int32, PVOID, DWORD]),
    "LocalFree": (PVOID, [PVOID]),
    "OpenProcessToken": (BOOL, [HANDLE, DWORD, C.POINTER(HANDLE)]),
    "GetTokenInformation": (BOOL, [HANDLE, DWORD, PVOID, DWORD, PDWORD]),
    "ConvertSidToStringSidW": (BOOL, [PVOID, C.POINTER(C.c_wchar_p)]),
    "ConvertStringSecurityDescriptorToSecurityDescriptorW": (BOOL, [C.c_wchar_p, DWORD, C.POINTER(PVOID), PDWORD]),
    "GetSecurityInfo": (DWORD, [HANDLE, DWORD, DWORD, C.POINTER(PVOID), C.POINTER(PVOID), C.POINTER(PVOID), C.POINTER(PVOID), C.POINTER(PVOID)]),
    "GetSecurityDescriptorControl": (BOOL, [PVOID, C.POINTER(WORD), PDWORD]),
    "GetAclInformation": (BOOL, [PVOID, PVOID, DWORD, DWORD]),
    "GetAce": (BOOL, [PVOID, DWORD, C.POINTER(PVOID)]),
    "IsValidSid": (BOOL, [PVOID]),
}
_SECURITY_FUNCTIONS = frozenset({
    "OpenProcessToken", "GetTokenInformation", "ConvertSidToStringSidW",
    "ConvertStringSecurityDescriptorToSecurityDescriptorW", "GetSecurityInfo",
    "GetSecurityDescriptorControl", "GetAclInformation", "GetAce", "IsValidSid",
})
_OS_AUTHORITIES = frozenset({
    "S-1-5-18",  # SYSTEM
    "S-1-5-32-544",  # Administrators
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
})
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)
_INVALID = C.c_void_p(-1).value
_MUTATION = 0x500D0156  # generic all/write, delete, owner/DACL, data/EA/attributes/delete-child
_KNOWN_MASK = 0xF01F01FF
_MAX_CONTENT = 1024 * 1024
# A reader that meets a replacement opens the name again: at most this many
# attempts for one name, and no further attempt begins after this many seconds.
# The first attempt has no time test.
_REPLACED_ATTEMPTS = 8
_REPLACED_SECONDS = 2.0


class PrivateFileUnlinked(PermissionError):
    """The open object has no name now: it was replaced or removed while open.

    This is not a statement about the file that has the name now, and it is
    not a hardlink. The object is never trusted.
    """


class PrivateFileUnsettled(PermissionError):
    """Each bounded attempt opened an object that lost its name; nothing was read."""


def _component(name: str) -> None:
    if (not isinstance(name, str) or not name or name in {".", ".."}
            or len(name.encode("utf-16-le")) // 2 > 255
            or name.endswith((".", " "))
            or any(char in name for char in '<>:"/\\|?*~')
            or any(ord(char) < 32 for char in name)
            or _RESERVED.fullmatch(name.split(".")[0].rstrip(" "))):
        raise ValueError("unsafe Windows private-file component")


def _local(value: str) -> PureWindowsPath:
    path = PureWindowsPath(value)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or len(path.parts) > 64 or len(value.encode("utf-16-le")) // 2 > 240):
        raise ValueError("private files require a bounded absolute local Windows drive path")
    # Validate lexical components before PurePath can discard a dot segment.
    if len(value) > 3:
        for part in value.replace("/", "\\")[3:].split("\\"):
            _component(part)
    return path


def address(value: str | os.PathLike) -> Path:
    """Expand and anchor without resolve(), stat(), or following any links.

    Keep '..' and alias checks ahead of filesystem access on Windows. Passing an
    already-resolved unsafe path cannot recover its original spelling.
    """
    raw = os.path.expanduser(os.fspath(value))
    if os.name == "nt":
        parsed = PureWindowsPath(raw)
        if ((parsed.drive and not parsed.is_absolute())
                or (raw.startswith(("\\", "/")) and not parsed.drive)):
            raise ValueError("drive-relative/root-relative private Windows paths are unsupported")
        if not parsed.is_absolute():
            raw = str(Path.cwd()) + "\\" + raw
        _local(raw)
        raw = raw[0].upper() + raw[1:]  # drive spelling is not a distinct identity
    elif not Path(raw).is_absolute():
        raw = str(Path.cwd() / raw)
    return Path(raw)


def _is_appcontainer_capability_sid(sid: str) -> bool:
    """True for canonical Windows AppContainer capability SIDs (S-1-15-3-<rid>...)."""
    parts = sid.split("-")
    return (
        5 <= len(parts) <= 18
        and parts[:4] == ["S", "1", "15", "3"]
        and all(
            part.isascii()
            and part.isdigit()
            and (part == "0" or not part.startswith("0"))
            and int(part) <= 0xFFFFFFFF
            for part in parts[4:]
        )
    )


def _check_ace(kind: int, flags: int, mask: int, sid: str, *, private: bool,
               anchored_root: bool = False) -> None:
    if anchored_root and private:
        raise ValueError("A private directory cannot use traversal-root rights")
    if kind not in {0, 1} or flags & ~0x1F or mask & ~_KNOWN_MASK:
        raise PermissionError("unsupported Windows private-file ACE or access mask")
    if kind == 1:  # deny cannot broaden rights
        return
    if sid in {"owner", "S-1-3-4", *_OS_AUTHORITIES}:
        return
    if flags & 8 and not private:
        # Traversal ancestors can carry creator/inherit-only grants. Existing
        # children are checked separately; newly owned children are protected.
        return
    if not private and _is_appcontainer_capability_sid(sid):
        # Windows Store/MSIX apps stamp AppContainer capability ACEs (S-1-15-3-...)
        # on per-user traversal ancestors such as Start Menu. Windows SeAccessCheck
        # intersects AppContainer capability grants with normal user/group grants:
        # a foreign user's AppContainer gains no mutation rights beyond normal
        # user/group ACEs, while a same-user AppContainer holding that capability
        # stays within the same-TokenUser trust boundary documented at the top of
        # this module. Owned private directories and files (private=True) still
        # reject capability ACEs.
        return
    # Above owned_root, FILE_ADD_SUBDIRECTORY (4) alone is safe; FILE_ADD_FILE
    # (2) and FILE_WRITE_ATTRIBUTES (0x100) can permit reparse conversion.
    mutation = _MUTATION & ~4
    if anchored_root:
        # A volume root cannot be renamed. An existing protected first child
        # keeps it nonempty, so it cannot be deleted or made a reparse point.
        # DELETE_CHILD, WRITE_DAC/OWNER and generic grants remain forbidden.
        mutation &= ~(0x10000 | 2 | 0x10 | 0x100)
    if (mask != 0 if private else bool(mask & mutation)):
        raise PermissionError("Windows private-file DACL grants foreign access")


def _identity(info: FILE_INFO) -> tuple[int, int, int]:
    return info.volume, info.index_high, info.index_low


class _API:
    def __init__(self):
        if os.name != "nt" or C.sizeof(HANDLE) != 8:
            raise RuntimeError("private-file backend requires native Win64 local NTFS")
        kernel = C.WinDLL("kernel32", use_last_error=True)
        security = C.WinDLL("advapi32", use_last_error=True)
        for name, (result, arguments) in _SIGNATURES.items():
            function = getattr(security if name in _SECURITY_FUNCTIONS else kernel, name)
            function.restype, function.argtypes = result, arguments
            setattr(self, name, function)
        self.sid = self._token_user()

    @staticmethod
    def ok(result):
        if not result:
            raise C.WinError(C.get_last_error())

    def close(self, handle):
        self.ok(self.CloseHandle(handle))

    def sid_text(self, pointer):
        self.ok(self.IsValidSid(pointer))
        text = C.c_wchar_p()
        self.ok(self.ConvertSidToStringSidW(pointer, C.byref(text)))
        try:
            return text.value
        finally:
            self.LocalFree(C.cast(text, PVOID))

    def _token_user(self):
        token = HANDLE()
        self.ok(self.OpenProcessToken(self.GetCurrentProcess(), 8, C.byref(token)))
        try:
            size = DWORD()
            result = self.GetTokenInformation(token, 1, None, 0, C.byref(size))
            if result or C.get_last_error() != 122:
                raise OSError("cannot size Windows TokenUser")
            buffer = C.create_string_buffer(size.value)
            self.ok(self.GetTokenInformation(token, 1, buffer, size, C.byref(size)))
            return self.sid_text(C.cast(buffer, C.POINTER(PVOID))[0])
        finally:
            self.close(token)

    @contextmanager
    def private_security(self, *, directory=False):
        descriptor = PVOID()
        inheritance = "OICI" if directory else ""
        # Protected at creation, with no inherited ordinary-user grants.
        self.ok(self.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"O:{self.sid}D:P(A;{inheritance};FA;;;{self.sid})(A;{inheritance};FA;;;SY)",
            1, C.byref(descriptor), None))
        try:
            yield SECURITY_ATTRIBUTES(C.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
        finally:
            self.LocalFree(descriptor)

    def validate_acl(self, handle, *, private, anchored_root=False):
        owner, dacl, descriptor = PVOID(), PVOID(), PVOID()
        error = self.GetSecurityInfo(handle, 1, 5, C.byref(owner), None,
                                     C.byref(dacl), None, C.byref(descriptor))
        if error:
            raise C.WinError(error)
        try:
            control, revision = WORD(), DWORD()
            self.ok(self.GetSecurityDescriptorControl(descriptor, C.byref(control), C.byref(revision)))
            trusted_owners = {self.sid} if private else {self.sid, *_OS_AUTHORITIES}
            owner_sid = self.sid_text(owner)
            if owner_sid not in trusted_owners or not control.value & 4 or not dacl:
                raise PermissionError("Windows private files require trusted ownership and a non-null DACL")
            # Existing safe inherited ACLs are accepted, never chmod-repaired.
            acl = ACL_INFO()
            self.ok(self.GetAclInformation(dacl, C.byref(acl), C.sizeof(acl), 2))
            entries = []
            for index in range(acl.count):
                pointer = PVOID()
                self.ok(self.GetAce(dacl, index, C.byref(pointer)))
                ace = C.cast(pointer, C.POINTER(ACE)).contents
                if ace.size < C.sizeof(ACE) + 8:
                    raise PermissionError("truncated Windows private-file ACE")
                sid = PVOID(pointer.value + C.sizeof(ACE))
                # Bound the SID before asking Windows to parse it.
                subauthorities = C.c_ubyte.from_address(sid.value + 1).value
                if 8 + 4 * subauthorities != ace.size - C.sizeof(ACE):
                    raise PermissionError("unsupported Windows private-file ACE layout")
                principal = self.sid_text(sid)
                _check_ace(ace.kind, ace.flags, ace.mask,
                           "owner" if principal == self.sid else principal,
                           private=private, anchored_root=anchored_root)
                entries.append((ace.kind, ace.flags, ace.mask, principal))
            # An in-memory preview may need to refuse even a safe ACL change.
            # Do not serialize a native pointer or treat mode bits as an ACL.
            return (owner_sid, control.value, tuple(entries))
        finally:
            self.LocalFree(descriptor)

    def info(self, handle, path, *, directory):
        info = FILE_INFO()
        self.ok(self.GetFileInformationByHandle(handle, C.byref(info)))
        if (info.attributes & 0x400 or bool(info.attributes & 0x10) != directory
                or not directory and info.links > 1):
            raise PermissionError("private-file path is a reparse point, hardlink, or wrong type")
        if not directory and not info.links:
            # A file has exactly one link or it is refused. No link is its own
            # answer: a replacement (move) or a removal took the name away
            # after this handle was opened.
            raise PrivateFileUnlinked("Windows private-file object was replaced or removed while open")
        buffer = C.create_unicode_buffer(32768)
        length = self.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            self._still_linked(handle, directory)
            raise OSError("cannot validate final Windows private-file path")
        actual = buffer.value.removeprefix("\\\\?\\")
        # Exact component spelling rejects short aliases, case-sensitive
        # collisions, redirected namespaces and spelling ambiguity. Drive case
        # itself has no distinct Windows namespace identity.
        if actual[2:] != str(path)[2:] or actual[:2].lower() != str(path)[:2].lower():
            self._still_linked(handle, directory)
            raise PermissionError("Windows private-file path has an alternate namespace/case alias")
        return info

    def _still_linked(self, handle, directory):
        """Name the cause when the name went away between the two queries."""
        info = FILE_INFO()
        self.ok(self.GetFileInformationByHandle(handle, C.byref(info)))
        if not directory and not info.links:
            raise PrivateFileUnlinked("Windows private-file object was replaced or removed while open")

    def open(self, path, *, directory=False, create=False, cleanup=False, exclusive=False,
             metadata=False, lock_pin=False, flush=False):
        _local(str(path))
        # A folder's pin: read attributes/control only. Its share mode leaves
        # out WRITE and DELETE, and that keeps no other program from renaming
        # or removing the folder (measured; see the text at the top).
        # Readers: allow DELETE for atomic replacement, never WRITE/partial reads.
        access = 0x20080 | (0 if directory else 0x80000000)
        share = 1 if directory or exclusive else 5
        if metadata:
            if directory or create or cleanup or exclusive or lock_pin:
                raise ValueError("Metadata observation has no file mutation or exclusion authority")
            # SQLite remains open for writes. Observe only its object identity
            # and ACL; never read bytes through this sharing boundary.
            access, share = 0x20080, 7
        if lock_pin:
            if directory or create or cleanup or exclusive:
                raise ValueError("A private lock pin opens only its existing regular file")
            access, share = 0x20080, 3  # Attributes/security; never share DELETE.
        if flush:
            if create or cleanup or exclusive or metadata or lock_pin:
                raise ValueError("A flush opens only an unchanged existing object")
            # FlushFileBuffers requires GENERIC_WRITE. No backup/restore
            # privilege, volume handle, data write or alternate API fallback.
            access, share = 0x20080 | 0x40000000, 3
        if create:
            access = 0x20080 | 0x40000000 | 0x10000  # write + DELETE for exact-handle cleanup
        elif cleanup:
            access |= 0x10000
        with self.private_security(directory=directory) as security:
            handle = self.CreateFileW(str(path), access, share, C.byref(security),
                                      1 if create else 3, 0x2200000, None)
            error = C.get_last_error() if handle == _INVALID else 0
        if handle == _INVALID:
            raise C.WinError(error)
        try:
            self.info(handle, path, directory=directory)
            return handle
        except BaseException:
            self.close(handle)
            raise

    def read(self, handle, *, limit):
        result = bytearray()
        while len(result) <= limit:
            buffer, count = C.create_string_buffer(min(65536, limit + 1 - len(result))), DWORD()
            self.ok(self.ReadFile(handle, buffer, len(buffer), C.byref(count), None))
            if not count.value:
                return bytes(result)
            if count.value > len(buffer):
                raise OSError("invalid Windows read count")
            result.extend(buffer.raw[:count.value])
        raise ValueError("Windows private file exceeds read limit")

    def write(self, handle, content):
        offset = 0
        while offset < len(content):
            chunk, count = content[offset:offset + 65536], DWORD()
            self.ok(self.WriteFile(handle, C.create_string_buffer(chunk), len(chunk), C.byref(count), None))
            if not 0 < count.value <= len(chunk):
                raise OSError("zero or invalid Windows private-file write")
            offset += count.value

    def flush(self, handle):
        self.ok(self.FlushFileBuffers(handle))

    def move(self, handle, destination, *, replace):
        """Rename the retained DELETE source handle inside its pinned directory.

        Requires Windows 10 1607+ or Windows 11 local NTFS FileRenameInfoEx.
        REPLACE_IF_EXISTS | POSIX_SEMANTICS keeps existing target readers valid;
        new opens see the complete replacement. Initialization uses flags=0:
        an existing credential wins, never a replacement. No copy/delete,
        legacy rename, sharing relaxation or retry fallback is attempted.

        https://learn.microsoft.com/windows/win32/api/winbase/ns-winbase-file_rename_info
        https://learn.microsoft.com/windows-hardware/drivers/ddi/ntifs/ns-ntifs-_file_rename_information
        """
        _local(str(destination))
        encoded = str(destination).encode("utf-16-le")
        buffer = C.create_string_buffer(C.sizeof(FILE_RENAME_INFO) + len(encoded))
        info = FILE_RENAME_INFO.from_buffer(buffer)
        info.Flags = 3 if replace else 0  # REPLACE_IF_EXISTS | POSIX_SEMANTICS only on replacement
        info.FileNameLength = len(encoded)  # Bytes, excluding a NUL terminator.
        C.memmove(C.addressof(buffer) + FILE_RENAME_INFO.FileName.offset, encoded, len(encoded))
        # RootDirectory stays NULL: this absolute target's parent is pinned and
        # the source identity/volume were checked immediately before this call.
        # Rename is same-volume only; the kernel cannot silently copy it.
        try:
            self.ok(self.SetFileInformationByHandle(handle, 22, buffer, len(buffer)))
        except OSError as exc:
            if getattr(exc, "winerror", None) in {1, 50, 87, 120}:
                raise NotImplementedError(
                    "Private publication requires Windows 10 1607+ or Windows 11 local NTFS "
                    "FileRenameInfoEx semantics; no fallback is attempted"
                ) from exc
            raise

    def discard(self, handle, path, identity):
        if _identity(self.info(handle, path, directory=False)) != identity:
            raise PermissionError("temporary private-file identity changed; cleanup refused")
        # FileDispositionInfo deletes this exact still-open object, not whatever
        # happens to occupy a pathname after a failed publication.
        delete = BYTE(1)
        self.ok(self.SetFileInformationByHandle(handle, 4, C.byref(delete), C.sizeof(delete)))


def current_process_sid() -> str:
    """Read the process TokenUser through the existing Win64 API.

    Initialization binds native functions and queries/closes the process token;
    it does not open paths, create private storage or alter security descriptors.
    Account-policy validation belongs to the caller.
    """
    return _API().sid


class PinnedDirectory:
    """Only live inside directory(); no independent access after pins close."""

    def __init__(self, path, *, owned_root, create, allow_missing=False):
        self.path, self._api, self._pins = address(path), _API(), []
        self._missing = None
        self._anchored_root = False
        root = address(owned_root)
        if not self.path.is_relative_to(root):
            raise ValueError("Windows private directory is outside owned_root")
        chain = list(reversed([self.path, *self.path.parents]))
        try:
            if self._api.GetDriveTypeW(str(chain[0])) != 3:
                raise PermissionError("Windows private files require a local fixed NTFS volume")
            volume = None
            for part in chain:
                private = part.is_relative_to(root)
                try:
                    handle = self._api.open(part, directory=True)
                except FileNotFoundError:
                    if self._anchored_root:
                        # The root exception never creates its own evidence.
                        # Recheck the existing first child before any creation.
                        self._acl(self._pins[0])
                    if allow_missing and not create and private:
                        self._missing = part
                        break
                    if not create or not private:
                        raise
                    # Every earlier parent was pinned AND ACL-validated before
                    # creating/opening this child, including WRITE_ATTRIBUTES.
                    with self._api.private_security(directory=True) as security:
                        if not self._api.CreateDirectoryW(str(part), C.byref(security)):
                            error = C.get_last_error()
                            if error != 183:  # another private creator won
                                raise C.WinError(error)
                    handle = self._api.open(part, directory=True)
                try:
                    info = self._api.info(handle, part, directory=True)
                except BaseException:
                    self._api.close(handle)
                    raise
                self._pins.append((part, handle, _identity(info), private))
                if volume is None:
                    filesystem = C.create_unicode_buffer(32)
                    self._api.ok(self._api.GetVolumeInformationByHandleW(
                        handle, None, 0, None, None, None, filesystem, len(filesystem)))
                    if filesystem.value != "NTFS":
                        raise PermissionError("Windows private files require NTFS")
                    volume = info.volume
                if info.volume != volume:
                    raise PermissionError("Windows private path crosses volumes")
                try:
                    self._api.validate_acl(handle, private=private)
                except PermissionError:
                    if len(self._pins) != 1 or private:
                        raise
                    # Read-only provisional admission. No directory can be
                    # created, and no pin returned, until _pins[1] proves the
                    # root nonempty and protected from foreign removal.
                    self._api.validate_acl(handle, private=False, anchored_root=True)
                    self._anchored_root = True
            if self._anchored_root:
                self._acl(self._pins[0])
        except BaseException:
            self._close()
            raise

    def _acl(self, pin):
        path, handle, identity, private = pin
        anchored = getattr(self, "_anchored_root", False) and pin is self._pins[0]
        if anchored:
            if len(self._pins) < 2:
                raise PermissionError("Windows traversal root requires an existing protected child")
            child, child_handle, child_identity, child_private = self._pins[1]
            if (child.parent != path or child_identity[0] != identity[0]
                    or _identity(self._api.info(child_handle, child, directory=True)) != child_identity):
                raise PermissionError("Windows traversal root child identity changed")
            self._api.validate_acl(child_handle, private=child_private)
            return self._api.validate_acl(handle, private=private, anchored_root=True)
        return self._api.validate_acl(handle, private=private)

    def _check(self):
        if not self._pins:
            raise RuntimeError("Windows private directory pins are closed")
        for pin in self._pins:
            path, handle, identity, private = pin
            if _identity(self._api.info(handle, path, directory=True)) != identity:
                raise PermissionError("Windows private directory identity changed")
            self._acl(pin)
        if getattr(self, "_missing", None) is not None:
            try:
                handle = self._api.open(self._missing, directory=True)
            except FileNotFoundError:
                return
            else:
                self._api.close(handle)
                raise PermissionError("An absent Windows private directory appeared")

    def identity(self):
        """Opaque stable parent identities and ACLs, including exact absence."""
        self._check()
        result = []
        for pin in self._pins:
            path, handle, identity, private = pin
            info = self._api.info(handle, path, directory=True)
            if _identity(info) != identity:
                raise PermissionError("Windows private directory identity changed")
            result.append((str(path), identity, self._acl(pin)))
        missing = getattr(self, "_missing", None)
        if missing is not None:
            result.append((str(missing), None, None))
        self._check()
        return result

    def file_identity(self, name):
        """Metadata only: identify an existing private file while SQLite writes."""
        _component(name)
        self._check()
        handle = self._api.open(self.path / name, metadata=True)
        try:
            info = self._api.info(handle, self.path / name, directory=False)
            if info.volume != self._pins[-1][2][0]:
                raise PermissionError("Windows private file crosses volumes")
            result = (_identity(info), self._api.validate_acl(handle, private=True))
            self._check()
            return result
        finally:
            self._api.close(handle)

    def flush(self, name=None):
        """Request the native flush on this exact existing directory or file.

        This is an observed local-NTFS flush, not a claim of POSIX fsync
        equivalence or a universal hardware/power-loss guarantee. Refusal is
        never ignored; an earlier publication/removal may already be visible.
        """
        if name is not None:
            _component(name)
        self._check()
        path = self.path if name is None else self.path / name
        expected = self._pins[-1][2] if name is None else self.file_identity(name)[0]
        handle = self._api.open(path, directory=name is None, flush=True)
        try:
            if _identity(self._api.info(handle, path, directory=name is None)) != expected:
                raise PermissionError("Windows flush object changed")
            self._api.validate_acl(handle, private=True)
            self._check()
            self._api.flush(handle)
            if _identity(self._api.info(handle, path, directory=name is None)) != expected:
                raise PermissionError("Windows flush object changed")
            self._api.validate_acl(handle, private=True)
            self._check()
        finally:
            self._api.close(handle)

    def create_directory(self, name):
        """Create one new private child, refusing even an existing private one."""
        _component(name)
        self._check()
        path = self.path / name
        with self._api.private_security(directory=True) as security:
            self._api.ok(self._api.CreateDirectoryW(str(path), C.byref(security)))
        # Reopen/validate; an uncertain creation is not deleted by pathname.
        with directory(path, owned_root=self.path) as child:
            child.flush()
        self.flush()
        self._check()

    def _snapshot_identity(self, handle, name):
        info = self._api.info(handle, self.path / name, directory=False)
        return (_identity(info), info.attributes, info.size_high, info.size_low,
                info.creation.high, info.creation.low, info.write.high, info.write.low,
                self._api.validate_acl(handle, private=True))

    def snapshot_private(self, name, *, limit):
        """Exact bounded preimage; a replacement with equal bytes still differs."""
        _component(name)
        if type(limit) is not int or not 0 <= limit <= _MAX_CONTENT:
            raise ValueError("private-file read limit must be between zero and 1 MiB")
        parents = self.identity()
        if getattr(self, "_missing", None) is not None:
            return {"parents": parents, "identity": None, "content": None}
        try:
            handle = self._existing(name)
        except FileNotFoundError:
            if self.identity() != parents:
                raise PermissionError("Windows private directory changed during observation")
            try:
                appeared = self._existing(name)
            except FileNotFoundError:
                return {"parents": parents, "identity": None, "content": None}
            else:
                self._api.close(appeared)
                raise PermissionError("An absent Windows private file appeared")
        try:
            identity = self._snapshot_identity(handle, name)
            content = self._api.read(handle, limit=limit)
            if (len(content) != (identity[2] << 32 | identity[3])
                    or self._snapshot_identity(handle, name) != identity):
                raise PermissionError("Windows private file changed during observation")
            current = self._existing(name)
            try:
                if self._snapshot_identity(current, name) != identity or self.identity() != parents:
                    raise PermissionError("Windows private file or directory was replaced")
            finally:
                self._api.close(current)
            return {"parents": parents, "identity": identity, "content": content}
        finally:
            self._api.close(handle)

    @contextmanager
    def lock_file(self, name):
        """Pin a private named lock around its owner's existing FileLock.

        This is not the lock: the owner must acquire its ordinary kernel lease
        inside this context, with its existing timeout and error policy. The
        metadata handle allows the lock owner's reads/writes but denies file
        replacement/deletion until that lease releases. Existing lock metadata
        is neither read nor rewritten, and no clock grants ownership.
        """
        _component(name)
        try:
            expected = self.file_identity(name)
        except FileNotFoundError:
            try:
                self.publish_private(name, b"", replace=False)
            except FileExistsError:
                pass
            expected = self.file_identity(name)
        self._check()
        handle = self._api.open(self.path / name, lock_pin=True)
        try:
            info = self._api.info(handle, self.path / name, directory=False)
            if (_identity(info), self._api.validate_acl(handle, private=True)) != expected:
                raise PermissionError("Windows private lock identity or ACL changed")
            self._check()
            yield
            self._check()
            self._api.info(handle, self.path / name, directory=False)
            self._api.validate_acl(handle, private=True)
        finally:
            self._api.close(handle)

    def _close(self):
        failure = None
        while self._pins:
            try:
                self._api.close(self._pins.pop()[1])
            except OSError as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def _existing(self, name):
        return self._existing_info(name)[0]

    def _existing_info(self, name):
        """Open and validate the file that has this name now: (handle, its facts).

        Another process can replace the file (publish_private, replace=True)
        after this reader opened it. The open object then has no name: it is
        not the named file any more, and what Windows reports for it is not a
        refusal of the named file. Such an object is never trusted. Close it,
        check the pins again, open the name again and validate everything
        again, a bounded number of times within a bounded time.

        The returned handle was valid at its last check. It can lose its name
        later; it then still holds the complete file that was validated.

        This call blocks its thread for the waits and for one pin check per
        further attempt. It asks for waits of at most 0.162 seconds in total;
        the system can make a wait longer. Only a file that is replaced again
        during each attempt reaches those limits.
        """
        deadline = time.monotonic() + _REPLACED_SECONDS
        for attempt in range(_REPLACED_ATTEMPTS):
            if attempt:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.001 * 2 ** attempt, 0.05, remaining))
                self._check()
                # The wait and the pin check take time too, so the limit is
                # tested again here, as the last step before a further
                # attempt. It decides only whether an attempt begins: it does
                # not limit the time of the Windows calls of an attempt.
                if time.monotonic() >= deadline:
                    break
            try:
                return self._validated(name)
            except PrivateFileUnlinked as error:
                unlinked = error
        raise PrivateFileUnsettled(
            "Windows private file did not settle: another process replaced it "
            "during each bounded attempt to open and validate it") from unlinked

    def _validated(self, name):
        handle = self._api.open(self.path / name)
        try:
            self._api.validate_acl(handle, private=True)
            info = self._api.info(handle, self.path / name, directory=False)
            if info.volume != self._pins[-1][2][0]:
                raise PermissionError("Windows private file crosses volumes")
            return handle, info
        except BaseException:
            self._api.close(handle)
            raise

    def read_private(self, name: str, *, limit: int) -> bytes:
        _component(name)
        if type(limit) is not int or not 0 <= limit <= _MAX_CONTENT:
            raise ValueError("private-file read limit must be between zero and 1 MiB")
        self._check()
        handle = self._existing(name)
        try:
            return self._api.read(handle, limit=limit)
        finally:
            self._api.close(handle)

    @contextmanager
    def open_payload(self, name: str):
        """Stream a private program file without weakening metadata read limits."""
        import msvcrt
        from .windows_read_files import open_file
        _component(name)
        self._check()
        with open_file(self.path / name) as stream:
            handle = msvcrt.get_osfhandle(stream.fileno())
            self._api.validate_acl(handle, private=True)
            self._check()
            yield stream
            self._api.validate_acl(handle, private=True)
            self._check()

    @contextmanager
    def pin_private(self, name: str, *, limit: int, with_identity: bool = False):
        """Pin an owned private file read-only, denying writes/replacement while held.

        Enforces the byte limit by reading up to ``limit`` bytes before yielding
        them, without requesting DELETE access so concurrent read-only openers
        (such as Windows ShellLink COM) can inspect the pinned file. When
        ``with_identity=True``, yields ``(raw, snapshot_identity)`` so a caller
        can bind a subsequent ``removal_private(..., expected_identity=...)`` to
        the exact file object, timestamps, size, attributes and ACL observed
        under the read-only pin.
        """
        _component(name)
        if type(limit) is not int or not 0 <= limit <= _MAX_CONTENT:
            raise ValueError("private-file read limit must be between zero and 1 MiB")
        if type(with_identity) is not bool:
            raise ValueError("with_identity must be a boolean")
        self._check()
        path = self.path / name
        handle = self._api.open(path, exclusive=True)
        try:
            self._api.validate_acl(handle, private=True)
            info = self._api.info(handle, path, directory=False)
            if info.volume != self._pins[-1][2][0]:
                raise PermissionError("Windows private file crosses volumes")
            if with_identity:
                snapshot_identity = self._snapshot_identity(handle, name)
                raw = self._api.read(handle, limit=limit)
                if (len(raw) != (snapshot_identity[2] << 32 | snapshot_identity[3])
                        or self._snapshot_identity(handle, name) != snapshot_identity):
                    raise PermissionError("Windows private file changed during observation")
                self._check()
                yield raw, snapshot_identity
            else:
                yield self._api.read(handle, limit=limit)
        finally:
            self._api.close(handle)

    @contextmanager
    def removal_private(self, name: str, expected_sha256: str, *, expected_identity=None):
        """Pin verified bytes, denying writes/replacement until exact deletion.

        Callers can acquire a whole set before any effect. Sharing conflicts
        refuse preparation; genuine later I/O errors are not atomic rollback.
        """
        import hashlib
        import re
        _component(name)
        if not isinstance(expected_sha256, str) or not re.fullmatch("[a-f0-9]{64}", expected_sha256):
            raise ValueError("Private removal requires an exact SHA-256.")
        self._check()
        path = self.path / name
        handle = self._api.open(path, cleanup=True, exclusive=True)
        try:
            self._api.validate_acl(handle, private=True)
            identity = _identity(self._api.info(handle, path, directory=False))
            if identity[0] != self._pins[-1][2][0]:
                raise PermissionError("Windows private file crosses volumes")
            if hashlib.sha256(self._api.read(handle, limit=_MAX_CONTENT)).hexdigest() != expected_sha256:
                raise ValueError("Owned private file changed; removal refused.")
            if expected_identity is not None and self._snapshot_identity(handle, name) != expected_identity:
                raise PermissionError("Owned private file identity or ACL changed; removal refused")
            def remove():
                self._check()
                if expected_identity is not None and self._snapshot_identity(handle, name) != expected_identity:
                    raise PermissionError("Owned private file identity or ACL changed before removal")
                self._api.discard(handle, path, identity)
            yield remove
        finally:
            self._api.close(handle)

    def remove_private(self, name: str, expected_sha256: str) -> None:
        """Remove only the still-open private object whose exact bytes we own."""
        with self.removal_private(name, expected_sha256) as remove:
            remove()

    def publish_private(self, name: str, content: bytes, *, replace: bool = False) -> None:
        """Publish a complete file, never delete-first or overwrite by default.

        A reported error is not a promise of an unchanged destination: errors
        after a successful rename explicitly report publication.
        """
        _component(name)
        if not isinstance(content, bytes) or len(content) > _MAX_CONTENT:
            raise ValueError("private-file publication requires at most 1 MiB of bytes")
        if type(replace) is not bool:
            raise ValueError("replace must be a boolean")
        self._publish(name, lambda handle: self._api.write(handle, content), replace=replace)

    def publish_payload(self, name: str, source, *, size: int, sha256: str) -> None:
        """Publish one inventoried program file through the same private transaction.

        The caller supplies a validated binary stream and its exact inventory.
        Metadata APIs keep their 1 MiB limit; program bytes are read in chunks,
        and neither an incomplete file nor a digest mismatch can be published.
        """
        import hashlib
        _component(name)
        if (type(size) is not int or not 0 <= size <= 1024 ** 3
                or not isinstance(sha256, str) or not re.fullmatch("[a-f0-9]{64}", sha256)):
            raise ValueError("Program publication requires a bounded size and exact SHA-256.")

        def write(handle):
            total, digest = 0, hashlib.sha256()
            while True:
                requested = min(65536, size - total + 1)
                chunk = source.read(requested)
                if not isinstance(chunk, bytes) or len(chunk) > requested:
                    raise ValueError("Program source returned invalid binary data.")
                if not chunk:
                    break
                total += len(chunk)
                if total > size:
                    raise ValueError("Program source exceeds its selected size.")
                digest.update(chunk)
                self._api.write(handle, chunk)
            if total != size or digest.hexdigest() != sha256:
                raise ValueError("Program source differs from its selected inventory.")

        self._publish(name, write, replace=False)

    def _publish(self, name, write, *, replace):
        """One ACL, identity, flush, publication and cleanup owner for both callers."""
        with self._publication(name, replace=replace) as handle:
            write(handle)

    @contextmanager
    def publish_stream(self, name, *, replace=False):
        """Stream a private archive/ledger through the same publication owner.

        Metadata APIs retain their bounds. The caller owns stream format and
        content limits; no unbounded buffering or second temporary is added.
        Leaving the context exceptionally never publishes an incomplete stream.
        """
        _component(name)
        if type(replace) is not bool:
            raise ValueError("replace must be a boolean")
        with self._publication(name, replace=replace) as handle:
            api = self._api
            class Stream(io.RawIOBase):
                position = 0
                def writable(self):
                    return True
                def tell(self):
                    return self.position
                def write(self, content):
                    if self.closed:
                        raise ValueError("Private output stream is closed")
                    content = bytes(content)
                    api.write(handle, content)
                    self.position += len(content)
                    return len(content)
            with Stream() as stream:
                yield stream

    @contextmanager
    def _publication(self, name, *, replace):
        self._check()
        existing = None
        published = False
        try:
            try:
                existing = self._existing(name)
            except FileNotFoundError:
                pass
            if existing is not None and not replace:
                raise FileExistsError(str(self.path / name))
            temporary = self.path / f".private-{uuid.uuid4().hex}.tmp"
            handle = self._api.open(temporary, create=True)
            renamed = False
            identity = None
            try:
                identity = _identity(self._api.info(handle, temporary, directory=False))
                if identity[0] != self._pins[-1][2][0]:
                    raise PermissionError("Windows temporary file crosses volumes")
                self._api.validate_acl(handle, private=True)
                yield handle
                self._api.flush(handle)  # mandatory; failure must not publish
                # Close WRITE access before publication. Otherwise a racing
                # read/no-replace creator (which denies WRITE sharing) could
                # receive a sharing error during the completed rename window.
                self._api.close(handle)
                handle = None
                handle = self._api.open(temporary, cleanup=True)
                self._api.validate_acl(handle, private=True)
                self._check()
                if _identity(self._api.info(handle, temporary, directory=False)) != identity:
                    raise PermissionError("Windows temporary file identity changed")
                self._api.move(handle, self.path / name, replace=replace)
                renamed = published = True
                try:
                    self._api.info(handle, self.path / name, directory=False)
                except PrivateFileUnlinked:
                    # The rename succeeded, and this object lost its name
                    # afterwards (a later publication or a removal). Nothing
                    # is known here about a file that has the name now, and
                    # nothing of it is accepted. This object can only be
                    # closed; its ACL is still checked below.
                    pass
                self._api.validate_acl(handle, private=True)
            except BaseException as exc:
                if renamed:
                    raise OSError("private file was published; post-publication verification failed") from exc
                if identity is not None and handle is not None:
                    try:
                        self._api.discard(handle, temporary, identity)
                    except OSError as cleanup:
                        # A collision is recoverable only after successful exact
                        # cleanup. Do not let FileExistsError handlers swallow a
                        # retained temporary as normal winner convergence.
                        raise OSError(
                            f"Private publication and cleanup failed; temporary may remain: {temporary}"
                        ) from BaseExceptionGroup(
                            "private publication and exact temporary cleanup failed", [exc, cleanup])
                raise
            finally:
                try:
                    if handle is not None:
                        self._api.close(handle)
                except OSError as exc:
                    if renamed:
                        raise OSError("private file was published; closing its handle failed") from exc
                    raise
        finally:
            if existing is not None:
                try:
                    self._api.close(existing)
                except OSError as exc:
                    if published:
                        raise OSError("private file was published; closing its prior handle failed") from exc
                    raise


@contextmanager
def directory(path: str | os.PathLike, *, owned_root: str | os.PathLike, create: bool = False,
              allow_missing: bool = False):
    """Pin every ancestor, validate before each child, optionally create privately.

    Missing paths raise FileNotFoundError unless allow_missing retains their
    absence for observation. Unsafe existing objects are never repaired. Only
    directories at/below the explicit owned_root may be created.
    """
    pinned = PinnedDirectory(path, owned_root=owned_root, create=create, allow_missing=allow_missing)
    try:
        yield pinned
    finally:
        pinned._close()


def create_private_directory(path: str | os.PathLike) -> None:
    """Atomically create one new private directory owned by the current TokenUser.

    Never reuses an existing directory (raises FileExistsError on ERROR_ALREADY_EXISTS).
    Accepts extended-length ``\\\\?\\`` paths for staged payloads whose subtrees may exceed MAX_PATH.
    """
    target = os.fspath(path)
    if sys.platform != "win32":
        Path(target).mkdir(mode=0o700)
        return
    api = _API()
    with api.private_security(directory=True) as security:
        if not api.CreateDirectoryW(target, C.byref(security)):
            error = C.get_last_error()
            if error == 183:
                raise FileExistsError(errno.EEXIST, "Directory already exists", target)
            raise C.WinError(error)


@contextmanager
def private_snapshot(path, *, owned_root, limit=_MAX_CONTENT):
    """Read-only preview with existing parent pins kept through the caller's effect.

    The first absent directory is witnessed without creating it. A complete
    snapshot includes every pinned ancestor and its validated ACL, not just
    the selected file's content. Callers must compare the complete snapshot.
    """
    path, root = address(path), address(owned_root)
    if path == root or not path.is_relative_to(root):
        raise ValueError("Windows private snapshot must name a file within its owned root")
    pinned = PinnedDirectory(path.parent, owned_root=root, create=False, allow_missing=True)
    try:
        yield pinned.snapshot_private(path.name, limit=limit), pinned
        pinned._check()
    finally:
        pinned._close()
