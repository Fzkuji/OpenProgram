from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import openprogram.interfaces.server.routes.openai_compatible as openai_compatible
import openprogram.interfaces.server.routes.openai_files_batches as openai_files_batches
from openprogram.models.gateway import media as gateway_media
from openprogram.models.gateway.conversion import GatewayError
from openprogram.models.providers.types import AssistantMessage, Model, ModelCost, Usage
from openprogram.models.usage.context import UsageContext, _current, apply_snapshot, snapshot, usage_scope
from openprogram.models.usage.event import CALL_KIND_BATCH
from openprogram.models.usage.recorder import build_message_event
from openprogram.state.api_batches import BATCH_COST_MULTIPLIER
from openprogram.state.object_store import LocalFSObjectStore


class _FakeTurnRun:
    def __init__(self, session_id: str, events: list[tuple[str, object]]) -> None:
        self.session_id = session_id
        self._events = list(events)
        self.left = False

    async def events(self):
        for item in self._events:
            yield item

    def leave(self) -> None:
        self.left = True


def test_wave14c_local_fs_object_store_crud_and_traversal(tmp_path: Path) -> None:
    store = LocalFSObjectStore(tmp_path / "obj")
    store.put("nested/dir/hello.txt", b"world")
    assert store.get("nested/dir/hello.txt") == b"world"

    assert store.delete("nested/dir/hello.txt") is True
    assert store.delete("nested/dir/hello.txt") is False
    assert store.get("nested/dir/hello.txt") is None

    for bad_key in ("../escape.txt", "a/../../b", "bad\\slash", "null\x00byte", "   "):
        with pytest.raises(ValueError):
            store.put(bad_key, b"x")


def test_wave14c_50pct_batch_pricing_ledger_and_context_propagation(monkeypatch) -> None:
    model = Model(
        id="test-model",
        name="Test Model",
        api="openai-completions",
        provider="openai",
        base_url="https://api.openai.com/v1",
        cost=ModelCost(
            input=10.0,
            output=20.0,
            cache_read=2.0,
            cache_write=5.0,
            source="model_catalog",
        ),
    )

    def _fresh_msg() -> AssistantMessage:
        return AssistantMessage(
            content=[],
            api="openai-completions",
            provider="openai",
            model="test-model",
            usage=Usage(input=1_000_000, output=500_000, tokens_reported=True),
            stop_reason="stop",
            timestamp=1000,
        )

    direct_evt = build_message_event(model, _fresh_msg())
    assert direct_evt is not None
    assert direct_evt.cost_total == pytest.approx(20.0)
    assert direct_evt.cost_input == pytest.approx(10.0)
    assert direct_evt.cost_output == pytest.approx(10.0)

    with usage_scope(call_kind=CALL_KIND_BATCH, cost_multiplier=BATCH_COST_MULTIPLIER, workspace_id="ws-batch"):
        snap = snapshot()
        batch_evt = build_message_event(model, _fresh_msg())
    assert batch_evt is not None
    assert batch_evt.call_kind == CALL_KIND_BATCH
    assert batch_evt.workspace_id == "ws-batch"
    assert batch_evt.cost_total == pytest.approx(10.0)
    assert batch_evt.cost_input == pytest.approx(5.0)
    assert batch_evt.cost_output == pytest.approx(5.0)

    # Implicit 0.5x batch multiplier when call_kind == "batch" even without explicit multiplier
    with usage_scope(call_kind=CALL_KIND_BATCH):
        implicit_evt = build_message_event(model, _fresh_msg())
    assert implicit_evt is not None
    assert implicit_evt.cost_total == pytest.approx(10.0)

    # Thread snapshot preserves cost_multiplier across simulated worker thread clean context
    cleared_token = _current.set(UsageContext())
    try:
        restored_token = apply_snapshot(snap)
        try:
            evt_in_worker = build_message_event(model, _fresh_msg())
            assert evt_in_worker is not None
            assert evt_in_worker.call_kind == CALL_KIND_BATCH
            assert evt_in_worker.cost_total == pytest.approx(10.0)
        finally:
            _current.reset(restored_token)
    finally:
        _current.reset(cleared_token)

    # BatchJobStore + default batch executor handles /v1/embeddings inside batch scope
    observed_ctx: list[dict] = []

    async def _fake_retrieve(body, kind: str, *, harness: str):
        from openprogram.models.usage.context import current_usage_context

        ctx = current_usage_context()
        observed_ctx.append({"call_kind": ctx.call_kind, "cost_multiplier": ctx.cost_multiplier, "ws": ctx.workspace_id, "kind": kind})
        return 200, json.dumps({"object": "list", "data": [{"embedding": [0.1, 0.2], "index": 0}], "model": body["model"]}).encode("utf-8")

    monkeypatch.setattr(gateway_media, "retrieve", _fake_retrieve)
    executor = openai_files_batches._make_default_batch_executor({"workspace_id": "ws-b1"})
    status, resp = asyncio.run(
        executor({"url": "/v1/embeddings", "body": {"model": "openai/text-embedding-3-small", "input": "hello"}})
    )
    assert status == 200
    assert resp["object"] == "list"
    assert observed_ctx == [{"call_kind": "batch", "cost_multiplier": 0.5, "ws": "ws-b1", "kind": "embedding"}]


def test_wave14c_chat_completions_tool_calls_and_embeddings_route(tmp_path: Path, monkeypatch) -> None:
    # 1. Non-streaming _completion emits message.tool_calls + finish_reason="tool_calls"
    run1 = _FakeTurnRun(
        "sess_tc1",
        [
            ("tool_call", {"id": "call_abc", "name": "read_file", "arguments": {"path": "README.md"}}),
            ("done", SimpleNamespace(final_text="", failed=False, usage={"input": 10, "output": 5}, stop_reason="tool_use")),
        ],
    )
    resp1 = asyncio.run(openai_compatible._completion(run1, "main", "chatcmpl_1", 100))
    payload1 = json.loads(resp1.body.decode("utf-8"))
    choice1 = payload1["choices"][0]
    assert choice1["finish_reason"] == "tool_calls"
    assert choice1["message"]["tool_calls"] == [{
        "id": "call_abc",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "README.md"}'},
    }]

    # When agent finishes with text after tool calls (normal stop_reason), finish_reason == "stop"
    run2 = _FakeTurnRun(
        "sess_tc2",
        [
            ("tool_call", {"id": "call_xyz", "name": "ls", "arguments": {}}),
            ("text", "Here are the files."),
            ("done", SimpleNamespace(final_text="Here are the files.", failed=False, usage={"input": 10, "output": 5}, stop_reason="stop")),
        ],
    )
    resp2 = asyncio.run(openai_compatible._completion(run2, "main", "chatcmpl_2", 101))
    payload2 = json.loads(resp2.body.decode("utf-8"))
    assert payload2["choices"][0]["finish_reason"] == "stop"
    assert len(payload2["choices"][0]["message"]["tool_calls"]) == 1

    # 2. Streaming _chunks emits tool_calls delta chunks + finish_reason="tool_calls"
    run3 = _FakeTurnRun(
        "sess_tc3",
        [
            ("tool_call", {"id": "call_s1", "name": "grep", "arguments": {"q": "foo"}}),
            ("done", SimpleNamespace(final_text="", failed=False, usage={"input": 4, "output": 3}, stop_reason="tool_use")),
        ],
    )

    async def _collect_chat_sse():
        frames = []
        async for raw in openai_compatible._chunks(run3, "main", "chatcmpl_3", 102, True):
            text = raw.decode("utf-8")
            if text.startswith("data: ") and text[6:].strip() != "[DONE]":
                frames.append(json.loads(text[6:]))
        return frames

    sse_frames = asyncio.run(_collect_chat_sse())
    tc_chunk = next(f for f in sse_frames if f["choices"] and "tool_calls" in f["choices"][0]["delta"])
    assert tc_chunk["choices"][0]["delta"]["tool_calls"] == [{
        "index": 0,
        "id": "call_s1",
        "type": "function",
        "function": {"name": "grep", "arguments": '{"q": "foo"}'},
    }]
    finish_chunk = next(f for f in sse_frames if f["choices"] and f["choices"][0]["finish_reason"] is not None)
    assert finish_chunk["choices"][0]["finish_reason"] == "tool_calls"

    # 3. Top-level POST /v1/embeddings route
    app = FastAPI()
    monkeypatch.setattr(openai_compatible, "_authorize_v1", lambda req, scope: None)

    async def _mock_retrieve(body, kind: str, *, harness: str):
        assert kind == "embedding"
        assert harness == "openai-v1"
        if body["model"] == "bad-upstream":
            raise GatewayError(502, "api_error", "upstream refused", code="upstream_down")
        return 200, json.dumps({
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.25, 0.75]}],
            "model": body["model"],
            "usage": {"prompt_tokens": 3, "total_tokens": 3},
        }).encode("utf-8")

    monkeypatch.setattr(gateway_media, "retrieve", _mock_retrieve)
    openai_compatible.register(app)
    client = TestClient(app)

    r_ok = client.post("/v1/embeddings", json={"model": "openai/text-embedding-3-small", "input": "hello"})
    assert r_ok.status_code == 200
    assert r_ok.json()["data"][0]["embedding"] == [0.25, 0.75]

    r_bad_in = client.post("/v1/embeddings", json={"model": "openai/text-embedding-3-small"})
    assert r_bad_in.status_code == 400
    assert r_bad_in.json()["error"]["param"] == "input"

    r_gw_err = client.post("/v1/embeddings", json={"model": "bad-upstream", "input": "hello"})
    assert r_gw_err.status_code == 502
    assert r_gw_err.json()["error"]["code"] == "upstream_down"

    r_unknown = client.get("/v1/not-a-route")
    assert r_unknown.status_code == 404
    assert "POST /v1/embeddings" in r_unknown.json()["error"]["message"]
