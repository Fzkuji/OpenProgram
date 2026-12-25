"""``openprogram sessions watch``: wait until a conversation is done, or needs you.

A person sees one line that says what it does and for how long. The exit code
tells a script what came of it: 0 it is done, 1 it still runs or failed, 3 it
waits for an answer.
"""
from __future__ import annotations

import sys
import time
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json
from openprogram.interfaces.cli.commands.conversations import session_receipts, targets

NEEDS_YOU = 3
#: Seconds one request waits while a live line is on the screen to refresh.
_SLICE = 2.0


def _doing(payload: dict[str, Any]) -> str:
    """What the conversation does now, as its plan or its running tool says."""
    from openprogram.interfaces.cli.print_mode.print_progress import now_text

    steps, tool = payload.get("steps") or {}, payload.get("tool") or {}
    if steps.get("current"):
        step = min(steps["done"] + 1, steps["total"])
        return tr(f"{steps['current']} ({step} of {steps['total']})", f"{steps['current']}（第 {step} 步，共 {steps['total']} 步）")
    return now_text(str(tool.get("name") or ""), tool.get("input")) if tool.get("name") else ""


def _wait(target: str, timeout: int, live: terminal.Live) -> dict[str, Any]:
    """Continue only when the Worker explicitly reports a still-running target."""
    from openprogram.interfaces.cli.commands.conversations.sessions import _session_http, _try_worker_endpoint

    endpoint = _try_worker_endpoint()
    if endpoint is None:
        raise session_receipts.WorkerError(tr("Watching a run requires the Worker. Use sessions read for stored history.",
                                              "跟踪运行需要 Worker。查看已保存的记录请用 sessions read。"))
    started, named = time.monotonic(), ""
    while True:
        left = timeout - (time.monotonic() - started)
        part = max(1.0, min(_SLICE, left)) if live.animate else max(1.0, left)
        payload = _session_http(endpoint, "POST", "/api/sessions/cross/watch",
                                {"target": target, "timeout": part, "until_needs_input": True},
                                target=target, timeout=part + 30)
        if not payload["timed_out"] or time.monotonic() - started >= timeout:
            return payload
        if live.animate:
            sid = payload["session_id"]
            named = named or _name(sid)
            about = " · ".join(part for part in (targets.short_id(sid), _doing(payload)) if part)
            live.show(named, about, since=started)


def _name(session_id: str) -> str:
    from openprogram.interfaces.cli.commands.conversations.sessions import _title

    return _title(session_id)


@session_receipts.report_errors
def _cmd_session_watch(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    timeout = max(1, int(getattr(args, "timeout", 300) or 300))
    started = time.monotonic()
    with terminal.Live() as live:
        payload = _wait(target, timeout, live)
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
        terminal.say("idle", tr(f"Still running after {waited}, so this stopped waiting. The run goes on.",
                                f"等待 {waited} 后仍在运行，已停止等待。运行会继续。"),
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
