"""Resuming a turn: the ordered blocks and tool cards a continuation already holds."""
from __future__ import annotations

import json
from typing import Mapping
from openprogram.runtime.conversation.event_parsing import (
    shorten as _shorten,
)
from openprogram.state.messages.reply_text import ReplyText
from openprogram.runtime import program_host


def _undeferred(tool):
    return program_host.host().as_resident(tool)


def _keep_signature(ordered: dict, signature: object) -> None:
    if isinstance(signature, str) and signature:
        ordered["signature"] = signature


def _ordered_block_from_content(block: object) -> dict | None:
    """Map one provider content block onto the persisted ordered-card shape."""
    btype = getattr(block, "type", None)
    if btype == "text":
        text = getattr(block, "text", "") or ""
        if not text:
            return None
        ordered = {"type": "text", "text": text}
        _keep_signature(ordered, getattr(block, "text_signature", None))
        from openprogram.runtime.agent.runtime.provider_search import text_citations
        citations = text_citations(block)
        if citations:
            ordered["citations"] = citations
        return ordered
    if btype == "serverToolUse":
        # A search the provider ran: shown and persisted like a tool card,
        # never executed here.
        from openprogram.runtime.agent.runtime.provider_search import server_tool_card
        card = server_tool_card(block)
        return card if card.get("tool_call_id") else None
    if btype == "thinking":
        text = getattr(block, "thinking", "") or ""
        signature = getattr(block, "thinking_signature", None)
        if not text and not signature:
            return None
        # The signature is what the provider takes back (a Responses
        # reasoning item with its encrypted content): every later request
        # sends it again, so the next turn's prefix is the bytes this turn
        # sent (context/session_dag/render.py). The transcript shows only the text.
        ordered = {"type": "thinking", "text": text}
        _keep_signature(ordered, signature)
        if getattr(block, "redacted", None):
            ordered["redacted"] = True
        # Chat Completions reasoning has no signature; the field it came in
        # is what sends it back, every later turn too, so the prefix holds.
        field = getattr(block, "reasoning_field", None)
        if text and isinstance(field, str) and field:
            ordered["reasoning_field"] = field
        return ordered
    if btype == "toolCall":
        tool_id = getattr(block, "id", None)
        name = getattr(block, "name", None)
        args = getattr(block, "arguments", None)
        try:
            payload = json.dumps(args, default=str) if args is not None else None
        except (TypeError, ValueError):
            payload = None
        return {
            "type": "tool",
            "tool": name,
            "tool_call_id": tool_id,
            "input": payload,
        }
    return None


def _cards_are_suffix(haystack: list[dict], needle: list[dict]) -> bool:
    if not needle:
        return True
    if len(haystack) < len(needle):
        return False
    tail = haystack[-len(needle):]
    for left, right in zip(tail, needle):
        if left.get("type") != right.get("type"):
            return False
        if left.get("type") == "tool":
            if str(left.get("tool_call_id") or "") != str(right.get("tool_call_id") or ""):
                return False
        elif str(left.get("text") or "") != str(right.get("text") or ""):
            return False
    return True


def _seed_continuation_cards(
    continuation,
    *,
    ordered_blocks_out: list[dict] | None,
    tool_calls: list[dict],
    reply: ReplyText,
) -> set[str]:
    """Restore the full pre-pause trace, then current-decision fallback.

    ``reply`` takes the restored trace's blocks: a reply that paused is one
    reply, so its flat text is every passage it showed, before the pause
    and after (the stream tap's row already reads that way while it runs).
    """
    seen_tool_ids: set[str] = set()

    def _note_tool(tool_id: object, *, tool: object = None, result=None,
                   is_error=None, input_value=None) -> None:
        if not tool_id:
            return
        key = str(tool_id)
        existing = next(
            (row for row in tool_calls if row.get("tool_call_id") == key),
            None,
        )
        if existing is None:
            tool_calls.append({
                "id": key,
                "tool_call_id": key,
                "tool": tool,
                "result": result,
                "is_error": is_error,
                "input": input_value,
            })
        else:
            if tool is not None and not existing.get("tool"):
                existing["tool"] = tool
            if result is not None and existing.get("result") is None:
                existing["result"] = result
            if is_error is not None and existing.get("is_error") is None:
                existing["is_error"] = is_error
            if input_value is not None and existing.get("input") is None:
                existing["input"] = input_value
        seen_tool_ids.add(key)

    decision_cards: list[dict] = []
    for block in continuation.assistant_message.content:
        ordered = _ordered_block_from_content(block)
        if ordered is None:
            continue
        decision_cards.append(ordered)
        if ordered.get("type") == "tool" and not ordered.get("provider_executed"):
            _note_tool(
                ordered.get("tool_call_id"),
                tool=ordered.get("tool"),
                input_value=ordered.get("input"),
            )

    display = tuple(getattr(continuation, "display", ()) or ())
    if display:
        # The restored trace, kept by the caller or only read for its text.
        trace = ordered_blocks_out if ordered_blocks_out is not None else []
        for card in display:
            if not isinstance(card, Mapping):
                continue
            item = dict(card)
            kind = item.get("type")
            trace.append(item)
            if kind == "tool" and not item.get("provider_executed"):
                _note_tool(
                    item.get("tool_call_id"),
                    tool=item.get("tool"),
                    result=item.get("result"),
                    is_error=item.get("is_error"),
                    input_value=item.get("input"),
                )
        overlap = 0
        for n in range(len(decision_cards), 0, -1):
            if _cards_are_suffix(trace, decision_cards[:n]):
                overlap = n
                break
        present = {
            str(block.get("tool_call_id"))
            for block in trace
            if block.get("type") == "tool" and block.get("tool_call_id")
        }
        for ordered in decision_cards[overlap:]:
            if (
                ordered.get("type") == "tool"
                and ordered.get("tool_call_id")
                and str(ordered["tool_call_id"]) in present
            ):
                continue
            trace.append(dict(ordered))
        reply.extend(trace)
        for result in continuation.tool_results:
            _note_tool(
                result.tool_call_id,
                tool=result.tool_name,
                result=_shorten(result),
                is_error=result.is_error,
            )
        return seen_tool_ids

    reply.extend(decision_cards)
    for ordered in decision_cards:
        if ordered_blocks_out is not None:
            ordered_blocks_out.append(ordered)
    for result in continuation.tool_results:
        _note_tool(
            result.tool_call_id,
            tool=result.tool_name,
            result=_shorten(result),
            is_error=result.is_error,
        )
        tool_id = str(result.tool_call_id or "")
        if (
            ordered_blocks_out is not None
            and tool_id
            and not any(
                block.get("type") == "tool" and block.get("tool_call_id") == tool_id
                for block in (ordered_blocks_out or [])
            )
        ):
            ordered_blocks_out.append({
                "type": "tool",
                "tool": result.tool_name,
                "tool_call_id": tool_id,
                "input": None,
            })
    return seen_tool_ids
