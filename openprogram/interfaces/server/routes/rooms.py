"""Multi-Agent Rooms and Cross-Device Unified Bus HTTP endpoints.

Rooms endpoints (owner-authenticated):
  GET    /api/rooms
  POST   /api/rooms
  GET    /api/rooms/{room_id}
  DELETE /api/rooms/{room_id}
  POST   /api/rooms/{room_id}/close
  POST   /api/rooms/{room_id}/members
  DELETE /api/rooms/{room_id}/members/{role}
  GET    /api/rooms/{room_id}/messages
  POST   /api/rooms/{room_id}/messages
  POST   /api/rooms/{room_id}/items
  PATCH  /api/rooms/{room_id}/items/{item_id}

Cross-device Bus endpoints (owner + paired-computer authenticated):
  GET    /api/bus/sessions
  GET    /api/bus/read
  POST   /api/bus/deliver

Uses plain Starlette ``Route`` entries rather than FastAPI ``APIRouter`` so
route registration adds zero Pydantic schema / signature-inspection overhead to
Worker ``first_page`` startup while remaining indexed by ``route_table.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import sys
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.routing import Route

from openprogram.interfaces.server.rbac import limited_access, require_owner_route

_log = logging.getLogger(__name__)


def _require_bus_or_room_owner(
    request: Request,
    scope: str,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    actor, err = require_owner_route(request, scope)
    if err is not None:
        return None, err
    if limited_access(request.scope):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, None


def _qp_str(request: Request, key: str, default: str = "") -> str:
    val = request.query_params.get(key)
    return default if val is None else str(val)


def _qp_bool(request: Request, key: str, default: bool = False) -> bool:
    val = request.query_params.get(key)
    if val is None or val == "":
        return default
    lowered = str(val).strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


def _qp_int(request: Request, key: str, default: int = 0) -> tuple[int, JSONResponse | None]:
    val = request.query_params.get(key)
    if val is None or str(val).strip() == "":
        return default, None
    try:
        return int(str(val).strip()), None
    except ValueError:
        return default, JSONResponse({"error": f"{key} must be an integer", "code": "invalid"}, status_code=400)


async def _read_json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw = await request.body()
    if not raw:
        return {}, None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None, JSONResponse({"error": "request body must be valid JSON", "code": "invalid"}, status_code=400)
    if not isinstance(parsed, dict):
        return None, JSONResponse({"error": "request body must be a JSON object", "code": "invalid"}, status_code=400)
    return parsed, None


def _load_rooms_module() -> Any | None:
    name = "openprogram.runtime.conversation.peer_agents.rooms"
    mod = sys.modules.get(name)
    if mod is None and name not in sys.modules:
        with contextlib.suppress(ImportError):
            mod = importlib.import_module(name)
    if mod is not None:
        ensure = getattr(mod, "ensure_resolver_registered", None)
        if callable(ensure):
            with contextlib.suppress(Exception):
                ensure()
    return mod


def _owner_caller(actor: dict[str, Any] | None, session_id: str = "") -> Any:
    from openprogram.runtime.conversation.peer_agents import bus
    from openprogram.state.authority import normalize_authority, sanitize_speaker_display

    clean_sid = (session_id or "").strip()
    if clean_sid:
        resolved = bus.resolve_caller(from_session=clean_sid, local=True)
        if resolved.session_id:
            return resolved

    norm_actor = normalize_authority(actor or {})
    if not norm_actor:
        principal = bus._safe_principal_id()  # noqa: SLF001
        norm_actor = {
            "speaker_kind": "runtime",
            "speaker_id": "bus/owner_http",
            "speaker_display": sanitize_speaker_display("Owner"),
            "principal_id": principal,
            "authority_tier": "owner",
            "interaction": "non-interactive",
        }
    else:
        norm_actor = {**norm_actor, "authority_tier": "owner", "interaction": "non-interactive"}
    return bus.CallerContext(
        session_id=clean_sid,
        agent_id="main",
        harness="openprogram",
        authority=norm_actor,
        local=True,
        source="owner_http",
    )


def _paired_device_caller(
    device_id: str,
    *,
    from_session: str = "",
    permission_mode: str | None = None,
    chain_messages: int = 0,
    chain_generations: int = 0,
    chain_ancestors: list[str] | tuple[str, ...] = (),
) -> Any:
    from openprogram.host.machines import get_machine
    from openprogram.runtime.conversation.peer_agents import bus
    from openprogram.runtime.permissions.delegation import stricter_mode
    from openprogram.runtime.permissions.modes import global_default_permission, normalize_permission
    from openprogram.state.authority import sanitize_speaker_display

    dev = (device_id or "").strip()
    is_own_device = not dev
    machine_label = dev or "local"
    if dev:
        machine = get_machine(dev)
        if machine is not None:
            machine_label = machine.name or dev
            is_own_device = bool(machine.mine)

    tier = "owner" if is_own_device else "paired"
    req_mode = normalize_permission(permission_mode)
    base_ceiling = global_default_permission() if tier == "owner" else "ask"
    eff_mode = stricter_mode(req_mode, base_ceiling) or base_ceiling

    ancs: list[str] = [str(a) for a in chain_ancestors if isinstance(a, str) and a.strip()]
    if dev and from_session:
        origin_ref = f"{dev}:{from_session.strip()}"
        if origin_ref not in ancs:
            ancs.append(origin_ref)

    principal = bus._safe_principal_id()  # noqa: SLF001
    authority = {
        "speaker_kind": "runtime" if tier == "owner" else "client",
        "speaker_id": f"bus/device/{dev or 'owner'}",
        "speaker_display": sanitize_speaker_display(f"{machine_label}"),
        "principal_id": principal,
        "authority_tier": tier,
        "interaction": "non-interactive",
    }
    return bus.CallerContext(
        session_id="",
        agent_id="main",
        harness="openprogram",
        permission_mode=eff_mode,
        chain_messages=max(0, int(chain_messages or 0)),
        chain_generations=max(0, int(chain_generations or 0)),
        chain_ancestors=tuple(ancs),
        authority=authority,
        local=not bool(dev),
        source="remote_device" if dev else "owner_http",
    )


def _room_error_response(exc: Exception) -> JSONResponse:
    code = str(getattr(exc, "code", "") or "")
    msg = str(exc) or type(exc).__name__
    lowered = msg.lower()
    if isinstance(exc, (LookupError, KeyError)) or code in {"not_found", "room_missing"} or "not found" in lowered:
        status = 404
        code = code or "not_found"
    elif isinstance(exc, PermissionError) or code in {"denied", "forbidden"}:
        status = 403
        code = code or "forbidden"
    else:
        status = 400
        code = code or "invalid"
    return JSONResponse({"error": msg, "code": code}, status_code=status)


def _checked_room_dict(payload: Any) -> tuple[Any, JSONResponse | None]:
    if isinstance(payload, dict) and payload.get("error"):
        err_text = str(payload["error"])
        code = str(payload.get("code") or ("not_found" if "not found" in err_text.lower() else "invalid"))
        status = 404 if code == "not_found" else (403 if code in {"denied", "forbidden"} else 400)
        return None, JSONResponse({"error": err_text, "code": code}, status_code=status)
    return payload, None


def _list_local_bus_sessions(
    *,
    query: str = "",
    harness: str = "",
    status: str = "",
    limit: int = 50,
    hide_private: bool = False,
) -> list[dict[str, Any]]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents import bus
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _session_meta,
        addressable_conversation,
    )
    from openprogram.runtime.conversation.peer_agents.delivery import normalize_harness_name
    from openprogram.runtime.conversation.run_control import is_turn_running

    db = default_db()
    capped = max(1, min(int(limit or 50), 200))
    want_harness = normalize_harness_name(harness) if (harness or "").strip() else ""
    want_status = (status or "").strip().lower()
    want_query = (query or "").strip().casefold()

    rows = list(db.list_sessions(limit=max(capped * 4, 100), include_archived=False, with_record=True) or [])
    out: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row.get("id") or "")
        if not sid:
            continue
        meta = _session_meta(db, sid) or row
        if hide_private and meta.get("private"):
            continue
        if not addressable_conversation(meta):
            continue
        sess_harness, model = bus._metadata_session_harness(meta)  # noqa: SLF001
        if want_harness and sess_harness != want_harness:
            continue
        busy = False
        with contextlib.suppress(Exception):
            busy = bool(is_turn_running(sid))
        state_word = "busy" if busy else "idle"
        if want_status in {"busy", "idle"} and state_word != want_status:
            continue
        title = str(meta.get("title") or "")
        workdir = str(meta.get("work_dir") or "")
        if want_query and want_query not in f"{sid} {title} {workdir} {sess_harness}".casefold():
            continue
        out.append({
            "id": sid,
            "session_id": sid,
            "title": title or "(untitled)",
            "agent_id": str(meta.get("agent_id") or "main"),
            "harness": sess_harness,
            "model": model,
            "status": state_word,
            "busy": busy,
            "work_dir": workdir,
            "updated_at": meta.get("updated_at"),
        })
        if len(out) >= capped:
            break
    return out


# ── Multi-Agent Rooms HTTP Handlers ───────────────────────────────────────────


async def _list_rooms_route(request: Request) -> JSONResponse:
    _, refused = _require_bus_or_room_owner(request, "projects:read")
    if refused is not None:
        return refused
    project_id = _qp_str(request, "project_id")
    session_id = _qp_str(request, "session_id")
    include_closed = _qp_bool(request, "include_closed", False)

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "list_rooms"):
            return JSONResponse({"rooms": []})
        try:
            rows = rooms_mod.list_rooms(
                project_id=project_id,
                session_id=session_id,
                include_closed=include_closed,
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        return JSONResponse({"rooms": list(rows or [])})

    return await asyncio.to_thread(work)


async def _create_room_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    body, bad = await _read_json_object(request)
    if bad is not None or body is None:
        return bad  # type: ignore[return-value]

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "room_manage"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        name = str(body.get("name") or body.get("title") or "").strip()
        if not name:
            return JSONResponse({"error": "name is required", "code": "invalid"}, status_code=400)
        sid = str(body.get("session_id") or "").strip()
        caller = _owner_caller(actor, sid)
        try:
            res = rooms_mod.room_manage(
                action="create",
                caller=caller,
                name=name,
                goal=str(body.get("goal") or ""),
                project_id=str(body.get("project_id") or ""),
                role=str(body.get("role") or ""),
                session_id=sid,
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        room_obj = (
            checked["room"]
            if isinstance(checked, dict) and isinstance(checked.get("room"), dict)
            else checked
        )
        return JSONResponse({"room": room_obj})

    return await asyncio.to_thread(work)


async def _rooms_collection_route(request: Request) -> JSONResponse:
    if request.method == "POST":
        return await _create_room_route(request)
    return await _list_rooms_route(request)


async def _get_room_route(request: Request) -> JSONResponse:
    _, refused = _require_bus_or_room_owner(request, "projects:read")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    message_limit, bad_int = _qp_int(request, "message_limit", 50)
    if bad_int is not None:
        return bad_int

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "get_room"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        try:
            room = rooms_mod.get_room(
                room_id,
                include_messages=True,
                include_items=True,
                message_limit=max(1, min(int(message_limit or 50), 500)),
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        if room is None:
            return JSONResponse({"error": f"room {room_id!r} not found", "code": "not_found"}, status_code=404)
        return JSONResponse({"room": room})

    return await asyncio.to_thread(work)


async def _close_room_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "room_manage"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        caller = _owner_caller(actor)
        try:
            res = rooms_mod.room_manage(action="close", caller=caller, room=room_id)
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        return JSONResponse({"result": checked})

    return await asyncio.to_thread(work)


async def _room_item_route(request: Request) -> JSONResponse:
    if request.method == "DELETE":
        return await _close_room_route(request)
    return await _get_room_route(request)


async def _add_room_member_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    body, bad = await _read_json_object(request)
    if bad is not None or body is None:
        return bad  # type: ignore[return-value]

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "room_manage"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        action = str(body.get("action") or "").strip().lower()
        if not action:
            action = "attach" if str(body.get("session_id") or "").strip() else "spawn"
        if action not in {"spawn", "attach"}:
            return JSONResponse({"error": "action must be 'spawn' or 'attach'", "code": "invalid"}, status_code=400)
        role = str(body.get("role") or "").strip().lstrip("@")
        if not role:
            return JSONResponse({"error": "role is required", "code": "invalid"}, status_code=400)
        caller = _owner_caller(actor, str(body.get("caller_session_id") or ""))
        try:
            res = rooms_mod.room_manage(
                action=action,
                caller=caller,
                room=room_id,
                role=role,
                session_id=str(body.get("session_id") or ""),
                branch_id=str(body.get("branch_id") or ""),
                machine_id=str(body.get("machine_id") or ""),
                harness=str(body.get("harness") or ""),
                model=str(body.get("model") or ""),
                working_dir=str(body.get("working_dir") or ""),
                isolation=str(body.get("isolation") or ""),
                brief=str(body.get("brief") or body.get("prompt") or ""),
                permission_mode=str(body.get("permission_mode") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        return JSONResponse({"result": checked})

    return await asyncio.to_thread(work)


async def _remove_room_member_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    role = str(request.path_params.get("role") or "")
    stop_session = _qp_bool(request, "stop_session", False)

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "room_manage"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        clean_role = role.strip().lstrip("@")
        caller = _owner_caller(actor)
        try:
            res = rooms_mod.room_manage(
                action="remove",
                caller=caller,
                room=room_id,
                role=clean_role,
                stop_session=stop_session,
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        return JSONResponse({"result": checked})

    return await asyncio.to_thread(work)


async def _list_room_messages_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:read")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    since = _qp_str(request, "since")
    limit, bad_int = _qp_int(request, "limit", 50)
    if bad_int is not None:
        return bad_int
    mentions_only = _qp_bool(request, "mentions_only", False)
    session_id = _qp_str(request, "session_id")
    since_val: int | None
    if since.strip() == "":
        since_val = None if session_id.strip() else 0
    else:
        try:
            since_val = max(0, int(since))
        except ValueError:
            return JSONResponse({"error": "since must be a non-negative integer", "code": "invalid"}, status_code=400)

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "board_read"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        caller = _owner_caller(actor, session_id)
        try:
            res = rooms_mod.board_read(
                room=room_id,
                caller=caller,
                since=since_val,
                limit=max(1, min(int(limit or 50), 500)),
                mentions_only=mentions_only,
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        data = checked if isinstance(checked, dict) else {}
        return JSONResponse({
            "room_id": data.get("room_id", room_id),
            "messages": list(data.get("messages") or []),
            "last_seq": int(data.get("last_seq") or 0),
        })

    return await asyncio.to_thread(work)


async def _post_room_message_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    body, bad = await _read_json_object(request)
    if bad is not None or body is None:
        return bad  # type: ignore[return-value]

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "board_post"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        text = str(body.get("text") or body.get("message") or "").strip()
        if not text:
            return JSONResponse({"error": "text is required", "code": "invalid"}, status_code=400)
        sid = str(body.get("session_id") or "").strip()
        sender_role = str(body.get("sender_role") or "").strip().lstrip("@")
        if not sender_role and not sid:
            sender_role = "owner"
        caller = _owner_caller(actor, sid)
        try:
            res = rooms_mod.board_post(
                room=room_id,
                text=text,
                caller=caller,
                sender_role=sender_role,
                kind=str(body.get("kind") or "note"),
                item_id=str(body.get("item_id") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        return JSONResponse({"result": checked})

    return await asyncio.to_thread(work)


async def _room_messages_route(request: Request) -> JSONResponse:
    if request.method == "POST":
        return await _post_room_message_route(request)
    return await _list_room_messages_route(request)


async def _create_room_item_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    body, bad = await _read_json_object(request)
    if bad is not None or body is None:
        return bad  # type: ignore[return-value]

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "work_item"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        title = str(body.get("title") or "").strip()
        if not title:
            return JSONResponse({"error": "title is required", "code": "invalid"}, status_code=400)
        raw_deps = body.get("depends_on")
        depends_on = [str(d) for d in raw_deps if str(d).strip()] if isinstance(raw_deps, list) else None
        raw_skills = body.get("skills")
        skills = [str(s) for s in raw_skills if str(s).strip()] if isinstance(raw_skills, list) else None
        caller = _owner_caller(actor, str(body.get("session_id") or ""))
        try:
            res = rooms_mod.work_item(
                action="create",
                room=room_id,
                caller=caller,
                title=title,
                description=str(body.get("description") or ""),
                owner_role=str(body.get("owner_role") or body.get("assignee") or "").lstrip("@"),
                depends_on=depends_on,
                skills=skills,
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        return JSONResponse({"result": checked})

    return await asyncio.to_thread(work)


async def _update_room_item_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "projects:write")
    if refused is not None:
        return refused
    room_id = str(request.path_params.get("room_id") or "")
    item_id = str(request.path_params.get("item_id") or "")
    body, bad = await _read_json_object(request)
    if bad is not None or body is None:
        return bad  # type: ignore[return-value]

    def work() -> JSONResponse:
        rooms_mod = _load_rooms_module()
        if rooms_mod is None or not hasattr(rooms_mod, "work_item"):
            return JSONResponse({"error": "Rooms service not yet registered", "code": "unavailable"}, status_code=503)
        action = str(body.get("action") or "").strip().lower()
        if action not in {"claim", "handoff", "complete", "fail", "heartbeat"}:
            return JSONResponse(
                {"error": "action must be one of claim, handoff, complete, fail, heartbeat", "code": "invalid"},
                status_code=400,
            )
        caller = _owner_caller(actor, str(body.get("session_id") or ""))
        try:
            res = rooms_mod.work_item(
                action=action,
                room=room_id,
                caller=caller,
                item_id=item_id,
                owner_role=str(body.get("owner_role") or "").lstrip("@"),
                to_role=str(body.get("to_role") or "").lstrip("@"),
                result=str(body.get("result") or body.get("note") or ""),
                error=str(body.get("error") or ""),
                status=str(body.get("status") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            return _room_error_response(exc)
        checked, err_resp = _checked_room_dict(res)
        if err_resp is not None:
            return err_resp
        return JSONResponse({"result": checked})

    return await asyncio.to_thread(work)


# ── Cross-Device Paired-Computer Bus Endpoints ────────────────────────────────


async def _bus_sessions_route(request: Request) -> JSONResponse:
    _, refused = _require_bus_or_room_owner(request, "chat:read")
    if refused is not None:
        return refused
    query = _qp_str(request, "query")
    harness = _qp_str(request, "harness")
    status = _qp_str(request, "status")
    limit, bad_int = _qp_int(request, "limit", 50)
    if bad_int is not None:
        return bad_int
    device = str((request.scope.get("state") or {}).get("device_id") or "")

    def work() -> JSONResponse:
        rows = _list_local_bus_sessions(
            query=query,
            harness=harness,
            status=status,
            limit=limit,
            hide_private=bool(device),
        )
        return JSONResponse({"sessions": rows}, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(work)


async def _bus_read_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "chat:read")
    if refused is not None:
        return refused
    target = _qp_str(request, "target")
    execution_id = _qp_str(request, "execution_id")
    ident = (target or execution_id).strip()
    if not ident:
        return JSONResponse({"error": "target or execution_id is required", "code": "invalid"}, status_code=400)
    head_id = _qp_str(request, "head_id")
    start_turn, bad_st = _qp_int(request, "start_turn", 0)
    if bad_st is not None:
        return bad_st
    end_turn, bad_et = _qp_int(request, "end_turn", 0)
    if bad_et is not None:
        return bad_et
    max_chars, bad_mc = _qp_int(request, "max_chars", 60000)
    if bad_mc is not None:
        return bad_mc
    include_function_calls = _qp_bool(request, "include_function_calls", True)
    find = _qp_str(request, "find")
    around_message_id = _qp_str(request, "around_message_id")
    device = str((request.scope.get("state") or {}).get("device_id") or "")

    def work() -> JSONResponse:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.conversation.peer_agents import bus
        from openprogram.runtime.conversation.peer_agents.addressing import (
            _session_meta,
            parse_machine_target,
        )

        if device and parse_machine_target(ident) is not None:
            return JSONResponse(
                {"error": "multi-hop remote machine forwarding is not permitted", "code": "invalid"},
                status_code=400,
            )
        if device:
            sid_head = ident.partition(":")[0]
            meta = _session_meta(default_db(), sid_head)
            if isinstance(meta, dict) and meta.get("private"):
                return JSONResponse(
                    {"error": "private conversations are not readable from paired devices", "code": "forbidden"},
                    status_code=403,
                )
        caller = _paired_device_caller(device) if device else _owner_caller(actor)
        result = bus.bus_read(
            caller,
            target=ident,
            head_id=head_id,
            start_turn=start_turn,
            end_turn=end_turn,
            include_function_calls=include_function_calls,
            max_chars=max(1000, max_chars or 60000),
            find=find,
            around_message_id=around_message_id,
        )
        return JSONResponse({"result": result}, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(work)


async def _bus_deliver_route(request: Request) -> JSONResponse:
    actor, refused = _require_bus_or_room_owner(request, "chat:write")
    if refused is not None:
        return refused
    body, bad = await _read_json_object(request)
    if bad is not None or body is None:
        return bad  # type: ignore[return-value]
    device = str((request.scope.get("state") or {}).get("device_id") or "")

    def work() -> JSONResponse:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.conversation.peer_agents import bus
        from openprogram.runtime.conversation.peer_agents.addressing import (
            _session_meta,
            parse_machine_target,
        )

        to_target = str(body.get("to") or body.get("session") or "").strip()
        if not to_target:
            return JSONResponse({"error": "`to` is required", "code": "invalid"}, status_code=400)
        if device and parse_machine_target(to_target) is not None:
            return JSONResponse(
                {"error": "multi-hop remote machine delivery is not permitted", "code": "invalid"},
                status_code=400,
            )
        if device:
            sid_head = to_target.partition(":")[0]
            meta = _session_meta(default_db(), sid_head)
            if isinstance(meta, dict) and meta.get("private"):
                return JSONResponse(
                    {"error": "private conversations do not accept remote deliveries", "code": "forbidden"},
                    status_code=403,
                )
        from_sess = str(body.get("from_session") or "").strip()
        if device:
            raw_ancs = body.get("chain_ancestors")
            ancs = [str(a) for a in raw_ancs] if isinstance(raw_ancs, list) else []
            caller = _paired_device_caller(
                device,
                from_session=from_sess,
                permission_mode=body.get("permission_mode") if isinstance(body.get("permission_mode"), str) else None,
                chain_messages=int(body.get("chain_messages") or 0),
                chain_generations=int(body.get("chain_generations") or 0),
                chain_ancestors=ancs,
            )
        else:
            caller = _owner_caller(actor, from_sess)
        result = bus.bus_send(
            caller,
            message=str(body.get("message") or ""),
            to=to_target,
            notify_when_idle=bool(body.get("notify_when_idle", False)),
            steer=bool(body.get("steer", False)),
            wait_for_reply=bool(body.get("wait_for_reply", body.get("wait", False))),
            timeout_seconds=int(body.get("timeout_seconds") or 300),
        )
        return JSONResponse({"result": result}, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(work)


def register(app: Any) -> None:
    from openprogram.interfaces.server.remote_machines import bus_proxy

    bus_proxy.install()
    app.router.routes.extend([
        Route("/api/rooms", _rooms_collection_route, methods=["GET", "POST"]),
        Route("/api/rooms/{room_id}", _room_item_route, methods=["GET", "DELETE"]),
        Route("/api/rooms/{room_id}/close", _close_room_route, methods=["POST"]),
        Route("/api/rooms/{room_id}/members", _add_room_member_route, methods=["POST"]),
        Route("/api/rooms/{room_id}/members/{role}", _remove_room_member_route, methods=["DELETE"]),
        Route("/api/rooms/{room_id}/messages", _room_messages_route, methods=["GET", "POST"]),
        Route("/api/rooms/{room_id}/items", _create_room_item_route, methods=["POST"]),
        Route("/api/rooms/{room_id}/items/{item_id}", _update_room_item_route, methods=["PATCH"]),
        Route("/api/bus/sessions", _bus_sessions_route, methods=["GET"]),
        Route("/api/bus/read", _bus_read_route, methods=["GET"]),
        Route("/api/bus/deliver", _bus_deliver_route, methods=["POST"]),
    ])


__all__ = ["register"]
