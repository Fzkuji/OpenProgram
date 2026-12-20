"""Unit tests for OpenAI Realtime GA protocol in GatewayRealtimeBackend (Work Order D1)."""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest

from openprogram.models.gateway import dashscope as gw_ds, key_scope, media, realtime as gw_rt
from openprogram.models.gateway.conversion import GatewayError
from openprogram.programs.applications.live_control.frames import Frame
from openprogram.programs.applications.live_control.realtime import (
    TOOLS,
    GatewayRealtimeBackend,
    LiveEvent,
    RealtimeLiveSession,
)
from openprogram.programs.applications.live_control.decider import LocalDecider
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.safety import SafetyGate
from openprogram.programs.applications.live_control.session import LiveControlError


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
    assert sess["tools"] == TOOLS
    assert sess["output_modalities"] == ["audio"]
    assert sess["audio"] == {
        "input": {
            "format": {"type": "audio/pcm", "rate": 24000},
            "transcription": {"model": "gpt-transcribe"},
            "turn_detection": {
                "type": "semantic_vad",
                "create_response": True,
                "interrupt_response": True,
            },
        },
        "output": {
            "format": {"type": "audio/pcm", "rate": 24000},
            "voice": backend_default_voice(sess),
        },
    }
    # Legacy beta top-level fields must be absent
    for legacy_key in ("input_audio_format", "output_audio_format", "input_audio_transcription", "turn_detection"):
        assert legacy_key not in sess


def backend_default_voice(sess: dict[str, Any]) -> str:
    voice = sess["audio"]["output"]["voice"]
    assert isinstance(voice, str) and voice
    return voice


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
            "arguments": json.dumps({"lines": ["click 10 20"]}),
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
                "arguments": json.dumps({"lines": ["click 10 20"]}),
            },
        }))
        await up.incoming.put("__CLOSE__")

        evs = [ev async for ev in backend.events()]
        tool_evs = [ev for ev in evs if ev.kind == "tool_call"]
        assert len(tool_evs) == 1
        assert tool_evs[0].call_id == "call_1"
        assert tool_evs[0].name == "act"
        assert tool_evs[0].arguments == {"lines": ["click 10 20"]}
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
            gate=SafetyGate(LocalDecider(), live=False),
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
