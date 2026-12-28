"""
AWS Bedrock Converse Stream API provider.

Streams responses from Bedrock models (Claude, etc.) with tool calling,
thinking/reasoning, and prompt caching support.

Mirrors amazon-bedrock.ts
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import json
import os
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

from openprogram.models.providers.catalog.models import calculate_cost
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.streams.json_parse import StreamingJsonAccumulator, parse_streaming_json
from openprogram.models.providers.streams.tool_arguments import read_tool_arguments
from openprogram.models.providers.request_hygiene.sanitize_unicode import sanitize_surrogates
from openprogram.models.providers.shared.document_delivery import (
    DOCUMENT_OMITTED,
    bedrock_document_name,
    document_allowed_for_model,
    document_delivery_mode,
)
from openprogram.models.providers.shared.media_budget import IMAGE_OMITTED
from openprogram.models.providers.shared.simple_options import (
    apply_on_payload,
    claude_sampling_refused,
    claude_supports_adaptive_thinking,
)
from openprogram.models.providers.shared.validate_modalities import validate_input_modalities

if TYPE_CHECKING:
    from openprogram.models.providers.types import (
        CacheRetention,
        Context,
        Model,
        SimpleStreamOptions,
        ThinkingLevel,
    )


def _new_usage() -> dict[str, Any]:
    return {
        "tokens_reported": False,
        "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        "total_tokens": 0,
        "cost": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0},
    }


def _supports_prompt_caching(model: "Model") -> bool:
    cost = getattr(model, "cost", None)
    if cost and (getattr(cost, "cache_read", 0) or getattr(cost, "cache_write", 0)):
        return True
    mid = model.id.lower()
    if "claude" in mid and (mid.count("-4-") or mid.count("-4.")):
        return True
    if "claude-3-7-sonnet" in mid or "claude-3-5-haiku" in mid:
        return True
    return False


def _supports_adaptive_thinking(model_id: str) -> bool:
    return claude_supports_adaptive_thinking(model_id)


def _supports_thinking_signature(model_id: str) -> bool:
    mid = model_id.lower()
    return "anthropic.claude" in mid or "anthropic/claude" in mid


def _resolve_cache_retention(cache_retention: "CacheRetention | None") -> "CacheRetention":
    from openprogram.models.providers.settings.cache_spec import with_lifetime_setting
    if not cache_retention and os.environ.get("PI_CACHE_RETENTION") == "long":
        return "long"
    return with_lifetime_setting(cache_retention)


def _normalize_tool_call_id(id_: str, _model=None, _msg=None) -> str:
    # transform_messages 用 3 参签名 (id, model, msg) 调; 这里只用 id.
    from openprogram.models.providers.shared.transform_messages import sanitize_tool_call_id
    return sanitize_tool_call_id(id_, max_len=64, strip_item_id=True)


def _map_thinking_level_to_effort(level: "ThinkingLevel | None") -> str:
    from openprogram.models.providers.settings.thinking_spec import translate_reasoning
    result = translate_reasoning("amazon-bedrock", "", level or "high")
    return result if isinstance(result, str) else "high"


def _build_output_config(response_format: Any) -> dict[str, Any]:
    import json

    schema = json.dumps(
        response_format.schema,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    definition = {"name": response_format.name, "schema": schema}
    if response_format.description is not None:
        definition["description"] = response_format.description
    return {
        "textFormat": {
            "type": "json_schema",
            "structure": {"jsonSchema": definition},
        }
    }


def stream_bedrock(
    model: "Model",
    context: "Context",
    options: dict[str, Any] | None = None,
) -> EventStream:
    """Stream responses from AWS Bedrock Converse Stream API.

    The boto3 client sends each request through the managed transport
    (``managed_client.py``): with the Bedrock API key the credential layer
    handed over as a Bearer, else signed with an access key.
    """
    opts = options or {}
    ev_stream: EventStream = EventStream()

    validate_input_modalities(model, context)

    async def _run() -> None:
        output: dict[str, Any] = {
            "role": "assistant",
            "content": [],
            "api": "bedrock-converse-stream",
            "provider": model.provider,
            "model": model.id,
            "usage": _new_usage(),
            "stop_reason": "stop",
            "timestamp": int(time.time() * 1000),
        }
        blocks: list[dict[str, Any]] = output["content"]

        region = (
            opts.get("region")
            or os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
            or "us-east-1"
        )

        cache_retention = _resolve_cache_retention(opts.get("cache_retention"))
        try:
            try:
                from ...shared.bedrock_auth import key_of
                from .managed_client import bedrock_client

                # Build/reuse the cached boto3 client off the event loop so
                # botocore service-model loading and AWS profile reads never block.
                def _acquire_bedrock_client() -> Any:
                    boto_config = _build_boto_retry_config()
                    return bedrock_client(
                        "bedrock-runtime",
                        region_name=region,
                        config=boto_config,
                        profile=opts.get("profile") or "",
                        key=key_of(opts.get("api_key")),
                    )

                client = await asyncio.to_thread(_acquire_bedrock_client)
            except ImportError as exc:
                raise ImportError("The optional Bedrock provider is unavailable in this runtime.") from exc
            messages = _convert_messages_bedrock(context, model, cache_retention)
            system_blocks = _build_system_prompt_bedrock(context.system_prompt, model, cache_retention)
            inference_config: dict[str, Any] = {}
            if opts.get("max_tokens"):
                inference_config["maxTokens"] = opts["max_tokens"]
            if opts.get("stop"):
                inference_config["stopSequences"] = list(opts["stop"])

            tool_config = _convert_tool_config_bedrock(
                getattr(context, "tools", None),
                opts.get("tool_choice"),
                model,
                cache_retention=cache_retention,
            )
            add_fields = _build_additional_model_request_fields(model, opts)
            if (
                isinstance(add_fields, dict)
                and isinstance(add_fields.get("thinking"), dict)
                and add_fields["thinking"].get("type") == "enabled"
            ):
                b_tok = int(add_fields["thinking"].get("budget_tokens") or 0)
                cur_max = int(inference_config.get("maxTokens") or model.max_tokens or 4096)
                if b_tok > 0 and cur_max <= b_tok:
                    from openprogram.models.providers.shared.simple_options import fit_thinking_budget_and_max_tokens

                    eff_max, eff_budget = fit_thinking_budget_and_max_tokens(
                        cur_max, model.max_tokens or cur_max, b_tok
                    )
                    if inference_config.get("maxTokens") is not None or eff_max != cur_max:
                        inference_config["maxTokens"] = eff_max
                    if eff_budget > 0:
                        add_fields["thinking"]["budget_tokens"] = eff_budget
                    else:
                        add_fields = None

            thinking_active = isinstance(add_fields, dict) and "thinking" in add_fields
            if (
                opts.get("temperature") is not None
                and not thinking_active
                and not claude_sampling_refused(model.id)
            ):
                inference_config["temperature"] = opts["temperature"]

            request: dict[str, Any] = {
                "modelId": model.id,
                "messages": messages,
                "inferenceConfig": inference_config,
            }
            if system_blocks:
                request["system"] = system_blocks
            if tool_config:
                request["toolConfig"] = tool_config
            if add_fields:
                request["additionalModelRequestFields"] = add_fields
            if opts.get("response_format") is not None:
                request["outputConfig"] = _build_output_config(opts["response_format"])
            guardrail_raw = opts.get("guardrail_config") or opts.get("guardrailConfig")
            if isinstance(guardrail_raw, dict) and guardrail_raw:
                gid = str(
                    guardrail_raw.get("guardrailIdentifier") or guardrail_raw.get("guardrail_identifier") or ""
                ).strip()
                gver = str(
                    guardrail_raw.get("guardrailVersion") or guardrail_raw.get("guardrail_version") or ""
                ).strip()
                if gid and gver:
                    gcfg: dict[str, Any] = {"guardrailIdentifier": gid, "guardrailVersion": gver}
                    trace_val = guardrail_raw.get("trace")
                    if trace_val is not None:
                        t_clean = str(trace_val).strip().lower()
                        if t_clean not in {"enabled", "disabled", "enabled_full"}:
                            raise ValueError(f"invalid Bedrock guardrail trace mode: {trace_val!r}")
                        gcfg["trace"] = t_clean
                    spm = guardrail_raw.get("streamProcessingMode") or guardrail_raw.get("stream_processing_mode")
                    if spm is not None:
                        s_clean = str(spm).strip().lower()
                        if s_clean not in {"sync", "async"}:
                            raise ValueError(f"invalid Bedrock streamProcessingMode: {spm!r}")
                        gcfg["streamProcessingMode"] = s_clean
                    request["guardrailConfig"] = gcfg
            perf_raw = opts.get("performance_config") or opts.get("performanceConfig")
            lat_val = (
                perf_raw.get("latency")
                if isinstance(perf_raw, dict) and perf_raw.get("latency") is not None
                else opts.get("latency")
            )
            if lat_val is not None and str(lat_val).strip():
                l_clean = str(lat_val).strip().lower()
                if l_clean not in {"standard", "optimized"}:
                    raise ValueError(f"invalid Bedrock performanceConfig latency: {lat_val!r}")
                request["performanceConfig"] = {"latency": l_clean}

            if opts.get("on_payload"):
                request = await apply_on_payload(opts["on_payload"], request, model)
            from ...recording.capture import BEDROCK, capture_request
            capture_request(model, request, wire=BEDROCK)

            _sig = opts.get("signal")
            tool_accums: dict[int, StreamingJsonAccumulator] = {}
            ended = False
            async with contextlib.aclosing(_converse_events(client, request)) as items:
                async for item in items:
                    # Caller cancel (Stop button) — polled per event; raising
                    # closes the boto3 event stream.
                    if _sig is not None and callable(getattr(_sig, "is_set", None)) and _sig.is_set():
                        from openprogram.models.providers.failures.errors import StreamAborted
                        raise StreamAborted("stream cancelled by caller signal")
                    if "messageStart" in item:
                        ev_stream.push({"type": "start", "partial": output})
                    elif "contentBlockStart" in item:
                        _handle_block_start_bedrock(item["contentBlockStart"], blocks, output, ev_stream, tool_accums)
                    elif "contentBlockDelta" in item:
                        _handle_block_delta_bedrock(item["contentBlockDelta"], blocks, output, ev_stream, tool_accums)
                    elif "contentBlockStop" in item:
                        _handle_block_stop_bedrock(item["contentBlockStop"], blocks, output, ev_stream, tool_accums)
                    elif "messageStop" in item:
                        ended = True
                        output["stop_reason"] = _map_stop_reason_bedrock(item["messageStop"].get("stopReason"))
                    elif "metadata" in item:
                        _handle_metadata_bedrock(item["metadata"], model, output)
                    elif "internalServerException" in item:
                        raise RuntimeError(f"Internal server error: {item['internalServerException'].get('message', '')}")
                    elif "modelStreamErrorException" in item:
                        raise RuntimeError(f"Model stream error: {item['modelStreamErrorException'].get('message', '')}")
                    elif "validationException" in item:
                        raise RuntimeError(f"Validation error: {item['validationException'].get('message', '')}")
                    elif "throttlingException" in item:
                        raise RuntimeError(f"Throttling error: {item['throttlingException'].get('message', '')}")
                    elif "serviceUnavailableException" in item:
                        raise RuntimeError(f"Service unavailable: {item['serviceUnavailableException'].get('message', '')}")

            if not ended:
                from openprogram.models.providers.streams.stream_retry import StreamTruncated
                raise StreamTruncated("Bedrock stream ended before messageStop", provider=model.provider)

            for open_idx in [b["index"] for b in blocks if isinstance(b, dict) and "index" in b]:
                _handle_block_stop_bedrock(
                    {"contentBlockIndex": open_idx}, blocks, output, ev_stream, tool_accums
                )

            output["stop_reason"] = output.get("stop_reason", "stop")
            if output["stop_reason"] in ("error", "aborted"):
                raise RuntimeError("stream ended with error stop_reason")

            ev_stream.push({"type": "done", "reason": output["stop_reason"], "message": output})
            ev_stream.end(output)

        except Exception as exc:
            for block in blocks:
                block.pop("index", None)
                block.pop("partial_json", None)
            # User cancel — finalize as "aborted" (anthropic's cancel
            # semantics), preserving whatever content already streamed.
            _sig_ = opts.get("signal")
            if _sig_ is not None and callable(getattr(_sig_, "is_set", None)) and _sig_.is_set():
                output["stop_reason"] = "aborted"
                output["error_message"] = str(exc)
                ev_stream.push({"type": "error", "reason": "aborted", "error": output})
                ev_stream.end(output)
                return
            output["stop_reason"] = "error"
            output["error_message"] = str(exc)
            # ev_stream.fail() — see openai-codex / openai_responses for
            # the rationale (push-error + end pattern lets agent_loop
            # think the stream succeeded and busy-loop on retry).
            ev_stream.fail(exc)

    # Owned by the stream: closing it (a steer, a stop, the idle bound)
    # cancels the request instead of leaving it to wait on the socket.
    ev_stream.attach_producer(asyncio.ensure_future(_run()))
    return ev_stream


async def _converse_events(client: Any, request: dict[str, Any]):
    """Yield the ``ConverseStream`` events of ``request``, read on a thread of their own.

    boto3 is synchronous: its request and each event-stream read block. Run
    on the event loop, one stalled read froze every session in the process
    until botocore's own read timeout, and neither the stream idle bound nor
    a cancel could act. Here the request and the reads run on a daemon
    thread that hands each event to the loop, so the loop only awaits.
    Closing this generator (the bound, a stop, a steer) releases the event
    stream and a read still in flight (:func:`_release`); whatever the
    thread ends with afterwards is dropped.
    """
    from .managed_client import converse_stream

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    closed = threading.Event()
    opened: dict[str, Any] = {}

    def deliver(kind: str, value: Any) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, value))
        except RuntimeError:  # the loop is gone; nobody is reading
            closed.set()

    def read() -> None:
        try:
            stream = converse_stream(client, request)["stream"]
            opened["stream"] = stream
            if closed.is_set():
                stream.close()
                return
            for item in stream:
                if closed.is_set():
                    return
                deliver("item", item)
            deliver("end", None)
        except BaseException as exc:  # noqa: BLE001 -- handed to the loop
            if not closed.is_set():
                deliver("error", exc)

    # the thread runs in this context, so the managed transport's network
    # timing reaches the try's trace and the rest of what the call carries goes along
    context = contextvars.copy_context()
    threading.Thread(target=context.run, args=(read,), name="bedrock-converse-stream", daemon=True).start()
    try:
        while True:
            kind, value = await queue.get()
            if kind == "item":
                yield value
            elif kind == "end":
                # Read to its end: the connection is back in the pool, and
                # may already carry another request.
                opened.clear()
                return
            else:
                raise _with_status(value)
    finally:
        closed.set()
        stream = opened.get("stream")
        if stream is not None:
            _release(stream)


# The status the service model gives each exception an open stream can carry.
# ``modelStreamErrorException`` (424) is left out: it is a failure of the model,
# which a 4xx status would classify as an invalid request.
_STREAM_EXCEPTION_STATUS = {
    "internalServerException": 500,
    "serviceUnavailableException": 503,
    "throttlingException": 429,
    "validationException": 400,
}


def _with_status(exc: BaseException) -> BaseException:
    """``exc`` with the HTTP status and ``Retry-After`` of the reply it reports.

    botocore keeps both in the ``response`` dict of its ``ClientError``;
    credential failover and the failure taxonomy read them as attributes, and
    are the ones that retry a throttled or failed request. An exception
    inside an open stream (``EventStreamError``) has no status of its own, so
    its type decides it.
    """
    from botocore.exceptions import EventStreamError

    response = getattr(exc, "response", None)
    metadata = (response.get("ResponseMetadata") if isinstance(response, dict) else None) or {}
    status = metadata.get("HTTPStatusCode")
    if isinstance(exc, EventStreamError):
        status = _STREAM_EXCEPTION_STATUS.get(exc.response.get("Error", {}).get("Code", ""))
    if isinstance(status, int) and status >= 400:
        from openprogram.models.providers.failures.errors import parse_retry_after

        exc.http_status = status  # type: ignore[attr-defined]
        exc.retry_after_s = parse_retry_after(metadata.get("HTTPHeaders"))  # type: ignore[attr-defined]
    return exc


def _release(stream: Any) -> None:
    """Close a botocore event stream without blocking the event loop.

    ``close()`` waits for the buffered reader a stalled read holds, so it
    runs on its own thread; shutting the socket down first ends that read at
    once instead of at botocore's read timeout.
    """
    abort = getattr(getattr(stream, "_raw_stream", None), "abort", None)  # managed_client._Body
    if abort is not None:
        abort()

    def close() -> None:
        with contextlib.suppress(Exception):
            stream.close()

    threading.Thread(target=close, name="bedrock-converse-stream-close", daemon=True).start()


def _build_boto_retry_config():
    from botocore.config import Config as _BotoConfig

    # Disable SDK-internal retries by default (total_max_attempts=1) so
    # credential_failover and Resend see each failure once without multiplying
    # backoff delays; still overridable via OPENPROGRAM_BEDROCK_MAX_RETRIES.
    boto_max_retries = max(0, int(os.environ.get("OPENPROGRAM_BEDROCK_MAX_RETRIES", "0")))
    from ...streaming.budget import provider_retry_attempts

    boto_total_attempts = (
        1 if boto_max_retries == 0 else provider_retry_attempts(boto_max_retries + 1)
    )
    return _BotoConfig(
        retries={"total_max_attempts": boto_total_attempts, "mode": "standard"},
    )


# Anthropic's smallest extended-thinking budget.
_MIN_THINKING_BUDGET = 1024


def stream_simple_bedrock(
    model: "Model",
    context: "Context",
    options: "SimpleStreamOptions | None" = None,
) -> EventStream:
    """Simple interface for Bedrock streaming."""
    from openprogram.models.providers.shared.simple_options import build_base_options, clamp_reasoning

    base = build_base_options(model, options)
    base_dict = base.model_dump() if hasattr(base, "model_dump") else dict(base)
    if base.response_format is not None:
        base_dict["response_format"] = base.response_format
    from openprogram.models.providers.types import is_reasoning_enabled

    reasoning = getattr(options, "reasoning", None) if options else None

    if not is_reasoning_enabled(reasoning):
        base_dict.pop("reasoning", None)
        return stream_bedrock(model, context, base_dict)

    model_id = model.id
    if "anthropic.claude" in model_id or "anthropic/claude" in model_id:
        if _supports_adaptive_thinking(model_id):
            return stream_bedrock(model, context, {**base_dict, "reasoning": reasoning})

        from openprogram.models.providers.shared.simple_options import (
            DEFAULT_THINKING_BUDGETS,
            MIN_OUTPUT_TOKENS,
        )

        level_key = clamp_reasoning(reasoning) or "low"
        budgets = dict(getattr(options, "thinking_budgets", None) or {})
        max_tokens = int(base_dict.get("max_tokens", 0) or model.max_tokens or 4096)
        requested_budget = int(budgets.get(level_key, DEFAULT_THINKING_BUDGETS.get(level_key, 2048)) or 0)
        if requested_budget <= 0:
            return stream_bedrock(model, context, {**base_dict, "max_tokens": max_tokens})
        # The output limit was resolved to fit the context window
        # (runtime/context/compaction/request.py) and thinking is spent
        # inside it, so thinking never raises the limit: a budget the limit
        # cannot hold shrinks to leave room for the answer, and when too
        # little is left to think with, the request is refused.
        budget = requested_budget
        if budget >= max_tokens:
            budget = max_tokens - MIN_OUTPUT_TOKENS
            if budget < _MIN_THINKING_BUDGET:
                raise ValueError(
                    f"Output token limit of {max_tokens} leaves no room for the "
                    f"{level_key} thinking budget of {requested_budget} tokens"
                )
        budgets[level_key] = budget
        return stream_bedrock(model, context, {
            **base_dict,
            "max_tokens": max_tokens,
            "reasoning": reasoning,
            "thinking_budgets": budgets,
        })

    return stream_bedrock(model, context, {**base_dict, "reasoning": reasoning})


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _convert_messages_bedrock(
    context: "Context",
    model: "Model",
    cache_retention: "CacheRetention",
) -> list[dict[str, Any]]:
    from openprogram.models.providers.shared.transform_messages import transform_segment
    from openprogram.models.providers.shared.wire_history import WireForm, model_key, wire_items

    cache_point: dict[str, Any] | None = None
    if cache_retention != "none" and _supports_prompt_caching(model):
        cache_point = {"type": "default", **({"ttl": "ONE_HOUR"} if cache_retention == "long" else {})}

    # The messages before the open step are the ones earlier requests were
    # given; the breakpoint below moves with every step and goes on the last,
    # which is written for this request.
    doc_mode = document_delivery_mode()
    result = wire_items(context.messages, WireForm(
        key=("bedrock", model_key(model), json.dumps(cache_point), doc_mode),
        transform=lambda messages: transform_segment(messages, model, _normalize_tool_call_id),
        convert=lambda messages, _before: _converse_messages(messages, model, cache_point),
        opens=lambda message: message["role"] == "assistant",
    ))

    # Add cache point to last user message for supported models
    if cache_point is not None and result and result[-1].get("role") == "user":
        content = result[-1]["content"]
        if "cachePoint" not in content[-1]:
            content.append({"cachePoint": cache_point})

    return result


def _converse_messages(
    transformed: list[Any], model: "Model", cache_point: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Transformed messages as Converse writes them."""
    result: list[dict[str, Any]] = []
    accepts_image = "image" in (getattr(model, "input", None) or ["text"])
    i = 0
    while i < len(transformed):
        msg = transformed[i]
        role = getattr(msg, "role", None)

        if role == "user":
            content_val = msg.content
            if isinstance(content_val, str):
                bedrock_content = [{"text": sanitize_surrogates(content_val)}] if content_val.strip() else []
            else:
                bedrock_content = []
                for c in content_val:
                    c_type = getattr(c, "type", None)
                    if c_type == "text":
                        if (c.text or "").strip():
                            bedrock_content.append({"text": sanitize_surrogates(c.text)})
                            if cache_point is not None and getattr(c, "cache_boundary", False):
                                bedrock_content.append({"cachePoint": dict(cache_point)})
                    elif c_type == "image":
                        if accepts_image:
                            bedrock_content.append({"image": _create_image_block_bedrock(c.mime_type, c.data)})
                        else:
                            bedrock_content.append({"text": IMAGE_OMITTED})
                    elif c_type == "document":
                        if document_allowed_for_model(c, model):
                            bedrock_content.append({"document": _create_document_block_bedrock(c)})
                        else:
                            bedrock_content.append({"text": DOCUMENT_OMITTED})
            if bedrock_content:
                result.append({"role": "user", "content": bedrock_content})

        elif role == "assistant":
            content_blocks: list[dict[str, Any]] = []
            for c in msg.content:
                c_type = getattr(c, "type", None)
                if c_type == "text":
                    txt = getattr(c, "text", "") or ""
                    if not txt.strip():
                        continue
                    content_blocks.append({"text": sanitize_surrogates(txt)})
                elif c_type == "toolCall":
                    content_blocks.append({
                        "toolUse": {
                            "toolUseId": c.id,
                            "name": c.name,
                            "input": getattr(c, "arguments", {}) or {},
                        }
                    })
                elif c_type == "thinking":
                    sig = str(getattr(c, "thinking_signature", None) or "").strip()
                    if getattr(c, "redacted", False):
                        continue
                    thinking = getattr(c, "thinking", "") or ""
                    if not thinking.strip():
                        continue
                    if _supports_thinking_signature(model.id):
                        if sig:
                            content_blocks.append({
                                "reasoningContent": {
                                    "reasoningText": {
                                        "text": sanitize_surrogates(thinking),
                                        "signature": sig,
                                    }
                                }
                            })
                        else:
                            content_blocks.append({
                                "text": f"<thought>\n{sanitize_surrogates(thinking)}\n</thought>"
                            })
                    else:
                        content_blocks.append({
                            "reasoningContent": {
                                "reasoningText": {"text": sanitize_surrogates(thinking)}
                            }
                        })
            if content_blocks:
                result.append({"role": "assistant", "content": content_blocks})

        elif role == "toolResult":
            tool_results: list[dict[str, Any]] = []

            def _make_tool_result(tr_msg: Any) -> dict[str, Any]:
                content_items: list[dict[str, Any]] = []
                for c in tr_msg.content:
                    c_type = getattr(c, "type", None)
                    if c_type == "image":
                        if accepts_image:
                            content_items.append({"image": _create_image_block_bedrock(c.mime_type, c.data)})
                        else:
                            content_items.append({"text": IMAGE_OMITTED})
                    elif c_type == "text":
                        content_items.append({"text": sanitize_surrogates(getattr(c, "text", "") or "")})
                if not content_items:
                    content_items.append({"text": "(empty)"})
                return {
                    "toolResult": {
                        "toolUseId": tr_msg.tool_call_id,
                        "content": content_items,
                        "status": "error" if tr_msg.is_error else "success",
                    }
                }

            tool_results.append(_make_tool_result(msg))
            j = i + 1
            while j < len(transformed) and getattr(transformed[j], "role", None) == "toolResult":
                tool_results.append(_make_tool_result(transformed[j]))
                j += 1
            # The instructions those calls brought along go after the
            # results, in the same user message (``tool_attachments``).
            from openprogram.models.providers.shared.tool_attachments import AttachmentMessage
            while j < len(transformed) and isinstance(transformed[j], AttachmentMessage):
                tool_results.extend({"text": sanitize_surrogates(c.text)}
                                    for c in transformed[j].content
                                    if getattr(c, "type", None) == "text" and c.text.strip())
                j += 1
            i = j - 1
            result.append({"role": "user", "content": tool_results})

        i += 1

    return _merge_adjacent_user_messages_bedrock(result)


def _merge_adjacent_user_messages_bedrock(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive user turns so Bedrock Converse roles strictly alternate."""
    merged: list[dict[str, Any]] = []
    for msg in messages:
        if merged and merged[-1].get("role") == "user" and msg.get("role") == "user":
            merged[-1] = {**merged[-1], "content": [*merged[-1]["content"], *msg["content"]]}
        else:
            merged.append(msg)
    return merged


def _build_system_prompt_bedrock(
    system_prompt: str | None,
    model: "Model",
    cache_retention: "CacheRetention",
) -> list[dict[str, Any]] | None:
    if not system_prompt:
        return None
    blocks: list[dict[str, Any]] = [{"text": sanitize_surrogates(system_prompt)}]
    if cache_retention != "none" and _supports_prompt_caching(model):
        cache_point: dict[str, Any] = {"type": "default"}
        if cache_retention == "long":
            cache_point["ttl"] = "ONE_HOUR"
        blocks.append({"cachePoint": cache_point})
    return blocks


def _create_image_block_bedrock(mime_type: str, data: str | bytes) -> dict[str, Any]:
    fmt_map = {
        "image/jpeg": "jpeg", "image/jpg": "jpeg",
        "image/png": "png", "image/gif": "gif",
        "image/webp": "webp",
    }
    fmt = fmt_map.get(mime_type.lower(), "jpeg")
    raw_bytes = data if isinstance(data, (bytes, bytearray)) else base64.b64decode(data)
    return {"format": fmt, "source": {"bytes": bytes(raw_bytes)}}


def _create_document_block_bedrock(block: Any) -> dict[str, Any]:
    data = getattr(block, "data", "")
    raw_bytes = data if isinstance(data, (bytes, bytearray)) else base64.b64decode(data)
    name = bedrock_document_name(getattr(block, "filename", None) or getattr(block, "title", None))
    return {"format": "pdf", "name": name, "source": {"bytes": bytes(raw_bytes)}}


def _convert_tool_config_bedrock(
    tools: list | None,
    tool_choice: Any,
    model: "Model | None" = None,
    *,
    cache_retention: "CacheRetention" = "short",
) -> dict[str, Any] | None:
    if not tools or tool_choice == "none":
        return None
    # Route through the unified dialect layer for a uniform call site.
    # Bedrock resolves to passthrough today (it's not in the strict
    # family); when Bedrock-hosted Claude strict is wanted, it's a
    # one-line change in ``schema.dialect_for`` rather than here.
    from openprogram.models.providers.schema import normalize_for
    api = getattr(model, "api", None)
    mid = getattr(model, "id", None)
    bedrock_tools: list[dict[str, Any]] = [
        {
            "toolSpec": {
                "name": t.name,
                "description": t.description,
                "inputSchema": {"json": normalize_for(api, t.parameters, mid)},
            }
        }
        for t in tools
    ]
    if cache_retention != "none" and model is not None and _supports_prompt_caching(model) and bedrock_tools:
        cache_point: dict[str, Any] = {"type": "default"}
        if cache_retention == "long":
            cache_point["ttl"] = "ONE_HOUR"
        bedrock_tools.append({"cachePoint": cache_point})
    config: dict[str, Any] = {"tools": bedrock_tools}
    if tool_choice == "auto" or tool_choice is None:
        config["toolChoice"] = {"auto": {}}
    elif tool_choice in ("any", "required"):
        config["toolChoice"] = {"any": {}}
    elif isinstance(tool_choice, dict) and tool_choice.get("type") in ("tool", "function"):
        name = tool_choice.get("name") or (tool_choice.get("function") or {}).get("name")
        if name:
            config["toolChoice"] = {"tool": {"name": name}}
    return config


def _build_additional_model_request_fields(
    model: "Model",
    opts: dict[str, Any],
) -> dict[str, Any] | None:
    from openprogram.models.providers.types import is_reasoning_enabled

    reasoning = opts.get("reasoning")
    if not is_reasoning_enabled(reasoning):
        return None
    model_id = model.id
    if "anthropic.claude" not in model_id and "anthropic/claude" not in model_id:
        return None

    if _supports_adaptive_thinking(model_id):
        effort = _map_thinking_level_to_effort(reasoning)
        return {"thinking": {"type": "adaptive", "effort": effort}}
    else:
        from openprogram.models.providers.shared.simple_options import (
            DEFAULT_THINKING_BUDGETS,
            clamp_reasoning,
            fit_thinking_budget_and_max_tokens,
        )

        budgets = opts.get("thinking_budgets") or {}
        max_t = opts.get("max_tokens", 0) or model.max_tokens or 4096
        level_key = clamp_reasoning(reasoning) or "low"
        raw_budget = int(budgets.get(level_key, DEFAULT_THINKING_BUDGETS.get(level_key, 2048)) or 0)
        _eff_max, final_budget = fit_thinking_budget_and_max_tokens(max_t, model.max_tokens or max_t, raw_budget)
        if final_budget <= 0:
            return None
        return {"thinking": {"type": "enabled", "budget_tokens": final_budget}}


def _handle_block_start_bedrock(
    event: dict[str, Any],
    blocks: list[dict[str, Any]],
    output: dict[str, Any],
    ev_stream: EventStream,
    tool_accums: dict[int, StreamingJsonAccumulator] | None = None,
) -> None:
    index = event.get("contentBlockIndex", 0)
    start = event.get("start", {})
    if start.get("toolUse"):
        block = {
            "type": "toolCall",
            "id": start["toolUse"].get("toolUseId", ""),
            "name": start["toolUse"].get("name", ""),
            "arguments": {},
            "partial_json": "",
            "index": index,
        }
        if tool_accums is not None:
            tool_accums[id(block)] = StreamingJsonAccumulator()
        output["content"].append(block)
        ev_stream.push({"type": "toolcall_start", "content_index": len(blocks) - 1, "partial": output})


def _handle_block_delta_bedrock(
    event: dict[str, Any],
    blocks: list[dict[str, Any]],
    output: dict[str, Any],
    ev_stream: EventStream,
    tool_accums: dict[int, StreamingJsonAccumulator] | None = None,
) -> None:
    content_block_index = event.get("contentBlockIndex", 0)
    delta = event.get("delta", {})

    idx = next((i for i, b in enumerate(blocks) if b.get("index") == content_block_index), -1)
    block = blocks[idx] if idx >= 0 else None

    if "text" in delta and delta["text"] is not None:
        if block is None:
            new_block: dict[str, Any] = {"type": "text", "text": "", "index": content_block_index}
            output["content"].append(new_block)
            idx = len(blocks) - 1
            block = blocks[idx]
            ev_stream.push({"type": "text_start", "content_index": idx, "partial": output})
        if block and block.get("type") == "text":
            block["text"] = block.get("text", "") + delta["text"]
            ev_stream.push({"type": "text_delta", "content_index": idx, "delta": delta["text"], "partial": output})

    elif delta.get("toolUse") and block and block.get("type") == "toolCall":
        chunk = delta["toolUse"].get("input") or ""
        acc = tool_accums.get(id(block)) if tool_accums is not None else None
        if acc is not None:
            parsed_delta = acc.feed(chunk)
        else:
            block["partial_json"] = (block.get("partial_json") or "") + chunk
            parsed_delta = parse_streaming_json(block["partial_json"])
        if isinstance(parsed_delta, dict):
            block["arguments"] = parsed_delta
        ev_stream.push({"type": "toolcall_delta", "content_index": idx, "delta": delta["toolUse"].get("input", ""), "partial": output})

    elif delta.get("reasoningContent"):
        if block is None:
            new_block = {"type": "thinking", "thinking": "", "thinking_signature": "", "index": content_block_index}
            output["content"].append(new_block)
            idx = len(blocks) - 1
            block = blocks[idx]
            ev_stream.push({"type": "thinking_start", "content_index": idx, "partial": output})
        if block and block.get("type") == "thinking":
            rc = delta["reasoningContent"]
            if rc.get("text"):
                block["thinking"] = block.get("thinking", "") + rc["text"]
                ev_stream.push({"type": "thinking_delta", "content_index": idx, "delta": rc["text"], "partial": output})
            if rc.get("signature"):
                block["thinking_signature"] = (block.get("thinking_signature") or "") + rc["signature"]


def _handle_block_stop_bedrock(
    event: dict[str, Any],
    blocks: list[dict[str, Any]],
    output: dict[str, Any],
    ev_stream: EventStream,
    tool_accums: dict[int, StreamingJsonAccumulator] | None = None,
) -> None:
    content_block_index = event.get("contentBlockIndex", 0)
    idx = next((i for i, b in enumerate(blocks) if b.get("index") == content_block_index), -1)
    if idx < 0:
        return
    block = blocks[idx]
    block.pop("index", None)

    btype = block.get("type")
    if btype == "text":
        ev_stream.push({"type": "text_end", "content_index": idx, "content": block.get("text", ""), "partial": output})
    elif btype == "thinking":
        ev_stream.push({"type": "thinking_end", "content_index": idx, "content": block.get("thinking", ""), "partial": output})
    elif btype == "toolCall":
        acc = tool_accums.pop(id(block), None) if tool_accums is not None else None
        block.update(read_tool_arguments(acc.raw_text if acc is not None else block.get("partial_json")).fields())
        block.pop("partial_json", None)
        ev_stream.push({"type": "toolcall_end", "content_index": idx, "tool_call": block, "partial": output})


def _handle_metadata_bedrock(
    event: dict[str, Any],
    model: "Model",
    output: dict[str, Any],
) -> None:
    usage = event.get("usage", {})
    if usage:
        output["usage"]["tokens_reported"] = all(usage.get(key) is not None for key in ("inputTokens", "outputTokens"))
        output["usage"]["input"] = usage.get("inputTokens", 0) or 0
        output["usage"]["output"] = usage.get("outputTokens", 0) or 0
        output["usage"]["cache_read"] = usage.get("cacheReadInputTokens", 0) or 0
        output["usage"]["cache_write"] = usage.get("cacheWriteInputTokens", 0) or 0
        total = (
            usage.get("totalTokens", 0)
            or (
                output["usage"]["input"]
                + output["usage"]["output"]
                + output["usage"]["cache_read"]
                + output["usage"]["cache_write"]
            )
        )
        output["usage"]["total_tokens"] = total
        calculate_cost(model, output["usage"])


def _map_stop_reason_bedrock(reason: str | None) -> str:
    mapping = {
        "end_turn": "stop",
        "tool_use": "toolUse",
        "max_tokens": "length",
        "stop_sequence": "stop",
        "guardrail_intervened": "error",
        "content_filtered": "error",
    }
    return mapping.get(reason or "", "stop")
