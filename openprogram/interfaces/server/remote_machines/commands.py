"""Run the commands that the agent of a paired computer sends here (``bash`` with ``device``).

* ``POST /api/devices/command`` ``{conversation, command, workdir, tty, title,
  yield_time_ms}`` starts a command and answers after at most the yield time,
  like ``bash`` does: with what it has written and, while it runs, its id.
* The same with ``{conversation, session_id, chars, yield_time_ms}`` writes to
  it, interrupts it or waits on, like ``write_stdin``; ``{…, stop: true}`` ends it.

The answer is ``{id, running, status, exit_code, cwd, tty, detached, note,
output}``. The owner and the paired computers may call this, as they may open
a terminal here; an API key and a connection for one conversation may not.
A command runs under this computer's sandbox settings and deny rules, in the
person's folder when the caller names none, and belongs to the calling
conversation: no other one reaches it.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import limited_access, require_owner_route

router = APIRouter(tags=["devices"])


@router.post("/api/devices/command")
async def run_sent_command(request: Request) -> JSONResponse:
    _, no = require_owner_route(request, "system:reload")
    if no is not None:
        return no
    if limited_access(request.scope):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        body = json.loads(await request.body())
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "the request must be an object", "code": "invalid"}, status_code=400)
    device = str((request.scope.get("state") or {}).get("device_id") or "")
    answer, status = await asyncio.to_thread(serve, body, device)
    return JSONResponse(answer, status_code=status, headers={"Cache-Control": "no-store"})


def serve(body: dict[str, Any], device: str) -> tuple[dict[str, Any], int]:
    from openprogram.host.sandbox import SandboxPathDenied
    from openprogram.runtime.execution.run_control import as_conversation

    owner = f"paired:{device}:{body.get('conversation') or ''}"
    try:
        return as_conversation(owner, lambda: _said(_continued(body) if body.get("session_id") else _started(body))), 200
    except SandboxPathDenied as exc:
        return {"error": f"the sandbox of that computer does not allow it: {exc.violation}", "code": "sandbox"}, 403
    except PermissionError as exc:
        return {"error": str(exc), "code": "denied"}, 403
    except LookupError as exc:
        return {"error": str(exc.args[0] if exc.args else exc), "code": "gone"}, 404
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return {"error": str(exc) or type(exc).__name__, "code": "failed"}, 400


def _started(body: dict[str, Any]):
    from openprogram.host.backend.workdir import prepare_command
    from openprogram.programs.tools.files.bash import session

    command = str(body.get("command") or "")
    _allowed_here(command)
    workdir = str(body.get("workdir") or "").strip()
    folder = os.path.normpath(Path.home() / Path(workdir).expanduser())
    run_command, cwd, shown = prepare_command(
        command, folder if workdir else None, backend_id="local", worktree=_project_folder(folder))
    return session.run(command, cwd=cwd, run_command=run_command, tty=body.get("tty") is True,
                       yield_ms=session.clamp_exec_yield(body.get("yield_time_ms")), shown_cwd=shown,
                       title=str(body.get("title") or "") or None)


def _continued(body: dict[str, Any]):
    from openprogram.host.processes import ProcessStore, control
    from openprogram.host.processes.store import LIVE
    from openprogram.programs.tools.files.bash import session

    process_id = str(body["session_id"])
    if body.get("stop") is True:
        with ProcessStore().held() as store:
            record = session.find(store, process_id)
            if record is not None and record["status"] in LIVE:
                control(store, process_id, "stop")
    return session.write(process_id, str(body.get("chars") or ""), body.get("yield_time_ms"))


def _said(reply) -> dict[str, Any]:
    from openprogram.host.processes import ProcessStore
    from openprogram.programs.tools.files.bash.session import sandbox_denial

    record = reply.record
    if reply.running:
        # The other computer waits for its end; there is no conversation here that gets a notice of it.
        ProcessStore().update(record["id"], reported=True)
    blocked = ("The sandbox of that computer probably blocked this. Its settings are on that computer."
               if sandbox_denial(reply) else "")
    return {"id": record["id"], "running": reply.running, "status": record["status"], "exit_code": record["exit_code"],
            "cwd": record.get("cwd"), "tty": bool(record.get("tty")), "detached": record.get("detached") or 0,
            "note": "\n".join(filter(None, (reply.note, blocked))), "output": reply.output}


def _project_folder(folder: str) -> str:
    """The folder of the project that ``folder`` is in, else the person's: what a sandbox lets a command write to."""
    from openprogram.host.machines import LOCAL_ID
    from openprogram.state.store.project import project_store

    holds = [str(project.path) for project in project_store.list_projects()
             if project.path and not project.is_default and (project.machine_id or LOCAL_ID) == LOCAL_ID
             and Path(folder).is_relative_to(project.path)]
    return max(holds, key=len, default=str(Path.home()))


def _allowed_here(command: str) -> None:
    """This computer's own rules for commands: a deny rule refuses, and so does an ask rule, since nobody here is asked."""
    from openprogram.runtime.permissions.rule import holds_for, parse_rule
    from openprogram.state.user import config as user_config

    rules = ((user_config.read_config() or {}).get("tools") or {}).get("permission_rules") or {}
    for behavior in ("deny", "ask"):
        for raw in rules.get(behavior) or ():
            rule = parse_rule(str(raw))
            if rule.tool_name.lower() == "bash" and (
                    rule.pattern is None or holds_for(rule.pattern, {"command": command}) is not False):
                raise PermissionError(f"a permission rule of that computer does not let this command run unasked: {raw}")


__all__ = ["router", "serve"]
