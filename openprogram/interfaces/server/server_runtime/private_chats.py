"""Private conversations: made with the first message, deleted when they are closed.

The session field ``private`` marks one. No list, search, title, memory, export
or backup has it (each place asks for the field), and the ordinary deletion of a
conversation removes it with its files. This module adds what only a private
conversation needs:

* what lies outside the conversation's own folder and names it goes too: the
  records of its commands, its resources, a continuation that waits for a usage
  limit, the snapshots of the project around its commands, the sessions the outside agents kept for its turns, where they can be removed;
* a conversation started from it by an agent (``private_of``) ends with it;
* each window says which private chats it has open (:func:`set_open`), so closing one
  window's tab leaves a chat that another window shows;
* one that no window closed goes on after the Worker started again, once a window says
  that it has it open; it ends when none has said so ``CLAIM_SECONDS`` after the start,
  or after ``IDLE_SECONDS`` without a turn in no window.

docs/reference/design/runtime/session/private-chat.html
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

TITLE = "Private chat"
#: One whose window was closed without a word (no connection) ends after this long without a turn.
IDLE_SECONDS = 24 * 3600
#: How long the windows have, after the Worker started, to say which private chats they still show.
CLAIM_SECONDS = 300.0
_LOOK_EVERY_SECONDS = 1800.0
#: An outside agent's session cannot be removed while it was written less than a minute ago,
#: or while the agent has it open: it is tried again after this long, so often.
_RETRY_SECONDS = 70.0
_ATTEMPTS = 20
_WAITING_FILE = "private-chats.json"
_started_at = time.time()
_waiting_lock = threading.Lock()
_remover: threading.Thread | None = None


def session_fields(asked: Any) -> dict[str, Any]:
    """The fields ``create_session`` takes for a private conversation; none unless ``asked`` is True.

    The title is set as one the person typed, so no other is made from the messages.
    """
    return {"title": TITLE, "private": True, "_user_titled": True} if asked is True else {}


def is_private(session_id: str) -> bool:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.record import old_form

    try:
        if old_form.is_old(default_db().conversations_path, session_id):
            return False        # no version that wrote the old form had private ones, and to read it would convert it
        try:
            return bool((default_db().get_session(session_id) or {}).get("private"))
        except (sqlite3.Error, OSError):
            # A full disk has no room for the journal of a read; a conversation at rest is read without one.
            from openprogram.state.store.record import open_record
            from openprogram.state.store.record.reading import item

            record = open_record(session_id, root=default_db().conversations_path)
            return bool(record.visit(lambda db: item(db, "field", "private")))
    except Exception:  # noqa: BLE001 - a conversation that cannot be read is deleted as any other
        _log.warning("whether %s is private was not read", session_id, exc_info=True)
        return False


# -- which windows show one --------------------------------------------------------

_open_lock = threading.Lock()
#: The private chats each connection has in a tab.
_open: dict[int, frozenset[str]] = {}


def set_open(connection: Any, session_ids: Any) -> None:
    """What this connection's window has open now, in place of what it said before."""
    ids = frozenset(sid for sid in session_ids if isinstance(sid, str)) if isinstance(session_ids, list) else frozenset()
    with _open_lock:
        if ids:
            _open[id(connection)] = ids
        else:
            _open.pop(id(connection), None)


def release(connection: Any) -> None:
    """The connection ended."""
    set_open(connection, None)


def is_open(session_id: str, *, beside: Any = None) -> bool:
    """Whether a window has it open, other than the one of ``beside``."""
    with _open_lock:
        return any(session_id in ids for key, ids in _open.items() if beside is None or key != id(beside))


# -- the end of one --------------------------------------------------------------

#: A session an outside agent kept: its agent (as the sync names it, or the harness's provider),
#: its id, the folder it ran in and the machine it is on ("" for this computer).
EngineSession = tuple[str, str, str, str]
#: In place of the agent: the files copied to an SSH host for the conversation; the id is their folder.
_COPIED_FILES = "copied-files"


def engine_sessions(session_id: str) -> list[EngineSession]:
    """The sessions outside agents made for the turns of this conversation."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.harnesses.handoff import threads_of
    from openprogram.state.store.record import StoreError, open_record
    from openprogram.state.store.session.external_import.followed import SPACE
    from openprogram.state.store.session.external_import.model import PROVIDER_TO_AGENT

    db = default_db()
    try:
        found = open_record(session_id, root=db.conversations_path).items(SPACE)
    except (FileNotFoundError, StoreError):
        found = {}
    rows = {(PROVIDER_TO_AGENT.get(thread["provider"], thread["provider"]), thread["id"]):
            (thread["cwd"], thread["machine"]) for thread in threads_of(db.get_session(session_id))}
    for name, facts in found.items():
        agent, _, source_id = name.partition(":")
        if source_id and isinstance(facts, dict) and facts.get("engine"):
            # An ACP agent is named by its provider here and by its harness id among the sources.
            known = agent if agent in PROVIDER_TO_AGENT.values() else f"{agent}-harness"
            rows.setdefault((known, source_id), ("", ""))
    for machine in {where[1] for where in rows.values()} | {_project_machine(session_id)}:
        if machine:
            from openprogram.runtime.harnesses.machine import private_files
            rows[_COPIED_FILES + machine, private_files(session_id)] = ("", machine)
    return [(_COPIED_FILES if key[0].startswith(_COPIED_FILES) else key[0], key[1], *where) for key, where in rows.items()]


def _project_machine(session_id: str) -> str:
    """The SSH host or distribution the conversation's agents run on, "" for this computer."""
    from openprogram.runtime.harnesses.machine import MachineAgentError, id_of, of_session

    try:
        return id_of(of_session(session_id))
    except MachineAgentError:
        return ""  # removed, or runs no agents: nothing was copied that can be reached


def started_from(session_id: str) -> list[str]:
    """The private conversations an agent started from this one."""
    from openprogram.runtime.context.session_database import default_db

    return [row["id"] for row in default_db().private_sessions() if row.get("private_of") == session_id]


def forget_traces(session_id: str, sessions: list[EngineSession]) -> None:
    """Remove what names the deleted conversation outside its own folder. Blocks; run it off the event loop."""
    from openprogram.runtime.conversation import limit_continuation
    from openprogram.state.store.snapshot import project_snapshots

    if sessions:
        remove_engine_sessions(sessions)    # on a thread of its own
    # The snapshots come last: the commands have ended by then, and it can take a minute.
    for forget in (_forget_commands, _forget_resources, limit_continuation.forget, project_snapshots.forget):
        try:
            forget(session_id)
        except Exception:  # noqa: BLE001 - the others are still removed
            _log.warning("%s left something of a private conversation", forget.__name__, exc_info=True)


def _forget_commands(session_id: str) -> None:
    from openprogram.host.processes import control
    from openprogram.host.processes.record_changes import find_supervisor
    from openprogram.host.processes.store import ACTIVE, ProcessStore

    store = ProcessStore()
    for record in store.list(session_id):
        try:
            if record["status"] in ACTIVE:
                if find_supervisor(store, record):
                    control(store, record["id"], "stop")
                else:
                    # Nothing can stop it any more: an MCP call of the Worker before, or a supervisor that was killed.
                    store.update(record["id"], status="stopped", ended_at=time.time())
            store.remove(record["id"])
        except Exception:  # noqa: BLE001 - the other records are still removed
            _log.warning("command record %s of a private conversation was not removed", record["id"], exc_info=True)


def _forget_resources(session_id: str) -> None:
    from openprogram.host.resources.pinned import PinnedResourceStore
    from openprogram.programs.applications.browser.pages import BrowserResourceStore

    pinned = PinnedResourceStore()
    for row in pinned.list(session_id):
        pinned.remove(session_id, row["id"])
    BrowserResourceStore().forget_conversation(session_id)


# -- the sessions of outside agents ------------------------------------------------

def _waiting_path() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / _WAITING_FILE


def _read_waiting() -> list[EngineSession]:
    from openprogram.host._platform.filesystem import read_json_or_none

    noted = read_json_or_none(_waiting_path())
    rows = noted.get("sessions") if isinstance(noted, dict) else None
    return [tuple([*map(str, row), "", ""][:4]) for row in rows or [] if isinstance(row, list) and 2 <= len(row) <= 4]


def _write_waiting(sessions: list[EngineSession]) -> None:
    from openprogram.host._platform.filesystem import write_json_atomic

    write_json_atomic(_waiting_path(), {"sessions": [list(row) for row in dict.fromkeys(sessions)]})


def remove_engine_sessions(sessions: list[EngineSession] = ()) -> None:
    """Delete these outside agents' sessions for good, and those an earlier try left.

    Which are still to go is kept in a file, so that a Worker that ends meanwhile
    goes on with them when it starts again.
    """
    global _remover
    with _waiting_lock:
        waiting = _read_waiting()
        if sessions:
            waiting = [*waiting, *sessions]
            _write_waiting(waiting)
        if not waiting or (_remover is not None and _remover.is_alive()):
            return
        _remover = threading.Thread(target=_remove_waiting, name="private-chat-sessions", daemon=True)
        _remover.start()


def _remove_waiting() -> None:
    global _remover
    for attempt in range(_ATTEMPTS):
        if attempt:
            time.sleep(_RETRY_SECONDS)
        with _waiting_lock:
            waiting = _read_waiting()
        done = [row for row in waiting if _remove_session(*row)]
        with _waiting_lock:
            left = [row for row in _read_waiting() if row not in done]
            if done:
                _write_waiting(left)
            if not left:
                _remover = None     # one that comes now starts another thread
                return


def _remove_session(agent: str, source_id: str, cwd: str = "", machine: str = "") -> bool:
    """Whether nothing is left to do for this session: it is gone, or its agent has no way to remove it."""
    from openprogram.models.usage.harnesses import manage
    from openprogram.models.usage.harnesses import store as usage_store
    from openprogram.state.store.session.external_import.app_removals import TRASHED_AGENTS

    if agent == _COPIED_FILES:
        from openprogram.host.machines import get_machine
        from openprogram.runtime.harnesses.machine import remove_private_files
        there = get_machine(machine)
        try:
            if there is not None and there.method == "ssh":
                remove_private_files(there, source_id)
            return True
        except (OSError, ValueError):  # ConnectionError is one
            _log.info("files copied to %s for a private conversation were not removed", machine, exc_info=True)
            return False
    harness = next((name for name, known in TRASHED_AGENTS.items() if known == agent), None)
    if harness is None or machine:
        from openprogram.runtime.harnesses.session_removal import remove
        from openprogram.state.store.session.external_import.model import PROVIDER_TO_AGENT
        provider = next((name for name, known in PROVIDER_TO_AGENT.items() if known == agent), agent)
        return remove(provider, source_id, cwd or None, machine)
    try:
        result = manage.delete(harness, [source_id])
        for entry in result["moved"]:
            manage.purge(entry["key"])
        if any(row["reason"] in (manage.RUNNING, manage.OPEN, "failed") for row in result["refused"]):
            return False
        # The index of sessions keeps the first message; the counted tokens stay.
        with usage_store().connection() as conn:
            conn.execute("PRAGMA secure_delete=ON")  # the bytes too, not only the row
            with conn:
                conn.execute("DELETE FROM sessions WHERE agent = ? AND id = ?", (harness, source_id))
        return True
    except Exception:  # noqa: BLE001 - tried again
        _log.warning("a session %s kept for a private conversation was not removed", harness, exc_info=True)
        return False


# -- those nobody closed -------------------------------------------------------------

def _left_over(first: bool) -> list[str]:
    from openprogram.runtime.context.session_database import default_db

    rows = default_db().private_sessions()
    if first:
        # By when it was made: a turn the Worker resumed at its start does not make it one of this Worker's.
        return [row["id"] for row in rows if (row.get("created_at") or 0) < _started_at]
    before = time.time() - IDLE_SECONDS
    return [row["id"] for row in rows if (row.get("updated_at") or 0) < before and row.get("status") != "running"
            and not is_open(row["id"])]


async def _left_unclaimed(stop_event: asyncio.Event) -> list[str]:
    """The private conversations of an earlier Worker that no window has open.

    A restart (an update, a changed setting, a crash) leaves the windows as they
    were; each says what it has open as soon as it is connected again."""
    before = await asyncio.to_thread(_left_over, True)
    if not before:
        return []
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=CLAIM_SECONDS)
        return []
    except asyncio.TimeoutError:
        return [session_id for session_id in before if not is_open(session_id)]


def _deletion():
    from openprogram.interfaces.server.websocket_actions.session import lifecycle
    return lifecycle.delete_session_now


async def run(stop_event: asyncio.Event) -> None:
    """End the private conversations an earlier Worker left and nobody shows, then those that stay idle."""
    delete_session_now = await asyncio.to_thread(_deletion)
    first = True
    while not stop_event.is_set():
        if first:
            await asyncio.to_thread(remove_engine_sessions)
        for session_id in await (_left_unclaimed(stop_event) if first else asyncio.to_thread(_left_over, False)):
            try:
                await delete_session_now(session_id)
            except Exception:  # noqa: BLE001 - looked at again in the next round
                _log.warning("a private conversation was not deleted", exc_info=True)
        first = False
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_LOOK_EVERY_SECONDS)
        except asyncio.TimeoutError:
            pass


__all__ = ["TITLE", "engine_sessions", "forget_traces", "is_open", "release", "remove_engine_sessions", "run",
           "session_fields", "set_open", "started_from"]
