"""Push a function's runtime.ask / form question into the chat it came
from, so a channel user can answer it with /answer (see
_question_commands).

How it works — the non-blocking half of the channel Q&A loop:
  - A function paused on runtime.ask emits ``question.asked`` on the
    process event bus (fire-and-forget, NOT on the blocked call stack).
  - This bridge subscribes to that event. From the question's
    ``session_id`` it looks up the session's channel binding
    (channel / account_id / peer) in SessionDB; if the session came from
    a channel, it renders the question as plain text and sends it there.
  - The blocked function keeps waiting, or the turn has stopped at the
    question and freed its thread; when the user replies /answer,
    _question_commands resolves the wait and the work continues.
    The event is published on the asking turn's thread, so the send runs
    in the background, in order with the chat's replies: a slow platform
    must not hold the turn.

Questions whose session has no channel binding (web UI / ad-hoc) are
ignored here — the web card path already covers them.

Plain text only for now; clickable buttons (telegram inline keyboard,
discord components) are a later refinement. The text tells the user the
exact /answer command to send.
"""
from __future__ import annotations

import logging
from typing import Any

from openprogram.host._platform.language import read, speaking, tr

_log = logging.getLogger(__name__)

_installed = False


def install_question_bridge() -> None:
    """Subscribe the bridge to the process event bus. Idempotent — safe to
    call once at worker startup."""
    global _installed
    if _installed:
        return
    try:
        from openprogram.runtime.events import get_event_bus
    except Exception:
        return
    get_event_bus().subscribe(_on_question_asked, types={"question.asked"})
    _installed = True


def _on_question_asked(event) -> None:
    try:
        data = getattr(event, "payload", None) or {}
        session_id = data.get("session_id") or (
            getattr(event, "metadata", None) or {}).get("session") or ""
        if not session_id:
            return
        target = _channel_target_for_session(session_id)
        if target is None:
            return  # not a channel session (web / ad-hoc) — web card covers it
        channel, account_id, peer_id = target
        thread_id = ""
        # The turn that asks knows the chat and thread the question belongs
        # to; the session row only remembers the first peer and no thread.
        from openprogram.interfaces.channels.inbound import _active_turns
        turn = _active_turns.turn_of(session_id, str(data.get("execution_id") or ""))
        if turn is not None:
            channel, account_id = turn.channel, turn.account_id
            peer_id, thread_id = turn.peer_id, turn.thread_id
        from openprogram.runtime.conversation.bound_reply import run_for_recipient
        from openprogram.interfaces.channels.inbound import _language
        with speaking(_language.of_chat(channel, account_id, peer_id, session_id=session_id)):
            text = _render_question(data)
        run_for_recipient(channel, account_id, peer_id,
                          lambda: _send_question(channel, account_id, peer_id, text, thread_id))
    except Exception:
        # Never let a rendering / send hiccup crash the bus dispatch.
        _log.warning("question relay to channel failed", exc_info=True)


def _send_question(channel: str, account_id: str, peer_id: str, text: str, thread_id: str) -> None:
    from openprogram.interfaces.channels.inbound._conversation import _post
    result = _post(channel, account_id, peer_id, text, thread_id)
    if not result.ok:
        _log.warning("[%s:%s] question not delivered: %s", channel, account_id, result.error_kind)


def _channel_target_for_session(session_id: str):
    """(channel, account_id, peer_id) for a channel-bound session, else None."""
    try:
        from openprogram.runtime.context.session_database import default_db
        sess = default_db().get_session(session_id)
    except Exception:
        sess = None
    if not sess:
        return None
    channel = sess.get("channel") or sess.get("source")
    account_id = sess.get("account_id")
    peer_id = str(sess.get("peer_id") or "").strip()
    if not peer_id:
        peer = sess.get("peer")
        if isinstance(peer, dict):
            peer_id = str(peer.get("id") or "").strip()
        elif isinstance(peer, str):
            peer_id = peer.strip()
    if not channel or not peer_id or peer_id == "*":
        return None
    return str(channel), str(account_id or ""), peer_id


def _render_question(data: dict[str, Any]) -> str:
    """Render a pending question as a plain-text chat message that tells
    the user the exact /answer command to reply with."""
    qid = data.get("id") or "?"
    kind = data.get("kind") or "ask"
    prompt = (read(data, "prompt") or "").strip()
    reason = (read(data, "reason") or "").strip()
    detail = (data.get("detail") or "").strip()
    options = list(read(data, "options") or [])
    multi = bool(data.get("multi"))
    schema = data.get("schema") or {}

    lines: list[str] = []
    head = {"confirm": tr("Please confirm", "需要确认"), "approval": tr("⚠ Approval needed", "⚠ 需要批准"),
            "form": tr("Please fill in", "需要填写"),
            "secure_input": tr("To be entered in OpenProgram", "需要在 OpenProgram 中输入")}.get(
                kind, tr("Your answer is needed", "需要你的回答"))
    # A foreground sub-agent's request names it (approval._asker_metadata).
    asked_by = str(data.get("asked_by") or "").strip()
    lines.append(f"🤔 {head}" + (f" · {asked_by}" if asked_by else ""))
    if prompt:
        lines.append(prompt)
    if reason:
        lines.extend((reason, ""))
    if detail:
        lines.append(detail)

    if kind == "form" and isinstance(schema, dict) and schema:
        # Multi-field form: list the fields, ask for a JSON reply.
        lines.append("")
        lines.append(tr("Fields:", "字段："))
        for name, f in schema.items():
            f = f or {}
            label = f.get("title") or name
            extra = ""
            if f.get("enum"):
                extra = f" ({'/'.join(str(x) for x in f['enum'])})"
            lines.append(f"  • {label}{extra}")
        lines.append("")
        lines.append(answer_usage(qid, kind))
        lines.append(tr(f"Decline: /decline {qid}", f"拒绝：/decline {qid}"))
        return "\n".join(lines)

    if kind == "secure_input":
        # A chat keeps what is written in it, so nothing is typed here.
        form = data.get("secure_form") or {}
        lines.append(str(form.get("address") or form.get("command") or ""))
        lines.append("")
        lines.append(answer_usage(qid, kind))
        lines.append(tr(f"Decline: /decline {qid}", f"拒绝：/decline {qid}"))
        return "\n".join(lines)

    questions = [q for q in data.get("questions") or [] if isinstance(q, dict)]
    if kind == "ask_many" and questions:
        for number, question in enumerate(questions, start=1):
            lines.append("")
            lines.append(f"{number}. {str(question.get('prompt') or '').strip()}"
                         + (tr(" (several possible)", "（可多选）") if question.get("multi") else ""))
            lines.extend(f"  {i}) {opt}" for i, opt in enumerate(question.get("options") or [], start=1))
        lines.append("")
        lines.append(answer_usage(qid, kind, questions=questions))
        lines.append(tr(f"Decline: /decline {qid}", f"拒绝：/decline {qid}"))
        return "\n".join(lines)

    lines.append("")
    if options:
        lines.extend(f"  {i}) {opt}" for i, opt in enumerate(options, start=1))
        lines.append("")
    lines.append(answer_usage(qid, kind, options=options, multi=multi,
                              allow_custom=bool(data.get("allow_custom", True))))
    lines.append(tr(f"Decline: /decline {qid}", f"拒绝：/decline {qid}"))
    return "\n".join(lines)


def answer_usage(qid: str, kind: str, *, options=(), multi: bool = False,
                 allow_custom: bool = True, questions=()) -> str:
    """The line that says how to answer; also sent when an answer is not understood."""
    if kind == "secure_input":
        return tr("Open this conversation in OpenProgram (the App or the web page) and enter it in the protected form. "
                  "Do not send passwords or codes in this chat.",
                  "请打开 OpenProgram（App 或网页）里的这个对话，在受保护的表单中输入。不要把密码或验证码发到聊天里。")
    if kind == "form":
        return tr(f'Reply: /answer {qid} {{"field":"value", …}}', f'回复：/answer {qid} {{"字段名":"值", …}}')
    if kind == "ask_many" and len(questions) > 1:
        ones = ["1"] * len(questions)
        return tr(f"Reply (in order, separated by semicolons): /answer {qid} {'; '.join(ones)}",
                  f"回复（按顺序，用分号隔开）：/answer {qid} {'；'.join(ones)}")
    if kind == "ask_many" and questions:
        first = questions[0]
        options, multi = first.get("options") or (), bool(first.get("multi"))
        allow_custom = bool(first.get("allow_custom", True))
    if not options:
        return tr(f"Reply: /answer {qid} your answer", f"回复：/answer {qid} 你的回答")
    if multi:
        return tr(f"Reply (several possible, separated by commas): /answer {qid} 1,2", f"回复（可多选，逗号分隔）：/answer {qid} 1,2")
    return tr(f"Reply: /answer {qid} 1", f"回复：/answer {qid} 1") + (
        tr("   (or type an answer)", "   （或直接输入答案）") if allow_custom else "")
