"""Authenticated interface presence and request-scoped operation receipts."""
import json

from openprogram.programs._host.framework.interface import register_window, result


async def changes_since(ws, cmd: dict):
    """What changed since a window loaded, asked as its socket first opens.

    The window read over HTTP before the socket was up, so changes of that
    time reached no one. It reads again only the topics named here; when
    this Worker cannot tell (``complete`` false), it reads everything.
    """
    from openprogram.host._platform import changes

    try:
        seconds = float(cmd.get("seconds") or 0)
    except (TypeError, ValueError):
        seconds = float("inf")
    missed = changes.changed_since(seconds) if seconds != float("inf") else None
    await ws.send_text(json.dumps({"type": "changes_since", "data": {
        "complete": missed is not None, "changes": missed or []}}))


async def reminder_shown(ws, cmd: dict):
    """The desktop App showed a reminder's or report's system notification itself."""
    from openprogram.runtime.scheduler import reminders

    reminders.shown(str(cmd.get("id") or ""))


ACTIONS = {
    'changes_since': changes_since,
    'framework_interface_register': register_window,
    'framework_interface_result': result,
    'reminder_shown': reminder_shown,
}
