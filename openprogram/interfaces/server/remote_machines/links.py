"""One connection per remote OpenProgram machine: its lists and its state.

For every switched-on machine with an ``openprogram`` connection this
Worker keeps one WebSocket to that computer's Worker, signed in with the
device credential from pairing. It asks for that computer's conversations
and projects, holds the answers in memory while connected, and asks again
whenever that computer says something changed. Nothing is written to disk.

Lists here are this computer's items followed by each connected machine's:
a conversation row carries the ``machine_id`` it lives on; a project's id
becomes ``@<machine>/<id>`` so it never meets one of this computer's, and
its ``machine_id`` is that machine, so the sidebar groups and marks it as
it does a project on an SSH host. ``owner_of`` answers which machine a
conversation id lives on, for ``forward``.

A Worker that does not name the ``remote_machine`` capability is not
connected: the machine shows that it needs an update and nothing is
forwarded to it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

from openprogram.host._platform.asyncio import run_in_background

_log = logging.getLogger(__name__)

#: Seconds between attempts while a machine cannot be reached.
RETRY_SECONDS = 5.0
#: Graceful stale-while-reconnecting window before clearing cached peer catalogs.
FORGET_GRACE_SECONDS = 25.0
#: Seconds a burst of change notices waits before the lists are asked for again.
REFRESH_DELAY_SECONDS = 0.4
#: Frames from the other computer that mean its lists changed and need a re-ask.
CHANGE_FRAMES = frozenset({
    "sessions_list", "projects_changed", "session_alias_changed",
    "running_task", "running_task_clear", "chat_ack", "app_activity",
})
NEEDS_UPDATE = "The other computer's OpenProgram needs an update before it can be used from here."

_lock = threading.Lock()
# machine id -> rows / projects as that computer sent them
_sessions: dict[str, list[dict]] = {}
_projects: dict[str, list[dict]] = {}
# conversation id -> machine id, for conversations listed or created there
_owner: dict[str, str] = {}
# execution id / command id -> machine id, for remote execution & steer routing
_execution_owner: dict[str, str] = {}
_command_owner: dict[str, str] = {}
# machine id -> the address that answered last
_route: dict[str, str] = {}
_tasks: dict[str, asyncio.Task] = {}
_wakeups: dict[str, asyncio.Event] = {}
_stop: asyncio.Event | None = None


def project_key(machine_id: str, project_id: str) -> str:
    return f"@{machine_id}/{project_id}"


def split_project_key(value: Any) -> tuple[str, str] | None:
    """``(machine id, project id)`` for a project id from another machine, else None."""
    text = str(value or "")
    if not text.startswith("@") or "/" not in text:
        return None
    machine_id, project_id = text[1:].split("/", 1)
    return (machine_id, project_id) if machine_id and project_id else None


def owner_of(session_id: Any) -> str | None:
    """The machine a conversation lives on, when it is not this computer."""
    with _lock:
        return _owner.get(str(session_id or ""))


def claim(session_id: str, machine_id: str) -> None:
    """A conversation created on ``machine_id`` from here lives there from its first frame."""
    if session_id:
        with _lock:
            _owner.setdefault(session_id, machine_id)


def claim_execution(execution_id: Any, machine_id: str) -> None:
    """Record which remote machine owns ``execution_id`` for HTTP execution proxying."""
    if isinstance(execution_id, str) and execution_id and machine_id:
        with _lock:
            _execution_owner.setdefault(execution_id, machine_id)


def execution_owner(execution_id: Any) -> str | None:
    """The remote machine owning ``execution_id``, or None."""
    if not isinstance(execution_id, str) or not execution_id:
        return None
    with _lock:
        return _execution_owner.get(execution_id)


def claim_command(command_id: Any, machine_id: str) -> None:
    """Record which remote machine owns ``command_id`` for HTTP steer withdraw proxying."""
    if isinstance(command_id, str) and command_id and machine_id:
        with _lock:
            _command_owner.setdefault(command_id, machine_id)


def command_owner(command_id: Any) -> str | None:
    """The remote machine owning ``command_id``, or None."""
    if not isinstance(command_id, str) or not command_id:
        return None
    with _lock:
        return _command_owner.get(command_id)


def route_of(machine_id: str) -> str:
    with _lock:
        return _route.get(machine_id, "")


def remote_session_rows(local_ids: set[str]) -> list[dict]:
    """Every connected machine's conversation rows, marked with the machine; a local id wins."""
    with _lock:
        snapshot = {machine_id: list(rows) for machine_id, rows in _sessions.items()}
    rows: list[dict] = []
    for machine_id, items in snapshot.items():
        for row in items:
            if isinstance(row, dict) and row.get("id") and row["id"] not in local_ids:
                rows.append({**row, "machine_id": machine_id})
    return rows


def remote_projects(local_session_ids: set[str]) -> list[dict]:
    """Every connected machine's projects, under ids of their own and marked with the machine."""
    with _lock:
        snapshot = {machine_id: list(items) for machine_id, items in _projects.items()}
    projects: list[dict] = []
    for machine_id, items in snapshot.items():
        for project in items:
            if not isinstance(project, dict) or not project.get("id"):
                continue
            ids = [sid for sid in project.get("session_ids") or [] if sid not in local_session_ids]
            projects.append({
                **project,
                "id": project_key(machine_id, str(project["id"])),
                "machine_id": machine_id,
                "is_default": False,
                "session_ids": ids,
                "session_count": len(ids),
                "logo_url": "",
                "logo_version": "",
                "remote": True,
            })
    return projects


def remote_project_for(session_id: str) -> str | None:
    machine_id = owner_of(session_id)
    if machine_id is None:
        return None
    with _lock:
        items = list(_projects.get(machine_id) or [])
    for project in items:
        if session_id in (project.get("session_ids") or []):
            return project_key(machine_id, str(project["id"]))
    default = next((p for p in items if p.get("is_default")), None)
    return project_key(machine_id, str(default["id"])) if default else None


# ---- what pages are told -------------------------------------------------------


def _lists_changed() -> None:
    """Every page lists again: the merged conversations now, the projects on request."""
    try:
        from openprogram.interfaces.server import server as _s
        from openprogram.interfaces.server.websocket_actions.session.listing import broadcast_sessions_list
        broadcast_sessions_list()
        _s._broadcast(json.dumps({"type": "projects_changed", "data": {}}))
    except Exception:
        _log.debug("remote list broadcast failed", exc_info=True)


def _forget(machine_id: str) -> None:
    with _lock:
        had = machine_id in _sessions or machine_id in _projects
        _sessions.pop(machine_id, None)
        _projects.pop(machine_id, None)
        _route.pop(machine_id, None)
        for sid in [sid for sid, owner in _owner.items() if owner == machine_id]:
            _owner.pop(sid, None)
        for eid in [eid for eid, owner in _execution_owner.items() if owner == machine_id]:
            _execution_owner.pop(eid, None)
        for cid in [cid for cid, owner in _command_owner.items() if owner == machine_id]:
            _command_owner.pop(cid, None)
    if had:
        _lists_changed()


def _store(machine_id: str, kind: str, items: list[dict]) -> None:
    with _lock:
        if kind == "sessions":
            clean = [row for row in items if isinstance(row, dict) and row.get("id") and not row.get("machine_id")]
            prev_ids = {
                str(r["id"]) for r in (_sessions.get(machine_id) or ())
                if isinstance(r, dict) and r.get("id")
            }
            current_ids = {str(row["id"]) for row in clean}
            _sessions[machine_id] = clean
            for sid in prev_ids - current_ids:
                if _owner.get(sid) == machine_id:
                    _owner.pop(sid, None)
            for row in clean:
                _owner[str(row["id"])] = machine_id
        else:
            _projects[machine_id] = items
    try:
        from openprogram.state.mesh_state import get_mesh_state_store

        mstore = get_mesh_state_store()
        if kind == "sessions":
            mstore.upsert_sessions(machine_id, [r for r in items if isinstance(r, dict)])
        else:
            mstore.upsert_projects(machine_id, [p for p in items if isinstance(p, dict)])
    except Exception:
        _log.debug("mesh catalog sync skipped for %s", machine_id, exc_info=True)
    _lists_changed()


def _apply_remote_session_updated(machine_id: str, data: dict) -> None:
    sid = str(data.get("id") or "")
    if not sid:
        return
    patched = {**data, "machine_id": machine_id}
    with _lock:
        _owner[sid] = machine_id
        rows = _sessions.setdefault(machine_id, [])
        for idx, row in enumerate(rows):
            if isinstance(row, dict) and row.get("id") == sid:
                rows[idx] = {**row, **patched}
                break
        else:
            rows.append(patched)
    try:
        from openprogram.interfaces.server import server as _s
        _s._broadcast(json.dumps({"type": "session_updated", "data": patched}, default=str))
    except Exception:
        _log.debug("remote session_updated broadcast failed", exc_info=True)


def _apply_remote_session_deleted(machine_id: str, session_id: str) -> None:
    if not session_id:
        return
    with _lock:
        rows = _sessions.get(machine_id)
        if rows is not None:
            _sessions[machine_id] = [r for r in rows if not (isinstance(r, dict) and r.get("id") == session_id)]
        if _owner.get(session_id) == machine_id:
            _owner.pop(session_id, None)
    try:
        from openprogram.interfaces.server import server as _s
        _s._broadcast(json.dumps({"type": "session_deleted", "session_id": session_id}, default=str))
    except Exception:
        _log.debug("remote session_deleted broadcast failed", exc_info=True)


def _apply_remote_batch_updated(machine_id: str, data: dict) -> None:
    ids = [str(i) for i in (data.get("ids") or []) if i]
    patch = data.get("patch")
    if (not ids or not isinstance(patch, dict)) and isinstance(data.get("items"), list):
        items = [item for item in data["items"] if isinstance(item, dict) and item.get("id")]
        ids = [str(item["id"]) for item in items]
        if items:
            first = {k: v for k, v in items[0].items() if k != "id"}
            if all({k: v for k, v in item.items() if k != "id"} == first for item in items[1:]):
                patch = first
    if not ids or not isinstance(patch, dict) or not patch:
        return
    id_set = set(ids)
    with _lock:
        rows = _sessions.get(machine_id)
        if rows is not None:
            for idx, row in enumerate(rows):
                if isinstance(row, dict) and row.get("id") in id_set:
                    rows[idx] = {**row, **patch}
    try:
        from openprogram.interfaces.server import server as _s
        _s._broadcast(json.dumps({"type": "sessions_batch_updated", "data": {"ids": ids, "patch": patch}}, default=str))
    except Exception:
        _log.debug("remote sessions_batch_updated broadcast failed", exc_info=True)


def _apply_remote_batch_deleted(machine_id: str, data: dict) -> None:
    ids = [str(i) for i in (data.get("session_ids") or []) if i]
    if not ids:
        return
    id_set = set(ids)
    with _lock:
        rows = _sessions.get(machine_id)
        if rows is not None:
            _sessions[machine_id] = [r for r in rows if not (isinstance(r, dict) and r.get("id") in id_set)]
        for sid in ids:
            if _owner.get(sid) == machine_id:
                _owner.pop(sid, None)
    try:
        from openprogram.interfaces.server import server as _s
        _s._broadcast(json.dumps({"type": "sessions_batch_deleted", "data": {"session_ids": ids}}, default=str))
    except Exception:
        _log.debug("remote sessions_batch_deleted broadcast failed", exc_info=True)


# ---- the connection --------------------------------------------------------------


def _is_local_route(route: str) -> bool:
    """Return True if *route* targets loopback, RFC1918 LAN, link-local, or `.local` mDNS."""
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(route).hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_unspecified
    except ValueError:
        return False


def _ws_proxy_for(route: str) -> str | None:
    """Bypass HTTP proxies for local/LAN routes; honor system/policy proxy for public routes."""
    if _is_local_route(route):
        return None
    from openprogram.host.security.http_proxy import proxy_for_url

    return proxy_for_url(ws_url(route))


async def _close_quietly(socket: Any) -> None:
    try:
        await socket.close()
    except Exception:
        _log.debug("error closing superseded remote WebSocket", exc_info=True)


def ws_url(route: str) -> str:
    return ("wss://" + route[len("https://"):] if route.startswith("https://")
            else "ws://" + route[len("http://"):]) + "/ws"


async def open_socket(route: str, token: str):
    """A WebSocket to another computer's Worker, signed in as this paired computer."""
    from websockets.asyncio.client import connect

    is_local = _is_local_route(route)
    proxy_url = _ws_proxy_for(route)
    return await connect(
        ws_url(route),
        additional_headers={"Authorization": f"Bearer {token}"},
        open_timeout=5.0 if is_local else 15.0,
        max_size=None,
        proxy=proxy_url,
        ping_interval=15,
        ping_timeout=20,
    )


async def open_best_socket(
    routes: list[str],
    token: str,
    *,
    preferred: str = "",
    local_prefer_s: float = 0.3,
) -> tuple[str, Any]:
    """Race all routes concurrently (Happy Eyeballs) preferring local/LAN within *local_prefer_s*."""
    ordered = list(dict.fromkeys([r for r in ([preferred] + list(routes)) if r]))
    if not ordered:
        raise ValueError("no routes available")
    if len(ordered) == 1:
        return ordered[0], await open_socket(ordered[0], token)

    local_routes = [r for r in ordered if _is_local_route(r)]

    async def _attempt(route: str) -> tuple[str, Any]:
        return route, await open_socket(route, token)

    pending: dict[asyncio.Task[tuple[str, Any]], str] = {
        asyncio.create_task(_attempt(r)): r for r in ordered
    }
    remote_winner: tuple[str, Any] | None = None
    last_exc: Exception | None = None
    revoked_exc: Exception | None = None
    deadline_local: float | None = None

    try:
        while pending:
            timeout: float | None = None
            if deadline_local is not None:
                rem = deadline_local - time.monotonic()
                if rem <= 0.0:
                    break
                timeout = rem
            done, _ = await asyncio.wait(
                pending.keys(),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
            for t in done:
                route = pending.pop(t)
                try:
                    win_route, sock = t.result()
                except Exception as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status in (401, 403) and revoked_exc is None:
                        revoked_exc = exc
                    if last_exc is None:
                        last_exc = exc
                    continue

                if _is_local_route(win_route):
                    if remote_winner is not None:
                        await _close_quietly(remote_winner[1])
                    return win_route, sock

                if remote_winner is None:
                    remote_winner = (win_route, sock)
                    has_pending_local = any(r in local_routes for r in pending.values())
                    if not has_pending_local:
                        return remote_winner
                    deadline_local = time.monotonic() + max(0.05, float(local_prefer_s))
                else:
                    await _close_quietly(sock)

        if remote_winner is not None:
            return remote_winner
        if revoked_exc is not None:
            raise revoked_exc
        if last_exc is not None:
            raise last_exc
        raise ConnectionError("all remote routes failed")
    finally:
        for t in list(pending):
            t.cancel()
        if pending:
            results = await asyncio.gather(*pending.keys(), return_exceptions=True)
            for item in results:
                if isinstance(item, tuple) and len(item) == 2 and hasattr(item[1], "close"):
                    await _close_quietly(item[1])


def _machine(machine_id: str):
    from openprogram.host.machines import get_machine
    machine = get_machine(machine_id)
    from openprogram.host.machines.peer import is_paired
    if machine is None or not machine.enabled or not is_paired(machine):
        return None
    return machine


def _note(machine, ok: bool, message: str = "") -> None:
    from openprogram.host.machines.status import note
    note(machine, ok, message)


async def _session(machine_id: str, socket) -> None:
    """Read one connection until it closes: lists in, change notices answered with a new ask."""
    from openprogram.interfaces.server.handshake import REMOTE_CAPABILITY

    pending: asyncio.TimerHandle | None = None
    loop = asyncio.get_running_loop()
    ready = False

    async def ask() -> None:
        await socket.send(json.dumps({"action": "list_sessions", "local_only": True}))
        await socket.send(json.dumps({"action": "list_projects", "local_only": True}))

    def ask_later() -> None:
        nonlocal pending
        if pending is None:
            def fire() -> None:
                nonlocal pending
                pending = None
                run_in_background(ask(), what="asking a remote machine for its lists")
            pending = loop.call_later(REFRESH_DELAY_SECONDS, fire)

    async def _iter_frames():
        try:
            from websockets.exceptions import ConnectionClosed as _WSConnectionClosed
        except ImportError:
            _WSConnectionClosed = ()  # type: ignore[misc, assignment]
        if hasattr(socket, "recv"):
            while True:
                try:
                    yield await asyncio.wait_for(socket.recv(), timeout=35.0)
                except TimeoutError:
                    if hasattr(socket, "ping"):
                        pong = await socket.ping()
                        if asyncio.iscoroutine(pong) or isinstance(pong, asyncio.Future):
                            await asyncio.wait_for(pong, timeout=10.0)
                    else:
                        await ask()
                        yield await asyncio.wait_for(socket.recv(), timeout=10.0)
                except (StopAsyncIteration, _WSConnectionClosed):
                    return
        else:
            async for raw in socket:
                yield raw

    try:
        async for text in _iter_frames():
            try:
                frame = json.loads(text)
            except (TypeError, ValueError):
                continue
            kind = frame.get("type") if isinstance(frame, dict) else None
            if kind == "worker_capabilities":
                capabilities = (frame.get("server") or {}).get("capabilities") or []
                machine = _machine(machine_id)
                if REMOTE_CAPABILITY not in capabilities:
                    if machine is not None:
                        _note(machine, False, NEEDS_UPDATE)
                    return
                ready = True
                if machine is not None:
                    _note(machine, True, route_of(machine_id))
                await ask()
            elif not ready:
                continue
            elif kind == "sessions_list" and isinstance(frame.get("data"), list):
                if frame.get("broadcast") or frame.get("has_more") or frame.get("include_archived") is False:
                    ask_later()
                else:
                    _store(machine_id, "sessions", [row for row in frame["data"] if isinstance(row, dict)])
            elif kind == "projects_list":
                projects = (frame.get("data") or {}).get("projects")
                if isinstance(projects, list):
                    _store(machine_id, "projects", [p for p in projects if isinstance(p, dict)])
            elif kind == "session_updated" and isinstance(frame.get("data"), dict):
                _apply_remote_session_updated(machine_id, frame["data"])
            elif kind == "session_deleted":
                _apply_remote_session_deleted(machine_id, str(frame.get("session_id") or ""))
            elif kind == "sessions_batch_updated" and isinstance(frame.get("data"), dict):
                _apply_remote_batch_updated(machine_id, frame["data"])
            elif kind == "sessions_batch_deleted" and isinstance(frame.get("data"), dict):
                _apply_remote_batch_deleted(machine_id, frame["data"])
            elif kind in CHANGE_FRAMES:
                ask_later()
    finally:
        if pending is not None:
            pending.cancel()


async def _run(machine_id: str, stop: asyncio.Event, wake: asyncio.Event) -> None:
    import random
    import time as _time
    from openprogram.host.machines.peer import credential

    retry_attempt = 0
    disconnected_since: float | None = None
    while not stop.is_set():
        machine = _machine(machine_id)
        if machine is None:
            return
        routes, token = credential(machine)
        reason = "not paired"
        revoked = False
        if token and routes:
            try:
                route, socket = await open_best_socket(routes, token, preferred=route_of(machine_id))
                with _lock:
                    _route[machine_id] = route
                retry_attempt = 0
                disconnected_since = None
                try:
                    async with socket:
                        await _session(machine_id, socket)
                    reason = "the connection closed"
                except Exception as exc:
                    reason = f"{route}: {exc.__class__.__name__}"
                if disconnected_since is None:
                    disconnected_since = _time.monotonic()
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (401, 403):
                    revoked = True
                    reason = "the other computer revoked this one; pair again"
                else:
                    reason = f"{exc.__class__.__name__}: {exc}"
                if disconnected_since is None:
                    disconnected_since = _time.monotonic()
        else:
            revoked = True

        machine = _machine(machine_id)
        if machine is None:
            _forget(machine_id)
            return
        if revoked or (disconnected_since is not None and (_time.monotonic() - disconnected_since) >= FORGET_GRACE_SECONDS):
            _forget(machine_id)
        _note(machine, False, reason)
        wake.clear()
        base_delay = min(15.0, 0.5 * (2 ** min(6, retry_attempt)))
        delay = max(0.2, base_delay * (1.0 + random.uniform(-0.2, 0.2)))
        retry_attempt += 1
        try:
            await asyncio.wait_for(wake.wait(), delay)
        except asyncio.TimeoutError:
            pass
    _forget(machine_id)


def sync() -> None:
    """Start a connection for each remote machine that has none; end those whose machine is gone.

    Safe from any thread; runs on the server loop.
    """
    from openprogram.interfaces.server import server as _s
    loop = getattr(_s, "_loop", None)
    if loop is None or loop.is_closed() or _stop is None:
        return
    loop.call_soon_threadsafe(_sync_on_loop)


def _wanted_machine_ids() -> set[str]:
    from openprogram.host.machines import list_machines
    from openprogram.host.machines.peer import is_paired
    return {machine.id for machine in list_machines() if machine.enabled and is_paired(machine)}


def _sync_on_loop(wanted: set[str] | None = None) -> None:
    if _stop is None or _stop.is_set():
        return
    if wanted is None:
        wanted = _wanted_machine_ids()
    for machine_id, task in list(_tasks.items()):
        if task.done() or machine_id not in wanted:
            task.cancel()
            _tasks.pop(machine_id, None)
            _wakeups.pop(machine_id, None)
            _forget(machine_id)
    for machine_id in wanted:
        if machine_id in _tasks:
            _wakeups[machine_id].set()  # an edited machine tries again now
            continue
        wake = asyncio.Event()
        _wakeups[machine_id] = wake
        _tasks[machine_id] = asyncio.create_task(_run(machine_id, _stop, wake),
                                                 name=f"remote-machine-{machine_id}")


async def run_remote_machines(stop: asyncio.Event) -> None:
    """Keep the connections for as long as the Worker runs."""
    global _stop
    _stop = stop
    try:
        wanted = await asyncio.to_thread(_wanted_machine_ids)
        _sync_on_loop(wanted)
        await stop.wait()
    finally:
        for task in list(_tasks.values()):
            task.cancel()
        if _tasks:
            await asyncio.gather(*_tasks.values(), return_exceptions=True)
        _tasks.clear()
        _wakeups.clear()
        for machine_id in list(_sessions) + list(_projects):
            _forget(machine_id)


__all__ = [
    "FORGET_GRACE_SECONDS",
    "claim",
    "claim_command",
    "claim_execution",
    "command_owner",
    "execution_owner",
    "open_best_socket",
    "open_socket",
    "owner_of",
    "project_key",
    "remote_project_for",
    "remote_projects",
    "remote_session_rows",
    "route_of",
    "run_remote_machines",
    "split_project_key",
    "sync",
    "ws_url",
]
