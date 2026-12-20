"""
Shared subprocess execution utilities.

Originally ported from pi_coding_agent.core.exec (which mirrors
core/exec.ts). Provides exec_command() with timeout and cancellation.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import logging
import os
import signal
import subprocess
import sys

from openprogram.host._platform.process_ownership import no_window_creation_flags

_log = logging.getLogger(__name__)


@dataclass
class ExecOptions:
    """Options for executing shell commands."""
    signal: asyncio.Event | None = None
    timeout: float | None = None  # milliseconds
    cwd: str | None = None


@dataclass
class ExecResult:
    """Result of executing a shell command."""
    stdout: str
    stderr: str
    code: int
    killed: bool


async def _run_windows_taskkill(
    pid: int,
    process: asyncio.subprocess.Process | None = None,
) -> None:
    """Terminate a Windows process tree asynchronously without blocking the event loop."""
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=no_window_creation_flags(),
        )
        try:
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                killer.kill()
            with contextlib.suppress(Exception):
                await killer.wait()
    except OSError:
        _log.debug("taskkill failed for pid %s", pid, exc_info=True)
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()


def _signal_posix_group(
    pgid: int | None,
    process: asyncio.subprocess.Process | None,
    sig: signal.Signals,
) -> None:
    """Signal a POSIX process group recorded at spawn time, even if the leader exited."""
    if pgid is not None:
        try:
            os.killpg(pgid, sig)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    if process is not None and process.returncode is None and process.pid is not None:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(process.pid, sig)


def _kill_process_tree(pid: int) -> None:
    """Kill a process and its entire child tree (synchronous fallback helper)."""
    if sys.platform == "win32":
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            from openprogram.host._platform.asyncio import run_in_background

            run_in_background(_run_windows_taskkill(pid), what=f"taskkill for pid {pid}")
            return
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                creationflags=no_window_creation_flags(),
            )
        except OSError:
            _log.debug("taskkill failed for pid %s", pid, exc_info=True)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.kill(pid, signal.SIGTERM)


async def exec_command(
    command: str,
    args: list[str],
    cwd: str,
    options: ExecOptions | None = None,
) -> ExecResult:
    """Execute a shell command with optional timeout and abort signal."""
    opts = options or ExecOptions()

    kwargs: dict = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": cwd,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = no_window_creation_flags()

    process = await asyncio.create_subprocess_exec(command, *args, **kwargs)
    # With start_new_session=True on POSIX, the child starts as its own session
    # and process-group leader (pgid == process.pid). Recording pgid up front
    # lets us signal surviving grandchildren even after the leader has exited.
    pgid: int | None = process.pid if (sys.platform != "win32" and process.pid is not None) else None

    killed = False
    timed_out = False
    win_kill_tasks: set[asyncio.Task] = set()

    def kill_proc() -> None:
        nonlocal killed
        if killed or process.pid is None:
            return
        killed = True
        pid = process.pid
        if sys.platform == "win32":
            if process.returncode is None:
                task = asyncio.create_task(
                    _run_windows_taskkill(pid, process),
                    name=f"exec-taskkill:{pid}",
                )
                win_kill_tasks.add(task)
                task.add_done_callback(win_kill_tasks.discard)
        else:
            _signal_posix_group(pgid, process, signal.SIGTERM)

        async def _escalate() -> None:
            await asyncio.sleep(5)
            try:
                if sys.platform != "win32":
                    _signal_posix_group(pgid, process, signal.SIGKILL)
                elif process.returncode is None:
                    await _run_windows_taskkill(pid, process)
                    if process.returncode is None:
                        with contextlib.suppress(ProcessLookupError, OSError):
                            process.kill()
            except OSError:
                _log.debug(
                    "SIGKILL escalation skipped for pid %s",
                    pid,
                    exc_info=True,
                )

        from openprogram.host._platform.asyncio import run_in_background

        run_in_background(_escalate(), what=f"SIGKILL escalation for pid {pid}")

    if opts.signal and opts.signal.is_set():
        kill_proc()

    cancel_job = None
    if opts.signal:
        async def _watch_cancel():
            await opts.signal.wait()
            kill_proc()
        cancel_job = asyncio.create_task(_watch_cancel())

    timeout_task = None
    if opts.timeout and opts.timeout > 0:
        async def _do_timeout():
            nonlocal timed_out
            await asyncio.sleep(opts.timeout / 1000)
            timed_out = True
            kill_proc()
        timeout_task = asyncio.create_task(_do_timeout())

    comm_error: Exception | None = None
    try:
        stdout_bytes, stderr_bytes = await process.communicate()
    except Exception as e:  # noqa: BLE001
        stdout_bytes, stderr_bytes = b"", b""
        comm_error = e
    finally:
        if cancel_job:
            cancel_job.cancel()
        if timeout_task:
            timeout_task.cancel()
        if win_kill_tasks:
            await asyncio.gather(*list(win_kill_tasks), return_exceptions=True)

    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")

    code = process.returncode
    if code is None:
        # We never reaped an exit status (communicate() raised, or the
        # kill left the process unwaited). Killed or not, this is NOT a
        # success — reporting 0 makes the caller treat a timed-out or
        # cancelled command as if it had run cleanly.
        code = 124 if timed_out else 1
    elif killed and code == 0:
        # Killed but the process still managed to exit 0 (raced the
        # signal). The command did not complete on its own terms.
        code = 124 if timed_out else 1

    if timed_out:
        note = f"timed out after {opts.timeout / 1000:g}s"
    elif killed:
        note = "killed (cancelled)"
    elif comm_error is not None:
        note = f"failed to read process output: {comm_error}"
    else:
        note = ""
    if note:
        stderr = (stderr + "\n" if stderr else "") + f"[exec] {note}"

    return ExecResult(
        stdout=stdout,
        stderr=stderr,
        code=code,
        killed=killed,
    )
