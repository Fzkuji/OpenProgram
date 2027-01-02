"""What hooks say when a message comes in: context for the model, or why it is not to be answered.

Two gate events (``events.registry``), which Claude Code calls UserPromptSubmit and SessionStart:

- ``turn.before``: a person's message is stored and no model has read it. A deny reason ends the
  turn: it is the reply, and the message is kept from every later request (:func:`refuse`).
- ``session.context``: asked with the first message that finds no earlier answer in the history the
  model is shown: a conversation's first message, and the first one after a compaction took the
  answer out of view.

What a hook answers as context is stored on the message as an attachment (``turn_context``), so
every later request sends the same bytes. Neither is asked for a turn nobody typed (a schedule, a
Goal's next round, a sub-agent) nor for one an outside agent runs, which has hooks of its own.
"""
from __future__ import annotations

import contextvars
import logging
import threading
from typing import Any, Optional

from openprogram.runtime.context.prompt_assembly import turn_context
from openprogram.state.authority import REFUSED_BY_HOOK

_log = logging.getLogger(__name__)
_POLL_SECONDS = 0.05


def _typed(req: Any) -> bool:
    """Whether a person wrote the message, or said it to Live Control."""
    from openprogram.runtime.conversation.turn_runtime.preparation import is_runtime_prompt
    from openprogram.runtime.permissions.identity import LIVE_CONTROL

    return (getattr(req, "speaker_kind", None) in ("owner", "human")
            and getattr(req, "automation", None) in (None, "", LIVE_CONTROL)
            and not getattr(req, "spawned_from_session", None)
            and not getattr(req, "background", False) and not getattr(req, "goal_verification", None)
            and not is_runtime_prompt(req))


def _ask(kind: str, payload: dict[str, Any], cancel_event: Any) -> tuple[list[str], str]:
    """The deny reasons and the context the hooks of ``kind`` answer. A stop ends the wait for them."""
    from openprogram.runtime.events import get_event_bus, make_event
    from openprogram.runtime.events.hook_protocol import get_hook_directives, merge_hook_directives

    event = make_event(kind, "user", payload, {"session": payload["session_id"]})
    outcome: list[Any] = []
    context = contextvars.copy_context()
    asking = threading.Thread(
        target=lambda: outcome.append(context.run(get_event_bus().emit_gate, event)), name=f"hooks-{kind}", daemon=True)
    asking.start()
    while asking.is_alive():
        asking.join(_POLL_SECONDS)
        if cancel_event is not None and cancel_event.is_set():
            from openprogram.host.cancellation import Cancelled
            raise Cancelled("stopped while a hook ran")
    if not outcome:
        return [], ""
    said = merge_hook_directives(get_hook_directives(event))
    reasons = list(outcome[0].reasons)
    if not said.continue_run and not reasons:
        reasons.append(said.stop_reason or "a hook ended the turn")
    return reasons, "\n\n".join(part for part in (said.system_message, said.additional_context) if part)


def _has(kind: str) -> bool:
    from openprogram.runtime.events import get_event_bus

    return get_event_bus().has_gates(kind)


def _note(name: str, text: str) -> str:
    return f'<hook-context event="{name}">\n{text}\n</hook-context>' if text else ""


def ready(session_id: str) -> None:
    """Have the hooks of the conversation's project as its file and the person's trust are now."""
    from openprogram.runtime.events import install_hooks_of_conversation

    try:
        install_hooks_of_conversation(session_id)
    except Exception:  # noqa: BLE001 - the turn goes on with the hooks that are installed
        _log.warning("the project hooks were not read again", exc_info=True)


def ask_about_message(req: Any, cancel_event: Any = None) -> str:
    """Ask the ``turn.before`` hooks; why the message is refused, ``""`` when it goes on."""
    req._hook_context = ""
    if not _has("turn.before") or not _typed(req):
        return ""
    reasons, context = _ask("turn.before", {
        "session_id": req.session_id, "user_msg_id": req.user_msg_id or "",
        "agent_id": req.agent_id, "text": req.user_text or "",
    }, cancel_event)
    req._hook_context = context
    return "; ".join(reasons)


def refuse(req: Any, reason: str, *, db: Any, ordered_blocks_out: Optional[list]) -> tuple[str, dict, list]:
    """End the turn with ``reason`` as its reply. The message stays in the chat and out of every request."""
    if req.user_msg_id:
        db.merge_node_metadata(req.session_id, req.user_msg_id, {REFUSED_BY_HOOK: reason})
    text = f"A hook stopped this message, and no model read it: {reason}"
    if ordered_blocks_out is not None:
        ordered_blocks_out.append({"type": "text", "text": text})
    return text, {}, []


def beside(req: Any, items: list, view: Optional[dict], *, cancel_event: Any = None) -> tuple[list, dict]:
    """``items`` with what the hooks said about the message, and the metadata that records the asking."""
    items = turn_context.put(items, turn_context.ATTACHMENT, "message_hooks",
                             _note("UserPromptSubmit", getattr(req, "_hook_context", "")))
    items = turn_context.put(items, turn_context.ATTACHMENT, "session_hooks", None)
    view = view or {}
    if view.get("session_hooks") or not _has("session.context") or not _typed(req):
        return items, {}
    source = "compact" if view.get("compacted") else "resume" if view.get("turns") else "startup"
    reasons, context = _ask("session.context", {
        "session_id": req.session_id, "agent_id": req.agent_id, "source": source}, cancel_event)
    if reasons:
        _log.info("a session.context hook answered with a refusal, which stops nothing: %s", "; ".join(reasons))
    items = turn_context.put(items, turn_context.ATTACHMENT, "session_hooks", _note("SessionStart", context))
    return items, {turn_context.SESSION_HOOKS_ASKED: source}


__all__ = ["ask_about_message", "beside", "ready", "refuse"]
