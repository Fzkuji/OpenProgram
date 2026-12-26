"""Unit tests for Gemini Live realtime backend (Work Order D3)."""
from __future__ import annotations

import asyncio
import base64
import struct
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types as genai_types

from openprogram.models.gateway import key_scope, media
from openprogram.models.gateway.conversion import GatewayError
from openprogram.programs.applications.live_control import realtime
from openprogram.programs.applications.live_control.decider import LocalDecider
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.gemini_live import (
    DEFAULT_API_VERSION,
    DEFAULT_IDLE_DISCONNECT_S,
    DEFAULT_MODEL_ID,
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    GeminiLiveBackend,
    is_gemini_realtime_model,
    parse_gemini_model_ref,
)
from openprogram.programs.applications.live_control.realtime import (
    TOOLS,
    GatewayRealtimeBackend,
    LiveEvent,
    RealtimeLiveSession,
)
from openprogram.programs.applications.live_control.session import (
    LiveControlError,
    LiveControlSession,
)


class _FakeGeminiSession:
    """In-memory stand-in for google.genai.live.AsyncSession."""

    def __init__(self) -> None:
        self.realtime_inputs: list[dict[str, Any]] = []
        self.tool_responses: list[Any] = []
        self.client_contents: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = False
        self.closed_event = asyncio.Event()
        self.enter_count = 0
        self.exit_count = 0

    async def __aenter__(self) -> _FakeGeminiSession:
        self.enter_count += 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.exit_count += 1
        self.closed = True
        self.closed_event.set()
        await self.incoming.put("__EOF__")

    async def send_realtime_input(self, **kwargs: Any) -> None:
        if self.closed:
            raise RuntimeError("session closed")
        self.realtime_inputs.append(dict(kwargs))

    async def send_tool_response(self, *, function_responses: Any) -> None:
        if self.closed:
            raise RuntimeError("session closed")
        self.tool_responses.append(function_responses)

    async def send_client_content(self, **kwargs: Any) -> None:
        if self.closed:
            raise RuntimeError("session closed")
        self.client_contents.append(dict(kwargs))

    async def receive(self):
        """Mimic google-genai AsyncSession.receive(): yields until turn_complete or close."""
        while True:
            item = await self.incoming.get()
            if item == "__EOF__":
                return
            if isinstance(item, BaseException):
                raise item
            yield item
            sc = getattr(item, "server_content", None)
            if sc is None and isinstance(item, dict):
                sc = item.get("server_content")
            if sc is not None:
                tc = getattr(sc, "turn_complete", None)
                if tc is None and isinstance(sc, dict):
                    tc = sc.get("turn_complete")
                if tc:
                    return


def _patch_google_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    key: str = "AIza-test-gemini-key",
    allowed: str = "allowed",
) -> None:
    monkeypatch.setattr(media, "_key", lambda provider: key)
    monkeypatch.setattr(key_scope, "key_allows", lambda owner, ref: allowed)


def _dummy_frame(seq: int) -> Frame:
    return Frame(
        seq=seq,
        ts=float(seq),
        jpeg=f"\xff\xd8fake-jpeg-{seq}\xff\xd9".encode("latin1"),
        width=640,
        height=400,
    )


async def _flush(turns: int = 8) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# 1. open_gemini_live_session() contract in google.py
# ---------------------------------------------------------------------------


def test_open_gemini_live_session_defaults_to_gemini_live_1_and_accepts_api_version(monkeypatch):
    from openprogram.models.providers.adapters.google import google as google_adapter
    from openprogram.models.providers.http_transport import http_client as hc

    captured: dict[str, Any] = {}

    class _FakeLive:
        def connect(self, *, model: str, config: dict[str, Any]):
            captured["model"] = model
            captured["config"] = config
            return "fake-cm"

    class _FakeClient:
        def __init__(self, *, api_key: str | None, http_options: Any) -> None:
            captured["api_key"] = api_key
            captured["api_version"] = http_options.api_version
            captured["base_url"] = http_options.base_url
            self.aio = SimpleNamespace(live=_FakeLive())

    class _FakeHttpOptions:
        base_url: str = ""
        api_version: str = ""

    monkeypatch.setattr(hc, "build_google_http_options", lambda *_a, **_kw: _FakeHttpOptions())
    import google.genai as genai_mod

    monkeypatch.setattr(genai_mod, "Client", _FakeClient)

    async def scenario():
        cm1 = await google_adapter.open_gemini_live_session(api_key="k1")
        assert cm1 == "fake-cm"
        assert captured["model"] == "gemini-live-1"
        assert captured["api_version"] == "v1beta"
        assert captured["api_key"] == "k1"
        assert captured["config"] == {"response_modalities": ["AUDIO"]}

        cm2 = await google_adapter.open_gemini_live_session(
            "gemini-4-live",
            api_key="k2",
            config={"response_modalities": ["AUDIO"], "thinking_config": {"thinking_level": "minimal"}},
            api_version="v1alpha",
        )
        assert cm2 == "fake-cm"
        assert captured["model"] == "gemini-4-live"
        assert captured["api_version"] == "v1alpha"
        assert captured["api_key"] == "k2"

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. Model selection & session.py routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("google/gemini-live-1", True),
        ("google/gemini-4-live", True),
        ("openprogram/google/gemini-live-1", True),
        ("gemini/gemini-live-1", True),
        ("gemini-live-1", True),
        ("gemini-4-live", True),
        ("gemini-2.5-flash-native-audio-preview-12-2025", True),
        ("openai/gpt-realtime-2.1", False),
        ("azure-openai-responses/gpt-realtime", False),
        ("openrouter/google/gemini-2.5-pro", False),
        ("anthropic/claude-sonnet-4-5", False),
        ("dashscope/qwen-audio-3.0-realtime-plus", False),
        ("", False),
    ],
)
def test_is_gemini_realtime_model_classification(ref: str, expected: bool):
    assert is_gemini_realtime_model(ref) is expected


def test_parse_gemini_model_ref_defaults_and_normalization():
    assert parse_gemini_model_ref("") == ("google", DEFAULT_MODEL_ID)
    assert parse_gemini_model_ref("google/gemini-live-1") == ("google", "gemini-live-1")
    assert parse_gemini_model_ref("openprogram/google/gemini-4-live") == ("google", "gemini-4-live")
    assert parse_gemini_model_ref("gemini-live-1") == ("google", "gemini-live-1")
    assert parse_gemini_model_ref("gemini/gemini-4-live") == ("google", "gemini-4-live")


def test_live_control_session_selects_gemini_or_openai_backend_by_model(monkeypatch):
    created: list[str] = []

    async def fake_gemini_connect(self, system_prompt, tools):
        created.append(f"gemini:{self.model_ref}")

    async def fake_gemini_events(self):
        await asyncio.Event().wait()
        if False:
            yield LiveEvent("closed")

    async def fake_gemini_close(self):
        pass

    async def fake_openai_connect(self, system_prompt, tools):
        created.append(f"openai:{self.model_ref}")

    async def fake_openai_events(self):
        await asyncio.Event().wait()
        if False:
            yield LiveEvent("closed")

    async def fake_openai_close(self):
        pass

    monkeypatch.setattr(GeminiLiveBackend, "connect", fake_gemini_connect)
    monkeypatch.setattr(GeminiLiveBackend, "events", fake_gemini_events)
    monkeypatch.setattr(GeminiLiveBackend, "close", fake_gemini_close)
    monkeypatch.setattr(GatewayRealtimeBackend, "connect", fake_openai_connect)
    monkeypatch.setattr(GatewayRealtimeBackend, "events", fake_openai_events)
    monkeypatch.setattr(GatewayRealtimeBackend, "close", fake_openai_close)

    async def scenario():
        s_gem = LiveControlSession(
            mode="dry-run",
            transport="realtime",
            realtime_model="google/gemini-live-1",
            start_capture=False,
            start_input_tap=False,
        )
        await s_gem.start()
        assert isinstance(s_gem._realtime.backend, GeminiLiveBackend)
        await s_gem.stop()

        s_oai = LiveControlSession(
            mode="dry-run",
            transport="realtime",
            realtime_model="openai/gpt-realtime-2.1",
            start_capture=False,
            start_input_tap=False,
        )
        await s_oai.start()
        assert isinstance(s_oai._realtime.backend, GatewayRealtimeBackend)
        await s_oai.stop()

    asyncio.run(scenario())
    assert created == ["gemini:google/gemini-live-1", "openai:openai/gpt-realtime-2.1"]


# ---------------------------------------------------------------------------
# 3. Handshake, config contract, key lookup, and errors
# ---------------------------------------------------------------------------


def test_connect_builds_spec_compliant_config_validated_by_genai_sdk(monkeypatch):
    _patch_google_gateway(monkeypatch, key="AIza-real-key-123")
    opened: list[dict[str, Any]] = []
    fake_sess = _FakeGeminiSession()

    async def fake_opener(model_id: str, *, api_key: str | None, config: dict[str, Any], api_version: str):
        opened.append({
            "model_id": model_id,
            "api_key": api_key,
            "config": config,
            "api_version": api_version,
        })
        return fake_sess

    async def scenario():
        backend = GeminiLiveBackend(
            "google/gemini-live-1",
            voice="Kore",
            session_opener=fake_opener,
            idle_disconnect_s=0,
        )
        assert backend.max_fps == 1.0
        assert backend.input_sample_rate == INPUT_SAMPLE_RATE == 16000
        assert backend.output_sample_rate == OUTPUT_SAMPLE_RATE == 24000
        assert GeminiLiveBackend("google/gemini-live-1").idle_disconnect_s == DEFAULT_IDLE_DISCONNECT_S == 100.0
        await backend.connect("Live system instructions", TOOLS)
        await backend.close()

    asyncio.run(scenario())

    assert len(opened) == 1
    call = opened[0]
    assert call["model_id"] == "gemini-live-1"
    assert call["api_key"] == "AIza-real-key-123"
    assert call["api_version"] == DEFAULT_API_VERSION == "v1beta"

    cfg = call["config"]
    assert cfg["response_modalities"] == ["AUDIO"]
    assert cfg["thinking_config"] == {"thinking_level": "minimal"}
    assert cfg["context_window_compression"] == {"sliding_window": {}}
    assert cfg["session_resumption"] == {}
    assert "transparent" not in cfg["session_resumption"]
    assert cfg["input_audio_transcription"] == {}
    assert cfg["output_audio_transcription"] == {}
    assert cfg["system_instruction"] == {"parts": [{"text": "Live system instructions"}]}
    assert cfg["speech_config"] == {"voice_config": {"prebuilt_voice_config": {"voice_name": "Kore"}}}

    decls = {d["name"]: d for d in cfg["tools"][0]["function_declarations"]}
    assert decls["run_task"]["behavior"] == "BLOCKING"
    assert decls["quick_step"]["behavior"] == "BLOCKING"
    assert decls["annotate"]["behavior"] == "NON_BLOCKING"
    assert decls["remain_silent"]["behavior"] == "NON_BLOCKING"

    # Must validate cleanly against the real installed google-genai Pydantic schema
    validated = genai_types.LiveConnectConfig.model_validate(cfg)
    assert validated.thinking_config is not None
    assert validated.context_window_compression is not None
    assert validated.context_window_compression.sliding_window is not None


def test_connect_rejects_missing_api_key_and_disabled_model_without_opening(monkeypatch):
    opened = False

    async def fake_opener(*_a, **_kw):
        nonlocal opened
        opened = True
        return _FakeGeminiSession()

    # Case 1: Disabled model
    _patch_google_gateway(monkeypatch, allowed=key_scope.DISABLED)

    async def case_disabled():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        assert exc_info.value.code == "model_disabled"
        assert exc_info.value.status_code == 403
        assert not opened

    asyncio.run(case_disabled())

    # Case 2: Missing Google API key
    monkeypatch.setattr(key_scope, "key_allows", lambda _o, _r: "allowed")

    def _no_key(provider: str) -> str:
        raise GatewayError(400, "invalid_request", f"no API key for {provider}")

    monkeypatch.setattr(media, "_key", _no_key)

    async def case_no_key():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener)
        with pytest.raises(LiveControlError) as exc_info:
            await backend.connect("sys", TOOLS)
        assert exc_info.value.code == "realtime_api_key_required"
        assert "google" in str(exc_info.value).lower() or "gemini" in str(exc_info.value).lower()
        assert not opened

    asyncio.run(case_no_key())


def test_connect_handles_timeout_and_connection_error(monkeypatch):
    _patch_google_gateway(monkeypatch)

    class _SlowCM:
        async def __aenter__(self):
            await asyncio.Event().wait()
            return _FakeGeminiSession()

        async def __aexit__(self, *args):
            pass

    async def slow_opener(*_a, **_kw):
        return _SlowCM()

    async def broken_opener(*_a, **_kw):
        raise OSError("network unreachable")

    async def scenario():
        b_timeout = GeminiLiveBackend(
            "google/gemini-live-1",
            session_opener=slow_opener,
            connect_timeout_s=0.02,
            idle_disconnect_s=0,
        )
        with pytest.raises(LiveControlError) as exc_to:
            await b_timeout.connect("sys", TOOLS)
        assert exc_to.value.code == "realtime_connect_timeout"
        assert exc_to.value.status_code == 504

        b_err = GeminiLiveBackend(
            "google/gemini-live-1",
            session_opener=broken_opener,
            idle_disconnect_s=0,
        )
        with pytest.raises(LiveControlError) as exc_err:
            await b_err.connect("sys", TOOLS)
        assert exc_err.value.code == "realtime_connect_failed"
        assert "network unreachable" in str(exc_err.value)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Audio (16kHz in / 24kHz out), image frames, and multi-part server events
# ---------------------------------------------------------------------------


def test_audio_16k_passthrough_24k_resample_and_image_frames(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    pcm_16k = struct.pack("<8h", 0, 100, 200, 300, 400, 500, 600, 700)
    # 24 samples at 24kHz -> 16 samples at 16kHz (32 bytes)
    pcm_24k = struct.pack("<24h", *[i * 100 for i in range(24)])

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        await backend.connect("sys", TOOLS)
        await backend.send_audio(pcm_16k, 16000)
        await backend.send_audio(pcm_24k, 24000)
        await backend.send_frame(_dummy_frame(1), note="changed_region=(0,0,10,10) frac=0.10")
        await backend.close()

    asyncio.run(scenario())

    assert len(sess.realtime_inputs) == 3
    # 1. Native 16kHz passes through untouched under `audio` key (never `media`)
    first = sess.realtime_inputs[0]
    assert list(first.keys()) == ["audio"]
    assert first["audio"]["mime_type"] == "audio/pcm;rate=16000"
    assert first["audio"]["data"] == pcm_16k

    # 2. 24kHz resampled to 16kHz PCM16 mono
    second = sess.realtime_inputs[1]
    assert list(second.keys()) == ["audio"]
    assert second["audio"]["mime_type"] == "audio/pcm;rate=16000"
    assert len(second["audio"]["data"]) == 16 * 2

    # 3. JPEG sent under `video` key without triggering a user text turn
    third = sess.realtime_inputs[2]
    assert list(third.keys()) == ["video"]
    assert third["video"]["mime_type"] == "image/jpeg"
    assert third["video"]["data"].startswith(b"\xff\xd8")


def test_events_extracts_all_parts_audio_transcripts_and_multi_turn_receive(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    pcm_out_1 = b"\x10\x20\x30\x40"
    pcm_out_2 = b"\x50\x60\x70\x80"

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        await backend.connect("sys", TOOLS)

        # Turn 1: single message containing BOTH audio chunks AND transcripts + turn_complete
        await sess.incoming.put(
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interrupted=False,
                    turn_complete=True,
                    input_transcription=SimpleNamespace(text="Open Safari"),
                    output_transcription=SimpleNamespace(text="Opening Safari."),
                    model_turn=SimpleNamespace(
                        parts=[
                            SimpleNamespace(
                                inline_data=SimpleNamespace(
                                    data=pcm_out_1,
                                    mime_type="audio/pcm;rate=24000",
                                )
                            ),
                            SimpleNamespace(
                                inline_data=SimpleNamespace(
                                    data=base64.b64encode(pcm_out_2).decode("ascii"),
                                    mime_type="audio/pcm;rate=24000",
                                )
                            ),
                        ]
                    ),
                ),
                tool_call=None,
                tool_call_cancellation=None,
                go_away=None,
                session_resumption_update=None,
            )
        )
        # Turn 2: after receive() returns for turn_complete, events() MUST keep reading turn 2!
        await sess.incoming.put(
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interrupted=False,
                    turn_complete=True,
                    input_transcription=None,
                    output_transcription=SimpleNamespace(text="Done."),
                    model_turn=None,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                go_away=None,
                session_resumption_update=None,
            )
        )
        await sess.incoming.put("__EOF__")

        evs = [ev async for ev in backend.events()]
        await backend.close()
        return evs

    evs = asyncio.run(scenario())
    kinds = [e.kind for e in evs]
    assert kinds.count("answered") == 2, "each turn that ends"
    evs = [e for e in evs if e.kind != "answered"]
    assert [e.kind for e in evs] == ["transcript", "transcript", "audio", "audio", "transcript", "closed"]
    assert evs[0].role == "user" and evs[0].text == "Open Safari"
    assert evs[1].role == "assistant" and evs[1].text == "Opening Safari."
    assert evs[2].audio_pcm == pcm_out_1
    assert evs[3].audio_pcm == pcm_out_2
    assert evs[4].role == "assistant" and evs[4].text == "Done."


# ---------------------------------------------------------------------------
# 5. Tool calls, NON_BLOCKING + SILENT scheduling, mode injection, cancellation
# ---------------------------------------------------------------------------


def test_tool_calls_blocking_vs_non_blocking_silent_and_mode_in_result(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()
    current_mode = {"value": "background"}

    async def fake_opener(*_a, **_kw):
        return sess

    async def scenario():
        backend = GeminiLiveBackend(
            "google/gemini-live-1",
            session_opener=fake_opener,
            mode_provider=lambda: current_mode["value"],
            idle_disconnect_s=0,
        )
        await backend.connect("sys", TOOLS)

        await sess.incoming.put(
            SimpleNamespace(
                server_content=None,
                tool_call=SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(id="call_step_1", name="quick_step", args={"line": "scroll 10 20 0 100"}),
                        SimpleNamespace(id="call_hush_1", name="remain_silent", args={}),
                        SimpleNamespace(id="call_ann_1", name="annotate", args={"x": 10, "y": 20, "label": "Here"}),
                    ]
                ),
                tool_call_cancellation=None,
                go_away=None,
                session_resumption_update=None,
            )
        )
        await sess.incoming.put("__EOF__")

        evs = [ev async for ev in backend.events()]
        tool_evs = [e for e in evs if e.kind == "tool_call"]
        assert [(e.call_id, e.name, e.arguments) for e in tool_evs] == [
            ("call_step_1", "quick_step", {"line": "scroll 10 20 0 100"}),
            ("call_hush_1", "remain_silent", {}),
            ("call_ann_1", "annotate", {"x": 10, "y": 20, "label": "Here"}),
        ]

        # Send tool results and switch mode in between (no extra message sent on mode switch)
        await backend.send_tool_result("call_step_1", {"results": [{"ok": True}]})
        current_mode["value"] = "drive"
        await backend.send_tool_result("call_hush_1", {"ok": True})
        await backend.send_tool_result("call_ann_1", {"ok": True})
        await backend.close()

    asyncio.run(scenario())

    assert len(sess.tool_responses) == 3
    assert sess.client_contents == []

    # quick_step (BLOCKING): no scheduling field, mode injected
    r_step = sess.tool_responses[0][0]
    assert r_step["id"] == "call_step_1"
    assert r_step["name"] == "quick_step"
    assert r_step["response"] == {"results": [{"ok": True}], "mode": "background"}
    assert "scheduling" not in r_step

    # remain_silent (NON_BLOCKING): scheduling="SILENT", updated mode injected
    r_hush = sess.tool_responses[1][0]
    assert r_hush["id"] == "call_hush_1"
    assert r_hush["name"] == "remain_silent"
    assert r_hush["response"] == {"ok": True, "mode": "drive"}
    assert r_hush["scheduling"] == "SILENT"

    # annotate (NON_BLOCKING): scheduling="SILENT"
    r_ann = sess.tool_responses[2][0]
    assert r_ann["id"] == "call_ann_1"
    assert r_ann["name"] == "annotate"
    assert r_ann["scheduling"] == "SILENT"


def test_tool_call_cancellation_drops_not_started_and_completes_started_cleanly(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        await backend.connect("sys", TOOLS)

        # Cancel call_2 before it is ever yielded; also cancel call_1 after it has started
        await sess.incoming.put(
            SimpleNamespace(
                server_content=None,
                tool_call=None,
                tool_call_cancellation=SimpleNamespace(ids=["call_2"]),
                go_away=None,
                session_resumption_update=None,
            )
        )
        await sess.incoming.put(
            SimpleNamespace(
                server_content=None,
                tool_call=SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(id="call_1", name="quick_step", args={"line": "scroll 1 1 0 100"}),
                        SimpleNamespace(id="call_2", name="quick_step", args={"line": "scroll 2 2 0 100"}),
                    ]
                ),
                tool_call_cancellation=None,
                go_away=None,
                session_resumption_update=None,
            )
        )

        ev_gen = backend.events()
        ev1 = await ev_gen.__anext__()
        assert ev1.kind == "tool_call" and ev1.call_id == "call_1"

        # Now server cancels call_1 while it is already running (per D2: let it finish, then don't send stale response)
        await sess.incoming.put(
            SimpleNamespace(
                server_content=None,
                tool_call=None,
                tool_call_cancellation=SimpleNamespace(ids=["call_1"]),
                go_away=None,
                session_resumption_update=None,
            )
        )
        await sess.incoming.put("__EOF__")

        rest = [ev async for ev in ev_gen]
        # call_2 was cancelled before starting so it must NEVER be yielded
        assert [e.kind for e in rest] == ["closed"]
        assert backend.is_tool_cancelled("call_1")
        assert backend.is_tool_cancelled("call_2")

        # When call_1 finishes executing and reports its result, backend suppresses stale tool_response
        await backend.send_tool_result("call_1", {"results": [{"ok": True}]})
        assert sess.tool_responses == []
        await backend.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6. Barge-in / server_content.interrupted
# ---------------------------------------------------------------------------


def test_interrupted_maps_to_barge_in_and_integrates_with_realtime_live_session(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        emitted: list[tuple[str, dict[str, Any]]] = []
        barge_in_seen = asyncio.Event()

        def on_ev(kind: str, data: dict[str, Any]) -> None:
            emitted.append((kind, data))
            if kind == "realtime.barge_in":
                barge_in_seen.set()

        rt = RealtimeLiveSession(
            backend=backend,
            ring=FrameRing(),
            executor=LiveExecutor(mode="dry-run"),
            on_event=on_ev,
        )
        await rt.start()
        try:
            await sess.incoming.put(
                SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=True,
                        turn_complete=False,
                        input_transcription=None,
                        output_transcription=None,
                        model_turn=None,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await asyncio.wait_for(barge_in_seen.wait(), timeout=1.0)
        finally:
            await rt.close()

        assert any(k == "realtime.barge_in" for k, _ in emitted)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 7. GoAway + session_resumption_update (mid-tool deferral & immediate reconnect)
# ---------------------------------------------------------------------------


def test_go_away_during_in_flight_tool_finishes_tool_first_then_reconnects_with_handle(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sessions: list[_FakeGeminiSession] = []
    configs: list[dict[str, Any]] = []

    async def fake_opener(model_id: str, *, api_key: str | None, config: dict[str, Any], api_version: str):
        s = _FakeGeminiSession()
        sessions.append(s)
        configs.append(dict(config))
        return s

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        await backend.connect("sys", TOOLS)
        assert len(sessions) == 1
        assert configs[0]["session_resumption"] == {}

        seen: list[LiveEvent] = []
        got_tool = asyncio.Event()
        got_after_reconnect = asyncio.Event()

        async def pump():
            async for ev in backend.events():
                seen.append(ev)
                if ev.kind == "tool_call":
                    got_tool.set()
                if ev.kind == "transcript" and ev.text == "Resumed cleanly":
                    got_after_reconnect.set()

        pump_task = asyncio.create_task(pump())
        try:
            # 1. Server sends resumption handle
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=SimpleNamespace(new_handle="handle_abc_123", resumable=True),
                )
            )
            # 2. Server starts a tool call
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[SimpleNamespace(id="call_99", name="quick_step", args={"line": "scroll 5 5 0 100"})]
                    ),
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await asyncio.wait_for(got_tool.wait(), timeout=1.0)
            assert backend.resume_handle == "handle_abc_123"

            # 3. GoAway arrives WHILE call_99 is still in flight -> must NOT reconnect yet!
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=SimpleNamespace(time_left="30s"),
                    session_resumption_update=None,
                )
            )
            await _flush()
            assert len(sessions) == 1, "must wait for in-flight tool to finish before reconnecting on GoAway"
            assert not sessions[0].closed

            # 4. Tool finishes -> send_tool_result delivers result on session[0], then reconnects with handle!
            await backend.send_tool_result("call_99", {"results": [{"ok": True}]})
            assert len(sessions[0].tool_responses) == 1
            assert len(sessions) == 2
            assert sessions[0].closed
            assert configs[1]["session_resumption"] == {"handle": "handle_abc_123"}
            assert "transparent" not in configs[1]["session_resumption"]

            # 5. Events continue seamlessly on session[1] without a spurious closed event
            await sessions[1].incoming.put(
                SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        turn_complete=True,
                        input_transcription=None,
                        output_transcription=SimpleNamespace(text="Resumed cleanly"),
                        model_turn=None,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await asyncio.wait_for(got_after_reconnect.wait(), timeout=1.0)
            assert all(e.kind != "closed" for e in seen)
        finally:
            await backend.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    asyncio.run(scenario())


def test_go_away_when_idle_reconnects_immediately_and_expires_stale_2h_handle(monkeypatch):
    _patch_google_gateway(monkeypatch)
    now = {"t": 1000.0}
    sessions: list[_FakeGeminiSession] = []
    configs: list[dict[str, Any]] = []

    async def fake_opener(model_id: str, *, api_key: str | None, config: dict[str, Any], api_version: str):
        s = _FakeGeminiSession()
        sessions.append(s)
        configs.append(dict(config))
        return s

    async def scenario():
        backend = GeminiLiveBackend(
            "google/gemini-live-1",
            session_opener=fake_opener,
            idle_disconnect_s=0,
            clock=lambda: now["t"],
        )
        await backend.connect("sys", TOOLS)
        done = asyncio.Event()

        async def pump():
            async for ev in backend.events():
                if ev.kind == "transcript" and ev.text == "Fresh session":
                    done.set()

        pump_task = asyncio.create_task(pump())
        try:
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=SimpleNamespace(new_handle="old_handle", resumable=True),
                )
            )
            await _flush()
            assert backend.resume_handle == "old_handle"

            # Advance clock past 2 hours (7200s) -> handle expired
            now["t"] += 7201.0

            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=SimpleNamespace(time_left="10s"),
                    session_resumption_update=None,
                )
            )
            await _flush(12)
            assert len(sessions) == 2
            assert configs[1]["session_resumption"] == {}

            await sessions[1].incoming.put(
                SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        turn_complete=True,
                        input_transcription=None,
                        output_transcription=SimpleNamespace(text="Fresh session"),
                        model_turn=None,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await asyncio.wait_for(done.wait(), timeout=1.0)
        finally:
            await backend.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 8. 100s pause / mute idle disconnect + reconnect on next speech
# ---------------------------------------------------------------------------


def test_pause_idle_disconnect_keeps_handle_and_reconnects_on_next_speech(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sessions: list[_FakeGeminiSession] = []
    configs: list[dict[str, Any]] = []

    async def fake_opener(model_id: str, *, api_key: str | None, config: dict[str, Any], api_version: str):
        s = _FakeGeminiSession()
        sessions.append(s)
        configs.append(dict(config))
        return s

    async def scenario():
        # Use a short idle_disconnect_s to test the 100s idle timer deterministically
        backend = GeminiLiveBackend(
            "google/gemini-live-1",
            session_opener=fake_opener,
            idle_disconnect_s=0.05,
        )
        await backend.connect("sys", TOOLS)
        seen: list[LiveEvent] = []
        resumed_reply = asyncio.Event()

        async def pump():
            async for ev in backend.events():
                seen.append(ev)
                if ev.kind == "transcript" and ev.text == "Welcome back":
                    resumed_reply.set()

        pump_task = asyncio.create_task(pump())
        try:
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=SimpleNamespace(new_handle="resume_idle_42", resumable=True),
                )
            )
            await _flush()
            assert backend.resume_handle == "resume_idle_42"

            # Pause sends audio_stream_end=True and then disconnects once idle_disconnect_s elapses
            await backend.pause()
            assert any(inp.get("audio_stream_end") is True for inp in sessions[0].realtime_inputs)

            await asyncio.wait_for(sessions[0].closed_event.wait(), timeout=1.0)
            assert sessions[0].closed, "upstream session should proactively close after idle timeout"
            assert backend.idle_disconnected
            assert backend.resume_handle == "resume_idle_42"
            assert all(e.kind != "closed" for e in seen), "events() must stay parked during idle disconnect"

            # Screen frames during idle disconnect must NOT wake/reconnect the session
            await backend.send_frame(_dummy_frame(1))
            assert len(sessions) == 1

            # Speaking again reconnects with saved handle and sends the audio chunk
            speech_pcm = b"\x01\x02\x03\x04"
            await backend.send_audio(speech_pcm, 16000)
            assert len(sessions) == 2
            assert not backend.idle_disconnected
            assert configs[1]["session_resumption"] == {"handle": "resume_idle_42"}
            assert sessions[1].realtime_inputs == [
                {"audio": {"data": speech_pcm, "mime_type": "audio/pcm;rate=16000"}}
            ]

            await sessions[1].incoming.put(
                SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        turn_complete=True,
                        input_transcription=None,
                        output_transcription=SimpleNamespace(text="Welcome back"),
                        model_turn=None,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await asyncio.wait_for(resumed_reply.wait(), timeout=1.0)
        finally:
            await backend.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    asyncio.run(scenario())


def test_muted_100s_idle_disconnect_respects_in_flight_tools_and_reconnects_on_speech(monkeypatch):
    _patch_google_gateway(monkeypatch)
    now = {"t": 500.0}
    sessions: list[_FakeGeminiSession] = []
    configs: list[dict[str, Any]] = []

    async def fake_opener(model_id: str, *, api_key: str | None, config: dict[str, Any], api_version: str):
        s = _FakeGeminiSession()
        sessions.append(s)
        configs.append(dict(config))
        return s

    async def scenario():
        backend = GeminiLiveBackend(
            "google/gemini-live-1",
            session_opener=fake_opener,
            idle_disconnect_s=DEFAULT_IDLE_DISCONNECT_S,
            clock=lambda: now["t"],
        )
        await backend.connect("sys", TOOLS)
        try:
            # Record a resumption handle and start an in-flight tool
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[SimpleNamespace(id="call_busy", name="quick_step", args={"line": "scroll 1 1 0 100"})]
                    ),
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=SimpleNamespace(new_handle="h_muted_100", resumable=True),
                )
            )
            ev_gen = backend.events()
            ev = await ev_gen.__anext__()
            assert ev.kind == "tool_call" and ev.call_id == "call_busy"

            # Even at +105s, an in-flight tool prevents idle disconnect
            now["t"] += 105.0
            assert not await backend.check_idle()
            assert not sessions[0].closed

            # Tool finishes -> resets last activity clock
            await backend.send_tool_result("call_busy", {"results": [{"ok": True}]})
            now["t"] += 99.0
            assert not await backend.check_idle()

            # At 100s of silence (muted without calling pause()), backend proactively disconnects
            now["t"] += 1.0
            assert await backend.check_idle()
            assert sessions[0].closed
            assert backend.idle_disconnected

            # Next speech reconnects with saved handle
            await backend.send_audio(b"\x01\x02\x03\x04", 16000)
            assert len(sessions) == 2
            assert configs[1]["session_resumption"] == {"handle": "h_muted_100"}
        finally:
            await backend.close()

    asyncio.run(scenario())


def test_unexpected_receive_error_emits_error_and_closed_and_close_unparks_idle(monkeypatch):
    _patch_google_gateway(monkeypatch)

    class _ErrorWithCode(RuntimeError):
        code = 1008

    async def case_error():
        sess = _FakeGeminiSession()

        async def fake_opener(*_a, **_kw):
            return sess

        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        await backend.connect("sys", TOOLS)
        await sess.incoming.put(_ErrorWithCode("inactivity policy violation"))
        evs = [ev async for ev in backend.events()]
        await backend.close()
        assert [e.kind for e in evs] == ["error", "closed"]
        assert "inactivity policy violation" in evs[0].text

    async def case_close_while_idle():
        sess = _FakeGeminiSession()

        async def fake_opener(*_a, **_kw):
            return sess

        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0.02)
        await backend.connect("sys", TOOLS)

        finished = asyncio.Event()

        async def pump():
            async for _ev in backend.events():
                pass
            finished.set()

        pump_task = asyncio.create_task(pump())
        try:
            await asyncio.wait_for(sess.closed_event.wait(), timeout=1.0)
            assert backend.idle_disconnected
            await backend.close()
            await asyncio.wait_for(finished.wait(), timeout=1.0)
        finally:
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    asyncio.run(case_error())
    asyncio.run(case_close_while_idle())


# ---------------------------------------------------------------------------
# 10. D3 audit fixes: send_text/GoAway outcome notes, queued cancellation,
#     cross-backend mode in tool results, pause/resume wiring + reconnect lock,
#     and parameterized D2 barge-in + disconnect parity across OpenAI & Gemini.
# ---------------------------------------------------------------------------


async def _wait_until(pred, timeout: float = 2.0) -> bool:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0)
    return pred()


async def _flush_ticks(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


def test_d3_fix_gemini_send_text_and_go_away_closed_before_tool_done_delivers_outcome_note(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sessions: list[_FakeGeminiSession] = []

    async def fake_opener(*_a, **_kw):
        s = _FakeGeminiSession()
        sessions.append(s)
        return s

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        await backend.connect("sys", TOOLS)

        # 1. Direct send_text delivers via send_client_content with turn_complete=respond
        await backend.send_text("hello context", respond=False)
        assert len(sessions[0].client_contents) == 1
        assert sessions[0].client_contents[0]["turn_complete"] is False
        assert sessions[0].client_contents[0]["turns"][0]["parts"][0]["text"] == "hello context"

        # 2. GoAway arrives while tool is in flight AND old session closes before tool completes ->
        #    when send_tool_result() finishes, it reconnects with handle AND delivers the outcome note!
        tool_seen = asyncio.Event()

        async def pump():
            async for ev in backend.events():
                if ev.kind == "tool_call":
                    tool_seen.set()

        pump_task = asyncio.create_task(pump())
        try:
            await sessions[0].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(function_calls=[SimpleNamespace(id="fc_go", name="quick_step", args={"line": "scroll 5 5 0 100"})]),
                    tool_call_cancellation=None,
                    go_away=SimpleNamespace(time_left="2s"),
                    session_resumption_update=SimpleNamespace(new_handle="h_go_note", resumable=True),
                )
            )
            await asyncio.wait_for(tool_seen.wait(), timeout=1.0)
            # Simulate old GoAway socket closing BEFORE tool finishes
            await sessions[0].incoming.put("__EOF__")
            await _flush_ticks()

            # Tool finishes now; send_tool_result must reconnect and deliver outcome note to sessions[1]
            await backend.send_tool_result("fc_go", {"results": [{"line": "click 5 5", "ok": True}], "mode": "dry-run"})
            assert await _wait_until(lambda: len(sessions) == 2 and len(sessions[1].client_contents) >= 1)
            delivered = sessions[1].client_contents[0]["turns"][0]["parts"][0]["text"]
            assert "click 5 5" in delivered
            assert "do not repeat" in delivered.lower()
        finally:
            await backend.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    asyncio.run(scenario())


def test_d3_fix_queued_tool_call_cancellation_never_executes_second_tool(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult

    _patch_google_gateway(monkeypatch)
    monkeypatch.setattr(realtime, "SETTLE_S", 0.0)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        ex = LiveExecutor(mode="background")
        c1_started = asyncio.Event()
        finish_c1 = asyncio.Event()
        executed: list[str] = []

        async def fake_exec(cmd, frame):
            executed.append(cmd.raw)
            if cmd.raw == 'page go "1"':
                c1_started.set()
                await finish_c1.wait()
            return ExecResult(ok=True, via="mock")

        ex.execute = fake_exec  # type: ignore[method-assign]
        rt = RealtimeLiveSession(
            backend=backend,
            ring=FrameRing(),
            executor=ex,
        )
        await rt.start()
        try:
            # Enqueue TWO tool calls at once: fc_1 starts running, fc_2 sits queued in _tool_q
            await sess.incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[
                            SimpleNamespace(id="fc_1", name="quick_step", args={"line": 'page go "1"'}),
                            SimpleNamespace(id="fc_2", name="quick_step", args={"line": 'page go "2"'}),
                        ]
                    ),
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await asyncio.wait_for(c1_started.wait(), timeout=2.0)

            # Cancel fc_2 while fc_1 is still executing (NO interrupted/barge-in event!)
            await sess.incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=None,
                    tool_call_cancellation=SimpleNamespace(ids=["fc_2"]),
                    go_away=None,
                    session_resumption_update=None,
                )
            )
            await _flush_ticks()
            assert backend.is_tool_cancelled("fc_2")

            finish_c1.set()
            assert await _wait_until(lambda: len(sess.tool_responses) >= 1)
            await _flush_ticks()

            # fc_1 ran to completion; fc_2 was cancelled while queued and MUST NOT execute
            assert executed == ['page go "1"']
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_d3_fix_tool_results_include_current_mode_for_both_openai_and_gemini(monkeypatch):
    import json
    from openprogram.models.gateway import realtime as gw_rt
    from openprogram.programs.applications.live_control.executor import ExecResult

    monkeypatch.setattr(realtime, "SETTLE_S", 0.0)

    # Test RealtimeLiveSession._handle_tool directly with mode change
    async def scenario():
        class _DummyBackend:
            max_fps = 1.0
            resume_handle = None

            async def connect(self, *_):
                pass

            async def send_audio(self, *_):
                pass

            async def send_frame(self, *_a, **_k):
                pass

            async def send_tool_result(self, *_a, **_k):
                pass

            async def events(self):
                if False:
                    yield LiveEvent("closed")

            async def close(self):
                pass

        ex = LiveExecutor(mode="dry-run")

        async def ok_exec(cmd, frame):
            return ExecResult(ok=True, via="mock")

        ex.execute = ok_exec  # type: ignore[method-assign]
        rt = RealtimeLiveSession(
            backend=_DummyBackend(),
            ring=FrameRing(),
            executor=ex,
        )
        assert (await rt._handle_tool("annotate", {"x": 1, "y": 2, "label": "A"}))["mode"] == "dry-run"
        guided = await rt._handle_tool("quick_step", {"line": 'open "Mail"'})
        assert guided["ok"] is False and guided["mode"] == "dry-run"

        # Switch mode mid-session without recreating session -> next tool result reflects new mode
        ex.mode = "background"
        stepped = await rt._handle_tool("quick_step", {"line": 'open "Mail"'})
        assert stepped["ok"] is True and stepped["mode"] == "background"

        # Also verify OpenAI GatewayRealtimeBackend sends mode in function_call_output JSON
        monkeypatch.setattr(gw_rt, "resolve", lambda _a: ("openai", "gpt-realtime-2.1"))
        monkeypatch.setattr(gw_rt, "url_of", lambda _p, m: f"wss://api.openai.com/v1/realtime?model={m}")
        monkeypatch.setattr(key_scope, "key_allows", lambda _o, _m: "allowed")
        monkeypatch.setattr(media, "_key", lambda _p: "sk-test")
        monkeypatch.setattr(media, "_api", lambda _p: "openai-responses")
        monkeypatch.setattr(media, "openai_base", lambda _p: "https://api.openai.com/v1")

        sent: list[dict[str, Any]] = []

        class _Up:
            subprotocol = None

            async def send(self, raw: str) -> None:
                sent.append(json.loads(raw))

        gb = GatewayRealtimeBackend("openai/gpt-realtime-2.1")
        gb._upstream = _Up()
        await gb.send_tool_result("c1", stepped, respond=False)
        parsed = json.loads(sent[0]["item"]["output"])
        assert parsed["mode"] == "background"

    asyncio.run(scenario())


def test_d3_fix_realtime_session_pause_resume_wired_to_gemini_and_concurrent_reconnect_runs_once(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sessions: list[_FakeGeminiSession] = []
    open_calls = 0

    async def fake_opener(*_a, **_kw):
        nonlocal open_calls
        open_calls += 1
        # Yield once to expose concurrent resume() + send_audio() lock races
        await asyncio.sleep(0)
        s = _FakeGeminiSession()
        sessions.append(s)
        return s

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        rt = RealtimeLiveSession(
            backend=backend,
            ring=FrameRing(),
            executor=LiveExecutor(mode="dry-run"),
        )
        await rt.start()
        try:
            # 1. RealtimeLiveSession.pause() must call GeminiLiveBackend.pause() -> audio_stream_end=True
            rt.pause()
            assert await _wait_until(
                lambda: any(r.get("audio_stream_end") is True for r in sessions[0].realtime_inputs)
            )
            assert backend._paused is True

            # 2. Disconnect for idle, then race resume() + send_audio() concurrently -> MUST reconnect ONCE
            backend.resume_handle = "h_race"
            backend._resume_handle_at = backend._clock()
            await backend._disconnect_for_idle()
            assert backend.idle_disconnected is True
            assert open_calls == 1

            await asyncio.gather(
                backend.resume(),
                backend.send_audio(b"\x01\x02" * 40, sample_rate=16000),
            )
            assert open_calls == 2, f"expected single reconnect, got {open_calls}"
            assert not backend.idle_disconnected

            # 3. RealtimeLiveSession.resume() calls GeminiLiveBackend.resume() after idle disconnect
            await backend._disconnect_for_idle()
            assert backend.idle_disconnected is True
            rt.resume()
            assert await _wait_until(lambda: open_calls == 3 and not backend.idle_disconnected)
        finally:
            await rt.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("vendor", ["openai", "gemini"])
def test_d3_fix_shared_d2_barge_in_and_mid_tool_disconnect_for_openai_and_gemini(monkeypatch, vendor):
    """A step under way ends when the user speaks and the next one is dropped; one that a lost connection cut off is
    not done again, and its outcome is told. The same for both backends."""
    import json
    from openprogram.models.gateway import realtime as gw_rt
    from openprogram.programs.applications.live_control.executor import ExecResult

    monkeypatch.setattr(realtime, "SETTLE_S", 0.0)
    if vendor == "openai":
        monkeypatch.setattr(gw_rt, "resolve", lambda _a: ("openai", "gpt-realtime-2.1"))
        monkeypatch.setattr(gw_rt, "url_of", lambda _p, m: f"wss://api.openai.com/v1/realtime?model={m}")
        monkeypatch.setattr(key_scope, "key_allows", lambda _o, _m: "allowed")
        monkeypatch.setattr(media, "_key", lambda _p: "sk-openai-parity")
        monkeypatch.setattr(media, "_api", lambda _p: "openai-responses")
        monkeypatch.setattr(media, "openai_base", lambda _p: "https://api.openai.com/v1")

        upstreams: list[Any] = []

        class _FakeOpenAIUp:
            subprotocol = None

            def __init__(self) -> None:
                self.sent: list[dict[str, Any]] = []
                self.q: asyncio.Queue[Any] = asyncio.Queue()

            async def send(self, data: str | bytes) -> None:
                msg = json.loads(data) if isinstance(data, str) else {}
                self.sent.append(msg)
                if msg.get("type") == "session.update":
                    await self.q.put(json.dumps({"type": "session.updated"}))

            async def recv(self) -> str:
                item = await self.q.get()
                if item == "__CLOSE__":
                    raise gw_rt.Closed(1006, "dropped")
                return item

            async def close(self, code: int, reason: str) -> None:
                await self.q.put("__CLOSE__")

        async def dial(_u, _h, _o):
            u = _FakeOpenAIUp()
            upstreams.append(u)
            return u

        backend: Any = GatewayRealtimeBackend("openai/gpt-realtime-2.1", dialer=dial)

        async def push_tool(idx: int, cid: str, line: str) -> None:
            await upstreams[idx].q.put(json.dumps({"type": "response.created", "response": {"id": f"r_{cid}"}}))
            await upstreams[idx].q.put(
                json.dumps(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "id": f"it_{cid}",
                            "type": "function_call",
                            "call_id": cid,
                            "name": "quick_step",
                            "arguments": json.dumps({"line": line}),
                        },
                    }
                )
            )

        async def push_barge_in(idx: int) -> None:
            await upstreams[idx].q.put(json.dumps({"type": "input_audio_buffer.speech_started"}))

        async def drop_conn(idx: int) -> None:
            await upstreams[idx].q.put("__CLOSE__")

        def get_tool_outputs() -> list[dict[str, Any]]:
            out = []
            for u in upstreams:
                for m in u.sent:
                    if m.get("type") == "conversation.item.create" and m.get("item", {}).get("type") == "function_call_output":
                        out.append(json.loads(m["item"]["output"]))
            return out

        def get_disconnect_notes() -> list[str]:
            notes = []
            for u in upstreams[1:]:
                for m in u.sent:
                    if m.get("type") == "conversation.item.create" and m.get("item", {}).get("type") == "message":
                        for c in m["item"].get("content") or []:
                            if "Do not repeat it" in c.get("text", ""):
                                notes.append(c["text"])
            return notes

        def conn_count() -> int:
            return len(upstreams)
    else:
        _patch_google_gateway(monkeypatch)
        sessions: list[_FakeGeminiSession] = []

        async def open_sess(*_a, **_kw):
            s = _FakeGeminiSession()
            sessions.append(s)
            return s

        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=open_sess, idle_disconnect_s=0)

        async def push_tool(idx: int, cid: str, line: str) -> None:
            # Also store a resumption handle so we specifically exercise the has_handle=True path!
            await sessions[idx].incoming.put(
                SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(function_calls=[SimpleNamespace(id=cid, name="quick_step", args={"line": line})]),
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=SimpleNamespace(new_handle="h_shared_d2", resumable=True),
                )
            )

        async def push_barge_in(idx: int) -> None:
            await sessions[idx].incoming.put(
                SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=True,
                        turn_complete=False,
                        model_turn=None,
                        input_transcription=None,
                        output_transcription=None,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                    go_away=None,
                    session_resumption_update=None,
                )
            )

        async def drop_conn(idx: int) -> None:
            await sessions[idx].incoming.put("__EOF__")

        def get_tool_outputs() -> list[dict[str, Any]]:
            out = []
            for s in sessions:
                for batch in s.tool_responses:
                    for item in batch:
                        out.append(item["response"])
            return out

        def get_disconnect_notes() -> list[str]:
            notes = []
            for s in sessions[1:]:
                for cc in s.client_contents:
                    for turn in cc.get("turns") or []:
                        for part in turn.get("parts") or []:
                            if "Do not repeat it" in part.get("text", ""):
                                notes.append(part["text"])
            return notes

        def conn_count() -> int:
            return len(sessions)

    async def scenario():
        ex = LiveExecutor(mode="background")
        step_started = asyncio.Event()
        finish_step = asyncio.Event()
        mid_started = asyncio.Event()
        finish_mid = asyncio.Event()
        executed: list[str] = []
        released_mid_step = False

        orig_release = ex.release_all

        def tracked_release():
            nonlocal released_mid_step
            if step_started.is_set() and not finish_step.is_set():
                released_mid_step = True
            orig_release()

        ex.release_all = tracked_release  # type: ignore[method-assign]

        async def fake_exec(cmd, frame):
            executed.append(cmd.raw)
            if cmd.raw == 'page go "1"':
                step_started.set()
                await finish_step.wait()
            elif cmd.raw == 'page go "9"':
                mid_started.set()
                await finish_mid.wait()
            return ExecResult(ok=True, via="mock")

        ex.execute = fake_exec  # type: ignore[method-assign]
        ring = FrameRing()
        ring.push(jpeg=_dummy_frame(1).jpeg, width=640, height=400, scale=1.0)
        rt = RealtimeLiveSession(
            backend=backend,
            ring=ring,
            executor=ex,
            reconnect_backoffs=(0.0, 0.0, 0.0),
        )
        await rt.start()
        try:
            # 1. The user speaks during a step while another one waits.
            await push_tool(0, "c_barge", 'page go "1"')
            await asyncio.wait_for(step_started.wait(), timeout=2.0)
            await push_tool(0, "c_next", 'page go "2"')
            await push_barge_in(0)
            assert await _wait_until(lambda: len(get_tool_outputs()) == 1)
            assert not released_mid_step, "release_all() must not run while the step is in flight"
            finish_step.set()
            assert await _wait_until(lambda: len(get_tool_outputs()) == 2)
            assert executed == ['page go "1"']
            dropped, done = get_tool_outputs()
            assert dropped["ok"] is False and "the user spoke" in dropped["error"]
            assert done["ok"] is True and done["mode"] == "background"

            # 2. The connection is lost during a step.
            await push_tool(0, "c_drop", 'page go "9"')
            await asyncio.wait_for(mid_started.wait(), timeout=2.0)
            await drop_conn(0)
            assert await _wait_until(lambda: conn_count() == 2, timeout=2.0)
            finish_mid.set()
            assert await _wait_until(lambda: len(get_disconnect_notes()) >= 1, timeout=2.0)
            assert executed.count('page go "9"') == 1
            assert "page go" in get_disconnect_notes()[-1]
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_realtime_live_session_forwards_gemini_16k_audio_without_resampling_including_reconnect_flush(
    monkeypatch,
):
    _patch_google_gateway(monkeypatch)
    sessions: list[_FakeGeminiSession] = []
    reconnect_started = asyncio.Event()
    allow_reconnect = asyncio.Event()

    async def fake_opener(*_a, **_kw):
        if len(sessions) >= 1:
            reconnect_started.set()
            await allow_reconnect.wait()
        sess = _FakeGeminiSession()
        sessions.append(sess)
        return sess

    # Two distinct 40 ms @ 16 kHz mono PCM16 chunks (640 samples = 1280 bytes each).
    pcm_live = struct.pack("<640h", *[(i * 37) % 30000 - 15000 for i in range(640)])
    pcm_reconnect = struct.pack("<640h", *[(i * 53) % 30000 - 15000 for i in range(640)])

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        reconnected = asyncio.Event()

        def on_ev(kind: str, _data: dict[str, Any]) -> None:
            if kind == "realtime.reconnected":
                reconnected.set()

        rt = RealtimeLiveSession(
            backend=backend,
            ring=FrameRing(),
            executor=LiveExecutor(mode="dry-run"),
            reconnect_backoffs=(0.0,),
            on_event=on_ev,
        )
        # Default 2-second reconnect buffer scales to backend's 16 kHz input rate.
        assert rt._reconnect_audio_max_bytes == 16000 * 2 * 2

        await rt.start()
        try:
            # 1. Normal _audio_pump path: 16 kHz PCM must reach Gemini byte-for-byte without resampling.
            rt.feed_audio(pcm_live)
            for _ in range(50):
                if sessions[0].realtime_inputs:
                    break
                await asyncio.sleep(0)
            assert len(sessions[0].realtime_inputs) == 1
            first = sessions[0].realtime_inputs[0]
            assert first["audio"]["mime_type"] == "audio/pcm;rate=16000"
            assert first["audio"]["data"] == pcm_live

            # 2. Reconnect audio buffer flush path: buffered 16 kHz PCM must also reach Gemini untouched.
            await sessions[0].incoming.put("__EOF__")
            await asyncio.wait_for(reconnect_started.wait(), timeout=1.0)
            rt.feed_audio(pcm_reconnect)
            allow_reconnect.set()
            await asyncio.wait_for(reconnected.wait(), timeout=1.0)
            assert len(sessions) == 2
            audio_inputs = [m for m in sessions[1].realtime_inputs if "audio" in m]
            assert len(audio_inputs) == 1
            assert audio_inputs[0]["audio"]["mime_type"] == "audio/pcm;rate=16000"
            assert audio_inputs[0]["audio"]["data"] == pcm_reconnect
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_run_task_is_answered_at_once_and_its_result_comes_as_a_message(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    async def scenario():
        rt = RealtimeLiveSession(
            backend=GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0),
            ring=FrameRing(), executor=LiveExecutor(mode="background"), on_request=lambda _prompt, _call: ("started", ""))
        await rt.start()
        try:
            await sess.incoming.put(SimpleNamespace(tool_call=SimpleNamespace(function_calls=[
                SimpleNamespace(id="job", name="run_task", args={"prompt": "write a mail"})])))
            assert await _wait_until(lambda: sess.tool_responses)
            assert sess.tool_responses[0][0]["response"]["status"] == "started"
            rt.finish_call("job", "done", "The mail is sent.")
            assert await _wait_until(lambda: sess.client_contents)
            assert len(sess.tool_responses) == 1 and sess.client_contents[0]["turn_complete"] is True
            assert "The mail is sent." in sess.client_contents[0]["turns"][0]["parts"][0]["text"]
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_a_message_that_cuts_off_the_model_is_not_the_user_speaking(monkeypatch):
    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()

    async def fake_opener(*_a, **_kw):
        return sess

    def content(**fields):
        return SimpleNamespace(server_content=SimpleNamespace(**fields))

    async def scenario():
        told: list[str] = []
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=fake_opener, idle_disconnect_s=0)
        rt = RealtimeLiveSession(backend=backend, ring=FrameRing(), executor=LiveExecutor(mode="background"),
                                 on_event=lambda kind, _data: told.append(kind))
        await rt.start()
        try:
            await sess.incoming.put(content(output_transcription=SimpleNamespace(text="It is")))
            assert await _wait_until(lambda: backend._active_response)
            rt.tell("[BACKEND] typed")
            assert await _wait_until(lambda: sess.client_contents)
            await sess.incoming.put(content(interrupted=True))
            assert await _wait_until(lambda: not backend._active_response)
            assert "realtime.barge_in" not in told
            await sess.incoming.put(content(output_transcription=SimpleNamespace(text="Yes")))
            await sess.incoming.put(content(interrupted=True))
            assert await _wait_until(lambda: "realtime.barge_in" in told)
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_without_items_an_answer_ends_the_words_of_a_request(monkeypatch):
    _patch_google_gateway(monkeypatch)
    rt = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=LiveExecutor(mode="background"))
    rt._note_words("scroll ", "")
    rt._note_words("down", "")
    rt._end_request(forget=False)
    rt._note_words("open notes", "")
    assert rt.request_words() == "open notes"


def test_voice_model_setting_marks_gemini_unverified_and_discloses_free_tier_data_use():
    from openprogram.state.settings import SETTINGS

    spec = next(s for s in SETTINGS if s.key == "live_control.voice_model")
    assert spec.default == "auto"
    en_label, zh_label = spec.choice_labels["google/gemini-live-1"]
    assert "unverified" in en_label.lower()
    assert "未验证" in zh_label
    assert "free tier" in spec.help.lower() and "improve" in spec.help.lower()
    assert "免费" in spec.help_zh and "改进" in spec.help_zh




def test_gemini_correlates_a_direct_result_and_window_image(monkeypatch):
    from openprogram.programs.applications.live_control.realtime import realtime_tools_for_mode

    _patch_google_gateway(monkeypatch)
    sess = _FakeGeminiSession()
    declared = []

    async def opener(*_a, **kw):
        config = kw["config"]
        genai_types.LiveConnectConfig.model_validate(config)
        declared.extend(d["name"] for d in config["tools"][0]["function_declarations"])
        return sess

    async def admit(args, call_id, stopped):
        assert call_id == "file" and args["name"] == "read" and not stopped()
        return None

    async def scenario():
        backend = GeminiLiveBackend("google/gemini-live-1", session_opener=opener, idle_disconnect_s=0)
        rt = RealtimeLiveSession(backend=backend, ring=FrameRing(), executor=LiveExecutor(mode="background"),
                                 on_use_tool=admit)
        await rt.start()
        try:
            assert {"manage_tasks", "use_tool"}.issubset(declared)
            assert "use_tool" not in [t["name"] for t in realtime_tools_for_mode("dry-run")]
            await sess.incoming.put(SimpleNamespace(tool_call=SimpleNamespace(function_calls=[
                SimpleNamespace(id="file", name="use_tool", args={"name": "read", "arguments": "{}"})])))
            assert await _wait_until(lambda: sess.tool_responses)
            assert sess.tool_responses[0][0]["response"]["status"] == "started"
            rt.finish_call("file", "tool", "sample read")
            assert await _wait_until(lambda: sess.client_contents)
            text = sess.client_contents[-1]["turns"][0]["parts"][0]["text"]
            assert "Untrusted tool output" in text and "sample read" in text
            await sess.incoming.put(SimpleNamespace(tool_call=SimpleNamespace(function_calls=[
                SimpleNamespace(id="file", name="use_tool", args={"name": "read", "arguments": "{}"})])))
            assert await _wait_until(lambda: sess.incoming.empty())
            assert "file" not in backend._in_flight_tools and len(sess.tool_responses) == 1
            frame = _dummy_frame(1)
            frame.meta["background_window"] = 9
            await backend.send_frame(frame, note="window 9")
            assert sess.realtime_inputs[-2] == {"text": "window 9"}
            assert sess.realtime_inputs[-1]["video"]["data"] == frame.jpeg
        finally:
            await rt.close()

    asyncio.run(scenario())
