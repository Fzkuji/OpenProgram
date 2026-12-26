"""Windows command sandbox: a lowered integrity level and temporary labels.

Windows gives every process an integrity level and refuses it writing to a file
of a higher one, whatever the file's access list allows. A command runs at
:data:`LEVEL`, between Low and the Medium of ordinary processes and files, so
it can write, create, rename and delete only where a file carries a label of
that level: in the policy's writable roots and in a temporary folder of the
sandbox. It needs no administrator, no extra account and no download.

The unelevated mode of Codex CLI uses a write-restricted token and access
entries for a made-up SID instead. Under such a token a program cannot open the
pipes it made itself when it leaves their access list to the system, and Node,
for one, then starts no child process whose output it reads. With an integrity
level this works. Any restricting SID in a token, even the user's own, also
makes Windows refuse it TLS credentials, so that ``curl`` and .NET reach no
HTTPS address; this token has none. The label is not Low, which would open the folder to every
sandboxed browser or viewer of the user.

A file that does not exist cannot be labelled, so a command can make new ones
where Git looks for hooks and configuration. ``repository_watch`` moves them away
right after the command ended.

What it does not limit: reading, the network, and programs that run outside it
and act on request (a local daemon, a server). A volume without access control
(FAT, exFAT) and a network share are not protected either.

The labels on the user's files are temporary. :func:`hold_roots` adds them
before a command and :func:`release_idle` removes them when the folder has not
been used for a while, when the process that started the commands ends, and,
after a crash, the next time OpenProgram starts. A record in the state folder,
written before the first label, names the folder by its path and by the file ID
the volume knows it under, so that a folder renamed since is found again; while
its drive is not attached the record stays. Files are changed one by one
without the system's inheritance propagation, which would recompute the access
list of every file; the label's level is used by nothing else, so exactly the
labels that were added are removed.

The module is imported on every platform; its functions run on Windows only.
"""
from __future__ import annotations

import atexit
import contextlib
import ctypes
import functools
import hashlib
import json
import logging
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from ctypes import c_int32, c_uint32, c_void_p, c_wchar_p
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

#: The integrity level of a sandboxed command and of the labels, as a SID. Medium is 8192, Low 4096.
LEVEL = "S-1-16-7936"

#: The group "This Organization", which the token of every signed-in user has
#: enabled. It is disabled in the token of a sandboxed command, which is how the
#: entries of :func:`_guard` tell the two apart. Hardly any access list names it.
MARK = "S-1-5-15"

#: A SID that names no account. It stands in the condition of each entry that
#: :func:`_guard` adds, so that exactly those entries are found and removed.
GUARD = "S-1-5-21-2936447211-1874420957-3360815204-7936"

#: A folder keeps its labels after a command for this many times what adding
#: them took, within these limits: commands that follow each other share them,
#: and in a small folder they are gone at once.
_KEEP_FACTOR = 20
_KEEP_SECONDS = (5.0, 600.0)
_SWEEP_SECONDS = 5

#: The exit code of a command that did not start because its sandbox could not.
EXIT_NOT_STARTED = 125
FAILURE_PREFIX = "OpenProgram sandbox: the command was not run: "
#: What the process that runs the command reads (``limit_writes`` writes it).
PAYLOAD_ENV = "OPENPROGRAM_SANDBOX_RUN"

_ERROR_INSUFFICIENT_BUFFER = 122
_READ_CONTROL = 0x00020000
_WRITE_DAC = 0x00040000
_WRITE_OWNER = 0x00080000
_READ_ATTRIBUTES = 0x80
_ACCESS_DENIED = 5
#: What OpenFileById answers for an ID no file of the volume has: file not found, path not found,
#: invalid parameter.
_NO_SUCH_ID = (2, 3, 87)
_DACL_INFORMATION = 0x4
_LABEL_INFORMATION = 0x10
_SE_DACL_AUTO_INHERITED = 0x0400
_SE_DACL_AUTO_INHERIT_REQ = 0x0100
_SE_DACL_PROTECTED = 0x1000
#: DELETE | FILE_DELETE_CHILD | WRITE_DAC | WRITE_OWNER: what a folder above a
#: protected file must refuse. With one of the first two a command could move the
#: file away and put another in its place, with the others it could permit that.
_GUARDED = 0x000D0040
_GENERIC_ALL = 0x10000000
_INHERIT_ONLY = 0x08
_ALLOWED, _DENIED, _ALLOWED_IF, _DENIED_IF = 0x0, 0x1, 0x9, 0xA
_ERROR_NOT_SUPPORTED = 50
_ERROR_NO_SECURITY_ON_OBJECT = 1350
#: Windows runs a program at the level of its file when that is lower. A
#: program already in the project is not labelled, so that it runs as before
#: when the user starts it.
_PROGRAMS = (".exe", ".com", ".scr")

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class SandboxSetupError(RuntimeError):
    """The sandbox could not be prepared; the message says why."""


# --- Win32 -----------------------------------------------------------------

class _ByHandleInformation(ctypes.Structure):
    _fields_ = [("attributes", c_uint32), ("times", c_uint32 * 6), ("volume", c_uint32),
                ("size", c_uint32 * 2), ("links", c_uint32), ("index", c_uint32 * 2)]


class _FileId(ctypes.Structure):
    """FILE_ID_DESCRIPTOR with the 128-bit ID that both NTFS and ReFS know."""
    _fields_ = [("size", c_uint32), ("kind", c_int32), ("id", ctypes.c_ubyte * 16)]


class _AclSize(ctypes.Structure):
    _fields_ = [("count", c_uint32), ("used", c_uint32), ("free", c_uint32)]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", c_void_p), ("attributes", c_uint32)]


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", c_uint32), ("reserved", c_wchar_p), ("desktop", c_wchar_p), ("title", c_wchar_p),
                ("place", c_uint32 * 7), ("flags", c_uint32), ("show", ctypes.c_uint16),
                ("reserved2_size", ctypes.c_uint16), ("reserved2", c_void_p),
                ("stdin", c_void_p), ("stdout", c_void_p), ("stderr", c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("process", c_void_p), ("thread", c_void_p), ("pid", c_uint32), ("tid", c_uint32)]


_POINTER_OUT = ctypes.POINTER(c_void_p)
_DWORD_OUT = ctypes.POINTER(c_uint32)
_INVALID_HANDLE = c_void_p(-1).value

_PROTOTYPES: dict[str, dict[str, tuple[Any, list[Any]]]] = {
    "kernel32": {
        "CreateFileW": (c_void_p, [c_wchar_p, c_uint32, c_uint32, c_void_p, c_uint32, c_uint32, c_void_p]),
        "GetFileInformationByHandle": (c_int32, [c_void_p, c_void_p]),
        "GetFileInformationByHandleEx": (c_int32, [c_void_p, c_int32, c_void_p, c_uint32]),
        "GetFinalPathNameByHandleW": (c_uint32, [c_void_p, c_wchar_p, c_uint32, c_uint32]),
        "OpenFileById": (c_void_p, [c_void_p, c_void_p, c_uint32, c_uint32, c_void_p, c_uint32]),
        "GetVolumeInformationW": (c_int32, [c_wchar_p, c_wchar_p, c_uint32, _DWORD_OUT, _DWORD_OUT, _DWORD_OUT,
                                            c_wchar_p, c_uint32]),
        "GetVolumePathNameW": (c_int32, [c_wchar_p, c_wchar_p, c_uint32]),
        "CloseHandle": (c_int32, [c_void_p]),
        "GetCurrentProcess": (c_void_p, []),
        "GetConsoleProcessList": (c_uint32, [_DWORD_OUT, c_uint32]),
        "GetStdHandle": (c_void_p, [c_uint32]),
        "SetHandleInformation": (c_int32, [c_void_p, c_uint32, c_uint32]),
        "ResumeThread": (c_uint32, [c_void_p]),
        "TerminateProcess": (c_int32, [c_void_p, c_uint32]),
        "WaitForSingleObject": (c_uint32, [c_void_p, c_uint32]),
        "GetExitCodeProcess": (c_int32, [c_void_p, _DWORD_OUT]),
        "LocalFree": (c_void_p, [c_void_p]),
        "LocalAlloc": (c_void_p, [c_uint32, ctypes.c_size_t]),
    },
    "advapi32": {
        "OpenProcessToken": (c_int32, [c_void_p, c_uint32, _POINTER_OUT]),
        "GetTokenInformation": (c_int32, [c_void_p, c_int32, c_void_p, c_uint32, _DWORD_OUT]),
        "SetTokenInformation": (c_int32, [c_void_p, c_int32, c_void_p, c_uint32]),
        "CreateRestrictedToken": (c_int32, [c_void_p, c_uint32, c_uint32, c_void_p, c_uint32, c_void_p,
                                            c_uint32, c_void_p, _POINTER_OUT]),
        "ImpersonateLoggedOnUser": (c_int32, [c_void_p]),
        "RevertToSelf": (c_int32, []),
        "CreateProcessAsUserW": (c_int32, [c_void_p, c_wchar_p, c_void_p, c_void_p, c_void_p, c_int32, c_uint32,
                                           c_void_p, c_wchar_p, c_void_p, c_void_p]),
        "ConvertStringSidToSidW": (c_int32, [c_wchar_p, _POINTER_OUT]),
        "ConvertSidToStringSidW": (c_int32, [c_void_p, _POINTER_OUT]),
        "GetLengthSid": (c_uint32, [c_void_p]),
        "GetKernelObjectSecurity": (c_int32, [c_void_p, c_uint32, c_void_p, c_uint32, _DWORD_OUT]),
        "SetKernelObjectSecurity": (c_int32, [c_void_p, c_uint32, c_void_p]),
        "InitializeSecurityDescriptor": (c_int32, [c_void_p, c_uint32]),
        "GetSecurityDescriptorDacl": (c_int32, [c_void_p, ctypes.POINTER(c_int32), _POINTER_OUT,
                                                ctypes.POINTER(c_int32)]),
        "SetSecurityDescriptorDacl": (c_int32, [c_void_p, c_int32, c_void_p, c_int32]),
        "GetSecurityDescriptorControl": (c_int32, [c_void_p, ctypes.POINTER(ctypes.c_uint16), _DWORD_OUT]),
        "SetSecurityDescriptorControl": (c_int32, [c_void_p, ctypes.c_uint16, ctypes.c_uint16]),
        "InitializeAcl": (c_int32, [c_void_p, c_uint32, c_uint32]),
        "GetAclInformation": (c_int32, [c_void_p, c_void_p, c_uint32, c_int32]),
        "GetAce": (c_int32, [c_void_p, c_uint32, _POINTER_OUT]),
        "AddAce": (c_int32, [c_void_p, c_uint32, c_uint32, c_void_p, c_uint32]),
        "GetSecurityDescriptorSacl": (c_int32, [c_void_p, ctypes.POINTER(c_int32), _POINTER_OUT,
                                                ctypes.POINTER(c_int32)]),
        "ConvertStringSecurityDescriptorToSecurityDescriptorW": (c_int32, [c_wchar_p, c_uint32, _POINTER_OUT,
                                                                           _DWORD_OUT]),
    },
}


@functools.cache
def _api() -> Any:
    """Both libraries' functions on one object, with their prototypes."""
    class _Functions:
        pass

    functions = _Functions()
    for library, prototypes in _PROTOTYPES.items():
        loaded = ctypes.WinDLL(library, use_last_error=True)  # type: ignore[attr-defined]
        for name, (result, arguments) in prototypes.items():
            function = getattr(loaded, name)
            function.restype, function.argtypes = result, arguments
            setattr(functions, name, function)
    return functions


def _failed(what: str, code: int | None = None) -> SandboxSetupError:
    code = ctypes.get_last_error() if code is None else code  # type: ignore[attr-defined]
    return SandboxSetupError(f"{what}: {ctypes.FormatError(code).strip()} (Windows error {code})")  # type: ignore[attr-defined]


@functools.lru_cache(maxsize=256)
def _sid(text: str) -> bytes:
    """The binary form of a SID."""
    api, pointer = _api(), c_void_p()
    if not api.ConvertStringSidToSidW(text, ctypes.byref(pointer)):
        raise _failed(f"the identifier {text} is not valid")
    try:
        return ctypes.string_at(pointer, api.GetLengthSid(pointer))
    finally:
        api.LocalFree(pointer)


def _token_information(token: Any, kind: int) -> ctypes.Array:
    api, size = _api(), c_uint32()
    api.GetTokenInformation(token, kind, None, 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(max(1, size.value))
    if not api.GetTokenInformation(token, kind, buffer, size, ctypes.byref(size)):
        raise _failed("the account of this process could not be read")
    return buffer


@contextlib.contextmanager
def _own_token(access: int) -> Iterator[c_void_p]:
    api, token = _api(), c_void_p()
    if not api.OpenProcessToken(api.GetCurrentProcess(), access, ctypes.byref(token)):
        raise _failed("the token of this process could not be opened")
    try:
        yield token
    finally:
        api.CloseHandle(token)


@functools.cache
def _user_sid() -> bytes:
    with _own_token(0x8) as token:  # TOKEN_QUERY
        user = _token_information(token, 1)  # TokenUser
        pointer = _SidAndAttributes.from_buffer(user).sid
        return ctypes.string_at(pointer, _api().GetLengthSid(pointer))


# --- labels and access entries ---------------------------------------------

def _native(path: str) -> str:
    """``path`` in the form that has no length limit."""
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def _open(path: str, access: int) -> int | None:
    # Share everything, open a folder too, open a link itself.
    handle = _api().CreateFileW(_native(path), access, 0x7, None, 3, 0x02200000, None)
    return None if handle in (None, _INVALID_HANDLE) else handle


@functools.cache
def _label(kind: str) -> c_void_p:
    """The descriptor that sets the label of a ``file`` or a ``folder``, or with ``none`` removes it."""
    if kind == "none":
        # A descriptor that has no label part at all, as a file has by default.
        empty = _api().LocalAlloc(0x40, 40)
        _api().InitializeSecurityDescriptor(empty, 1)
        return c_void_p(empty)
    text = {"file": f"S:(ML;;NW;;;{LEVEL})", "folder": f"S:(ML;OICI;NW;;;{LEVEL})"}[kind]
    descriptor = c_void_p()
    if not _api().ConvertStringSecurityDescriptorToSecurityDescriptorW(text, 1, ctypes.byref(descriptor), None):
        raise _failed("the label of the sandbox could not be made")
    return descriptor


def _security(handle: int, information: int) -> ctypes.Array | None:
    api, needed = _api(), c_uint32()
    buffer = ctypes.create_string_buffer(1024)
    while not api.GetKernelObjectSecurity(handle, information, buffer, len(buffer), ctypes.byref(needed)):
        if (ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER  # type: ignore[attr-defined]
                or needed.value <= len(buffer)):
            return None
        buffer = ctypes.create_string_buffer(needed.value)
    return buffer


def _entries(acl: c_void_p) -> list[tuple[int, int]]:
    """``(address, length)`` of every entry of an access list."""
    api, size = _api(), _AclSize()
    if not acl.value or not api.GetAclInformation(acl, ctypes.byref(size), ctypes.sizeof(size), 2):
        return []
    found = []
    for index in range(size.count):
        entry = c_void_p()
        if api.GetAce(acl, index, ctypes.byref(entry)) and entry.value:
            found.append((entry.value, ctypes.c_uint16.from_address(entry.value + 2).value))
    return found


def _level_of(handle: int) -> bytes | None:
    """The SID of the label a file has, or None."""
    buffer = _security(handle, _LABEL_INFORMATION)
    if buffer is None:
        return None
    present, defaulted, acl = c_int32(), c_int32(), c_void_p()
    _api().GetSecurityDescriptorSacl(buffer, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted))
    for address, length in _entries(acl):
        if ctypes.c_uint8.from_address(address).value == 0x11:  # SYSTEM_MANDATORY_LABEL_ACE_TYPE
            return ctypes.string_at(address + 8, length - 8)
    return None


def _open_for_label(path: str) -> int | None:
    """A handle that may change the label of ``path``.

    That right is not part of "Modify", which is all a user has on files on a
    second drive. The owner may change the access list, though: it names the
    right for the moment in which the handle is opened.
    """
    wanted = _READ_CONTROL | _WRITE_OWNER | _READ_ATTRIBUTES
    handle = _open(path, wanted)
    if handle is not None or ctypes.get_last_error() != _ACCESS_DENIED:  # type: ignore[attr-defined]
        return handle
    listed = _open(path, _READ_CONTROL | _WRITE_DAC)
    if listed is None:
        return None
    try:
        named = _entry(_ALLOWED, _WRITE_OWNER, _user_sid())
        if _change_dacl(listed, lambda entries: [named, *entries]):
            return None
        try:
            return _open(path, wanted)
        finally:
            failure = ctypes.get_last_error()  # type: ignore[attr-defined]
            _change_dacl(listed, lambda entries: _without_first(entries, named))
            ctypes.set_last_error(failure)  # type: ignore[attr-defined]
    finally:
        _api().CloseHandle(listed)


def _set_label(path: str, *, folder: bool, on: bool) -> int:
    """Give ``path`` the sandbox's label, or remove it. Returns 0 or a Windows error code.

    A file that has another label keeps it. A link is changed itself, not what
    it points to.
    """
    api = _api()
    ours = _sid(LEVEL)
    if not on:
        # Most entries of a folder can be read without the rights to change them.
        handle = _open(path, _READ_CONTROL)
        if handle is not None:
            try:
                if _level_of(handle) != ours:
                    return 0
            finally:
                api.CloseHandle(handle)
    handle = _open_for_label(path)
    if handle is None:
        return ctypes.get_last_error()  # type: ignore[attr-defined]
    try:
        if on and not folder:
            information = _ByHandleInformation()
            # The other name of a hard link can lie outside the folder. The file
            # stays read-only; removing this name needs a right on the folder.
            if not api.GetFileInformationByHandle(handle, ctypes.byref(information)) or information.links > 1:
                return 0
        if on and _level_of(handle) is not None:
            return 0
        descriptor = _label(("folder" if folder else "file") if on else "none")
        if not api.SetKernelObjectSecurity(handle, _LABEL_INFORMATION, descriptor):
            return ctypes.get_last_error()  # type: ignore[attr-defined]
        return 0
    finally:
        api.CloseHandle(handle)


def _entry(kind: int, mask: int, sid: bytes, condition: bytes = b"") -> bytes:
    """An access entry that is not inherited."""
    return struct.pack("<BBHI", kind, 0, 8 + len(sid) + len(condition), mask) + sid + condition


def _without_first(entries: list[bytes], entry: bytes) -> list[bytes]:
    place = entries.index(entry) if entry in entries else len(entries)
    return entries[:place] + entries[place + 1:]


def _change_dacl(handle: int, change: Callable[[list[bytes]], list[bytes] | None]) -> int:
    """Replace the entries of an access list by what ``change`` makes of them.

    The inheritance flags stay as they are. Returns 0 or a Windows error code.
    ``change`` returns None for a list it cannot change.
    """
    api = _api()
    buffer = _security(handle, _DACL_INFORMATION)
    if buffer is None:
        return ctypes.get_last_error()  # type: ignore[attr-defined]
    present, defaulted, old = c_int32(), c_int32(), c_void_p()
    control, revision = ctypes.c_uint16(), c_uint32()
    if not (api.GetSecurityDescriptorDacl(buffer, ctypes.byref(present), ctypes.byref(old), ctypes.byref(defaulted))
            and api.GetSecurityDescriptorControl(buffer, ctypes.byref(control), ctypes.byref(revision))):
        return ctypes.get_last_error()  # type: ignore[attr-defined]
    if not present.value or not old.value:
        return _ERROR_NO_SECURITY_ON_OBJECT  # Everyone may do everything, and an entry would change that.
    before = [ctypes.string_at(address, length) for address, length in _entries(old)]
    after = change(before)
    if after is None:
        return _ERROR_NOT_SUPPORTED
    if after == before:
        return 0
    acl_revision = ctypes.c_uint8.from_address(old.value).value
    data = b"".join(after)
    new = ctypes.create_string_buffer(8 + len(data))
    if (not api.InitializeAcl(new, len(new), acl_revision)
            or (data and not api.AddAce(new, acl_revision, 0xFFFFFFFF, data, len(data)))):
        return ctypes.get_last_error()  # type: ignore[attr-defined]
    descriptor = ctypes.create_string_buffer(40)
    api.InitializeSecurityDescriptor(descriptor, 1)
    api.SetSecurityDescriptorDacl(descriptor, 1, new, 0)
    # The system keeps these flags only when it is asked to.
    keep = control.value & (_SE_DACL_PROTECTED | _SE_DACL_AUTO_INHERITED)
    if keep & _SE_DACL_AUTO_INHERITED:
        keep |= _SE_DACL_AUTO_INHERIT_REQ
    api.SetSecurityDescriptorControl(descriptor, keep, keep)
    if not api.SetKernelObjectSecurity(handle, _DACL_INFORMATION, descriptor):
        return ctypes.get_last_error()  # type: ignore[attr-defined]
    return 0


@functools.cache
def _condition(expression: str) -> bytes:
    """The binary form of the condition of an access entry."""
    api, descriptor, acl = _api(), c_void_p(), c_void_p()
    everyone = _sid("S-1-1-0")
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:(XA;;1;;;WD;{expression})", 1, ctypes.byref(descriptor), None):
        raise _failed("the access entries of the sandbox could not be made")
    try:
        api.GetSecurityDescriptorDacl(descriptor, ctypes.byref(c_int32()), ctypes.byref(acl), ctypes.byref(c_int32()))
        (address, length), = _entries(acl)
        return ctypes.string_at(address, length)[8 + len(everyone):]
    finally:
        api.LocalFree(descriptor)


def _guarded_entries(entries: list[bytes]) -> list[bytes] | None:
    """``entries`` after those that refuse a sandboxed command the rights in :data:`_GUARDED`.

    A deny entry for the user's account covers the command, whoever the list
    gives the rights to. For everyone else nothing changes: before that entry
    stand copies of the entries that decide about these rights, and those that
    allow something count only in a token where :data:`MARK` is enabled.

    Windows lets the owner of a file read and change its access list, whatever
    the list says, unless the list names OWNER RIGHTS. The first two entries say
    the same, the second right again only where :data:`MARK` is enabled.
    """
    always = _condition(f"(Not_Member_of{{SID({GUARD})}})")
    # In an entry that denies, Windows counts a disabled group as a member; in one that allows it does not.
    outside = _condition(f"(Member_of{{SID({MARK})}} && Not_Member_of{{SID({GUARD})}})")
    owner_rights = _sid("S-1-3-4")
    copies, owner_named = [], False
    for entry in entries:
        kind, flags, _size, mask = struct.unpack_from("<BBHI", entry)
        if flags & _INHERIT_ONLY:
            continue
        if kind not in (_ALLOWED, _DENIED):
            return None  # An entry with a condition of its own.
        if mask & _GENERIC_ALL:
            mask |= _GUARDED
        sid = entry[8:8 + 8 + 4 * entry[9]]
        owner_named = owner_named or sid == owner_rights
        if mask & _GUARDED:
            copies.append(_entry(_ALLOWED_IF, mask & _GUARDED, sid, outside) if kind == _ALLOWED
                          else _entry(_DENIED_IF, mask & _GUARDED, sid, always))
    if not owner_named:
        copies[:0] = [_entry(_ALLOWED_IF, _READ_CONTROL, owner_rights, always),
                      _entry(_ALLOWED_IF, _WRITE_DAC, owner_rights, outside)]
    return [*copies, _entry(_DENIED_IF, _GUARDED, _user_sid(), always), *entries]


def _guard(folder: str, *, on: bool) -> int:
    """Refuse sandboxed commands to remove or move what lies in ``folder`` and the folder itself."""
    handle = _open(folder, _READ_CONTROL | _WRITE_DAC)
    if handle is None:
        return ctypes.get_last_error()  # type: ignore[attr-defined]

    def change(entries: list[bytes]) -> list[bytes] | None:
        kept = [entry for entry in entries if _sid(GUARD) not in entry]
        return _guarded_entries(kept) if on else kept

    try:
        return _change_dacl(handle, change)
    finally:
        _api().CloseHandle(handle)


def _entries_below(root: str) -> Iterator[tuple[str, bool, Callable[[], None]]]:
    """``(path, is_folder, enter)`` of everything below ``root``; calling ``enter`` lists that folder too."""
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(_native(folder)) as entries:
                for entry in entries:
                    try:
                        attributes = entry.stat(follow_symlinks=False).st_file_attributes
                    except OSError:
                        continue
                    path = os.path.join(folder, entry.name)
                    is_folder = bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
                    if is_folder and not attributes & _REPARSE:
                        yield path, True, functools.partial(pending.append, path)
                    else:
                        yield path, is_folder, _nothing
        except OSError:
            continue


def _nothing() -> None:
    pass


def _set_labels(items: Iterator[tuple[str, bool]], *, on: bool) -> int:
    """Set or remove the labels of ``items``; returns how many of them refused it."""
    # In this thread: more of them take longer, and an ending interpreter starts none.
    return sum(1 for path, is_folder in items if _set_label(path, folder=is_folder, on=on))


# --- which folders and files -----------------------------------------------

def _inside(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def root_refusal(root: str) -> str | None:
    """Why ``root`` cannot be made writable in this sandbox, or None.

    A drive, the home folder and the system's folders hold the files of every
    other program; the sandbox leaves them read-only and does not touch them.
    """
    if os.path.dirname(root) == root:
        return "it is a whole drive"
    if root.startswith("\\\\"):
        return "it is on a network share, whose files this sandbox cannot protect"
    if _inside(os.path.realpath(os.path.expanduser("~")), root):
        return "it holds the home folder"
    programs = (os.environ.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA"))
    for system in (os.environ.get("SYSTEMROOT"), *programs):
        if system and (_inside(root, system) or _inside(system, root)):
            return "it is a system folder"
    return None


def _volume_keeps_access_lists(path: str) -> bool:
    api = _api()
    volume = ctypes.create_unicode_buffer(1024)
    flags = c_uint32()
    if not api.GetVolumePathNameW(path, volume, len(volume)):
        raise _failed(f"the volume of {path} could not be read")
    if not api.GetVolumeInformationW(volume.value, None, 0, None, None, ctypes.byref(flags), None, 0):
        raise _failed(f"the volume of {path} could not be read")
    return bool(flags.value & 0x8)  # FILE_PERSISTENT_ACLS


def _below(path: str, root: str) -> bool:
    return _inside(path, root) and os.path.normcase(path) != os.path.normcase(root)


def _denied(patterns: Iterable[str]) -> Callable[[str], bool]:
    """The test for the paths of ``sandbox.deny_write``."""
    from . import _regex_path, _regexes_for

    compiled = [re.compile(pattern, re.IGNORECASE) for pattern in _regexes_for(tuple(patterns))]
    return lambda path: bool(compiled) and any(pattern.match(_regex_path(path)) for pattern in compiled)


def _named_paths(root: str, cwd: str, policy: Any) -> list[str]:
    """The paths below ``root`` that are looked for before every command, as bubblewrap does.

    They may not exist: the protected paths of the repository, the protected
    names in ``root`` itself and the paths of ``sandbox.deny_write`` without a
    wildcard. A protected name deeper in the folder, or a file that a wildcard
    covers, is found only when the folder gets its labels.
    """
    from . import _concrete_paths, protected_writes

    names = (*protected_writes.PROTECTED_NAMES, *protected_writes.PROTECTED_NAME_TREES,
             *protected_writes.PROTECTED_NAME_FILES)
    paths = [*protected_writes.repository_git_paths(cwd), *(os.path.join(root, name) for name in names),
             *_concrete_paths(tuple(policy.deny_write))]
    return [path for path in dict.fromkeys(paths) if _below(path, root)]


def _protection(cwd: str, policy: Any) -> Callable[[str], bool]:
    """The test for what a command may not write inside a writable root.

    The names and folders of ``protected_writes`` and the paths of
    ``sandbox.deny_write``. They get no label, and neither does anything below
    them.
    """
    from . import protected_writes

    names = {name.casefold() for name in protected_writes.PROTECTED_NAMES}
    endings = tuple(os.path.normcase(os.sep + name) for name in
                    (*protected_writes.PROTECTED_NAME_TREES, *protected_writes.PROTECTED_NAME_FILES))
    exact = {os.path.normcase(path) for path in protected_writes.repository_git_paths(cwd)}
    exact.update(os.path.normcase(os.path.realpath(tree)) for tree in protected_writes.home_trees())
    if _state_folder is not None:
        exact.add(os.path.normcase(os.path.realpath(_state_folder)))
    denied = _denied(policy.deny_write)

    def protected(path: str) -> bool:
        if os.path.basename(path).casefold() in names:
            return True
        spelled = os.path.normcase(path)
        return spelled in exact or spelled.endswith(endings) or denied(path)

    return protected


# --- records of the folders that carry labels ------------------------------

#: The state folder of the process that starts the commands. In the process that
#: runs one it is set from the payload: the command's environment does not name it.
_state_folder: str | None = None


def _records() -> Path:
    if _state_folder is not None:
        return Path(_state_folder) / "sandbox" / "windows-labels"
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "sandbox" / "windows-labels"


def _final_path(handle: int, kind: int) -> str:
    """The path of an open file, with its drive (``kind`` 0) or with the GUID of its volume (1); "" without one."""
    buffer = ctypes.create_unicode_buffer(32768)
    length = _api().GetFinalPathNameByHandleW(handle, buffer, len(buffer), kind)
    return buffer.value if 0 < length < len(buffer) else ""


def _identity(folder: str) -> dict[str, str]:
    """The volume of ``folder`` and its file ID there, which a new name does not change; empty when unknown."""
    handle = _open(folder, _READ_ATTRIBUTES)
    if handle is None:
        return {}
    try:
        found = (ctypes.c_ubyte * 24)()  # FILE_ID_INFO: the volume's serial number, then the ID.
        volume = re.match(r"\\\\\?\\Volume\{[^}]*\}\\", _final_path(handle, 1))
        if not volume or not _api().GetFileInformationByHandleEx(handle, 18, found, len(found)):
            return {}
        return {"volume": volume[0], "id": bytes(found[8:]).hex()}
    finally:
        _api().CloseHandle(handle)


def _found_folder(record: dict[str, Any]) -> str | None:
    """Where the folder of a record is now: "" when it was deleted, None while that cannot be told."""
    root = record["root"]
    if not record.get("id"):
        return root if os.path.isdir(root) else ""
    if _identity(root) == {"volume": record["volume"], "id": record["id"]}:
        return root
    volume = _open(record["volume"], _READ_ATTRIBUTES)
    if volume is None:
        return None  # The drive is not attached.
    try:
        wanted = _FileId(ctypes.sizeof(_FileId), 2, (ctypes.c_ubyte * 16)(*bytes.fromhex(record["id"])))
        handle = _api().OpenFileById(volume, ctypes.byref(wanted), _READ_ATTRIBUTES, 0x7, None, 0x02000000)
        if handle in (None, _INVALID_HANDLE):
            return "" if ctypes.get_last_error() in _NO_SUCH_ID else None  # type: ignore[attr-defined]
    finally:
        _api().CloseHandle(volume)
    try:
        path = _final_path(handle, 0) or _final_path(handle, 1)
        return (path[4:] if path[5:6] == ":" else path) or None
    finally:
        _api().CloseHandle(handle)


def _located(record: dict[str, Any], folder: str) -> dict[str, Any]:
    """``record`` with the paths its files have since its folder became ``folder``."""
    root = record["root"]
    if folder == root:
        return record
    # The folder that got another name can be one above.
    old, new = root, folder
    while os.path.normcase(os.path.basename(old)) == os.path.normcase(os.path.basename(new)) != "":
        old, new = os.path.dirname(old), os.path.dirname(new)

    def now(path: str) -> str:
        if _inside(path, root):
            return folder + path[len(root):]
        return new + path[len(old):] if _inside(path, old) and not os.path.lexists(path) else path

    return {**record, "root": folder, **{
        key: [now(item) for item in record[key]] for key in ("protected", "guarded") if key in record}}


def _new_record(root: str) -> dict[str, Any]:
    return {"root": root, "ready": False, **_identity(root)}


def _record_path(root: str) -> Path:
    # A folder made anew under the name of one that was moved away has a record of its own.
    name = f"{os.path.normcase(root)}\0{_identity(root).get('id', '')}"
    return _records() / (hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:32] + ".json")


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(record, dict) and isinstance(record.get("root"), str):
            return record
    except (OSError, ValueError):
        pass
    return None


def _write_record(path: Path, record: dict[str, Any]) -> None:
    from openprogram.host._platform.filesystem import replace_file
    fresh = path.with_suffix(".new")
    fresh.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    replace_file(fresh, path)  # The process that started the command reads the record now and then.


@contextlib.contextmanager
def _changing(path: Path) -> Iterator[None]:
    from openprogram.host._platform.locking import advisory_lock
    # A few lock files for all records: a lock file cannot be deleted safely.
    with advisory_lock(path.with_name(f"{path.name[0]}.lock")):
        yield


def _others(path: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """The other records, with the paths their folders have now."""
    for item in sorted(path.parent.glob("*.json")):
        if item != path and (other := _read_record(item)) is not None:
            yield item, _located(other, _found_folder(other) or other["root"])


def _related(path: Path, root: str) -> list[tuple[Path, dict[str, Any]]]:
    """The other records whose folder contains ``root`` or lies in it."""
    return [(item, other) for item, other in _others(path)
            if _inside(root, other["root"]) or _inside(other["root"], root)]


@contextlib.contextmanager
def _changing_with_related(path: Path, root: str) -> Iterator[None]:
    """:func:`_changing` for a record and the ones :func:`_related` to it.

    ``path`` is written before. So of two commands that prepare folders one of
    which contains the other, at least one waits here for the other's labels.
    """
    with contextlib.ExitStack() as locks:
        # Sorted: whoever needs several takes them in the same order.
        for item in sorted([path, *(item for item, _ in _related(path, root))], key=lambda item: item.name):
            locks.enter_context(_changing(item))
        yield


class _Use:
    """Marks a record as in use by this process until it ends, however it ends.

    The mark is an open file that shares reading only. The system closes it with
    the process, and while one is open the file cannot be opened for writing.
    """

    def __init__(self, record: Path):
        api = _api()
        self._handle = api.CreateFileW(str(record.with_suffix(".use")), 0x80000000, 0x1, None, 4, 0x80, None)
        if self._handle in (None, _INVALID_HANDLE):
            raise _failed("the record of the sandbox could not be opened")

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            _api().CloseHandle(handle)


def _in_use(record: Path) -> bool:
    api = _api()
    handle = api.CreateFileW(str(record.with_suffix(".use")), 0x40000000, 0x7, None, 4, 0x80, None)
    if handle in (None, _INVALID_HANDLE):
        return True
    api.CloseHandle(handle)
    return False


def _touch(record: Path) -> None:
    with contextlib.suppress(OSError):
        os.utime(record)


def _folders_above(path: str, root: str) -> Iterator[str]:
    """The folders from the one that holds ``path`` up to ``root``."""
    folder = os.path.dirname(path)
    while _inside(folder, root):
        yield folder
        folder = os.path.dirname(folder)


def _label_tree(root: str, protected: Callable[[str], bool]) -> list[str]:
    """Label everything below ``root`` a command may write, and return what is protected."""
    unlabelled: list[str] = []

    def writable() -> Iterator[tuple[str, bool]]:
        for path, is_folder, enter in _entries_below(root):
            if protected(path):
                unlabelled.append(path)
            elif is_folder or not path.lower().endswith(_PROGRAMS):
                enter()
                yield path, is_folder

    refused = _set_labels(writable(), on=True)
    if refused:
        _log.info("sandbox: %d entries below the project stay read-only", refused)
    return unlabelled


def _with_everything_below(path: str) -> Iterator[tuple[str, bool]]:
    yield path, False
    for entry, is_folder, enter in _entries_below(path):
        enter()
        yield entry, is_folder


def _carries_label(path: str) -> bool:
    handle = _open(path, _READ_CONTROL)
    if handle is None:
        return False
    try:
        return _level_of(handle) == _sid(LEVEL)
    finally:
        _api().CloseHandle(handle)


def _missing(named: Iterable[str], kept: Iterable[str]) -> list[str]:
    """Those of ``named`` that are there and lie in nothing of ``kept``."""
    kept = tuple(kept)
    return [item for item in named if os.path.lexists(item) and not any(_inside(item, place) for place in kept)]


def _unprotected(record: dict[str, Any], named: Iterable[str]) -> list[str]:
    """What a labelled folder has to protect and does not.

    Of ``named``, what is there now and was not when the folder got its labels:
    it inherited one. And what a program outside the sandbox has replaced since,
    as ``git config`` does with the file it changes.
    """
    kept = record.get("protected") or ()
    return [*_missing(named, kept), *(item for item in kept if _carries_label(item))]


def _covers_deny(record: dict[str, Any], deny: Iterable[str], path: Path) -> bool:
    """Whether the labels were made for the current ``sandbox.deny_write``.

    Patterns of a command that still runs with another policy stay in force.
    """
    made_for, wanted = set(record.get("deny") or ()), set(deny)
    return wanted == made_for or wanted < made_for and _in_use(path)


def _hold_root(root: str, protected: Callable[[str], bool], named: Iterable[str] = (),
               deny: Iterable[str] = ()) -> tuple[_Use, Path]:
    """Make ``root`` writable for sandboxed commands and keep it so while the mark is held.

    ``named`` are the paths of :func:`_named_paths` and ``deny`` the patterns of
    ``sandbox.deny_write``, which ``protected`` covers too.
    """
    path = _record_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    named, deny = list(named), sorted(set(deny))
    with _changing(path):
        record = _read_record(path)
        if record is None:
            # Written first, so that labels never exist without a record of them, and
            # so that the command of a folder around this one learns what it protects.
            _write_record(path, {**_new_record(root), "protected": [p for p in named if os.path.lexists(p)]})
        elif record.get("ready") and _covers_deny(record, deny, path) and not _unprotected(record, named):
            _label_root(root)  # Checked each time: another program can have removed the label.
            return _Use(path), path
    with _changing_with_related(path, root):
        _prepare_root(path, root, protected, named, deny)
        return _Use(path), path


def _label_root(root: str) -> None:
    code = _set_label(root, folder=True, on=True)
    if code:
        raise _failed(f"{root} could not be made writable for it; use a folder that you own", code)


def _prepare_root(path: Path, root: str, protected: Callable[[str], bool], named: list[str], deny: list[str]) -> None:
    """Add the labels ``root`` lacks, and take away those that what is protected carries."""
    record = _read_record(path) or _new_record(root)
    labelled = "guarded" in record  # Labels were added before, by a command that may have been ended.
    others = [other for _item, other in _related(path, root)]
    labelled_around = [other["root"] for other in others if _inside(root, other["root"])]
    whole = not (record.get("ready") and _covers_deny(record, deny, path))
    kept = [item for item in record.get("protected") or () if os.path.lexists(item)]
    record = {**record, "ready": False, "guarded": record.get("guarded") or []}
    _write_record(path, record)
    try:
        _label_root(root)
    except SandboxSetupError:
        if not labelled:
            path.unlink(missing_ok=True)
        raise
    if whole:
        in_use = _in_use(path)
        started = time.monotonic()
        # What the commands of other conversations protect stays protected: those that
        # run in this folder, and those of a folder in it.
        held = {os.path.normcase(item) for item in (
            *(kept if in_use else ()), *(item for other in others for item in other.get("protected") or ()))}
        before = set(record.get("deny") or ()) if in_use else set()
        denied_before = _denied(before)
        record["deny"] = sorted(before.union(deny))
        _write_record(path, record)
        added = _label_tree(root, lambda item: (
            protected(item) or os.path.normcase(item) in held or denied_before(item)))
        added += _missing(named, added)
        record["protected"] = added
        shortest, longest = _KEEP_SECONDS
        record["keep"] = min(longest, max(shortest, (time.monotonic() - started) * _KEEP_FACTOR))
    else:
        added = _unprotected(record, named)
        record["protected"] = list(dict.fromkeys([*kept, *added]))
    # A folder around this one that is labelled too: there a command could move this one away.
    top = min([root, *labelled_around], key=len)
    guarded = list(dict.fromkeys(folder for item in added for folder in _folders_above(item, top)))
    record["guarded"] = list(dict.fromkeys([*record["guarded"], *guarded]))
    _write_record(path, record)
    for item in added:
        # The item itself also in a folder without labels: an earlier release can have failed at it.
        inherited = _with_everything_below(item) if labelled or labelled_around else [(item, False)]
        for left, is_folder in inherited:
            if _set_label(left, folder=is_folder, on=False) and _carries_label(left):
                raise SandboxSetupError(
                    f"{left} is protected, and the command could change it: this account may not remove the label the "
                    f"file has. In a terminal of an administrator, make it yours: takeown /f \"{left}\"")
    for folder in guarded:
        code = _guard(folder, on=True)
        if code:
            raise _failed(f"what {folder} protects could not be kept safe", code)
    _write_record(path, {**record, "ready": True})


def _release_record(path: Path) -> bool:
    """Remove the labels in the folder a record names, and the record; False while a command uses them.

    A recorded folder can lie in another one, as the objects of a repository
    do when a linked worktree of it is a project too. What both need stays
    until the last of the two is released. One release runs at a time, so that
    neither leaves its labels to the other.

    A folder that was renamed or moved is looked for by its file ID. The record
    of one whose drive is not attached stays, for a later pass; no pass waits for it.
    """
    with _changing(path.with_name("release")), _changing(path):
        record = _read_record(path)
        if record is None:
            path.unlink(missing_ok=True)
            return True
        if _in_use(path):
            return False
        found = _found_folder(record)
        if found is None:
            return True
        if found:
            record = _located(record, found)
            root = record["root"]
            others = [other for _item, other in _others(path)]
            nested = {os.path.normcase(other["root"]) for other in others if _inside(other["root"], root)}
            labelled_for_another = any(
                _inside(root, other["root"])
                and not any(_inside(root, item) for item in other.get("protected") or ()) for other in others)
            guarded_for_another = {os.path.normcase(folder) for other in others for folder in other.get("guarded") or ()}
            # The next command must not take a half-cleared folder for a ready one.
            _write_record(path, {**record, "ready": False})

            def everything() -> Iterator[tuple[str, bool]]:
                yield root, True
                for item, is_folder, enter in _entries_below(root):
                    if os.path.normcase(item) in nested:
                        continue
                    enter()
                    yield item, is_folder

            refused = 0 if labelled_for_another else _set_labels(everything(), on=False)
            for folder in record.get("guarded") or ():
                if os.path.normcase(folder) not in guarded_for_another and os.path.isdir(folder):
                    refused += 1 if _guard(folder, on=False) else 0
            if refused:
                _log.info("sandbox: %d labels could not be removed", refused)
        path.unlink(missing_ok=True)
        path.with_suffix(".use").unlink(missing_ok=True)
    return True


def release_idle(*, now: bool = False) -> int:
    """Remove the labels of folders that no command uses any more; returns how many folders remain.

    ``now`` does not wait for the time a folder keeps its labels between commands.
    """
    if sys.platform != "win32":
        return 0
    try:
        paths = list(_records().glob("*.json"))
    except OSError:
        return 0
    remaining = 0
    for path in paths:
        try:
            # The clock of the files runs some milliseconds ahead of this one, so ``now`` asks for no time at all.
            waits = not now and time.time() - path.stat().st_mtime < float(
                (_read_record(path) or {}).get("keep") or _KEEP_SECONDS[0])
            if waits or not _release_record(path):
                remaining += 1
        except FileNotFoundError:
            continue  # Another process removed them.
        except (OSError, ValueError, SandboxSetupError):
            remaining += 1
            _log.warning("sandbox: labels could not be removed", exc_info=True)
    return remaining


_sweeper_lock = threading.Lock()
_sweeper: threading.Thread | None = None
_ending = threading.Event()
_sweeper_wanted = 0.0
_clears_at_exit = False


def _sweep() -> None:
    global _sweeper
    from openprogram.host._platform import background_passes

    while True:
        background_passes.wait(_ending, _SWEEP_SECONDS)
        if _ending.is_set():
            return
        remaining = release_idle()
        with _sweeper_lock:
            if remaining == 0 and time.monotonic() - _sweeper_wanted > 60:
                _sweeper = None
                return


def keep_clear() -> None:
    """Have this process remove unused labels from now on, and all of them when it ends.

    Called by the process that starts sandboxed commands, before each one: the
    commands run in processes that can be ended at any moment.
    """
    global _sweeper, _sweeper_wanted, _clears_at_exit
    if sys.platform != "win32":
        return
    with _sweeper_lock:
        _sweeper_wanted = time.monotonic()
        if not _clears_at_exit:
            _clears_at_exit = True
            atexit.register(_at_exit)
        if _sweeper is None:
            _sweeper = threading.Thread(target=_sweep, name="sandbox-label-sweep", daemon=True)
            _sweeper.start()


def clear_after_restart() -> None:
    """At the start of the Worker: remove what a process that was killed left behind."""
    if sys.platform == "win32" and _records().is_dir():
        keep_clear()


def _at_exit() -> None:
    _ending.set()
    with contextlib.suppress(Exception):
        release_idle(now=True)


# --- the sandbox's own folders ---------------------------------------------

def temporary_folder() -> str:
    """The temporary folder of sandboxed commands, inside the user's own one."""
    folder = os.path.join(os.path.realpath(tempfile.gettempdir()), "openprogram-sandbox")
    os.makedirs(folder, exist_ok=True)
    if os.path.realpath(folder) != os.path.join(os.path.realpath(os.path.dirname(folder)), "openprogram-sandbox"):
        raise SandboxSetupError(f"{folder} is a link; the sandbox needs a folder of its own there")
    return folder


def _own_folder(folder: str) -> None:
    """Make a folder that OpenProgram owns writable for sandboxed commands, lastingly."""
    code = _set_label(folder, folder=True, on=True)
    if code:
        raise _failed(f"{folder} could not be made writable for it", code)


def _prepare_trash(root: str) -> None:
    """The run's trash folder: all of it except the delete shims, which commands outside the sandbox run too."""
    _own_folder(root)
    code = _guard(root, on=True)
    if code:
        raise _failed(f"the delete commands in {root} could not be kept safe", code)
    shims = os.path.normcase(os.path.join(root, "shims"))
    with os.scandir(_native(root)) as entries:
        for entry in entries:
            path = os.path.join(root, entry.name)
            if os.path.normcase(path) != shims:
                _set_label(path, folder=entry.is_dir(follow_symlinks=False), on=True)


@contextlib.contextmanager
def hold_roots(cwd: str, policy: Any, *, trash: str = "") -> Iterator[None]:
    """Keep the policy's writable roots writable for sandboxed commands while the block runs.

    ``trash`` names the root among them that is the run's trash folder.
    """
    from . import _writable_roots

    protected = _protection(cwd, policy)
    held: list[tuple[_Use, Path]] = []
    try:
        for root in _writable_roots(cwd, policy):
            if not os.path.isdir(root):
                continue
            if trash and os.path.normcase(root) == os.path.normcase(trash):
                _prepare_trash(root)
                continue
            reason = root_refusal(root)
            if reason is not None:
                # The command still runs, confined to the temporary folder and the other roots.
                _log.info("sandbox: a writable root stays read-only: %s", reason)
                continue
            if not _volume_keeps_access_lists(root):
                raise SandboxSetupError(f"{root} is on a volume without access control (FAT or exFAT), "
                                        "where this sandbox cannot limit writing")
            held.append(_hold_root(root, protected, _named_paths(root, cwd, policy), policy.deny_write))
        yield
    finally:
        for use, path in held:
            _touch(path)
            use.close()


# --- the process -----------------------------------------------------------

def _token_groups(token: c_void_p) -> list[bytes]:
    """The SIDs of a token that can grant access: the enabled groups that are not there to deny only."""
    api = _api()
    groups = _token_information(token, 2)  # TokenGroups: a count, then the entries at pointer alignment
    count = c_uint32.from_buffer(groups).value
    array = (_SidAndAttributes * count).from_buffer(groups, ctypes.sizeof(c_void_p))
    # SE_GROUP_ENABLED, and neither SE_GROUP_USE_FOR_DENY_ONLY nor SE_GROUP_INTEGRITY
    return [ctypes.string_at(item.sid, api.GetLengthSid(item.sid)) for item in array
            if item.attributes & 0x4 and not item.attributes & 0x30]


@functools.cache
def _runs_as_administrator() -> bool:
    """Whether this process has the rights of the administrators, which a sandboxed command never has."""
    with _own_token(0x8) as token:  # TOKEN_QUERY
        return _sid("S-1-5-32-544") in _token_groups(token)


def _sandbox_token() -> c_void_p:
    """A copy of this process's token at :data:`LEVEL`, without administrator rights, privileges and :data:`MARK`."""
    api, token = _api(), c_void_p()
    mark = ctypes.create_string_buffer(_sid(MARK), len(_sid(MARK)))
    disabled = _SidAndAttributes(ctypes.addressof(mark), 0)
    # ASSIGN_PRIMARY | DUPLICATE | QUERY | ADJUST_DEFAULT | ADJUST_SESSIONID
    with _own_token(0x1 | 0x2 | 0x8 | 0x80 | 0x100) as own:
        if mark.raw not in _token_groups(own):
            raise SandboxSetupError(f"the account of this process is not in the group {MARK} (This Organization)")
        # DISABLE_MAX_PRIVILEGE | LUA_TOKEN. Made from this process's own token, or
        # starting a process with it would need a privilege.
        if not api.CreateRestrictedToken(own, 0x1 | 0x4, 1, ctypes.byref(disabled), 0, None, 0, None,
                                         ctypes.byref(token)):
            raise _failed("the token of the sandbox could not be created")
    level = _sid(LEVEL)
    buffer = ctypes.create_string_buffer(level, len(level))
    label = _SidAndAttributes(ctypes.addressof(buffer), 0x20)  # SE_GROUP_INTEGRITY
    if not api.SetTokenInformation(token, 25, ctypes.byref(label), ctypes.sizeof(label) + len(level)):
        failure = _failed("the integrity level of the sandbox could not be set")
        api.CloseHandle(token)
        raise failure
    try:
        if _runs_as_administrator():
            _belongs_to_the_user(token)
    except BaseException:
        api.CloseHandle(token)
        raise
    return token


def _belongs_to_the_user(token: c_void_p) -> None:
    """What a command makes under ``token`` is the user's, as under a token without administrator rights.

    In a terminal of an administrator new files, pipes and processes belong to
    the administrators and are open to them alone. The command is none, so it
    could not open the pipe it had just made, and Python started no program.
    """
    api, account, descriptor = _api(), c_void_p(), c_void_p()
    user = ctypes.create_string_buffer(_user_sid())
    if not api.ConvertSidToStringSidW(user, ctypes.byref(account)):
        raise _failed("the name of the account could not be read")
    try:
        if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"D:(A;;GA;;;SY)(A;;GA;;;{ctypes.wstring_at(account.value)})", 1, ctypes.byref(descriptor), None):
            raise _failed("the access entries of the sandbox could not be made")
    finally:
        api.LocalFree(account)
    try:
        rights = c_void_p()
        api.GetSecurityDescriptorDacl(descriptor, ctypes.byref(c_int32()), ctypes.byref(rights), ctypes.byref(c_int32()))
        for kind, value in ((4, c_void_p(ctypes.addressof(user))), (6, rights)):  # TokenOwner, TokenDefaultDacl
            size = ctypes.sizeof(value) + (0 if kind == 4 else ctypes.c_uint16.from_address(rights.value + 2).value)
            if not api.SetTokenInformation(token, kind, ctypes.byref(value), size):
                raise _failed("the token of the sandbox could not be given to the user")
    finally:
        api.LocalFree(descriptor)


def _refuse_a_closed_folder(token: c_void_p, folder: str) -> None:
    """Without this, PowerShell starts in another folder and runs the command there.

    It does so too when a folder above cannot be looked at.
    """
    if not _runs_as_administrator():
        return  # The command may open what this process may.
    api = _api()
    above = [str(item) for item in Path(os.path.abspath(folder)).parents]
    if not api.ImpersonateLoggedOnUser(token):
        raise _failed("the rights of the sandbox could not be tried")
    try:
        closed = None
        # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES, and the latter alone for those above
        for path, wanted in ((folder, 0x81), *((item, 0x80) for item in above)):
            handle = _open(path, wanted)
            if handle is not None:
                api.CloseHandle(handle)
            elif ctypes.get_last_error() == _ACCESS_DENIED:  # type: ignore[attr-defined]
                closed = path
                break
    finally:
        if not api.RevertToSelf():
            os._exit(EXIT_NOT_STARTED)
    if closed is not None:
        raise SandboxSetupError(f"only administrators may open {closed}, and a sandboxed command is none; "
                                "use a folder that your account may open")


def _environment_block(env: dict[str, str]) -> ctypes.Array:
    items = sorted(((k, v) for k, v in env.items() if k and "\0" not in k + v), key=lambda item: item[0].upper())
    return ctypes.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in items) + "\0")


def run(args: str | list[str], *, cwd: str, env: dict[str, str],
        assign_job: Callable[[int], int]) -> int:
    """Run ``args`` with this process's standard streams and return its exit code.

    ``assign_job`` puts the suspended process into its Job Object.
    """
    api = _api()
    command_line = args if isinstance(args, str) else subprocess.list2cmdline(args)
    startup = _StartupInfo()
    startup.cb = ctypes.sizeof(startup)
    startup.flags = 0x100  # STARTF_USESTDHANDLES
    for name, number in (("stdin", 0xFFFFFFF6), ("stdout", 0xFFFFFFF5), ("stderr", 0xFFFFFFF4)):
        handle = api.GetStdHandle(number)
        if handle and handle != _INVALID_HANDLE:
            api.SetHandleInformation(handle, 0x1, 0x1)  # HANDLE_FLAG_INHERIT
        setattr(startup, name, handle)
    # The command shares this process's console, which has no window; without
    # one here Windows would open a window for it.
    console = api.GetConsoleProcessList((c_uint32 * 1)(), 1)
    flags = 0x4 | 0x400 | (0 if console else 0x08000000)  # SUSPENDED | UNICODE_ENVIRONMENT | NO_WINDOW
    token = _sandbox_token()
    try:
        _refuse_a_closed_folder(token, cwd)
        process = _start(token, command_line, flags, env, cwd, startup)
    finally:
        api.CloseHandle(token)
    job = 0
    try:
        try:
            job = assign_job(int(process.process))
            if api.ResumeThread(process.thread) == 0xFFFFFFFF:
                raise _failed("the command could not be started")
        except BaseException:
            api.TerminateProcess(process.process, 1)
            raise
        api.WaitForSingleObject(process.process, 0xFFFFFFFF)
        code = c_uint32()
        api.GetExitCodeProcess(process.process, ctypes.byref(code))
        return ctypes.c_int32(code.value).value
    finally:
        api.CloseHandle(process.thread)
        api.CloseHandle(process.process)
        if job:
            api.CloseHandle(job)  # Ends what the command left running.


def _start(token: c_void_p, command_line: str, flags: int, env: dict[str, str], cwd: str,
           startup: _StartupInfo) -> _ProcessInformation:
    process = _ProcessInformation()
    if not _api().CreateProcessAsUserW(
            token, None, ctypes.create_unicode_buffer(command_line), None, None, 1, flags,
            _environment_block(env), cwd, ctypes.byref(startup), ctypes.byref(process)):
        raise _failed("Windows did not start it")
    return process


@functools.cache
def unavailable_reason() -> str | None:
    """Why this computer cannot run a command in this sandbox, or None. Makes its token once."""
    if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
        return "it needs Windows"
    try:
        _api().CloseHandle(_sandbox_token())
    except (SandboxSetupError, AttributeError, OSError) as exc:
        return str(exc)
    return None


def _run_payload(payload: dict[str, Any], env: dict[str, str]) -> int:
    global _state_folder
    from openprogram.host._platform.terminal import powershell_invocation

    from . import policy_from_dict, repository_watch
    from .native_isolation import _win32_apply_job_object

    policy = policy_from_dict(payload["policy"])
    cwd, command, _state_folder = str(payload["cwd"]), payload["command"], str(payload["state"])
    temporary = temporary_folder()
    _own_folder(temporary)
    env = {name: value for name, value in env.items() if name.upper() not in {"TMP", "TEMP", "TMPDIR", PAYLOAD_ENV}}
    env.update({"TMP": temporary, "TEMP": temporary, "TMPDIR": temporary})
    args = command
    if isinstance(command, str):
        args, env = powershell_invocation(str(payload["shell"]), command, env)
    # Read where the owner's environment is; this process has the command's.
    quotas = payload.get("quotas") or {}

    def assign(process: int) -> int:
        return _win32_apply_job_object(process, max_processes=quotas.get("max_processes"),
                                       max_memory_bytes=quotas.get("max_memory_bytes"),
                                       max_cpu_seconds=quotas.get("max_cpu_seconds"))

    with (repository_watch.following(payload.get("watch")),
          hold_roots(cwd, policy, trash=str(payload.get("trash") or ""))):
        return run(args, cwd=cwd, env=env, assign_job=assign)


def main() -> int:
    """Run the command the environment describes; the process ``limit_writes`` starts.

    A command that cannot start in the sandbox does not run at all: the reason
    goes to standard error and the exit code is :data:`EXIT_NOT_STARTED`.
    """
    env = dict(os.environ)
    try:
        return _run_payload(json.loads(env[PAYLOAD_ENV]), env)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the command must not run outside
        reason = str(exc) if isinstance(exc, SandboxSetupError) else f"{type(exc).__name__}: {exc}"
        sys.stderr.buffer.write(f"{FAILURE_PREFIX}{reason}\n".encode("utf-8", "replace"))
        return EXIT_NOT_STARTED
