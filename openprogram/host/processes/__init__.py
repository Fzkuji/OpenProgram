"""Persistent managed background processes, scoped by trusted runtime identity."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from . import channel
from .store import ACTIVE, ProcessStore, uses_postgres

#: How long a start waits for the supervisor to say its command runs.
LAUNCH_SECONDS = 10

#: Where ``openprogram`` is imported from.
_PACKAGE_PARENT = str(Path(__file__).resolve().parents[3])


def current_owner():
    from openprogram.host import runtime_facts
    from openprogram.state.facts import execution as execution_facts
    session_id = execution_facts.current_session_id()
    execution_id = execution_facts.current_execution_id()
    if not session_id:
        raise RuntimeError("managed processes require a trusted runtime session")
    if execution_id:
        execution = runtime_facts.execution(execution_id)
        if execution is None or execution.session_id != session_id:
            raise RuntimeError("managed process execution ownership is invalid")
    return session_id, execution_id, runtime_facts.current_call_id() or None


def _in_systemd_service() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    cgroups = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    return any(part.endswith(".service") and not part.startswith("user@")
               for line in cgroups.splitlines() for part in line.split(":", 2)[-1].split("/"))


def _forks_supervisors(machine_id: str) -> bool:
    """Whether the command host may fork a command's supervisor. In the other
    cases the supervisor is started on its own: Windows has no fork; in a
    systemd service each command has a scope of its own, so that neither the
    service's stop nor another command's end reaches it; a Postgres driver is
    not among the host's modules; and a command on another machine is counted
    there by its process handle."""
    return (os.name == "posix" and not machine_id and not os.environ.get("PYTHONSAFEPATH")
            and not uses_postgres() and not _in_systemd_service())


def _supervisor_command(store, process_id, launch):
    # The supervisor needs the standard library and this package, which it finds
    # in its working folder (``start``): reading the environment's .pth files
    # would cost more than the rest of its start. Only a Postgres store needs
    # an installed driver, and PYTHONSAFEPATH keeps the working folder out.
    options = ["-S"] if (os.name == "posix" and not uses_postgres()
                         and not os.environ.get("PYTHONSAFEPATH")) else []
    command = [sys.executable, *options, "-m", "openprogram.host.processes.supervisor", str(store.path), process_id]
    if not _in_systemd_service():
        return command
    # setsid does not move a child out of a systemd service's cgroup. Keep
    # worker KillMode untouched and assign only this supervisor to a new scope.
    runner = shutil.which("systemd-run")
    if runner is None:
        raise RuntimeError("durable processes from a systemd service require systemd-run --user")
    scope = f"openprogram-managed-{process_id}.scope"
    launch["_supervisor_scope"] = scope
    options = [runner, "--user", "--scope", "--quiet", f"--unit={scope}", "--slice=app.slice"]
    # Scope argument expansion was introduced in systemd 254. Older versions
    # already pass literal arguments and do not recognize this switch.
    version = subprocess.run([runner, "--version"], capture_output=True, text=True,
                             check=True, timeout=3)
    if int(version.stdout.split()[1]) >= 254:
        options.append("--expand-environment=no")
    return [*options, "--", *command]


def start(command, cwd=None, *, store=None, tty=False, run_command=None, env=None):
    """Launch ``command`` under a detached supervisor.

    The command host forks it where it can, since the start of an interpreter
    costs more than everything else a short command does.

    ``run_command`` is what the shell actually runs when it differs from the
    command shown and recorded (a workdir prefix, for instance). ``env`` holds
    variables set for the command beside those it gets anyway.
    """
    from openprogram.host.machines import get_active_backend
    session_id, execution_id, tool_call_id = current_owner()
    if not isinstance(command, str) or not command.strip():
        raise ValueError("start requires a shell command")
    backend = get_active_backend()
    if tty and backend.backend_id != "local":
        raise ValueError("tty needs the local backend")
    if tty and os.name == "nt":
        from openprogram.host._platform.terminal import interactive_pty_available
        if not interactive_pty_available():
            raise ValueError("tty needs a pseudo console, which Windows has since version 10 1809")
    # Resolve sandbox policy before leaving the trusted caller context.
    marked = getattr(backend, "marked", None)
    run_command, ending = marked(run_command or command) if marked is not None else (run_command or command, None)
    launch = backend.spawn_spec(run_command, cwd=cwd)
    if ending is not None:
        launch["_end"] = ending
    if env:
        launch["env"] = {**(launch.get("env") or os.environ), **env}
    if tty:
        launch["_tty"] = True
        if os.name == "nt":
            # PowerShell's own prompts (Read-Host) refuse to ask with this
            # switch. The command itself is not in the argument list.
            launch["args"] = [arg for arg in launch["args"] if arg != "-NonInteractive"]
    if launch.get("cwd") is None:
        # The supervisor runs in this package's folder, not in the caller's.
        launch["cwd"] = os.getcwd()
    store = store or ProcessStore()
    record = store.create(session_id=session_id, execution_id=execution_id,
                          tool_call_id=tool_call_id, command=command,
                          cwd=cwd or (os.getcwd() if backend.backend_id == "local" else None), backend_id=backend.backend_id,
                          tty=tty, sandboxed=bool(launch.get("sandboxed")))
    try:
        ready = None
        if _forks_supervisors(backend.machine_id):
            ready = _start_forked(store, record["id"], launch)
        if ready is None:
            ready = _start_alone(store, record["id"], launch, backend.machine_id)
        record = store.get(record["id"])
        if ready is False and record["status"] == "starting":
            store.update(record["id"], status="unknown", ended_at=None, lost_at=time.time())
    except SupervisorNotStarted:
        store.update(record["id"], status="failed", ended_at=time.time())
        raise
    except Exception:
        # Its child may exist even if the launch acknowledgement was lost.
        store.update(record["id"], status="unknown", ended_at=None, lost_at=time.time())
        raise
    return store.get(record["id"])


class SupervisorNotStarted(OSError):
    """No supervisor was created, so the command did not start."""


def _start_forked(store, process_id, launch) -> bool | None:
    """Whether the supervisor said the command runs, ``False`` when it ended
    before; ``True`` as well when it says nothing in time, and ``None`` when
    the host started none."""
    import selectors

    from . import command_host

    ready, said = os.pipe()
    try:
        try:
            command_host.host_of(str(store.path)).fork_supervisor(process_id, launch, said)
        except OSError:
            return None
        finally:
            os.close(said)
        with selectors.DefaultSelector() as selector:
            selector.register(ready, selectors.EVENT_READ)
            if not selector.select(LAUNCH_SECONDS):
                return True
        answer = os.read(ready, 64)
        return None if answer == command_host.FORK_FAILED else answer == channel.READY_LINE
    finally:
        os.close(ready)


def _start_alone(store, process_id, launch, machine_id) -> bool:
    """As :func:`_start_forked`, with an interpreter of its own."""
    from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
    from openprogram.host.backend.base import spawned_on

    # On Windows the supervisor gets a console without a window rather than no
    # console (DETACHED_PROCESS): a virtual environment's python.exe only starts
    # the base interpreter, and Windows opens a console window for a console
    # program whose parent has none.
    try:
        supervisor = subprocess.Popen(
            _supervisor_command(store, process_id, launch),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=_PACKAGE_PARENT, **process_tree_popen_kwargs(),
        )
    except Exception as exc:
        raise SupervisorNotStarted(str(exc)) from exc
    # Counted on its machine while it lives, so switching the machine off lets the command finish
    # before its instance goes.
    spawned_on(machine_id, supervisor)
    supervisor.stdin.write(json.dumps(launch).encode("utf-8"))
    supervisor.stdin.close()
    answered = threading.Event()
    ready = []

    def follow():
        # The supervisor's one line says its record runs; the pipe
        # closing first says it ended before that. Then reap it if the
        # worker remains alive; its lifetime and output do not depend
        # on this optional local waiter.
        try:
            ready.append(supervisor.stdout.readline() == channel.READY_LINE)
        finally:
            answered.set()
            supervisor.stdout.close()
        supervisor.wait()

    threading.Thread(target=follow, daemon=True).start()
    return any(ready) if answered.wait(LAUNCH_SECONDS) else True


def control(store, process_id, kind, text=None, *, wait=True):
    """Queue a stop, interrupt or stdin write for the supervisor and wake it.

    With ``wait`` the call returns once the supervisor applied it (a stop:
    once the command ended), woken by the supervisor's ring rather than by
    looking again; it gives up after 8 s for a stop, 3 s otherwise.
    """
    command_id = store.command(process_id, kind, text)
    if command_id is None:
        return store.get(process_id)
    if not wait:
        channel.poke(store.get(process_id))
        return store.get(process_id)
    deadline = time.monotonic() + (8 if kind == "stop" else 3)
    # Connecting after the row is written is what wakes the supervisor.
    with channel.Watch(store.get(process_id)) as watch:
        while True:
            result = store.command_result(command_id)
            record = store.get(process_id)
            if result and result["status"] == "failed":
                raise RuntimeError(result["error"] or "process control failed")
            if result and result["status"] == "applied" and (kind != "stop" or record["status"] not in ACTIVE):
                return record
            remaining = deadline - time.monotonic()
            if remaining <= 0 or watch.ended:
                break
            watch.wait(min(remaining, channel.RESYNC_SECONDS))
    raise RuntimeError("process control is pending; inspect status before retrying")


def resize(store, process_id: str, rows: int, cols: int, *, wait: bool = True):
    """Resize the terminal of ``process_id``; a POSIX command also gets SIGWINCH."""
    if type(rows) is not int or type(cols) is not int or not (1 <= rows <= 500 and 1 <= cols <= 1000):
        raise ValueError("rows must be 1..500 and cols 1..1000")
    return control(store, process_id, "resize", json.dumps({"rows": rows, "cols": cols}), wait=wait)


def scoped_records(store, session_id):
    from openprogram.host import runtime_facts
    return store.list(session_id, runtime_facts.conversation_execution_ids(session_id))
