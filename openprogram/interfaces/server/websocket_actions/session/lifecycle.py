"""Session lifecycle actions: delete, rename, flags, mark read, next-prompt prediction."""
from __future__ import annotations

import logging
import asyncio
import importlib
import json
import threading
import uuid
from typing import Any

from openprogram.host._platform import changes
from openprogram.host._platform.disk_space import is_disk_full
from openprogram.interfaces.server.remote_machines import forward as remote_forward, links
from openprogram.interfaces.server.server_runtime import private_chats
from openprogram.interfaces.server.ws_errors import OperationError, safe_operation_metadata
from openprogram.state.store.session.conversation_work import run_for_conversation
from openprogram.state.store.session.read_marks import read_by, valid_time
from openprogram.state.store.session.session_store.index import ROWS_TOPIC

from .deletion import _close_browser_tabs, delete_sessions
from .listing import handle_list_sessions

_log = logging.getLogger(__name__)


# A client whose connection ended before the answer cannot tell whether a
# rename or a flag was written, so it sends the change again under the same
# ``request_id``. Written a second time it would undo what somebody else has
# changed since, so a conversation keeps the ids of the last changes written.
# A deletion needs none: repeated, it finds nothing to delete.
_APPLIED = "_applied_changes"
_APPLIED_KEPT = 32


def _applied_changes(row: dict | None) -> list[str]:
    held = ((row or {}).get("extra_meta") or {}).get(_APPLIED)
    return [change for change in held if isinstance(change, str)] if isinstance(held, list) else []


async def handle_delete_session(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s

    session_id = cmd.get("session_id")
    request_id = safe_operation_metadata(cmd.get("request_id"))
    if "request_id" in cmd and not (request_id or "").strip():
        raise OperationError("invalid_request", scope="session")
    status, reason = "failed", {}
    if cmd.get("unless_open") is True and isinstance(session_id, str) and private_chats.is_open(session_id, beside=ws):
        # Its tab was closed in one window; another window still shows it.
        status = "open"
    elif isinstance(session_id, str) and session_id.strip():
        try:
            await delete_session_now(session_id)
        except Exception as exc:
            _s._log(f"[delete_session] {session_id}: {type(exc).__name__}")
            if is_disk_full(exc):
                reason = {"error_code": "disk_full"}
            if not request_id:
                # Callers without receipts can only reconcile from the list.
                await handle_list_sessions(ws, {})
        else:
            status = "deleted"
    if request_id:
        try:
            await ws.send_text(json.dumps({
                "type": "session_delete_result",
                "data": {"action": "delete_session", "request_id": request_id,
                         "session_id": session_id if isinstance(session_id, str) else None,
                         "status": status, **reason},
            }))
        except Exception:
            _s._log("[delete_session] reply not delivered")


async def handle_private_chats_open(ws, cmd: dict):
    """The private chats this window has in a tab (``server_runtime.private_chats``)."""
    private_chats.set_open(ws, cmd.get("session_ids"))
    # After a restart, a message that waits in one starts only once a window shows the chat.
    await asyncio.to_thread(_announce_due)


def _announce_due() -> None:
    from openprogram.runtime.jobs.notices import announce_due

    announce_due()


async def delete_session_now(session_id: str) -> None:
    """Delete one conversation; raises the error when it is still there."""
    if error := (await delete_sessions([session_id]))[session_id]:
        raise error


_rename_tasks: set[asyncio.Task] = set()


async def handle_rename_session(ws, cmd: dict):
    """Set a conversation's display title.

    When ``title`` is provided: write it directly (manual rename) and
    lock it: background titling never replaces a typed title.
    When ``title`` is absent/empty ("Generate a name"): ask the title
    model now, from the same branch context background titling uses
    (``build_title_context``). A generated name does not lock: it clears
    ``_user_titled``, so later background retitles can still improve it,
    while a typed title always wins.

    Persists to ``meta.json`` via ``update_session`` AND patches the
    in-memory ``_sessions`` dict (if the conv is hydrated) so the
    next ``list_sessions`` and any live reference both see the new
    title. Every client gets the row, also when the title could not be
    written: it may show the new one already.

    Answers ``session_rename_result``; a failed one says why in ``code``. A
    typed title sent again under its ``request_id`` is answered with the
    title the conversation has now and changes nothing.
    """
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    session_id = cmd.get("session_id")
    change = safe_operation_metadata(cmd.get("request_id"))

    async def reply(status: str, title: str | None = None, code: str | None = None):
        try:
            await ws.send_text(json.dumps({
                "type": "session_rename_result",
                "data": {"session_id": session_id, "action": "rename_session",
                         "request_id": cmd.get("request_id"), "status": status,
                         "title": title, **({"code": code} if code else {})},
            }))
        except Exception:
            # Persistence and broadcasts remain valid if the requesting socket left.
            _s._log(f"[rename_session] {session_id}: reply not delivered")

    db = default_db()
    # Every store call here takes the conversation's lock: off the loop.
    before = (await run_for_conversation(session_id, db.get_session, session_id)
              if isinstance(session_id, str) else None)
    if not before:
        await reply("failed", code="session_not_found")
        return
    title = cmd.get("title")
    if title is not None and not isinstance(title, str):
        await reply("failed", code="invalid_request")
        return
    title = (title or "").strip()
    if before.get("private"):
        # Its title says that it is private and nothing else.
        await reply("failed", code="invalid_request")
        return
    async def finish():
        nonlocal title
        generated = not title
        if generated:
            try:
                title, made_from = await asyncio.wait_for(asyncio.to_thread(_llm_rename, session_id), 60)
            except Exception as exc:
                _s._log(f"[rename_session] {session_id}: {type(exc).__name__}")
                await reply("failed")
                return
            current = await run_for_conversation(session_id, db.get_session, session_id)
            if (not current or current.get("title") != before.get("title")
                    or (current.get("extra_meta") or {}).get("_user_titled")
                    != (before.get("extra_meta") or {}).get("_user_titled")):
                await reply("superseded")
                return
            if not isinstance(title, str) or not title.strip():
                await reply("failed")
                return
            title = title.strip()
        if generated:
            # An automatic title made on request: for native sessions it marks
            # the session titled (no phase-1 re-truncation) while leaving later
            # retitles free to improve it. For externally synced sessions, the
            # user explicitly requested replacing the external app's title, so
            # lock it against external sync reverting it.
            gen_count = int((current.get("extra_meta") or {}).get("_title_gen_count") or 0)
            imported = current.get("imported_from") or (current.get("extra_meta") or {}).get("imported_from")
            external_override = isinstance(imported, dict) and bool(imported.get("agent"))
            fields = {"made_from": made_from, "_user_titled": external_override,
                      "_auto_titled": not external_override,
                      "_title_gen_count": max(1, gen_count)}
        else:
            # A typed title is the user's choice; background titling
            # never replaces it.
            fields = {"_user_titled": True}

        def write() -> str | None:
            """Write the title; for a change written before, the title there is now."""
            if change and not generated:
                row = db.get_session(session_id) or {}
                applied = _applied_changes(row)
                if change in applied:
                    return str(row.get("title") or "")
                fields[_APPLIED] = [*applied, change][-_APPLIED_KEPT:]
            db.update_session(session_id, title=title, **fields)
            return None

        try:
            held = await run_for_conversation(session_id, write)
        except Exception as exc:
            _s._log(f"[rename_session] {session_id}: {type(exc).__name__}")
            changes.signal(ROWS_TOPIC, session_id)
            await reply("failed", code="not_saved")
            return
        if held is not None:
            await reply("ok", held)
            return
        if session_id in _s._sessions:
            _s._sessions[session_id]["title"] = title
        await run_for_conversation(session_id, _tell_apps, session_id, title=title)
        await reply("ok", title)

    if title:
        await finish()
        return None

    async def run():
        try:
            await finish()
        except Exception as exc:
            _s._log(f"[rename_session] {session_id}: {type(exc).__name__}")
            await reply("failed")

    # The socket dispatcher awaits handlers serially. Return immediately so
    # navigation, chat, and a newer manual rename can use this same connection.
    task = asyncio.create_task(run())
    _rename_tasks.add(task)
    task.add_done_callback(_rename_tasks.discard)
    return task


async def handle_predict_next_prompt(ws, cmd: dict):
    """Suggest the user's next message once a turn has ended (Codex composer predictions).

    ``reason`` is ``"turn_end"`` when the client watched the turn finish and
    ``"opened"`` when it is showing an idle conversation; an opened one whose
    last reply is old gets no suggestion. Answers ``next_prompt_prediction`` with ``text`` (None when there is no
    suggestion). Runs in the background so the socket stays free.
    """
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.conversation.turn_runtime.next_prompt import (
        OPENED_MAX_AGE_S, predict_next_prompt,
    )

    session_id = cmd.get("session_id")
    max_age = OPENED_MAX_AGE_S if cmd.get("reason") == "opened" else None

    async def run():
        text = None
        if isinstance(session_id, str) and session_id:
            try:
                text = await asyncio.wait_for(asyncio.to_thread(predict_next_prompt, session_id, max_age=max_age), 30)
            except Exception as exc:
                _s._log(f"[predict_next_prompt] {session_id}: {type(exc).__name__}")
        try:
            await ws.send_text(json.dumps({
                "type": "next_prompt_prediction",
                "data": {"action": "predict_next_prompt", "session_id": session_id,
                         "request_id": cmd.get("request_id"), "text": text},
            }))
        except Exception:
            # The requesting socket closed; the prediction is only a
            # suggestion.
            _log.debug(
                "next prompt prediction not delivered for session %s", session_id, exc_info=True)

    task = asyncio.create_task(run())
    _rename_tasks.add(task)
    task.add_done_callback(_rename_tasks.discard)
    return task


#: The side questions being answered, by connection and the page's own id of each; set to end one.
_side_questions: dict[tuple[int, str], threading.Event] = {}


def stop_side_questions(ws, question_id=None) -> None:
    """End the side question ``question_id`` of this connection, or all of them when it closed."""
    for (connection, asked), stop in list(_side_questions.items()):
        if connection == id(ws) and question_id in (None, asked):
            stop.set()


async def handle_side_question(ws, cmd: dict):
    """Answer one question about a conversation beside whatever it runs.

    The answer goes to the asking page as ``side_question_answer`` with
    ``text`` and the ``model`` that gave it, or ``error_code`` (for ``failed``
    with the model asked last and the ``error_reason``): nothing is written to the conversation
    and its turn is not interrupted. ``earlier`` holds the page's own earlier
    side questions, ``[{"question", "answer"}]``, for a follow-up.
    ``question_id`` is the page's id of this one: a frame with ``stop`` set to
    it ends the request, as the end of the connection does. Runs in the
    background so the socket stays free.
    """
    from openprogram.interfaces.server import server as _s

    if isinstance(cmd.get("stop"), str):
        stop_side_questions(ws, cmd["stop"])
        return None
    session_id = cmd.get("session_id")
    question_id = cmd.get("question_id") if isinstance(cmd.get("question_id"), str) else uuid.uuid4().hex
    stop = _side_questions[(id(ws), question_id)] = threading.Event()

    async def run():
        reply: dict = {}
        # A page may ask before the first turn has loaded what a turn needs.
        side_question = await asyncio.to_thread(
            importlib.import_module, "openprogram.runtime.conversation.turn_runtime.side_question")
        try:
            reply["text"], reply["model"] = await asyncio.wait_for(
                asyncio.to_thread(side_question.answer_by_model, session_id, cmd.get("question"), cmd.get("earlier"),
                                  stopped=stop.is_set),
                side_question.ANSWER_SECONDS)
        except side_question.SideQuestionError as exc:
            reply["error_code"] = exc.code
            if exc.code == "failed":
                _s._log(f"[side_question] {session_id}: {type(exc.__cause__).__name__}")
                reply.update({key: value for key, value in (("model", exc.model), ("error_reason", exc.reason)) if value})
        except TimeoutError:
            reply["error_code"] = "timeout"
        except Exception as exc:
            _s._log(f"[side_question] {session_id}: {type(exc).__name__}")
            reply["error_code"] = "failed"
        finally:
            stop.set()      # after a timeout the request must not go on
            _side_questions.pop((id(ws), question_id), None)
        try:
            await ws.send_text(json.dumps({
                "type": "side_question_answer",
                "data": {"action": "side_question", "session_id": session_id,
                         "request_id": cmd.get("request_id"), **reply},
            }))
        except Exception:
            # The asking page closed; the answer belongs to it alone.
            _log.debug("side question answer not delivered for session %s", session_id, exc_info=True)

    task = asyncio.create_task(run())
    _rename_tasks.add(task)
    task.add_done_callback(_rename_tasks.discard)
    return task


def _tell_apps(session_id: str, **changes: Any) -> None:
    """Have the apps the conversation belongs to take what the person just changed here."""
    from openprogram.runtime.harnesses.archive_sync import schedule_sync
    schedule_sync(session_id, **changes)


def _llm_rename(session_id: str) -> tuple[str | None, list[str]]:
    """Generate a title via LLM for the current branch, from the same
    context background titling uses (``build_title_context``), and name
    the messages it was made from."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.turn_runtime import titles

    db = default_db()
    history = db.get_branch(session_id) or []
    if context := titles.build_title_context(history):
        return titles.generate_title_for_messages(history), titles.said_in(history, context)
    # Function-only sessions have execution records rather than user turns.
    user_text = (db.get_session(session_id) or {}).get("title") or ""
    assistant_text = next((
        msg.get("content", "") for msg in reversed(history)
        if msg.get("role") == "code" and isinstance(msg.get("content"), str)
    ), "")
    if not user_text:
        return None, []
    return titles._generate_llm_title(str(user_text), str(assistant_text)), titles.said_in(history, str(assistant_text))


async def handle_update_session_flags(ws, cmd: dict):
    """Set conversation management flags: pinned / archived / group /
    sort_at.

    ``sort_at`` is a place in the project list: the time the chat sorts
    by instead of its last activity, held until it has activity of its
    own again (``sort_since`` records the activity it was placed at;
    ``sort_at`` 0 clears both). Only the keys present in ``cmd`` are
    written, so a pin toggle doesn't clobber the group and vice-versa. ``group`` may be an
    empty string to ungroup (``update_session`` drops ``None`` but
    keeps ``""`` / ``False``, so booleans + the ungroup sentinel
    persist correctly). Dual-writes meta.json + the in-memory conv
    and tells every client the row, also when they could not be written:
    a client that shows them already takes them back.

    A command with a ``request_id`` is answered ``session_flags_result``
    with its ``status``, ``ok`` or ``failed`` (then with a ``code``), and
    the flags as they are now; sent again under that id it changes nothing.
    """
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    session_id = cmd.get("session_id")
    change = safe_operation_metadata(cmd.get("request_id"))

    async def reply(status: str, code: str | None = None, **flags) -> None:
        if change is None:
            return
        try:
            await ws.send_text(json.dumps({
                "type": "session_flags_result",
                "data": {"action": "update_session_flags", "request_id": change, "session_id": session_id,
                         "status": status, **({"code": code} if code else {}), "flags": flags},
            }, default=str))
        except Exception:
            # What was written stands if the requesting socket left.
            _s._log(f"[update_session_flags] {session_id}: reply not delivered")

    if not session_id:
        return
    fields: dict = {}
    if "pinned" in cmd:
        fields["pinned"] = bool(cmd.get("pinned"))
    if "archived" in cmd:
        fields["archived"] = bool(cmd.get("archived"))
    if "group" in cmd:
        g = cmd.get("group")
        fields["group"] = "" if g is None else str(g)
    sort_at = None
    if "sort_at" in cmd:
        try:
            sort_at = float(cmd.get("sort_at") or 0)
        except (TypeError, ValueError):
            sort_at = 0.0
        fields["sort_at"] = sort_at
    if not fields:
        await reply("failed", "invalid_request")
        return
    if change and not await run_for_conversation(session_id, lambda: default_db().get_session(session_id)):
        await reply("failed", "session_not_found")
        return
    before: dict = {}

    def write() -> bool:
        """Write the flags; False for a change written before or a missing conversation.
        Read and written under the conversation's lock: in its lane."""
        row = default_db().get_session(session_id)
        if row is None:
            return False
        # Read before the write: the row may be the live conversation's dict.
        before.update({name: row.get(name) for name in ("archived", *fields)})
        applied = _applied_changes(row)
        if change and change in applied:
            return False
        if sort_at is not None:
            fields["sort_since"] = float(row.get("updated_at") or 0) if sort_at else 0.0
        default_db().update_session(
            session_id, **fields, **({_APPLIED: [*applied, change][-_APPLIED_KEPT:]} if change else {}))
        with _s._sessions_lock:
            conv = _s._sessions.get(session_id)
            if conv is not None:
                conv.update(fields)
        return True

    try:
        written = await run_for_conversation(session_id, write)
    except Exception as e:
        _s._log(f"[update_session_flags] {session_id}: {e}")
        changes.signal(ROWS_TOPIC, session_id)
        await reply("failed", "not_saved", **{name: before[name] for name in fields if name in before})
    else:
        if not written:
            if before:
                await reply("ok", **{name: before[name] for name in fields if name in before})
            else:
                await reply("failed", "session_not_found")
            return
        was_archived = bool(before["archived"])
        if fields.get("archived"):
            _close_browser_tabs(session_id)
        if "archived" in fields and fields["archived"] != was_archived:
            from openprogram.runtime.conversation.always_on.runtime import archive_changed
            await run_for_conversation(session_id, archive_changed, session_id, fields["archived"])
            await run_for_conversation(session_id, _tell_apps, session_id, archived=fields["archived"])
        if "pinned" in fields and bool(fields["pinned"]) != bool(before.get("pinned")):
            await run_for_conversation(session_id, _tell_apps, session_id, pinned=bool(fields["pinned"]))
        await reply("ok", **fields)


async def handle_set_window_hidden(ws, cmd: dict):
    """Record whether this client's window is hidden (minimized or in the background)."""
    ws._window_hidden = bool(cmd.get("hidden"))


async def handle_mark_session_read(ws, cmd: dict):
    """Mark a conversation as seen + record that this client is viewing it.

    Opening a conversation in the UI is otherwise pure client-side routing,
    so this is the only signal the server gets that a session was looked at.
    Clears the ``unread`` flag (blue dot) and remembers
    ``ws._focused_session_id`` so a later background-run completion knows not
    to re-mark this session unread for a client that's actively on it.
    Every open tab gets the row and clears the dot too. A hidden window
    keeps its focus but has not seen anything, so dot and news stay.

    ``read_up_to`` is the ``unread_at`` of what the client has shown: what
    arrived later stays unread. Without ``session_id`` the client left the
    conversation it had open and shows none.
    """
    sid = cmd.get("session_id") or None
    ws._focused_session_id = sid
    if not sid or getattr(ws, "_window_hidden", False):
        return
    await _clear_unread(sid, "mark_session_read", cmd.get("read_up_to"))


def _remote_owners_for(session_ids: list[str]) -> dict[str, str]:
    """Map non-ambiguous remote session IDs to their owning machine ID."""
    found: dict[str, str] = {}
    for sid in session_ids:
        if links.ambiguous(sid):
            continue
        owner = links.owner_of(sid)
        if owner is not None:
            found[sid] = owner
    return found


async def handle_mark_sessions_read(ws, cmd: dict):
    """The sidebar Activity's "Mark all as read": clear the dot and the
    pending news of each listed conversation, as opening it would, without
    moving this client's focus (``mark_session_read`` records focus).

    A client that was not connected as it read says so afterwards with this
    action. ``read_up_to`` then gives the time of each conversation, by id."""
    ids = cmd.get("session_ids")
    if not isinstance(ids, list):
        return
    times = cmd.get("read_up_to")
    if times is not None and not isinstance(times, dict):
        return
    ordered = list(dict.fromkeys(i for i in ids if isinstance(i, str) and i))
    if not ordered:
        return

    can_forward = not remote_forward.stays_here(ws)
    owners = _remote_owners_for(ordered) if can_forward else {}
    local_ids: list[str] = []
    by_machine: dict[str, list[str]] = {}
    for sid in ordered:
        owner = owners.get(sid)
        if owner is not None and not await remote_forward._is_local_async(sid):
            by_machine.setdefault(owner, []).append(sid)
        else:
            local_ids.append(sid)
    for machine_ids in by_machine.values():
        fwd_cmd: dict[str, Any] = {"action": "mark_sessions_read", "session_ids": machine_ids}
        if times is not None:
            sub_times = {sid: times[sid] for sid in machine_ids if sid in times}
            if sub_times:
                fwd_cmd["read_up_to"] = sub_times
        await remote_forward.forward(ws, fwd_cmd)
    for sid in local_ids:
        await _clear_unread(sid, "mark_sessions_read", (times or {}).get(sid))


def _clear_unread_all(sid: str) -> bool:
    """Clear ``unread`` on an existing local conversation without creating an empty stub."""
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    is_there = getattr(db, "is_there", None)
    if callable(is_there) and not is_there(sid):
        return False
    is_created = getattr(db, "is_created", None)
    if callable(is_created) and not is_created(sid):
        return False
    get_meta = getattr(db, "get_session_meta", None)
    if callable(get_meta):
        meta = get_meta(sid)
        if isinstance(meta, dict) and meta.get("unread") is False:
            return False
    db.update_session(sid, unread=False)
    return True


async def _clear_unread(sid: str, action: str, up_to: Any = None) -> None:
    """Clear a conversation's unread flag and its pending news, which
    every window is told. What arrived after ``up_to`` is left (``read_marks``)."""
    from openprogram.interfaces.server import server as _s

    if up_to is not None and not valid_time(up_to):
        return
    cleared = True
    try:
        # Writing the flag takes the conversation's lock: off the loop.
        if up_to is None:
            cleared = await run_for_conversation(sid, _clear_unread_all, sid)
        else:
            cleared = await run_for_conversation(sid, _clear_up_to, sid, up_to)
    except Exception as e:
        _s._log(f"[{action}] {sid}: {e}")
        cleared = False
        changes.signal(ROWS_TOPIC, sid)
    if cleared:
        with _s._sessions_lock:
            conv = _s._sessions.get(sid)
            if conv is not None:
                conv["unread"] = False
    try:
        from openprogram.runtime.conversation.always_on import pending
        until = {} if up_to is None else {"up_to": up_to}
        if await run_for_conversation(sid, lambda: pending.mark_seen(sid, **until)):
            # Its news left the pending inbox.
            _s._broadcast(json.dumps({"type": "always_on_update", "data": {"session_id": sid}}))
    except Exception as e:  # noqa: BLE001 - reading the conversation goes on
        _s._log(f"[{action}] pending {sid}: {e}")


def _clear_up_to(sid: str, up_to: float) -> bool:
    """Compared and cleared under the conversation's lock: a turn may end at this moment."""
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    row = db.listed_session(sid)
    if row is not None and not row.get("unread"):
        return False
    return db.clear_session_field(sid, "unread", when=lambda fields: read_by(fields, up_to))
