"""Lifecycle controls for the persistent worker process.

The worker hosts the webui WebSocket server even when no channel is
configured. Channel polling remains an optional add-on.

Public functions:

    spawn_detached()      — fork a background worker, return immediately
    stop_worker()         — ask the live worker to stop (escalates to a kill)
    prepare_successor()   — start the next worker beside the running one
    hand_over()           — stop the running worker; its successor takes over
    restart_worker()      — hand over, or stop + spawn_detached
    print_status()        — human-readable status report
    claim_worker_port()   — the port a starting worker listens on

Which process is the live worker, its port and its interpreter are read in
``openprogram.host.worker.process``, where the layers below operations
read them too.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import Optional

from openprogram.host._platform.language import tr
from openprogram.host._platform.process_ownership import no_window_creation_flags

from openprogram.host._platform.filesystem import open_append, replace_file
from openprogram.host.worker import paths
from openprogram.operations.worker import handover
from openprogram.host.worker.process import (
    _process_alive,
    current_worker_pid,
    explicit_web_port,
    read_worker_port,
    recorded_web_port,
    resolve_worker_port,
    worker_executable,
)

_log = logging.getLogger(__name__)


# port file


def write_port_file(port: int) -> None:
    paths.port_path().write_text(f"{port}\n", encoding="utf-8")


def clear_port_file() -> None:
    try:
        paths.port_path().unlink(missing_ok=True)
    except OSError:
        pass


def _record_web_port(port: int, *, replace: bool) -> int:
    """Write the profile's port; the first writer wins unless ``replace``.

    The App reads the same file (apps/desktop/main/worker/web-port.js).
    """
    target = paths.web_port_record_path()
    if replace:
        staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        staged.write_text(f"{port}\n", encoding="utf-8")
        replace_file(staged, target)
        return port
    try:
        with open(target, "x", encoding="utf-8") as stream:
            stream.write(f"{port}\n")
        return port
    except FileExistsError:
        return recorded_web_port() or port


def claim_worker_port(*, held: int | None = None) -> tuple[int, str | None]:
    """The port a starting worker listens on, and the setting that named it.

    The second value is ``OPENPROGRAM_WEB_PORT`` or ``ui.web_port`` when the
    user set the port, and None when the profile chose it. A profile's first
    start takes the lowest free port from 18100 up and records it, so a
    second account on the same computer, or a program already on 18100,
    never leaves a new user without a port. ``held`` is the port the caller
    found taken: a chosen port moves to the next free one and the record
    follows; a port the user set never moves.
    """
    explicit = explicit_web_port()
    if explicit is not None:
        return explicit
    from openprogram.host.worker.ports import first_free_web_port

    recorded = recorded_web_port()
    if held is None and recorded is not None:
        return recorded, None
    exclude = frozenset() if held is None else frozenset({held})
    return _record_web_port(first_free_web_port(exclude), replace=held is not None), None


def find_running_webui() -> tuple[Optional[int], Optional[int], str]:
    """This profile's running worker as ``(port, pid, source)``.

    ``(port, pid, "managed")`` while the worker holds its lock and has named
    its port; ``(None, None, "none")`` otherwise. A listener without this
    profile's lock is never reported as ours.
    """
    pid = current_worker_pid()
    if pid is not None:
        port = read_worker_port()
        if port is not None:
            return port, pid, "managed"
    return None, None, "none"


# pid file


def write_pid_file() -> None:
    """Write current PID + start timestamp. Called by the running worker."""
    paths.pid_path().write_text(f"{os.getpid()}\n{int(time.time())}\n", encoding="utf-8")


def clear_pid_file() -> None:
    try:
        paths.pid_path().unlink(missing_ok=True)
    except OSError:
        pass


def _clear_files_of_ended_worker() -> None:
    """Remove what a worker that could not clean up left, unless its successor runs already."""
    if current_worker_pid() is None:
        clear_pid_file()
        clear_port_file()


# stop request


def request_stop(pid: int) -> None:
    """Ask the worker to shut down in order: checkpoints, channels, server.

    POSIX sends SIGTERM. Windows has no signal one process can send another:
    ``os.kill`` there is ``TerminateProcess``, which ends the worker with
    nothing run, its restart checkpoints unwritten and its web server child
    left holding the port. The request is a file naming the PID instead; the
    worker's main loop reads it (:func:`stop_requested`).
    """
    if sys.platform != "win32":
        os.kill(pid, signal.SIGTERM)
        return
    if not _process_alive(pid):
        raise ProcessLookupError(pid)
    target = paths.stop_request_path()
    staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    staged.write_text(f"{pid}\n", encoding="utf-8")
    replace_file(staged, target)


def stop_requested() -> bool:
    """Whether a stop was asked of this process. Called by the running worker."""
    try:
        raw = paths.stop_request_path().read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return raw == str(os.getpid())


def clear_stop_request() -> None:
    try:
        paths.stop_request_path().unlink(missing_ok=True)
    except OSError:
        pass


# start / stop


def use_named_runtime_for_cli() -> None:
    """Keep direct managed CLI execution under the same application identity."""
    executable = worker_executable()
    if Path(executable).resolve() == Path(sys.executable).resolve():
        return
    # Keep interpreter options only, never treat CLI tool arguments as Python flags.
    flags = []
    original = iter(getattr(sys, "orig_argv", [sys.executable])[1:])
    for argument in original:
        if argument in {"--", "-"} or not argument.startswith("-"):
            break
        boundary = None
        takes_value = False
        if not argument.startswith("--"):
            for index, option in enumerate(argument[1:], 1):
                if option in "mc":
                    boundary = index
                    break
                if option in "WX":
                    takes_value = index == len(argument) - 1
                    break
        if boundary is not None:
            if boundary > 1:
                flags.append(argument[:boundary])
            break
        flags.append(argument)
        if takes_value or argument == "--check-hash-based-pycs":
            flags.append(next(original))
    if sys.flags.isolated and "-I" not in flags:
        flags.append("-I")
    if sys.flags.dont_write_bytecode and "-B" not in flags:
        flags.append("-B")
    os.execv(executable, [executable, *flags, "-m", "openprogram", *sys.argv[1:]])


def _detached_worker_command(flags=None, *, windows: bool | None = None) -> list[str]:
    """Preserve isolation, bytecode policy and Windows' UTF-8 mode across the worker re-exec."""
    from openprogram.host._platform.runtime_layout import current_runtime

    runtime = current_runtime()
    if runtime is not None:
        # The launcher adds -I -B itself and applies the version guard.
        return [str(runtime.layout.launcher()), "-u", "-m", "openprogram", "worker", "run"]
    active_flags = sys.flags if flags is None else flags
    command = [worker_executable()]
    if active_flags.isolated:
        command.append("-I")
    if active_flags.dont_write_bytecode:
        command.append("-B")
    # The Windows launchers start Python with -X utf8, and -I drops PYTHONUTF8.
    if (os.name == "nt" if windows is None else windows) and getattr(active_flags, "utf8_mode", 0):
        command.extend(["-X", "utf8"])
    command.extend(["-u", "-m", "openprogram", "worker", "run"])
    return command


WORKER_LOG_LIMIT_BYTES = 16 * 1024 * 1024
WORKER_LOG_GENERATIONS = 3


def rotate_worker_log(path: Path | None = None, *, limit_bytes: int = WORKER_LOG_LIMIT_BYTES,
                      keep: int = WORKER_LOG_GENERATIONS) -> bool:
    """Shift a large worker log into numbered generations; True when it did.

    launchd and ``spawn_detached`` hold the log open in append mode for the
    worker's whole life, so the file cannot be renamed away under them:
    its contents move to ``worker.log.1`` (older generations shift up, the
    oldest past ``keep`` goes) and the file itself is truncated, which an
    appending writer follows without noticing. Runs once at worker start.

    A log that cannot be truncated, because another process holds it without
    write sharing, is left as it is together with its generations.
    """
    log_file = paths.log_path() if path is None else Path(path)
    try:
        if log_file.stat().st_size < limit_bytes:
            return False
    except OSError:
        return False
    try:
        with open(log_file, "r+b") as current:
            for index in range(keep, 0, -1):
                source = log_file.with_name(f"{log_file.name}.{index}")
                if not source.exists():
                    continue
                if index == keep:
                    source.unlink()
                else:
                    replace_file(source, log_file.with_name(f"{log_file.name}.{index + 1}"))
            with open(log_file.with_name(f"{log_file.name}.1"), "wb") as previous:
                while chunk := current.read(1024 * 1024):
                    previous.write(chunk)
            current.truncate(0)
    except OSError as exc:
        logging.getLogger(__name__).warning("worker log rotation failed for %s: %s", log_file, exc)
        return False
    return True


def _launch_detached(log_file: Path, environment: Mapping[str, str] | None):
    """Start ``worker run`` as a detached child; the process and whether the App's executable wraps it."""
    from openprogram.host.process_logging import dated

    # -u: unbuffered, so 'worker status' shows fresh output immediately.
    # --foreground: re-exec must not loop back through spawn_detached.
    cmd = _detached_worker_command()
    # The child has its own copy of the descriptor. The CLI or TUI parent must
    # not keep one for the rest of an interactive session; doing so leaked one
    # descriptor on every worker recovery.
    with open_append(log_file) as log:
        log.write(("\n" + dated("--- worker starting ---\n")).encode("utf-8"))
        if sys.platform == "darwin":
            # Its own responsible process: macOS then checks the worker's
            # privacy grants against OpenProgram's desktop App identity, not
            # against the terminal, editor or agent that ran this command.
            from openprogram.host._platform import own_responsibility
            from openprogram.host.system_access.macos_identity import wrap_with_desktop_app_host

            launch_cmd, extra_env = wrap_with_desktop_app_host(cmd, environ=environment)
            spawn_env = (
                {**(os.environ if environment is None else environment), **extra_env}
                if extra_env
                else environment
            )
            proc = own_responsibility.spawn(launch_cmd, output=log.fileno(), cwd=str(Path.home()),
                                            environment=spawn_env)
            return proc, launch_cmd != cmd
        return subprocess.Popen(
            cmd,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            creationflags=no_window_creation_flags(),
            cwd=Path.home(),
            env=environment,
        ), False


def spawn_detached(
    *,
    prefer_service: bool = True,
    on_spawn: Callable[[int], None] | None = None,
    environment: Mapping[str, str] | None = None,
) -> int:
    """Start the worker through its installed service or as a detached child.

    ``on_spawn`` runs immediately after ``Popen`` returns, before readiness is
    polled.  Release installers use it to durably record the detached session
    leader so cleanup can terminate the whole process group even before the
    worker has written its ordinary lock and PID files.  ``environment`` applies
    to a detached child only; a service has its own.
    """
    if prefer_service:
        from openprogram.operations.worker import services

        service_result = services.start_if_installed()
        if service_result is not None:
            return service_result

    existing = current_worker_pid()
    if existing is not None:
        port = read_worker_port()
        port_str = f", port {port}" if port else ""
        print(
            tr(f"openprogram already running (PID {existing}{port_str}). "
               f"Stop it first with `openprogram stop`.",
               f"OpenProgram 已在运行（PID {existing}{port_str}）。请先用 `openprogram stop` 停止它。")
        )
        return 1

    log_file = paths.log_path()
    try:
        proc, wrapped = _launch_detached(log_file, environment)
    except Exception as e:  # noqa: BLE001
        print(tr(f"failed to spawn worker: {type(e).__name__}: {e}", f"无法启动 Worker：{type(e).__name__}: {e}"))
        return 1
    if on_spawn is not None:
        try:
            on_spawn(proc.pid)
        except Exception as e:  # noqa: BLE001
            # A caller that cannot record ownership must not lose a detached
            # worker.  Kill the just-created tree before returning failure;
            # this is especially important before worker.lock exists.
            from openprogram.host._platform.processes import kill_process_tree

            kill_process_tree(proc.pid)
            print(tr(f"failed to record spawned worker: {type(e).__name__}: {e}",
                     f"无法记录已启动的 Worker：{type(e).__name__}: {e}"))
            return 1

    def _matches_spawned(worker_pid: Optional[int]) -> bool:
        if worker_pid is None:
            return False
        if worker_pid == proc.pid:
            return True
        if not wrapped:
            # On Windows the started process is the launcher or the virtual environment's
            # python.exe; the worker is a child of it. No worker ran before this start.
            return sys.platform == "win32"
        try:
            return os.getpgid(worker_pid) == proc.pid
        except OSError:
            return False

    deadline = time.time() + 5.0
    while time.time() < deadline:
        time.sleep(0.2)
        rc = proc.poll()
        if rc is not None:
            print(tr(f"worker exited immediately (rc={rc}). Tail of {log_file}:",
                     f"Worker 启动后立即退出（rc={rc}）。{log_file} 的末尾："))
            try:
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
                for line in lines:
                    print(f"  {line}")
            except OSError:
                pass
            return 1
        worker_pid = current_worker_pid()
        if _matches_spawned(worker_pid):
            port = read_worker_port()
            port_str = f", port {port}" if port else ""
            print(tr(f"openprogram started (PID {worker_pid}{port_str}). Logs: {log_file}",
                     f"OpenProgram 已启动（PID {worker_pid}{port_str}）。日志：{log_file}"))
            return 0

    print(tr(f"openprogram starting (PID {proc.pid}); not yet ready. Watch {log_file}.",
             f"OpenProgram 正在启动（PID {proc.pid}），尚未就绪。可以查看 {log_file}。"))
    return 0


#: A successor that has not finished importing by now is not going to.
SUCCESSOR_READY_SECONDS = 120.0
#: From the old worker's end to the successor holding the lock it waits for.
TAKE_OVER_SECONDS = 10.0


def _starting_worker_pid(timeout: float = 30.0) -> Optional[int]:
    """The PID of a worker that holds the lock but has not named itself yet.

    A worker takes its lock first and writes its PID file a few seconds
    later, once its startup work is done (much later on a slow Windows
    start). A stop in that window must wait for the PID rather than report
    "not running" and leave the worker up.
    """
    from openprogram.host.worker.lock import WorkerLock

    probe = WorkerLock()
    if probe.try_acquire(claim=False):
        probe.release()
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.2)
        pid = current_worker_pid()
        if pid is not None:
            return pid
        probe = WorkerLock()
        if probe.try_acquire(claim=False):
            probe.release()
            return None
    return None


def stop_worker(*, prefer_service: bool = True) -> int:
    """Stop the service-owned or detached worker, escalating when required."""
    # First, so that a successor waiting for this worker's lock does not take it.
    handover.withdraw()
    if prefer_service:
        from openprogram.operations.worker import services

        service_result = services.stop_if_installed()
        if service_result is not None:
            return service_result

    pid = current_worker_pid()
    if pid is None:
        pid = _starting_worker_pid()
    if pid is None:
        print(tr("openprogram: not running.", "OpenProgram 未运行。"))
        return 0
    return _stop_process(pid)


def _stop_process(pid: int) -> int:
    print(tr(f"Stopping openprogram (PID {pid})...", f"正在停止 OpenProgram（PID {pid}）…"))
    try:
        request_stop(pid)
    except ProcessLookupError:
        print(tr("Process already gone.", "进程已经结束。"))
        _clear_files_of_ended_worker()
        return 0
    except PermissionError:
        print(tr(f"Can't signal PID {pid} — owned by another user.", f"无法结束 PID {pid}：它属于另一个用户。"))
        return 1
    try:
        return _await_stop(pid)
    finally:
        clear_stop_request()


#: Graceful stop budget covering active-work drain, parallel daemon joins,
#: uvicorn socket close, SessionStore/event_log flush, and bounded thread exit.
STOP_GRACE_SECONDS = 20.0


def _stop_grace_seconds() -> float:
    raw_drain = os.environ.get("OPENPROGRAM_DRAIN_TIMEOUT_S", "").strip()
    extra = 0.0
    if raw_drain:
        try:
            extra = max(0.0, min(300.0, float(raw_drain)) - 3.0)
        except ValueError:
            extra = 0.0
    return STOP_GRACE_SECONDS + extra


def _await_stop(pid: int) -> int:
    deadline = time.time() + _stop_grace_seconds()
    while time.time() < deadline:
        if not _process_alive(pid):
            print(tr("Stopped.", "已停止。"))
            return 0
        time.sleep(0.2)

    print(tr(f"PID {pid} didn't exit when asked; force-killing.", f"PID {pid} 没有按请求退出，正在强制结束。"))
    # kill_process_tree handles both POSIX SIGKILL and Windows taskkill;
    # also takes out any uvicorn / channel-bot children the worker
    # spawned. signal.SIGKILL doesn't exist on Windows Python so we
    # can't do ``os.kill(pid, signal.SIGKILL)`` directly there.
    from openprogram.host._platform.processes import kill_process_tree
    if not kill_process_tree(pid):
        if not _process_alive(pid):
            _clear_files_of_ended_worker()
            print(tr("Stopped.", "已停止。"))
            return 0
        print(tr(f"Could not terminate PID {pid}; process is still running.", f"无法结束 PID {pid}，进程仍在运行。"))
        return 1

    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not _process_alive(pid):
            _clear_files_of_ended_worker()
            print(tr("Stopped.", "已停止。"))
            return 0
        time.sleep(0.1)
    print(tr(f"PID {pid} is still alive after SIGKILL.", f"SIGKILL 之后 PID {pid} 仍在运行。"))
    return 1


def cancel_successor() -> None:
    """Leave no process waiting to replace the worker, whoever asked for it.

    A process that asked and then ended (an interrupted deploy) leaves the job
    a service manager starts again and again beside the worker.
    """
    from openprogram.operations.worker import services

    asked = handover.on_disk()
    handover.withdraw()
    # Another worker than the one it names has started since, perhaps at login as this very job.
    if asked is not None and asked.job and current_worker_pid() in (None, asked.predecessor):
        services.cancel_successor(asked.job)


def prepare_successor(*, prefer_service: bool = True, environment: Mapping[str, str] | None = None,
                      ready_seconds: float | None = None) -> bool:
    """Start the next worker beside the running one; True once it only waits for its turn.

    The running worker goes on serving throughout, also when this fails:
    then nothing is left waiting, and the caller stops the one and starts the
    other. False when no worker runs, when a service manager runs it that
    cannot run two, and when the next version ends or does not get ready
    within ``ready_seconds`` (:data:`SUCCESSOR_READY_SECONDS`).
    """
    predecessor = current_worker_pid()
    if predecessor is None:
        return False
    ready = False
    try:
        ready = _start_successor(predecessor, prefer_service, environment, ready_seconds or SUCCESSOR_READY_SECONDS)
    except Exception:  # noqa: BLE001 - replacing the worker the other way is what is left.
        _log.warning("the next worker could not be started beside this one", exc_info=True)
    finally:
        if not ready:
            cancel_successor()
    return ready


def _start_successor(predecessor: int, prefer_service: bool, environment: Mapping[str, str] | None,
                     ready_seconds: float) -> bool:
    from openprogram.operations.worker import services

    started = services.start_successor(predecessor) if prefer_service else None
    if started not in (None, 0):
        return False
    process = None
    if started is None:
        handover.request(predecessor)
        process, _wrapped = _launch_detached(paths.log_path(), environment)
    seen = time.monotonic()
    deadline = seen + ready_seconds
    while (now := time.monotonic()) < deadline:
        if handover.ready_successor() is not None:
            return True
        if now - seen >= 1.0:
            if not (services.successor_running() if process is None else process.poll() is None):
                break
            seen = now
        time.sleep(0.1)
    if process is not None and process.poll() is None:
        from openprogram.host._platform.processes import kill_process_tree

        kill_process_tree(process.pid)
    return False


def hand_over(*, prefer_service: bool = True) -> bool:
    """Stop the running worker for the successor :func:`prepare_successor` left waiting.

    Returns whether the successor is now the worker. If not, nothing waits
    any more and the caller stops what is left and starts the worker.
    """
    asked, successor = handover.current(), handover.ready_successor()
    if asked is None or successor is None:
        handover.withdraw()
        return False
    if asked.job and prefer_service:
        from openprogram.operations.worker import services

        services.stop_predecessor(asked.job)
    if current_worker_pid() == asked.predecessor:
        _stop_process(asked.predecessor)
    deadline = time.monotonic() + TAKE_OVER_SECONDS
    while time.monotonic() < deadline and _process_alive(successor):
        if current_worker_pid() == successor:
            print(tr(f"openprogram replaced (PID {successor}). Logs: {paths.log_path()}",
                     f"OpenProgram 已重启（PID {successor}）。日志：{paths.log_path()}"))
            return True
        time.sleep(0.02)
    handover.withdraw()
    return False


def restart_worker(*, prefer_service: bool = True) -> int:
    """Replace the worker with one started from the current installation.

    The next worker prepares while this one serves. Where that cannot be, a
    managed service is refreshed or the detached worker stopped and started.
    """
    if prepare_successor(prefer_service=prefer_service) and hand_over(prefer_service=prefer_service):
        return 0
    if prefer_service:
        from openprogram.operations.worker import services

        service_result = services.restart_if_installed()
        if service_result is not None:
            return service_result

    if current_worker_pid() is not None:
        rc = stop_worker(prefer_service=False)
        if rc != 0:
            return rc
        # Wait a beat for the lock + port files to clear.
        deadline = time.time() + 2.0
        while time.time() < deadline and current_worker_pid() is not None:
            time.sleep(0.1)
    return spawn_detached(prefer_service=False)


# status


def _worker_start_time(pid: int) -> Optional[float]:
    p = paths.pid_path()
    try:
        raw = p.read_text(encoding="utf-8").strip().splitlines()
        if len(raw) >= 2 and int(raw[0]) == pid:
            return float(raw[1])
    except (OSError, ValueError):
        pass
    return None


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h{int((seconds % 3600) // 60)}m"
    return f"{int(seconds // 86400)}d{int((seconds % 86400) // 3600)}h"


def print_status(*, channel_status: Callable[[], list[dict]]) -> int:
    """One-screen status report for the worker; 1 when none runs.

    ``channel_status`` lists every channel account with its state; the CLI
    passes ``openprogram.interfaces.channels.list_status``.
    """
    port, pid, source = find_running_webui()

    if source == "none":
        print(tr("openprogram: not running", "OpenProgram：未运行"))
        from openprogram.host.worker.ports import port_in_use, port_owner_hint

        own_port = resolve_worker_port()
        if port_in_use(own_port):
            print(tr(f"  Port {own_port} is in use by another program or account.", f"  端口 {own_port} 已被其他程序或账户占用。"))
            hint = port_owner_hint(own_port)
            if hint:
                print(hint)
        print()
        print(tr("  Start it with:  openprogram", "  启动：  openprogram"))
        print(tr("  Or install as a service (auto-start at login):  openprogram worker install",
                 "  或安装为服务（登录时自动启动）：  openprogram worker install"))
        return 1


    started = _worker_start_time(pid) if pid is not None else None
    age = ""
    if started is not None:
        lasted = _format_duration(time.time() - started)
        age = tr(f", up {lasted}", f"，已运行 {lasted}")

    port_str = tr(f", port {port}", f"，端口 {port}") if port else ""
    print(tr(f"openprogram: running (PID {pid}{port_str}{age})", f"OpenProgram：正在运行（PID {pid}{port_str}{age}）"))
    print(tr(f"  logs: {paths.log_path()}", f"  日志：{paths.log_path()}"))

    try:
        rows = channel_status()
        active = [
            r for r in rows
            if r.get("enabled") and r.get("implemented") and r.get("configured")
        ]
        if active:
            labels = [f"{r['platform']}:{r['account_id']}" for r in active]
            print(tr(f"  channels: {', '.join(labels)}", f"  聊天渠道：{'、'.join(labels)}"))
        else:
            print(tr("  channels: none configured", "  聊天渠道：没有配置"))
    except Exception:
        # Status line only.
        _log.debug("channel status unavailable", exc_info=True)
    return 0
