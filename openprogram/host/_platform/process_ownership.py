"""Platform process ownership."""
from __future__ import annotations
import logging
import functools as _functools
import os as _os
import signal as _signal
import subprocess as _subprocess
import sys as _sys

_log = logging.getLogger(__name__)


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
    """

    def __init__(self) -> None:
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
            _log.debug("process tree release in __del__ failed", exc_info=True)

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
        creationflags |= no_window_creation_flags()
        creationflags |= int(
            getattr(_subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        creationflags |= int(getattr(_subprocess, "CREATE_SUSPENDED", 0x00000004))

        job_handle = _windows_create_kill_on_close_job()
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

    def active_process_count(self) -> int:
        """Read the Windows kernel-owned membership, even after the leader exits."""
        if _sys.platform != "win32" or self._job_handle is None:
            raise RuntimeError("an active Windows Job Object is required")
        return _windows_job_active_processes(self._job_handle)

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
                _windows_release_job(job_handle)
        else:
            self._pgid = None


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


def _windows_set_job_kill_on_close(job_handle: int, enabled: bool) -> None:
    import ctypes

    kernel32, info_type, _thread_type = _windows_job_api()
    info = info_type()
    if enabled:
        info.BasicLimitInformation.LimitFlags = 0x00002000
    if not kernel32.SetInformationJobObject(
        job_handle,
        9,  # JobObjectExtendedLimitInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_create_kill_on_close_job() -> int:
    import ctypes

    kernel32, _info_type, _thread_type = _windows_job_api()
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    value = int(handle)
    try:
        _windows_set_job_kill_on_close(value, True)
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

    kernel32, _info_type, thread_type = _windows_job_api()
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


def _windows_release_job(job_handle: int) -> None:
    """Destroy a job without applying its kill-on-close limit."""

    try:
        _windows_set_job_kill_on_close(job_handle, False)
    except OSError:
        # SetInformationJobObject should be infallible for our own handle.  If
        # the OS nevertheless rejects it, retaining the handle is safer than
        # unexpectedly killing a deliberately detached background command.
        return
    _windows_close_handle(job_handle)
