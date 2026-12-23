"""Private conversations: made with the first message, deleted when they are closed.

The session field ``private`` marks one. No list, search, title, memory, export
or backup has it (each place asks for the field), and the ordinary deletion of a
conversation removes it with its files. This module adds what only a private
conversation needs:

* what lies outside the conversation's own folder and names it goes too: the
  records of its commands, its resources, a continuation that waits for a usage
  limit, the sessions Claude Code, Codex and Antigravity CLI kept for its turns;
* a conversation started from it by an agent (``private_of``) ends with it;
* one that no window closed ends when the Worker starts again, or after
  ``IDLE_SECONDS`` without a turn.

docs/reference/design/runtime/session/private-chat.html
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

TITLE = "Private chat"
#: One whose window was closed without a word (no connection) ends after this long without a turn.
IDLE_SECONDS = 24 * 3600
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

    try:
        return bool((default_db().get_session(session_id) or {}).get("private"))
    except Exception:  # noqa: BLE001 - a conversation that cannot be read is deleted as any other
        _log.warning("whether %s is private was not read", session_id, exc_info=True)
        return False


# -- the end of one --------------------------------------------------------------

def engine_sessions(session_id: str) -> list[tuple[str, str]]:
    """The sessions outside agents made for the turns of this conversation, as agent and id."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.record import StoreError, open_record
    from openprogram.state.store.session.external_import.followed import SPACE

    try:
        found = open_record(session_id, root=default_db().conversations_path).items(SPACE)
    except (FileNotFoundError, StoreError):
        return []
    return [(agent, source_id) for name, facts in found.items() if isinstance(facts, dict) and facts.get("engine")
            for agent, _, source_id in (name.partition(":"),) if source_id]


def started_from(session_id: str) -> list[str]:
    """The private conversations an agent started from this one."""
    from openprogram.runtime.context.session_database import default_db

    return [row["id"] for row in default_db().private_sessions() if row.get("private_of") == session_id]


def forget_traces(session_id: str, sessions: list[tuple[str, str]]) -> None:
    """Remove what names the deleted conversation outside its own folder. Blocks; run it off the event loop."""
    from openprogram.runtime.conversation import limit_continuation

    for forget in (_forget_commands, _forget_resources, limit_continuation.forget):
        try:
            forget(session_id)
        except Exception:  # noqa: BLE001 - the others are still removed
            _log.warning("%s left something of a private conversation", forget.__name__, exc_info=True)
    if sessions:
        remove_engine_sessions(sessions)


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


def _read_waiting() -> list[tuple[str, str]]:
    from openprogram.host._platform.filesystem import read_json_or_none

    noted = read_json_or_none(_waiting_path())
    rows = noted.get("sessions") if isinstance(noted, dict) else None
    return [(str(row[0]), str(row[1])) for row in rows or [] if isinstance(row, list) and len(row) == 2]


def _write_waiting(sessions: list[tuple[str, str]]) -> None:
    from openprogram.host._platform.filesystem import write_json_atomic

    write_json_atomic(_waiting_path(), {"sessions": [list(row) for row in dict.fromkeys(sessions)]})


def remove_engine_sessions(sessions: list[tuple[str, str]] = ()) -> None:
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


def _remove_session(agent: str, source_id: str) -> bool:
    """Whether nothing is left to do for this session: it is gone, or its agent has no way to remove it."""
    from openprogram.models.usage.harnesses import manage
    from openprogram.models.usage.harnesses import store as usage_store
    from openprogram.state.store.session.external_import.app_removals import TRASHED_AGENTS

    harness = next((name for name, known in TRASHED_AGENTS.items() if known == agent), None)
    if harness is None:
        return True
    try:
        result = manage.delete(harness, [source_id])
        for entry in result["moved"]:
            manage.purge(entry["key"])
        if any(row["reason"] in (manage.RUNNING, manage.OPEN, "failed") for row in result["refused"]):
            return False
        # The index of sessions keeps the first message; the counted tokens stay.
        with usage_store().connection() as conn:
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
    return [row["id"] for row in rows if (row.get("updated_at") or 0) < before and row.get("status") != "running"]


async def run(stop_event: asyncio.Event) -> None:
    """End the private conversations an earlier Worker left, then those that stay idle."""
    from openprogram.interfaces.server.websocket_actions.session.lifecycle import delete_session_now

    first = True
    while not stop_event.is_set():
        for session_id in await asyncio.to_thread(_left_over, first):
            try:
                await delete_session_now(session_id)
            except Exception:  # noqa: BLE001 - looked at again in the next round
                _log.warning("a private conversation was not deleted", exc_info=True)
        if first:
            await asyncio.to_thread(remove_engine_sessions)
        first = False
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_LOOK_EVERY_SECONDS)
        except asyncio.TimeoutError:
            pass


__all__ = ["TITLE", "engine_sessions", "forget_traces", "remove_engine_sessions", "run", "session_fields", "started_from"]
