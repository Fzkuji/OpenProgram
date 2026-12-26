"""Platform processes."""
from __future__ import annotations
import os as _os
import signal as _signal
import subprocess as _subprocess
import sys as _sys
from openprogram.host._platform import process_ownership


def _oem_codec() -> str:
    """Codec of the code page Windows console tools write to a pipe in."""

    return "oem"


def _windows_powershell(script: str, *, timeout: float = 5.0) -> str:
    """Run one read-only Windows CIM query and return UTF-8 output.

    Kept here because modern Windows no longer ships WMIC and product
    modules must not grow their own platform subprocesses.
    """

    import shutil

    executable = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if executable is None:
        return ""
    prefix = (
        "$ErrorActionPreference='Stop';"
        "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new();"
    )
    flags = getattr(_subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = _subprocess.run(
            [
                executable,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                prefix + script,
            ],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
    except (OSError, _subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def console_text(data: bytes | str | None) -> str:
    """Decode what a Windows console tool wrote to a pipe.

    netstat, schtasks and Windows PowerShell write in their console's code
    page. Started with ``no_window_creation_flags()`` they get a console of
    their own, whose code page is the OEM one (cp936 on a Chinese system).
    Python's text mode decodes with the ANSI code page, or strictly as UTF-8
    under ``-X utf8``, and a strict decode that fails loses the whole output.
    So callers capture bytes and decode here, never raising. Guessing UTF-8
    first is not safe: many two-byte cp936 characters are valid UTF-8.
    """

    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if _sys.platform == "win32":
        try:
            return data.decode(_oem_codec(), "replace")
        except LookupError:
            pass
    return data.decode("utf-8", "replace")


def kill_process_tree(pid: int) -> bool:
    """Force-kill ``pid`` and every descendant. Best-effort, non-raising.

    POSIX path requires the target was started with
    ``start_new_session=True`` (i.e. it leads its own process group).
    If it doesn't, we fall back to a single-process ``SIGKILL``.

    Returns True if at least one ``kill`` syscall succeeded, False if
    the process was already gone (or no permission to signal it).
    """
    if _sys.platform == "win32":
        try:
            res = _subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
                creationflags=process_ownership.no_window_creation_flags(),
            )
            return res.returncode == 0
        except (FileNotFoundError, _subprocess.TimeoutExpired, OSError):
            # taskkill missing (extremely old Windows / locked-down env)
            # — fall through to bare TerminateProcess via os.kill.
            pass
        try:
            _os.kill(pid, _signal.SIGTERM)  # maps to TerminateProcess
            return True
        except (ProcessLookupError, OSError):
            return False

    # POSIX.  Only signal a process group when the target actually leads a
    # group that is different from ours.  ``killpg(getpgid(pid), ...)`` is
    # unsafe as a generic fallback: an ordinary child inherits its caller's
    # process group, so that spelling would kill the caller (and potentially
    # its terminal) along with the child.  Callers that need tree semantics
    # launch the target with ``start_new_session=True``; every other target
    # gets the safe single-process fallback.
    try:
        pgid = _os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        return False
    try:
        own_pgid = _os.getpgrp()
    except (AttributeError, OSError):
        own_pgid = None
    try:
        if pgid == pid and pgid != own_pgid:
            _os.killpg(pgid, _signal.SIGKILL)
        else:
            _os.kill(pid, _signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def windows_processes(*names: str) -> list[tuple[int, int, str]]:
    """``(pid, parent pid, executable name)`` of the processes named one of
    ``names``, case aside; of every process when none is given.

    Read from a Toolhelp snapshot, whose names are Unicode: the text tasklist
    and Windows PowerShell print is in the console's code page, which cannot
    hold every user's paths. Raises ``OSError`` when the processes cannot be
    listed, so an empty list means that none runs.
    """
    import ctypes
    from ctypes import wintypes

    class _Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260),
        ]

    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    except AttributeError:
        raise OSError("the process list is read from the Windows API") from None
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for read in (kernel.Process32FirstW, kernel.Process32NextW):
        read.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Entry)]
        read.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    wanted = {name.lower() for name in names}
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    found = []
    try:
        entry = _Entry()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        more = True
        while more:
            pid = int(entry.th32ProcessID)
            if pid and (not wanted or entry.szExeFile.lower() in wanted):  # 0 is the idle process
                found.append((pid, int(entry.th32ParentProcessID), entry.szExeFile))
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def _windows_command_line(pid: int) -> str | None:
    """Read a process's command line through the kernel, or None.

    Asks NtQueryInformationProcess for ProcessCommandLineInformation (class
    60, Windows 8.1 and later) on a limited-query handle. A PowerShell CIM
    query needs a new PowerShell each time, which on a freshly installed or
    busy machine takes longer than its timeout and answers nothing; that
    made ``worker stop`` report a running worker as not running. None means
    the kernel could not answer (no such process, no access, older Windows)
    and the caller falls back to CIM.
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
    except (AttributeError, OSError):
        return None

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    query = ntdll.NtQueryInformationProcess
    query.argtypes = [
        wintypes.HANDLE, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    query.restype = ctypes.c_long
    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        size = ctypes.c_ulong(0)
        query(handle, 60, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if query(handle, 60, buffer, size.value, ctypes.byref(size)) < 0:
            return None
        text = _UnicodeString.from_buffer(buffer)
        if not text.Buffer or not text.Length:
            return ""
        return ctypes.wstring_at(text.Buffer, text.Length // 2)
    finally:
        kernel.CloseHandle(handle)


def process_command_line(pid: int) -> str:
    """Best-effort command line query for one process on this host."""

    if pid <= 0:
        return ""
    if _sys.platform == "win32":
        native = _windows_command_line(int(pid))
        if native is not None:
            return native.strip()
        output = _windows_powershell(
            "$p=Get-CimInstance Win32_Process -Filter \"ProcessId = "
            f"{int(pid)}\";if($null -ne $p){{[Console]::Out.Write($p.CommandLine)}}"
        )
        return output.strip()
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as stream:
            return (
                stream.read()
                .replace(b"\x00", b" ")
                .decode("utf-8", "replace")
                .strip()
            )
    except OSError:
        if _sys.platform.startswith("linux"):
            return ""  # gone or not ours; ps would read the same /proc
    try:
        result = _subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        return result.stdout.strip()
    except (OSError, _subprocess.TimeoutExpired):
        return ""


def process_table() -> list[tuple[int, int, str]]:
    """``(pid, parent pid, command line)`` of every process that can be read."""
    if _sys.platform.startswith("linux"):
        rows = []
        for name in _os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as stream:
                    parent = int(stream.read().rsplit(")", 1)[-1].split()[1])
            except (OSError, IndexError, ValueError):
                continue  # it ended since the listing
            rows.append((int(name), parent, process_command_line(int(name))))
        return rows
    if _sys.platform == "win32":
        output = _windows_powershell(
            'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId) $($_.CommandLine)" }',
            timeout=20)
    else:
        try:
            output = _subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], check=False,
                                     capture_output=True, encoding="utf-8", errors="replace", timeout=10).stdout
        except (OSError, _subprocess.SubprocessError):
            return []
    rows = []
    for line in output.splitlines():
        fields = line.split(None, 2)
        if len(fields) > 1 and fields[0].isdigit() and fields[1].isdigit():
            rows.append((int(fields[0]), int(fields[1]), fields[2] if len(fields) > 2 else ""))
    return rows


def _windows_listeners() -> list[tuple[int, int]]:
    """``(port, pid)`` of every TCP port that takes IPv4 connections on this Windows computer."""
    try:
        result = _subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            check=False,
            capture_output=True,
            timeout=3,
            creationflags=process_ownership.no_window_creation_flags(),
        )
    except (OSError, _subprocess.TimeoutExpired):
        return []
    found = []
    for line in console_text(result.stdout).splitlines():
        parts = line.split()
        # A listening socket has no foreign address. Windows translates the
        # word in the state column.
        if len(parts) < 5 or parts[2] not in ("0.0.0.0:0", "[::]:0"):
            continue
        port = parts[1].rpartition(":")[2]
        if port.isdigit() and parts[-1].isdigit():
            found.append((int(port), int(parts[-1])))
    return found


def windows_listening_programs() -> list[tuple[int, str]]:
    """``(port, program name)`` of the TCP ports programs of the signed-in users listen on.

    Windows' own services run in session 0. Their ports are left out, as
    ``lsof`` leaves out those of other users. ``OSError`` when the processes
    cannot be listed.
    """
    import ctypes
    from ctypes import wintypes

    listeners = _windows_listeners()
    names = {pid: name for pid, _parent, name in windows_processes()} if listeners else {}
    session_of = ctypes.WinDLL("kernel32").ProcessIdToSessionId
    session_of.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    session_of.restype = wintypes.BOOL

    def session(pid: int) -> int:
        number = wintypes.DWORD()
        return number.value if session_of(pid, ctypes.byref(number)) else 0

    services_too = session(_os.getpid()) == 0  # started by a service itself, such as an SSH server
    return [(port, _os.path.splitext(names[pid])[0]) for port, pid in listeners
            if pid in names and (services_too or session(pid) != 0)]


def pids_on_port(port: int) -> list[int]:
    """Return PIDs listening on one TCP port, or an empty list on error."""

    if _sys.platform == "win32":
        return [pid for listening, pid in _windows_listeners() if listening == port]

    try:
        result = _subprocess.run(
            ["lsof", f"-iTCP:{port}", "-sTCP:LISTEN", "-nP", "-Fp"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, _subprocess.TimeoutExpired):
        result = None
    if result is not None:
        found = {
            int(line[1:])
            for line in result.stdout.splitlines()
            if line.startswith("p") and line[1:].isdigit()
        }
        if found:
            return sorted(found)

    # ``lsof`` is not part of many minimal Linux images (including the
    # distributions people commonly use for a packaged runtime).  The kernel
    # already exposes the authoritative socket table, so fall back to mapping
    # LISTEN socket inodes from /proc/net/tcp{,6} to /proc/<pid>/fd links.
    # Permission-denied processes are skipped; diagnostics remain best-effort.
    if _sys.platform.startswith("linux"):
        return _linux_proc_pids_on_port(port)
    return []


def _linux_listening_socket_inodes(
    port: int,
    *,
    proc_root: str = "/proc",
) -> set[str]:
    """Return Linux TCP LISTEN socket inodes for ``port`` from procfs."""

    if not 0 <= int(port) <= 65535:
        return set()
    inodes: set[str] = set()
    for table in ("tcp", "tcp6"):
        path = _os.path.join(proc_root, "net", table)
        try:
            with open(path, encoding="ascii", errors="replace") as stream:
                rows = stream.readlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            # linux/net/tcp exposes: sl, local_address, rem_address, st,
            # ..., inode.  0A is TCP_LISTEN and inode is column 10.
            if len(fields) < 10 or fields[3].upper() != "0A":
                continue
            try:
                local_port = int(fields[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            inode = fields[9]
            if local_port == int(port) and inode.isdigit() and inode != "0":
                inodes.add(inode)
    return inodes


def _linux_proc_pids_on_port(
    port: int,
    *,
    proc_root: str = "/proc",
) -> list[int]:
    """Map Linux procfs socket inodes to owning process IDs."""

    import glob

    inodes = _linux_listening_socket_inodes(port, proc_root=proc_root)
    if not inodes:
        return []
    owners: set[int] = set()
    pattern = _os.path.join(proc_root, "[0-9]*", "fd", "*")
    for descriptor in glob.iglob(pattern):
        try:
            target = _os.readlink(descriptor)
        except OSError:
            continue
        if not target.startswith("socket:[") or not target.endswith("]"):
            continue
        if target[8:-1] not in inodes:
            continue
        pid_text = _os.path.basename(
            _os.path.dirname(_os.path.dirname(descriptor))
        )
        try:
            owners.add(int(pid_text))
        except ValueError:
            continue
    return sorted(owners)


def process_start_token(pid: int) -> str | None:
    """Return a creation-time identity, independent of executable spelling.

    It is the kernel's own number, so it reads the same under every time zone
    and language. Compare a recorded one with :func:`same_start`, which also
    knows the forms earlier versions recorded. ``None``: the process is gone,
    or its start cannot be read; :func:`process_started_as` tells the two apart.
    A process that ended has none on Windows, where its PID stays readable
    while any program still holds a handle to it.
    """
    if pid <= 0:
        return None
    if _sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
                return None  # 259 is STILL_ACTIVE
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                return None
            created = times[0]
            return f"win:{(created.dwHighDateTime << 32) | created.dwLowDateTime}"
        finally:
            kernel.CloseHandle(handle)
    if _sys.platform.startswith("linux"):
        from pathlib import Path
        try:
            # comm may contain spaces and parentheses; fields begin after its last ')'.
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[-1].split()
            return f"proc:{fields[19]}"
        except (OSError, IndexError, UnicodeError):
            return None
    if _sys.platform == "darwin":
        record = _darwin_process(pid)
        # Its first member, extern_proc, begins with p_starttime: a 64-bit
        # count of seconds and a 32-bit one of microseconds.
        if record is None or not (seconds := int.from_bytes(record[:8], "little")):
            return None
        return f"darwin:{seconds}.{int.from_bytes(record[8:12], 'little'):06d}"
    try:
        result = _subprocess.run(["ps", "-p", str(pid), "-o", "lstart="],
                                 capture_output=True, text=True, timeout=1, check=False)
        value = result.stdout.strip()
        return f"ps:{value}" if result.returncode == 0 and value else None
    except (OSError, _subprocess.SubprocessError):
        return None


_PS_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _token_seconds(token: str) -> int | None:
    """The start a token names, in whole seconds since the epoch."""
    kind, _, value = token.partition(":")
    try:
        if kind == "darwin":
            return int(value.split(".")[0])
        if kind == "proc":
            with open("/proc/stat", encoding="ascii") as lines:
                boot = next(int(line.split()[1]) for line in lines if line.startswith("btime "))
            return boot + int(value.split(":")[0]) // _os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, StopIteration):
        pass
    return None


def _ps_text_names(text: str, seconds: int) -> bool:
    """Whether ``text``, the start ``ps -o lstart=`` printed, can be ``seconds``.

    The time zone and the language it was printed in are not known. Zones
    differ from UTC by whole quarters of an hour, from 12 hours behind to 14
    ahead; another process agrees with that about once in 300 times.
    """
    import calendar
    import re

    clock = re.search(r"(\d{1,2}):(\d\d):(\d\d)", text)
    if clock is None:
        return False
    of_day = [int(part) for part in clock.groups()]
    date = re.search(rf"({'|'.join(_PS_MONTHS)}) +(\d+) .* (\d{{4}})$", text)
    if date is not None:
        month, day, year = _PS_MONTHS.index(date[1]) + 1, int(date[2]), int(date[3])
        offset = calendar.timegm((year, month, day, *of_day)) - seconds
        if not -12 * 3600 - 1 <= offset <= 14 * 3600 + 1:
            return False
    else:
        offset = of_day[0] * 3600 + of_day[1] * 60 + of_day[2] - seconds
    # One second of room: Linux derived the text from a boot time it adjusts.
    return (offset + 1) % 900 <= 2


def process_identity(pid: int | None) -> str | None:
    """Read birth identity only; recorded PIDs are never used to send signals.

    Compare it with :func:`same_start`: records written
    by earlier versions hold the text ``ps`` printed instead.
    """
    if not pid:
        return None
    token = process_start_token(pid)
    if token and _sys.platform.startswith("linux"):
        # Linux counts from the computer's start, and a record outlives that.
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as boot:
                return f"{token}:{boot.read().strip()}"
        except OSError:
            pass
    return token


def same_start(recorded: str | None, current: str | None) -> bool:
    """Whether a recorded start token and one read now name the same start.

    macOS tokens were once ``ps:`` and the text ``ps`` printed, and a command's
    supervisor was recorded by that text alone on macOS and Linux.
    """
    if not recorded or not current:
        return False
    if recorded == current:
        return True
    if is_start_token(recorded):
        return False
    seconds = _token_seconds(current)
    return seconds is not None and _ps_text_names(recorded.removeprefix("ps:"), seconds)


def is_start_token(recorded: str | None) -> bool:
    """Whether ``recorded`` is the kernel's number, so that another one is another process."""
    return bool(recorded) and recorded.startswith(("win:", "proc:", "darwin:"))


def process_started_as(pid: int, recorded: str | None, identify=None) -> bool | None:
    """Whether process ``pid`` is the one ``recorded`` names.

    ``None`` when that cannot be read now: it is no sign that the process
    ended, except where Windows refuses it (:func:`_refused`). ``identify``
    reads the token where it is not the default one.
    """
    try:
        current = (identify or process_start_token)(pid)
    except Exception:  # noqa: BLE001 - unreadable, whatever the reason
        current = None
    if current is None:
        return None if process_alive(pid) and not _refused(pid) else False
    return same_start(recorded, current)


def _refused(pid: int) -> bool:
    """Whether Windows refuses this account even the start of ``pid``.

    It never does for a process of the same account, and only those are
    recorded: a service took over the PID, and it can run until the next
    start of the computer.
    """
    if _sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if handle:
        kernel.CloseHandle(handle)
        return False
    return ctypes.get_last_error() == 5


def resident_bytes(pid: int | None = None) -> int | None:
    """Physical memory process ``pid`` (this one by default) has now; None when it cannot be read.

    One system call or one read of /proc, so a loop may ask often.
    """
    pid = _os.getpid() if pid is None else pid
    if pid <= 0:
        return None
    try:
        if _sys.platform == "win32":
            return _windows_resident_bytes(pid)
        if _sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/statm", encoding="ascii") as stream:
                return int(stream.read().split()[1]) * _os.sysconf("SC_PAGE_SIZE")
        import ctypes

        # proc_pidinfo(pid, PROC_PIDTASKINFO) fills a proc_taskinfo, 96 bytes
        # that begin with the virtual and the resident size.
        record = (ctypes.c_uint64 * 12)()
        size = ctypes.sizeof(record)
        filled = ctypes.CDLL(None).proc_pidinfo(
            ctypes.c_int(pid), ctypes.c_int(4), ctypes.c_uint64(0), record, ctypes.c_int(size))
        return int(record[1]) if filled == size else None
    except (OSError, AttributeError, IndexError, ValueError):
        return None


def _windows_resident_bytes(pid: int) -> int | None:
    import ctypes
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
    kernel.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return int(counters.WorkingSetSize)
    finally:
        kernel.CloseHandle(handle)


def physical_memory() -> tuple[int, int] | None:
    """This computer's memory and what of it is free, in bytes; None when it does not say.

    Free is what a program can have without another one being swapped out.
    """
    try:
        if _sys.platform == "win32":
            import ctypes

            # A MEMORYSTATUSEX: its own size, then from the second field on all memory and what is free.
            status = (ctypes.c_uint64 * 8)(64)
            if not ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(status):
                return None
            return int(status[1]), int(status[2])
        if _sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="ascii") as lines:
                sizes = {name: size for name, size in (line.split(":") for line in lines)}
            return int(sizes["MemTotal"].split()[0]) * 1024, int(sizes["MemAvailable"].split()[0]) * 1024
        shown = _subprocess.check_output(["vm_stat"], text=True, timeout=5)
        page = int(shown.split("page size of", 1)[1].split()[0])
        pages = dict(line.split(":", 1) for line in shown.splitlines() if ":" in line)
        free = sum(int(pages[name].strip().rstrip(".")) for name in ("Pages free", "Pages inactive"))
        return _os.sysconf("SC_PHYS_PAGES") * _os.sysconf("SC_PAGE_SIZE"), free * page
    except (OSError, AttributeError, LookupError, ValueError, _subprocess.SubprocessError):
        return None


def memory_is_short() -> bool:
    """Whether less than a tenth of this computer's memory is free, and less than 2 GB."""
    memory = physical_memory()
    return memory is not None and memory[1] < min(memory[0] / 10, 2 * 1024 ** 3)


def computer_started_at() -> float | None:
    """When this computer last started, in seconds since the epoch; None when it does not say."""
    import time

    try:
        if _sys.platform == "win32":
            import ctypes

            ticks = ctypes.WinDLL("kernel32").GetTickCount64
            ticks.restype = ctypes.c_ulonglong
            return time.time() - ticks() / 1000
        if _sys.platform.startswith("linux"):
            with open("/proc/stat", encoding="ascii") as lines:
                return float(next(line.split()[1] for line in lines if line.startswith("btime ")))
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        started = (ctypes.c_int64 * 2)()  # A timeval: seconds, then microseconds.
        size = ctypes.c_size_t(ctypes.sizeof(started))
        if libc.sysctlbyname(b"kern.boottime", started, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
            return None
        return float(started[0]) or None
    except (OSError, ValueError, StopIteration, AttributeError):
        return None


def _darwin_process(pid: int) -> bytes | None:
    """The kernel's ``kinfo_proc`` of ``pid``; ``None`` when there is none or it cannot be read."""
    import ctypes

    # sysctl(CTL_KERN, KERN_PROC, KERN_PROC_PID, pid)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)
    record = ctypes.create_string_buffer(1024)
    size = ctypes.c_size_t(len(record))
    try:
        failed = ctypes.CDLL(None).sysctl(mib, 4, record, ctypes.byref(size), None, ctypes.c_size_t(0))
    except (OSError, AttributeError):
        return None
    return record.raw[:size.value] if failed == 0 and size.value > 40 else None


def _darwin_zombie(pid: int) -> bool:
    """Whether ``pid`` ended and only waits for its parent to read how."""
    record = _darwin_process(pid)
    return record is not None and record[36] == 5  # p_stat, where SZOMB is 5


def parent_ended(parent_pid: int) -> bool:
    """Whether the process that started this one has ended.

    ``parent_pid`` is what ``os.getppid()`` answered while it ran. Another
    process adopts an orphan on POSIX, so the answer changes; Windows keeps
    answering the PID of a process that is gone.
    """
    if _sys.platform != "win32":
        return _os.getppid() != parent_pid
    import multiprocessing

    parent = multiprocessing.parent_process()
    if parent is not None:
        return not parent.is_alive()  # By the handle it was given: a PID can be reused.
    return not process_alive(parent_pid)


def process_alive(pid: int) -> bool:
    """Probe without signalling: Windows kill(pid, 0) can terminate a process.

    A process that ended is not alive while its parent has yet to reap it.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if _sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied is not evidence of exit.
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True  # Conservatively retain an owner on query failure.
            return code.value == 259
        finally:
            kernel.CloseHandle(handle)
    if _sys.platform.startswith("linux"):
        from pathlib import Path
        try:
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[-1].split()
            if fields and fields[0] == "Z":
                return False
        except OSError:
            pass  # Fall through to the conventional POSIX existence probe.
    try:
        _os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return not (_sys.platform == "darwin" and _darwin_zombie(pid))
