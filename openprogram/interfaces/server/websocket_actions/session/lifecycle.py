"""Session lifecycle actions: delete, rename, flags, clear, mark read, next-prompt prediction."""
from __future__ import annotations

import logging
import asyncio
import importlib
import json
import threading
import uuid
from typing import Any

from openprogram.host._platform.disk_space import is_disk_full
from openprogram.interfaces.server.server_runtime import private_chats
from openprogram.interfaces.server.ws_errors import OperationError, safe_operation_metadata
from openprogram.state.store.session.conversation_work import run_for_conversation
from openprogram.state.store.session.read_marks import read_by, valid_time

from .listing import handle_list_sessions

_log = logging.getLogger(__name__)


def _close_browser_tabs(session_id: str) -> None:
    from openprogram.programs.applications.browser.tabs import close_conversation_tabs_soon
    close_conversation_tabs_soon(session_id)
    # The servers of its web previews end with it, like the pages that show them.
    from openprogram.host.web_preview import stop_conversation
    stop_conversation(session_id)


def _remove_conversation_instances(*session_ids: str) -> None:
    """The conversations' own machine instances (a Docker container) go with them, found by label: also
    when a conversation was never loaded since the worker started. One thread takes them one after
    another, so clearing many conversations does not start a removal per conversation at once."""
    import threading
    from openprogram.host.machines import remove_instances

    def run() -> None:
        for session_id in session_ids:
            remove_instances(conversation=session_id)

    if session_ids:
        threading.Thread(target=run, name="remove-instances", daemon=True).start()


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


async def end_pull_request_repairs(*session_ids: str) -> None:
    """The automatic repair of a pull request ends with the conversation it runs in."""
    def end() -> None:
        from openprogram.operations.pull_request_repair import end_for_sessions

        end_for_sessions(session_ids)

    try:
        await run_for_conversation(session_ids[0], end)
    except Exception:
        _log.warning("pull request repairs of deleted sessions not ended", exc_info=True)


async def end_shared_links(*session_ids: str) -> None:
    """The links that show the deleted conversations end with them."""
    def listener():
        from openprogram.state.paths import get_state_dir

        if not (get_state_dir() / "shares" / "shares.json").is_file():
            return None
        from openprogram.interfaces.server import share_listener
        return share_listener

    share_listener = await asyncio.to_thread(listener)
    if share_listener is not None:
        await share_listener.conversations_deleted(*session_ids)


async def delete_session_now(session_id: str) -> None:
    """Delete a conversation in this Worker, for every surface that deletes.

    The Worker's own store drops the row from its in-memory index, so the
    list stays right; a delete in another process would be written back.
    Raises when the store refuses; the conversation's work is stopped first
    either way.
    """
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    def private_traces() -> tuple[list[str], list[private_chats.EngineSession]] | None:
        """What a private conversation leaves beside its own folder; None for any other."""
        if not private_chats.is_private(session_id):
            return None
        return private_chats.started_from(session_id), private_chats.engine_sessions(session_id)

    with _s._deleting_sessions(session_id):
        # A running turn, its approval prompts and its queued messages go with
        # the session; otherwise the turn keeps writing into a deleted repo and
        # its questions stay open in other tabs. Cancelling waits on the
        # execution owner, so it runs off the event loop.
        await run_for_conversation(session_id,
            _s._stop_session_work, session_id, reason="the target session was deleted",
        )
        with _s._sessions_lock:
            conv = _s._sessions.pop(session_id, None)
        if conv:
            if conv.get("runtime") and hasattr(conv["runtime"], "close"):
                conv["runtime"].close()
            _s._cleanup_session_resources(session_id, conv)
        # Read once its turn has ended: until then the turn can add to them.
        private = await run_for_conversation(session_id, private_traces)
        await run_for_conversation(session_id, default_db().delete_session, session_id)
    # The store has committed. Independent cleanup and notifications cannot
    # turn a successful delete into a failure, even if the requester left.
    try:
        from openprogram.runtime.agent_registry import session_aliases as _sa
        _sa.detach_session(session_id)
    except Exception:
        _log.warning("channel aliases not cleared for deleted session %s", session_id, exc_info=True)
    for cleanup in (_close_browser_tabs, _remove_conversation_instances):
        try:
            cleanup(session_id)
        except Exception:
            _log.warning("cleanup failed for deleted session %s", session_id, exc_info=True)
    await end_pull_request_repairs(session_id)
    await end_shared_links(session_id)
    try:
        _s._broadcast(json.dumps({"type": "session_deleted", "session_id": session_id}))
    except Exception:
        _log.warning("delete broadcast failed for session %s", session_id, exc_info=True)
    if private is not None:
        started, sessions = private
        threading.Thread(target=private_chats.forget_traces, args=(session_id, sessions),
                         name="private-chat-traces", daemon=True).start()
        for child in started:
            await delete_session_now(child)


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
    title. Echoes ``session_updated`` so every connected client can
    patch the one row without a full re-list.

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
            # An automatic title made on request: it marks the session
            # titled (no phase-1 re-truncation) but leaves later retitles
            # free to improve it.
            gen_count = int((current.get("extra_meta") or {}).get("_title_gen_count") or 0)
            fields = {"made_from": made_from, "_user_titled": False, "_auto_titled": True,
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
            await reply("failed", code="not_saved")
            return
        if held is not None:
            await reply("ok", held)
            return
        if session_id in _s._sessions:
            _s._sessions[session_id]["title"] = title
        _s._broadcast(json.dumps({
            "type": "session_updated",
            "data": {"id": session_id, "title": title},
        }, default=str))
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
    and echoes ``session_updated``, with the values from before when they
    could not be written.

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
        """Write the flags; False for a change written before.
        Read and written under the conversation's lock: in its lane."""
        row = default_db().get_session(session_id) or {}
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
        fields = {name: before[name] for name in fields if name in before}
        await reply("failed", "not_saved", **fields)
    else:
        if not written:
            await reply("ok", **{name: before[name] for name in fields})
            return
        was_archived = bool(before["archived"])
        if fields.get("archived"):
            _close_browser_tabs(session_id)
        if "archived" in fields and fields["archived"] != was_archived:
            from openprogram.runtime.conversation.always_on.runtime import archive_changed
            from openprogram.runtime.harnesses.archive_sync import schedule_sync
            await run_for_conversation(session_id, archive_changed, session_id, fields["archived"])
            await run_for_conversation(session_id, schedule_sync, session_id, fields["archived"])
        await reply("ok", **fields)
    if fields:
        _s._broadcast(json.dumps({
            "type": "session_updated",
            "data": {"id": session_id, **fields},
        }, default=str))


async def handle_clear_sessions(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    db = default_db()

    # 真相来源是 SessionStore（git repos）。"清空全部" = 把 SessionStore 里
    # 枚举到的每个 session 都 delete_session(sid) 掉，外加任何还在内存但已
    # 不在磁盘的。一律按 session_id 直接 destroy git repo，不碰 agent_id ——
    # 旧逻辑「按 agent_id 删 / 查不到就扫文件系统」会漏掉没有 agent_id 的
    # 空壳会话（forced-tool-call 建的），删了刷新又出现。这里收口到真相来源，
    # 一次删干净。
    ids: set[str] = set()
    try:
        for row in db.list_sessions(limit=10**9, include_archived=True):
            sid = row.get("id")
            if sid:
                ids.add(sid)
        # 旧格式中没有列出的会话（旧索引里没有它们）也要删除，否则转换后会重新出现。
        ids.update(row.id for row in db.catalog.old())
    except Exception as e:
        _s._log(f"[clear_sessions] list: {e}")

    with _s._sessions_lock:
        ids.update(_s._sessions)
    deleted: list[str] = []
    with _s._deleting_sessions(*ids):
        # 先停掉每个会话里还在跑的 turn、待答的审批和排队消息，再删仓库；
        # 否则 turn 会继续写已删除的会话。取消要等执行方确认，放到线程里。
        def _stop_all() -> None:
            for cid in ids:
                _s._stop_session_work(cid, reason="the target session was deleted")

        await asyncio.to_thread(_stop_all)

        # 内存里活着的会话：先关 runtime，再纳入待删集合（覆盖磁盘没枚举到的）。
        with _s._sessions_lock:
            for sid, conv in _s._sessions.items():
                ids.add(sid)
                if conv.get("runtime") and hasattr(conv["runtime"], "close"):
                    try:
                        conv["runtime"].close()
                    except Exception:
                        # Sessions are deleted below regardless; a failed close
                        # only leaks the runtime.
                        _log.debug(
                            "closing runtime of session %s failed", sid, exc_info=True)
            _s._sessions.clear()

        for cid in ids:
            _s._follow_up_queues.pop(cid, None)
            with _s._running_tasks_lock:
                _s._running_tasks.pop(cid, None)
            try:
                # Deleted under the conversation's lock: in its lane.
                await run_for_conversation(cid, db.delete_session, cid)
                try:
                    from openprogram.runtime.agent_registry import session_aliases as _sa
                    _sa.detach_session(cid)
                except Exception:
                    _log.warning("channel aliases not cleared for cleared session %s", cid, exc_info=True)
                _close_browser_tabs(cid)
                deleted.append(cid)
            except Exception as e:
                _s._log(f"[clear_sessions] delete {cid}: {e}")
    _remove_conversation_instances(*deleted)
    await end_shared_links(*deleted)

    # 删完回发一次真实列表（应为空），让发起方立刻看到清空结果，不靠刷新。
    await handle_list_sessions(ws, {})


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
    Broadcasts so every open tab clears the dot together. A hidden window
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
    for sid in dict.fromkeys(i for i in ids if isinstance(i, str) and i):
        await _clear_unread(sid, "mark_sessions_read", (times or {}).get(sid))


async def _clear_unread(sid: str, action: str, up_to: Any = None) -> None:
    """Clear a conversation's unread flag and its pending news, and tell
    every window. What arrived after ``up_to`` is left (``read_marks``)."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.context.session_database import default_db

    if up_to is not None and not valid_time(up_to):
        return
    cleared = True
    try:
        # Writing the flag takes the conversation's lock: off the loop.
        if up_to is None:
            await run_for_conversation(sid, default_db().update_session, sid, unread=False)
        else:
            cleared = await run_for_conversation(sid, _clear_up_to, sid, up_to)
    except Exception as e:
        _s._log(f"[{action}] {sid}: {e}")
        cleared = up_to is None
    if cleared:
        with _s._sessions_lock:
            conv = _s._sessions.get(sid)
            if conv is not None:
                conv["unread"] = False
        _s._broadcast(json.dumps({
            "type": "session_updated",
            "data": {"id": sid, "unread": False},
        }, default=str))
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
