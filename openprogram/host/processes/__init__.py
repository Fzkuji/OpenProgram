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


def _supervisor_command(store, process_id, launch):
    # The supervisor needs the standard library and this package, which it finds
    # in its working folder (``start``): reading the environment's .pth files
    # would cost more than the rest of its start. Only a Postgres store needs
    # an installed driver, and PYTHONSAFEPATH keeps the working folder out.
    options = ["-S"] if (os.name == "posix" and not uses_postgres()
                         and not os.environ.get("PYTHONSAFEPATH")) else []
    command = [sys.executable, *options, "-m", "openprogram.host.processes.supervisor", str(store.path), process_id]
    if not sys.platform.startswith("linux"):
        return command
    # setsid does not move a child out of a systemd service's cgroup. Keep
    # worker KillMode untouched and assign only this supervisor to a new scope.
    cgroups = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    services = [part for line in cgroups.splitlines() for part in line.split(":", 2)[-1].split("/")
                if part.endswith(".service") and not part.startswith("user@")]
    if not services:
        return command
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


def start(command, cwd=None, *, store=None, tty=False, run_command=None):
    """Launch ``command`` under a detached supervisor.

    ``run_command`` is what the shell actually runs when it differs from the
    command shown and recorded (a workdir prefix, for instance).
    """
    from openprogram.host.machines import get_active_backend
    from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
    from openprogram.host.backend.base import spawned_on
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
    launch = backend.spawn_spec(run_command or command, cwd=cwd)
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
    # On Windows the supervisor gets a console without a window rather than no
    # console (DETACHED_PROCESS): a virtual environment's python.exe only starts
    # the base interpreter, and Windows opens a console window for a console
    # program whose parent has none.
    options = process_tree_popen_kwargs()
    supervisor = None
    try:
        supervisor = subprocess.Popen(
            _supervisor_command(store, record["id"], launch),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=_PACKAGE_PARENT, **options,
        )
        # Counted on its machine while it lives, so switching the machine off lets the command finish
        # before its instance goes.
        spawned_on(backend.machine_id, supervisor)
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
        answered.wait(LAUNCH_SECONDS)
        record = store.get(record["id"])
        if answered.is_set() and not any(ready) and record["status"] == "starting":
            store.update(record["id"], status="unknown", ended_at=None, lost_at=time.time())
    except Exception:
        # Once a supervisor was created, its child may exist even if the
        # launch acknowledgement was lost. Only failed Popen proves no child.
        store.update(record["id"], status="failed" if supervisor is None else "unknown",
                     ended_at=time.time() if supervisor is None else None,
                     lost_at=None if supervisor is None else time.time())
        raise
    return store.get(record["id"])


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
