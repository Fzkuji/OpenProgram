"""Platform process ownership."""
from __future__ import annotations
import functools as _functools
import os as _os
import signal as _signal
import subprocess as _subprocess
import sys as _sys


def no_window_creation_flags() -> int:
    """Flags for background subprocesses that must not flash a console."""

    if _sys.platform != "win32":
        return 0
    return int(getattr(_subprocess, "CREATE_NO_WINDOW", 0))


def low_priority_creation_flags(*, idle: bool = False) -> int:
    """Windows creation flags that start a windowless process below normal priority.

    ``idle`` gives it processor time only when nothing else wants any. For
    Windows only: POSIX lowers a process that has started (:func:`lower_priority`).
    """
    name, value = ("IDLE_PRIORITY_CLASS", 0x00000040) if idle else ("BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
    return int(getattr(_subprocess, name, value)) | int(getattr(_subprocess, "CREATE_NO_WINDOW", 0))


def lower_priority(process: _subprocess.Popen, nice: int) -> None:
    """Put a started POSIX process ``nice`` steps below this one; Windows sets its class at creation.

    Relative, because this process can itself run at low priority: a plain
    ``nice`` would then be a raise, which the system refuses, and the child
    would compete with its parent as an equal. The system caps the result.
    """
    if _os.name == "nt":
        return
    try:
        _os.setpriority(_os.PRIO_PROCESS, process.pid, _os.getpriority(_os.PRIO_PROCESS, 0) + nice)
    except (OSError, AttributeError):
        pass  # it ended already


def process_tree_popen_kwargs() -> dict[str, object]:
    """Creation options for a child that may need whole-tree termination.

    POSIX tree termination is only safe when the child leads its own session;
    otherwise a shell inherits the caller's process group and ``killpg`` could
    terminate OpenProgram itself.  Windows ``taskkill /T`` discovers descendants
    by PID, while ``CREATE_NEW_PROCESS_GROUP`` keeps console control events from
    leaking between the child command and the interactive parent.
    """

    if _sys.platform == "win32":
        flags = no_window_creation_flags()
        flags |= int(getattr(_subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        return {"creationflags": flags}
    return {"start_new_session": True}


def end_descendants_with_this_process() -> None:
    """Have Windows end every process this one starts from now on, however far
    down, when this one ends, killed or not.

    For a helper process whose only work is the program it runs. The helper
    puts itself in a kill-on-close job, whose one handle it holds until it
    ends. On POSIX, where the program leads its own session, this does nothing.
    """
    if _sys.platform != "win32":
        return
    from types import SimpleNamespace

    job_handle = _windows_create_kill_on_close_job()
    try:
        # -1 is the handle GetCurrentProcess returns.
        _windows_assign_process_to_job(job_handle, SimpleNamespace(_handle=-1))
    except BaseException:
        _windows_close_handle(job_handle)
        raise


class ProcessTreeOwner:
    """Own one subprocess tree independently of its original leader.

    A process PID is not a durable tree handle.  A shell can start a
    background child and exit while that child still owns one of our capture
    pipes; by the time ``communicate()`` times out, ``taskkill /T /PID`` (and
    ``getpgid(pid)`` on POSIX) can no longer find the descendants through the
    dead shell.

    POSIX solves this by creating a session and retaining its process-group
    id.  Windows needs a kernel Job Object.  The process is created suspended,
    assigned to a kill-on-close job, and only then resumed, so there is no
    startup race in which it can spawn an unowned descendant.

    Call :meth:`release` after normal completion to let deliberately detached
    descendants keep running.  Call :meth:`terminate` on timeout or failure to
    force-kill everything still owned by the tree.

    ``process_memory_bytes`` is the most memory each process of the tree may
    commit on Windows; an allocation beyond it fails in that process. The limit
    holds for as long as the process runs, also after :meth:`release`. ``0``
    sets none. On POSIX the child sets its own limit (``RLIMIT_AS``).

    ``share_console`` runs the tree in this process's console on Windows, in
    place of a hidden one of its own: it can prompt there, and Ctrl+C reaches it.
    """

    def __init__(self, *, process_memory_bytes: int = 0, share_console: bool = False) -> None:
        self._process_memory = max(0, int(process_memory_bytes))
        self._share_console = share_console
        self._pgid: int | None = None
        self._job_handle: int | None = None
        self._started = False
        self._finished = False

    def __del__(self) -> None:
        # Ownership is intentionally fail-closed: an exception between spawn
        # and the caller's explicit release must not strand a child tree.  At
        # interpreter shutdown module globals may already be cleared, hence
        # the broad guard in this last-resort path only.
        try:
            self.terminate()
        except BaseException:
            import logging     # not at the top: a supervisor loads no more than it needs

            logging.getLogger(__name__).debug("process tree release in __del__ failed", exc_info=True)

    def popen(self, *args, **kwargs) -> _subprocess.Popen:
        """Start and take ownership of one process tree."""

        if self._started:
            raise RuntimeError("a ProcessTreeOwner can only start one process")
        self._started = True
        if _sys.platform == "win32":
            return self._popen_windows(*args, **kwargs)

        if "start_new_session" in kwargs:
            raise TypeError(
                "ProcessTreeOwner controls the start_new_session option"
            )
        proc = _subprocess.Popen(*args, start_new_session=True, **kwargs)
        # start_new_session makes the initial PID the new PGID.  Retain that
        # value instead of asking getpgid(pid) during cleanup: the leader may
        # already be a reaped shell while background members still exist.
        self._pgid = proc.pid
        return proc

    def _popen_windows(self, *args, **kwargs) -> _subprocess.Popen:
        if "creationflags" in kwargs:
            creationflags = int(kwargs.pop("creationflags"))
        else:
            creationflags = 0
        if not self._share_console:
            creationflags |= no_window_creation_flags()
            creationflags |= int(
                getattr(_subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        creationflags |= int(getattr(_subprocess, "CREATE_SUSPENDED", 0x00000004))

        job_handle = _windows_create_kill_on_close_job(self._process_memory)
        proc: _subprocess.Popen | None = None
        assigned = False
        try:
            proc = _subprocess.Popen(
                *args,
                creationflags=creationflags,
                **kwargs,
            )
            _windows_assign_process_to_job(job_handle, proc)
            assigned = True
            _windows_resume_process(proc.pid)
        except BaseException:
            # A CREATE_SUSPENDED process has not had an opportunity to spawn
            # children.  If assignment succeeded, closing the kill-on-close
            # job is the most reliable cleanup; otherwise terminate the one
            # suspended process directly.
            if assigned:
                _windows_terminate_and_close_job(job_handle)
            else:
                _windows_close_handle(job_handle)
                if proc is not None:
                    kill = getattr(proc, "kill", None)
                    try:
                        if kill is not None:
                            kill()
                    except OSError:
                        pass
            if proc is not None:
                wait = getattr(proc, "wait", None)
                try:
                    if wait is not None:
                        wait(timeout=2)
                except (OSError, _subprocess.TimeoutExpired):
                    pass
                for name in ("stdin", "stdout", "stderr"):
                    stream = getattr(proc, name, None)
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            raise

        self._job_handle = job_handle
        return proc

    def adopt(self, process_handle: int) -> None:
        """Take ownership of a Windows process that is still suspended; its creator resumes it.

        If this raises, the process is in no job and is the creator's to end.
        """
        if _sys.platform != "win32":
            raise RuntimeError("only a Windows Job Object owns a process it did not start")
        if self._started:
            raise RuntimeError("a ProcessTreeOwner can only start one process")
        self._started = True
        from types import SimpleNamespace

        job_handle = _windows_create_kill_on_close_job(self._process_memory)
        try:
            _windows_assign_process_to_job(job_handle, SimpleNamespace(_handle=process_handle))
        except BaseException:
            _windows_close_handle(job_handle)
            raise
        self._job_handle = job_handle

    async def create_subprocess_exec(self, *args, **kwargs):
        """``asyncio.create_subprocess_exec`` for one process tree, on Windows.

        The process is suspended until it is in the job, so nothing it
        starts can stay outside.
        """
        if _sys.platform != "win32":
            raise RuntimeError("only a Windows Job Object owns an asyncio process")
        if self._started:
            raise RuntimeError("a ProcessTreeOwner can only start one process")
        self._started = True
        import asyncio

        creationflags = (int(kwargs.pop("creationflags", 0)) | no_window_creation_flags()
                         | int(getattr(_subprocess, "CREATE_SUSPENDED", 0x00000004)))
        job_handle = _windows_create_kill_on_close_job(self._process_memory)
        try:
            proc = await asyncio.create_subprocess_exec(*args, creationflags=creationflags, **kwargs)
            try:
                _windows_assign_process_to_job(job_handle, proc._transport.get_extra_info("subprocess"))
                _windows_resume_process(proc.pid)
            except BaseException:
                proc.kill()
                raise
        except BaseException:
            _windows_terminate_and_close_job(job_handle)
            raise
        self._job_handle = job_handle
        return proc

    def active_process_count(self) -> int:
        """Read the Windows kernel-owned membership, even after the leader exits."""
        if _sys.platform != "win32" or self._job_handle is None:
            raise RuntimeError("an active Windows Job Object is required")
        return _windows_job_active_processes(self._job_handle)

    def console_members(self, leader, *, output_open: bool) -> tuple[int, int, float | None]:
        """Who is left of the Windows job once ``leader`` exited:
        ``(attached, detached, look_again)``.

        A process attached to the leader's console is one of the command's
        own, as a member of the process group is on POSIX: a shell's
        background child counts, whatever it writes to. One with no console
        (``DETACHED_PROCESS``, a GUI program) or with a console of its own
        chose to run apart, as a process with its own session does on POSIX.
        One with its own console still counts as attached while the
        command's output is open (``output_open``), because it may be
        writing there.

        A new process connects to its console a moment after it is created.
        One younger than :data:`_CONSOLE_CONNECT_SECONDS` therefore counts as
        attached, and ``look_again`` is how long until that no longer holds.
        """
        if _sys.platform != "win32" or self._job_handle is None:
            raise RuntimeError("an active Windows Job Object is required")
        own = _windows_console_link(int(getattr(leader, "_handle")))
        links = {pid: _windows_member_console(pid)
                 for pid in _windows_job_process_ids(self._job_handle)}
        # A console's host process (conhost.exe) is in the job too; it ends
        # with the last process attached to that console.
        hosts = {link & ~3 for link, _age in links.values() if link is not None and link & 1}
        if own is not None:
            hosts.add(own & ~3)
        attached = detached = 0
        look_again: float | None = None
        for pid, (link, age) in links.items():
            if pid in hosts or age is None:
                continue
            if own is None or not own & 1 or link is None or link == own:
                attached += 1
            elif age < _CONSOLE_CONNECT_SECONDS:
                attached += 1
                look_again = max(look_again or 0.0, _CONSOLE_CONNECT_SECONDS - age)
            elif output_open and link & 1 and link & ~3:
                attached += 1
            else:
                detached += 1
        return attached, detached, look_again

    def watch_members(self, wake):
        """Call ``wake()`` each time a member of the Windows job starts or
        ends, until the returned stop is called.

        The job posts its notifications to an I/O completion port; one
        thread blocks on the port and calls ``wake`` for each, so the owner
        reads :meth:`active_process_count` when it changes instead of on a
        timer.
        """
        if _sys.platform != "win32" or self._job_handle is None:
            raise RuntimeError("an active Windows Job Object is required")
        import threading

        port = _windows_job_completion_port(self._job_handle)

        def follow() -> None:
            while _windows_next_job_message(port) == _JOB_KEY:
                wake()

        thread = threading.Thread(target=follow, name="job-members", daemon=True)
        thread.start()

        def stop() -> None:
            _windows_post_job_message(port, _STOP_KEY)
            thread.join(timeout=1)
            if not thread.is_alive():
                _windows_close_handle(port)

        return stop

    def terminate_members(self) -> None:
        """Terminate Windows members while retaining the handle for exit proof."""
        if _sys.platform != "win32" or self._job_handle is None:
            raise RuntimeError("an active Windows Job Object is required")
        import ctypes
        kernel32, _, _ = _windows_job_api()
        if not kernel32.TerminateJobObject(self._job_handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def terminate(self) -> bool:
        """Force-kill the owned tree.  Best-effort and idempotent."""

        if self._finished:
            return False
        self._finished = True
        if _sys.platform == "win32":
            job_handle, self._job_handle = self._job_handle, None
            if job_handle is None:
                return False
            return _windows_terminate_and_close_job(job_handle)

        pgid, self._pgid = self._pgid, None
        if pgid is None:
            return False
        try:
            _os.killpg(pgid, _signal.SIGKILL)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def release(self) -> None:
        """Release a normally completed tree without killing descendants."""

        if self._finished:
            return
        self._finished = True
        if _sys.platform == "win32":
            job_handle, self._job_handle = self._job_handle, None
            if job_handle is not None:
                _windows_release_job(job_handle, self._process_memory)
        else:
            self._pgid = None


#: How long a wait on Windows may keep Python from raising KeyboardInterrupt.
_INTERRUPT_SECONDS = 0.2


def run_with_deadline(args, *, timeout, input=None, check=False, terminal=False,
                      **popen) -> _subprocess.CompletedProcess:
    """``subprocess.run`` with captured output, whose timeout also holds on Windows.

    Windows has no way to stop reading a pipe a descendant still holds, and
    many programs are launchers whose real program is their child: Git Bash's
    ``bash.exe``, Git for Windows' ``cmd\\git.exe``, every ``.cmd`` file.
    ``subprocess.run`` ends only the launcher there and then waits for the
    pipe, as long as the command itself runs; writing ``input`` to a command
    that does not read it waits as well. The process is therefore owned as a
    tree on Windows, and the timeout ends all of it.

    ``popen`` takes the options of ``subprocess.run``; ``stdout`` and
    ``stderr`` replace the pipe of that stream. On Windows the command opens
    no console window, its stdin is empty unless ``input`` or ``stdin`` is
    given, and text ``input`` keeps its line endings.

    ``terminal`` runs the command in the terminal this process has, where the
    user can answer its prompts, such as the one for the passphrase of an SSH
    key. On POSIX a command always runs there. On Windows any other command
    has a console nobody sees, so git and ssh are told not to prompt there.
    Without ``terminal`` no credential manager opens a sign-in window either.

    A git command that only reads takes no lock, and one that is ended leaves
    no lock file behind: on POSIX it gets a moment to delete its own.
    """
    import time
    from openprogram.host._platform.git_locks import (
        NO_SIGN_IN_WINDOW, READ_WITHOUT_LOCKS, is_git, let_git_end, remove_locks_left_by)

    popen = {"stdout": _subprocess.PIPE, "stderr": _subprocess.PIPE, **popen}
    env = popen["env"] = {**(_os.environ if popen.get("env") is None else popen["env"]), **READ_WITHOUT_LOCKS}
    if not terminal:
        env.update(NO_SIGN_IN_WINDOW)
    if _sys.platform != "win32":
        if not is_git(args):
            return _subprocess.run(args, input=input, timeout=timeout, check=check, **popen)
        if input is not None:
            popen["stdin"] = _subprocess.PIPE
        with _subprocess.Popen(args, **popen) as proc:
            try:
                stdout, stderr = proc.communicate(input, timeout=timeout)
            except BaseException:
                let_git_end(proc)
                proc.kill()
                raise
        done = _subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
        if check:
            done.check_returncode()
        return done
    started = time.time()
    if not terminal:
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        # ssh then asks through this program, or fails where there is none.
        # Windows' own ssh prompts all the same when no program is named.
        env.setdefault("SSH_ASKPASS", "ssh-askpass")
        env.setdefault("SSH_ASKPASS_REQUIRE", "force")
    if input is not None:
        popen["stdin"] = _subprocess.PIPE
    elif popen.get("stdin") is None and not terminal:
        popen["stdin"] = _subprocess.DEVNULL
    tree = ProcessTreeOwner(share_console=terminal)
    proc = tree.popen(args, **popen)
    if input is not None:
        import threading

        # communicate() writes its input before it starts to count time.
        stream, proc.stdin = proc.stdin, None
        threading.Thread(target=_feed, args=(stream, input), name="command-input", daemon=True).start()
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            left = _INTERRUPT_SECONDS if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                stdout, stderr = proc.communicate(timeout=min(left, _INTERRUPT_SECONDS))
                break
            except _subprocess.TimeoutExpired:
                if left <= _INTERRUPT_SECONDS and deadline is not None:
                    raise _subprocess.TimeoutExpired(args, timeout) from None
    except BaseException as exc:
        if not tree.terminate():
            proc.kill()
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except _subprocess.TimeoutExpired:
            pass
        else:
            if isinstance(exc, _subprocess.TimeoutExpired):
                exc.output, exc.stderr = stdout, stderr
        remove_locks_left_by(args, since=started, cwd=popen.get("cwd"), env=env)
        raise
    tree.release()
    done = _subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    if check:
        done.check_returncode()
    return done


def _feed(stream, data) -> None:
    """Write a command's whole input; a command may end without reading it."""
    try:
        with stream:
            if isinstance(data, str):
                data = data.encode(stream.encoding, stream.errors)
            getattr(stream, "buffer", stream).write(data)
    except (OSError, ValueError):
        pass


@_functools.cache
def _windows_job_api():
    """Return lazily configured kernel32 Job/Thread API bindings."""

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Thread32First.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ThreadEntry32),
    ]
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ThreadEntry32),
    ]
    kernel32.Thread32Next.restype = wintypes.BOOL
    kernel32.OpenThread.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    return kernel32, ExtendedLimitInformation, ThreadEntry32


def _windows_job_active_processes(job_handle: int) -> int:
    import ctypes
    from ctypes import wintypes

    class BasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    kernel32, _, _ = _windows_job_api()
    query = kernel32.QueryInformationJobObject
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                      wintypes.DWORD, wintypes.LPVOID]
    query.restype = wintypes.BOOL
    info = BasicAccountingInformation()
    if not query(job_handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(info.ActiveProcesses)


#: How long a new process may take to connect to its console.
_CONSOLE_CONNECT_SECONDS = 2.0


def _windows_job_process_ids(job_handle: int) -> list[int]:
    """The PIDs of the job's live members."""
    import ctypes
    from ctypes import wintypes

    kernel32, _, _ = _windows_job_api()
    query = kernel32.QueryInformationJobObject
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                      wintypes.DWORD, wintypes.LPVOID]
    query.restype = wintypes.BOOL
    room = 64
    while True:
        class BasicProcessIdList(ctypes.Structure):
            _fields_ = [
                ("NumberOfAssignedProcesses", wintypes.DWORD),
                ("NumberOfProcessIdsInList", wintypes.DWORD),
                ("ProcessIdList", ctypes.c_size_t * room),
            ]

        found = BasicProcessIdList()
        # JobObjectBasicProcessIdList
        if query(job_handle, 3, ctypes.byref(found), ctypes.sizeof(found), None):
            return [int(pid) for pid in found.ProcessIdList[:found.NumberOfProcessIdsInList]]
        error = ctypes.get_last_error()
        if error != 234:  # ERROR_MORE_DATA
            raise ctypes.WinError(error)
        room *= 4


def _windows_console_link(process_handle: int) -> int | None:
    """Which console a process is attached to, also after it exited.

    Bit 0 is set for a console program, and the value without its two low
    bits is then the PID of its console's host process: equal values share a
    console, and 0 is a program started without one. With bit 0 clear the
    program is not connected to a console: a GUI program, or a process that
    has only just been created. None when Windows does not say.
    """
    import ctypes
    from ctypes import wintypes

    query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                      wintypes.ULONG, wintypes.LPVOID]
    query.restype = ctypes.c_long
    value = ctypes.c_size_t()
    # ProcessConsoleHostProcess
    if query(process_handle, 49, ctypes.byref(value), ctypes.sizeof(value), None) != 0:
        return None
    return int(value.value)


def _windows_member_console(pid: int) -> tuple[int | None, float | None]:
    """``(console link, age in seconds)`` of one job member.

    The age is None for a process that ended; the link is None where Windows
    refuses to say.
    """
    import ctypes
    import time
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER: no such process any more.
        return None, None if ctypes.get_last_error() == 87 else 0.0
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            return None, 0.0
        created = ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 1e7 - 11644473600
        return _windows_console_link(handle), max(0.0, time.time() - created)
    finally:
        _windows_close_handle(handle)


#: Completion keys on a job's port: the job's own notifications, and the
#: one its watcher posts to end itself.
_JOB_KEY, _STOP_KEY = 1, 2


@_functools.cache
def _windows_port_api():
    import ctypes
    from ctypes import wintypes

    kernel32, _, _ = _windows_job_api()
    kernel32.CreateIoCompletionPort.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                                ctypes.c_size_t, wintypes.DWORD]
    kernel32.CreateIoCompletionPort.restype = wintypes.HANDLE
    kernel32.GetQueuedCompletionStatus.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD]
    kernel32.GetQueuedCompletionStatus.restype = wintypes.BOOL
    kernel32.PostQueuedCompletionStatus.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                    ctypes.c_size_t, ctypes.c_void_p]
    kernel32.PostQueuedCompletionStatus.restype = wintypes.BOOL
    return kernel32


def _windows_job_completion_port(job_handle: int) -> int:
    """A new I/O completion port receiving ``job_handle``'s notifications
    (member started, exited, the job empty) under :data:`_JOB_KEY`."""
    import ctypes
    from ctypes import wintypes

    class AssociateCompletionPort(ctypes.Structure):
        _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE)]

    kernel32 = _windows_port_api()
    invalid_handle = wintypes.HANDLE(-1)
    port = kernel32.CreateIoCompletionPort(invalid_handle, None, 0, 1)
    if not port:
        raise ctypes.WinError(ctypes.get_last_error())
    info = AssociateCompletionPort(_JOB_KEY, port)
    # JobObjectAssociateCompletionPortInformation
    if not kernel32.SetInformationJobObject(job_handle, 7, ctypes.byref(info), ctypes.sizeof(info)):
        error = ctypes.get_last_error()
        _windows_close_handle(port)
        raise ctypes.WinError(error)
    return int(port)


def _windows_next_job_message(port: int) -> int:
    """Block until the port has a notification; its completion key."""
    import ctypes
    from ctypes import wintypes

    kernel32 = _windows_port_api()
    message, key, overlapped = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
    infinite = 0xFFFFFFFF
    if not kernel32.GetQueuedCompletionStatus(port, ctypes.byref(message), ctypes.byref(key),
                                              ctypes.byref(overlapped), infinite):
        return _STOP_KEY  # the port was closed under the wait
    return int(key.value)


def _windows_post_job_message(port: int, key: int) -> None:
    kernel32 = _windows_port_api()
    kernel32.PostQueuedCompletionStatus(port, 0, key, None)


def _windows_set_job_limits(job_handle: int, *, kill_on_close: bool, process_memory: int) -> None:
    """Replace every limit of the job; ``process_memory`` is in bytes, ``0`` for none."""
    import ctypes

    kernel32, info_type, _thread_type = _windows_job_api()
    info = info_type()
    if kill_on_close:
        info.BasicLimitInformation.LimitFlags |= 0x00002000
    if process_memory:
        info.BasicLimitInformation.LimitFlags |= 0x00000100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = process_memory
    if not kernel32.SetInformationJobObject(
        job_handle,
        9,  # JobObjectExtendedLimitInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_create_kill_on_close_job(process_memory: int = 0) -> int:
    import ctypes

    kernel32, _info_type, _thread_type = _windows_job_api()
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    value = int(handle)
    try:
        _windows_set_job_limits(value, kill_on_close=True, process_memory=process_memory)
    except BaseException:
        _windows_close_handle(value)
        raise
    return value


def _windows_assign_process_to_job(
    job_handle: int,
    proc: _subprocess.Popen,
) -> None:
    import ctypes

    kernel32, _info_type, _thread_type = _windows_job_api()
    process_handle = int(getattr(proc, "_handle"))
    if not kernel32.AssignProcessToJobObject(job_handle, process_handle):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_resume_process(pid: int) -> None:
    """Resume the primary thread of a CREATE_SUSPENDED process."""

    import ctypes
    from ctypes import wintypes

    kernel32, _info_type, thread_type = _windows_job_api()
    # One call. The way below reads every thread of the computer, which takes
    # tens of milliseconds, and is left for a system that refuses this one.
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    process = kernel32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if process:
        try:
            resume = ctypes.WinDLL("ntdll").NtResumeProcess
            resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
            if resume(process) == 0:
                return
        finally:
            kernel32.CloseHandle(process)
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not snapshot or int(snapshot) == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    resumed = False
    try:
        entry = thread_type()
        entry.dwSize = ctypes.sizeof(entry)
        present = bool(kernel32.Thread32First(snapshot, ctypes.byref(entry)))
        while present:
            if int(entry.th32OwnerProcessID) == int(pid):
                thread = kernel32.OpenThread(0x0002, False, entry.th32ThreadID)
                if thread:
                    try:
                        previous = kernel32.ResumeThread(thread)
                        # A zero return means the thread was already running;
                        # do not mistake an injected/helper thread for the
                        # CREATE_SUSPENDED primary thread.  Walk the complete
                        # snapshot and undo one suspension on every suspended
                        # thread owned by the new process.
                        if previous not in (0, 0xFFFFFFFF):
                            resumed = True
                    finally:
                        kernel32.CloseHandle(thread)
            present = bool(kernel32.Thread32Next(snapshot, ctypes.byref(entry)))
    finally:
        kernel32.CloseHandle(snapshot)
    if not resumed:
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_close_handle(handle: int) -> bool:
    kernel32, _info_type, _thread_type = _windows_job_api()
    return bool(kernel32.CloseHandle(handle))


def _windows_terminate_and_close_job(job_handle: int) -> bool:
    kernel32, _info_type, _thread_type = _windows_job_api()
    terminated = bool(kernel32.TerminateJobObject(job_handle, 1))
    closed = _windows_close_handle(job_handle)
    return terminated or closed


def _windows_release_job(job_handle: int, process_memory: int = 0) -> None:
    """Destroy a job without applying its kill-on-close limit."""

    try:
        _windows_set_job_limits(job_handle, kill_on_close=False, process_memory=process_memory)
    except OSError:
        # SetInformationJobObject should be infallible for our own handle.  If
        # the OS nevertheless rejects it, retaining the handle is safer than
        # unexpectedly killing a deliberately detached background command.
        return
    _windows_close_handle(job_handle)
