"""Keyboard shortcuts — the person's keybindings.json for the Web UI.

Endpoints:
  GET /api/keybindings   {path, overrides}: the file the terminal UI reads too
  PUT /api/keybindings   body = {changes: {action id: keys | null}} → the same
                         view; null removes an entry (back to the default),
                         every entry not named is kept

The file lives in :mod:`openprogram.state.user.keybindings`; how keys resolve is
``apps/web/lib/keybindings/core.ts``. A change, from here or from another
process (the terminal UI, an edit by hand), is announced as ``settings``.
"""
from __future__ import annotations

from typing import Any

from fastapi import Body
from fastapi.responses import JSONResponse

from .config import SETTINGS_TOPIC

#: The ``settings`` change key a change of keybindings.json is announced with.
KEYBINDINGS_KEY = "keybindings"


def watch_keybindings() -> None:
    """Tell the windows each time the file changes."""
    from openprogram.host._platform import changes
    from openprogram.state.user.keybindings import keybindings_path

    path = keybindings_path()
    # The key tells the windows it is this file, so other settings changes
    # do not make them read it again.
    changes.watch(path.parent, SETTINGS_TOPIC, names={path.name}, key=lambda _changed: KEYBINDINGS_KEY)


def register(app):
    watch_keybindings()

    # Plain functions: FastAPI runs them in its thread pool, off the loop.
    @app.get("/api/keybindings")
    def get_keybindings_api():
        from openprogram.state.user import keybindings

        try:
            return JSONResponse(keybindings.view())
        except keybindings.KeybindingsError as exc:
            return JSONResponse({"error": str(exc), "path": str(keybindings.keybindings_path())}, status_code=422)

    @app.put("/api/keybindings")
    def put_keybindings_api(body: Any = Body(default=None)):
        from openprogram.host._platform import changes as change_bus
        from openprogram.state.user import keybindings

        changes = body.get("changes") if isinstance(body, dict) else None
        if not isinstance(changes, dict):
            return JSONResponse({"error": "body must be {changes: {action: keys | null}}"}, status_code=400)
        try:
            keybindings.update_overrides(changes)
            result = keybindings.view()
        except keybindings.KeybindingsError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        change_bus.signal(SETTINGS_TOPIC, KEYBINDINGS_KEY)
        return JSONResponse(result)
