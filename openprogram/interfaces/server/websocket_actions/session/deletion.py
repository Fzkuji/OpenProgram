"""One deletion: ``delete_sessions`` deletes conversations, ``after_deletion`` lets go of what else belongs to them.

The store writes that a conversation is deleted, and the change log of the catalog names it. The sender of the list
(``listing.ListSender``) reads that log, tells every client and calls ``after_deletion``: also for what other code of
this Worker or another process deleted.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Iterable, Sequence

from openprogram.host._platform import changes
from openprogram.interfaces.server.server_runtime import private_chats
from openprogram.state.store.session.conversation_work import run_for_conversation
from openprogram.state.store.session.session_store.index import ROWS_TOPIC

_log = logging.getLogger(__name__)
#: The instances of one conversation are removed after those of another, however many are deleted at a time.
_removing_instances = threading.Lock()


async def delete_sessions(session_ids: Iterable[str]) -> dict[str, Exception | None]:
    """Delete conversations, for every surface that deletes: the error of each that is still there, None for the others."""
    from openprogram.interfaces.server import server as _s

    errors: dict[str, Exception | None] = {}
    for session_id in dict.fromkeys(session_ids):
        errors[session_id] = None
        try:
            with _s._deleting_sessions(session_id):
                # Cancelling waits for the owner of each execution, and the store for the conversation's lock.
                started = await run_for_conversation(session_id, _delete, session_id)
        except Exception as error:
            _log.warning("conversation %s was not deleted", session_id, exc_info=True)
            changes.signal(ROWS_TOPIC, session_id)      # a client may have taken its row out already
            errors[session_id] = error
        else:
            await delete_sessions(started)
    return errors


def _existing_session_workdir(session_id: str) -> str:
    """Resolve a session's workdir only if its modern record already exists on disk.

    Deleting an unconverted old-form conversation must never trigger record conversion.
    """
    try:
        import os
        from pathlib import Path
        from openprogram.host import runtime_facts
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.record.database import database_path
        from openprogram.state.store.record.record import RECORD, folder_name

        db = default_db()
        record_file = Path(os.path.join(db.conversations_path, folder_name(session_id))) / RECORD
        if not os.path.exists(database_path(record_file)):
            return ""
        return str(runtime_facts.session_workdir(session_id) or "")
    except Exception:
        return ""


def _delete(session_id: str) -> list[str]:
    """Stop the work of a conversation, then delete it. Returns the private conversations that end with it."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.events import emit_safe

    workdir = _existing_session_workdir(session_id)
    # A turn that went on would write into the deleted record, and its questions would stay open in every window.
    _s._stop_session_work(session_id)
    _s._cleanup_session_resources(session_id)
    if not private_chats.is_private(session_id):
        default_db().delete_session(session_id)
        emit_safe(
            "session.end",
            "system",
            {"session_id": session_id, "reason": "deleted", **({"cwd": str(workdir)} if workdir else {})},
            metadata={"session": session_id},
        )
        return []
    # What a private one leaves beside its record is named only there. Read once its turn has ended: that can add to it.
    started, sessions = private_chats.started_from(session_id), private_chats.engine_sessions(session_id)
    default_db().delete_session(session_id)
    emit_safe(
        "session.end",
        "system",
        {"session_id": session_id, "reason": "deleted", **({"cwd": str(workdir)} if workdir else {})},
        metadata={"session": session_id},
    )
    threading.Thread(target=private_chats.forget_traces, args=(session_id, sessions),
                     name="private-chat-traces", daemon=True).start()
    return started


def after_deletion(session_ids: Sequence[str]) -> None:
    """Let go of everything in this Worker and beside it that belongs to deleted conversations; a second time does
    nothing. It waits for locks, the App and Docker: run it on a thread of its own.

    One without a delete mark keeps everything: its row is gone as long as its folder is not found.
    """
    from openprogram.interfaces.server import server as _s
    from openprogram.operations.pull_request_repair import end_for_sessions
    from openprogram.runtime.agent_registry.session_aliases import detach_session

    session_ids = [session_id for session_id in session_ids if _s._session_deleted(session_id)]
    each = (_s._cleanup_session_resources, detach_session, _close_browser_tabs, _remove_instances)
    for let_go, of in [(_end_shared_links, session_ids), (end_for_sessions, session_ids),
                       *((one, session_id) for one in each for session_id in session_ids)]:
        try:
            let_go(of)
        except Exception:  # noqa: BLE001 - the others still go
            _log.warning("%s left something of deleted conversations: %s", let_go.__name__, of, exc_info=True)


def _end_shared_links(session_ids: Sequence[str]) -> None:
    from openprogram.state.paths import get_state_dir

    if not (get_state_dir() / "shares" / "shares.json").is_file():
        return
    from openprogram.interfaces.server import server as _s, share_listener

    # Its listeners belong to the server's loop.
    asyncio.run_coroutine_threadsafe(share_listener.conversations_deleted(*session_ids), _s._loop)


def _close_browser_tabs(session_id: str) -> None:
    from openprogram.programs.applications.browser.tabs import close_conversation_tabs_soon
    close_conversation_tabs_soon(session_id)
    # The servers of its web previews end with it, like the pages that show them.
    from openprogram.host.web_preview import stop_conversation
    stop_conversation(session_id)


def _remove_instances(session_id: str) -> None:
    """Its own machine instances (a Docker container), found by label: also when this Worker never loaded it."""
    from openprogram.host.machines import remove_instances
    with _removing_instances:
        remove_instances(conversation=session_id)


__all__ = ["after_deletion", "delete_sessions"]
