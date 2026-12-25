"""The programs on Windows that play sound or have opened a sound output.

Windows keeps an audio session for each process that opened an output, on
every output device (``IAudioSessionManager2``). A program plays through a
process of its own (a browser's audio service, the WebView2 of Teams), so each
session is traced to the program the user knows by name; recording that
program's process tree (``process_loopback_audio``) then has all it plays.
comtypes is imported only when the list is read.
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_int, c_void_p, wintypes
from dataclasses import dataclass
import re
from typing import Iterable, Mapping

ACTIVE = 1
#: A process that shows another program's page: its sound is that program's.
_HOSTED = frozenset({"msedgewebview2.exe"})
_ID = re.compile(r"(\d{1,10}):(\d{1,20})\Z")


@dataclass(frozen=True)
class Program:
    #: ``pid:start time``, so a number Windows gave to another process names nothing.
    id: str
    name: str
    #: It plays something now, rather than only having opened an output.
    playing: bool


def _sessions() -> list[tuple[int, bool]]:
    """``(process id, plays now)`` of every audio session, the system's own sounds left out."""
    import comtypes
    from comtypes import CLSCTX_ALL, COMMETHOD, GUID, HRESULT, IUnknown

    class IAudioSessionControl(IUnknown):
        _iid_ = GUID("{F4B1A599-7266-4319-A8CA-E70ACB11E8CD}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(c_int), "state")),
            *(COMMETHOD([], HRESULT, name) for name in (
                "GetDisplayName", "SetDisplayName", "GetIconPath", "SetIconPath", "GetGroupingParam",
                "SetGroupingParam", "RegisterAudioSessionNotification", "UnregisterAudioSessionNotification")),
        ]

    class IAudioSessionControl2(IAudioSessionControl):
        _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetSessionIdentifier"),
            COMMETHOD([], HRESULT, "GetSessionInstanceIdentifier"),
            COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(wintypes.DWORD), "pid")),
        ]

    class IAudioSessionEnumerator(IUnknown):
        _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_int), "count")),
            COMMETHOD([], HRESULT, "GetSession", (["in"], c_int, "index"),
                      (["out"], POINTER(POINTER(IAudioSessionControl)), "session")),
        ]

    class IAudioSessionManager2(IUnknown):
        _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetAudioSessionControl"),
            COMMETHOD([], HRESULT, "GetSimpleAudioVolume"),
            COMMETHOD([], HRESULT, "GetSessionEnumerator",
                      (["out"], POINTER(POINTER(IAudioSessionEnumerator)), "sessions")),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], wintypes.DWORD, "context"),
                      (["in"], c_void_p, "params"), (["out"], POINTER(POINTER(IUnknown)), "interface")),
        ]

    class IMMDeviceCollection(IUnknown):
        _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(wintypes.UINT), "count")),
            COMMETHOD([], HRESULT, "Item", (["in"], wintypes.UINT, "index"),
                      (["out"], POINTER(POINTER(IMMDevice)), "device")),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "flow"), (["in"], wintypes.DWORD, "states"),
                      (["out"], POINTER(POINTER(IMMDeviceCollection)), "devices")),
        ]

    found = []
    enumerator = comtypes.CoCreateInstance(GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), IMMDeviceEnumerator, CLSCTX_ALL)
    devices = enumerator.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
    for index in range(devices.GetCount()):
        try:
            manager = devices.Item(index).Activate(byref(IAudioSessionManager2._iid_), CLSCTX_ALL, None)
            sessions = manager.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
            count = sessions.GetCount()
        except comtypes.COMError:
            continue  # a device that was just unplugged
        for number in range(count):
            try:
                session = sessions.GetSession(number).QueryInterface(IAudioSessionControl2)
                pid, state = int(session.GetProcessId()), int(session.GetState())
            except comtypes.COMError:
                continue  # its program ended meanwhile
            if pid:
                found.append((pid, state == ACTIVE))
    return found


def _own_process(pid: int, processes: Mapping[int, tuple[int, str]]) -> int:
    """The process of the program that ``pid`` plays for: the first of its kind, above the ones it started."""
    seen = {pid}
    while pid in processes:
        parent, name = processes[pid]
        above = processes.get(parent)
        if above is None or parent in seen:
            break
        hosted = name.lower() in _HOSTED and above[1].lower() not in ("explorer.exe", "svchost.exe")
        if above[1].lower() != name.lower() and not hosted:
            break
        seen.add(parent)
        pid = parent
    return pid


def _image(pid: int) -> tuple[str, int]:
    """The path of a process's program and its start time, or ``("", 0)`` when it cannot be asked."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype, kernel.OpenProcess.argtypes = wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [POINTER(ctypes.c_uint64)] * 4
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return "", 0
    try:
        buffer, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        path = buffer.value if kernel.QueryFullProcessImageNameW(handle, 0, buffer, byref(size)) else ""
        started, ended, system, user = (ctypes.c_uint64(0) for _ in range(4))
        if not kernel.GetProcessTimes(handle, byref(started), byref(ended), byref(system), byref(user)) or ended.value:
            return "", 0
        return path, int(started.value)
    finally:
        kernel.CloseHandle(handle)


def _description(path: str) -> str:
    """The name a program's file gives itself ("Zoom Meetings"), or ``""``."""
    version = ctypes.WinDLL("version")
    size = version.GetFileVersionInfoSizeW(path, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(path, 0, size, data):
        return ""
    block, length = c_void_p(), wintypes.UINT(0)
    if not version.VerQueryValueW(data, "\\VarFileInfo\\Translation", byref(block), byref(length)) or length.value < 4:
        return ""
    language, page = ctypes.cast(block, POINTER(wintypes.WORD * 2)).contents
    if not version.VerQueryValueW(data, f"\\StringFileInfo\\{language:04x}{page:04x}\\FileDescription",
                                  byref(block), byref(length)) or not length.value:
        return ""
    return ctypes.wstring_at(block, length.value).split("\0")[0].strip()


def _named(sessions: Iterable[tuple[int, bool]], processes: Mapping[int, tuple[int, str]], image, describe) -> list[Program]:
    playing: dict[int, bool] = {}
    for pid, active in sessions:
        owner = _own_process(pid, processes)
        playing[owner] = playing.get(owner, False) or active
    programs = []
    for pid, active in playing.items():
        path, started = image(pid)
        if not started:
            continue
        file = re.split(r"[\\/]", path)[-1] or processes.get(pid, (0, ""))[1]
        name = (describe(path) if path else "") or re.sub(r"\.exe$", "", file, flags=re.I)
        if name:
            programs.append(Program(f"{pid}:{started}", name[:80], active))
    # Those that play first, since a call in progress is one of them.
    return sorted(programs, key=lambda item: (not item.playing, item.name.lower()))


def list_programs() -> list[Program]:
    """The programs whose sound can be recorded alone, those that play now first."""
    import sys

    from .processes import windows_processes

    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0  # COINIT_MULTITHREADED, which the import reads
    import comtypes

    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        initialized = True
    except OSError:
        initialized = False  # another part of the program initialized this thread in the other way, which serves too
    try:
        sessions = _sessions()
    finally:
        if initialized:
            comtypes.CoUninitialize()
    return _named(sessions, {pid: (parent, name) for pid, parent, name in windows_processes()}, _image, _description)


def running(program: str) -> int | None:
    """The process id of a :class:`Program`'s id while that process runs, else ``None``."""
    match = _ID.match(program or "")
    if match is None:
        return None
    pid, started = int(match[1]), int(match[2])
    return pid if started and _image(pid)[1] == started else None


def name_of(program: str) -> str:
    """The name of a running :class:`Program` by its id, or ``""``."""
    pid = running(program)
    if pid is None:
        return ""
    path = _image(pid)[0]
    return ((_description(path) if path else "") or re.sub(r"\.exe$", "", re.split(r"[\\/]", path)[-1], flags=re.I))[:80]


__all__ = ["Program", "list_programs", "name_of", "running"]
