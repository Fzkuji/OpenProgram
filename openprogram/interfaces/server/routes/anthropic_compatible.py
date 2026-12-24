"""Anthropic Messages-compatible API endpoint (``POST /v1/messages``)."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, AsyncIterator
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.interfaces.server.routes.openai_compatible import (
    CONVERSATION_FIELD,
    CONVERSATION_HEADER,
    OpenAIError,
    TurnRun,
    _actor_workspace_id,
    _authorize_v1,
    _decode_b64_payload,
    _enforce_v1_model_policy,
    _fit_images,
    _new_conversation,
    _start,
    _usage_tokens,
    _validate_external_media_url,
    apply_v1_dlp_async,
    apply_v1_guardrails_async,
    cache_usage,
    finish_v1_dlp_stream_async,
    finish_v1_guardrail_stream_async,
    is_auto_routing_model,
    lookup_v1_response_cache_async,
    new_v1_dlp_stream_filter,
    new_v1_guardrail_stream_filter,
    push_v1_dlp_stream_async,
    push_v1_guardrail_stream_async,
    resolve_target,
    result_error,
    sanitize_v1_tool_call_async,
    store_v1_response_cache_async,
    turn_input_parts,
    usage,
    v1_evaluate_budget_action,
    v1_execute_non_streaming_with_cascade,
    v1_extract_cache_context,
    v1_extract_unit_cost,
    v1_is_shadow_request,
    v1_record_cascade_outcome_async,
    v1_reserve_tpm_budget_async,
    v1_resolve_auto_cascade_async,
    v1_resolve_routing_plan_async,
    v1_sanitize_cached_payload_async,
    v1_schedule_shadow_mirror,
    v1_settle_tpm_budget_async,
    v1_stream_cache_replay_response,
    v1_sync_cascade_budget_downgrade,
    v1_with_cascade_outcome_stream,
    v1_with_tpm_settlement_stream,
)

_log = logging.getLogger(__name__)


class AnthropicError(Exception):
    """An error formatted using Anthropic's Messages API error shape."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code

    def body(self) -> dict[str, Any]:
        err: dict[str, Any] = {"type": self.error_type, "message": self.message}
        if self.code:
            err["code"] = self.code
        return {"type": "error", "error": err}

    def response(self, conversation_id: str | None = None) -> JSONResponse:
        headers = {CONVERSATION_HEADER: conversation_id} if conversation_id else None
        return JSONResponse(self.body(), status_code=self.status, headers=headers)


def _from_openai_error(err: OpenAIError) -> AnthropicError:
    if getattr(err, "type", None) == "policy_error":
        return AnthropicError(
            err.status,
            err.message,
            error_type="policy_error",
            code=getattr(err, "code", None),
        )
    mapping = {
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        429: "rate_limit_error",
        500: "api_error",
        502: "api_error",
        503: "overloaded_error",
    }
    return AnthropicError(
        err.status,
        err.message,
        error_type=mapping.get(err.status, "invalid_request_error"),
        code=getattr(err, "code", None),
    )


def _anthropic_block_parts(
    content: Any,
    *,
    workspace_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise AnthropicError(400, "message content must be a string or content block list")
    parts: list[str] = []
    attachments: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            raise AnthropicError(400, "each content block must be an object")
        btype = str(item.get("type") or "")
        if btype in {"text", "input_text"}:
            text = item.get("text")
            if not isinstance(text, str):
                raise AnthropicError(400, "text content block requires string 'text'")
            parts.append(text)
        elif btype == "image":
            src = item.get("source")
            if not isinstance(src, dict):
                raise AnthropicError(400, "image block requires a source object")
            stype = str(src.get("type") or "")
            if stype == "base64":
                media_type = str(src.get("media_type") or "").strip().lower()
                if media_type == "image/jpg":
                    media_type = "image/jpeg"
                if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/heif"}:
                    raise AnthropicError(400, f"unsupported image media_type {media_type!r}")
                raw_data = src.get("data")
                if not isinstance(raw_data, str):
                    raise AnthropicError(400, "image source base64 requires string data")
                try:
                    _, clean_b64 = _decode_b64_payload(raw_data, param="content.source.data")
                except OpenAIError as err:
                    raise _from_openai_error(err) from err
                attachments.append({"type": "image", "data": clean_b64, "media_type": media_type})
            elif stype == "url":
                raw_url = str(src.get("url") or "").strip()
                if not raw_url:
                    raise AnthropicError(400, "image url source requires non-empty url")
                try:
                    safe_url = _validate_external_media_url(raw_url, param="content.source.url")
                except OpenAIError as err:
                    raise _from_openai_error(err) from err
                attachments.append({"type": "image_url", "url": safe_url})
                parts.append(f"[Image URL: {safe_url}]")
            elif stype == "file":
                fid = str(src.get("file_id") or "").strip()
                if not fid:
                    raise AnthropicError(400, "image file source requires file_id")
                from openprogram.state.api_files import get_api_file_store

                loaded = get_api_file_store().read_content(fid, workspace_id=workspace_id)
                if loaded is None:
                    raise AnthropicError(404, f"no file {fid!r}", error_type="not_found_error")
                meta, raw = loaded
                mime = str(meta.get("mime_type") or "")
                if not mime.startswith("image/"):
                    raise AnthropicError(400, f"file {fid!r} is not an image ({mime})")
                attachments.append({
                    "type": "image",
                    "data": base64.b64encode(raw).decode("ascii"),
                    "media_type": mime,
                })
                parts.append(f"[Attached image: {meta['filename']}]")
            else:
                raise AnthropicError(400, f"unsupported image source type {stype!r}")
        elif btype == "document":
            src = item.get("source")
            if not isinstance(src, dict):
                raise AnthropicError(400, "document block requires a source object")
            stype = str(src.get("type") or "")
            doc_title = str(item.get("title") or "document").strip() or "document"
            if stype == "text":
                doc_text = src.get("data")
                if not isinstance(doc_text, str):
                    raise AnthropicError(400, "document text source requires string data")
                parts.append(f"[Attached document {doc_title}]:\n{doc_text}")
            elif stype == "base64":
                media_type = str(src.get("media_type") or "application/pdf").strip().lower()
                raw_data = src.get("data")
                if not isinstance(raw_data, str):
                    raise AnthropicError(400, "document base64 source requires string data")
                try:
                    raw, clean_b64 = _decode_b64_payload(raw_data, param="content.source.data")
                except OpenAIError as err:
                    raise _from_openai_error(err) from err
                attachments.append({
                    "type": "document",
                    "data": clean_b64,
                    "media_type": media_type,
                    "filename": doc_title,
                })
                parts.append(f"[Attached document: {doc_title} ({media_type}, {len(raw)} bytes)]")
            elif stype == "file":
                fid = str(src.get("file_id") or "").strip()
                if not fid:
                    raise AnthropicError(400, "document file source requires file_id")
                from openprogram.state.api_files import get_api_file_store

                loaded = get_api_file_store().read_content(fid, workspace_id=workspace_id)
                if loaded is None:
                    raise AnthropicError(404, f"no file {fid!r}", error_type="not_found_error")
                meta, raw = loaded
                mime = str(meta.get("mime_type") or "application/octet-stream")
                fname = str(meta.get("filename") or doc_title)
                if mime.startswith("text/") or mime in {"application/json", "application/xml"}:
                    parts.append(f"[Attached file {fname} ({mime})]:\n{raw[:262_144].decode('utf-8', errors='replace')}")
                else:
                    attachments.append({
                        "type": "document",
                        "data": base64.b64encode(raw).decode("ascii"),
                        "media_type": mime,
                        "filename": fname,
                    })
                    parts.append(f"[Attached document: {fname} ({mime}, {len(raw)} bytes)]")
            else:
                raise AnthropicError(400, f"unsupported document source type {stype!r}")
        elif btype == "tool_use":
            name = item.get("name") or "tool"
            parts.append(f"[tool_use {name}: {json.dumps(item.get('input', {}), ensure_ascii=False)}]")
        elif btype == "tool_result":
            inner = item.get("content")
            if isinstance(inner, str):
                parts.append(f"[tool_result: {inner}]")
            elif isinstance(inner, list):
                inner_txt, inner_atts = _anthropic_block_parts(inner, workspace_id=workspace_id)
                parts.append(f"[tool_result: {inner_txt}]")
                attachments.extend(inner_atts)
            else:
                parts.append("[tool_result]")
        else:
            raise AnthropicError(400, f"unsupported content block type {btype!r}")
    return "\n".join(parts), attachments


def _anthropic_block_text(content: Any) -> str:
    txt, _ = _anthropic_block_parts(content)
    return txt


def anthropic_turn_parts(
    messages: Any,
    *,
    system: Any = None,
    continuing: bool = False,
    workspace_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Translate Anthropic ``messages`` + optional ``system`` into prompt text & attachments."""
    if not isinstance(messages, list) or not messages:
        raise AnthropicError(400, "messages must be a non-empty list")
    rendered: list[tuple[str, str, list[dict[str, Any]]]] = []
    if not continuing:
        sys_text = ""
        if isinstance(system, str):
            sys_text = system
        elif isinstance(system, list):
            sys_text, _ = _anthropic_block_parts(system, workspace_id=workspace_id)
        elif system is not None:
            raise AnthropicError(400, "system must be a string or content block list")
        if sys_text.strip():
            rendered.append(("system", sys_text, []))
    for msg in messages:
        if not isinstance(msg, dict):
            raise AnthropicError(400, "each message must be an object")
        role = str(msg.get("role") or "")
        if role not in {"user", "assistant"}:
            raise AnthropicError(400, f"unsupported Anthropic message role {role!r}")
        txt, atts = _anthropic_block_parts(msg.get("content"), workspace_id=workspace_id)
        rendered.append((role, txt, atts))

    last_role, last_txt, last_atts = rendered[-1]
    if last_role != "user":
        raise AnthropicError(400, "the last message must be the user's")
    if not last_txt.strip() and not last_atts:
        raise AnthropicError(400, "the last user message has no text")
    normalized: list[dict[str, Any]] = []
    for idx, (r, txt, atts) in enumerate(rendered):
        if idx == len(rendered) - 1 and not txt.strip() and atts:
            txt = "[Attached media]"
        normalized.append({"role": r, "content": txt})
    try:
        # As in ``turn_input_parts``: only the last message's images are sent.
        normalized[-1]["content"] = "\n".join([normalized[-1]["content"], *_fit_images(last_atts, "messages")])
        rendered_text, _ = turn_input_parts(normalized, continuing=continuing, workspace_id=workspace_id)
        return rendered_text, last_atts
    except OpenAIError as err:
        raise _from_openai_error(err) from err


def anthropic_turn_text(
    messages: Any,
    *,
    system: Any = None,
    continuing: bool = False,
) -> str:
    """Translate Anthropic ``messages`` + optional ``system`` into turn prompt text."""
    rendered_text, _ = anthropic_turn_parts(messages, system=system, continuing=continuing)
    return rendered_text


def _sse_event(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _anthropic_usage_payload(result: Any, *, include_input: bool = True) -> dict[str, int]:
    raw = getattr(result, "usage", None) or {}
    u = usage(result)
    cu = cache_usage(result)
    out: dict[str, int] = {"output_tokens": u["completion_tokens"]}
    if include_input:
        non_cached_input = _usage_tokens(raw, "input_tokens", "input", "prompt_tokens")
        out = {"input_tokens": non_cached_input, **out}
    if cu["cache_read_input_tokens"] > 0:
        out["cache_read_input_tokens"] = cu["cache_read_input_tokens"]
    if cu["cache_creation_input_tokens"] > 0:
        out["cache_creation_input_tokens"] = cu["cache_creation_input_tokens"]
    return out


async def _anthropic_completion(
    run: TurnRun,
    model: str,
    msg_id: str,
    *,
    authority: dict[str, Any] | None = None,
) -> JSONResponse:
    result = None
    thinking_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    async for kind, value in run.events():
        if kind == "thinking" and isinstance(value, str):
            thinking_parts.append(value)
        elif kind == "tool_call" and isinstance(value, dict):
            tool_calls.append(value)
        elif kind == "done":
            result = value
    err = result_error(result)
    if err is not None:
        return _from_openai_error(err).response(run.session_id)
    content: list[dict[str, Any]] = []
    if thinking_parts:
        clean_think, think_err = await apply_v1_dlp_async(
            "".join(thinking_parts), direction="response_egress", authority=authority
        )
        if think_err is not None:
            return _from_openai_error(think_err).response(run.session_id)
        content.append({"type": "thinking", "thinking": clean_think})
    for idx, tc in enumerate(tool_calls):
        safe_tc, tc_err = await sanitize_v1_tool_call_async(tc, authority=authority)
        if tc_err is not None:
            return _from_openai_error(tc_err).response(run.session_id)
        raw_args = safe_tc.get("arguments", {})
        if isinstance(raw_args, dict):
            tc_input = raw_args
        elif isinstance(raw_args, str):
            try:
                loaded = json.loads(raw_args)
                tc_input = loaded if isinstance(loaded, dict) else {}
            except ValueError:
                tc_input = {}
        else:
            tc_input = {}
        content.append({
            "type": "tool_use",
            "id": str(safe_tc.get("id") or f"toolu_{msg_id}_{idx}"),
            "name": str(safe_tc.get("name") or "tool"),
            "input": tc_input,
        })
    final_text, dlp_err = await apply_v1_dlp_async(
        result.final_text or "", direction="response_egress", authority=authority
    )
    if dlp_err is not None:
        return _from_openai_error(dlp_err).response(run.session_id)
    final_text, gr_err = await apply_v1_guardrails_async(
        final_text,
        authority=authority,
        direction="response_egress",
        trace_id=getattr(run, "execution_id", None),
    )
    if gr_err is not None:
        return _from_openai_error(gr_err).response(run.session_id)
    if final_text or not content:
        content.append({"type": "text", "text": final_text})
    return JSONResponse(
        {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": "tool_use" if tool_calls else "end_turn",
            "stop_sequence": None,
            "usage": _anthropic_usage_payload(result, include_input=True),
            CONVERSATION_FIELD: run.session_id,
        },
        headers={CONVERSATION_HEADER: run.session_id},
    )


async def _anthropic_stream(
    run: TurnRun,
    model: str,
    msg_id: str,
    *,
    authority: dict[str, Any] | None = None,
    on_complete_cache_payload: Any | None = None,
) -> AsyncIterator[bytes]:
    sent = ""
    emitted_text_parts: list[str] = []
    open_block: tuple[int, str] | None = None
    next_index = 0
    saw_tool_call = False
    dlp_filter = new_v1_dlp_stream_filter(authority=authority)
    gr_filter = new_v1_guardrail_stream_filter(
        authority=authority,
        trace_id=getattr(run, "execution_id", None),
    )
    try:
        yield _sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                    CONVERSATION_FIELD: run.session_id,
                },
            },
        )
        result = None
        async for kind, value in run.events():
            if kind == "thinking" and isinstance(value, str):
                clean_think, think_err = await apply_v1_dlp_async(
                    value, direction="response_egress", authority=authority
                )
                if think_err is not None:
                    yield _sse_event("error", _from_openai_error(think_err).body())
                    return
                clean_think, think_gr_err = await apply_v1_guardrails_async(
                    clean_think,
                    authority=authority,
                    direction="response_egress",
                    trace_id=getattr(run, "execution_id", None),
                )
                if think_gr_err is not None:
                    yield _sse_event("error", _from_openai_error(think_gr_err).body())
                    return
                if open_block is None or open_block[1] != "thinking":
                    if open_block is not None:
                        yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": open_block[0]})
                    idx = next_index
                    next_index += 1
                    open_block = (idx, "thinking")
                    yield _sse_event(
                        "content_block_start",
                        {"type": "content_block_start", "index": idx, "content_block": {"type": "thinking", "thinking": ""}},
                    )
                yield _sse_event(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": open_block[0], "delta": {"type": "thinking_delta", "thinking": clean_think}},
                )
            elif kind == "tool_call" and isinstance(value, dict):
                safe_tc, tc_err = await sanitize_v1_tool_call_async(value, authority=authority)
                if tc_err is not None:
                    yield _sse_event("error", _from_openai_error(tc_err).body())
                    return
                saw_tool_call = True
                if open_block is not None:
                    yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": open_block[0]})
                    open_block = None
                idx = next_index
                next_index += 1
                call_id = str(safe_tc.get("id") or f"toolu_{msg_id}_{idx}")
                name = str(safe_tc.get("name") or "tool")
                raw_args = safe_tc.get("arguments", {})
                partial_json = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                yield _sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}},
                    },
                )
                yield _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {"type": "input_json_delta", "partial_json": partial_json},
                    },
                )
                yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": idx})
            elif kind == "text" and isinstance(value, str):
                clean_delta, dlp_err = await push_v1_dlp_stream_async(
                    dlp_filter, value, authority=authority
                )
                if dlp_err is not None:
                    yield _sse_event("error", _from_openai_error(dlp_err).body())
                    return
                clean_delta, gr_err = await push_v1_guardrail_stream_async(gr_filter, clean_delta)
                if gr_err is not None:
                    yield _sse_event("error", _from_openai_error(gr_err).body())
                    return
                sent += value
                if clean_delta:
                    emitted_text_parts.append(clean_delta)
                    if open_block is None or open_block[1] != "text":
                        if open_block is not None:
                            yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": open_block[0]})
                        idx = next_index
                        next_index += 1
                        open_block = (idx, "text")
                        yield _sse_event(
                            "content_block_start",
                            {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}},
                        )
                    yield _sse_event(
                        "content_block_delta",
                        {"type": "content_block_delta", "index": open_block[0], "delta": {"type": "text_delta", "text": clean_delta}},
                    )
            elif kind == "done":
                result = value
        err = result_error(result)
        if err is not None:
            yield _sse_event("error", _from_openai_error(err).body())
            return
        final = result.final_text or ""
        tail_raw = final[len(sent):] if final.startswith(sent) and len(final) > len(sent) else ""
        tail_parts: list[str] = []
        if tail_raw:
            t_emit, dlp_tail_err = await push_v1_dlp_stream_async(
                dlp_filter, tail_raw, authority=authority
            )
            if dlp_tail_err is not None:
                yield _sse_event("error", _from_openai_error(dlp_tail_err).body())
                return
            if t_emit:
                t_emit, gr_tail_err = await push_v1_guardrail_stream_async(gr_filter, t_emit)
                if gr_tail_err is not None:
                    yield _sse_event("error", _from_openai_error(gr_tail_err).body())
                    return
                if t_emit:
                    tail_parts.append(t_emit)
        f_emit, dlp_flush_err = await finish_v1_dlp_stream_async(
            dlp_filter, authority=authority
        )
        if dlp_flush_err is not None:
            yield _sse_event("error", _from_openai_error(dlp_flush_err).body())
            return
        gr_f1, gr_f1_err = await push_v1_guardrail_stream_async(gr_filter, f_emit)
        if gr_f1_err is not None:
            yield _sse_event("error", _from_openai_error(gr_f1_err).body())
            return
        if gr_f1:
            tail_parts.append(gr_f1)
        gr_f2, gr_f2_err = await finish_v1_guardrail_stream_async(gr_filter)
        if gr_f2_err is not None:
            yield _sse_event("error", _from_openai_error(gr_f2_err).body())
            return
        if gr_f2:
            tail_parts.append(gr_f2)
        tail = "".join(tail_parts)
        if tail or (open_block is None and next_index == 0):
            if open_block is None or open_block[1] != "text":
                if open_block is not None:
                    yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": open_block[0]})
                idx = next_index
                next_index += 1
                open_block = (idx, "text")
                yield _sse_event(
                    "content_block_start",
                    {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}},
                )
            if tail:
                emitted_text_parts.append(tail)
                yield _sse_event(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": open_block[0], "delta": {"type": "text_delta", "text": tail}},
                )
        if open_block is not None:
            yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": open_block[0]})
        stop_reason = "tool_use" if saw_tool_call else "end_turn"
        usage_payload = _anthropic_usage_payload(result, include_input=True)
        if on_complete_cache_payload is not None and not saw_tool_call:
            canonical_payload = {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "".join(emitted_text_parts)}],
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": usage_payload,
            }
            try:
                await on_complete_cache_payload(
                    canonical_payload,
                    v1_extract_unit_cost({"usage": getattr(result, "usage", None)}),
                )
            except Exception:
                _log.debug("failed to store streaming /v1/messages cache entry", exc_info=True)
        yield _sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": usage_payload,
            },
        )
        yield _sse_event("message_stop", {"type": "message_stop"})
    finally:
        run.leave()


def register(app) -> None:
    """Register ``POST /v1/messages`` (call BEFORE ``openai_compatible.register``)."""

    @app.post("/v1/messages")
    async def create_message(request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return AnthropicError(
                403, "missing required scope: chat:write", error_type="permission_error"
            ).response()
        from openprogram.state.store.session.files.session_lock import SessionLockTimeout

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return AnthropicError(400, "the request body is not JSON").response()
        if not isinstance(body, dict):
            return AnthropicError(400, "the request body must be a JSON object").response()

        meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        conversation_id = body.get(CONVERSATION_FIELD) or meta.get(CONVERSATION_FIELD)
        try:
            from openprogram.state.store.session.conversation_work import run_for_conversation

            req_authority = (request.scope.get("state") or {}).get("authority")
            raw_model = body.get("model")
            auto_mode = conversation_id is None and is_auto_routing_model(raw_model)
            cascade_decision = None
            cascade_headers: dict[str, str] = {}
            agent_id = ""
            resolved_conv_id = conversation_id if isinstance(conversation_id, str) else None
            if not auto_mode:
                _enforce_v1_model_policy(raw_model, req_authority)
                agent_id, resolved_conv_id = await run_for_conversation(
                    conversation_id if isinstance(conversation_id, str) else None,
                    lambda m, c: resolve_target(
                        m, c, actor=req_authority if isinstance(req_authority, dict) else None
                    ),
                    raw_model,
                    conversation_id,
                )
                _enforce_v1_model_policy(agent_id, req_authority)
            text, attachments = await asyncio.to_thread(
                lambda: anthropic_turn_parts(
                    body.get("messages"),
                    system=body.get("system"),
                    continuing=resolved_conv_id is not None,
                    workspace_id=_actor_workspace_id(req_authority),
                )
            )
            from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large

            too_large = input_too_large(text)
            if too_large:
                raise AnthropicError(400, too_large)
            text, dlp_err = await apply_v1_dlp_async(
                text,
                direction="prompt_ingress",
                authority=req_authority if isinstance(req_authority, dict) else None,
            )
            if dlp_err is not None:
                raise _from_openai_error(dlp_err)
            authority = dict(req_authority or {})
            if not authority:
                from openprogram.runtime.permissions.authority import local_owner_authority

                authority = local_owner_authority()
            authority["interaction"] = "non-interactive"
            if auto_mode:
                agent_id, cascade_decision, cascade_headers = await v1_resolve_auto_cascade_async(
                    authority=authority,
                    requested_model=str(raw_model or "auto"),
                    endpoint="/v1/messages",
                    prompt_text=text,
                    tools_count=len(body.get("tools") or []) if isinstance(body.get("tools"), list) else 0,
                    has_structured_output=False,
                    attachments_count=len(attachments or ()),
                    conversation_turns=len(body.get("messages") or []) if isinstance(body.get("messages"), list) else 1,
                )
            is_shadow = v1_is_shadow_request(request, authority)
            agent_id, route_plan, budget_headers, budget_err = await v1_resolve_routing_plan_async(
                authority,
                agent_id,
                is_shadow=is_shadow,
                sticky_key=resolved_conv_id if isinstance(resolved_conv_id, str) else None,
            )
            if budget_err is not None:
                raise _from_openai_error(budget_err)
            cascade_allow_escalation = v1_sync_cascade_budget_downgrade(
                cascade_decision, cascade_headers, agent_id, route_plan, budget_headers
            )
            is_stream = body.get("stream") is True
            cache_ctrl = request.headers.get("cache-control")
            cache_bypass, temp_val, cache_extra = v1_extract_cache_context(
                body, attachments=attachments, model=agent_id, authority=authority
            )
            cache_lookup = None
            if resolved_conv_id is None and not cache_bypass:
                cache_lookup = await lookup_v1_response_cache_async(
                    endpoint="/v1/messages",
                    model=agent_id,
                    prompt_text=text,
                    authority=authority,
                    temperature=temp_val,
                    cache_control=cache_ctrl,
                    extra_key=cache_extra,
                )
                if cache_lookup.hit and isinstance(cache_lookup.payload, dict):
                    if cascade_decision is not None:
                        await v1_record_cascade_outcome_async(
                            cascade_decision,
                            final_arm=cascade_decision.selected_arm,
                            escalated=False,
                            escalation_reason="cache_hit",
                            draft_confidence=1.0,
                            actual_cost_usd=0.0,
                            latency_ms=0.0,
                            quality_score=1.0,
                        )
                    merged_headers = {**budget_headers, **cascade_headers}
                    if is_stream:
                        replay_resp = await v1_stream_cache_replay_response(
                            "/v1/messages",
                            cache_lookup,
                            authority=authority,
                            budget_headers=merged_headers,
                        )
                        if replay_resp is not None:
                            return replay_resp
                    else:
                        hit_payload, hit_err = await v1_sanitize_cached_payload_async(
                            "/v1/messages", cache_lookup.payload, authority=authority
                        )
                        if hit_err is not None:
                            raise _from_openai_error(hit_err)
                        return JSONResponse(
                            hit_payload,
                            headers={"X-OpenProgram-Cache": cache_lookup.header_value, **merged_headers},
                        )
            reserved_tpm = 0
            session_id = resolved_conv_id or await asyncio.to_thread(
                lambda: _new_conversation(agent_id, authority=authority)
            )
            reserved_tpm, tpm_err = await v1_reserve_tpm_budget_async(
                authority,
                text,
                max_tokens_hint=body.get("max_tokens", 1024),
            )
            if tpm_err is not None:
                raise _from_openai_error(tpm_err)
            run = TurnRun(session_id)
            run.execution_id = await run_for_conversation(
                session_id,
                lambda r, a, t, auth: _start(r, a, t, auth, attachments=attachments or None),
                run,
                agent_id,
                text,
                authority,
            )
        except AnthropicError as err:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            return err.response(conversation_id if isinstance(conversation_id, str) else None)
        except OpenAIError as err:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            return _from_openai_error(err).response(
                conversation_id if isinstance(conversation_id, str) else None
            )
        except SessionLockTimeout:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            return AnthropicError(
                503,
                f"conversation {conversation_id!r} is locked; try again",
                error_type="overloaded_error",
            ).response(conversation_id if isinstance(conversation_id, str) else None)
        except Exception:  # noqa: BLE001
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            _log.exception("Anthropic-compatible /v1/messages request failed before turn started")
            return AnthropicError(
                500, "the request could not be started", error_type="api_error"
            ).response(conversation_id if isinstance(conversation_id, str) else None)

        msg_id = f"msg_{run.execution_id or uuid.uuid4().hex}"
        if body.get("stream") is not True:
            final_usage: Any = None
            try:
                resp, final_agent, final_usage, final_text, _ = await v1_execute_non_streaming_with_cascade(
                    cascade_decision=cascade_decision,
                    initial_agent_id=agent_id,
                    initial_run=run,
                    authority=authority,
                    prompt_text=text,
                    attachments=attachments or None,
                    expect_json=False,
                    make_response=lambda r_obj, ag: _anthropic_completion(
                        r_obj, ag, f"msg_{r_obj.execution_id or uuid.uuid4().hex}", authority=authority
                    ),
                    allow_escalation=cascade_allow_escalation,
                )
            finally:
                actual_tok = (
                    sum(
                        int(final_usage.get(k) or 0)
                        for k in ("input_tokens", "output_tokens")
                        if isinstance(final_usage.get(k), int) and not isinstance(final_usage.get(k), bool)
                    )
                    if isinstance(final_usage, dict)
                    else 0
                )
                await v1_settle_tpm_budget_async(authority, reserved_tpm, actual_tok)
            for hk, hv in budget_headers.items():
                resp.headers[hk] = hv
            if cache_bypass and resp.status_code == 200:
                resp.headers["X-OpenProgram-Cache"] = "BYPASS"
            if cache_lookup is not None:
                resp.headers["X-OpenProgram-Cache"] = cache_lookup.header_value
                if resp.status_code == 200 and resolved_conv_id is None:
                    try:
                        cached_body = json.loads(resp.body.decode("utf-8"))
                        if isinstance(cached_body, dict):
                            await store_v1_response_cache_async(
                                endpoint="/v1/messages",
                                model=final_agent,
                                prompt_text=text,
                                payload=cached_body,
                                authority=authority,
                                temperature=temp_val,
                                cache_control=cache_ctrl,
                                extra_key=cache_extra,
                                unit_cost_usd=v1_extract_unit_cost({"usage": final_usage}),
                            )
                    except (ValueError, UnicodeDecodeError):
                        pass
            if resp.status_code == 200 and route_plan.get("shadow_target"):
                v1_schedule_shadow_mirror(
                    authority=authority,
                    primary_model=final_agent,
                    shadow_model=str(route_plan["shadow_target"]),
                    prompt_text=text,
                    primary_text=final_text,
                    attachments=attachments or None,
                )
            return resp
        async def _store_msg_stream_cache(payload_obj: dict[str, Any], ucost: float) -> None:
            await store_v1_response_cache_async(
                endpoint="/v1/messages",
                model=agent_id,
                prompt_text=text,
                payload=payload_obj,
                authority=authority,
                temperature=temp_val,
                cache_control=cache_ctrl,
                extra_key=cache_extra,
                unit_cost_usd=ucost,
            )

        stream_headers = {
            CONVERSATION_HEADER: session_id,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **budget_headers,
            **cascade_headers,
        }
        if cache_bypass:
            stream_headers["X-OpenProgram-Cache"] = "BYPASS"
        elif cache_lookup is not None:
            stream_headers["X-OpenProgram-Cache"] = cache_lookup.header_value
        chunk_iter = _anthropic_stream(
            run,
            agent_id,
            msg_id,
            authority=authority,
            on_complete_cache_payload=(
                _store_msg_stream_cache if (cache_lookup is not None and resolved_conv_id is None) else None
            ),
        )
        if cascade_decision is not None:
            chunk_iter = v1_with_cascade_outcome_stream(
                chunk_iter, decision=cascade_decision, run=run, t0=time.monotonic()
            )
        chunk_iter = v1_with_tpm_settlement_stream(
            chunk_iter, authority=authority, reserved_tokens=reserved_tpm
        )
        return StreamingResponse(
            chunk_iter,
            media_type="text/event-stream",
            headers=stream_headers,
        )


__all__ = ["AnthropicError", "anthropic_turn_parts", "anthropic_turn_text", "register"]
