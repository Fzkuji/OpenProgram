"""Message helpers for a model request: the latest user text, memory prefetch injection and durable message dicts."""
from __future__ import annotations

import copy
import json
from typing import Any

from openprogram.models.providers.shared.message_history import history, is_user
from openprogram.models.providers.types import TextContent, UserMessage


class RuntimeNote(UserMessage):
    """A user-role note the runtime puts after the turn's message for one
    request (the current permission mode), never stored.

    It is not the turn's message: the memory recalled for the turn is
    searched with the person's own words, and the turn's date and recalled
    memory go in front of their message, where later turns render them from
    its node. Taken for the turn's message, the note became the recall query
    and carried the block, and every next turn re-read the previous one
    from its message on."""

    synthetic_note: bool = True


def _latest_user_text(messages: list) -> str:
    """Walk back from the end and return the last user-role text.

    Memory prefetch uses this as the recall query for the upcoming
    turn. Empty string if no user message is present (e.g. on the
    first model warmup call). A :class:`RuntimeNote` is not a user's
    message and is passed over.
    """
    for msg in reversed(messages):
        role = getattr(msg, "role", None) or (msg.get("role") if isinstance(msg, dict) else None)
        if role != "user" or isinstance(msg, RuntimeNote):
            continue
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for c in content:
                if isinstance(c, str):
                    parts.append(c)
                elif isinstance(c, dict):
                    if c.get("type") == "text" or "text" in c:
                        parts.append(str(c.get("text", "")))
                else:
                    text = getattr(c, "text", None)
                    if text:
                        parts.append(str(text))
            joined = " ".join(p for p in parts if p)
            if joined.strip():
                return joined.strip()
        return ""
    return ""



def _inject_memory_prefetch(llm_messages: list, block: str, anchor: str | None = None,
                            carrier: list | None = None) -> bool:
    """Prefix ``block`` to the turn's user message in this request.

    The turn's message is the last user message, or, once the loop has added
    user-role notes of its own after it (a progress note, a "continue"
    instruction, something the user said mid-turn), the last one whose text is
    ``anchor``: the block stays where the first request of the turn put it, so
    the prefix the provider cached still matches.

    dag/overview.md §7 — prefetched memory (and a run note) belongs to the
    turn that recalled it, not to the session-constant system prompt. Tool
    results carry role ``toolResult``, so the last ``role == "user"`` message
    is always the conversational turn.

    ``llm_messages`` is the request's own list, but its messages may be the
    stored context's objects (the default converter only filters them). The
    message is therefore replaced in the list by a copy carrying the block,
    and never edited: editing it would store the block in the conversation,
    so every later round would add it again and the provider's cached prefix
    would stop matching. Returns True when a message was replaced.

    Later turns render the block from the message's node
    (``context.session_dag.render.with_turn_block``), with the same bytes; a message that
    already starts with it (a resumed turn rendered from its node) is left
    as it is.

    ``carrier`` is the turn's own place for the copy: the same message with
    the same block is the same object in every request of the turn, so what
    is known of the request's messages holds (``message_history``).
    """
    from openprogram.runtime.context.session_dag.render import with_turn_block

    prefix = with_turn_block("", block)
    users = history(llm_messages).where(_is_from_someone)[0]
    if not users:
        return False
    index = next((index for index in reversed(users) if _latest_user_text([llm_messages[index]]) == anchor),
                 users[-1]) if anchor else users[-1]
    message = llm_messages[index]
    if carrier and carrier[0] is message and carrier[1] == prefix:
        llm_messages[index] = carrier[2]
        return True
    carrying = _carrying(message, prefix)
    if carrying is None:
        return False
    if carrier is not None:
        carrier[:] = message, prefix, carrying
    llm_messages[index] = carrying
    return True


def _is_from_someone(message: Any) -> bool:
    """A user-role message that is not the runtime's note for one request."""
    return is_user(message) and not isinstance(message, RuntimeNote)


def _carrying(msg: Any, prefix: str) -> Any:
    """``msg`` with ``prefix`` in front of its text: itself when it carries it
    already, or None when there is nothing to put it in."""
    content = _field(msg, "content")
    if isinstance(content, str):
        # A message rendered from history already carries its block.
        return msg if content.startswith(prefix) else _with(msg, "content", prefix + content)
    if not isinstance(content, list):
        return None
    for at, part in enumerate(content):
        if _field(part, "type") != "text":
            continue
        if str(_field(part, "text") or "").startswith(prefix):
            return msg
        text = prefix + str(_field(part, "text") or "")
        return _with(msg, "content", [*content[:at], _with(part, "text", text), *content[at + 1:]])
    # Image/file-only turn: append the turn block after media blocks
    # so replay (with_media inserting media at index 0) produces the
    # identical block ordering.
    return _with(msg, "content", [*content, TextContent(type="text", text=prefix)]) if prefix else None


def _field(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def _with(item: Any, name: str, value: Any) -> Any:
    """A shallow copy of ``item`` with one field replaced."""
    if isinstance(item, dict):
        return {**item, name: value}
    if hasattr(item, "model_copy"):
        return item.model_copy(update={name: value})
    clone = copy.copy(item)
    setattr(clone, name, value)
    return clone


def _durable_message(message: Any) -> dict[str, Any]:
    """Return JSON data only; checkpoints never retain provider objects.

    Keys stay in their order: what a call was given is shown and kept the way
    the model wrote it.
    """
    if hasattr(message, "model_dump"):
        try:
            value = message.model_dump(mode="json")
        except Exception:
            # AgentTool contains its executable callback, which is not a
            # durable value.  A checkpoint needs the resolved public schema,
            # not a repr of that callback or a process-local object address.
            if all(hasattr(message, field) for field in ("name", "description", "parameters")):
                value = {
                    "name": message.name,
                    "description": message.description,
                    "parameters": message.parameters,
                }
            else:
                value = {"repr": str(message)}
    elif isinstance(message, dict):
        value = dict(message)
    else:
        value = {"repr": str(message)}
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))
