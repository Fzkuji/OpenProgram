"""One message to several models: start the columns, tell their state, stop them, take one over.

The comparison itself is ``runtime/conversation/comparison.py``. A ``chat``
frame with ``compare`` admits its first column as an ordinary turn
(``chat/turn.py``); :func:`start_columns` then starts the others, each on a
branch of its own. Every client of the conversation is told with
``comparison_changed`` that a column started, was stopped or taken over, and
reads the state again (``compare_state``).
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from openprogram.host._platform.language import Both, chinese_of, said
from openprogram.interfaces.server.caller import authority_of
from openprogram.state.store.session.conversation_work import run_for_conversation

from .replies import request_reference

_log = logging.getLogger(__name__)


# ── a message with a comparison ────────────────────────────────────────


def parse_comparison(raw: Any, text: str, *, pictures: bool = False):
    """The comparison a ``chat`` frame asks for. Raises ``ComparisonError``."""
    from openprogram.runtime.conversation.comparison import ComparisonError, read_comparison

    comparison = read_comparison(raw, pictures=pictures)
    if comparison is not None and _names_a_command(text):
        raise ComparisonError("compare_command", Both("A command runs once. Only a message can be sent to several models.",
                                                      "命令只运行一次。只有消息可以发送给多个模型。"))
    return comparison


def _names_a_command(text: str) -> bool:
    if not text.startswith("/"):
        return False
    from openprogram.runtime.commands import registry
    from openprogram.runtime.commands.own_names import OWN_NAMES

    head = text[1:].split(maxsplit=1)
    return bool(head) and (head[0].lower() in OWN_NAMES or registry.resolve(text) is not None)


def first_column_fields(comparison: Any, message_id: str, agent_id: str | None) -> dict[str, Any]:
    """What the first column's turn request has beside an ordinary one's."""
    from openprogram.runtime.conversation.comparison import tools_override

    column = comparison.columns[0]
    return {
        "model_override": column.model, "thinking_effort": column.effort,
        "tools_override": tools_override(comparison.tools, agent_id), "compare": {"id": message_id},
    }


def start_columns(_s, session_id: str, comparison_id: str, branch_id: str | None, comparison: Any,
                  authority: dict[str, Any], *, keep: bool = True) -> None:
    """Start every column after the first, which is admitted. One that cannot
    start says why in its place; the others run. The caller has announced
    them (:func:`columns_begin`)."""
    from openprogram.runtime.conversation import comparison as rules
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    if keep and not (db.get_session(session_id) or {}).get("private"):
        rules.remember(comparison)
    if branch_id:
        rules.change_column(db, session_id, comparison_id, 0, {"branch_id": branch_id})
    for index, column in enumerate(comparison.columns[1:], start=1):
        try:
            _start_column(_s, session_id, comparison_id, index, column, comparison.tools, branch_id, authority)
        except _Stopped:
            rules.change_column(db, session_id, comparison_id, index, {"stopped": True})
        except Exception as exc:  # noqa: BLE001 - its column says so and offers another try
            _log.warning("a compared model was not started in %s", session_id, exc_info=True)
            why = _reason(exc)
            rules.change_column(db, session_id, comparison_id, index, {"error": why, "error_zh": why.zh or None})
        finally:
            rules.starting.end(session_id, comparison_id, index)
    announce(_s, session_id, comparison_id)


_GONE = Both("The compared message no longer exists.", "所比较的消息已不存在。")


class _Stopped(Exception):
    """A stop named the column before its model was asked."""


def columns_begin(session_id: str, comparison_id: str, comparison: Any) -> None:
    """The columns after the first are about to start: until :func:`start_columns`
    is through they read as models that answer, not as ones never asked."""
    from openprogram.runtime.conversation.comparison import starting

    starting.begin(session_id, comparison_id, *range(1, len(comparison.columns)))


def columns_begun(session_id: str, comparison_id: str, comparison: Any) -> None:
    """Whatever became of the start, none of them is about to start any more."""
    from openprogram.runtime.conversation.comparison import starting

    starting.end(session_id, comparison_id, *range(1, len(comparison.columns)))


def _reason(exc: BaseException) -> Both:
    return Both(str(exc)[:300] or type(exc).__name__, chinese_of(exc)[:300])


def _start_column(_s, session_id: str, comparison_id: str, index: int, column: Any, tools: str,
                  parent_branch_id: str | None, authority: dict[str, Any]) -> str:
    """Admit and start one column's turn on a new branch; its message id."""
    from openprogram.interfaces.server.websocket_actions.chat import turn as chat_turn
    from openprogram.interfaces.server.websocket_actions.chat.turn_launch import _AdmittedTurn
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation import comparison as rules
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    db = default_db()
    first = next(iter(db.transcript_rows(session_id, [comparison_id])), None)
    if first is None:
        raise rules.ComparisonError("compare_gone", _GONE)
    message_id = uuid.uuid4().hex
    request, write_message, branch_id = rules.column_request(
        db, session_id, first, column=column, tools=tools, message_id=message_id,
        parent_branch_id=parent_branch_id, authority=authority,
    )
    if rules.starting.of(session_id, comparison_id).get(index):
        raise _Stopped
    refusal, claim = _s.reserve_operation(session_id, "reply", message_id, branch_id=branch_id)
    if refusal is not None:
        raise rules.ComparisonError("run_active", _s.RUN_ACTIVE_ERROR)
    try:
        adapter = CanonicalAgentAdapter(
            event_sink=chat_turn._agent_event_sink(_s, session_id, message_id, branch_id))
        admission = adapter.admit(
            request, trusted_actor=authority, user_message_id=message_id,
            assistant_message_id=f"{message_id}_reply", config_snapshot_ref=f"session:{session_id}",
            write_message=write_message,
        )
        turn = _AdmittedTurn(
            session_id=session_id, msg_id=message_id, conv={}, adapter=adapter, admission=admission,
            surface_context=None, release_surface_bindings=lambda _context: None, claim=claim,
            execution_id=admission.execution_id, side_branch_id=branch_id, branch_from=request.branch_from,
            branch_id=branch_id,
        )
        chat_turn._refuse_deleted(_s, session_id, turn)
        rules.change_column(db, session_id, comparison_id, index,
                            {"effort": None, **rules.as_json(column), "msg_id": message_id, "branch_id": branch_id,
                             "error": None, "error_zh": None, "stopped": None})
    except BaseException:
        claim.release()
        raise
    # From here on the column is told from its turn, and so is a stop.
    stopped = rules.starting.end(session_id, comparison_id, index)
    chat_turn._launch(_s, turn)
    if stopped:
        _cancel(session_id, admission.execution_id)
    return message_id


def _cancel(session_id: str, execution_id: str) -> bool:
    from openprogram.runtime.execution.run_control.cancellation import cancel_execution

    try:
        cancel_execution(execution_id)
        return True
    except Exception:  # noqa: BLE001 - it ended meanwhile; the others are still stopped
        _log.debug("compared model not stopped in %s", session_id, exc_info=True)
        return False


def announce(_s, session_id: str, comparison_id: str) -> None:
    """Tell every client of the conversation to read the comparison again."""
    _s._broadcast(json.dumps({
        "type": "comparison_changed", "data": {"session_id": session_id, "id": comparison_id},
    }))


# ── the actions ────────────────────────────────────────────────────────


async def _answer(ws, cmd: dict, kind: str, fn, *args: Any) -> dict[str, Any]:
    """Run ``fn`` off the event loop and send its result, or why there is none, to the asker."""
    session_id = cmd.get("session_id") if isinstance(cmd.get("session_id"), str) else None

    def run() -> dict[str, Any]:
        from openprogram.runtime.conversation.comparison import ComparisonError

        try:
            return {"ok": True, **fn(*args)}
        except ComparisonError as exc:
            return {"ok": False, "code": exc.code, "error": said(exc)}
        except Exception as exc:  # noqa: BLE001 - the asker is told
            _log.warning("%s failed for %s", kind, session_id, exc_info=True)
            return {"ok": False, "code": "failed", "error": said(_reason(exc))}

    reply = await run_for_conversation(session_id, run)
    await ws.send_text(json.dumps({
        "type": kind, "data": {**request_reference(cmd, cmd.get("action") or kind), "session_id": session_id, **reply},
    }, ensure_ascii=False, default=str))
    return reply


def _known(session_id: Any, message_id: Any) -> tuple[Any, str, dict[str, Any]]:
    """``(db, comparison id, compare)`` of the comparison a message belongs to."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.comparison import ComparisonError, comparison_of

    db = default_db()
    found = (comparison_of(db, session_id, message_id)
             if isinstance(session_id, str) and isinstance(message_id, str) and session_id and message_id else None)
    if found is None:
        raise ComparisonError("compare_gone", _GONE)
    return db, *found


def _column_index(compare: dict[str, Any], cmd: dict) -> int:
    """The column a request names by its place or its message."""
    from openprogram.runtime.conversation.comparison import ComparisonError

    index = cmd.get("column")
    if type(index) is int and 0 <= index < len(compare["columns"]):
        return index
    raise ComparisonError("compare_gone", Both("This comparison has no such column.", "这次比较中没有这一列。"))


def _options(cmd: dict) -> dict[str, Any]:
    from openprogram.runtime.conversation.comparison import options

    named = cmd.get("columns")
    return options(cmd.get("session_id") or None, cmd.get("agent_id") or None,
                   named=named if isinstance(named, list) else ())


async def handle_compare_options(ws, cmd: dict) -> None:
    """The models to choose from with their price, and the columns offered first."""
    await _answer(ws, cmd, "compare_options", _options, cmd)


def _state(cmd: dict) -> dict[str, Any]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.comparison import ComparisonError, last_comparison, state

    message_id = cmd.get("message_id")
    if message_id is None and isinstance(cmd.get("session_id"), str):
        message_id = last_comparison(default_db(), cmd["session_id"])
        if message_id is None:
            raise ComparisonError("compare_none", Both("No message of this conversation was sent to several models.",
                                                       "这个对话中没有发送给多个模型的消息。"))
    db, comparison_id, _compare = _known(cmd.get("session_id"), message_id)
    return {"comparison": state(db, cmd["session_id"], comparison_id, texts=cmd.get("texts") is True)}


async def handle_compare_state(ws, cmd: dict) -> None:
    """What became of each column of the comparison a message belongs to, or
    without ``message_id`` of the newest; with ``texts`` the replies as far as they are."""
    await _answer(ws, cmd, "compare_state", _state, cmd)


def _stop(cmd: dict) -> dict[str, Any]:
    """Stop one column (``column``) or, without it, every one that runs."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.conversation.comparison import starting, state

    session_id = cmd.get("session_id")
    db, comparison_id, compare = _known(session_id, cmd.get("message_id"))
    wanted = None if cmd.get("column") is None else _column_index(compare, cmd)
    stopped = 0
    for index, column in enumerate((state(db, session_id, comparison_id) or {})["columns"]):
        if column["status"] != "running" or wanted not in (None, index):
            continue
        if starting.stop(session_id, comparison_id, index):
            stopped += 1
        elif column.get("execution_id"):
            stopped += _cancel(session_id, column["execution_id"])
    announce(_s, session_id, comparison_id)
    return {"stopped": stopped}


async def handle_compare_stop(ws, cmd: dict) -> None:
    await _answer(ws, cmd, "compare_stopped", _stop, cmd)


def _retry(cmd: dict, authority: dict[str, Any]) -> dict[str, Any]:
    """Ask one model again, or with ``model`` another one in its place, on a new branch."""
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.conversation import comparison as rules

    session_id = cmd.get("session_id")
    db, comparison_id, compare = _known(session_id, cmd.get("message_id"))
    index = _column_index(compare, cmd)
    if not rules.starting.begin(session_id, comparison_id, index):
        # Asked again in another window a moment ago.
        raise rules.ComparisonError("run_active", _s.RUN_ACTIVE_ERROR)
    try:
        return _ask_again(_s, db, cmd, comparison_id, rules.comparison_of(db, session_id, comparison_id)[1], index, authority)
    except _Stopped:
        raise rules.ComparisonError("compare_stopped", Both("It was stopped before this model was asked.",
                                                            "在询问这个模型之前已停止。")) from None
    finally:
        rules.starting.end(session_id, comparison_id, index)


def _ask_again(_s, db: Any, cmd: dict, comparison_id: str, compare: dict[str, Any], index: int,
               authority: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.conversation import comparison as rules

    session_id = cmd["session_id"]
    entry = compare["columns"][index]
    columns = rules.state(db, session_id, comparison_id, starting_too=False)["columns"]
    shown = columns[index]
    if shown["status"] == "running":
        raise rules.ComparisonError("run_active", _s.RUN_ACTIVE_ERROR)
    column = rules.read_columns([{"model": cmd["model"], "effort": cmd.get("effort")} if cmd.get("model") else entry],
                                least=1)[0]
    if any(at != index and (other.get("model"), other.get("effort")) == (column.model, column.effort)
           for at, other in enumerate(compare["columns"])):
        raise rules.ComparisonError("compare_duplicate", rules.DUPLICATE)
    # The settings of the branch the message stands on; a copied conversation has other branches.
    parent = (columns[0].get("branch_id") or db.branch_holding(session_id, comparison_id)
              or (db.get_session(session_id) or {}).get("active_branch_id"))
    message_id = _start_column(
        _s, session_id, comparison_id, index, column, compare.get("tools") or rules.TOOLS_OFF, parent,
        authority)
    if shown["status"] == "interrupted" and shown.get("execution_id"):
        # A restart may have left it paused: nothing continues it beside the new turn.
        _cancel(session_id, shown["execution_id"])
    followed = _follow_new_reply(_s, db, session_id, shown, message_id)
    if shown["status"] == "failed" and entry["msg_id"] != comparison_id and (followed or not shown["selected"]):
        # A branch per failed attempt is nothing to go back to, as with a retry.
        try:
            db.delete_branch_tail(session_id, entry["msg_id"])
        except Exception:  # noqa: BLE001 - it stays as a branch
            _log.warning("could not remove the failed turn a retry replaced in %s", session_id, exc_info=True)
    announce(_s, session_id, comparison_id)
    return {"id": comparison_id, "message_id": message_id, "model": column.model, "effort": column.effort, **followed}


def _follow_new_reply(_s, db: Any, session_id: str, replaced: dict[str, Any], message_id: str) -> dict[str, Any]:
    """Select the new reply's branch when the conversation stood at the reply it
    replaces: else the next message would go on from the one no longer shown.
    Where the selection is then; empty when it did not move."""
    from openprogram.state.store.session.branch_config import branch_identity

    row = db.get_session(session_id) or {}
    if not replaced.get("selected") or row.get("head_id") not in (replaced.get("msg_id"), replaced.get("reply_id")):
        return {}
    return _select(_s, db, session_id, branch_identity(session_id, message_id), message_id) or {}


def _select(_s, db: Any, session_id: str, branch_id: str, head_id: str) -> dict[str, Any] | None:
    """Select a column's branch; None when the conversation moved meanwhile."""
    from openprogram.runtime.conversation.rewinds.rewind_marks import forget_read_baselines

    row = db.get_session(session_id) or {}
    if row.get("active_branch_id") != branch_id:
        head = ((row.get("branch_refs") or {}).get(branch_id) or {}).get("head_id") or head_id
        if not _s.switch_branch(session_id, head, branch_id=branch_id)["ok"]:
            return None
        forget_read_baselines(session_id)
    row = db.get_session(session_id) or {}
    return {"active_branch_id": row.get("active_branch_id"), "head_id": row.get("head_id")}


async def handle_compare_retry(ws, cmd: dict) -> None:
    reply = await _answer(ws, cmd, "compare_retried", _retry, cmd, authority_of(ws.scope))
    if reply["ok"] and reply.get("active_branch_id"):
        await _tell_model(cmd["session_id"])


def _take(cmd: dict) -> dict[str, Any]:
    """Go on from one column's reply: select its branch, with its model and effort."""
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.branch_settings import commit_model, write_branch_settings
    from openprogram.runtime.conversation import comparison as rules

    session_id = cmd.get("session_id")
    db, comparison_id, compare = _known(session_id, cmd.get("message_id"))
    index = _column_index(compare, cmd)
    column = (rules.state(db, session_id, comparison_id) or {})["columns"][index]
    if column["status"] == "failed" or not column.get("branch_id"):
        raise rules.ComparisonError("compare_no_reply", Both("This model gave no reply to go on from.",
                                                             "这个模型没有给出可以继续的回复。"))
    branch_id = column["branch_id"]
    selected = _select(_s, db, session_id, branch_id, column["reply_id"])
    if selected is None:
        raise rules.ComparisonError("head_changed", Both("The conversation went on meanwhile. Try again.",
                                                         "对话在此期间有了新内容，请重试。"))
    if index == 0 and compare.get("taken") != 0:
        # The others' branches began with their model; the first column ran on
        # the conversation's own branch, which keeps its model until now.
        provider, _, model_id = column["model"].partition("/")
        conv = _s._get_or_create_session(session_id)
        commit_model(session_id, {"branch_id": branch_id}, provider, model_id, conv,
                     runtime=None, replace_runtime=conv.get("provider_name") != provider)
        write_branch_settings(session_id, {"branch_id": branch_id}, {"thinking_effort": column.get("effort")})
        _s.refresh_context_stats(session_id)
    rules.mark_taken(db, session_id, comparison_id, index)
    announce(_s, session_id, comparison_id)
    return {"id": comparison_id, "column": index, **selected, "model": column["model"], "effort": column.get("effort")}


async def handle_compare_take(ws, cmd: dict) -> None:
    reply = await _answer(ws, cmd, "compare_taken", _take, cmd)
    if reply["ok"]:
        await _tell_model(cmd["session_id"])


async def _tell_model(session_id: str) -> None:
    """The branch selected now has the model of its column."""
    from openprogram.interfaces.server import server as _s

    info = await run_for_conversation(session_id, _s._get_provider_info, session_id)
    _s._broadcast(json.dumps({"type": "provider_changed", "data": info}))


ACTIONS = {
    "compare_options": handle_compare_options,
    "compare_state": handle_compare_state,
    "compare_stop": handle_compare_stop,
    "compare_retry": handle_compare_retry,
    "compare_take": handle_compare_take,
}
