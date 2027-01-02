"""Authenticated interface presence and request-scoped operation receipts.

The first two frames of every page are answered here, one of them before its
conversation list. The module is therefore imported without the Programs,
which take the first seconds of a start; only the window's registration and
its receipts, which belong to them, load them.
"""
import asyncio
import json

from openprogram.host import runtime_facts
from openprogram.interfaces.server import client_language


async def _windows():
    await asyncio.to_thread(runtime_facts.load_programs)
    from openprogram.programs._host.framework import interface

    return interface


async def register_window(ws, cmd: dict):
    await (await _windows()).register_window(ws, cmd)


async def result(ws, cmd: dict):
    await (await _windows()).result(ws, cmd)


async def changes_since(ws, cmd: dict):
    """What changed since a window loaded, asked as its socket first opens.

    The window read over HTTP before the socket was up, so changes of that
    time reached no one. It reads again only the topics named here; when
    this Worker cannot tell (``complete`` false), it reads everything.
    """
    from openprogram.host._platform import changes

    try:
        seconds, margin = float(cmd.get("seconds") or 0), float(cmd.get("margin") or 0)
    except (TypeError, ValueError):
        seconds = margin = float("inf")
    missed = changes.changed_since(seconds, margin=min(margin, seconds)) if seconds != float("inf") else None
    await ws.send_text(json.dumps({"type": "changes_since", "data": {
        "complete": missed is not None, "changes": missed or []}}))


def _ready_windows():
    runtime_facts.load_programs()
    from openprogram.programs._host.ui import windows

    return windows


async def application_windows(ws, cmd: dict):
    """The applications this window shows now, all of them; sent on each change and each connection."""
    asked = cmd.get("applications")
    named = [each for each in asked if isinstance(each, str)][:256] if isinstance(asked, list) else []
    windows = await asyncio.to_thread(_ready_windows)
    app = getattr(ws, "app", None)
    service = getattr(app.state, "applications", None) if app is not None else None
    # Before the service is up nothing is kept ready; it asks who shows what.
    (service.shown_by if service is not None else windows.show)(ws, named)


def _load_office_live():
    from .files import office_live

    return office_live


async def office_live_register(ws, cmd: dict):
    office_live = await asyncio.to_thread(_load_office_live)
    await office_live.handle_office_live_register(ws, cmd)


async def office_live_result(ws, cmd: dict):
    office_live = await asyncio.to_thread(_load_office_live)
    await office_live.handle_office_live_result(ws, cmd)


ACTIONS = {
    'application_windows': application_windows,
    'changes_since': changes_since,
    'client_language': client_language.changed,
    'framework_interface_register': register_window,
    'framework_interface_result': result,
    'office_live_register': office_live_register,
    'office_live_result': office_live_result,
}
