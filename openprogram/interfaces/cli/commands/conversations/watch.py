"""``openprogram sessions watch``: wait until a conversation is done, or needs you.

A person sees one line that says what it does and for how long. The exit code
tells a script what came of it: 0 it is done, 1 it still runs or failed, 3 it
waits for an answer.
"""
from __future__ import annotations

import sys
import time
from typing import Any

from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json
from openprogram.interfaces.cli.commands.conversations import targets

NEEDS_YOU = 3
#: Seconds one request waits while a live line is on the screen to refresh.
_SLICE = 2.0
#: How long a Worker that restarts may be away.
_AWAY = 30.0


def _doing(payload: dict[str, Any]) -> str:
    """What the conversation does now, as its plan or its running tool says."""
    from openprogram.interfaces.cli.print_mode.print_progress import now_text

    steps, tool = payload.get("steps") or {}, payload.get("tool") or {}
    if steps.get("current"):
        return f"{steps['current']} ({min(steps['done'] + 1, steps['total'])} of {steps['total']})"
    return now_text(str(tool.get("name") or ""), tool.get("input")) if tool.get("name") else ""


def _wait(target: str, timeout: int, live: terminal.Live) -> tuple[int, Any]:
    """The Worker's last answer about ``target``: its HTTP status and payload.
    Status 0 where no Worker runs."""
    from openprogram.interfaces.cli.commands.conversations.sessions import _try_worker_endpoint, _worker_http

    started, last_seen, named = time.monotonic(), 0.0, ""
    while True:
        left = timeout - (time.monotonic() - started)
        endpoint = _try_worker_endpoint()
        code, payload = 0, None
        if endpoint is not None:
            # Without a live line one request waits it all out, as it always did.
            part = max(1.0, min(_SLICE, left)) if live.animate else max(1.0, left)
            code, payload = _worker_http(endpoint, "POST", "/api/sessions/cross/watch",
                                         {"target": target, "timeout": part, "until_needs_input": True},
                                         timeout=part + 30)
        now = time.monotonic()
        if code == 0:
            if not last_seen or now - last_seen > _AWAY or now - started >= timeout:
                return (0, None) if not last_seen else (503, {"error": "OpenProgram stopped while this was waiting."})
            live.show(named or target, "waiting for OpenProgram to come back", since=started)
            time.sleep(1)
            continue
        last_seen = now
        if code != 200 or not isinstance(payload, dict) or not payload.get("timed_out") or now - started >= timeout:
            return code, payload
        if live.animate:
            sid = str(payload.get("session_id") or "")
            named = named or _name(sid or target)
            about = " · ".join(part for part in (targets.short_id(sid) if sid else "", _doing(payload)) if part)
            live.show(named, about, since=started)


def _name(session_id: str) -> str:
    from openprogram.interfaces.cli.commands.conversations.sessions import _title

    return _title(session_id)


def _stored(target: str) -> tuple[int, dict[str, Any]]:
    """Where no Worker runs nothing does: the latest answer as it is stored."""
    from openprogram.interfaces.server.routes.sessions import latest_reply_for_session, resolve_cross_target
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    run_sid, tip, err = resolve_cross_target(db, target, "", allow_archived=True)
    if err or not run_sid:
        return 404, {"error": err or f"Target {target!r} not found"}
    reply_text, resolved_head = latest_reply_for_session(db, run_sid, tip or None)
    return 200, {
        "ok": True, "kind": "session" if ":" not in target else "branch", "session_id": run_sid,
        "head_id": resolved_head, "status": "idle", "timed_out": False, "reply": reply_text,
    }


def _cmd_session_watch(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    timeout = max(1, int(getattr(args, "timeout", 300) or 300))
    started = time.monotonic()
    with terminal.Live() as live:
        code, payload = _wait(target, timeout, live)
    if code == 0:
        code, payload = _stored(target)
    if code != 200 or not isinstance(payload, dict):
        error = str((payload or {}).get("error") or f"Target {target!r} not found") if isinstance(payload, dict) else f"Worker returned HTTP {code}"
        if code == 503:
            return emit_error(error, as_json=as_json, hint="openprogram restart")
        return targets.missing(target, error, as_json=as_json, partial=True)
    asks = payload.get("status") == "needs_input"
    if as_json:
        emit_json(payload)
    elif terminal.is_tty(sys.stdout):
        _tell(payload, target, timeout, time.monotonic() - started)
    else:
        where = payload.get("session_id") or payload.get("execution_id") or target
        if payload.get("head_id"):
            where = f"{where}:{payload['head_id']}"
        print(f"[{payload.get('status', 'idle')}] {where}")
        said = payload.get("question") if asks else payload.get("reply")
        if said:
            print(said)
    return NEEDS_YOU if asks else 1 if payload.get("timed_out") or payload.get("failed") else 0


def _tell(payload: dict[str, Any], target: str, timeout: int, took: float) -> None:
    pen = terminal.style(sys.stdout)
    sid = str(payload.get("session_id") or "")
    short = targets.short_id(sid) if sid else target
    if payload.get("timed_out"):
        waited = terminal.clock(timeout).removesuffix(" 00s")
        terminal.say("idle", f"Still running after {waited}, so this stopped waiting. The run goes on.",
                     hint=f"openprogram sessions watch {short} --timeout {max(1800, timeout * 2)}")
        return
    asks = payload.get("status") == "needs_input"
    state = "needs_input" if asks else "failed" if payload.get("failed") else "done"
    about = pen.plain(" · ".join([short, *([terminal.clock(took)] if took >= 1 and not asks else [])]))
    title = terminal.clip(_name(sid) if sid else target, max(20, pen.width - 24), pen.ellipsis)
    print(f"{pen.mark(state)} {title}   {pen.dim(about)}")
    if asks:
        answer = f'openprogram sessions send {short} "..."'
        print(f"  {payload.get('question')}\n\n{pen.hint(answer)}")
    elif payload.get("reply"):
        print(f"\n{payload['reply']}")


__all__ = ["NEEDS_YOU"]
