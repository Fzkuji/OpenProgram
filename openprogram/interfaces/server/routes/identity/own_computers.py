"""The person's own paired computers: one setup on all of them, and conversations that move between them.

Endpoints, all for the owner alone. The pages, the terminal and the command
line of this computer ask:
  GET   /api/own-computers                        the computers, the last runs, the moves
  POST  /api/own-computers/machines/{id}/compare  {kinds} → what differs; writes nothing
  POST  /api/own-computers/machines/{id}/difference {item} → both texts of one item
  POST  /api/own-computers/machines/{id}/sync     {kinds, choices, on} → what became of it
  PATCH /api/own-computers/machines/{id}          {on}
  POST  /api/own-computers/runs/{id}/undo
  POST  /api/own-computers/moves/plan             {session_id, machine_id, way}
  POST  /api/own-computers/moves                  {session_id, machine_id, way, choice}
  POST  /api/own-computers/moves/{id}/again, /cancel
  POST  /api/own-computers/stay                   {session_id} → its copy here is used after all

A paired computer asks, with the device credential it got when it was paired; keys go only to one that is among
the person's own (``_is_own``):
  POST  …/catalog, /contents, /check, /take, /undo          the setup
  POST  …/arrivals/look, /arrivals; PUT …/arrivals/{id}/files/{name};
  POST  …/arrivals/{id}/finish; DELETE …/arrivals/{id}      a conversation comes here
  POST  …/departures/look, /departures/{id}; GET …/departures/{id}/files/{name};
  POST  …/departures/{id}/left; DELETE …/departures/{id}    one is fetched from here

A refusal is ``{"error", "code"}``. The work is in :mod:`openprogram.operations.own_computers`.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from openprogram.interfaces.server.rbac import limited_access, require_owner_route

_log = logging.getLogger(__name__)
_ROOT = "/api/own-computers"
_READ, _WRITE = "system:read", "system:reload"


def _is_open_way(request: Request) -> bool:
    """Whether others in the network could read this request."""
    from openprogram.host.security.backend_endpoint import is_loopback_host

    client = request.client.host if request.client else ""
    # A tunnel and the public address both end at a program on this computer.
    return request.url.scheme != "https" and not is_loopback_host(client)


def _is_own(request: Request) -> bool:
    """Whether the computer that asks is one of the person's own, as said of its entry here (``Device.mine``)."""
    device_id = (request.scope.get("state") or {}).get("device_id")
    row = request.app.state.owner_auth.devices.row(device_id) if device_id else None
    return row is not None and row["mine"] is True and row["kind"] == "computer"


def _refused(exc: Exception) -> tuple[dict[str, Any], int]:
    from openprogram.operations.own_computers import computer, conversation, departures, project_files
    from openprogram.operations.own_computers.words import in_chinese

    if isinstance(exc, computer.Away):
        return {"error": exc.message, "message_zh": in_chinese(exc.reason or exc.code, exc.name), "code": exc.code,
                "reason": exc.reason, "name": exc.name}, 409
    if isinstance(exc, (departures.CannotGo, project_files.NotPlaced)):
        return {"error": exc.message, "message_zh": in_chinese(exc.code), "code": exc.code}, 409
    if isinstance(exc, conversation.NoSuchConversation):
        return {"error": "The conversation is no longer there.", "code": "gone"}, 404
    if isinstance(exc, LookupError):
        return {"error": "It is no longer there.", "code": "gone"}, 404
    if isinstance(exc, (ValueError, TypeError)):
        return {"error": str(exc) or "invalid request", "code": "invalid"}, 400
    _log.warning("own computers: a request failed", exc_info=exc)
    return {"error": f"{type(exc).__name__}: {exc}", "code": "failed"}, 500


async def _answer(request: Request, scope: str, work: Callable[[dict[str, Any]], Any], *, raw: bool = False) -> Response:
    _, no = require_owner_route(request, scope)
    if no is not None:
        return no
    if limited_access(request.scope):   # also a connection for one conversation
        return JSONResponse({"error": "forbidden"}, status_code=403)
    data = await request.body()

    def do() -> tuple[Any, int]:
        try:
            body = data if raw else json.loads(data) if data else {}
            if not raw and not isinstance(body, dict):
                raise ValueError("the request must be an object")
            return work(body), 200
        except Exception as exc:  # noqa: BLE001 - said to who asked
            return _refused(exc)

    found, status = await asyncio.to_thread(do)
    if isinstance(found, bytes):
        return Response(found, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})
    return JSONResponse(found, status_code=status, headers={"Cache-Control": "no-store"})


def _text(body: dict[str, Any], key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} is missing")
    return value


def _texts(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("a list of names is expected")
    return value


def _ignored(request: Request, body: dict[str, Any]) -> list[str]:
    """The files Git ignores that go along, such as ``.env``; not where others could read them."""
    names = _texts(body.get("ignored")) or []
    if names and _is_open_way(request):
        raise ValueError("files that Git ignores are given only over an encrypted connection")
    return names


def state() -> dict[str, Any]:
    from openprogram.operations.own_computers import answers, computer, moves, sharing
    return {"computers": sharing.overview(), "not_asked": computer.not_asked(), "runs": sharing.history(), "moves": moves.recent()[:30],
            "gives_keys": answers.gives_keys()}


# --- what this worker does with a change --------------------------------------------------

def _load(changed: list[str]) -> None:
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.routes.catalog.skills import _emit
    from openprogram.interfaces.server.routes.settings.app_import import _start_servers
    from openprogram.interfaces.server.websocket_actions.session.permission_rules import _broadcast_permission_rules
    from openprogram.state.event_sink import emit_ws_frame

    kinds = {ident.partition("/")[0] for ident in changed}
    for ident in changed:
        if ident.startswith("skills/") or ident == "settings/skills.disabled":
            _emit("skills:changed", {"name": ident.partition("/")[2]})
    if kinds & {"models", "keys"}:
        # The open pages read their model services again.
        for name in {ident.split("/")[-1] for ident in changed if ident.startswith(("models/", "keys/service/"))} | {
                ident.split("/")[2] for ident in changed if ident.startswith("keys/api/")}:
            emit_ws_frame({"type": "provider_models_changed", "data": {"provider": name}})
    if "settings" in kinds:
        _broadcast_permission_rules("", is_global=True)
    servers = [ident.partition("/")[2].removeprefix("mcp/") for ident in changed if ident.startswith(("mcp/", "keys/mcp/"))]
    loop = server._loop
    if servers and loop is not None and loop.is_running():
        asyncio.run_coroutine_threadsafe(_start_servers(list(dict.fromkeys(servers))), loop)


def _list(changed: list[str], removed: list[str], machine_id: str) -> None:
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.remote_machines import links
    from openprogram.interfaces.server.websocket_actions.project import _projects_changed
    from openprogram.interfaces.server.websocket_actions.session.listing import broadcast_sessions_changed

    if machine_id:
        for session_id in changed:
            links.claim(session_id, machine_id)
        return
    for session_id in removed:
        server._broadcast(json.dumps({"type": "session_deleted", "session_id": session_id}))
    broadcast_sessions_changed(changed)
    _projects_changed()


def register(app: Any) -> None:
    from openprogram.host._platform import changes
    from openprogram.operations.own_computers import answers, kept

    changes.publish(kept.TOPIC)
    answers.loads_with(_load, _list)
    _register_own(app)
    _register_setup(app)
    _register_conversations(app)


def _register_own(app: Any) -> None:
    """What the clients of this computer ask."""

    @app.get(_ROOT)
    async def api_own_computers(request: Request):
        return await _answer(request, _READ, lambda _body: state())

    @app.post(_ROOT + "/machines/{machine_id}/compare")
    async def api_own_computers_compare(request: Request, machine_id: str):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import sharing
            return sharing.compare(machine_id, _texts(body.get("kinds")))
        return await _answer(request, _READ, work)

    @app.post(_ROOT + "/machines/{machine_id}/difference")
    async def api_own_computers_difference(request: Request, machine_id: str):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import sharing
            return sharing.difference(machine_id, _text(body, "item"))
        return await _answer(request, _READ, work)

    @app.post(_ROOT + "/machines/{machine_id}/sync")
    async def api_own_computers_sync(request: Request, machine_id: str):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import sharing

            choices = body.get("choices") or {}
            if not isinstance(choices, dict) or not set(choices.values()) <= {sharing.HERE, sharing.THERE, sharing.APART}:
                raise ValueError("choices name items with here, there or apart")
            # Without choices nobody has seen the comparison, and many removals wait for that.
            outcome = sharing.same_now(machine_id, kinds=_texts(body.get("kinds")), choices=choices if "choices" in body else None)
            if isinstance(body.get("on"), bool):
                sharing.set_on(machine_id, body["on"])
            return outcome
        return await _answer(request, _WRITE, work)

    @app.patch(_ROOT + "/machines/{machine_id}")
    async def api_own_computers_change(request: Request, machine_id: str):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import computer, sharing

            if not isinstance(body.get("on"), bool):
                raise ValueError("on must be true or false")
            if machine_id not in {machine.id for machine in computer.own()}:
                raise LookupError(machine_id)
            sharing.set_on(machine_id, body["on"])
            return state()
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/runs/{run_id}/undo")
    async def api_own_computers_undo_run(request: Request, run_id: str):
        def work(_body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import sharing
            return sharing.undo(run_id)
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/moves/plan")
    async def api_own_computers_plan(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import moves
            return moves.plan(_text(body, "session_id"), _text(body, "machine_id"), body.get("way") or moves.THERE)
        return await _answer(request, _READ, work)

    @app.post(_ROOT + "/moves")
    async def api_own_computers_move(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import moves

            choice = body.get("choice")
            move = moves.start(_text(body, "session_id"), _text(body, "machine_id"), body.get("way") or moves.THERE,
                               choice if isinstance(choice, dict) else None)
            moves.in_background(move["id"])
            return move
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/moves/{move_id}/{what}")
    async def api_own_computers_move_on(request: Request, move_id: str, what: str):
        def work(_body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import kept, moves

            if what == "cancel":
                return moves.cancel(move_id)
            if what != "again" or kept.move(move_id) is None:
                raise LookupError(move_id)
            moves.in_background(move_id)
            return kept.move(move_id)
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/stay")
    async def api_own_computers_stay(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import conversation, departures

            session_id = _text(body, "session_id")
            conversation.fields(session_id)
            departures.go_on_here(session_id)
            return {"session_id": session_id}
        return await _answer(request, _WRITE, work)


def _register_setup(app: Any) -> None:
    """What a paired computer asks about the setup."""

    @app.post(_ROOT + "/catalog")
    async def api_own_computers_catalog(request: Request):
        keys, own = not _is_open_way(request), _is_own(request)

        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import answers
            return answers.catalog(body.get("kinds"), keys=keys and body.get("keys") is True, own=own,
                                   installation=str(body.get("installation") or ""))
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/contents")
    async def api_own_computers_contents(request: Request):
        keys = not _is_open_way(request) and _is_own(request)

        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import answers
            return {"items": answers.contents(_texts(body.get("ids")) or [], keys=keys and body.get("keys") is True,
                                              outlines=body.get("outlines") is True)}
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/check")
    async def api_own_computers_check(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import answers
            if not isinstance(body.get("items"), dict):
                raise ValueError("items are missing")
            return {"refused": answers.refusals(body["items"])}
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/take")
    async def api_own_computers_take(request: Request):
        open_way = _is_open_way(request)

        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import answers, items

            rows = body.get("rows")
            if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows):
                raise ValueError("rows are missing")
            if open_way and any(row["id"].startswith(f"{items.KEYS}/") for row in rows):
                raise ValueError("keys are taken only over an encrypted connection")
            return {"results": answers.take(_text(body, "run"), "", str(body.get("name") or "")[:64], rows)}
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/undo")
    async def api_own_computers_undo(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import answers
            return {"results": answers.undo(_text(body, "run"))}
        return await _answer(request, _WRITE, work)


def _register_conversations(app: Any) -> None:
    """What a paired computer asks to bring a conversation here, or to fetch one."""

    @app.post(_ROOT + "/arrivals/look")
    async def api_own_computers_arrivals_look(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import arrivals
            return arrivals.look(body)
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/arrivals")
    async def api_own_computers_arrivals(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import arrivals

            offer, choice = body.get("offer"), body.get("choice")
            if not isinstance(offer, dict):
                raise ValueError("offer is missing")
            return {"have": arrivals.begin(offer, choice if isinstance(choice, dict) else None, str(body.get("computer") or "")[:64])}
        return await _answer(request, _WRITE, work)

    @app.put(_ROOT + "/arrivals/{move_id}/files/{name}")
    async def api_own_computers_arrivals_part(request: Request, move_id: str, name: str, at: int = 0):
        def work(data: Any) -> Any:
            from openprogram.operations.own_computers import arrivals
            return {"size": arrivals.write_part(move_id, name, at, data)}
        return await _answer(request, _WRITE, work, raw=True)

    @app.post(_ROOT + "/arrivals/{move_id}/finish")
    async def api_own_computers_arrivals_finish(request: Request, move_id: str):
        def work(_body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import arrivals
            return arrivals.finish(move_id)
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/departures/look")
    async def api_own_computers_departures_look(request: Request):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import departures, project_files

            found = departures.describe(_text(body, "session_id"))
            place = body.get("place")
            if isinstance(place, dict):
                found["forward"] = project_files.can_go_forward(found["project"].get("folder") or "", found["project"], place)
            return found
        return await _answer(request, _WRITE, work)

    @app.post(_ROOT + "/departures/{move_id}")
    async def api_own_computers_departures(request: Request, move_id: str):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import departures
            return departures.prepare(move_id, _text(body, "session_id"), _texts(body.get("known")) or [],
                                      with_project=body.get("with_project") is True, ignored=_ignored(request, body))
        return await _answer(request, _WRITE, work)

    @app.get(_ROOT + "/departures/{move_id}/files/{name}")
    async def api_own_computers_departures_part(request: Request, move_id: str, name: str, at: int = 0):
        def work(_body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import departures
            return departures.read_part(move_id, name, at)
        return await _answer(request, _READ, work)

    @app.post(_ROOT + "/departures/{move_id}/left")
    async def api_own_computers_departures_left(request: Request, move_id: str):
        def work(body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import departures
            return departures.left(move_id, _text(body, "session_id"), to=_text(body, "to"),
                                   computer=str(body.get("computer") or "")[:64], last_there=int(body.get("last_there") or -1))
        return await _answer(request, _WRITE, work)

    @app.delete(_ROOT + "/{direction}/{move_id}")
    async def api_own_computers_drop(request: Request, direction: str, move_id: str):
        def work(_body: dict[str, Any]) -> Any:
            from openprogram.operations.own_computers import arrivals, departures

            if direction not in ("arrivals", "departures"):
                raise LookupError(direction)
            if direction == "arrivals":
                return {"ok": True, "arrived": arrivals.drop(move_id)}
            departures.drop(move_id)
            return {"ok": True}
        return await _answer(request, _WRITE, work)


__all__ = ["register", "state"]
