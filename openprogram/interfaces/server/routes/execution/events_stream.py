"""Server-Sent Events (SSE) endpoint with sequence cursor resume and session filtering."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.interfaces.server.replay_buffer import (
    format_sse_event,
    get_replay_buffer,
    parse_last_event_id,
)

KEEPALIVE_INTERVAL_S = 15.0


def _authorize_sse_request(request: Request) -> tuple[str | None, set[str] | None, dict | None, int]:
    """Validate owner OR scoped RBAC API key authority and derive any session/workspace restriction."""
    from openprogram.interfaces.server.rbac import authorize_route_actor

    actor, bound_session, err_code = authorize_route_actor(request, "events:read")
    state = request.scope.get("state")
    if err_code or actor is None or not isinstance(state, dict):
        return None, None, None, err_code or 401
    principal_id = actor.get("principal_id")
    if not isinstance(principal_id, str) or not principal_id:
        return None, None, None, 401

    allowed_sessions: set[str] | None = None
    authority = state.get("authority")
    auth_sessions = authority.get("session_ids") if isinstance(authority, dict) else None
    if isinstance(auth_sessions, (list, tuple, set, frozenset)):
        allowed_sessions = {str(s) for s in auth_sessions if isinstance(s, str) and s}
    if isinstance(bound_session, str) and bound_session:
        allowed_sessions = (
            {bound_session} if allowed_sessions is None else (allowed_sessions & {bound_session})
        )
    return principal_id, allowed_sessions, state, 0


def _sse_workspace_filter(state: dict[str, Any] | dict) -> str | None:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    authority = state.get("authority") if isinstance(state, dict) else None
    if isinstance(authority, dict) and authority.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        if "*" in (authority.get("scopes") or ()):
            return None
        ws = authority.get("workspace_id")
        if isinstance(ws, str) and ws.strip():
            return ws.strip()
    return None


def _frame_event_name(payload: str) -> str:
    try:
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            ev = parsed.get("type")
            if isinstance(ev, str) and ev:
                return ev
    except (TypeError, ValueError):
        pass
    return "message"


def _parse_session_ids(request: Request) -> tuple[str, ...] | None:
    raw = request.query_params.getlist("session_id")
    if not raw:
        return None
    out: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            trimmed = part.strip()
            if trimmed and trimmed not in out:
                out.append(trimmed)
    return tuple(out) if out else None


def register(app) -> None:
    """Register ``GET /api/events/stream`` for durable sequence-based SSE catch-up & tailing."""

    @app.get("/api/events/stream")
    async def api_events_stream(request: Request):
        principal_id, allowed_sessions, state, err_code = _authorize_sse_request(request)
        if err_code or principal_id is None or state is None:
            status = 403 if err_code == 403 else 401
            msg = "forbidden" if status == 403 else "unauthorized"
            return JSONResponse({"error": msg}, status_code=status)

        after_seq = parse_last_event_id(request.headers.get("last-event-id"))
        if after_seq <= 0:
            after_seq = parse_last_event_id(request.query_params.get("after_seq"))
        session_ids = _parse_session_ids(request)
        if allowed_sessions is not None:
            if session_ids is not None and any(sid not in allowed_sessions for sid in session_ids):
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if session_ids is None:
                session_ids = tuple(sorted(allowed_sessions))
        ws_filter = _sse_workspace_filter(state)
        from openprogram.state.session_collab import (
            get_session_collab_store,
            has_initialized_collab_store,
        )

        if ws_filter is not None and session_ids and has_initialized_collab_store():
            def access(sids=session_ids) -> tuple[bool, bool]:
                """Whether one of them is closed to this caller, and whether all are open."""
                cstore = get_session_collab_store()
                may = {sid: cstore.can_principal_access(sid, principal_id) for sid in sids}
                return any(cstore.session_has_collaborators(sid) for sid in sids if not may[sid]), all(may.values())

            closed, all_open = await asyncio.to_thread(access)
            if closed:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if all_open:
                ws_filter = None
        once = str(request.query_params.get("once") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        buf = get_replay_buffer()
        auth_state = getattr(request.app.state, "owner_auth", None)
        device_id = state.get("device_id")

        async def _generate():
            queue = None
            unsubscribe = None
            unwatch = None
            revoked = asyncio.Event()
            if (
                not once
                and auth_state is not None
                and isinstance(device_id, str)
                and device_id
                and hasattr(auth_state, "devices")
                and hasattr(auth_state.devices, "watch")
            ):
                loop = asyncio.get_running_loop()

                def _on_revoked() -> None:
                    try:
                        if not loop.is_closed():
                            loop.call_soon_threadsafe(revoked.set)
                    except RuntimeError:
                        pass

                unwatch = auth_state.devices.watch(device_id, _on_revoked)
            if not once:
                queue, unsubscribe = buf.subscribe(
                    session_ids=session_ids,
                    principal_id=principal_id,
                    workspace_id=ws_filter,
                )
            try:
                replay = buf.replay_since(
                    after_seq,
                    session_ids=session_ids,
                    principal_id=principal_id,
                    workspace_id=ws_filter,
                )
                last_sent_seq = (
                    replay.latest_seq if after_seq > replay.latest_seq else after_seq
                )
                if replay.truncated:
                    sync_seq = (
                        replay.latest_seq
                        if after_seq > replay.latest_seq
                        else max(after_seq, replay.oldest_seq - 1)
                    )
                    sync_payload = json.dumps({
                        "after_seq": after_seq,
                        "oldest_seq": replay.oldest_seq,
                        "latest_seq": replay.latest_seq,
                    })
                    yield format_sse_event(
                        sync_seq,
                        sync_payload,
                        event="sync_required",
                    )
                for entry in replay.entries:
                    yield format_sse_event(
                        entry.seq,
                        entry.payload,
                        event=_frame_event_name(entry.payload),
                    )
                    if entry.seq > last_sent_seq:
                        last_sent_seq = entry.seq

                if once or queue is None:
                    return

                while not revoked.is_set():
                    get_task = asyncio.create_task(queue.get())
                    revoke_task = asyncio.create_task(revoked.wait())
                    try:
                        done, pending = await asyncio.wait(
                            {get_task, revoke_task},
                            timeout=KEEPALIVE_INTERVAL_S,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if revoke_task in done or revoked.is_set():
                            break
                        if not done:
                            yield ": keepalive\n\n"
                            continue
                        entry = get_task.result()
                    except BaseException:
                        get_task.cancel()
                        revoke_task.cancel()
                        raise
                    if entry.seq <= last_sent_seq:
                        continue
                    yield format_sse_event(
                        entry.seq,
                        entry.payload,
                        event=_frame_event_name(entry.payload),
                    )
                    if entry.seq > last_sent_seq:
                        last_sent_seq = entry.seq
            finally:
                if unwatch is not None:
                    unwatch()
                if unsubscribe is not None:
                    unsubscribe()

        return StreamingResponse(
            _generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
