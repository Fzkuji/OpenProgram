"""Channel /answer · /decline text commands — answer a function's
runtime.ask / form question from a chat message.

A chat platform has no in-composer question card (that's the web UI). So
when a function pauses on runtime.ask inside a channel session, the
question is pushed to the chat (see _question_bridge) and the user
answers with a text command:

    /answer <qid> <choice…>     pick an option / type free text / a form value
    /decline <qid>              decline the question

Scope is the session, not an extra "owner" field: a question belongs to a
session_key, and `list_pending(session_key)` is what a /answer is allowed
to resolve. Discord and Slack scope each (channel, user) to its own
session (peer_id = "{chat_id}_{user_id}"), so users can't answer each
other's questions; a DM is one user; a Telegram group shares one session
(peer_id = chat_id, group-wide bot), where only the person who started the
turn may answer.

Each answer is submitted through the canonical execution wait command with
the channel actor and exact execution identity. The durable wait store keeps
the claim-once rule shared with the web UI.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Optional

from openprogram.host._platform.language import tr

_log = logging.getLogger(__name__)


def not_yours_reply() -> str:
    return tr("Only the person whose message led to this question can answer it.", "只有发起这个问题的人可以回答它。")


def _expired_reply() -> str:
    return tr("This question is over; it may have been answered already.", "该问题已失效（可能已被回答）。")


_ALLOW = frozenset({"允许", "同意", "批准", "是", "allow", "approve", "yes", "y", "ok"})
_REFUSE = frozenset({"拒绝", "不允许", "否", "decline", "deny", "reject", "no", "n"})
#: The conflicts that say the wait is over, not that the answer is wrong.
_WAIT_IS_OVER = frozenset({
    "wait_generation", "wait_not_found", "stale_live_owner", "terminal", "not_found",
})


class _NotUnderstood(ValueError):
    """The text is no answer to this question; the user can send another."""


def try_handle_question_command(
    user_text: str, session_key: str, *, actor: Mapping[str, object],
) -> Optional[str]:
    """If ``user_text`` is a /answer or /decline command for a question in
    ``session_key``, resolve it and return a receipt string. Otherwise
    return None so the caller routes the message through normal dispatch.

    Returning None on a malformed / unauthorized command (rather than
    swallowing it) means a real message that merely starts with "/answer"
    falls through to the agent instead of vanishing.
    """
    text = (user_text or "").strip()
    low = text.lower()
    if not (low.startswith("/answer") or low.startswith("/decline")):
        return None

    from openprogram.runtime.agent.questions import get_question_registry

    parts = text.split(maxsplit=2)
    verb = parts[0].lower()
    qid = parts[1] if len(parts) > 1 else ""
    if not qid:
        return None  # "/answer" with no id — let it fall through

    # Authorization = the question must belong to THIS session.
    pend = {q.id: q for q in get_question_registry().list_pending(session_key)}
    q = pend.get(qid)
    if q is None:
        # Not a pending question of this session: already answered, expired,
        # wrong id, or just a coincidental message. Don't swallow it.
        return None

    from openprogram.interfaces.channels.inbound import _active_turns
    turn = _active_turns.turn_of(session_key, q.execution_id)
    if (turn is not None and turn.peer_kind != "direct"
            and turn.speaker_id != str(actor.get("speaker_id") or "")):
        return not_yours_reply()

    from openprogram.runtime.execution import (
        AttemptStore, DriverRegistry, RuntimeControlService,
        default_control_service, default_store, submit_wait_command,
    )

    store = default_store()
    service = default_control_service()
    if service.executions.path != store.path:
        service = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    declined, value = verb == "/decline", None
    if q.kind == "secure_input" and not declined:
        return _not_understood(q)
    if not declined:
        raw = parts[2].strip() if len(parts) > 2 else ""
        if not raw:
            return tr(f"Put your answer after /answer, for example /answer {qid} 1", f"请在 /answer 后给出你的回答，例如 /answer {qid} 1")
        try:
            declined, value = _read_answer(q, raw)
        except _NotUnderstood:
            return _not_understood(q)
    action = "execution.wait.decline" if declined else "execution.wait.answer"
    from openprogram.runtime.execution.authorization import ExecutionAuthorizationError
    from openprogram.runtime.execution.store import ExecutionStoreError
    try:
        dispatch = asyncio.run(submit_wait_command(
            service,
            action=action,
            command_id=f"channel-wait:{uuid.uuid4().hex}",
            execution_id=q.execution_id,
            expected_version=q.execution_version,
            actor=actor,
            wait_id=q.id,
            generation=q.wait_generation,
            value=value,
        ))
        if dispatch.command.status.value not in {"accepted", "applying", "applied"}:
            return _expired_reply()
    except ExecutionAuthorizationError:
        return tr("You may not answer this question.", "你没有权限回答这个问题。")
    except Exception as error:  # noqa: BLE001 - every failure gets a reply
        code = getattr(error, "code", "") if isinstance(error, ExecutionStoreError) else ""
        if code in _WAIT_IS_OVER:
            return _expired_reply()
        if code == "invalid_wait_answer":
            return _not_understood(q)
        _log.warning("answer to %s was not recorded", qid, exc_info=True)
        return tr(f"Your answer was not recorded ({code or type(error).__name__}). The question still waits; please send it again.",
                  f"没能提交你的回答（{code or type(error).__name__}），问题还在等待，请再发一次。")
    get_question_registry().wake(qid)
    return tr("✓ Declined.", "✓ 已拒绝该问题。") if declined else tr("✓ Your answer is recorded.", "✓ 已记录你的回答。")


def _not_understood(q) -> str:
    from openprogram.interfaces.channels.inbound._question_bridge import answer_usage
    return tr("That does not answer the question, which still waits.\n", "这个回答对不上这个问题，问题还在等待。\n") + answer_usage(
        q.id, q.kind, options=q.options, multi=q.multi,
        allow_custom=q.allow_custom, questions=q.questions)


def _read_answer(q, raw: str) -> tuple[bool, object]:
    """``(declined, value)`` in the shape the wait of this kind accepts."""
    if q.kind == "approval":
        choice = str(_map_choice(q, raw)).strip().lower()
        if choice in _ALLOW:
            # A chat has no scope picker: the narrowest one, this call only.
            return False, {"answer": "allow", "scope": "once"}
        if choice in _REFUSE:
            return True, None
        raise _NotUnderstood
    if q.kind == "form":
        value = _json(raw)
        if not isinstance(value, dict):
            raise _NotUnderstood
        return False, value
    if q.kind == "ask_many" and q.questions:
        value = _json(raw)
        if not isinstance(value, list):
            parts = ([raw] if len(q.questions) == 1
                     else [part for part in re.split(r"[;；\n]", raw) if part.strip()])
            value = [_map_choice(SimpleNamespace(**question), part)
                     for question, part in zip(q.questions, parts)]
            if len(parts) != len(q.questions):
                raise _NotUnderstood
        return False, value
    return False, _map_choice(q, raw)


def _json(raw: str):
    """``raw`` read as JSON, or None. Phone keyboards type curly quotes."""
    for text in (raw, re.sub("[“”]", '"', raw)):
        try:
            return json.loads(text)
        except ValueError:
            continue
    return None


def _map_choice(q, raw: str):
    """Turn the user's raw text into the answer value the question expects.

    - options + a 1-based index in range → that option's text
    - multi → comma-separated → list[str] (each item index-mapped too)
    - otherwise → the raw text verbatim (free input)
    """
    options = list(getattr(q, "options", None) or [])

    def one(token: str):
        token = token.strip()
        if token.isdigit() and options:
            idx = int(token) - 1  # 1-based for humans
            if 0 <= idx < len(options):
                return options[idx]
        return token

    if getattr(q, "multi", False):
        return [one(t) for t in raw.split(",") if t.strip()]
    return one(raw)
