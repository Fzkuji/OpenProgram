"""Wave 2A unit tests: AuthStore caching/locking + streaming O(N²) elimination."""
from __future__ import annotations

import asyncio
import json

from openprogram.models.auth import AuthStore, Credential, CredentialData
from openprogram.models.auth.credential_provider import CredentialProvider
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.streams.json_parse import (
    StreamingJsonAccumulator,
    parse_partial_json,
)
from openprogram.models.providers.types import AssistantMessage, Model
from openprogram.runtime.conversation.turn_runtime.stream_tap import (
    block_item_id,
    make_stream_tap,
    utf16_length,
)
from openprogram.state.messages.reply_text import reply_text
from openprogram.state.store.session.session_store import SessionStore


def test_auth_store_has_credentials_and_record_use_keeps_cached_pool(tmp_path, monkeypatch):
    store = AuthStore(root=tmp_path, carry_over=False)
    assert store.has_credentials("openai") is False
    cred = store.add_credential(
        Credential(
            provider_id="openai",
            kind="api_key",
            payload=CredentialData(kind="api_key", auth_value="sk-test-123"),
        )
    )
    assert store.has_credentials("openai") is True
    # Prime pool cache
    first = store.get("openai")
    assert len(first.credentials) == 1

    # Spy on _load: record_use must update cached pool in-place instead of evicting and re-parsing.
    load_calls = {"n": 0}
    orig_load = store._load

    def spy_load(pid):
        load_calls["n"] += 1
        return orig_load(pid)

    monkeypatch.setattr(store, "_load", spy_load)
    store.record_use("openai", cred.id, 1_700_000_000_000, cursor=1)
    second = store.get("openai")
    assert load_calls["n"] == 0
    assert second.find(cred.id).use_count == 1
    assert second.cursor == 1


def test_auth_store_company_keys_cached_and_invalidated_and_delete_cleans_all_maps(tmp_path, monkeypatch):
    store = AuthStore(root=tmp_path, carry_over=False)
    store.add_company_key("openai", "sk-company-1", label="k1")

    from openprogram.state.files import private as pf
    read_calls = {"n": 0}
    orig_read = pf._read_private_bytes

    def spy_read(*args, **kwargs):
        read_calls["n"] += 1
        return orig_read(*args, **kwargs)

    monkeypatch.setattr(pf, "_read_private_bytes", spy_read)
    assert len(store.company_keys("openai")) == 1
    assert len(store.company_keys("openai")) == 1
    assert len(store.company_keys("openai")) == 1
    assert read_calls["n"] == 1

    store.update_company_keys("openai", lambda keys: keys.append({"id": "k2", "value": "sk-2", "label": "k2"}) or True)
    after_update = read_calls["n"]
    assert len(store.company_keys("openai")) == 2
    assert len(store.company_keys("openai")) == 2
    assert len(store.company_keys("openai")) == 2
    assert read_calls["n"] == after_update + 1

    store.async_lock("anthropic")
    assert "anthropic" in store._async_locks
    store.add_credential(Credential(
        provider_id="anthropic",
        kind="api_key",
        payload=CredentialData(kind="api_key", auth_value="sk-ant-1"),
    ))
    store.record_use("anthropic", store.get("anthropic").credentials[0].id, 1_700_000_000_000)
    store.delete_provider("anthropic")
    assert "anthropic" not in store._pools
    assert "anthropic" not in store._revisions
    assert "anthropic" not in store._usage_revisions
    assert "anthropic" not in store._async_locks


def test_credential_provider_locks_are_bounded_lru():
    provider = CredentialProvider()
    for i in range(600):
        c = Credential(
            provider_id="openai",
            id=f"c-{i}",
            kind="api_key",
            payload=CredentialData(kind="api_key", auth_value="x"),
        )
        provider._lock(c)
    assert len(provider._locks) <= 512


def test_json_parse_closes_unclosed_string_and_accumulator_throttles_reparsing(monkeypatch):
    assert parse_partial_json('{"command": "echo hi') == {"command": "echo hi"}
    assert parse_partial_json('{"command": "abc\\') == {"command": "abc"}

    import openprogram.models.providers.streams.json_parse as jp
    parse_calls = {"n": 0}
    orig = jp.parse_partial_json

    def spy_parse(text):
        parse_calls["n"] += 1
        return orig(text)

    monkeypatch.setattr(jp, "parse_partial_json", spy_parse)
    acc = StreamingJsonAccumulator(parse_interval_bytes=256)
    acc.feed('{"content": "')
    for _ in range(200):
        acc.feed("x" * 30)  # 6000 chars across 200 tiny chunks
    assert parse_calls["n"] < 40
    res = acc.feed('"}')
    assert res == {"content": "x" * 6000}


def test_openai_responses_large_streamed_arguments_match_expected(monkeypatch):
    from openprogram.models.providers.shared.openai_responses import process_responses_stream

    model = Model(
        id="gpt-5", name="gpt-5", api="openai-responses", provider="openai",
        base_url="https://api.openai.com/v1", context_window=128_000, max_tokens=4096,
    )
    output = AssistantMessage.empty(model)
    stream = EventStream()
    payload_str = json.dumps({"code": "a" * 4000, "flag": True})
    chunks = [payload_str[i:i + 40] for i in range(0, len(payload_str), 40)]

    async def _events():
        yield {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "call_id": "c1", "id": "fc_1", "name": "run", "arguments": ""},
        }
        for c in chunks:
            yield {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": c}
        yield {"type": "response.function_call_arguments.done", "output_index": 0, "arguments": payload_str}
        yield {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {"type": "function_call", "call_id": "c1", "id": "fc_1", "name": "run", "arguments": payload_str},
        }
        yield {"type": "response.completed", "response": {"status": "completed", "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20}}}

    asyncio.run(process_responses_stream(_events(), output, stream, model))
    assert output.content[0].arguments == {"code": "a" * 4000, "flag": True}


def test_stream_tap_incremental_offsets_and_output_match_full_pass(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    try:
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
        store.create_session("s1", "main")
        store.append_message("s1", {"id": "u1", "role": "user", "content": "hi", "predecessor": None, "timestamp": 1.0})
        store.append_message("s1", {"id": "u1_reply", "role": "assistant", "content": "", "predecessor": "u1", "timestamp": 2.0, "status": "streaming"})
        store.set_head("s1", "u1_reply")

        class _Req:
            session_id = "s1"
            user_msg_id = "u1"
            task_id = None
            memory_snapshot = None

        sent: list[dict] = []
        tap = make_stream_tap(
            on_event=sent.append,
            req=_Req(),
            assistant_msg_id="u1_reply",
            placeholder_inserted=True,
            agentic_tool_names=set(),
        )

        def _env(evt):
            return {"type": "chat_response", "data": {"type": "stream_event", "session_id": "s1", "msg_id": "u1", "event": evt}}

        tap(_env({"type": "thinking", "text": "think 1"}))
        tap(_env({"type": "thinking", "text": " more"}))
        tap(_env({"type": "text", "text": "Hi \U0001F600"}))
        tap(_env({"type": "text", "text": " world"}))
        tap(_env({"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": {"path": "x"}}))
        tap(_env({"type": "tool_result", "tool": "read", "tool_call_id": "t1", "result": "ok"}))
        tap(_env({"type": "text", "text": "next\n"}))
        tap.flush()

        text_frames = [e["data"] for e in sent if e["data"]["event"]["type"] == "text"]
        assert [(f["item_id"], f["offset"]) for f in text_frames] == [
            ("text:0", 0),
            ("text:0", utf16_length("Hi \U0001F600")),
            ("text:1", 0),
        ]
        node = next(n for n in store.get_nodes("s1") if n.id == "u1_reply")
        assert node.output == reply_text(tap.blocks)
        assert [block_item_id(tap.blocks, i) for i in range(len(tap.blocks)) if tap.blocks[i]["type"] in ("text", "thinking")] == [
            "thinking:0", "text:0", "text:1",
        ]
    finally:
        store.close()


def test_responses_stream_without_done_preserves_full_accumulated_tool_arguments():
    from openprogram.models.providers.shared.openai_responses import process_responses_stream

    async def _events():
        yield {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read", "arguments": ""},
        }
        yield {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"path":'}
        yield {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": ' "foo.py",'}
        yield {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": ' "limit": 10}'}
        # Omit response.function_call_arguments.done intentionally!
        yield {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read", "arguments": ""},
        }
        yield {"type": "response.completed"}

    model = Model(id="gpt-5", name="gpt-5", api="openai-responses", provider="openai", base_url="https://api.openai.com/v1")
    output = AssistantMessage(role="assistant", content=[], api="openai-responses", provider="openai", model="gpt-5", timestamp=0)
    ev_stream = EventStream()
    collected: list = []

    async def _run():
        await process_responses_stream(_events(), output, ev_stream, model)
        ev_stream.end(output)
        async for ev in ev_stream:
            collected.append(ev)

    asyncio.run(_run())
    assert len(output.content) == 1
    first = output.content[0]
    first_args = first.arguments if hasattr(first, "arguments") else first["arguments"]
    assert first_args == {"path": "foo.py", "limit": 10}
    end_ev = next(e for e in collected if getattr(e, "type", None) == "toolcall_end")
    tc = end_ev.tool_call
    tc_args = tc.arguments if hasattr(tc, "arguments") else tc["arguments"]
    assert tc_args == {"path": "foo.py", "limit": 10}


def test_stream_tap_recovers_full_text_after_failed_flush_and_multi_delta_window(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions2")
    try:
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
        store.create_session("s2", "main")
        store.append_message("s2", {"id": "u2", "role": "user", "content": "hi", "predecessor": None, "timestamp": 1.0})
        store.append_message("s2", {"id": "u2_reply", "role": "assistant", "content": "", "predecessor": "u2", "timestamp": 2.0, "status": "streaming"})
        store.set_head("s2", "u2_reply")

        class _Req:
            session_id = "s2"
            user_msg_id = "u2"
            task_id = None
            memory_snapshot = None

        sent: list[dict] = []
        tap = make_stream_tap(
            on_event=sent.append,
            req=_Req(),
            assistant_msg_id="u2_reply",
            placeholder_inserted=True,
            agentic_tool_names=set(),
        )

        def _env(txt):
            return {"type": "chat_response", "data": {"type": "stream_event", "session_id": "s2", "msg_id": "u2", "event": {"type": "text", "text": txt}}}

        tap(_env("Hello "))
        tap.flush()

        # Simulate a transient flush failure on "world "
        orig_update = store.update_stream_progress

        def _boom(*args, **kwargs):
            raise RuntimeError("disk hiccup")

        store.update_stream_progress = _boom
        try:
            tap(_env("world "))
            tap.flush()
        finally:
            store.update_stream_progress = orig_update

        # Two text deltas arrive before next flush
        tap(_env("and "))
        tap(_env("moon"))
        tap.flush()

        node = next(n for n in store.get_nodes("s2") if n.id == "u2_reply")
        assert node.output == "Hello world and moon"
    finally:
        store.close()
