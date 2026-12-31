"""bash function — run a shell command; a long one keeps running as a session.

Single source of truth: the @function decorator builds an AgentTool from
this function's signature + docstring.
"""

from __future__ import annotations

import json

from openprogram.host.machines import get_active_backend
from openprogram.programs._host.runtime import function
from openprogram.state.worktree.context import current_worktree_path

from .prompt import DEFAULT_MAX_TIMEOUT_MS, DESCRIPTION, DEVICE_LINE
from openprogram.host.backend.workdir import prepare_command
from openprogram.host.sandbox import SandboxPathDenied
from openprogram.runtime.permissions import refusal, tool_profiles
from openprogram.runtime.permissions.rule import bash_reads_only

tool_profiles.register("bash", tool_profiles.ToolProfile(reads_only=bash_reads_only))


def _describe() -> dict:
    """``device`` only while another computer is paired, with its name."""
    from openprogram.programs.tools import paired_computer

    named = paired_computer.names()
    if not named:
        return {"parameters": paired_computer.parameters_without("bash", "device")}
    return {"description": f"{DESCRIPTION}{DEVICE_LINE.format(named=named)}"}


# Bash output can be huge (find /, full log dump). 7,500 weight is about
# Claude Code's 30,000-character BashTool cap in English. The agent loop
# saves the complete output to a file the result names, so the model can
# read the part it needs.
@function(
    name="bash",
    description=DESCRIPTION,
    max_result_weight=7_500,
    toolset=["core"],
    unsafe_in=["plan"],  # hidden in plan mode
    describe=_describe,
    # workdir is resolved and checked in prepare_command against the ORIGINAL
    # workspace; generic parameter checks cannot resolve remote filesystem paths.
    # Commands still pass through the backend / OS sandbox.
    path_params={},
    url_params=[],
)
def bash(command: str,
        description: str | None = None,
        workdir: str | None = None,
        yield_time_ms: int | None = None,
        tty: bool = False,
        sandbox_permissions: str | None = None,
        justification: str | None = None,
        device: str | None = None,
        on_update=None) -> str:
    """Run a shell command via the active backend (local / docker / ssh).

    Args:
        command: Shell command.
        description: Short UI label.
        workdir: One-call cwd (literal).
        yield_time_ms: Wait ms (250-30000, default 30000).
        tty: Local PTY for write_stdin input.
        sandbox_permissions: "require_escalated" to run unsandboxed.
        justification: 1-sentence reason for escalation.
        device: Paired computer to run it on (omit = here).
    """
    from openprogram.host.backend import keeps_own_files
    from openprogram.host.processes import current_owner
    from openprogram.state.store.snapshot.checkpoint.helpers import (
        note_unrecorded_changes,
        prepare_bash_checkpoint,
        record_bash_mutations,
    )

    if not (command or "").strip():
        return "Error: command is empty. Pass the shell command to run in command."
    if (device or "").strip():
        return _run_there(device, command, workdir, yield_time_ms, tty, description, on_update)
    backend = get_active_backend()
    # Validate sandbox path permissions BEFORE any checkpoint directory scan.
    prepared: tuple[object, object, object] | None = None
    try:
        prepared = prepare_command(
            command, workdir, backend_id=backend.backend_id,
            worktree=current_worktree_path(),
        )
    except SandboxPathDenied as exc:
        raise refusal.sandbox("bash", exc.violation) from exc
    except (OSError, ValueError, RuntimeError):
        prepared = None

    pure_read = bash_reads_only({
        "command": command,
        "workdir": workdir,
        "tty": tty,
        "sandbox_permissions": sandbox_permissions,
    })
    chk_dir = None
    pre_state = None
    if not pure_read and getattr(backend, "backend_id", "") == "local" and prepared is not None:
        import os

        _pcmd, pre_run_cwd, pre_start_cwd = prepared
        eff_wd = pre_start_cwd or pre_run_cwd or current_worktree_path() or os.getcwd()
        if eff_wd and not os.path.isabs(str(eff_wd)):
            base_wd = current_worktree_path() or os.getcwd()
            eff_wd = os.path.abspath(os.path.join(str(base_wd), str(eff_wd)))
        chk_dir = str(eff_wd)
        pre_state = prepare_bash_checkpoint(chk_dir, worktree=current_worktree_path())
    elif not pure_read and prepared is not None:
        # A container has folders of this computer mounted, and its commands change them like local ones.
        chk_dir = backend.host_folder(prepared[2])
        pre_state = prepare_bash_checkpoint(chk_dir, worktree=current_worktree_path())

    left: str | None = None
    try:
        try:
            current_owner()
        except RuntimeError:
            # No conversation to own a session (a script or test calling the
            # tool directly): run to completion as a plain subprocess.
            return _run_once(command, workdir, on_update=on_update, prepared=prepared)
        if not getattr(backend, "spawns", True):
            return _run_once(command, workdir, tty=tty, prepared=prepared)
        res = _run_session(command, workdir, yield_time_ms, tty, description, on_update=on_update, prepared=prepared)
        details = getattr(res, "details", None) or {}
        left = details.get("session_id") if details.get("running") else None
        return res
    finally:
        if not pure_read:
            if keeps_own_files(backend):
                note_unrecorded_changes("other_machine")
            else:
                record_bash_mutations(chk_dir, pre_state, still_running=left is not None, command=left)


def _run_there(device, command, workdir, yield_time_ms, tty, title, on_update):
    """The command on another computer of the person (``paired_computer``)."""
    from openprogram.models.providers.types import AgentToolResult, TextContent
    from openprogram.operations.own_computers.computer import Away
    from openprogram.programs.tools import paired_computer
    from openprogram.state.store.snapshot.checkpoint.helpers import note_unrecorded_changes

    if not bash_reads_only({"command": command, "workdir": workdir, "tty": tty}):
        note_unrecorded_changes("other_machine")
    try:
        return session_result(paired_computer.run_command(
            device, command, workdir=workdir, tty=bool(tty), title=title, yield_time_ms=yield_time_ms, on_update=on_update))
    except Away as exc:
        return AgentToolResult(content=[TextContent(text=f"Error: {exc.message}")], details={"error": exc.code},
                               is_error=True)


def _run_session(command, workdir, yield_time_ms, tty, description=None, *, on_update=None, prepared=None):
    from openprogram.models.providers.types import AgentToolResult
    from openprogram.models.providers.types import TextContent

    from . import session

    backend = get_active_backend()
    start_cwd = None
    try:
        run_command, run_cwd, start_cwd = (
            prepared
            if prepared is not None
            else prepare_command(
                command, workdir, backend_id=backend.backend_id,
                worktree=current_worktree_path(),
            )
        )
        reply = session.run(command, cwd=run_cwd, run_command=run_command, tty=bool(tty),
                            yield_ms=session.clamp_exec_yield(yield_time_ms), shown_cwd=start_cwd,
                            title=description, on_update=on_update)
    except SandboxPathDenied as exc:
        raise refusal.sandbox("bash", exc.violation) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        return AgentToolResult(
            content=[TextContent(text=f"Error: shell launch failed: {exc}")],
            details={"backend": backend.backend_id, "cwd": start_cwd,
                     "error": type(exc).__name__},
            is_error=True,
        )
    return session_result(reply)


def session_result(reply):
    """The tool result for one bash or write_stdin reply."""
    from openprogram.models.providers.types import AgentToolResult
    from openprogram.models.providers.types import TextContent

    from .session import sandbox_denial

    record = reply.record
    text = reply.text()
    details = {"session_id": record["id"], "running": reply.running,
               "exit_code": record["exit_code"], "status": record["status"],
               "backend": record.get("backend_id"), "cwd": record.get("cwd"),
               "tty": bool(record.get("tty"))}
    denial = sandbox_denial(reply)
    if denial:
        text += "\n" + denial
        from openprogram.host.sandbox import denial_backend
        details["sandbox"] = {"kind": "denied", "backend": denial_backend()}
        if denial.startswith("sandbox blocked network"):
            details["sandbox"]["rule"] = "network"
        elif denial.startswith("sandbox blocked macOS system/GUI/GPU"):
            details["sandbox"]["rule"] = "host_services"
    failed = not reply.running and (record["status"] != "exited" or record["exit_code"] != 0)
    return AgentToolResult(content=[TextContent(text=text)], details=details, is_error=failed)


def _run_once(command, workdir, *, tty=False, on_update=None, prepared=None):
    # A difference around the command is recorded as observed, never as an
    # exact mutation: only trusted file-mutating tools create those.
    timeout_sec = DEFAULT_MAX_TIMEOUT_MS / 1000.0

    from openprogram.models.providers.types import AgentToolResult
    from openprogram.models.providers.types import TextContent

    backend = get_active_backend()
    timeout_sec = min(timeout_sec, getattr(backend, "max_run_seconds", None) or timeout_sec)
    # A cwd override belongs to this call, never the worktree ContextVar or
    # the Python process. Consecutive and parallel calls remain independent.
    start_cwd = None
    try:
        if tty:
            raise ValueError("tty needs the local backend")
        run_command, run_cwd, start_cwd = (
            prepared
            if prepared is not None
            else prepare_command(
                command, workdir, backend_id=backend.backend_id,
                worktree=current_worktree_path(),
            )
        )
        result = backend.run(run_command, timeout=timeout_sec, cwd=run_cwd)
    except SandboxPathDenied as exc:
        raise refusal.sandbox("bash", exc.violation) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        return AgentToolResult(
            content=[TextContent(text=f"Error: shell launch failed: {exc}")],
            details={"backend": backend.backend_id, "cwd": start_cwd,
                     "error": type(exc).__name__},
            is_error=True,
        )
    location_key = "cwd=" if backend.backend_id == "local" else "requested_cwd="
    location = location_key + (json.dumps(start_cwd, ensure_ascii=False)
                         if start_cwd is not None else "(backend default)")

    if result.timed_out:
        text = (
            f"[timeout after {timeout_sec:.1f}s via {backend.backend_id}]\n"
            f"{location}\n"
            f"--- stdout (partial) ---\n{result.stdout}\n"
            f"--- stderr (partial) ---\n{result.stderr}"
        )
        if not getattr(backend, "spawns", True):
            text += "\n(This machine keeps no command running after the call that started it.)"
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={
                "timeout": True,
                "exit_code": result.exit_code,
                "backend": backend.backend_id,
                "cwd": start_cwd,
            },
            is_error=True,
        )

    parts = [f"exit_code={result.exit_code}"]
    if backend.backend_id != "local":
        parts[0] += f" (backend={backend.backend_id})"
    parts.append(location)
    if backend.backend_id == "local":
        from openprogram.host.sandbox import unconfined_note
        parts.extend(filter(None, (unconfined_note(),)))
    if result.stdout:
        parts.append(f"--- stdout ---\n{result.stdout.rstrip()}")
    if result.stderr:
        parts.append(f"--- stderr ---\n{result.stderr.rstrip()}")
    text = "\n".join(parts)
    if result.sandbox_error == "denied":
        from openprogram.host.sandbox import (
            denial_backend, host_service_denial_text, named_denial_text, network_denial_text,
        )
        if result.sandbox_rule == "network":
            denial_msg = network_denial_text()
        elif result.sandbox_rule == "host_services":
            denial_msg = host_service_denial_text()
        else:
            denial_msg = named_denial_text(result.sandbox_path, result.sandbox_rule)
        text = text + "\n" + denial_msg
        sandbox = {
            "kind": result.sandbox_error,
            "backend": denial_backend(),
        }
        if result.sandbox_path:
            sandbox["path"] = result.sandbox_path
        if result.sandbox_rule:
            sandbox["rule"] = result.sandbox_rule
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={"sandbox": sandbox, "cwd": start_cwd},
            is_error=True,
        )
    if result.exit_code != 0:
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={
                "exit_code": result.exit_code,
                "backend": backend.backend_id,
                "cwd": start_cwd,
            },
            is_error=True,
        )
    return text
