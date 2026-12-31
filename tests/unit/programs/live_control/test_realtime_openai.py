"""Unit tests for OpenAI Realtime GA protocol in GatewayRealtimeBackend (Work Order D1)."""
from __future__ import annotations

import asyncio
import base64
import json
import threading
from typing import Any

import pytest

from openprogram.models.gateway import dashscope as gw_ds, key_scope, media, realtime as gw_rt
from openprogram.models.gateway.conversion import GatewayError
from openprogram.programs.applications.live_control.frames import Frame
from openprogram.programs.applications.live_control.realtime import (
    realtime_tools_for_mode,
    GatewayRealtimeBackend,
    LiveEvent,
    RealtimeLiveSession,
)
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.session import LiveControlError

TOOLS = realtime_tools_for_mode("background")


class _FakeUpstream:
    """In-memory WebSocket upstream for deterministic Realtime GA tests."""

    subprotocol = None

    def __init__(self, *, auto_updated: bool = True) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.closed_args: list[tuple[int, str]] = []
        self._auto_updated = auto_updated

    async def send(self, data: str | bytes) -> None:
        if isinstance(data, str):
            msg = json.loads(data)
            self.sent.append(msg)
            if self._auto_updated and msg.get("type") == "session.update":
                await self.incoming.put(json.dumps({"type": "session.created", "session": {"id": "sess_1"}}))
                await self.incoming.put(json.dumps({"type": "session.updated", "session": {"id": "sess_1"}}))

    async def recv(self) -> str | bytes:
        item = await self.incoming.get()
        if isinstance(item, BaseException):
            raise item
        if item == "__CLOSE__":
            raise gw_rt.Closed(1000, "normal closure")
        return item

    async def close(self, code: int, reason: str) -> None:
        self.closed_args.append((code, reason))
        await self.incoming.put("__CLOSE__")


def _patch_openai_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str = "openai",
    model_id: str = "gpt-realtime-2.1",
    url: str | None = None,
    api: str = "openai-responses",
    key: str = "sk-test-openai-key",
    is_dashscope: bool = False,
    openai_base: str = "https://api.openai.com/v1",
) -> None:
    target_url = url if url is not None else f"wss://api.openai.com/v1/realtime?model={model_id}"
    monkeypatch.setattr(gw_rt, "resolve", lambda _asked: (provider, model_id))
    monkeypatch.setattr(gw_rt, "url_of", lambda _p, _m: target_url)
    monkeypatch.setattr(key_scope, "key_allows", lambda _o, _m: "allowed")
    monkeypatch.setattr(media, "_key", lambda _p: key)
    monkeypatch.setattr(media, "_api", lambda _p: api)
    monkeypatch.setattr(media, "openai_base", lambda _p: openai_base)
    monkeypatch.setattr(gw_ds, "is_dashscope", lambda _p: is_dashscope)


def _dummy_frame(seq: int) -> Frame:
    return Frame(
        seq=seq,
        ts=float(seq),
        jpeg=f"fake-jpeg-{seq}".encode("ascii"),
        width=640,
        height=400,
    )


async def _flush_loop(turns: int = 8) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


def test_default_beta_empty_omits_openai_beta_header_and_sends_ga_session_update(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    dial_info: dict[str, Any] = {}
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(url: str, headers: dict[str, str], offered: list[str]):
        dial_info["url"] = url
        dial_info["headers"] = dict(headers)
        dial_info["offered"] = list(offered)
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        assert backend.beta == ""
        await backend.connect("Test system instructions", TOOLS)
        await backend.close()

    asyncio.run(scenario())

    assert dial_info["url"] == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1"
    assert dial_info["headers"] == {"Authorization": "Bearer sk-test-openai-key"}
    assert "OpenAI-Beta" not in dial_info["headers"]

    assert len(up.sent) == 1
    update = up.sent[0]
    assert update["type"] == "session.update"
    sess = update["session"]
    assert sess["type"] == "realtime"
    assert sess["instructions"] == "Test system instructions"
    assert sess["reasoning"] == {"effort": "minimal"}
    assert sess["tools"] == TOOLS
    assert sess["output_modalities"] == ["text"]
    assert sess["audio"] == {
        "input": {
            "format": {"type": "audio/pcm", "rate": 24000},
            "transcription": {"model": "gpt-transcribe"},
            "turn_detection": {
                "type": "semantic_vad",
                "eagerness": "high",
                "create_response": True,
                "interrupt_response": True,
            },
        },
    }
    # Legacy beta top-level fields must be absent
    for legacy_key in ("input_audio_format", "output_audio_format", "input_audio_transcription", "turn_detection"):
        assert legacy_key not in sess


def test_connect_waits_for_session_updated_and_raises_on_error_close_or_timeout(monkeypatch):
    _patch_openai_gateway(monkeypatch)

    # 1. Server sends error before session.updated -> LiveControlError with vendor reason
    async def case_error():
        up = _FakeUpstream(auto_updated=False)

        async def fake_dial(_u, _h, _o):
            await up.incoming.put(json.dumps({"type": "session.created"}))
            await up.incoming.put(json.dumps({
                "type": "error",
                "error": {"code": "beta_api_shape_disabled", "message": "Use the GA realtime session format"},
            }))
            return up

        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        assert "Use the GA realtime session format" in str(exc_info.value)
        assert up.closed_args, "upstream should be closed after failed handshake"

    # 2. Server closes socket before session.updated -> LiveControlError with close reason
    async def case_closed():
        up = _FakeUpstream(auto_updated=False)

        async def fake_dial(_u, _h, _o):
            await up.incoming.put(gw_rt.Closed(1008, "policy violation"))
            return up

        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        assert "policy violation" in str(exc_info.value)

    # 3. Server never sends session.updated -> timeout raises LiveControlError
    async def case_timeout():
        up = _FakeUpstream(auto_updated=False)

        async def fake_dial(_u, _h, _o):
            return up

        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial, connect_timeout_s=0.02)
        assert GatewayRealtimeBackend("openai/gpt-realtime-2.1")._connect_timeout_s == 10.0
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        assert "session.updated" in str(exc_info.value).lower() or "timed out" in str(exc_info.value).lower()
        assert up.closed_args

    # 4. Server sends session.created then session.updated -> succeeds
    async def case_success():
        up = _FakeUpstream(auto_updated=True)

        async def fake_dial(_u, _h, _o):
            return up

        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        await backend.close()

    asyncio.run(case_error())
    asyncio.run(case_closed())
    asyncio.run(case_timeout())
    asyncio.run(case_success())


def test_tool_calls_from_output_item_done_only_not_function_call_arguments_done(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(_u, _h, _o):
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)

        # OpenAI emits BOTH function_call_arguments.done and output_item.done for the same call;
        # only output_item.done (item.type == "function_call") may emit a tool_call event.
        await up.incoming.put(json.dumps({
            "type": "response.function_call_arguments.done",
            "call_id": "call_1",
            "name": "act",
            "arguments": json.dumps({"lines": ["scroll 10 20 0 100"]}),
        }))
        await up.incoming.put(json.dumps({
            "type": "response.output_item.done",
            "item": {
                "id": "item_msg_1",
                "type": "message",
                "role": "assistant",
                "content": [],
            },
        }))
        await up.incoming.put(json.dumps({
            "type": "response.output_item.done",
            "item": {
                "id": "item_fc_1",
                "type": "function_call",
                "call_id": "call_1",
                "name": "act",
                "arguments": json.dumps({"lines": ["scroll 10 20 0 100"]}),
            },
        }))
        await up.incoming.put("__CLOSE__")

        evs = [ev async for ev in backend.events()]
        tool_evs = [ev for ev in evs if ev.kind == "tool_call"]
        assert len(tool_evs) == 1
        assert tool_evs[0].call_id == "call_1"
        assert tool_evs[0].name == "act"
        assert tool_evs[0].arguments == {"lines": ["scroll 10 20 0 100"]}
        assert tool_evs[0].item_id == "item_fc_1"
        assert tool_evs[0].role == "assistant"
        assert evs[-1].kind == "closed"

    asyncio.run(scenario())


def test_live_event_separates_user_and_assistant_transcripts_and_error_does_not_disconnect(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(_u, _h, _o):
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)

        pcm = b"\x01\x02\x03\x04"
        await up.incoming.put(json.dumps({
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_user_1",
            "content_index": 0,
            "transcript": "Click the search bar",
        }))
        await up.incoming.put(json.dumps({
            "type": "error",
            "error": {"code": "item_delete_invalid_item_id", "message": "already removed"},
        }))
        await up.incoming.put(json.dumps({
            "type": "response.output_audio_transcript.delta",
            "item_id": "item_asst_1",
            "content_index": 2,
            "delta": "Clicking now.",
        }))
        await up.incoming.put(json.dumps({
            "type": "response.output_audio.delta",
            "item_id": "item_asst_1",
            "content_index": 2,
            "delta": base64.b64encode(pcm).decode("ascii"),
        }))
        await up.incoming.put("__CLOSE__")

        evs = [ev async for ev in backend.events()]
        assert [e.kind for e in evs] == ["transcript", "error", "transcript", "audio", "closed"]

        user_tr, err_ev, asst_tr, audio_ev, _closed = evs
        assert user_tr.role == "user"
        assert user_tr.item_id == "item_user_1"
        assert user_tr.content_index == 0
        assert user_tr.text == "Click the search bar"

        assert err_ev.text == "already removed"

        assert asst_tr.role == "assistant"
        assert asst_tr.item_id == "item_asst_1"
        assert asst_tr.content_index == 2
        assert asst_tr.text == "Clicking now."

        assert audio_ev.role == "assistant"
        assert audio_ev.item_id == "item_asst_1"
        assert audio_ev.content_index == 2
        assert audio_ev.audio_pcm == pcm

    asyncio.run(scenario())


def test_send_frame_three_images_deletes_previous_two_via_conversation_item_delete(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(_u, _h, _o):
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        up.sent.clear()

        await backend.send_frame(_dummy_frame(1), note="frame 1")
        await backend.send_frame(_dummy_frame(2), note="frame 2")
        await backend.send_frame(_dummy_frame(3))
        await backend.close()

    asyncio.run(scenario())

    creates = [m for m in up.sent if m["type"] == "conversation.item.create"]
    deletes = [m for m in up.sent if m["type"] == "conversation.item.delete"]
    assert len(creates) == 3
    ids = [m["item"].get("id") for m in creates]
    assert all(isinstance(i, str) and 1 <= len(i) <= 32 for i in ids)
    assert len(set(ids)) == 3
    assert [m["item_id"] for m in deletes] == [ids[0], ids[1]]
    # Ensure each delete occurs after the replacement create
    seq_types = [(m["type"], m.get("item", {}).get("id") or m.get("item_id")) for m in up.sent]
    assert seq_types == [
        ("conversation.item.create", ids[0]),
        ("conversation.item.create", ids[1]),
        ("conversation.item.delete", ids[0]),
        ("conversation.item.create", ids[2]),
        ("conversation.item.delete", ids[1]),
    ]


def test_active_response_tracking_prevents_overlapping_create_and_idle_cancel(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(_u, _h, _o):
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        up.sent.clear()

        # 1. No active response -> cancel_response() must NOT send response.cancel
        await backend.cancel_response()
        assert up.sent == []

        # Start consuming events concurrently
        seen: list[LiveEvent] = []
        done_flag = asyncio.Event()

        async def pump():
            async for ev in backend.events():
                seen.append(ev)
                if ev.kind == "closed":
                    done_flag.set()

        pump_task = asyncio.create_task(pump())
        try:
            # 2. Server starts a response -> response.created marks active
            await up.incoming.put(json.dumps({"type": "response.created", "response": {"id": "resp_1"}}))
            await _flush_loop()

            # Two tools finish while resp_1 is still active -> neither sends response.create yet
            await backend.send_tool_result("call_1", {"ok": True}, respond=True)
            await backend.send_tool_result("call_2", {"ok": True}, respond=True)
            assert [m["type"] for m in up.sent] == [
                "conversation.item.create",
                "conversation.item.create",
            ]

            # 3. resp_1 finishes -> exactly ONE queued response.create is sent
            await up.incoming.put(json.dumps({"type": "response.done", "response": {"id": "resp_1"}}))
            await _flush_loop()
            assert [m["type"] for m in up.sent] == [
                "conversation.item.create",
                "conversation.item.create",
                "response.create",
            ]

            # 4. Third tool finishes while that response.create is still in-flight (before response.created) ->
            # must NOT emit an overlapping response.create
            await backend.send_tool_result("call_3", {"ok": True}, respond=True)
            assert [m["type"] for m in up.sent] == [
                "conversation.item.create",
                "conversation.item.create",
                "response.create",
                "conversation.item.create",
            ]

            # 5. Server acknowledges resp_2 -> cancel_response sends response.cancel once
            await up.incoming.put(json.dumps({"type": "response.created", "response": {"id": "resp_2"}}))
            await _flush_loop()
            await backend.cancel_response()
            await backend.cancel_response()  # duplicate cancel before response.done suppressed
            assert [m["type"] for m in up.sent][-1] == "response.cancel"
            assert sum(1 for m in up.sent if m["type"] == "response.cancel") == 1

            # 6. resp_2 ends after cancel -> queued response.create was cleared by barge-in cancel
            await up.incoming.put(json.dumps({"type": "response.done", "response": {"id": "resp_2"}}))
            await _flush_loop()
            assert sum(1 for m in up.sent if m["type"] == "response.create") == 1

            # 7. Now idle again -> cancel_response does nothing
            await backend.cancel_response()
            assert sum(1 for m in up.sent if m["type"] == "response.cancel") == 1

            await up.incoming.put("__CLOSE__")
            await asyncio.wait_for(done_flag.wait(), timeout=1.0)
        finally:
            await backend.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    asyncio.run(scenario())


def test_dashscope_provider_rejected_clearly_without_dialing(monkeypatch):
    dialed = False

    async def fake_dial(_u, _h, _o):
        nonlocal dialed
        dialed = True
        return _FakeUpstream()

    # Case A: DashScope provider detected via dashscope.is_dashscope / compatible-mode URL
    _patch_openai_gateway(
        monkeypatch,
        provider="dashscope",
        model_id="qwen-audio-3.0-realtime-plus",
        url="wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.0-realtime-plus",
        is_dashscope=True,
        openai_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )

    async def scenario():
        backend = GatewayRealtimeBackend("dashscope/qwen-audio-3.0-realtime-plus", dialer=fake_dial)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        msg = str(exc_info.value).lower()
        assert "dashscope" in msg
        assert "not" in msg and "supported" in msg
        assert not dialed

    asyncio.run(scenario())


def test_dashscope_url_path_rejected_even_under_custom_provider_name(monkeypatch):
    dialed = False

    async def fake_dial(_u, _h, _o):
        nonlocal dialed
        dialed = True
        return _FakeUpstream()

    _patch_openai_gateway(
        monkeypatch,
        provider="qwen-token-plan",
        model_id="qwen-audio-3.0-realtime-plus",
        url="wss://token-plan.example.com/api-ws/v1/realtime?model=qwen-audio-3.0-realtime-plus",
        is_dashscope=False,
        openai_base="https://token-plan.example.com/compatible-mode/v1",
    )

    async def scenario():
        backend = GatewayRealtimeBackend("qwen-token-plan/qwen-audio-3.0-realtime-plus", dialer=fake_dial)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        assert "dashscope" in str(exc_info.value).lower()
        assert not dialed

    asyncio.run(scenario())


def test_openai_compatible_custom_provider_and_custom_voice_supported(monkeypatch):
    _patch_openai_gateway(
        monkeypatch,
        provider="my-relay",
        model_id="gpt-realtime-2.1",
        url="wss://relay.example.com/v1/realtime?model=gpt-realtime-2.1",
        api="openai-completions",
        key="sk-relay-777",
        openai_base="https://relay.example.com/v1",
    )
    dial_info: dict[str, Any] = {}
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(url: str, headers: dict[str, str], offered: list[str]):
        dial_info["url"] = url
        dial_info["headers"] = dict(headers)
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("my-relay/gpt-realtime-2.1", voice="marin", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        await backend.close()

    asyncio.run(scenario())

    assert dial_info["url"] == "wss://relay.example.com/v1/realtime?model=gpt-realtime-2.1"
    assert dial_info["headers"] == {"Authorization": "Bearer sk-relay-777"}
    assert "OpenAI-Beta" not in dial_info["headers"]
    assert up.sent[0]["session"]["audio"]["output"]["voice"] == "marin"


def test_azure_provider_supported_with_api_key_header_and_no_beta(monkeypatch):
    _patch_openai_gateway(
        monkeypatch,
        provider="azure-openai-responses",
        model_id="gpt-realtime",
        url="wss://my-resource.openai.azure.com/openai/v1/realtime?model=gpt-realtime",
        api="azure-openai-responses",
        key="az-key-999",
    )
    dial_info: dict[str, Any] = {}
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(url: str, headers: dict[str, str], offered: list[str]):
        dial_info["url"] = url
        dial_info["headers"] = dict(headers)
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("azure-openai-responses/gpt-realtime", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        await backend.close()

    asyncio.run(scenario())

    assert dial_info["headers"] == {"api-key": "az-key-999"}
    assert "OpenAI-Beta" not in dial_info["headers"]


def test_codex_subscription_and_missing_api_key_show_clear_api_key_only_notice(monkeypatch):
    dialed = False

    async def fake_dial(_u, _h, _o):
        nonlocal dialed
        dialed = True
        return _FakeUpstream()

    # Case 1: openai-codex subscription provider
    _patch_openai_gateway(
        monkeypatch,
        provider="openai-codex",
        model_id="gpt-realtime-2.1",
        api="openai-codex",
    )

    async def case_codex():
        backend = GatewayRealtimeBackend("openai-codex/gpt-realtime-2.1", dialer=fake_dial)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        msg = str(exc_info.value).lower()
        assert "api key" in msg
        assert "codex" in msg and "chatgpt" in msg
        assert not dialed

    # Case 2: openai provider without an API key (e.g. only signed in via subscription)
    _patch_openai_gateway(monkeypatch, provider="openai", model_id="gpt-realtime-2.1")

    def _no_key(_provider: str) -> str:
        raise GatewayError(400, "invalid_request", "OpenProgram holds no API key for openai: only an API key is sent")

    monkeypatch.setattr(media, "_key", _no_key)

    async def case_no_key():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        msg = str(exc_info.value).lower()
        assert "api key" in msg
        assert "codex" in msg and "chatgpt" in msg
        assert not dialed

    asyncio.run(case_codex())
    asyncio.run(case_no_key())


def test_realtime_live_session_propagates_transcript_role_and_item_metadata():
    class _FakeBackend:
        max_fps = 1.0

        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveEvent] = asyncio.Queue()

        async def connect(self, system_prompt: str, tools: list[dict[str, Any]]) -> None:
            pass

        async def send_audio(self, pcm: bytes, sample_rate: int = 24000) -> None:
            pass

        async def send_frame(self, frame: Frame, *, note: str = "") -> None:
            pass

        async def send_tool_result(self, call_id: str, output: dict[str, Any], *, respond: bool = True) -> None:
            pass

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self) -> None:
            await self.q.put(LiveEvent("closed"))

    async def scenario():
        b = _FakeBackend()
        emitted: list[tuple[str, dict[str, Any]]] = []
        done = asyncio.Event()

        def on_ev(kind: str, data: dict[str, Any]) -> None:
            emitted.append((kind, data))
            if kind == "realtime.transcript" and data.get("role") == "assistant":
                done.set()

        rt = RealtimeLiveSession(
            backend=b,
            ring=FrameRing(),
            executor=LiveExecutor(mode="dry-run"),
            on_event=on_ev,
        )
        await rt.start()
        try:
            await b.q.put(LiveEvent("transcript", text="Hi", role="user", item_id="u1", content_index=0))
            await b.q.put(LiveEvent("transcript", text="Hello!", role="assistant", item_id="a1", content_index=1))
            await asyncio.wait_for(done.wait(), timeout=1.0)
        finally:
            await rt.close()

        transcripts = [d for k, d in emitted if k == "realtime.transcript"]
        assert transcripts == [
            {"text": "Hi", "role": "user", "item_id": "u1", "content_index": 0},
            {"text": "Hello!", "role": "assistant", "item_id": "a1", "content_index": 1},
        ]

    asyncio.run(scenario())


def test_an_unchanged_screen_during_a_step_does_not_hold_the_server():
    """The look at the screen while a step runs waits its interval whether or
    not the screen changed: without it the loop never gave way, and neither
    the step nor a stop could go on."""

    class _Ring(FrameRing):
        looks = 0

        def newest(self):
            self.looks += 1
            # Ends the loop of a pump that never waits, or this test would not end.
            assert self.looks < 200
            return super().newest()

    class _Backend:
        frames = 0

        async def send_frame(self, frame: Frame, *, note: str = "") -> None:
            self.frames += 1

    async def scenario():
        ring, backend = _Ring(), _Backend()
        ring.push(jpeg=b"same", width=640, height=400)
        rt = RealtimeLiveSession(
            backend=backend,
            ring=ring,
            executor=LiveExecutor(mode="dry-run"),
            exec_frame_interval_s=0.05,
        )
        rt._executing_tool = True
        pump = asyncio.create_task(rt._frame_pump())
        done, _ = await asyncio.wait({pump}, timeout=0.3)
        assert not done
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        assert backend.frames == 1
        assert 2 <= ring.looks <= 10

    asyncio.run(scenario())


def test_an_answer_that_failed_and_the_reason_of_a_closed_connection_are_told(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(_u, _h, _o):
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        for msg in (
            {"type": "conversation.item.input_audio_transcription.failed", "error": {"message": "not written down"}},
            {"type": "response.done", "response": {"status": "completed"}},
            {"type": "response.done", "response": {"status": "cancelled", "status_details": {"reason": "turn_detected"}}},
            {"type": "response.done", "response": {"status": "failed", "status_details": {
                "error": {"code": "insufficient_quota", "message": "You exceeded your quota."}}}},
            {"type": "response.done", "response": {"status": "incomplete", "status_details": {"reason": "content_filter"}}},
        ):
            await up.incoming.put(json.dumps(msg))
        await up.incoming.put(gw_rt.Closed(1011, "quota used up"))
        evs = [ev async for ev in backend.events()]
        assert [(ev.kind, ev.code) for ev in evs] == [
            ("answered", ""), ("error", "insufficient_quota"), ("error", "content_filter"), ("closed", "")]
        assert evs[1].text == "You exceeded your quota."
        assert evs[2].text == "not_finished"
        assert evs[3].text == "quota used up"

    asyncio.run(scenario())


class _Voice:
    """A session on the real backend: what the service says, and what is sent to it."""

    def __init__(self, monkeypatch, *, answers=None, **options) -> None:
        _patch_openai_gateway(monkeypatch)
        self.up = _FakeUpstream(auto_updated=True)
        self.ups = [self.up]
        self.asked: list[tuple[str, str]] = []
        self.answers = list(answers or [("started", "")])

        async def dial(_u, _h, _o):
            if self.ups[-1].sent:
                self.ups.append(_FakeUpstream(auto_updated=True))
            return self.ups[-1]

        def on_request(prompt, call_id):
            self.asked.append((self.rt.request_words() or prompt, call_id))
            return self.answers.pop(0)

        self.rt = RealtimeLiveSession(
            backend=GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=dial), ring=FrameRing(),
            executor=LiveExecutor(mode="background"), on_request=on_request, reconnect_backoffs=(0.0,), **options)

    async def says(self, *messages) -> None:
        for message in messages:
            await self.ups[-1].incoming.put(message if isinstance(message, str) else json.dumps(message))
        await _flush_loop(40)

    async def calls(self, call_id: str, name: str, **arguments) -> None:
        await self.says(
            {"type": "response.created"},
            {"type": "response.output_item.done", "item": {
                "type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(arguments)}},
            {"type": "response.done", "response": {"status": "completed"}})

    async def answered(self) -> None:
        await self.says({"type": "response.created"}, {"type": "response.done", "response": {"status": "completed"}})

    def outputs(self) -> dict[str, Any]:
        return {m["item"]["call_id"]: json.loads(m["item"]["output"]) for up in self.ups for m in up.sent
                if m.get("item", {}).get("type") == "function_call_output"}

    def texts(self) -> list[str]:
        return [part["text"] for m in self.ups[-1].sent if m.get("item", {}).get("type") == "message"
                for part in m["item"]["content"] if "text" in part]

    def creates(self) -> int:
        return sum(m["type"] == "response.create" for up in self.ups for m in up.sent)

    def run(self, scenario) -> None:
        async def held():
            await self.rt.start()
            try:
                await asyncio.wait_for(scenario(), timeout=5.0)
            finally:
                await self.rt.close()

        asyncio.run(held())


def test_a_click_from_an_earlier_response_never_moves_to_a_new_window(monkeypatch):
    from openprogram.programs.applications.live_control.elements import WindowTarget
    from openprogram.programs.applications.live_control.executor import ExecResult

    voice = _Voice(monkeypatch)
    sent = []

    async def execute(cmd, frame):
        sent.append((cmd.raw, frame.seq))
        return ExecResult(ok=True, via="test")

    async def scenario():
        rt = voice.rt
        rt.executor.execute = execute

        async def view(wid, title):
            frame = rt.ring.push(jpeg=b"content", width=800, height=600,
                                 window=WindowTarget(1, wid, "Finder", window_title=title))
            assert await rt._show_screen(frame.seq)

        await view(10, "Downloads")
        await voice.says({"type": "response.created"})
        await view(11, "Installer")
        await voice.says({"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "old", "name": "act",
            "arguments": json.dumps({"lines": ["double 540 156"]})}},
            {"type": "response.done", "response": {"status": "completed"}})
        while "old" not in voice.outputs():
            await _flush_loop()
        out = voice.outputs()["old"]
        assert not sent and not out["ok"] and out["view_sent"], out
        assert "Installer" in out["error"]

    voice.run(scenario)


def test_act_finds_labels_and_both_drag_ends_in_one_picture(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import ocr

    voice = _Voice(monkeypatch)
    rt = voice.rt
    sent = []
    rt.ring.push(jpeg=b"files", width=800, height=600, scale=2.0, origin=(-600.0, 75.0))
    texts = [ocr.TextBox("Installer.dmg", 180, 140, 130, 22), ocr.TextBox("Applications", 500, 200, 60, 40),
             ocr.TextBox("Open", 100, 100, 50, 30), ocr.TextBox("Open", 200, 330, 50, 30)]
    monkeypatch.setattr(ocr, "recognize", lambda *_: texts)

    async def execute(cmd, frame):
        sent.append((cmd.verb, cmd.args, frame.origin))
        return ExecResult(ok=True, via="test")

    async def step(line):
        return await rt._handle_tool("act", {"lines": [line]})

    async def run():
        rt.executor.execute = execute
        assert (await step('double "Installer.dmg"'))["ok"]
        assert sent[-1] == ("double", {"x": 245, "y": 151}, (-600.0, 75.0))
        assert (await step('drag "Installer.dmg" "Applications"'))["ok"]
        assert sent[-1][1] == {"x1": 245, "y1": 151, "x2": 530, "y2": 220}
        ambiguous = await step('click "Open"')
        assert not ambiguous["ok"] and "125" in ambiguous["error"] and "225" in ambiguous["error"]
        assert not (await step('double "Missing"'))["ok"]
        assert len(sent) == 2

    asyncio.run(run())


def test_run_task_is_answered_only_when_the_work_has_ended(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        # The words are written down after the call, and are what is handed over.
        await voice.says({"type": "input_audio_buffer.speech_started", "item_id": "u1"},
                         {"type": "input_audio_buffer.speech_stopped", "item_id": "u1"})
        await voice.calls("job", "task", action="start", prompt="open a mail")
        assert voice.asked == []
        await voice.says({"type": "conversation.item.input_audio_transcription.completed", "item_id": "u1",
                          "transcript": "Write a mail to Ann."})
        assert voice.asked == [("Write a mail to Ann.", "job")]
        assert voice.outputs() == {} and voice.creates() == 0
        voice.rt._speech_gap_s = 0.0
        await asyncio.to_thread(voice.rt.finish_call, "job", "failed", "The mail is not sent.")
        await _flush_loop(40)
        result = voice.outputs()["job"]
        assert result["status"] == "failed" and result["result"] == "The mail is not sent."
        assert "did not work" in result["note"]
        assert voice.creates() == 1

    voice.run(scenario)


def test_a_second_request_steers_and_is_answered_at_once(monkeypatch):
    voice = _Voice(monkeypatch, answers=[("started", ""), ("steered", "")])

    async def scenario():
        await voice.calls("job", "task", action="start", prompt="write a mail")
        await voice.calls("more", "task", action="start", prompt="to Ann")
        assert [call for _, call in voice.asked] == ["job", "more"]
        assert voice.outputs() == {
            "more": {"status": "steered", "note": "Your current task has the update. No new outcome yet. Answer any independent question with a direct tool."}}
        assert voice.creates() == 1

    voice.run(scenario)


def test_another_tool_is_answered_while_the_work_goes_on(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        await voice.calls("job", "task", action="start", prompt="write a mail")
        await voice.calls("step", "act", lines=['open "Mail"'])
        assert "task in progress" in voice.outputs()["step"]["error"]
        assert voice.creates() == 1
        await voice.answered()
        await voice.calls("hush", "remain_silent")
        assert voice.outputs()["hush"] == {} and voice.creates() == 1
        assert "job" not in voice.outputs()

    voice.run(scenario)


def test_progress_is_told_and_does_not_make_the_model_speak(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        await voice.calls("job", "task", action="start", prompt="write a mail")
        await asyncio.to_thread(voice.rt.progress, "Opening Mail")
        await _flush_loop()
        assert voice.texts() == ["[BACKEND] Opening Mail"] and voice.creates() == 0

    voice.run(scenario)


def test_a_result_for_a_call_of_a_lost_connection_is_told_in_a_message(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        await voice.calls("job", "task", action="start", prompt="write a mail")
        await voice.says("__CLOSE__")
        while voice.rt._conn_gen == 0:
            await asyncio.sleep(0)
        voice.rt.finish_call("job", "done", "The mail is sent.")
        while voice.creates() == 0:
            await asyncio.sleep(0)
        assert voice.outputs() == {} and voice.texts()[-1].startswith("[BACKEND] ")
        assert "status done" in voice.texts()[-1] and "The mail is sent." in voice.texts()[-1]

    voice.run(scenario)


def _speech(item: str) -> list[dict[str, Any]]:
    return [{"type": "input_audio_buffer.speech_started", "item_id": item},
            {"type": "input_audio_buffer.speech_stopped", "item_id": item}]


def _words(item: str, text: str) -> dict[str, Any]:
    return {"type": "conversation.item.input_audio_transcription.completed", "item_id": item, "transcript": text}


def test_a_late_stop_ends_the_work_and_not_the_newer_request(monkeypatch):
    told = []
    commands: list[str] = []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: told.append((kind, data.get("item_id"))),
                   on_voice_command=lambda action, _text: commands.append(action))

    async def scenario():
        await voice.says(*_speech("u1"), *_speech("u2"), _words("u1", "Stop."))
        assert [item for kind, item in told if kind == "realtime.late_stop"] == ["u1"] and commands == []
        await voice.says(_words("u2", "Open notes."))
        await voice.calls("job", "task", action="start", prompt="open notes")
        assert voice.asked == [("Open notes.", "job")]

    voice.run(scenario)


def test_a_late_stop_leaves_a_newer_observation_in_flight(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    voice = _Voice(monkeypatch)
    reading, finish = asyncio.Event(), asyncio.Event()

    async def read(cmd, frame):
        reading.set()
        await finish.wait()
        return ExecResult(ok=True, via="page", observed={"page": "Current tab"})

    voice.rt.executor.execute = read

    async def scenario():
        await voice.says(*_speech("u1"), *_speech("u2"), _words("u2", "Read this page."))
        await voice.calls("page", "act", lines=["page read"])
        await reading.wait()
        await voice.says(_words("u1", "Stop."))
        finish.set()
        await _flush_loop(40)
        assert voice.outputs()["page"]["page"] == "Current tab" and voice.creates() == 1

    voice.run(scenario)


def test_words_that_were_dealt_with_are_not_in_the_next_request(monkeypatch):
    told: list[str] = []
    voice = _Voice(monkeypatch, answers=[("started", ""), ("steered", "")], on_event=lambda kind, _data: told.append(kind))

    async def scenario():
        await voice.says(*_speech("u1"), _words("u1", "Did you feed the cat?"))
        await voice.calls("hush", "remain_silent")
        assert told.count("realtime.silent") == told.count("realtime.dealt_with") == 1
        await voice.says(*_speech("u2"), _words("u2", "What is this?"))
        await voice.answered()
        assert told.count("realtime.dealt_with") == 2
        await voice.says(*_speech("u3"), _words("u3", "Open notes."))
        await voice.calls("job", "task", action="start", prompt="open notes")
        assert voice.asked == [("Open notes.", "job")]
        await voice.answered()
        assert told.count("realtime.dealt_with") == 2  # it was for the work
        await voice.says(*_speech("u4"), _words("u4", ""))
        assert told.count("realtime.dealt_with") == 3  # a noise

    voice.run(scenario)


def test_a_typed_instruction_ends_a_stop(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        voice.rt.halt()
        voice.rt.accept()
        voice.rt.finish_call("", "done", "Notes is open.")
        while not voice.texts():
            await asyncio.sleep(0)
        await _flush_loop()
        assert voice.creates() == 1

    voice.run(scenario)


def test_what_was_not_told_is_there_for_the_next_connection(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        voice.rt._reconnecting = True
        voice.rt.finish_call("job", "done", "The mail is sent.")
        await voice.rt._cleanup_after_failure("gone")
        voice.rt.finish_call("other", "stopped", "")
        voice.rt.notify_when_idle("Go on.")
        await voice.rt.close()
        result, note = voice.rt.waiting_notes()
        assert "The mail is sent." in result and note == "Go on."
        assert voice.rt.waiting_notes() == []

    voice.run(scenario)


@pytest.mark.parametrize("mode", ["background", "dry-run"])
def test_earlier_work_is_told_at_every_connection_and_looked_up_when_asked_for(monkeypatch, mode):
    threads: set[int] = set()

    def background() -> str:
        threads.add(threading.get_ident())
        return f"<startup_context>{len(voice.ups)}</startup_context>"

    def recall(query: str) -> str:
        threads.add(threading.get_ident())
        if query == "broken":
            raise RuntimeError("no store")
        return f"found {query}"

    voice = _Voice(monkeypatch, background=background, on_recall=recall)
    voice.rt.executor.mode = mode

    async def until(there) -> None:
        while not there():
            await asyncio.sleep(0.001)

    async def scenario():
        asked = voice.up.sent[0]["session"]
        assert "<startup_context>" in asked["instructions"] and "with recall" in asked["instructions"]
        assert ("remember ..." in asked["instructions"]) is (mode != "dry-run")
        assert "recall" in {tool["name"] for tool in asked["tools"]}
        await voice.calls("r1", "recall", query="mail")
        await until(lambda: "r1" in voice.outputs())
        assert voice.outputs()["r1"] == {"ok": True, "found": "found mail"} and voice.creates() == 1
        await voice.answered()
        await voice.calls("r2", "recall", query="broken")
        await until(lambda: "r2" in voice.outputs())
        assert voice.outputs()["r2"]["ok"] is False
        await voice.says("__CLOSE__")
        await until(lambda: voice.rt._conn_gen == 1)
        assert "<startup_context>" in voice.ups[-1].sent[0]["session"]["instructions"]
        assert threading.get_ident() not in threads

    voice.run(scenario)


def test_handoff_and_reconnect_each_use_one_copy_of_recent_speech(monkeypatch):
    reads = []

    def background():
        reads.append(True)
        return "Move the orange square. (steps: drag 1 2 3 4)"

    voice = _Voice(monkeypatch, background=background)
    voice.rt.remember([{"role": "user", "item_id": "a", "text": "Move the orange square."}])

    async def scenario():
        await voice.says("__CLOSE__")
        while voice.rt._conn_gen < 1:
            await asyncio.sleep(0.001)
        for connection in voice.ups:
            instructions = connection.sent[0]["session"]["instructions"]
            assert instructions.count("Move the orange square.") == 1
            assert "drag 1 2 3 4" not in instructions
        assert not reads

    voice.run(scenario)


def test_act_works_only_when_its_effect_is_seen(monkeypatch):
    from openprogram.programs.applications.live_control import realtime
    from openprogram.programs.applications.live_control.executor import ExecResult

    monkeypatch.setattr(realtime, "SETTLE_S", 0.0)
    ran: list[str] = []

    async def scenario():
        pictures = iter([b"one", b"one", b"one", b"two"])
        rt = RealtimeLiveSession(
            backend=object(), ring=FrameRing(), executor=LiveExecutor(mode="background"),
            look=lambda: Frame(seq=1, ts=0.0, jpeg=next(pictures), width=1, height=1))

        async def execute(cmd, _frame):
            ran.append(cmd.raw)
            return ExecResult(ok=True, via="mock")

        rt.executor.execute = execute

        async def step(line):
            return await rt._handle_tool("act", {"lines": [line]})

        for line in ("click 1 1", 'type "x"', "page click e1", 'open "Mail"\nscroll 1 1 0 9', ""):
            assert (await step(line))["ok"] is False
        assert ran == []
        assert (await step("scroll 1 1 0 9"))["error"] == "nothing changed on the screen"
        assert (await step("scroll 1 1 0 9"))["ok"] is True

    asyncio.run(scenario())


def test_a_failed_answer_is_asked_for_again_and_the_answer_to_speech_is_waited_for(monkeypatch):
    from openprogram.programs.applications.live_control import realtime

    _patch_openai_gateway(monkeypatch)
    monkeypatch.setattr(realtime, "_retry_delay", lambda _failed, _attempt: 0)
    up = _FakeUpstream(auto_updated=True)

    async def fake_dial(_u, _h, _o):
        return up

    def creates():
        return sum(1 for m in up.sent if m["type"] == "response.create")

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=fake_dial)
        await backend.connect("sys", TOOLS)
        seen: list[LiveEvent] = []

        async def pump():
            async for ev in backend.events():
                seen.append(ev)

        async def says(*messages):
            for message in messages:
                await up.incoming.put(json.dumps(message))
            await _flush_loop()
            await _flush_loop()

        task = asyncio.create_task(pump())
        failed = {"type": "response.done", "response": {"status": "failed", "status_details": {
            "error": {"code": "rate_limit_exceeded", "message": "Please try again in 1.2s."}}}}
        try:
            for attempt in range(1, realtime.ANSWER_RETRIES + 1):
                await says({"type": "response.created"}, failed)
                assert creates() == attempt and not seen
            await says({"type": "response.created"}, failed)
            assert creates() == realtime.ANSWER_RETRIES and [ev.code for ev in seen] == ["rate_limit_exceeded"]
            # The service answers what was said by itself; a result that comes meanwhile waits for that answer.
            await says({"type": "input_audio_buffer.speech_stopped"}, {"type": "input_audio_buffer.committed"})
            assert seen[-1].kind == "speech_stopped"
            await backend.send_tool_result("c1", {"ok": True}, respond=True)
            assert creates() == realtime.ANSWER_RETRIES
            await says({"type": "response.created"}, {"type": "response.done", "response": {"status": "completed"}})
            assert creates() == realtime.ANSWER_RETRIES + 1
        finally:
            await backend.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_the_wait_the_service_names_is_kept():
    from openprogram.programs.applications.live_control.realtime import _retry_delay

    assert _retry_delay(LiveEvent("error", text="Please try again in 1.5s."), 0) == pytest.approx(1.6)
    assert _retry_delay(LiveEvent("error", text="Please try again in 250ms."), 0) == pytest.approx(0.35)
    assert [_retry_delay(LiveEvent("error", text="busy"), n) for n in range(3)] == [1.0, 2.0, 4.0]


def test_an_independent_observation_returns_before_a_running_task(monkeypatch):
    voice = _Voice(monkeypatch)

    async def read(steps, stopped, **_):
        assert not stopped()
        assert steps == [{"app": "Steam", "op": "watch"}, {"app": "Steam", "op": "read"}]
        return {"ok": True, "results": [{"app": "Steam", "window": 3, "ok": True}]}

    monkeypatch.setattr(voice.rt._windows, "run", read)

    async def scenario():
        await voice.calls("job", "task", action="start", prompt="Review the file")
        await voice.calls("check", "look", apps=["Steam"], read=True)
        assert voice.outputs()["check"]["ok"], voice.outputs()
        assert voice.outputs()["check"]["results"][0]["window"] == 3
        assert voice.creates() == 1
        await voice.answered()
        await voice.calls("mixed", "act", app="Notes", lines=["click 0123abcd"])
        assert not voice.outputs()["mixed"]["ok"]
        assert voice.asked == [("Review the file", "job")]
        assert "job" not in voice.outputs()
        await voice.answered()
        voice.rt._speech_gap_s = 0
        voice.rt.finish_call("job", "done", "No changes needed.")
        await _flush_loop(40)
        assert voice.outputs()["job"]["result"] == "No changes needed."
        assert voice.creates() == 3

    voice.run(scenario)


def test_later_speech_cannot_be_attached_to_an_earlier_pending_turn(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        await voice.says(*_speech("u1"))
        await voice.calls("old", "task", action="start", prompt="first task")
        assert voice.rt._awaiting_transcript
        await voice.says(*_speech("u2"), _words("u2", "只检查日历。"))
        assert "interrupted" in voice.outputs()["old"]["error"] and not voice.asked
        await voice.says(_words("u1", "整理文稿。"))
        await voice.calls("new", "task", action="start", prompt="check calendar")
        assert voice.asked == [("只检查日历。", "new")]

    voice.run(scenario)


def test_stop_during_the_picture_before_scroll_prevents_dispatch(monkeypatch):
    voice = _Voice(monkeypatch)
    taking, release = asyncio.Event(), asyncio.Event()

    async def picture():
        taking.set()
        await release.wait()

    async def forbidden(*_):
        raise AssertionError("sent a scroll after stop")

    voice.rt._picture = picture
    voice.rt.executor.execute = forbidden

    async def scenario():
        await voice.calls("scroll", "act", lines=["scroll 3 5 0 100"])
        await taking.wait()
        await voice.says(*_speech("u1"), _words("u1", "停。"))
        release.set()
        await _flush_loop(40)
        assert "interrupted" in voice.outputs()["scroll"]["error"]

    voice.run(scenario)


def test_complete_call_can_run_before_response_done_but_only_once(monkeypatch):
    seen = []

    async def manage(args, stopped):
        assert not stopped()
        seen.append(args)
        return {"ok": True, "tasks": []}

    voice = _Voice(monkeypatch, on_tasks=manage)

    async def scenario():
        item = {"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "call1", "name": "task", "arguments": '{"action":"list"}'}}
        await voice.says({"type": "response.created"},
                         {"type": "response.function_call_arguments.delta", "call_id": "call1", "delta": '{"action":'})
        assert not seen
        await voice.says(item)
        assert seen == [{"action": "list"}]
        await voice.says(item, {"type": "response.done", "response": {"status": "completed"}})
        assert seen == [{"action": "list"}]
        assert voice.creates() == 1
        await voice.calls("another", "task", action="list")
        assert voice.creates() == 2 and voice.outputs()["another"]["ok"]

    voice.run(scenario)


def test_parallel_windows_replace_their_own_picture_and_clear_on_desktop(monkeypatch):
    from dataclasses import replace

    _patch_openai_gateway(monkeypatch)
    up = _FakeUpstream(auto_updated=True)

    async def dial(*_args):
        return up

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=dial)
        await backend.connect("sys", TOOLS)
        up.sent.clear()
        for i, window in enumerate((71, 42, 71), 1):
            await backend.send_frame(replace(_dummy_frame(i), meta={"background_window": window,
                                                                     "watched_windows": (71, 42)}))
        ids = [m["item"]["id"] for m in up.sent if m["type"] == "conversation.item.create"]
        assert [m["item_id"] for m in up.sent if m["type"] == "conversation.item.delete"] == ids[:1]
        await backend.send_frame(_dummy_frame(4))
        assert sorted(m["item_id"] for m in up.sent if m["type"] == "conversation.item.delete") == sorted(ids)
        await backend.close()

    asyncio.run(scenario())


def test_scroll_binds_the_first_picture_delivered_while_capture_waits(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    voice = _Voice(monkeypatch)
    points = []

    async def picture():
        frame = voice.rt.ring.push(jpeg=b"x", width=300, height=200, origin=(-500, 40), scale=2)
        voice.rt._last_screen = frame
        return frame

    async def execute(cmd, frame):
        points.append(voice.rt.executor._map_point(cmd.args["x"], cmd.args["y"], frame))
        return ExecResult(ok=False, via="test", error="no native input")

    voice.rt._picture, voice.rt.executor.execute = picture, execute

    async def scenario():
        await voice.rt._handle_tool("act", {"lines": ["scroll 40 60 0 100"]})
        assert points == [(-480, 70)]

    asyncio.run(scenario())


def test_first_post_input_change_does_not_wait_for_the_settling_timer(monkeypatch):
    from openprogram.programs.applications.live_control import realtime
    from unittest.mock import Mock
    import time

    def wake():
        # A slow pre-input capture can be pushed after we requested a fresh picture.
        rt.ring.push(jpeg=b"before", width=100, height=100, ts=time.monotonic() - 1)
        asyncio.get_running_loop().call_soon(lambda: rt.ring.push(jpeg=b"after", width=100, height=100))

    look = Mock()
    voice = _Voice(monkeypatch, look=look, wake_capture=wake)
    rt = voice.rt
    monkeypatch.setattr(realtime, "SETTLE_S", 2)

    async def scenario():
        assert await asyncio.wait_for(rt._fresh_view(rt._windows.generation, rt._conn_gen), timeout=0.7)
        assert rt._last_screen.jpeg == b"after"
        look.assert_not_called()

    voice.run(scenario)


def test_a_window_input_belongs_to_the_set_of_frames_at_response_start(monkeypatch):
    from unittest.mock import Mock
    from openprogram.programs.applications.live_control import host
    from openprogram.programs.applications.live_control.window_watch import Watch

    monkeypatch.setattr(host, "system", lambda: "darwin")
    voice = _Voice(monkeypatch)
    rt = voice.rt
    rt.executor.programs = Mock()
    calls = []

    def operate(step, watch, check):
        if step.get("op") == "input":
            calls.append(step)
        return {"_frame": watch.delivered}

    monkeypatch.setattr(rt._windows, "_operate", operate)

    async def scenario():
        watches = [Watch(i, i, "Demo", "org.test") for i in (11, 22)]
        for watch in watches:
            rt._windows.watches.add(watch)
            await rt._deliver_window(watch, Frame(b"initial", 100, 100, 0, 0), lambda: False)
        assert set(dict(rt.backend._shown_source.windows)) == {11, 22}
        await voice.says({"type": "response.created"})
        await rt._deliver_window(watches[0], Frame(b"replacement", 100, 100, 0, 0), lambda: False)
        args = {"app": "Demo", "window": 11, "lines": ["click 10 10"]}
        await voice.says({"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "old", "name": "act", "arguments": json.dumps(args)}},
            {"type": "response.done", "response": {"status": "completed"}})
        while "old" not in voice.outputs():
            await _flush_loop()
        # Dispatch compares the window with the picture this response saw, not with the one that came meanwhile.
        assert [step["_picture"].jpeg for step in calls] == [b"initial"]

    voice.run(scenario)


def _reply_clock(monkeypatch):
    loop = asyncio.get_running_loop()
    offset = 0.0
    actual = loop.time
    monkeypatch.setattr(loop, "time", lambda: actual() + offset)

    async def advance(seconds):
        nonlocal offset
        offset += seconds
        await _flush_loop(10)

    return advance


def test_silent_reply_after_tool_result_reconnects_without_replaying_input(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    events, sent = [], []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: events.append(kind))
    monkeypatch.setattr(GatewayRealtimeBackend, "REPLY_STALL_S", 0.8)

    async def execute(cmd, frame):
        sent.append(cmd.raw)
        return ExecResult(ok=True, via="test")

    async def scenario():
        voice.rt.executor.execute = execute
        advance = _reply_clock(monkeypatch)
        await advance(1.0)
        assert len(voice.ups) == 1  # Idle listening is not a pending answer.
        frame = voice.rt.ring.push(jpeg=b"fixture", width=320, height=200)
        assert await voice.rt._show_screen(frame.seq)
        await voice.calls("first", "act", lines=["click 90 80"])
        while not voice.creates():
            await asyncio.sleep(0)
        assert voice.outputs()["first"]["ok"]
        # Keep the socket open and acknowledge images. Only the model reply is missing.
        await voice.says({"type": "error", "error": {"code": "item_delete_invalid_item_id", "message": "removed"}})
        for _ in range(4):
            await voice.says({"type": "conversation.item.created"})
            await advance(0.22)
        assert "realtime.reconnecting" in events
        while "realtime.reconnected" not in events:
            await asyncio.sleep(0)
        assert len(voice.ups) == 2
        assert not any(m.get("item", {}).get("type") == "function_call_output" for m in voice.ups[-1].sent)
        instructions = voice.ups[-1].sent[0]["session"]["instructions"]
        assert "last click input was already sent" in instructions and "click 90 80" not in instructions
        assert sent == ["click 90 80"]
        assert voice.asked == []
        assert events.count("command.executed") == 1

    voice.run(scenario)


def test_realtime_text_progress_keeps_live_connection_and_silence_at_idle(monkeypatch):
    events = []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: events.append((kind, data)))
    monkeypatch.setattr(GatewayRealtimeBackend, "REPLY_STALL_S", 0.8)

    async def scenario():
        advance = _reply_clock(monkeypatch)
        await voice.says({"type": "input_audio_buffer.committed"}, {"type": "response.created"})
        for word in ("已", "打", "开"):
            await advance(0.35)
            await voice.says({"type": "response.output_text.delta", "item_id": "r1", "delta": word})
        await voice.says({"type": "response.output_text.done", "item_id": "r1", "text": "已打开"},
                         {"type": "response.done", "response": {"status": "completed"}})
        await advance(1.0)
        assert len(voice.ups) == 1
        assert "".join(d["text"] for k, d in events if k == "realtime.transcript") == "已打开"
        assert not any(k == "audio" for k, d in events)

    voice.run(scenario)


def test_microphone_bursts_yield_to_events_without_waiting_or_reordering(monkeypatch):
    voice = _Voice(monkeypatch)

    async def scenario():
        chunks = [bytes([i, 0]) * 960 for i in range(1, 10)]
        sent = []
        at_next_tick = []

        async def send_audio(pcm, sample_rate):
            if not sent:
                asyncio.get_running_loop().call_soon(lambda: at_next_tick.append(len(b"".join(sent))))
            sent.append(pcm)

        monkeypatch.setattr(voice.rt.backend, "send_audio", send_audio)
        for chunk in chunks:
            voice.rt.feed_audio(chunk)
        await _flush_loop(25)
        assert b"".join(sent) == b"".join(chunks)
        assert at_next_tick and 0 < at_next_tick[0] < len(b"".join(chunks))
        assert len(sent) < len(chunks)

    voice.run(scenario)


def test_live_model_skips_compression_without_changing_realtime_proxy(monkeypatch):
    _patch_openai_gateway(monkeypatch)
    compression = []

    async def connect(url, **kwargs):
        compression.append(kwargs["compression"])
        return _FakeUpstream()

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime-2.1")
        await backend.connect("sys", TOOLS)
        await backend.close()
        other = await gw_rt.dial("wss://test.invalid", {}, [])
        await other.close(1000, "done")
        assert compression == [None, "deflate"]

    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    monkeypatch.setattr("openprogram.host.security.http_proxy.proxy_for_url", lambda url: None)
    asyncio.run(scenario())


def test_user_interrupt_and_running_tool_do_not_start_a_silent_reply_reconnect(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    voice = _Voice(monkeypatch)
    monkeypatch.setattr(GatewayRealtimeBackend, "REPLY_STALL_S", 0.8)

    async def scenario():
        advance = _reply_clock(monkeypatch)
        started, release = asyncio.Event(), asyncio.Event()

        async def execute(cmd, frame):
            started.set()
            await release.wait()
            return ExecResult(ok=True, via="test")

        voice.rt.executor.execute = execute
        frame = voice.rt.ring.push(jpeg=b"fixture", width=320, height=200)
        assert await voice.rt._show_screen(frame.seq)
        await voice.calls("once", "act", lines=["click 10 20"])
        await started.wait()
        await advance(1.0)
        assert len(voice.ups) == 1
        release.set()
        while not voice.creates():
            await asyncio.sleep(0)
        await voice.says({"type": "input_audio_buffer.speech_started", "item_id": "next"})
        await advance(1.0)
        assert len(voice.ups) == 1 and not voice.up.closed_args

    voice.run(scenario)


@pytest.mark.parametrize("new_started", [False, True])
def test_old_cancellation_does_not_disarm_the_next_spoken_request(monkeypatch, new_started):
    events = []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: events.append(kind))
    monkeypatch.setattr(GatewayRealtimeBackend, "REPLY_STALL_S", 0.8)

    async def scenario():
        advance = _reply_clock(monkeypatch)
        await voice.says({"type": "response.created", "response": {"id": "old"}},
                         {"type": "input_audio_buffer.speech_started", "item_id": "next"},
                         {"type": "input_audio_buffer.speech_stopped", "item_id": "next"},
                         {"type": "input_audio_buffer.committed", "item_id": "next"})
        if new_started:
            await voice.says({"type": "response.created", "response": {"id": "new"}})
        await voice.says({"type": "response.done", "response": {"id": "old", "status": "cancelled"}})
        await advance(1.0)
        assert "realtime.reconnecting" in events
        assert "realtime.answered" not in events

    voice.run(scenario)


def test_drop_between_click_and_picture_does_not_send_arguments_on_reconnect(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    sent, events = [], []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: events.append(kind))

    async def execute(cmd, frame):
        sent.append(cmd.raw)
        return ExecResult(ok=True, via="test")

    async def scenario():
        checking, resume = asyncio.Event(), asyncio.Event()

        async def picture(*args, **kwargs):
            checking.set()
            await resume.wait()
            return False

        voice.rt.executor.execute = execute
        monkeypatch.setattr(voice.rt, "_fresh_view", picture)
        frame = voice.rt.ring.push(jpeg=b"fixture", width=320, height=200)
        assert await voice.rt._show_screen(frame.seq)
        await voice.calls("once", "act", lines=["click 90 80"])
        await checking.wait()
        await voice.says("__CLOSE__")
        while "realtime.reconnected" not in events:
            await asyncio.sleep(0)
        resume.set()
        while voice.rt._result_due:
            await asyncio.sleep(0)
        fresh = voice.ups[-1].sent
        assert "click 90 80" not in json.dumps(fresh)
        assert "last click input was already sent" in fresh[0]["session"]["instructions"]
        assert sent == ["click 90 80"] and len(voice.ups) == 2

    voice.run(scenario)


def test_interrupted_response_never_contributes_text_or_clicks_to_a_new_response(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    events, sent = [], []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: events.append((kind, data)))

    async def execute(cmd, frame):
        sent.append(cmd.raw)
        return ExecResult(ok=True, via="test")

    async def output(response_id, call_id, line):
        await voice.says({"type": "response.output_text.delta", "response_id": response_id, "delta": call_id},
                         {"type": "response.output_item.done", "response_id": response_id, "item": {
                             "type": "function_call", "status": "completed", "name": "act",
                             "call_id": call_id, "arguments": json.dumps({"lines": [line]})}})

    async def scenario():
        voice.rt.executor.execute = execute
        frame = voice.rt.ring.push(jpeg=b"fixture", width=320, height=200)
        assert await voice.rt._show_screen(frame.seq)
        await voice.says({"type": "response.created", "response": {"id": "old"}},
                         {"type": "input_audio_buffer.speech_started", "item_id": "next"},
                         {"type": "input_audio_buffer.speech_stopped", "item_id": "next"},
                         {"type": "input_audio_buffer.committed", "item_id": "next"})
        await output("old", "cancelled", "click 10 10")
        await voice.says({"type": "response.created", "response": {"id": "new"}})
        await output("old", "late", "click 20 20")
        await voice.says({"type": "response.done", "response": {"id": "old", "status": "cancelled"}})
        await output("new", "current", "click 30 30")
        while "current" not in voice.outputs():
            await asyncio.sleep(0)
        assert sent == ["click 30 30"]
        assert [d["text"] for k, d in events if k == "realtime.transcript"] == ["current"]
        assert voice.outputs()["current"]["ok"]

    voice.run(scenario)


@pytest.mark.parametrize("operation", ["press", "fill"])
def test_background_control_receipt_survives_silent_reply_without_content(monkeypatch, operation):
    events, sent = [], []
    voice = _Voice(monkeypatch, on_event=lambda kind, data: events.append(kind))
    monkeypatch.setattr(GatewayRealtimeBackend, "REPLY_STALL_S", 0.8)

    async def operate(app, window, steps, stopped, **_):
        sent.extend(steps)
        return {"ok": True, "ran": 1, "app": app, "window": 1, "status": "private result"}

    async def scenario():
        advance = _reply_clock(monkeypatch)
        monkeypatch.setattr(voice.rt._windows, "act", operate)
        line = "click 0123abcd" if operation == "press" else 'fill 0123abcd "private input"'
        await voice.calls("once", "act", app="Demo", lines=[line])
        assert voice.outputs()["once"]["ok"]
        await advance(1.0)
        while "realtime.reconnected" not in events:
            await asyncio.sleep(0)
        fresh = voice.ups[-1].sent
        assert f"window {operation}" in fresh[0]["session"]["instructions"]
        assert all(value not in json.dumps(fresh) for value in ("0123abcd", "private result", "private input"))
        assert [step["op"] for step in sent] == [operation]

    voice.run(scenario)
