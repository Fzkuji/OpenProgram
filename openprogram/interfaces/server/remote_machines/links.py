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

Two entries that lead to one OpenProgram become one as soon as it is
connected (``_one_entry``); the id of the other keeps its conversations,
projects and pages (``merge``).

A Worker that does not name the ``remote_machine`` capability is not
connected: the machine shows that it needs an update and nothing is
forwarded to it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
from typing import Any

from openprogram.host._platform.asyncio import run_in_background

from .own_computers import while_connected

_log = logging.getLogger(__name__)

#: Seconds between attempts while a machine cannot be reached.
RETRY_SECONDS = 5.0
#: Seconds a burst of change notices waits before the lists are asked for again.
REFRESH_DELAY_SECONDS = 0.4
RECONCILE_SECONDS = 60.0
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
# Bare IDs can refer to independent records imported on multiple computers.
_seen_owner: dict[str, set[str]] = {}
_ambiguous_ids: set[str] = set()
# machine id -> the credential its connection signed in with, and the machines that have a new one since
_signed_in: dict[str, str] = {}
_renewed: set[str] = set()
# an earlier id of a machine -> the one it has now (``Machine.also``), read again with every ``sync``
_earlier_ids: dict[str, str] = {}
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
    """``(machine id, project id)`` for a project id from another machine, else None. The machine id is the one
    its entry has now: a project written down before two entries were merged is still found."""
    text = str(value or "")
    if not text.startswith("@") or "/" not in text:
        return None
    machine_id, project_id = text[1:].split("/", 1)
    if not machine_id or not project_id:
        return None
    return current_id(machine_id), project_id


def owner_of(session_id: Any) -> str | None:
    """The machine a conversation lives on, when it is not this computer."""
    with _lock:
        return _owner.get(str(session_id or ""))


def ambiguous(session_id: str) -> bool:
    """Remember conflicts even after one peer goes away, for tabs already open."""
    with _lock:
        return session_id in _ambiguous_ids


def current_id(machine_id: str) -> str:
    """``machines.canonical_id`` from memory, for the event loop: what the machine with this id is called now."""
    return _earlier_ids.get(machine_id, machine_id)


def _note_owner(session_id: str, machine_id: str) -> None:
    owners = _seen_owner.setdefault(session_id, set())
    owners.add(machine_id)
    if len(owners) > 1:
        _ambiguous_ids.add(session_id)


def merge(keep: str, gone: str, *, credential_of: str = "", said: str = ""):
    """``machines.merge_machines``, and what is held here of ``gone`` is ``keep``'s from then on."""
    from openprogram.host.machines import merge_machines

    machine = merge_machines(keep, gone, credential_of=credential_of, said=said)
    with _lock:
        for old in machine.also:
            _earlier_ids[old] = machine.id
            for held in (_sessions, _projects, _route):
                if old in held:
                    held.setdefault(machine.id, held.pop(old))
            for owned in (_owner, _execution_owner, _command_owner):
                owned.update({name: machine.id for name, owner in owned.items() if owner == old})
            for session_id, owners in _seen_owner.items():
                if old in owners:
                    owners.discard(old)
                    owners.add(machine.id)
                    if len(owners) == 1:
                        _ambiguous_ids.discard(session_id)
    _lists_changed()
    return machine


def claim(session_id: str, machine_id: str) -> None:
    """A conversation created on ``machine_id`` from here lives there from its first frame."""
    if session_id:
        with _lock:
            machine_id = current_id(machine_id)
            _note_owner(session_id, machine_id)
            _owner.setdefault(session_id, machine_id)


def claim_execution(execution_id: Any, machine_id: str) -> None:
    """Record which remote machine owns ``execution_id`` for HTTP execution proxying."""
    if isinstance(execution_id, str) and execution_id and machine_id:
        with _lock:
            _execution_owner.setdefault(execution_id, current_id(machine_id))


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
            _command_owner.setdefault(command_id, current_id(machine_id))


def command_owner(command_id: Any) -> str | None:
    """The remote machine owning ``command_id``, or None."""
    if not isinstance(command_id, str) or not command_id:
        return None
    with _lock:
        return _command_owner.get(command_id)


def route_of(machine_id: str) -> str:
    with _lock:
        return _route.get(current_id(machine_id), "")


def remote_session_rows(local_ids: set[str]) -> list[dict]:
    """Every connected machine's conversation rows, marked with the machine; a local id wins."""
    with _lock:
        snapshot = {machine_id: list(rows) for machine_id, rows in _sessions.items()}
        blocked = _ambiguous_ids.copy()
    rows: list[dict] = []
    for machine_id, items in snapshot.items():
        for row in items:
            if isinstance(row, dict) and row.get("id") and row["id"] not in local_ids and row["id"] not in blocked:
                rows.append({**row, "machine_id": machine_id})
    return rows


def remote_projects(local_session_ids: set[str]) -> list[dict]:
    """Every connected machine's projects, under ids of their own and marked with the machine."""
    with _lock:
        snapshot = {machine_id: list(items) for machine_id, items in _projects.items()}
        blocked = _ambiguous_ids.copy()
    projects: list[dict] = []
    for machine_id, items in snapshot.items():
        for project in items:
            if not isinstance(project, dict) or not project.get("id"):
                continue
            ids = [sid for sid in project.get("session_ids") or [] if sid not in local_session_ids and sid not in blocked]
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
        if machine_id in _earlier_ids:
            return  # Its connection is about to end.
        if kind == "sessions":
            clean = [row for row in items if isinstance(row, dict) and row.get("id") and not row.get("machine_id")]
            if _sessions.get(machine_id) == clean:
                return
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
                sid = str(row["id"])
                _note_owner(sid, machine_id)
                _owner.setdefault(sid, machine_id)
        else:
            if _projects.get(machine_id) == items:
                return
            _projects[machine_id] = items
    _lists_changed()


def _apply_remote_session_updated(machine_id: str, data: dict) -> None:
    sid = str(data.get("id") or "")
    if not sid:
        return
    patched = {**data, "machine_id": machine_id}
    with _lock:
        _note_owner(sid, machine_id)
        _owner.setdefault(sid, machine_id)
        rows = _sessions.setdefault(machine_id, [])
        for idx, row in enumerate(rows):
            if isinstance(row, dict) and row.get("id") == sid:
                rows[idx] = {**row, **patched}
                break
        else:
            rows.append(patched)
        blocked = sid in _ambiguous_ids
    if blocked:
        _lists_changed()
        return
    try:
        from openprogram.interfaces.server import server as _s
        _s._broadcast(json.dumps({"type": "session_updated", "data": patched, "machine_id": machine_id}, default=str))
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
        _s._broadcast(json.dumps({"type": "session_deleted", "session_id": session_id, "machine_id": machine_id}, default=str))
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
        _s._broadcast(json.dumps({"type": "sessions_batch_updated", "data": {"ids": ids, "patch": patch},
                                 "machine_id": machine_id}, default=str))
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
        _s._broadcast(json.dumps({"type": "sessions_batch_deleted", "data": {"session_ids": ids},
                                 "machine_id": machine_id}, default=str))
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


#: Seconds one loaded trust store is used before it is read again.
TLS_CONTEXT_SECONDS = 3600.0
_tls_lock = threading.Lock()
_tls: tuple[ssl.SSLContext, float] | None = None


async def _tls_context() -> ssl.SSLContext:
    """The client TLS context every remote connection shares, loaded off the event loop."""
    held = _tls
    if held is not None and time.monotonic() - held[1] < TLS_CONTEXT_SECONDS:
        return held[0]
    return await asyncio.to_thread(_load_tls_context)


def _load_tls_context() -> ssl.SSLContext:
    global _tls
    with _tls_lock:
        # ``_forget_tls_context`` clears the global without this lock.
        held = _tls
        if held is None or time.monotonic() - held[1] >= TLS_CONTEXT_SECONDS:
            held = _tls = (ssl.create_default_context(), time.monotonic())
        return held[0]


def _forget_tls_context() -> None:
    """Read the trust store again next time: it may have gained the certificate refused now."""
    global _tls
    _tls = None


def _websocket_client() -> tuple[Any, Any]:
    """``(connect, its connection class)``. The first connection loads the library: not on the event loop."""
    from websockets.asyncio.client import connect

    from openprogram.host.security.websocket_proxy import client_connection

    return connect, client_connection()


def _admitted(route: str, token: str, timeout: float, proxy_url: str | None, tls: dict[str, Any]) -> bool:
    """Whether the credential may go to ``route``, asked the way the WebSocket will go (``machines.proof``)."""
    import httpx

    from openprogram.host.machines import proof

    through: dict[str, Any] = {"trust_env": False}
    if "ssl" in tls:
        through["verify"] = tls["ssl"]
    if proxy_url:
        through["proxy"] = httpx.Proxy(proxy_url, ssl_context=tls.get("proxy_ssl"))
    try:
        return proof.admits(route, token, timeout=timeout, **through)
    except httpx.ConnectError as exc:
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            _forget_tls_context()
        raise


async def open_socket(route: str, token: str):
    """A WebSocket to another computer's Worker, signed in as this paired computer."""
    from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER

    connect, connection = await asyncio.to_thread(_websocket_client)
    is_local = _is_local_route(route)
    # The system proxy lookup can take milliseconds and is asked on every
    # attempt, so a proxy that changed is used by the next one.
    proxy_url = None if is_local else await asyncio.to_thread(_ws_proxy_for, route)
    url = ws_url(route)
    # Left to the library, each attempt loads the trust store on the event loop.
    tls: dict[str, Any] = {}
    if url.startswith("wss://"):
        tls["ssl"] = await _tls_context()
    if proxy_url and proxy_url.startswith("https://"):
        tls["proxy_ssl"] = await _tls_context()
    timeout = 5.0 if is_local else 15.0
    # An address passes from one computer to another: the credential is sent once this one is known.
    if not await asyncio.to_thread(_admitted, route, token, timeout, proxy_url, tls):
        raise ConnectionError(f"{route} is another computer's now")
    try:
        return await connect(
            url,
            # The hop header keeps the frames compressed when an SSH tunnel
            # makes the other computer's address a loopback one.
            additional_headers={"Authorization": f"Bearer {token}", REMOTE_HOP_HEADER: "1"},
            open_timeout=timeout,
            max_size=None,
            proxy=proxy_url,
            ping_interval=15,
            ping_timeout=20,
            create_connection=connection,
            **tls,
        )
    except ssl.SSLCertVerificationError:
        _forget_tls_context()
        raise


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
    # Another id: the entry was merged into that one, which has a connection of its own.
    if machine is None or machine.id != machine_id or not machine.enabled or not is_paired(machine):
        return None
    return machine


def _note(machine, ok: bool, message: str = "") -> None:
    from openprogram.host.machines.status import note
    note(machine, ok, message)


def _note_host(machine, told: Any) -> None:
    """Keep the other computer's own name, system and permanent id, and show them everywhere at once. A name the user typed
    stays; a Worker that does not say them yet is asked for its system."""
    from openprogram.host.machines import note_host
    from openprogram.host.machines.peer import credential, host_facts, named_by_address, note_holder, system_of
    from openprogram.host.machines.status import changed

    told = told if isinstance(told, dict) else {}
    said = str(told.get("name") or "").strip()[:64]
    name = said if named_by_address(machine) else ""
    system = str(told.get("system") or "") or machine.system or system_of(route_of(machine.id), credential(machine)[1])
    if note_host(machine.id, name=name, system=system, **host_facts(told)):
        changed()
    note_holder(machine)
    _one_entry(machine.id, said)


def _note_copy(machine_id: str, copy_of: str) -> None:
    """Keep whether the other computer knows this one's credential as another's: this data folder is a copy."""
    from openprogram.host.machines import change_entry
    from openprogram.host.machines.status import changed

    machine = _machine(machine_id)
    if machine is not None and machine.copy_of != copy_of:
        change_entry(machine_id, lambda raw: raw.update(copy_of=copy_of))
        changed()


def _one_entry(machine_id: str, said: str) -> None:
    """Make one entry of all that lead to the OpenProgram connected as ``machine_id``, and end the credentials
    it gave before there. ``said`` is its own name.

    Two entries are one OpenProgram when both have its permanent id and it
    proves that it gave the credential of the other, too: an id alone is only
    said. Where one has no id, both must also have an address in common, as a
    computer whose data folder was copied can prove the same; one without
    either waits until it has connected itself. Two that have proved a key of
    their own each are two. A Worker that names no id
    cannot prove anything and is asked for the list of credentials it gave. An
    entry whose credential it no longer has is its own when both have the same
    ts.net name.
    """
    from openprogram.host.machines import list_machines
    from openprogram.host.machines.peer import (
        credential,
        end_stale,
        gave,
        is_paired,
        listed_rows,
        renew_copies,
        rows_of,
        same_id,
        share_address,
        share_name,
    )
    from openprogram.host.machines.status import changed

    machine, route = _machine(machine_id), route_of(machine_id)
    if machine is None or not route:
        return
    listed: set[str] | None = None
    merged = False
    entries = [entry for entry in list_machines() if is_paired(entry)]
    for other in entries:
        if other.id in (machine.id, *machine.also) or machine.key and other.key and machine.key != other.key:
            continue
        if not (same_id(machine, other) if machine.host_id and other.host_id else share_address(machine, other)):
            continue
        if machine.host_id or machine.proves:
            same = gave(route, other)
        else:
            if listed is None:
                listed = listed_rows(route, credential(machine)[1])
            same = not other.proves and bool(rows_of(other) & listed or listed and share_name(machine, other))
        if same:
            # The older entry stays: more was written down under its id.
            order = [entry.id for entry in entries]
            first, second = sorted((machine.id, other.id), key=order.index)
            machine = merge(first, second, credential_of=machine.id, said=said)
            merged = True
            _log.info("two entries of one computer are one now: %s", machine.id)
    if merged:
        changed()
        sync()
    renew_copies(machine)
    end_stale(machine, route)


def _name_by_address(machine_id: str) -> None:
    """A computer paired before its name was cut from its address still has the whole label
    (``openprogram-omen``), or a piece of a number: name it as one paired now is."""
    from openprogram.host.machines import note_host
    from openprogram.host.machines.peer import computer_name, named_by_address, routes_of
    from openprogram.host.machines.status import changed

    machine = _machine(machine_id)
    if machine is None or not named_by_address(machine):
        return
    if machine.name.startswith("openprogram-") or machine.name.isdigit():
        if note_host(machine_id, name=computer_name(routes_of(machine.connection.settings))):
            changed()


def _renew_copies(old: str, new: str, routes: list[str]) -> None:
    # The next ``sync`` connects again: the other computer does not end the old credential of a copied data folder.
    _renewed.update(machine_id for machine_id, token in list(_signed_in.items()) if token == old)
    from openprogram.models.gateway.remote_openprogram import renewed
    renewed(old, new, routes)


def _keep_copies_renewed() -> None:
    from openprogram.host.machines import credential_listeners
    if _renew_copies not in credential_listeners:
        credential_listeners.append(_renew_copies)


_keep_copies_renewed()


def _my_devices():
    """The exchange of the list of my devices. The first call loads it: not on the event loop."""
    from openprogram.interfaces.server import my_devices_exchange
    return my_devices_exchange.exchange


def _question(machine_id: str) -> dict[str, str]:
    """What a computer that proves its key is asked. Loads modules, as ``_my_devices`` does."""
    from openprogram.host.machines.proof import row_of
    return _my_devices().question(row_of(_signed_in.get(machine_id, "")))


async def _session(machine_id: str, socket) -> None:
    """Read one connection until it closes: lists in, change notices answered with a new ask."""
    from openprogram.interfaces.server.handshake import REMOTE_CAPABILITY, device_identity
    from .forward import _is_local

    pending: asyncio.TimerHandle | None = None
    loop = asyncio.get_running_loop()
    ready = False
    reconcile: asyncio.Task | None = None
    setup: asyncio.Task | None = None
    # What was asked of a computer that proves its key, and the connection as the list of my devices uses it.
    asked: dict[str, str] = {}
    link: Any = None

    def say(data: dict, action: str = "my_devices", last: bool = False):
        return asyncio.run_coroutine_threadsafe(socket.send(json.dumps({"action": action, **data})), loop)

    async def ask() -> None:
        # Omit the cursor and limit to request the complete catalog (the
        # paginated sidebar broadcasts are only invalidation notices).
        await socket.send(json.dumps({"action": "list_sessions", "local_only": True, "include_archived": True}))
        await socket.send(json.dumps({"action": "list_projects", "local_only": True}))

    def ask_later() -> None:
        nonlocal pending
        if pending is None:
            def fire() -> None:
                nonlocal pending
                pending = None
                run_in_background(ask(), what="asking a remote machine for its lists")
            pending = loop.call_later(REFRESH_DELAY_SECONDS, fire)

    async def reconcile_lists() -> None:
        try:
            while True:
                await asyncio.sleep(RECONCILE_SECONDS)
                await ask()
        except Exception:
            # Let the reader exit and the normal reconnect path take over.
            await _close_quietly(socket)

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
                if ready:
                    continue
                ready = True
                if "my_devices" in capabilities:
                    if "device_keys" in capabilities:
                        asked = await asyncio.to_thread(_question, machine_id)
                    await socket.send(json.dumps({"action": "my_devices",
                                                  "me": await asyncio.to_thread(device_identity), **asked}))
                reconcile = asyncio.create_task(reconcile_lists())
                setup = asyncio.create_task(while_connected(machine_id))
                if machine is not None:
                    _note(machine, True, route_of(machine_id))
                    run_in_background(asyncio.to_thread(_note_host, machine, (frame.get("server") or {}).get("host")),
                                      what="keeping a remote machine's name")
                await ask()
            elif not ready:
                continue
            elif kind == "my_devices" and isinstance(frame.get("data"), dict):
                data = frame["data"]
                if "me" in data or "copy_of" in data:
                    await asyncio.to_thread(_note_copy, machine_id, str(data.get("copy_of") or "")[:64])
                if link is not None:
                    await asyncio.to_thread(_my_devices().handle, link, data)
                elif asked and "sig" in data:
                    link = await asyncio.to_thread(_my_devices().proved, machine_id, _signed_in.get(machine_id, ""),
                                                   asked, data, say, route_of(machine_id))
                    asked = {}
            elif frame.get("machine_id"):
                # A paired Worker may itself be showing this event from a peer.
                continue
            elif kind == "sessions_list" and isinstance(frame.get("data"), list):
                if (frame.get("broadcast") or frame.get("append") or frame.get("has_more")
                        or frame.get("include_archived") is False or frame.get("local_only") is False):
                    ask_later()
                else:
                    _store(machine_id, "sessions", [row for row in frame["data"] if isinstance(row, dict)])
            elif kind == "projects_list":
                projects = (frame.get("data") or {}).get("projects")
                if isinstance(projects, list):
                    _store(machine_id, "projects", [p for p in projects if isinstance(p, dict)])
            elif kind == "external_transcript_changed" and isinstance(frame.get("data"), dict):
                from openprogram.interfaces.server import server as _s

                data = frame["data"]
                advertised = data.get("session_ids")
                if not isinstance(advertised, list):
                    advertised = [data.get("session_id")]
                with _lock:
                    owned = {row["id"] for row in _sessions.get(machine_id, [])}
                ids = [sid for sid in advertised if isinstance(sid, str) and sid in owned
                       and not ambiguous(sid) and owner_of(sid) == machine_id]
                if ids:
                    ids = await asyncio.to_thread(lambda candidates: [sid for sid in candidates if not _is_local(sid)], ids)
                    if ids:
                        for sid in dict.fromkeys(ids):
                            _s._broadcast(json.dumps({"type": kind, "machine_id": machine_id,
                                                      "data": {"session_id": sid, "session_ids": [sid]}}))
            elif kind == "session_updated" and isinstance(frame.get("data"), dict):
                data = frame["data"]
                sid = data.get("id")
                if isinstance(sid, str) and not data.get("machine_id") and not await asyncio.to_thread(_is_local, sid):
                    _apply_remote_session_updated(machine_id, data)
            elif kind == "session_deleted":
                sid = frame.get("session_id")
                if isinstance(sid, str) and not ambiguous(sid) and not await asyncio.to_thread(_is_local, sid):
                    _apply_remote_session_deleted(machine_id, sid)
            elif kind in {"sessions_batch_updated", "sessions_batch_deleted"} and isinstance(frame.get("data"), dict):
                data = dict(frame["data"])

                def remote_id(sid: Any) -> bool:
                    return isinstance(sid, str) and not ambiguous(sid) and not _is_local(sid)

                def remove_local_ids(data: dict) -> None:
                    for key in ("ids", "session_ids"):
                        if isinstance(data.get(key), list):
                            data[key] = [sid for sid in data[key] if remote_id(sid)]
                    if isinstance(data.get("items"), list):
                        data["items"] = [item for item in data["items"]
                                         if isinstance(item, dict) and remote_id(item.get("id"))]

                await asyncio.to_thread(remove_local_ids, data)
                if kind == "sessions_batch_updated":
                    _apply_remote_batch_updated(machine_id, data)
                else:
                    _apply_remote_batch_deleted(machine_id, data)
            elif kind in CHANGE_FRAMES:
                ask_later()
    finally:
        if link is not None:
            link.close()
        if pending is not None:
            pending.cancel()
        if reconcile is not None:
            reconcile.cancel()
            await asyncio.gather(reconcile, return_exceptions=True)
        if setup is not None:
            setup.cancel()
            await asyncio.gather(setup, return_exceptions=True)


async def _run(machine_id: str, stop: asyncio.Event, wake: asyncio.Event) -> None:
    import random
    from openprogram.host.machines.peer import credential

    await asyncio.to_thread(_name_by_address, machine_id)
    retry_attempt = 0
    while not stop.is_set():
        machine = _machine(machine_id)
        if machine is None:
            return
        routes, token = credential(machine)
        reason = "not paired"
        revoked = False
        if token and routes:
            _signed_in[machine_id] = token
            try:
                route, socket = await open_best_socket(routes, token, preferred=route_of(machine_id))
                with _lock:
                    _route[machine_id] = route
                retry_attempt = 0
                try:
                    async with socket:
                        await _session(machine_id, socket)
                    reason = "the connection closed"
                except Exception as exc:
                    reason = f"{route}: {exc.__class__.__name__}"
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (401, 403):
                    revoked = True
                    reason = "the other computer revoked this one; pair again"
                else:
                    reason = f"{exc.__class__.__name__}: {exc}"
        else:
            revoked = True

        machine = _machine(machine_id)
        if machine is None:
            _forget(machine_id)
            return
        if revoked:    # Or its credential was lost here, as when only the settings were restored.
            await asyncio.to_thread(lambda: _my_devices().refused(machine_id))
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
    global _earlier_ids
    from openprogram.host.machines import list_machines
    from openprogram.host.machines.peer import is_paired
    known = list_machines()
    with _lock:
        _earlier_ids = {old: machine.id for machine in known for old in machine.also}
    return {machine.id for machine in known if machine.enabled and is_paired(machine)}


def _sync_on_loop(wanted: set[str] | None = None) -> None:
    if _stop is None or _stop.is_set():
        return
    from openprogram.interfaces.server.remote_machines import passage

    if wanted is None:
        wanted = _wanted_machine_ids()
    for machine_id, task in list(_tasks.items()):
        if task.done() or machine_id not in wanted or machine_id in _renewed:
            task.cancel()
            _tasks.pop(machine_id, None)
            _wakeups.pop(machine_id, None)
            _signed_in.pop(machine_id, None)
            _renewed.discard(machine_id)
            _forget(machine_id)
            if machine_id not in wanted:
                passage.end(machine_id)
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
    "claim",
    "claim_command",
    "claim_execution",
    "command_owner",
    "current_id",
    "execution_owner",
    "merge",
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
