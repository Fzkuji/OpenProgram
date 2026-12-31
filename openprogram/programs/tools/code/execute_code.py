"""execute_code tool — run a Python snippet in a fresh subprocess.

Runs the code in a separate Python subprocess so the agent can perform
scratch computation and data processing without shell-quoting requirements.
Captures stdout + stderr + exit code + elapsed seconds.

Why a subprocess (not exec() in-process):
  * prints don't leak into the parent's streams
  * faulty snippets can't trash the agent's globals / threads
  * native crashes (segfault) don't take the agent down
  * timeouts are enforceable

Security boundary:
  * the local backend uses the configured host-native OpenProgram sandbox
    through ``LocalBackend.run``
  * Docker and SSH backends execute inside their configured external boundary

Inspired by hermes-agent's ``code_execution_tool`` but trimmed:
no Modal / no Docker integration, just local Python. Users who want
those can swap the subprocess call for their own runner.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any

from openprogram.programs._authoring.helpers import read_int_param, read_string_param
from openprogram.programs._host.runtime import ToolReturn, function
import logging

_log = logging.getLogger(__name__)


NAME = "execute_code"

DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 600.0
MAX_OUTPUT_BYTES = 256 * 1024  # captured streams are truncated past this

DESCRIPTION = (
    "Run a Python snippet in a fresh subprocess and return stdout + "
    "stderr + exit code + elapsed time. Isolated from the agent's "
    "own process. The local backend applies the configured OpenProgram "
    "sandbox; Docker and SSH use their configured execution boundary. "
    "By default it runs in OpenProgram's own Python, which has the standard "
    "library, pypdf and Pillow, and no numpy, pandas or matplotlib: for data "
    "analysis or plotting pass `python`, the interpreter of an environment "
    "that has them, or use bash with the project's Python."
)


SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python source to run."},
            "timeout": {
                "type": "number",
                "description": f"Seconds (default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT}).",
            },
            "cwd": {
                "type": "string",
                "description": "Absolute directory to run in. Default: agent's cwd.",
            },
            "python": {
                "type": "string",
                "description": "Path of the Python interpreter to run. Default: OpenProgram's own.",
            },
        },
        "required": ["code"],
    },
}


def _truncate(stream: bytes) -> tuple[str, bool]:
    if len(stream) <= MAX_OUTPUT_BYTES:
        return stream.decode("utf-8", errors="replace"), False
    return stream[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"), True


def execute(
    code: str | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
    python: str | None = None,
    **kw: Any,
) -> str | ToolReturn:
    code = code or read_string_param(kw, "code", "source", "script")
    timeout = float(
        read_int_param(kw, "timeout") or (timeout if timeout is not None else DEFAULT_TIMEOUT)
    )
    cwd = cwd or read_string_param(kw, "cwd", "working_dir")
    python = python or read_string_param(kw, "python", "interpreter")

    if not code:
        return "Error: `code` is required."
    timeout = max(1.0, min(timeout, MAX_TIMEOUT))
    if cwd and not os.path.isabs(cwd):
        return f"Error: cwd must be absolute, got {cwd!r}."

    # Pick execution path based on the active backend. Local gets the
    # tempfile treatment so stack traces name a real filename (``-c``
    # / ``<stdin>`` frames read as <string>); remote backends fall
    # back to ``python -`` + stdin since the tempfile lives on the
    # host filesystem and isn't reachable from docker/ssh.
    from openprogram.host.backend import LocalBackend, keeps_own_files
    from openprogram.host.backend.workdir import prepare_command
    from openprogram.host.machines import get_active_backend
    from openprogram.host._platform.command_shell import resolve_shell
    from openprogram.host.sandbox import SandboxPathDenied, resolve_policy, unconfined_note
    from openprogram.runtime.permissions import refusal
    from openprogram.state.store.snapshot.checkpoint.helpers import (
        note_unrecorded_changes, prepare_bash_checkpoint, record_bash_mutations,
    )
    from openprogram.state.worktree.context import current_worktree_path

    backend = get_active_backend()
    if not python:
        python = sys.executable if isinstance(backend, LocalBackend) else "python3"
    started = time.time()
    sandbox_error = None
    note = ""

    if isinstance(backend, LocalBackend):
        if cwd and not os.path.isdir(cwd):
            return f"Error: cwd does not exist: {cwd}"
        worktree = current_worktree_path()
        try:
            _, run_cwd, _ = prepare_command(
                "",
                cwd,
                backend_id=backend.backend_id,
                worktree=worktree,
            )
        except SandboxPathDenied as exc:
            raise refusal.sandbox("execute_code", exc.violation) from exc
        except (OSError, ValueError, RuntimeError) as exc:
            return ToolReturn(text=f"Error: invalid cwd: {exc}", is_error=True)

        # Stage the script inside the validated workspace root (run_cwd) rather
        # than an unvalidated caller-supplied cwd, so sandboxed execution never
        # triggers unsandboxed host writes outside the workspace.
        stage_dir = run_cwd or os.getcwd()
        before = prepare_bash_checkpoint(stage_dir, worktree=worktree, tool=NAME)
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", prefix=".openprogram-execute-",
            dir=stage_dir, delete=False, encoding="utf-8",
        ) as f:
            f.write(code)
            script_path = f.name
        try:
            inner_cmd, run_cwd, _ = prepare_command(
                resolve_shell(policy=resolve_policy()).program_line([python, script_path]),
                cwd,
                backend_id=backend.backend_id,
                worktree=worktree,
            )
            completed = backend.run(
                inner_cmd,
                timeout=timeout,
                cwd=run_cwd,
            )
            if completed.timed_out:
                elapsed = time.time() - started
                return ToolReturn(text=(
                    f"Error: timed out after {timeout:.1f}s "
                    f"(elapsed {elapsed:.1f}s)\n\n"
                    f"## stdout (partial)\n{completed.stdout[:4000]}\n\n"
                    f"## stderr (partial)\n{completed.stderr[:4000]}"
                ), is_error=True)
            note = unconfined_note()
            return_code = completed.exit_code
            sandbox_error = completed.sandbox_error
            stdout_b = completed.stdout.encode("utf-8")
            stderr_b = completed.stderr.encode("utf-8")
        finally:
            try:
                os.unlink(script_path)
            except OSError:
                pass
            record_bash_mutations(stage_dir, before, tool=NAME)
    elif not getattr(backend, "spawns", True):
        # No process to write to: the source is an argument. A Windows peer
        # runs exactly this form in OpenProgram's own interpreter.
        try:
            shell_cmd, run_cwd, _ = prepare_command(
                f"{shlex.quote(python)} -X utf8 -c {shlex.quote(code)}",
                cwd,
                backend_id=backend.backend_id,
                worktree=current_worktree_path(),
            )
        except SandboxPathDenied as exc:
            raise refusal.sandbox("execute_code", exc.violation) from exc
        except (OSError, ValueError, RuntimeError) as exc:
            return ToolReturn(text=f"Error: invalid cwd: {exc}", is_error=True)
        if keeps_own_files(backend):
            note_unrecorded_changes("other_machine")
        completed = backend.run(shell_cmd, timeout=timeout, cwd=run_cwd)
        if completed.timed_out:
            return ToolReturn(text=(
                f"Error: timed out after {time.time() - started:.1f}s via {backend.backend_id}\n\n"
                f"## stdout (partial)\n{completed.stdout[:4000]}\n\n"
                f"## stderr (partial)\n{completed.stderr[:4000]}"
            ), is_error=True)
        return_code = completed.exit_code
        stdout_b = completed.stdout.encode("utf-8")
        stderr_b = completed.stderr.encode("utf-8")
    else:
        # Non-local: spawn python reading from stdin, pipe code in.
        # backend.spawn merges stderr into stdout (see Backend contract),
        # so stderr_b ends up empty; stack traces still appear in stdout
        # which is fine for the combined display below.
        shell_cmd = f"{shlex.quote(python)} -"
        if cwd:
            try:
                shell_cmd, _, _ = prepare_command(
                    shell_cmd,
                    cwd,
                    backend_id=backend.backend_id,
                    worktree=current_worktree_path(),
                )
            except SandboxPathDenied as exc:
                raise refusal.sandbox("execute_code", exc.violation) from exc
            except (OSError, ValueError, RuntimeError) as exc:
                return ToolReturn(text=f"Error: invalid cwd: {exc}", is_error=True)
        folder = backend.host_folder(cwd)  # What a container has mounted of this computer.
        before = prepare_bash_checkpoint(folder, worktree=current_worktree_path(), tool=NAME)
        if keeps_own_files(backend):
            note_unrecorded_changes("other_machine")
        marked = getattr(backend, "marked", None)
        shell_cmd, ending = marked(shell_cmd) if marked is not None else (shell_cmd, None)
        try:
            proc = backend.spawn(shell_cmd)
            stdout_text, _ = proc.communicate(input=code, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            elapsed = time.time() - started
            still = ""
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                # The process may have exited at the deadline; partial output is still returned.
                _log.debug("timed-out code process not killed", exc_info=True)
            finally:
                if ending is not None:
                    # The end of the client does not end the program on its machine.
                    from openprogram.host.processes.supervisor import end_on_machine

                    if not end_on_machine(ending):
                        still = "\nThe program could not be ended there and may still be running."
                for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            partial = (e.stdout or "") if isinstance(e.stdout, str) \
                      else (e.stdout or b"").decode("utf-8", errors="replace")
            return ToolReturn(text=(
                f"Error: timed out after {timeout:.1f}s "
                f"(elapsed {elapsed:.1f}s) via {backend.backend_id}{still}\n\n"
                f"## stdout (partial)\n{partial[:4000]}"
            ), is_error=True)
        finally:
            record_bash_mutations(folder, before, tool=NAME)
        return_code = proc.returncode
        stdout_b = stdout_text.encode("utf-8") if isinstance(stdout_text, str) \
                   else (stdout_text or b"")
        stderr_b = b""

    elapsed = time.time() - started
    out_text, out_truncated = _truncate(stdout_b)
    err_text, err_truncated = _truncate(stderr_b)
    suffix = f" backend={backend.backend_id}" if backend.backend_id != "local" else ""
    parts = [
        f"# execute_code exit={return_code} elapsed={elapsed:.2f}s{suffix}",
        *([note] if note else []),
        "",
        "## stdout" + (" (truncated)" if out_truncated else ""),
        out_text or "(empty)",
    ]
    if stderr_b:
        parts += [
            "",
            "## stderr" + (" (truncated)" if err_truncated else ""),
            err_text or "(empty)",
        ]
    text = "\n".join(parts)
    if sandbox_error == "denied":
        from openprogram.host.sandbox import WRITE_LIMIT_DENIAL, denial_backend, limits_writing_only
        return ToolReturn(
            text=f"{text}\n{WRITE_LIMIT_DENIAL}" if limits_writing_only() else text,
            is_error=True,
            json_data={
                "sandbox": {
                    "kind": sandbox_error,
                    "backend": denial_backend(),
                }
            },
        )
    if return_code != 0:
        return ToolReturn(text=text, is_error=True)
    return text



# Register as an AgentTool. ``execute`` stays a plain callable so any
# existing import-and-call sites keep working; the return value (an
# AgentTool) is discarded — it's already in the registry.
function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=['core'],
    unsafe_in=["plan"],
    path_params={},
)(execute)

__all__ = ["NAME", "SPEC", "execute", "DESCRIPTION"]
