"""Forward a page's actions on another machine's conversations to that machine.

An action that names a conversation living on a remote OpenProgram machine
(``links.owner_of``), an execution seen there (``links.execution_owner``), or
a project from one (``@<machine>/<id>``), goes to that computer's Worker
unchanged but for the project id, which loses its prefix. Each page that does
so gets its own connection to that Worker, so every reply and every frame of the conversations it opened there reach that
page and no other, as if the page were open on that computer.

What comes back is passed to the page as it is, except frames about the
other Worker itself (its functions, providers, build, its own lists): the
page is this computer's, and the lists it sees are the merged ones from
``links``. A frame that names one of this computer's conversations is
dropped. A conversation first seen in a reply (a new one started there)
belongs to that machine from then on.

The other Worker sends conversations as the page reads them: a page that
reads turns (history protocol 3) says so in its ``list_sessions``, which is
answered here, so each connection repeats it before its first action.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import threading
import time
from typing import Any, Iterable

from openprogram.interfaces.server import client_language
from openprogram.interfaces.server.remote_machines import links

_log = logging.getLogger(__name__)

#: Actions answered here even when they name a remote conversation: the merged lists.
ANSWERED_HERE = frozenset({"list_sessions", "list_projects", "list_machines"})
#: Frames about the other Worker itself, never shown to this computer's page.
WORKER_FRAMES = frozenset({
    "functions_list", "provider_info", "frontend_build", "worker_capabilities", "pong",
    "sessions_list", "projects_list", "projects_changed", "machines", "provider_changed",
    "agent_settings_changed", "always_on_update", "external_transcript_changed",
    # The machine link applies ownership filters to these catalogue changes.
    "session_counts", "session_updated", "session_deleted", "sessions_batch_updated", "sessions_batch_deleted",
})


def _frame_session(frame: dict) -> str:
    data = frame.get("data")
    if frame.get("type") in ("session_loaded", "session_history_page") and isinstance(data, dict):
        if isinstance(data.get("id"), str) and data["id"]:
            return data["id"]
    for source in (data if isinstance(data, dict) else {}, frame):
        value = source.get("session_id")
        if isinstance(value, str) and value:
            return value
    return ""


def target(cmd: dict) -> tuple[str, dict] | None:
    """``(machine id, command to send there)`` when ``cmd`` acts on another machine, else None."""
    action = cmd.get("action")
    if not isinstance(action, str) or action in ANSWERED_HERE:
        return None
    machine_id = links.owner_of(cmd.get("session_id"))
    sent = dict(cmd)
    project = links.split_project_key(cmd.get("project_id"))
    if project is not None:
        if machine_id not in (None, project[0]):
            return None
        if machine_id is None and action == "move_session_to_project":
            # A conversation kept here cannot move there; claiming it for that
            # machine would send its next turns to an OpenProgram without it.
            return None
        machine_id = machine_id or project[0]
        sent["project_id"] = project[1]
    ids = cmd.get("session_ids")
    if machine_id is None and isinstance(ids, list) and ids:
        owners = {links.owner_of(sid) for sid in ids}
        if len(owners) == 1 and None not in owners:
            machine_id = owners.pop()
    if machine_id is None and not ids and not cmd.get("session_id") and action.startswith("execution."):
        # An answer, a stop or a pause may name only its execution.
        machine_id = links.execution_owner(cmd.get("execution_id"))
    if machine_id is None:
        return None
    if isinstance(cmd.get("session_id"), str) and cmd["session_id"]:
        links.claim(cmd["session_id"], machine_id)
    return machine_id, sent


def stays_here(page: Any) -> bool:
    """Whether what ``page`` sends is never forwarded.

    Such a page signed in with less than the owner's access (an API key, one
    conversation), or it is itself a connection from another computer, whose
    actions are for this one: a passage goes one step (``passage``).
    """
    from openprogram.interfaces.server.rbac import limited_access
    from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER

    scope = getattr(page, "scope", None)
    if not isinstance(scope, dict):
        return False
    hop = REMOTE_HOP_HEADER.encode("latin-1")
    return limited_access(scope) or any(name.lower() == hop for name, _ in scope.get("headers") or ())


def _on_another_computer(session_id: str) -> bool:
    known = links.owner_of(session_id) or links.ambiguous(session_id)
    return bool(known) and not _is_local(session_id)


async def refusal(page: Any, cmd: dict) -> str | None:
    """Why ``cmd`` of a connection whose commands stay here may not run, or None.

    They are answered here (``stays_here``). A read
    answers as for a conversation this computer does not have. A write would
    start a conversation here under the other one's id, which would then hide
    that one from the owner: it is refused as another workspace's is.
    """
    from openprogram.interfaces.server.rbac import WS_READ_ACTIONS, named_session_ids

    if not stays_here(page) or str(cmd.get("action") or "") in WS_READ_ACTIONS:
        return None
    ids = named_session_ids(cmd)
    if ids and await asyncio.to_thread(lambda: any(_on_another_computer(sid) for sid in ids)):
        return "forbidden: cross-tenant session"
    if links.split_project_key(cmd.get("project_id")) is not None:
        return "forbidden: cross-tenant project"
    return None


def _claim_execution_refs(frame: dict, machine_id: str) -> None:
    data = frame.get("data")
    sources = [frame]
    if isinstance(data, dict):
        sources.append(data)
        nested = data.get("execution")
        if isinstance(nested, dict):
            sources.append(nested)
    for src in sources:
        eid = src.get("execution_id")
        if isinstance(eid, str) and eid:
            links.claim_execution(eid, machine_id)
        cid = src.get("command_id")
        if isinstance(cid, str) and cid:
            links.claim_command(cid, machine_id)


#: Active ``Upstream`` instances by canonical machine id so machine reconnects can recover views.
_active_by_machine: dict[str, set["Upstream"]] = {}


def _view_session_id(view: str) -> str:
    return view.split("\x00", 1)[0]


def _register_upstream(upstream: "Upstream") -> None:
    mid = links.current_id(upstream.machine_id)
    _active_by_machine.setdefault(mid, set()).add(upstream)


def _unregister_upstream(upstream: "Upstream") -> None:
    for mid in list(_active_by_machine):
        group = _active_by_machine.get(mid)
        if group is not None and upstream in group:
            group.discard(upstream)
            if not group:
                _active_by_machine.pop(mid, None)


def _swallow_task_error(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


#: What became of a command written to another computer. ``LOST``: its
#: connection ended during the write, so the command may have arrived.
SENT, NOT_SENT, LOST = "sent", "not_sent", "lost"


class Upstream:
    """One page's connection to one remote machine's Worker."""

    def __init__(self, page: Any, machine_id: str) -> None:
        self.page = page
        self.machine_id = machine_id
        self.socket = None
        self.reader: asyncio.Task | None = None
        self.opening = asyncio.Lock()
        self.desired_sessions: set[str] = set()
        self.held_views: set[str] = set()
        self.opened_at: float = 0.0
        self._last_shown: tuple[str, ...] | None = None
        self._closed_by_page: bool = False
        self._shown_task: asyncio.Task | None = None
        _register_upstream(self)

    def _scoped_shown(self, extra_session_id: str | None = None) -> tuple[str, ...] | None:
        text_sessions = getattr(self.page, "text_sessions", None)
        if text_sessions is None:
            return None
        current = links.current_id(self.machine_id)
        return tuple(sorted(
            sid for sid in text_sessions
            if isinstance(sid, str) and sid and (
                links.owner_of(sid) == current or (extra_session_id and sid == extra_session_id)
            )
        ))

    def _notify_gap(self, session_ids: Iterable[str], *, reset: bool = True) -> None:
        if self._closed_by_page or getattr(self.page, "_closing", False):
            return
        enqueue = getattr(self.page, "enqueue_text_threadsafe", None)
        for sid in sorted({s for s in session_ids if isinstance(s, str) and s}):
            data: dict[str, Any] = {"session_id": sid}
            if reset:
                data["reset"] = True
            payload = json.dumps({"type": "transcript_gap", "data": data})
            if callable(enqueue):
                enqueue(payload)
                continue
            try:
                task = asyncio.create_task(self.page.send_text(payload))
                task.add_done_callback(_swallow_task_error)
            except RuntimeError:
                _log.debug("cannot schedule transcript_gap for %s without running loop", sid)

    def _track_relayed_view(self, frame: dict, session_id: str) -> None:
        kind = frame.get("type")
        data = frame.get("data")
        if kind in ("session_loaded", "session_history_page") and session_id:
            self.held_views.add(session_id)
            self.desired_sessions.add(session_id)
        elif kind == "chat_ack" and session_id:
            self.desired_sessions.add(session_id)
            if isinstance(data, dict) and data.get("first_read") is not None:
                self.held_views.add(session_id)
        elif kind == "sub_agent_transcript" and session_id:
            self.desired_sessions.add(session_id)
            if isinstance(data, dict) and isinstance(data.get("view"), str) and data["view"]:
                self.held_views.add(data["view"])
        elif kind == "view_closed" and isinstance(data, dict) and isinstance(data.get("view"), str):
            self.held_views.discard(data["view"])

    async def send(self, text: str) -> str:
        async with self.opening:
            if self.socket is None and not await self._open():
                return NOT_SENT
            socket = self.socket
        try:
            await socket.send(text)
            return SENT
        except Exception:
            # Another command may have opened the next connection since.
            if self.socket is socket:
                await self.close(notify_page=True, held_only=True)
            return LOST

    async def _open(self) -> bool:
        from openprogram.host.machines import get_machine
        from openprogram.host.machines.peer import credential, is_paired

        machine = get_machine(self.machine_id)
        if machine is None or not machine.enabled or not is_paired(machine):
            return False
        routes, token = credential(machine)
        try:
            _, socket = await links.open_best_socket(routes, token, preferred=links.route_of(self.machine_id), known=True)
        except Exception:
            return False
        protocol = getattr(self.page, "_history_protocol", 0)
        scoped = self._scoped_shown()
        if protocol or scoped is not None:
            # The shortest action that carries them; its reply, a list, is dropped by ``_relay``.
            init_cmd: dict[str, Any] = {"action": "list_sessions", "local_only": True, "limit": 1}
            if protocol:
                init_cmd["history_version"] = protocol
            if scoped is not None:
                init_cmd["shown"] = list(scoped)
            try:
                await socket.send(json.dumps(init_cmd))
            except Exception:
                await links._close_quietly(socket)
                return False
        self._last_shown = scoped
        self.opened_at = time.monotonic()
        self.socket = socket
        self.reader = asyncio.create_task(self._read(), name=f"remote-forward-{self.machine_id}")
        return True

    async def _read(self) -> None:
        socket = self.socket
        try:
            async for text in socket:
                await self._relay(text)
        except Exception:
            _log.debug("forwarded connection to %s ended", self.machine_id, exc_info=True)
        finally:
            if self.socket is socket:
                self.socket = None
                self._last_shown = None
                lost = set(self.desired_sessions) | {_view_session_id(v) for v in self.held_views}
                self.held_views.clear()
                if not self._closed_by_page and lost:
                    _log.warning(
                        "forwarded connection to %s ended; notifying %d session(s) to recover",
                        self.machine_id, len(lost),
                    )
                    self._notify_gap(lost)

    async def _relay(self, text: Any) -> None:
        if not isinstance(text, str):
            return
        try:
            frame = json.loads(text)
        except ValueError:
            return
        if not isinstance(frame, dict):
            return
        data = frame.get("data")
        if (frame.get("type") in WORKER_FRAMES or frame.get("machine_id")
                or (isinstance(data, dict) and data.get("machine_id"))):
            return
        session_id = _frame_session(frame)
        if session_id:
            if links.ambiguous(session_id) or await _is_local_async(session_id):
                return
            owner = links.owner_of(session_id)
            if owner is None:
                links.claim(session_id, self.machine_id)
            elif owner != links.current_id(self.machine_id):
                return
        _claim_execution_refs(frame, self.machine_id)
        self._track_relayed_view(frame, session_id)
        try:
            await self.page.send_text(text)
        except Exception:
            await self.close()

    async def close(self, *, notify_page: bool = False, held_only: bool = False, dispose: bool = False) -> None:
        if dispose:
            self._closed_by_page = True
            _unregister_upstream(self)
        shown_task, self._shown_task = self._shown_task, None
        if shown_task is not None and shown_task is not asyncio.current_task():
            shown_task.cancel()
        socket, self.socket = self.socket, None
        reader, self.reader = self.reader, None
        self._last_shown = None
        if socket is not None:
            try:
                await socket.close()
            except Exception:
                # Closing a link the other side already dropped.
                _log.debug("remote machine socket did not close cleanly", exc_info=True)
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
        if dispose:
            self.desired_sessions.clear()
            self.held_views.clear()
        elif notify_page and not self._closed_by_page:
            if held_only:
                lost = {_view_session_id(v) for v in self.held_views}
            else:
                lost = set(self.desired_sessions) | {_view_session_id(v) for v in self.held_views}
            self.held_views.clear()
            if lost:
                self._notify_gap(lost)


_LOCAL_CACHE_TTL_S = 5.0
_LOCAL_CACHE_MAX = 4096
_LOCAL_CACHE_LOCK = threading.Lock()
_LOCAL_CACHE: OrderedDict[str, tuple[bool, float]] = OrderedDict()


def invalidate_local_cache(session_id: str | None = None) -> None:
    """Clear one session (or all entries) from the locality cache."""
    with _LOCAL_CACHE_LOCK:
        if session_id is None:
            _LOCAL_CACHE.clear()
        else:
            _LOCAL_CACHE.pop(session_id, None)


def _has_local_conversation(meta: Any) -> bool:
    """True when ``meta`` represents a real local conversation, not an uncreated empty stub.

    Empty stub records (e.g. a leftover ``unread: false`` or empty branch config with zero
    timestamps, no ``head_id``, no title, no ``agent_id``, and no ``source``) must never
    shadow a real conversation living on a paired remote machine.
    """
    if meta is None:
        return False
    if not isinstance(meta, dict):
        return True
    # Minimal mock dicts in unit tests (e.g. ``{"id": sid}``) do not populate store timestamps.
    if "created_at" not in meta and "updated_at" not in meta and "head_id" not in meta:
        return True
    extra = meta.get("extra_meta")
    return bool(
        meta.get("created_at")
        or meta.get("updated_at")
        or meta.get("head_id")
        or (meta.get("title") or "").strip()
        or meta.get("agent_id")
        or meta.get("source")
        or meta.get("imported_from")
        or (isinstance(extra, dict) and extra.get("imported_from"))
    )


def _is_local(session_id: str) -> bool:
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        meta = db.get_session_meta(session_id)
        if _has_local_conversation(meta):
            return True
        if meta is None:
            return False
        has_nodes = getattr(db, "has_nodes", None)
        return bool(callable(has_nodes) and has_nodes(session_id))
    except Exception:
        return False


_ORIG_IS_LOCAL = _is_local


async def _is_local_async(session_id: str) -> bool:
    if _is_local is not _ORIG_IS_LOCAL:
        return await asyncio.to_thread(_is_local, session_id)
    now = time.monotonic()
    with _LOCAL_CACHE_LOCK:
        cached = _LOCAL_CACHE.get(session_id)
        if cached is not None:
            val, expires_at = cached
            if now < expires_at:
                _LOCAL_CACHE.move_to_end(session_id)
                return val
            _LOCAL_CACHE.pop(session_id, None)
    val = await asyncio.to_thread(_is_local, session_id)
    with _LOCAL_CACHE_LOCK:
        _LOCAL_CACHE[session_id] = (val, time.monotonic() + _LOCAL_CACHE_TTL_S)
        _LOCAL_CACHE.move_to_end(session_id)
        while len(_LOCAL_CACHE) > _LOCAL_CACHE_MAX:
            _LOCAL_CACHE.popitem(last=False)
    return val


def _is_local_execution(execution_id: Any) -> bool:
    try:
        from openprogram.runtime.execution import default_store
        return default_store().get_execution(str(execution_id)) is not None
    except Exception:
        return False


def _upstreams(page: Any) -> dict[str, Upstream]:
    found = getattr(page, "_remote_upstreams", None)
    if found is None:
        found = {}
        try:
            page._remote_upstreams = found
        except AttributeError:
            pass
    return found


async def forward(page: Any, cmd: dict) -> bool:
    """Send ``cmd`` to the machine it acts on; True when it went there (or nowhere: that machine is out of reach).

    The other computer takes every command as its owner's, and its conversations
    and projects belong to no workspace known here, so only a page with the
    owner's access has its commands sent there.
    """
    if stays_here(page):
        return False
    session_id = cmd.get("session_id")
    ids = [session_id] if isinstance(session_id, str) and session_id else []
    if isinstance(cmd.get("session_ids"), list):
        ids.extend(sid for sid in cmd["session_ids"] if isinstance(sid, str) and sid)
    ambiguous_ids = [sid for sid in ids if links.ambiguous(sid)]
    if (cmd.get("action") not in ANSWERED_HERE and ambiguous_ids
            and not await asyncio.to_thread(lambda: all(_is_local(sid) for sid in ambiguous_ids))):
        from openprogram.interfaces.server import server as _s

        await _s._send_operation_error(page, cmd, code="machine_unreachable", scope="system")
        return True

    found = target(cmd)
    if found is None:
        return False
    machine_id, sent = found
    if not ids and links.split_project_key(cmd.get("project_id")) is None:
        # Only the execution is named. One of this computer is answered here,
        # whatever another computer's frame said.
        if await asyncio.to_thread(_is_local_execution, cmd.get("execution_id")):
            return False
    if links.split_project_key(cmd.get("project_id")) is None:
        # Legacy callers pass bare IDs. Match the list's local-first policy.
        if ids and await asyncio.to_thread(lambda: any(_is_local(sid) for sid in ids)):
            return False

    upstreams = _upstreams(page)
    upstream = upstreams.get(machine_id)
    if upstream is None:
        upstream = upstreams[machine_id] = Upstream(page, machine_id)
    action = str(cmd.get("action") or "")
    if action in ("load_session", "load_sub_agent_transcript", "chat") and isinstance(session_id, str) and session_id:
        upstream.desired_sessions.add(session_id)
    elif action == "close_view":
        view = cmd.get("view") or session_id
        if isinstance(view, str) and view:
            upstream.held_views.discard(view)
        if isinstance(session_id, str) and view == session_id:
            upstream.desired_sessions.discard(session_id)
    if action in ("load_session", "chat") and getattr(page, "_history_protocol", 0) == 3 and "history_version" not in sent:
        sent["history_version"] = 3
    language = client_language.of_socket(page)
    if language and not action.startswith("execution."):
        # An execution command of an earlier version takes no field it does not know.
        sent["language"] = language
    sent_shown: tuple[str, ...] | None = None
    if not action.startswith("execution."):
        scoped = upstream._scoped_shown(extra_session_id=session_id if isinstance(session_id, str) else None)
        if scoped is not None and (upstream.socket is None or scoped != upstream._last_shown):
            sent["shown"] = list(scoped)
            sent_shown = scoped
    outcome = await upstream.send(json.dumps(sent))
    if outcome == SENT:
        if sent_shown is not None:
            upstream._last_shown = sent_shown
        return True
    from openprogram.interfaces.server import server as _s
    await _s._send_operation_error(
        page, cmd, code="machine_connection_lost" if outcome == LOST else "machine_unreachable", scope="system")
    return True


def sync_shown(page: Any, shown: Iterable[str]) -> None:
    """Propagate a page's updated ``shown`` subscription to each open remote ``Upstream``."""
    del shown  # ``_scoped_shown`` reads ``page.text_sessions`` directly.
    upstreams = getattr(page, "_remote_upstreams", None)
    if not upstreams:
        return
    for upstream in list(upstreams.values()):
        if upstream._closed_by_page or upstream.socket is None:
            continue
        scoped = upstream._scoped_shown()
        if scoped is None or scoped == upstream._last_shown:
            continue
        upstream._last_shown = scoped
        payload = json.dumps({"action": "list_sessions", "local_only": True, "limit": 1, "shown": list(scoped)})
        prev = upstream._shown_task
        if prev is not None and not prev.done():
            prev.cancel()

        async def _send_shown(u: Upstream = upstream, text: str = payload) -> None:
            try:
                sock = u.socket
                if sock is not None and not u._closed_by_page:
                    await sock.send(text)
            except Exception:
                _log.debug("failed to sync shown list to %s", u.machine_id, exc_info=True)

        try:
            task = asyncio.create_task(_send_shown(), name=f"remote-shown-{upstream.machine_id}")
            task.add_done_callback(_swallow_task_error)
            upstream._shown_task = task
        except RuntimeError:
            _log.debug("cannot schedule remote shown sync for %s without running loop", upstream.machine_id)


async def on_machine_reconnected(machine_id: str) -> None:
    """Recover remote views on pages that were connected before ``machine_id`` reconnected."""
    mid = links.current_id(machine_id)
    upstreams = list(_active_by_machine.get(mid, ()))
    if not upstreams:
        return
    now = time.monotonic()
    for upstream in upstreams:
        if upstream._closed_by_page:
            continue
        if upstream.socket is not None and upstream.opened_at < now:
            await upstream.close(notify_page=True)
        elif upstream.socket is None and upstream.desired_sessions:
            upstream._notify_gap(upstream.desired_sessions)


async def release(page: Any) -> None:
    """The page went away: close its connections to other machines."""
    upstreams = getattr(page, "_remote_upstreams", None) or {}
    for upstream in list(upstreams.values()):
        await upstream.close(dispose=True)
    upstreams.clear()


__all__ = [
    "ANSWERED_HERE", "WORKER_FRAMES", "Upstream", "forward", "on_machine_reconnected",
    "refusal", "release", "stays_here", "sync_shown", "target",
]
