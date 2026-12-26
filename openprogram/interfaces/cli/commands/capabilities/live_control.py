"""Look at or stop a Live Control session from the command line.

There is no ``start``: what a session does on the screen is shown by the
desktop App, which draws the border and the hints.
"""
from __future__ import annotations

from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_STATES = {
    "idle": "waiting for an instruction", "listening": "listening", "working": "operating", "paused": "paused",
    "connecting": "connecting", "error": "stopped at an error",
}
_JOBS = {
    "queued": "starting", "running": "working", "checking": "checking the screen", "done": "done",
    "missing": "not finished", "asking": "waiting for your answer", "open": "ended, not checked", "failed": "failed",
    "stopped": "stopped",
}
_MODES = {
    "background": "without your pointer", "dry-run": "shows where, operates nothing",
    "drive": "with the real pointer and keyboard",
}


def _request(method: str, path: str) -> tuple[int, dict]:
    status, payload = worker_client.request(
        worker_client.require_backend_endpoint(), method, path, direct=True, timeout=30)
    return status, payload if isinstance(payload, dict) else {}


def dispatch_live_control(args, parser) -> int:
    if not args.live_control_verb:
        parser.print_commands()
        return 2
    stopping = args.live_control_verb == "stop"
    status, payload = _request("POST", "/api/live-control/stop") if stopping else _request("GET", "/api/live-control/status")
    if status != 200:
        if payload.get("reason_code") == "live_control_not_enabled":
            return emit_error("Live Control is turned off. Turn it on in the App, under Applications.", as_json=args.json)
        return emit_error(str(payload.get("error") or f"OpenProgram's Worker answered {status}."), as_json=args.json)
    if args.json:
        emit_json(payload)
        return 0
    if stopping:
        print("Live Control stopped." if payload.get("stopped") else "Live Control was not on.")
        return 0
    session = payload.get("active")
    if session:
        print(f"Live Control: on, {_STATES.get(session.get('state'), session.get('state'))}")
        print(f"Mode:         {_MODES.get(session.get('mode'), session.get('mode'))}")
        print(f"Model:        {session.get('planner_model') or '-'}")
        if job := session.get("job"):
            detail = job.get("doing") or job.get("missing")
            print(f"Work:         {_JOBS.get(job.get('status'), job.get('status'))}{f' ({detail})' if detail else ''}")
        print("Stop it with: openprogram live-control stop")
    elif payload.get("available"):
        print("Live Control: off. Start it in the App: the + menu of the message box, the tray icon, or its shortcut.")
    else:
        print(f"Live Control: cannot start. {payload.get('reason') or ''}".rstrip())
    return 0
