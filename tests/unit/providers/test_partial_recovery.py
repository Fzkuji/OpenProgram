"""Unit tests for opt-in mid-stream partial-output continuation recovery.

Covers ``partial_recovery`` helpers plus Anthropic, OpenAI Responses, and OpenAI
Chat Completions adapters:
- Default OFF preserves existing failure semantics (zero unexpected retries).
- Opt-in (``OPENPROGRAM_PARTIAL_RECOVERY=1`` or ``partial_recovery=True``)
  cleanly resumes after mid-stream disconnect with substantial partial text
  and zero tool calls, with no duplicate ``EventStart``, bounded
  ``max_continuations``, and exact accumulated usage.
- Refuses continuation when tool calls started, on permanent failures, or on
  caller cancellation.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.models.providers.adapters.anthropic import anthropic as anthropic_mod
from openprogram.models.providers.adapters.openai_completions import openai_completions as completions_mod
from openprogram.models.providers.adapters.openai_responses import openai_responses as responses_mod
from openprogram.models.providers.failures.errors import ExecInterrupt, StreamAborted
from openprogram.models.providers.streams.partial_recovery import (
    accumulate_usage,
    extract_continuable_text,
    is_recoverable_partial_failure,
    partial_recovery_enabled,
)
from openprogram.models.providers.streams.stream_retry import ReportedStreamError, StreamTruncated
from openprogram.models.providers.types import (
    Context,
    Model,
    ModelCost,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    Usage,
    UserMessage,
)


def _model(api: str, provider: str, model_id: str) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api=api,
        provider=provider,
        base_url="https://api.example.invalid/v1",
        reasoning=False,
        cost=ModelCost(input=2.0, output=4.0, cache_read=0.2, cache_write=0.5, source="configured"),
    )


def _context() -> Context:
    return Context(
        system_prompt="You are a concise assistant.",
        messages=[UserMessage(role="user", content="Write a two-part summary.", timestamp=0)],
    )


# ---------------------------------------------------------------------------
# Pure helper tests
# ---------------------------------------------------------------------------

def test_partial_recovery_enabled_defaults_off_and_respects_overrides(monkeypatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_PARTIAL_RECOVERY", raising=False)
    assert partial_recovery_enabled() is False
    assert partial_recovery_enabled({"partial_recovery": True}) is True

    monkeypatch.setenv("OPENPROGRAM_PARTIAL_RECOVERY", "1")
    assert partial_recovery_enabled() is True
    assert partial_recovery_enabled({"partial_recovery": False}) is False


def test_is_recoverable_partial_failure_classification() -> None:
    assert is_recoverable_partial_failure(StreamTruncated("eof")) is True
    assert is_recoverable_partial_failure(ConnectionResetError("peer reset")) is True
    assert is_recoverable_partial_failure(TimeoutError("read timed out")) is True

    # Server-reported HTTP/stream faults belong to resend / credential_failover, never partial continuation.
    assert is_recoverable_partial_failure(ReportedStreamError("overloaded", 529)) is False
    assert is_recoverable_partial_failure(ReportedStreamError("server error", 503)) is False
    assert is_recoverable_partial_failure(ReportedStreamError("rate limited", 429)) is False
    assert is_recoverable_partial_failure(ExecInterrupt("cancelled")) is False
    assert is_recoverable_partial_failure(StreamAborted("aborted")) is False
    assert is_recoverable_partial_failure(ReportedStreamError("unauthorized", 401)) is False
    assert is_recoverable_partial_failure(ReportedStreamError("invalid request", 400)) is False


def test_extract_continuable_text_checks_length_and_tool_calls() -> None:
    assert extract_continuable_text([TextContent(text="short")]) is None
    assert extract_continuable_text([TextContent(text="This is substantial partial text.")]) == (
        "This is substantial partial text."
    )
    assert extract_continuable_text([
        TextContent(text="Substantial text before tool call."),
        ToolCall(id="tc1", name="read", arguments={"file_path": "/a"}),
    ]) is None
    assert extract_continuable_text([
        {"type": "text", "text": "Substantial dict text."},
        {"type": "toolCall", "id": "tc1", "name": "read", "arguments": {}},
    ]) is None


def test_accumulate_usage_sums_all_buckets() -> None:
    u1 = Usage(input=100, output=40, cache_read=20, cache_write=10, total_tokens=170, tokens_reported=True)
    u2 = Usage(input=150, output=60, cache_read=30, cache_write=0, total_tokens=240, tokens_reported=True)
    merged = accumulate_usage(u1, u2)
    assert merged.input == 250
    assert merged.output == 100
    assert merged.cache_read == 50
    assert merged.cache_write == 10
    assert merged.total_tokens == 410
    assert merged.tokens_reported is True


# ---------------------------------------------------------------------------
# Anthropic adapter
# ---------------------------------------------------------------------------

class _FakeAnthropicStream:
    def __init__(self, events: list[Any], *, fail_exc: Exception | None = None, final_msg: Any = None) -> None:
        self._events = events
        self._fail_exc = fail_exc
        self._final_msg = final_msg
        self.response = SimpleNamespace(headers={})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def __aiter__(self):
        for ev in self._events:
            yield ev
        if self._fail_exc is not None:
            raise self._fail_exc

    async def get_final_message(self):
        if self._final_msg is None:
            raise RuntimeError("no final message")
        return self._final_msg


def _ant_events(
    text: str,
    *,
    input_tokens: int,
    output_tokens: int,
    complete: bool,
    with_tool: bool = False,
) -> tuple[list[Any], Any]:
    evs: list[Any] = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(
                usage=SimpleNamespace(
                    input_tokens=input_tokens,
                    output_tokens=0,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                )
            ),
        ),
        SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="text")),
        SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="text_delta", text=text)),
    ]
    if with_tool:
        evs.append(
            SimpleNamespace(
                type="content_block_start",
                index=1,
                content_block=SimpleNamespace(type="tool_use", id="tu_1", name="read", input={}),
            )
        )
    if complete:
        evs.extend([
            SimpleNamespace(type="content_block_stop", index=0),
            SimpleNamespace(
                type="message_delta",
                delta=SimpleNamespace(stop_reason="end_turn"),
                usage=SimpleNamespace(output_tokens=output_tokens),
            ),
            SimpleNamespace(type="message_stop"),
        ])
    final_msg = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
        stop_reason="end_turn" if complete else None,
        content=[SimpleNamespace(type="text", text=text)],
    )
    return evs, final_msg


def test_anthropic_partial_recovery_default_off_and_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_PARTIAL_RECOVERY", raising=False)
    model = _model("anthropic-messages", "anthropic", "claude-sonnet-4-6")

    def _run_with_streams(streams: list[_FakeAnthropicStream], opts: SimpleStreamOptions):
        captured: list[dict[str, Any]] = []
        idx = {"n": 0}

        class _FakeMessages:
            def stream(self, **kwargs):
                captured.append(kwargs)
                s = streams[idx["n"]]
                idx["n"] += 1
                return s

        fake_client = SimpleNamespace(messages=_FakeMessages())
        monkeypatch.setattr(anthropic_mod, "_build_client", lambda *a, **kw: (fake_client, False))

        async def _collect():
            return [ev async for ev in anthropic_mod.stream_simple(model, _context(), opts)]

        return asyncio.run(_collect()), captured

    # 1. Default OFF: drops mid-stream -> raises StreamTruncated, 1 request only.
    ev1, fm1 = _ant_events("First part of the answer that gets cut off. ", input_tokens=100, output_tokens=20, complete=False)
    with pytest.raises(StreamTruncated):
        _run_with_streams(
            [_FakeAnthropicStream(ev1)],
            SimpleStreamOptions(api_key="sk-ant-api-test"),
        )

    # 2. Opt-in ON: resumes cleanly, single EventStart, single EventTextStart, combined text + exact usage!
    ev1_drop, _ = _ant_events("First part of the answer. ", input_tokens=100, output_tokens=0, complete=False)
    ev1_drop.append(SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason=None), usage=SimpleNamespace(output_tokens=15)))
    ev2_ok, fm2 = _ant_events("Second part completes it.", input_tokens=120, output_tokens=25, complete=True)
    events, captured = _run_with_streams(
        [_FakeAnthropicStream(ev1_drop, fail_exc=ConnectionResetError("drop")), _FakeAnthropicStream(ev2_ok, final_msg=fm2)],
        SimpleStreamOptions(api_key="sk-ant-api-test", partial_recovery=True),
    )
    assert len(captured) == 2
    cont_messages = captured[1]["extra_body"]["messages"]
    assert cont_messages[-2]["role"] == "assistant"
    assert "First part of the answer." in cont_messages[-2]["content"][0]["text"]
    assert cont_messages[-1]["role"] == "user"

    assert sum(1 for e in events if e.type == "start") == 1
    assert sum(1 for e in events if e.type == "text_start") == 1
    assert sum(1 for e in events if e.type == "text_end") == 1
    done = [e for e in events if e.type == "done"][-1]
    assert done.message.content[0].text == "First part of the answer. Second part completes it."
    assert done.message.usage.input == 220
    assert done.message.usage.output == 40
    assert done.message.usage.total_tokens == 260

    # 3. Tool call already started -> refuses continuation!
    ev_tool, _ = _ant_events("Substantial prefix before tool call.", input_tokens=80, output_tokens=10, complete=False, with_tool=True)
    with pytest.raises(ConnectionResetError):
        _run_with_streams(
            [_FakeAnthropicStream(ev_tool, fail_exc=ConnectionResetError("drop"))],
            SimpleStreamOptions(api_key="sk-ant-api-test", partial_recovery=True),
        )

    # 4. Bounded max_continuations=1: drops twice -> stops after 2 requests (initial + 1 continuation).
    ev_d1, _ = _ant_events("Chunk one substantial. ", input_tokens=50, output_tokens=5, complete=False)
    ev_d2, _ = _ant_events("Chunk two still drops. ", input_tokens=60, output_tokens=5, complete=False)
    with pytest.raises(ConnectionResetError):
        _run_with_streams(
            [
                _FakeAnthropicStream(ev_d1, fail_exc=ConnectionResetError("drop 1")),
                _FakeAnthropicStream(ev_d2, fail_exc=ConnectionResetError("drop 2")),
            ],
            SimpleStreamOptions(api_key="sk-ant-api-test", partial_recovery=True, partial_recovery_max_continuations=1),
        )

    # 5. Drop mid-thinking after prior text closes thinking_start before continuation!
    ev_mid_think = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(
                usage=SimpleNamespace(input_tokens=60, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0)
            ),
        ),
        SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="text")),
        SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="text_delta", text="Substantial first part. ")),
        SimpleNamespace(type="content_block_stop", index=0),
        SimpleNamespace(type="content_block_start", index=1, content_block=SimpleNamespace(type="thinking")),
        SimpleNamespace(type="content_block_delta", index=1, delta=SimpleNamespace(type="thinking_delta", thinking="pondering...")),
    ]
    ev_after_think, fm_after_think = _ant_events("Rest of the answer.", input_tokens=70, output_tokens=15, complete=True)
    events_th, _ = _run_with_streams(
        [
            _FakeAnthropicStream(ev_mid_think, fail_exc=ConnectionResetError("drop mid thinking")),
            _FakeAnthropicStream(ev_after_think, final_msg=fm_after_think),
        ],
        SimpleStreamOptions(api_key="sk-ant-api-test", partial_recovery=True),
    )
    assert sum(1 for e in events_th if e.type == "thinking_start") == 1
    assert sum(1 for e in events_th if e.type == "thinking_end") == 1


# ---------------------------------------------------------------------------
# OpenAI Responses adapter
# ---------------------------------------------------------------------------

class _FakeAsyncIterStream:
    def __init__(self, events: list[dict[str, Any]], *, fail_exc: Exception | None = None) -> None:
        self._events = events
        self._fail_exc = fail_exc
        self.response = SimpleNamespace(headers={})

    async def __aiter__(self):
        for ev in self._events:
            yield ev
        if self._fail_exc is not None:
            raise self._fail_exc

    async def close(self) -> None:
        return None


def test_openai_responses_partial_recovery_default_off_and_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_PARTIAL_RECOVERY", raising=False)
    model = _model("openai-responses", "openai", "gpt-5.4")

    def _run_with_streams(streams: list[_FakeAsyncIterStream], opts: dict[str, Any]):
        captured: list[dict[str, Any]] = []
        idx = {"n": 0}

        class _FakeResponses:
            async def create(self, **kwargs):
                captured.append(kwargs)
                s = streams[idx["n"]]
                idx["n"] += 1
                return s

        fake_client = SimpleNamespace(responses=_FakeResponses())
        monkeypatch.setattr(responses_mod, "_create_client", lambda *a, **kw: fake_client)
        monkeypatch.setattr(responses_mod, "responses_ws_enabled", lambda *a, **kw: False)

        async def _collect():
            stream = responses_mod.stream_openai_responses(model, _context(), {"api_key": "sk-test", **opts})
            return [ev async for ev in stream]

        return asyncio.run(_collect()), captured

    drop_events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "First half from responses. "},
    ]
    cont_events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Second half finishes cleanly."},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "id": "msg_2",
                "content": [{"type": "output_text", "text": "Second half finishes cleanly."}],
            },
        },
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "usage": {
                    "input_tokens": 110,
                    "output_tokens": 30,
                    "total_tokens": 140,
                    "input_tokens_details": {"cached_tokens": 10},
                },
            },
        },
    ]

    # 1. Default OFF: drops -> fails with StreamTruncated.
    with pytest.raises(StreamTruncated):
        _run_with_streams([_FakeAsyncIterStream(drop_events)], {})

    # 2. Opt-in ON via env: recovers cleanly, strips previous_response_id, single start, merged text + usage.
    monkeypatch.setenv("OPENPROGRAM_PARTIAL_RECOVERY", "1")
    events, captured = _run_with_streams(
        [_FakeAsyncIterStream(drop_events), _FakeAsyncIterStream(cont_events)],
        {"previous_response_id": "resp_prev"},
    )
    assert len(captured) == 2
    assert "previous_response_id" not in captured[1]
    cont_input = captured[1]["extra_body"]["input"]
    assert cont_input[-2]["role"] == "assistant"
    assert sum(1 for e in events if (e.get("type") if isinstance(e, dict) else getattr(e, "type", None)) == "start") == 1
    done = [e for e in events if (e.get("type") if isinstance(e, dict) else getattr(e, "type", None)) == "done"][-1]
    done_msg = done["message"] if isinstance(done, dict) else done.message
    assert len(done_msg.content) == 1
    assert done_msg.content[0].text == "First half from responses. Second half finishes cleanly."
    assert done_msg.usage.input == 100
    assert done_msg.usage.cache_read == 10
    assert done_msg.usage.output == 30

    # 3. Tool call started before drop -> refuses continuation!
    tool_drop_events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Substantial text then tool."},
        {"type": "response.output_item.added", "output_index": 1, "item": {"type": "function_call", "call_id": "c1", "id": "fc1", "name": "read"}},
    ]
    with pytest.raises(StreamTruncated):
        _run_with_streams([_FakeAsyncIterStream(tool_drop_events)], {})

    # 4. Provider-cancelled / provider-errored terminal response MUST NOT trigger partial recovery!
    cancelled_events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Partial text before server cancel."},
        {"type": "response.completed", "response": {"status": "cancelled"}},
    ]
    with pytest.raises(RuntimeError, match="error stop_reason"):
        _run_with_streams([_FakeAsyncIterStream(cancelled_events), _FakeAsyncIterStream(cont_events)], {})


# ---------------------------------------------------------------------------
# OpenAI Chat Completions adapter
# ---------------------------------------------------------------------------

class _FakeCompletionsStream:
    def __init__(self, chunks: list[Any], *, fail_exc: Exception | None = None) -> None:
        self._chunks = chunks
        self._fail_exc = fail_exc
        self.response = SimpleNamespace(headers={})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def __aiter__(self):
        for ch in self._chunks:
            yield ch
        if self._fail_exc is not None:
            raise self._fail_exc


def _cc_chunk(
    content: str | None = None,
    *,
    reasoning_content: str | None = None,
    finish_reason: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    tool_call: tuple[str, str] | None = None,
) -> Any:
    tc_list = None
    if tool_call is not None:
        tc_id, name = tool_call
        tc_list = [SimpleNamespace(index=0, id=tc_id, function=SimpleNamespace(name=name, arguments="{}"))]
    delta = SimpleNamespace(content=content, reasoning_content=reasoning_content, tool_calls=tc_list)
    choices = [SimpleNamespace(delta=delta, finish_reason=finish_reason)] if (
        content is not None or reasoning_content is not None or finish_reason or tc_list
    ) else []
    usage = None
    if prompt_tokens is not None or completion_tokens is not None:
        pt = prompt_tokens or 0
        ct = completion_tokens or 0
        usage = SimpleNamespace(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct, prompt_tokens_details=None)
    return SimpleNamespace(choices=choices, usage=usage, service_tier=None)


def test_openai_completions_partial_recovery_default_off_and_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_PARTIAL_RECOVERY", raising=False)
    model = _model("openai-completions", "openai", "gpt-4.1")

    def _run_with_streams(streams: list[_FakeCompletionsStream], opts: SimpleStreamOptions):
        captured: list[dict[str, Any]] = []
        idx = {"n": 0}

        class _FakeCompletions:
            async def create(self, **kwargs):
                captured.append(kwargs)
                s = streams[idx["n"]]
                idx["n"] += 1
                return s

        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

        class _FakeSDK:
            APIError = RuntimeError

            @staticmethod
            def AsyncOpenAI(**_kw):
                return fake_client

        monkeypatch.setattr(completions_mod, "_sdk", lambda: _FakeSDK)

        async def _collect():
            return [ev async for ev in completions_mod.stream_simple(model, _context(), opts)]

        return asyncio.run(_collect()), captured

    # 1. Default OFF: mid-stream ConnectionResetError raises immediately.
    with pytest.raises(ConnectionResetError):
        _run_with_streams(
            [_FakeCompletionsStream([_cc_chunk("Partial completions output. ")], fail_exc=ConnectionResetError("drop"))],
            SimpleStreamOptions(api_key="sk-test"),
        )

    # 2. Opt-in ON: resumes after mid-stream exception, single EventStart, single EventTextStart, combined text + usage!
    s1 = _FakeCompletionsStream(
        [_cc_chunk("Partial completions output. ", prompt_tokens=80, completion_tokens=10)],
        fail_exc=ConnectionResetError("drop"),
    )
    s2 = _FakeCompletionsStream([
        _cc_chunk("Continued cleanly.", finish_reason="stop", prompt_tokens=100, completion_tokens=20),
    ])
    events, captured = _run_with_streams(
        [s1, s2],
        SimpleStreamOptions(api_key="sk-test", partial_recovery=True),
    )
    assert len(captured) == 2
    cont_messages = captured[1]["extra_body"]["messages"]
    assert cont_messages[-2] == {"role": "assistant", "content": "Partial completions output. "}
    assert cont_messages[-1]["role"] == "user"
    assert sum(1 for e in events if e.type == "start") == 1
    assert sum(1 for e in events if e.type == "text_start") == 1
    assert sum(1 for e in events if e.type == "text_end") == 1
    done = [e for e in events if e.type == "done"][-1]
    assert done.reason == "stop"
    assert done.message.content[0].text == "Partial completions output. Continued cleanly."
    assert done.message.usage.input == 180
    assert done.message.usage.output == 30
    assert done.message.usage.total_tokens == 210

    # 3. Opt-in ON also recovers from silent EOF (no finish_reason)!
    s_eof = _FakeCompletionsStream([_cc_chunk("Silent truncation part one. ")])
    s_cont = _FakeCompletionsStream([_cc_chunk("Part two done.", finish_reason="stop", prompt_tokens=90, completion_tokens=12)])
    events_eof, cap_eof = _run_with_streams(
        [s_eof, s_cont],
        SimpleStreamOptions(api_key="sk-test", partial_recovery=True),
    )
    assert len(cap_eof) == 2
    assert [e for e in events_eof if e.type == "done"][-1].message.content[0].text == (
        "Silent truncation part one. Part two done."
    )

    # 4. Tool call started -> refuses continuation!
    s_tool = _FakeCompletionsStream(
        [_cc_chunk("Substantial text then tool.", tool_call=("c1", "read"))],
        fail_exc=ConnectionResetError("drop"),
    )
    with pytest.raises(ConnectionResetError):
        _run_with_streams([s_tool], SimpleStreamOptions(api_key="sk-test", partial_recovery=True))

    # 5. Text -> open reasoning block -> drop -> continue emits balanced thinking_start/thinking_end!
    s_think_drop = _FakeCompletionsStream(
        [
            _cc_chunk("Substantial text before reasoning. "),
            _cc_chunk(reasoning_content="thinking mid-stream..."),
        ],
        fail_exc=ConnectionResetError("drop mid thinking"),
    )
    s_think_cont = _FakeCompletionsStream([
        _cc_chunk("Finished after recovery.", finish_reason="stop", prompt_tokens=60, completion_tokens=15),
    ])
    events_th, _ = _run_with_streams(
        [s_think_drop, s_think_cont],
        SimpleStreamOptions(api_key="sk-test", partial_recovery=True),
    )
    assert sum(1 for e in events_th if e.type == "thinking_start") == 1
    assert sum(1 for e in events_th if e.type == "thinking_end") == 1
    done_th = [e for e in events_th if e.type == "done"][-1]
    assert "".join(b.text for b in done_th.message.content if b.type == "text") == (
        "Substantial text before reasoning. Finished after recovery."
    )
