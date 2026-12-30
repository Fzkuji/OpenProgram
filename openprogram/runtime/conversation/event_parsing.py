"""Agent-event → chat envelope translation + usage extraction.

Pure helpers lifted out of ``dispatcher.py``. No state, no DB — just
shape transforms over what the agent loop emits.

  * ``agent_event_to_envelope`` — AgentEvent → chat_response dict the
    UI consumes. Live streaming, tool start/end.
  * ``aiter_event_stream`` — yield-each generator wrapper around the
    EventStream so tests can monkey-patch with a static list.
  * ``extract_text`` — pull plain text out of an AssistantMessage's
    content blocks.
  * ``extract_usage`` — normalize the dozen variations of usage
    dict/object providers return into a single 4-key shape.
  * ``shorten`` — a tool's output as its card in the chat shows it; the
    whole text its record keeps is ``tool_calls.record.text_to_keep``.
"""
from __future__ import annotations

import json
from typing import Optional, TYPE_CHECKING

from openprogram.runtime.tool_calls.record import text_to_keep, to_keep

if TYPE_CHECKING:
    from openprogram.runtime.agent.turns.request import TurnRequest


def agent_event_to_envelope(ev, req: "TurnRequest", *, preparing=None) -> Optional[dict]:
    """Convert an AgentEvent → chat_response envelope (the same shape
    the legacy webui chat path emitted), so TUI/web handlers work
    unchanged."""
    t = getattr(ev, "type", None)
    cid = req.session_id

    if t == "tool_preparing":
        from openprogram.runtime.agent.loop.streaming import tool_preparing_event

        event = preparing.on_tool_preparing_event(ev) if preparing is not None else tool_preparing_event(ev)
        if event is None:
            return None
        return {
            "type": "chat_response",
            "data": {
                "type": "stream_event",
                "session_id": cid,
                "msg_id": req.user_msg_id,
                "event": event,
            },
        }

    if t == "message_update":
        ame = getattr(ev, "assistant_message_event", None)
        if ame is None:
            return None
        ame_type = getattr(ame, "type", None)
        if ame_type == "text_delta":
            output_attempt = getattr(ame, "output_attempt", None)
            event = {"type": "text", "text": getattr(ame, "delta", "")}
            if output_attempt is not None:
                event["output_attempt"] = output_attempt
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": event},
            }
        if ame_type == "thinking_delta":
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": {"type": "thinking",
                                   "text": getattr(ame, "delta", "")}},
            }
        if ame_type in {"toolcall_start", "toolcall_delta", "toolcall_end"}:
            if preparing is not None:
                event = preparing.on_message_update(ame)
            else:
                from openprogram.runtime.agent.loop.streaming import tool_preparing_event_from_update

                event = tool_preparing_event_from_update(ame)
            if event is None:
                return None
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": event},
            }
        if ame_type in {"servertool_start", "servertool_end", "text_end"}:
            event = provider_search_event(ame)
            if event is None:
                return None
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": event},
            }
        if ame_type in {"structured_output_retry", "structured_output_end", "retry"}:
            if preparing is not None and (
                ame_type == "structured_output_retry"
                or (ame_type == "retry" and getattr(ame, "restart", False))
            ):
                preparing.clear()
            event = (
                ame.model_dump(mode="json", exclude_none=True)
                if hasattr(ame, "model_dump")
                else dict(vars(ame))
            )
            return {
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": cid,
                    "msg_id": req.user_msg_id,
                    "event": event,
                },
            }
        if ame_type in {"done", "error"} and preparing is not None:
            clear_ev = preparing.on_message_update(ame)
            if clear_ev is not None:
                return {
                    "type": "chat_response",
                    "data": {
                        "type": "stream_event",
                        "session_id": cid,
                        "msg_id": req.user_msg_id,
                        "event": clear_ev,
                    },
                }
        return None

    if t == "tool_execution_start":
        call_id = getattr(ev, "tool_call_id", None)
        if preparing is not None and call_id:
            preparing.on_tool_execution_start(str(call_id))
        args = getattr(ev, "args", None)
        event = {"type": "tool_use",
                 "tool": getattr(ev, "tool_name", "?"),
                 "input": json.dumps(args, default=str)
                          if args is not None else None,
                 "tool_call_id": call_id}
        if getattr(ev, "task_effect", None) is not None:
            # The call's ``task_progress`` moved the reply (``state.messages.task_blocks``).
            event["task_effect"] = ev.task_effect
        return {
            "type": "chat_response",
            "data": {"type": "stream_event",
                     "session_id": cid,
                     "msg_id": req.user_msg_id,
                     "event": event},
        }

    if t == "tool_execution_update":
        partial = getattr(ev, "partial_result", None)
        app = app_view(getattr(partial, "details", None))
        if app is not None:
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": {"type": "tool_view",
                                   "tool": getattr(ev, "tool_name", "?"),
                                   "tool_call_id": getattr(ev, "tool_call_id", None),
                                   "mcp_app": app}},
            }
        details = getattr(partial, "details", None)
        said = details.get("progress") if isinstance(details, dict) else None
        if isinstance(said, dict) and isinstance(said.get("text"), str) and said["text"]:
            # What the call says of itself while it runs. Not output: it is
            # shown in the call's row until the result and never stored.
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": {"type": "tool_progress",
                                   "tool": getattr(ev, "tool_name", "?"),
                                   "tool_call_id": getattr(ev, "tool_call_id", None),
                                   "text": said["text"],
                                   **({"text_zh": said["text_zh"]} if isinstance(said.get("text_zh"), str) else {}),
                                   "progress": said.get("progress"),
                                   "total": said.get("total")}},
            }
        delta_text = progress_text(partial)
        if not delta_text:
            return None
        return {
            "type": "chat_response",
            "data": {"type": "stream_event",
                     "session_id": cid,
                     "msg_id": req.user_msg_id,
                     "event": {"type": "tool_output_delta",
                               "tool": getattr(ev, "tool_name", "?"),
                               "tool_call_id": getattr(ev, "tool_call_id", None),
                               "delta": delta_text}},
        }

    if t == "tool_execution_end":
        stored, media = to_keep(getattr(ev, "result", ""), lambda: _session_directory(req))
        raw_details = getattr(getattr(ev, "result", None), "details", None)
        shown, truncated = card_text(stored, raw_details)
        event = {"type": "tool_result",
                 "tool": getattr(ev, "tool_name", "?"),
                 "result": shown,
                 "is_error": bool(getattr(ev, "is_error", False)),
                 "outcome": getattr(ev, "outcome", None),
                 "tool_call_id": getattr(ev, "tool_call_id", None)}
        if truncated:
            event["full_output"] = truncated
        if event["result"] != stored:
            event[STORED_RESULT_KEY] = stored
        if media:
            event[STORED_MEDIA_KEY] = media
        app = app_view(raw_details)
        if app is not None:
            # The MCP App view of the call (extensions/mcp/apps.py): the
            # tool block keeps it, and the Web chat draws it in the card.
            event["mcp_app"] = app
        from openprogram.models.providers.shared.tool_loads import durable_details
        details = durable_details(raw_details)
        if details:
            event[STORED_DETAILS_KEY] = details
        return {
            "type": "chat_response",
            "data": {"type": "stream_event",
                     "session_id": cid,
                     "msg_id": req.user_msg_id,
                     "event": event},
        }

    if t == "message_end" and preparing is not None:
        clear_ev = preparing.on_message_end(getattr(ev, "message", None))
        if clear_ev is not None:
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": clear_ev},
            }

    if t in {"turn_end", "agent_end"} and preparing is not None:
        clear_ev = preparing.clear()
        if clear_ev is not None:
            return {
                "type": "chat_response",
                "data": {"type": "stream_event",
                         "session_id": cid,
                         "msg_id": req.user_msg_id,
                         "event": clear_ev},
            }

    return None


def provider_search_event(ame) -> Optional[dict]:
    """Client event for a provider-executed search or a cited text block.

    ``servertool_start`` / ``servertool_end`` become the ``tool_use`` /
    ``tool_result`` events function tools use, marked
    ``provider_executed``; ``text_end`` is forwarded only when its block
    carries citations. Anything else (or a malformed event) is ``None``.
    """
    from openprogram.runtime.agent.runtime import provider_search as ps

    ame_type = getattr(ame, "type", None)
    if ame_type == "text_end":
        citations = ps.text_end_citations(ame)
        if not citations:
            return None
        return {"type": "text_end",
                "content_index": getattr(ame, "content_index", None),
                "citations": citations}
    block = ps.server_tool_block_at(ame)
    if block is None:
        return None
    call_id = str(ps._get(block, "id") or "")
    if not call_id:
        return None
    if ame_type == "servertool_start":
        return {"type": "tool_use",
                "tool": ps.server_tool_name(block),
                "input": ps.server_tool_input(block),
                "tool_call_id": call_id,
                "provider_executed": True}
    if ame_type == "servertool_end":
        failed = ps.server_tool_failed(block)
        return {"type": "tool_result",
                "tool": ps.server_tool_name(block),
                "input": ps.server_tool_input(block),
                "result": ps.server_tool_result(block),
                "is_error": failed,
                "outcome": "failed" if failed else "completed",
                "tool_call_id": call_id,
                "provider_executed": True}
    return None


async def aiter_event_stream(ev_stream):
    """Iterate an EventStream as an async generator.

    EventStream from agent_loop has __aiter__ already; this wrapper
    is a seam tests can monkey-patch with a list of events.
    """
    async for ev in ev_stream:
        yield ev


def extract_text(msg) -> str:
    """One AssistantMessage's flat text (``reply_text``: passages a tool
    call or reasoning came between are a blank line apart)."""
    if msg is None:
        return ""
    from openprogram.state.messages.reply_text import reply_text
    return reply_text(getattr(msg, "content", None))


def extract_usage(msg) -> dict:
    """Pull a usage dict from a final assistant message.

    Handles three shapes providers emit: pydantic Usage, plain dict,
    AssistantMessage.usage. Normalises field aliases to Anthropic shape
    (input excludes cached_tokens) so cache_hit_rate computes the same
    for OpenAI / Anthropic without per-provider branching downstream.
    """
    if msg is None:
        return {}
    usage = None
    if isinstance(msg, dict):
        usage = msg.get("usage")
    else:
        usage = getattr(msg, "usage", None)
        if usage is not None and hasattr(usage, "model_dump"):
            usage = usage.model_dump()
    if usage is None:
        return {}

    def _g(*names):
        for n in names:
            if isinstance(usage, dict):
                v = usage.get(n)
            else:
                v = getattr(usage, n, None)
            if v:
                return int(v)
        return 0
    input_tokens = _g("input_tokens", "input", "prompt_tokens")
    output_tokens = _g("output_tokens", "output", "completion_tokens")
    cache_read = _g("cache_read_tokens", "cache_read", "cached_tokens")
    cache_write = _g("cache_write_tokens", "cache_write", "cache_creation_input_tokens")

    def _has(*names):
        for n in names:
            if isinstance(usage, dict):
                if usage.get(n):
                    return True
            elif getattr(usage, n, None):
                return True
        return False
    if _has("prompt_tokens") and cache_read and input_tokens >= cache_read:
        input_tokens -= cache_read
    result = {
        "input_tokens":  input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens":  cache_read,
        "cache_write_tokens": cache_write,
    }
    request_input_estimate = _g("request_input_estimate")
    if request_input_estimate:
        result["request_input_estimate"] = request_input_estimate
    requested = usage.get("requested_service_tier") if isinstance(usage, dict) else getattr(usage, "requested_service_tier", None)
    actual = usage.get("service_tier") if isinstance(usage, dict) else getattr(usage, "service_tier", None)
    if requested in ("priority", "fast") or actual in ("priority", "fast"):
        result["service_tiers"] = [actual if actual in ("priority", "fast", "default") else "unreported"]
    return result


def app_view(details) -> dict | None:
    """The MCP App view a tool result or progress update carries
    (``details["mcp_app"]``, extensions/mcp/apps.py), or None."""
    app = details.get("mcp_app") if isinstance(details, dict) else None
    return app if isinstance(app, dict) and app.get("html") else None


def card_text(stored: str, details) -> tuple[str, dict | None]:
    """What a tool card shows for a result, and its truncation line.

    A result the agent loop bounded (``tool_dispatch._as_stored``) shows
    the head of the tool's own output, not the head, tail and note written
    for the model; the second value then says how long the whole output is,
    and "view full output" reads the saved file (the card's
    ``full_output``). Any other result shows its stored text, cut to a
    preview."""
    output = details.get("output") if isinstance(details, dict) else None
    preview = details.get("preview") if isinstance(details, dict) else None
    if isinstance(output, dict) and isinstance(preview, str):
        return preview, {"total_lines": output.get("total_lines"),
                         "total_chars": output.get("total_chars"),
                         "shown_chars": len(preview)}
    return shorten(stored), None


def shorten(value, limit: int = 4000) -> str:
    s = text_to_keep(value)
    if len(s) <= limit:
        return s
    return s[:limit] + f"... (+{len(s) - limit} more)"


# The frame key carrying a tool result's whole text when the frame's
# ``result`` is a preview. The stream tap stores it on the tool node and
# removes it before the frame goes on to any client.
STORED_RESULT_KEY = "stored_result"

# The frame key carrying a tool result's durable details (its load record,
# ``shared.tool_loads``). The stream tap stores them in the tool node's
# metadata and removes them before the frame goes on to any client.
STORED_DETAILS_KEY = "stored_details"


# The frame key carrying where a tool result's images (and other media) are
# kept (``store.session.media``). The stream tap stores it in the tool
# node's metadata and removes it before the frame goes on to any client.
STORED_MEDIA_KEY = "stored_media"


def _session_directory(req):
    """The folder of the turn's conversation, where the media of its results are kept."""
    from openprogram.runtime.context.session_dag.render import resolve_session_directory
    from openprogram.runtime.context.session_database import default_db

    return resolve_session_directory(default_db(), req.session_id)


def progress_text(partial) -> str:
    """The output a tool's progress update carries: the text a Python tool
    streamed, or the text blocks of a partial result. An update with no text
    (a view, a details-only update) is not output, so unlike a final result
    it never falls back to the object's repr."""
    if isinstance(partial, str):
        return partial
    parts: list[str] = []
    try:
        for block in getattr(partial, "content", None) or ():
            txt = getattr(block, "text", None)
            if isinstance(txt, str) and txt:
                parts.append(txt)
    except TypeError:
        return ""
    return "\n".join(parts)
