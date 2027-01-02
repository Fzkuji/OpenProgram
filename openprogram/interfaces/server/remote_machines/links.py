"""One connection per remote OpenProgram machine: its lists and its state.

For every switched-on machine with an ``openprogram`` connection this
Worker keeps one WebSocket to that computer's Worker, signed in with the
device credential from pairing. It asks for that computer's conversations
and projects once, holds the answers in memory while connected, and takes the
rows that computer sends into them; what a frame does not say it asks for,
with the stamp of the list it has, and gets only what changed since.
Nothing is written to disk. Windows get no row from here: each conversation
whose row is another one now is named to the sender of this computer's list
(``session.listing.ListSender``).

Lists here are this computer's items followed by each connected machine's:
a conversation row carries the ``machine_id`` it lives on; a project's id
becomes ``@<machine>/<id>``, also where a row names it, so it never meets one
of this computer's, and its ``machine_id`` is that machine, so the sidebar
groups and marks it as it does a project on an SSH host. ``owner_of`` answers which machine a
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
import functools
import itertools
import json
import logging
import ssl
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator

from openprogram.host._platform import changes
from openprogram.host._platform.asyncio import run_in_background
from openprogram.host._platform.language import Both, chinese_of
from openprogram.state.store.session.session_store.index import ROWS_TOPIC

from .own_computers import while_connected

_log = logging.getLogger(__name__)

#: Seconds between attempts while a machine cannot be reached.
RETRY_SECONDS = 5.0
#: Seconds a burst of change notices waits before the lists are asked for again.
REFRESH_DELAY_SECONDS = 0.4
#: Seconds between two questions for what no frame told.
RECONCILE_SECONDS = 60.0
#: Every so many of them the whole list is asked for: what changes without a stamp (``build_sessions_since``) is right again.
WHOLE_LIST_EVERY = 10
#: Frames from the other computer that mean its lists changed and need a re-ask.
CHANGE_FRAMES = frozenset({"projects_changed", "session_alias_changed"})
#: They mean it too from a Worker whose list has no stamp: it does not send a row for each change.
UNSTAMPED_CHANGE_FRAMES = CHANGE_FRAMES | {"running_task", "running_task_clear", "chat_ack"}
#: Frames that say themselves what changed. Workers up to 1.17.0 send parts of rows, and several in one frame.
ROW_FRAMES = frozenset({
    "session_updated", "session_deleted", "sessions_batch_updated", "sessions_batch_deleted", "app_activity"})
#: The fields asked of a project. Its conversations, their number and its last use are in the rows; a Worker that does
#: not know ``fields`` sends them too, and there they count (``_project_of``).
PROJECT_FIELDS = (
    "name", "path", "is_default", "path_missing", "path_replaced", "location_state", "location_revision", "status",
    "hidden", "icon", "description", "source_folders", "same_as", "same_as_choice", "created_at")
NEEDS_UPDATE = Both("The other computer's OpenProgram needs an update before it can be used from here.",
                    "另一台电脑上的 OpenProgram 需要更新，之后才能从这里使用它。")

_lock = threading.Lock()
# machine id -> rows by conversation id / projects, as that computer sent them
_sessions: dict[str, dict[str, dict]] = {}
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


def _merge_projects(keep: str, old: str) -> None:
    """Keep project membership for rows from both snapshots until the next project list."""
    previous = _projects.pop(old, None)
    if not previous:
        return
    current = _projects.get(keep, [])
    projects = {p["id"]: p for p in current if p.get("id")}
    # A legacy row has no project_id. Its only membership is in session_ids.
    assigned = {sid for p in current for sid in p.get("session_ids") or ()}
    assigned.update(sid for sid, row in _sessions.get(keep, {}).items() if row.get("project_id"))
    for project in previous:
        key = project.get("id")
        if not key:
            continue
        target = projects.get(key, project)
        ids = list(target.get("session_ids") or ()) if key in projects else []
        extra = [sid for sid in project.get("session_ids") or () if sid not in assigned]
        assigned.update(extra)
        projects[key] = {**target, "session_ids": ids + extra}
    _projects[keep] = list(projects.values())


def merge(keep: str, gone: str, *, credential_of: str = "", said: str = ""):
    """``machines.merge_machines``, and what is held here of ``gone`` is ``keep``'s from then on."""
    from openprogram.host.machines import merge_machines

    machine = merge_machines(keep, gone, credential_of=credential_of, said=said)
    with _lock:
        ids = {machine.id, *machine.also}
        listed = {sid for entry in ids for sid in _sessions.get(entry, ())}
        # A private conversation may have an owner but no visible row.
        listed.update(sid for sid, owner in _owner.items() if owner in ids)
        had_projects = any(old in _projects for old in machine.also)
    with _telling(listed):
        for old in machine.also:
            _earlier_ids[old] = machine.id
            _merge_projects(machine.id, old)
            if old in _sessions:
                # One that only the other entry listed is not deleted: the next list says.
                _sessions[machine.id] = {**_sessions.pop(old), **_sessions.get(machine.id, {})}
            if old in _route:
                _route.setdefault(machine.id, _route.pop(old))
            for owned in (_owner, _execution_owner, _command_owner):
                owned.update({name: machine.id for name, owner in owned.items() if owner == old})
            for session_id, owners in _seen_owner.items():
                if old in owners:
                    owners.discard(old)
                    owners.add(machine.id)
                    if len(owners) == 1:
                        _ambiguous_ids.discard(session_id)
    if had_projects:
        _projects_changed()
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


def note_route(machine_id: str, route: str) -> None:
    """Record the last route that successfully answered for ``machine_id``."""
    if not machine_id or not route:
        return
    with _lock:
        _route[current_id(machine_id)] = route


def _project_of(machine_id: str) -> Callable[[dict], str | None]:
    """``row -> project key`` for that machine's rows; the caller holds the lock.

    The project a row names; that computer's home project for a row that names
    none, or one its list does not have. A Worker up to 1.16.0 names none in its
    rows: there the project that lists the conversation has it."""
    projects = [project for project in _projects.get(machine_id) or [] if project.get("id")]
    known = {str(project["id"]) for project in projects}
    listed = {sid: str(project["id"]) for project in projects for sid in project.get("session_ids") or []}
    home = next((str(project["id"]) for project in projects if project.get("is_default")), None)

    def key(row: dict) -> str | None:
        found = row.get("project_id")
        if not found or (known and found not in known):
            found = listed.get(row["id"]) or home
        return project_key(machine_id, found) if found else None
    return key


def _rows_shown(ids: Iterable[str] | None = None) -> dict[str, dict]:
    """The connected machines' rows as the list here has them, all or those of ``ids``: with the machine and its
    project's key, and none for an id two machines have. The caller holds the lock."""
    shown: dict[str, dict] = {}
    for machine_id, rows in _sessions.items():
        project_of = _project_of(machine_id)
        for sid in rows if ids is None else [sid for sid in ids if sid in rows]:
            if sid not in _ambiguous_ids:
                shown[sid] = {**rows[sid], "machine_id": machine_id, "project_id": project_of(rows[sid])}
    return shown


def remote_session_rows(local_ids: set[str], only: Iterable[str] | None = None) -> list[dict]:
    """Every connected machine's conversation rows, or those of the ids in ``only``, marked with the machine and its
    project's key; a local id wins."""
    with _lock:
        shown = _rows_shown(only)
    return [row for sid, row in shown.items() if sid not in local_ids]


def out_of_reach(session_id: str) -> bool:
    """Whether another machine has the conversation and it is not listed all the same: that machine is not connected
    any more, or two have one of this id."""
    with _lock:
        owners = _seen_owner.get(session_id)
        return session_id in _ambiguous_ids or bool(owners) and owners.isdisjoint(_sessions)


def remote_projects(local_session_ids: set[str]) -> list[dict]:
    """Every connected machine's projects, under ids of their own and marked with the machine."""
    with _lock:
        snapshot = {machine_id: list(items) for machine_id, items in _projects.items()}
        blocked = _ambiguous_ids.copy()
        members: dict[str | None, list[dict]] = {}
        for row in _rows_shown().values():
            members.setdefault(row["project_id"], []).append(row)
    projects: list[dict] = []
    for machine_id, items in snapshot.items():
        for project in items:
            if not isinstance(project, dict) or not project.get("id"):
                continue
            key = project_key(machine_id, str(project["id"]))
            rows = members.get(key, ())
            listed = project["session_ids"] or [] if "session_ids" in project else [row["id"] for row in rows]
            ids = [sid for sid in listed if sid not in local_session_ids and sid not in blocked]
            projects.append({
                **project,
                "id": key,
                "updated_at": max([project.get("updated_at") or 0, *(row.get("updated_at") or 0 for row in rows)])
                              or project.get("created_at") or 0,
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
        return _project_of(machine_id)(_sessions.get(machine_id, {}).get(session_id) or {"id": session_id})


# ---- the copies and what changes them ------------------------------------------


@contextmanager
def _telling(ids: Iterable[str], *, again: bool = False) -> Iterator[None]:
    """Change the copies under the lock; those of ``ids`` whose row or machine is another one afterwards are named to
    the sender. The machine counts too: a private conversation there has no row, and its deletion is told.
    ``again``: a row that is the same is told too."""
    ids = list(ids)

    def known() -> dict[str, tuple]:
        rows = _rows_shown(ids)
        return {sid: (rows.get(sid), _owner.get(sid)) for sid in ids}

    with _lock:
        before = known()
        yield
        after = known()
    changed = [sid for sid in ids if before[sid] != after[sid] or again and after[sid][0]]
    if changed:
        changes.signal(ROWS_TOPIC, *changed)


def _projects_changed() -> None:
    try:
        from openprogram.interfaces.server.websocket_actions.project import _projects_changed as tell
        tell()
    except Exception:
        _log.debug("remote projects broadcast failed", exc_info=True)


def _forget(machine_id: str) -> None:
    with _telling(_sessions.get(machine_id, ())):
        _sessions.pop(machine_id, None)
        had_projects = _projects.pop(machine_id, None) is not None
        _route.pop(machine_id, None)
        for sid in [sid for sid, owner in _owner.items() if owner == machine_id]:
            _owner.pop(sid, None)
        for eid in [eid for eid, owner in _execution_owner.items() if owner == machine_id]:
            _execution_owner.pop(eid, None)
        for cid in [cid for cid, owner in _command_owner.items() if owner == machine_id]:
            _command_owner.pop(cid, None)
    if had_projects:
        _projects_changed()


def _store(machine_id: str, kind: str, items: list[dict]) -> None:
    """That computer's whole list."""
    held = _sessions.get(machine_id, {})
    if kind == "sessions":
        rows = {str(row["id"]): row for row in items if row.get("id") and not row.get("machine_id")}
        # A full list sets the order, even when the same rows came in before.
        # Only changes to their contents or ownership need notifications.
        changed: dict[str, dict | None] = {sid: row for sid, row in rows.items() if held.get(sid) != row}
        changed.update((sid, None) for sid in held if sid not in rows)
        _take(machine_id, changed, snapshot=rows)
    elif (before := _projects.get(machine_id)) != items:
        with _telling(held):
            if machine_id in _earlier_ids:
                return  # Its connection is about to end.
            _projects[machine_id] = items
        if _without_conversations(before) != _without_conversations(items):
            _projects_changed()


def _without_conversations(projects: list[dict] | None) -> list[dict]:
    """The projects without what their conversations change: the rows and the counts tell that."""
    return [{name: value for name, value in project.items()
             if name not in ("session_ids", "session_count", "unarchived_session_count", "updated_at")}
            for project in projects or ()]


def _take(machine_id: str, rows: dict[str, dict | None], *, again: bool = False,
          snapshot: dict[str, dict] | None = None) -> None:
    """Apply changed rows and their ownership, retaining a full snapshot's order when supplied."""
    with _telling(rows, again=again):
        if machine_id in _earlier_ids:
            return  # Its connection is about to end.
        if snapshot is not None:
            _sessions[machine_id] = snapshot
        held = _sessions.setdefault(machine_id, {})
        for sid, row in rows.items():
            if row is not None:
                held[sid] = row
                _note_owner(sid, machine_id)
                _owner.setdefault(sid, machine_id)
            else:
                held.pop(sid, None)
                if _owner.get(sid) == machine_id:
                    _owner.pop(sid)


def _take_frame(machine_id: str, frame: dict) -> bool:
    """Apply one of ``ROW_FRAMES``. False when it does not have all of a row: only that computer's list has the rest."""
    kind, data = frame["type"], frame.get("data") if isinstance(frame.get("data"), dict) else {}
    if kind == "session_updated":
        told = [(data.get("id"), data)]
    elif kind == "session_deleted":
        told = [(frame.get("session_id"), None)]
    elif kind == "app_activity":
        # One that is in no list has no row to change; it brings what its app does with it when it gets one.
        told = [(sid, {"app_activity": data.get("activity")}) for sid in [data.get("session_id")]
                if sid in _sessions.get(machine_id, {})]
    elif kind == "sessions_batch_updated":
        told = [(sid, data.get("patch") or {}) for sid in data.get("ids") or ()]
    else:
        told = [(sid, None) for sid in data.get("session_ids") or ()]
    held, rows, complete = _sessions.get(machine_id, {}), {}, True
    for sid, row in told:
        if not isinstance(sid, str) or not sid:
            continue
        # Each row of a list has the name of its project. Without it, it is a part of one, or a record.
        if row is None or "project" in row:
            if row is not None and row.get("updated_at", 0) is None:
                # One that runs is sent without its time and its last words (``ListSender.tell``).
                row = {**row, **{name: held.get(sid, {}).get(name) for name in ("updated_at", "last")}}
                complete = False
            rows[sid] = row
        elif sid in held:
            rows[sid] = {**held[sid], **row}
        else:
            complete = False
    # That computer sends a row that did not change when it refused a change, which a window here may show already.
    _take(machine_id, rows, again=True)
    return complete


# ---- the connection --------------------------------------------------------------


def _is_local_route(route: str) -> bool:
    """Return True if *route* targets loopback, RFC1918 LAN, Tailscale CGNAT (100.64.0.0/10), link-local, or `.local` mDNS.

    Matches :func:`openprogram.host.machines.peer.is_local_route` without importing ``peer`` on the event loop.
    """
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(route).hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    v4 = getattr(addr, "ipv4_mapped", None) or addr
    is_cgnat = isinstance(v4, ipaddress.IPv4Address) and v4.packed[0] == 100 and 64 <= v4.packed[1] <= 127
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_unspecified or is_cgnat)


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


def _admitted_via(
    route: str, token: str, timeout: float, proxy_url: str | None, tls: dict[str, Any], known: bool = False
) -> tuple[bool, str | None]:
    """Whether the credential may go to ``route`` and the effective proxy URL (None on direct fallback)."""
    import httpx

    from openprogram.host.machines import peer, proof

    def ask(active_proxy: str | None) -> bool:
        through: dict[str, Any] = {
            "trust_env": False,
            "proxy": httpx.Proxy(active_proxy, ssl_context=tls.get("proxy_ssl")) if active_proxy else None,
        }
        if "ssl" in tls:
            through["verify"] = tls["ssl"]
        try:
            return (proof.trusted if known else proof.admits)(route, token, timeout=timeout, **through)
        except httpx.ConnectError as exc:
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                _forget_tls_context()
            raise

    try:
        return ask(proxy_url), proxy_url
    except httpx.HTTPError as exc:
        if proxy_url and peer._is_proxy_connect_error(exc, proxied=True) and peer._allows_direct_fallback():
            return ask(None), None
        raise


def _should_retry_ws_direct(exc: BaseException, proxy_url: str | None) -> bool:
    """True when a proxied WebSocket connect failed at an ambient proxy hop and may fall back direct.

    Covers ``websockets.exceptions.ProxyError``, ``ConnectionRefusedError`` (dead proxy port), and
    ``ImportError`` on ``socks*://`` proxies when ``python-socks`` is absent. Never overrides an
    explicit ``OPENPROGRAM_PROXY_URL`` or configured ``security.outbound_url.policy_proxy``.
    """
    from websockets.exceptions import ProxyError as WSProxyError

    from openprogram.host.machines import peer

    if not proxy_url:
        return False
    is_socks_missing = isinstance(exc, ImportError) and proxy_url.lower().startswith("socks")
    is_refused = any(isinstance(err, ConnectionRefusedError) for err in peer._iter_exceptions(exc))
    if not (isinstance(exc, WSProxyError) or is_refused or is_socks_missing):
        return False
    return peer._allows_direct_fallback()


async def open_socket(route: str, token: str, *, known: bool = False):
    """A WebSocket to another computer's Worker, signed in as this paired computer. ``known``: a recent proof of the
    address is enough, such as the one that the machine's own connection keeps (``proof.heard``)."""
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
    admitted, effective_proxy = await asyncio.to_thread(_admitted_via, route, token, timeout, proxy_url, tls, known)
    if not admitted:
        raise ConnectionError(Both(f"{route} is another computer's now", f"{route} 现在是另一台电脑的地址"))
    effective_tls = tls if effective_proxy else {k: v for k, v in tls.items() if k != "proxy_ssl"}
    headers = {"Authorization": f"Bearer {token}", REMOTE_HOP_HEADER: "1"}
    try:
        return await connect(
            url,
            # The hop header keeps the frames compressed when an SSH tunnel
            # makes the other computer's address a loopback one.
            additional_headers=headers,
            open_timeout=timeout,
            max_size=None,
            proxy=effective_proxy,
            ping_interval=15,
            ping_timeout=20,
            create_connection=connection,
            **effective_tls,
        )
    except ssl.SSLCertVerificationError:
        _forget_tls_context()
        raise
    except Exception as exc:
        if not effective_proxy or not await asyncio.to_thread(_should_retry_ws_direct, exc, effective_proxy):
            raise
        direct_tls = {k: v for k, v in effective_tls.items() if k != "proxy_ssl"}
        try:
            return await connect(
                url,
                additional_headers=headers,
                open_timeout=timeout,
                max_size=None,
                proxy=None,
                ping_interval=15,
                ping_timeout=20,
                create_connection=connection,
                **direct_tls,
            )
        except ssl.SSLCertVerificationError:
            _forget_tls_context()
            raise


async def open_best_socket(
    routes: list[str],
    token: str,
    *,
    preferred: str = "",
    known: bool = False,
    local_prefer_s: float = 0.3,
) -> tuple[str, Any]:
    """Race all routes concurrently (Happy Eyeballs) preferring local/LAN within *local_prefer_s*.

    ``known``: a page's connection beside the machine's own, which goes to *preferred*. That one counts at once, and
    no address is asked again for a proof it gave lately (:func:`open_socket`)."""
    ordered = list(dict.fromkeys([r for r in ([preferred] + list(routes)) if r]))
    if not ordered:
        raise ValueError("no routes available")
    dial = functools.partial(open_socket, known=True) if known else open_socket
    if len(ordered) == 1:
        return ordered[0], await dial(ordered[0], token)

    local_routes = [r for r in ordered if _is_local_route(r)]

    async def _attempt(route: str) -> tuple[str, Any]:
        return route, await dial(route, token)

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

                if _is_local_route(win_route) or known and win_route == preferred:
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
    pending_whole = False
    loop = asyncio.get_running_loop()
    ready = False
    reconcile: asyncio.Task | None = None
    setup: asyncio.Task | None = None
    # What was asked of a computer that proves its key, and the connection as the list of my devices uses it.
    asked: dict[str, str] = {}
    link: Any = None
    # The stamp of the list held here, "" for none, and the digest of the projects: what changed since is all that is asked.
    stamp = digest = ""
    stamped = True

    def say(data: dict, action: str = "my_devices", last: bool = False):
        return asyncio.run_coroutine_threadsafe(socket.send(json.dumps({"action": action, **data})), loop)

    async def ask(whole: bool = False) -> None:
        # Without a cursor and a limit: the paginated sidebar broadcasts are only invalidation notices.
        await socket.send(json.dumps({"action": "list_sessions", "local_only": True, "include_archived": True,
                                      "since": "" if whole else stamp}))
        await socket.send(json.dumps({"action": "list_projects", "local_only": True, "fields": PROJECT_FIELDS, "known": digest}))

    def ask_later(whole: bool = False) -> None:
        nonlocal pending, pending_whole
        # Kept apart from the stamp: the answer to an earlier question may set that one meanwhile.
        pending_whole |= whole
        if pending is None:
            def fire() -> None:
                nonlocal pending, pending_whole
                run_in_background(ask(pending_whole), what="asking a remote machine for its lists")
                pending, pending_whole = None, False
            pending = loop.call_later(REFRESH_DELAY_SECONDS, fire)

    async def reconcile_lists() -> None:
        try:
            for turn in itertools.count(1):
                await asyncio.sleep(RECONCILE_SECONDS)
                await ask(whole=turn % WHOLE_LIST_EVERY == 0)
        except Exception:
            # Let the reader exit and the normal reconnect path take over.
            await _close_quietly(socket)

    def heard() -> None:
        # Pages and requests go to the address of this connection without another proof while it answers.
        from openprogram.host.machines import proof
        proof.heard(route_of(machine_id), _signed_in.get(machine_id, ""))

    async def _iter_frames():
        try:
            from websockets.exceptions import ConnectionClosed as _WSConnectionClosed
        except ImportError:
            _WSConnectionClosed = ()  # type: ignore[misc, assignment]
        if hasattr(socket, "recv"):
            while True:
                heard()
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
                    from openprogram.interfaces.server.remote_machines import forward, passage
                    passage.clear_unreachable(machine_id)
                    _note(machine, True, route_of(machine_id))
                    run_in_background(asyncio.to_thread(_note_host, machine, (frame.get("server") or {}).get("host")),
                                      what="keeping a remote machine's name")
                    run_in_background(forward.on_machine_reconnected(machine_id),
                                      what="recovering remote conversation views")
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
            elif frame.get("machine_id") or (isinstance(frame.get("data"), dict) and frame["data"].get("machine_id")):
                # A paired Worker may itself be showing this event from a peer.
                continue
            elif kind == "sessions_list" and isinstance(frame.get("data"), list):
                if (frame.get("broadcast") or frame.get("append") or frame.get("has_more")
                        or frame.get("include_archived") is False or frame.get("local_only") is False):
                    # Many changed at once, and no frame says which of them run or wait now.
                    ask_later(whole=True)
                    continue
                rows = [row for row in frame["data"] if isinstance(row, dict)]
                if frame.get("changes") is True:
                    _take(machine_id, {**{str(row["id"]): row for row in rows if row.get("id") and not row.get("machine_id")},
                                       **dict.fromkeys(sid for sid in frame.get("removed") or () if isinstance(sid, str))})
                else:
                    _store(machine_id, "sessions", rows)
                stamp = str(frame.get("stamp") or "")
                stamped = bool(stamp)
            elif kind == "projects_list":
                listed = frame.get("data") or {}
                projects = listed.get("projects")
                if isinstance(projects, list):
                    digest = str(listed.get("digest") or "")
                    _store(machine_id, "projects", [p for p in projects if isinstance(p, dict)])
            elif kind == "external_transcript_changed" and isinstance(frame.get("data"), dict):
                from openprogram.interfaces.server import server as _s

                data = frame["data"]
                advertised = data.get("session_ids")
                if not isinstance(advertised, list):
                    advertised = [data.get("session_id")]
                with _lock:
                    owned = set(_sessions.get(machine_id, ()))
                ids = [sid for sid in advertised if isinstance(sid, str) and sid in owned
                       and not ambiguous(sid) and owner_of(sid) == machine_id]
                if ids:
                    ids = await asyncio.to_thread(lambda candidates: [sid for sid in candidates if not _is_local(sid)], ids)
                    if ids:
                        for sid in dict.fromkeys(ids):
                            _s._broadcast(json.dumps({"type": kind, "machine_id": machine_id,
                                                      "data": {"session_id": sid, "session_ids": [sid]}}))
            elif kind in ROW_FRAMES:
                if not _take_frame(machine_id, frame):
                    ask_later()
            elif kind in (CHANGE_FRAMES if stamped else UNSTAMPED_CHANGE_FRAMES):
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
        routes, token = await asyncio.to_thread(credential, machine)
        reason = Both("not paired", "尚未配对")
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
                    reason = Both("the connection closed", "连接已关闭")
                except Exception as exc:
                    reason = f"{route}: {exc.__class__.__name__}"
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (401, 403):
                    revoked = True
                    reason = Both("the other computer revoked this one; pair again", "另一台电脑已撤销这台电脑的访问权限，请重新配对")
                else:
                    reason = Both(f"{exc.__class__.__name__}: {exc}", f"{exc.__class__.__name__}：{chinese_of(exc) or exc}")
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
    "out_of_reach",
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
