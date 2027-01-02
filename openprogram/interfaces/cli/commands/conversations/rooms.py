"""``openprogram rooms`` CLI handlers (list, create, status, post, read)."""
from __future__ import annotations

import contextlib
import importlib
import sys
import urllib.parse
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.conversations.sessions import (
    _try_worker_endpoint,
    _worker_http,
)


def _load_local_rooms() -> Any | None:
    name = "openprogram.runtime.conversation.peer_agents.rooms"
    if name in sys.modules:
        return sys.modules[name]
    with contextlib.suppress(ImportError):
        mod = importlib.import_module(name)
        ensure = getattr(mod, "ensure_resolver_registered", None)
        if callable(ensure):
            with contextlib.suppress(Exception):
                ensure()
        return mod
    return None


def _local_owner_caller(session_id: str = "") -> Any:
    from openprogram.runtime.conversation.peer_agents import bus
    from openprogram.state.authority import sanitize_speaker_display

    clean_sid = (session_id or "").strip()
    if clean_sid:
        resolved = bus.resolve_caller(from_session=clean_sid, local=True)
        if resolved.session_id:
            return resolved
    return bus.CallerContext(
        session_id=clean_sid,
        agent_id="main",
        harness="openprogram",
        authority={
            "speaker_kind": "runtime",
            "speaker_id": "bus/cli_owner",
            "speaker_display": sanitize_speaker_display("CLI Owner"),
            "principal_id": bus._safe_principal_id(),  # noqa: SLF001
            "authority_tier": "owner",
            "interaction": "non-interactive",
        },
        local=True,
        source="cli_owner",
    )


def _rooms_http(
    endpoint: Any,
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    full_path = path
    if query:
        clean_q = {k: v for k, v in query.items() if v is not None and v != ""}
        if clean_q:
            full_path += "?" + urllib.parse.urlencode(clean_q)
    code, payload = _worker_http(endpoint, method, full_path, body, timeout=60.0)
    if code == 200 and isinstance(payload, dict):
        return 200, payload, None
    if isinstance(payload, dict) and payload.get("error"):
        return code or 1, None, str(payload["error"])
    return code or 1, None, tr(f"Worker returned HTTP {code}", f"Worker 返回了 HTTP {code}")


def cmd_rooms_list(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    project_id = str(getattr(args, "project_id", "") or "")
    session_id = str(getattr(args, "session_id", "") or "")
    include_closed = bool(getattr(args, "include_closed", False))

    endpoint = _try_worker_endpoint()
    rooms_list: list[dict[str, Any]]
    if endpoint is not None:
        _code, payload, err = _rooms_http(
            endpoint,
            "GET",
            "/api/rooms",
            query={
                "project_id": project_id,
                "session_id": session_id,
                "include_closed": "true" if include_closed else "false",
            },
        )
        if err or payload is None:
            return emit_error(err or tr("Failed to list rooms", "无法列出协作房间"), as_json=as_json)
        rooms_list = list(payload.get("rooms") or [])
    else:
        rooms_mod = _load_local_rooms()
        if rooms_mod is None or not hasattr(rooms_mod, "list_rooms"):
            return emit_error(
                tr("Rooms service is not registered in this build.", "当前构建尚未注册协作房间服务。"),
                as_json=as_json,
            )
        rooms_list = list(
            rooms_mod.list_rooms(
                project_id=project_id,
                session_id=session_id,
                include_closed=include_closed,
            )
            or []
        )

    if as_json:
        emit_json({"rooms": rooms_list})
        return 0
    if not rooms_list:
        print(tr("No collaboration rooms found.", "没有找到多 Agent 协作房间。"))
        return 0
    table_rows = [
        [
            str(r.get("room_id") or r.get("id") or ""),
            str(r.get("name") or ""),
            str(r.get("status") or "open"),
            str(r.get("member_count", 0)),
            str(r.get("last_seq", 0)),
            str(r.get("open_items", 0)),
        ]
        for r in rooms_list
    ]
    print(format_table(
        [
            "room_id",
            tr("name", "名称"),
            tr("status", "状态"),
            tr("members", "成员数"),
            "last_seq",
            tr("open_items", "待办项"),
        ],
        table_rows,
    ))
    return 0


def cmd_rooms_create(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    name = str(getattr(args, "name", "") or "").strip()
    goal = str(getattr(args, "goal", "") or "")
    project_id = str(getattr(args, "project_id", "") or "")
    role = str(getattr(args, "role", "") or "")
    session_id = str(getattr(args, "session_id", "") or "")
    if not name:
        return emit_error(tr("Room name cannot be empty", "房间名称不能为空"), as_json=as_json, code=2)

    endpoint = _try_worker_endpoint()
    room_obj: dict[str, Any]
    if endpoint is not None:
        _code, payload, err = _rooms_http(
            endpoint,
            "POST",
            "/api/rooms",
            body={
                "name": name,
                "goal": goal,
                "project_id": project_id,
                "role": role,
                "session_id": session_id,
            },
        )
        if err or payload is None:
            return emit_error(err or tr("Failed to create room", "无法创建协作房间"), as_json=as_json)
        raw_room = payload.get("room")
        room_obj = raw_room if isinstance(raw_room, dict) else payload
    else:
        rooms_mod = _load_local_rooms()
        if rooms_mod is None or not hasattr(rooms_mod, "room_manage"):
            return emit_error(
                tr("Rooms service is not registered in this build.", "当前构建尚未注册协作房间服务。"),
                as_json=as_json,
            )
        caller = _local_owner_caller(session_id)
        try:
            res = rooms_mod.room_manage(
                action="create",
                caller=caller,
                name=name,
                goal=goal,
                project_id=project_id,
                role=role,
                session_id=session_id,
            )
        except Exception as exc:  # noqa: BLE001
            return emit_error(str(exc), as_json=as_json)
        if isinstance(res, dict) and res.get("error"):
            return emit_error(str(res["error"]), as_json=as_json)
        room_obj = res["room"] if isinstance(res, dict) and isinstance(res.get("room"), dict) else (res if isinstance(res, dict) else {"room": res})

    if as_json:
        emit_json({"room": room_obj})
        return 0
    rid = room_obj.get("room_id") or room_obj.get("id") or "?"
    print(tr(f"Created room {rid} ({name!r})", f"已创建协作房间 {rid}（{name!r}）"))
    return 0


def cmd_rooms_status(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    room_id = str(getattr(args, "room_id", "") or "").strip()
    limit = max(1, int(getattr(args, "limit", 50) or 50))
    if not room_id:
        return emit_error(tr("Room ID is required", "需要指定房间 ID"), as_json=as_json, code=2)

    endpoint = _try_worker_endpoint()
    room: dict[str, Any] | None
    if endpoint is not None:
        encoded = urllib.parse.quote(room_id, safe="")
        _code, payload, err = _rooms_http(
            endpoint,
            "GET",
            f"/api/rooms/{encoded}",
            query={"message_limit": limit},
        )
        if err or payload is None:
            return emit_error(err or tr(f"Room {room_id!r} not found", f"没有找到房间 {room_id!r}"), as_json=as_json)
        raw_room = payload.get("room")
        room = raw_room if isinstance(raw_room, dict) else payload
    else:
        rooms_mod = _load_local_rooms()
        if rooms_mod is None or not hasattr(rooms_mod, "get_room"):
            return emit_error(
                tr("Rooms service is not registered in this build.", "当前构建尚未注册协作房间服务。"),
                as_json=as_json,
            )
        room = rooms_mod.get_room(room_id, include_messages=True, include_items=True, message_limit=limit)
        if room is None:
            return emit_error(tr(f"Room {room_id!r} not found", f"没有找到房间 {room_id!r}"), as_json=as_json)

    if as_json:
        emit_json({"room": room})
        return 0

    rid = room.get("room_id") or room.get("id") or room_id
    print(f"{tr('Room:', '房间：')} {rid}  [{room.get('status') or 'open'}]  {room.get('name') or ''}")
    if room.get("goal"):
        print(f"{tr('Goal:', '目标：')} {room['goal']}")
    members = list(room.get("members") or [])
    if members:
        print("\n" + tr("Members:", "成员："))
        rows = [
            [
                f"@{str(m.get('role') or '').lstrip('@')}",
                str(m.get("harness") or "openprogram"),
                str(m.get("session_id") or "-"),
                tr("busy", "忙碌") if m.get("busy") else str(m.get("status") or "idle"),
                str(m.get("unread_count", 0)),
            ]
            for m in members
        ]
        print(format_table([tr("role", "角色"), "harness", tr("session", "对话"), tr("state", "状态"), tr("unread", "未读")], rows))
    items = list(room.get("items") or [])
    if items:
        print("\n" + tr("Work items:", "工作项："))
        item_rows = [
            [
                str(it.get("item_id") or it.get("id") or ""),
                str(it.get("status") or ""),
                str(it.get("owner_role") or "-"),
                str(it.get("title") or "")[:60],
            ]
            for it in items
        ]
        print(format_table(["item_id", tr("status", "状态"), tr("owner", "负责人"), tr("title", "标题")], item_rows))
    return 0


def cmd_rooms_post(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    room_id = str(getattr(args, "room_id", "") or "").strip()
    text = str(getattr(args, "text", "") or "").strip()
    sender_role = str(getattr(args, "sender_role", "") or "").strip()
    kind = str(getattr(args, "kind", "note") or "note").strip()
    item_id = str(getattr(args, "item_id", "") or "").strip()
    session_id = str(getattr(args, "session_id", "") or "").strip()
    if not room_id or not text:
        return emit_error(tr("Both room_id and message text are required", "必须同时提供房间 ID 和消息内容"), as_json=as_json, code=2)

    endpoint = _try_worker_endpoint()
    result: dict[str, Any]
    if endpoint is not None:
        encoded = urllib.parse.quote(room_id, safe="")
        _code, payload, err = _rooms_http(
            endpoint,
            "POST",
            f"/api/rooms/{encoded}/messages",
            body={
                "text": text,
                "sender_role": sender_role,
                "kind": kind,
                "item_id": item_id,
                "session_id": session_id,
            },
        )
        if err or payload is None:
            return emit_error(err or tr("Failed to post message", "无法发布房间消息"), as_json=as_json)
        raw_res = payload.get("result")
        result = raw_res if isinstance(raw_res, dict) else payload
    else:
        rooms_mod = _load_local_rooms()
        if rooms_mod is None or not hasattr(rooms_mod, "board_post"):
            return emit_error(
                tr("Rooms service is not registered in this build.", "当前构建尚未注册协作房间服务。"),
                as_json=as_json,
            )
        caller = _local_owner_caller(session_id)
        try:
            res = rooms_mod.board_post(
                room=room_id,
                text=text,
                caller=caller,
                sender_role=sender_role or ("owner" if not session_id else ""),
                kind=kind,
                item_id=item_id,
            )
        except Exception as exc:  # noqa: BLE001
            return emit_error(str(exc), as_json=as_json)
        if isinstance(res, dict) and res.get("error"):
            return emit_error(str(res["error"]), as_json=as_json)
        result = res if isinstance(res, dict) else {"result": res}

    if as_json:
        emit_json({"result": result})
        return 0
    seq = result.get("seq", "?")
    mentions = ", ".join(f"@{str(m).lstrip('@')}" for m in (result.get("mentions") or ()))
    note = f" -> {mentions}" if mentions else ""
    print(tr(f"Posted #{seq} to room {room_id}{note}", f"已在房间 {room_id} 发布 #{seq}{note}"))
    return 0


def cmd_rooms_read(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    room_id = str(getattr(args, "room_id", "") or "").strip()
    since = getattr(args, "since", None)
    limit = max(1, int(getattr(args, "limit", 30) or 30))
    mentions_only = bool(getattr(args, "mentions_only", False))
    session_id = str(getattr(args, "session_id", "") or "").strip()
    if not room_id:
        return emit_error(tr("Room ID is required", "需要指定房间 ID"), as_json=as_json, code=2)

    endpoint = _try_worker_endpoint()
    data: dict[str, Any]
    if endpoint is not None:
        encoded = urllib.parse.quote(room_id, safe="")
        _code, payload, err = _rooms_http(
            endpoint,
            "GET",
            f"/api/rooms/{encoded}/messages",
            query={
                "since": "" if since is None else int(since),
                "limit": limit,
                "mentions_only": "true" if mentions_only else "false",
                "session_id": session_id,
            },
        )
        if err or payload is None:
            return emit_error(err or tr("Failed to read room messages", "无法读取房间消息"), as_json=as_json)
        data = payload
    else:
        rooms_mod = _load_local_rooms()
        if rooms_mod is None or not hasattr(rooms_mod, "board_read"):
            return emit_error(
                tr("Rooms service is not registered in this build.", "当前构建尚未注册协作房间服务。"),
                as_json=as_json,
            )
        caller = _local_owner_caller(session_id)
        eff_since = (None if session_id else 0) if since is None else int(since)
        try:
            res = rooms_mod.board_read(
                room=room_id,
                caller=caller,
                since=eff_since,
                limit=limit,
                mentions_only=mentions_only,
            )
        except Exception as exc:  # noqa: BLE001
            return emit_error(str(exc), as_json=as_json)
        if isinstance(res, dict) and res.get("error"):
            return emit_error(str(res["error"]), as_json=as_json)
        data = res if isinstance(res, dict) else {"messages": [], "last_seq": 0}

    if as_json:
        emit_json(data)
        return 0
    messages = list(data.get("messages") or [])
    if not messages:
        print(tr("No messages.", "没有消息。"))
        return 0
    for msg in messages:
        seq = msg.get("seq", "?")
        sender = str(msg.get("sender_role") or msg.get("sender_session_id") or "member").lstrip("@")
        print(f"[#{seq}] @{sender}: {msg.get('text') or ''}")
    return 0


__all__ = [
    "cmd_rooms_create",
    "cmd_rooms_list",
    "cmd_rooms_post",
    "cmd_rooms_read",
    "cmd_rooms_status",
]
