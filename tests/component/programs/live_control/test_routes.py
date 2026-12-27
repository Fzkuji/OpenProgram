"""Route and application-enablement tests for Live Control."""
from __future__ import annotations

import io
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from openprogram.interfaces.server.routes import self_updates
from openprogram.interfaces.server.routes.execution import live_control as routes
from openprogram.programs._host import registry, services as _services
from openprogram.programs._host.ui import catalog
from openprogram.programs.applications.live_control import history, jobs, session as sess_mod
from openprogram.programs.applications.live_control.service import SERVICE, LiveControlService


def _dummy_jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (320, 200), (26, 30, 40)).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture
def live_service(monkeypatch):
    _services.load_programs()
    assert _services.lookup(SERVICE) is not None
    monkeypatch.setattr(self_updates, "require_owner", lambda _req: None)
    yield _services.lookup(SERVICE)
    active = sess_mod.active()
    if active is not None:
        active.stop_sync("cleanup")
    sess_mod._SESSIONS.clear()


def test_disabled_application_returns_404_and_stops_session(live_service, monkeypatch):
    app = FastAPI()
    routes.register(app)

    with monkeypatch.context() as off:
        off.setattr(catalog, "builtin_enabled", lambda name: name != "live_control")
        assert registry.sync_builtin_application("live_control") is None
        assert _services.lookup(SERVICE) is None
        with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
            assert client.get("/api/live-control/status").status_code == 404
            assert client.get("/api/live-control/status").json()["reason_code"] == "live_control_not_enabled"
            assert client.post("/api/live-control/sessions", json={}).status_code == 404

    assert registry.sync_builtin_application("live_control") is not None
    assert _services.lookup(SERVICE) is not None


def test_non_local_caller_refused_403(live_service, monkeypatch):
    app = FastAPI()
    routes.register(app)
    # Restore real owner failure for non-local test
    from openprogram.operations.self_update.control.projection import ProjectionAccessError
    monkeypatch.setattr(self_updates, "require_owner", lambda _req: (_ for _ in ()).throw(ProjectionAccessError("denied")))

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        resp = client.get("/api/live-control/status")
        assert resp.status_code == 403


def test_whether_this_computer_is_supported_asks_for_no_access(live_service, monkeypatch):
    """A menu's row asks this right after a start; the access check loads the
    macOS capture frameworks (0.2 to 0.3 s of the Worker's processor time)."""
    from openprogram.programs.applications.live_control import macos_capture

    monkeypatch.setattr(macos_capture, "check_access", lambda: pytest.fail("loads the capture frameworks"))
    app = FastAPI()
    routes.register(app)
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        for available in (True, False):
            monkeypatch.setattr(macos_capture, "support", lambda ok=available: {"available": ok, "reason": ""})
            assert client.get("/api/live-control/supported").json() == {"supported": available}


def test_full_http_session_lifecycle_and_audio_dispatch(live_service, monkeypatch):
    jpeg = _dummy_jpeg()

    orig_start = LiveControlService.start

    async def patched_start(**kwargs):
        kwargs["capture_fn"] = lambda: (jpeg, 320, 200, 1, (0.0, 0.0), 1.0)
        kwargs["start_input_tap"] = False
        kwargs["require_access"] = False
        return await orig_start(**kwargs)

    monkeypatch.setattr(LiveControlService, "start", staticmethod(patched_start))

    from openprogram.interfaces.speech import speech_to_text
    monkeypatch.setattr(speech_to_text, "transcribe", lambda _audio: {"text": "Click the button"})
    # The work is given, and nobody does it.
    monkeypatch.setattr(jobs.JobManager, "_run", lambda *_args: None)
    monkeypatch.setattr(history, "ensure_conversation", lambda conversation, *_args, **_options: conversation or "chat_1")

    app = FastAPI()
    routes.register(app)

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        st = client.get("/api/live-control/status")
        assert st.status_code == 200 and "models" in st.json()

        created = client.post("/api/live-control/sessions", json={"mode": "background", "planner_model": "test/m"})
        assert created.status_code == 200
        sid = created.json()["id"]

        # Drive mode without explicit consent is rejected
        bad_mode = client.post(f"/api/live-control/sessions/{sid}/mode", json={"mode": "drive"})
        assert bad_mode.status_code == 400

        # Audio WAV upload -> transcribes and runs utterance
        audio_res = client.post(f"/api/live-control/sessions/{sid}/audio", content=b"RIFF....WAVEfmt ")
        assert audio_res.status_code == 200
        assert audio_res.json()["text"] == "Click the button" and audio_res.json()["action"] == "started"
        shown = client.get(f"/api/live-control/sessions/{sid}").json()
        assert shown["job"]["conversation"] == shown["conversation"] == "chat_1"
        assert client.post(f"/api/live-control/sessions/{sid}/job/stop").json()["state"] == "idle"
        assert sess_mod.get(sid).job._stopping

        # Pause & resume
        assert client.post(f"/api/live-control/sessions/{sid}/pause").json()["state"] == "paused"
        overheard = client.post(f"/api/live-control/sessions/{sid}/audio", content=b"RIFF....WAVEfmt ").json()
        assert overheard["accepted"] is False and overheard["reason"] == "paused"
        assert client.post(f"/api/live-control/sessions/{sid}/resume").status_code == 200

        # Stop & SSE snapshot when stopped
        stopped = client.post(f"/api/live-control/sessions/{sid}/stop")
        assert stopped.status_code == 200 and stopped.json()["state"] == "stopped"

        with client.stream("GET", f"/api/live-control/sessions/{sid}/events") as sse:
            first_line = next(line for line in sse.iter_lines() if line.startswith("data: "))
            payload = json.loads(first_line.removeprefix("data: "))
            assert payload["type"] == "snapshot" and payload["snapshot"]["state"] == "stopped"


def test_websocket_realtime_audio_mode_errors_and_overlay_events(live_service, monkeypatch):
    import asyncio
    import base64
    from openprogram.programs.applications.live_control.realtime import LiveEvent

    jpeg = _dummy_jpeg()

    class FakeWSRealtimeBackend:
        max_fps = 2.0

        def __init__(self):
            self.received_pcm: list[bytes] = []
            self._q: asyncio.Queue[LiveEvent] = asyncio.Queue()
            self._loop: asyncio.AbstractEventLoop | None = None

        def push_audio(self, pcm: bytes) -> None:
            assert self._loop is not None
            self._loop.call_soon_threadsafe(self._q.put_nowait, LiveEvent(kind="audio", audio_pcm=pcm))
            self._loop.call_soon_threadsafe(
                self._q.put_nowait, LiveEvent(kind="transcript", text="Ready", role="assistant", item_id="reply"))

        async def connect(self, _sys, _tools):
            self._loop = asyncio.get_running_loop()

        async def send_audio(self, pcm: bytes, sample_rate: int = 24000):
            self.received_pcm.append(pcm)

        async def send_frame(self, _frame, *, note: str = ""):
            pass

        async def send_tool_result(self, _call_id: str, _output: dict, *, respond: bool = True):
            pass

        async def events(self):
            while True:
                ev = await self._q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            await self._q.put(LiveEvent(kind="closed"))

    fake_backend = FakeWSRealtimeBackend()
    orig_start = LiveControlService.start

    async def patched_start(**kwargs):
        kwargs["capture_fn"] = lambda: (jpeg, 320, 200, 1, (0.0, 0.0), 1.0)
        kwargs["realtime_backend"] = fake_backend
        kwargs["start_capture"] = False
        kwargs["start_input_tap"] = False
        kwargs["require_access"] = False
        return await orig_start(**kwargs)

    monkeypatch.setattr(LiveControlService, "start", staticmethod(patched_start))

    app = FastAPI()
    routes.register(app)

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        created = client.post(
            "/api/live-control/sessions",
            json={"mode": "dry-run", "transport": "realtime", "planner_model": "test/m"},
        )
        assert created.status_code == 200
        assert created.json()["transport"] == "realtime"
        sid = created.json()["id"]

        with client.websocket_connect(f"ws://127.0.0.1:18100/ws/live-control/{sid}") as ws:
            first = ws.receive_json()
            assert first["type"] == "snapshot"
            fake_backend.push_audio(b"\x10\x20\x30\x40")
            reply = ws.receive_json()
            assert reply["type"] == "realtime.transcript"
            assert reply["event"]["data"]["text"] == "Ready"

            # JSON audio frame feeds backend
            ws.send_json({"type": "audio", "pcm16_b64": base64.b64encode(b"\xaa\xbb").decode("ascii")})

            # Unconsented drive mode over WS returns structured error without crashing socket
            ws.send_json({"type": "mode", "mode": "drive"})
            err_msg = None
            for _ in range(5):
                m = ws.receive_json()
                if m["type"] == "error":
                    err_msg = m
                    break
            assert err_msg is not None and "code" in err_msg and "consent" in err_msg["error"].lower()

            ws.send_json({"type": "stop"})


def test_async_service_offloads_when_programs_unloaded(monkeypatch):
    import asyncio
    import sys

    offloaded = [False]
    orig_to_thread = asyncio.to_thread

    async def tracked_to_thread(fn, *args, **kwargs):
        if fn is routes._service:
            offloaded[0] = True
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", tracked_to_thread)
    monkeypatch.setitem(sys.modules, "openprogram.programs", None)
    monkeypatch.setattr(routes, "_service", lambda: "sentinel_svc")

    res = asyncio.run(routes._async_service())
    assert res == "sentinel_svc"
    assert offloaded[0] is True


def test_d4_voice_model_setting_and_status_resolution(live_service, monkeypatch):
    from openprogram.state import settings as state_settings

    spec = next((s for s in state_settings.SETTINGS if s.key == "live_control.voice_model"), None)
    assert spec is not None
    assert spec.default == "auto"

    app = FastAPI()
    routes.register(app)

    keys_present = {"openai": True, "google": True}
    setting_val = ["auto"]
    monkeypatch.setattr(routes, "_has_provider_api_key", lambda p: bool(keys_present.get(p)))
    monkeypatch.setattr(routes, "_voice_model_setting", lambda: setting_val[0])
    monkeypatch.setattr(routes, "GEMINI_LIVE_VERIFIED", False)

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        # auto + OpenAI key -> openai/gpt-realtime-2.1
        st = client.get("/api/live-control/status").json()
        assert st["voice_model"]["setting"] == "auto"
        assert st["voice_model"]["resolved"] == "openai/gpt-realtime-2.1"
        assert st["voice_model"]["transport"] == "realtime"

        # auto + no OpenAI key + unverified Google key -> cascaded fallback
        keys_present["openai"] = False
        st2 = client.get("/api/live-control/status").json()
        assert st2["voice_model"]["resolved"] is None
        assert st2["voice_model"]["transport"] == "cascaded"

        # auto + no OpenAI key + verified Google key -> google/gemini-live-1
        monkeypatch.setattr(routes, "GEMINI_LIVE_VERIFIED", True)
        st3 = client.get("/api/live-control/status").json()
        assert st3["voice_model"]["resolved"] == "google/gemini-live-1"
        assert st3["voice_model"]["transport"] == "realtime"

        # explicit cascaded overrides keys
        keys_present["openai"] = True
        setting_val[0] = "cascaded"
        st4 = client.get("/api/live-control/status").json()
        assert st4["voice_model"]["resolved"] is None
        assert st4["voice_model"]["transport"] == "cascaded"


def test_d4_websocket_played_sends_openai_truncate_and_drops_late_audio(live_service, monkeypatch):
    import asyncio
    import base64
    from openprogram.programs.applications.live_control.realtime import LiveEvent

    jpeg = _dummy_jpeg()
    upstream_sent: list[dict] = []

    class FakeUpstream:
        async def send(self, raw: str) -> None:
            upstream_sent.append(json.loads(raw))

    class FakeTruncateBackend:
        max_fps = 1.0

        def __init__(self):
            self._upstream = FakeUpstream()
            self._q: asyncio.Queue[LiveEvent] = asyncio.Queue()
            self._loop: asyncio.AbstractEventLoop | None = None

        def push_transcript(self, item_id: str, text: str = "hi") -> None:
            assert self._loop is not None
            self._loop.call_soon_threadsafe(
                self._q.put_nowait,
                LiveEvent(kind="transcript", text=text, role="assistant", item_id=item_id, content_index=0),
            )

        def push_audio(self, item_id: str, pcm: bytes) -> None:
            assert self._loop is not None
            self._loop.call_soon_threadsafe(
                self._q.put_nowait,
                LiveEvent(kind="audio", audio_pcm=pcm, item_id=item_id, content_index=0),
            )

        async def connect(self, _sys, _tools):
            self._loop = asyncio.get_running_loop()

        async def send_audio(self, pcm: bytes, sample_rate: int = 24000):
            pass

        async def send_frame(self, _frame, *, note: str = ""):
            pass

        async def send_tool_result(self, _call_id: str, _output: dict, *, respond: bool = True):
            pass

        async def events(self):
            while True:
                ev = await self._q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            await self._q.put(LiveEvent(kind="closed"))

    fake_backend = FakeTruncateBackend()
    orig_start = LiveControlService.start

    async def patched_start(**kwargs):
        kwargs["capture_fn"] = lambda: (jpeg, 320, 200, 1, (0.0, 0.0), 1.0)
        kwargs["realtime_backend"] = fake_backend
        kwargs["start_capture"] = False
        kwargs["start_input_tap"] = False
        kwargs["require_access"] = False
        return await orig_start(**kwargs)

    monkeypatch.setattr(LiveControlService, "start", staticmethod(patched_start))

    app = FastAPI()
    routes.register(app)

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        created = client.post(
            "/api/live-control/sessions",
            json={
                "mode": "dry-run",
                "transport": "realtime",
                "realtime_model": "openai/gpt-realtime-2.1",
                "planner_model": "test/m",
            },
        )
        assert created.status_code == 200
        snap = created.json()
        assert snap["audio"] == {"input_rate": 24000, "output_rate": 24000}
        sid = snap["id"]

        with client.websocket_connect(f"ws://127.0.0.1:18100/ws/live-control/{sid}") as ws:
            first = ws.receive_json()
            assert first["type"] == "snapshot"
            assert first["snapshot"]["audio"] == {"input_rate": 24000, "output_rate": 24000}

            # Outgoing audio carries item_id (from audio event or assistant transcript fallback).
            sess = live_service.get(sid)
            assert sess is not None
            sess._signal(
                "audio",
                pcm16_b64=base64.b64encode(b"\x01\x02\x03\x04").decode("ascii"),
                sample_rate=24000,
                item_id="item_42",
                content_index=0,
            )
            msg = ws.receive_json()
            assert msg["type"] == "audio"
            assert msg["item_id"] == "item_42"
            assert msg["pcm16_b64"] == base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")

            # Client sends played after barge-in -> upstream receives exact conversation.item.truncate.
            ws.send_json({"type": "played", "item_id": "item_42", "ms": 350})
            # Wait briefly by sending a no-op / next item after played is processed by server recv loop:
            import time as _time
            deadline = _time.monotonic() + 2.0
            while not upstream_sent and _time.monotonic() < deadline:
                _time.sleep(0.01)

            # Late audio for truncated item_42 is dropped, while item_43 arrives cleanly.
            sess._signal(
                "audio",
                pcm16_b64=base64.b64encode(b"\x99\x99").decode("ascii"),
                sample_rate=24000,
                item_id="item_42",
                content_index=0,
            )
            sess._signal(
                "audio",
                pcm16_b64=base64.b64encode(b"\x05\x06").decode("ascii"),
                sample_rate=24000,
                item_id="item_43",
                content_index=0,
            )
            next_msg = ws.receive_json()
            assert next_msg["type"] == "audio"
            assert next_msg["item_id"] == "item_43"

            ws.send_json({"type": "stop"})

    assert {
        "type": "conversation.item.truncate",
        "item_id": "item_42",
        "content_index": 0,
        "audio_end_ms": 350,
    } in upstream_sent

    # Snapshot audio rates report 16000 in / 24000 out for Gemini Live models.
    gemini_snap = routes._enrich_snapshot({"realtime_model": "google/gemini-live-1"})
    assert gemini_snap["audio"] == {"input_rate": 16000, "output_rate": 24000}


def test_start_omitted_mode_honors_default_and_a_chosen_one_is_remembered(live_service, monkeypatch):
    from openprogram.state.user import config as user_config

    stored: dict = {}
    monkeypatch.setattr(user_config, "read_config", lambda: {k: (dict(v) if isinstance(v, dict) else v) for k, v in stored.items()})
    monkeypatch.setattr(user_config, "write_config", lambda cfg: (stored.clear(), stored.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in cfg.items()})))

    orig_start = LiveControlService.start

    async def patched_start(**kwargs):
        kwargs["start_capture"] = False
        kwargs["start_input_tap"] = False
        kwargs["require_access"] = False
        return await orig_start(**kwargs)

    monkeypatch.setattr(LiveControlService, "start", staticmethod(patched_start))

    app = FastAPI()
    routes.register(app)

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        # 1. POST /api/live-control/sessions with omitted mode uses saved default ("background").
        created = client.post("/api/live-control/sessions", json={"planner_model": "test/m"})
        assert created.status_code == 200
        snap = created.json()
        assert snap["mode"] == "background"
        sid = snap["id"]

        # 2. Switch to dry-run -> remembered when starting next session with omitted mode.
        assert client.post(f"/api/live-control/sessions/{sid}/mode", json={"mode": "dry-run"}).status_code == 200
        client.post(f"/api/live-control/sessions/{sid}/stop")

        reopened = client.post("/api/live-control/sessions", json={"planner_model": "test/m"})
        assert reopened.status_code == 200 and reopened.json()["mode"] == "dry-run"
        client.post(f"/api/live-control/sessions/{reopened.json()['id']}/stop")


def test_the_microphone_opens_a_dead_voice_connection_again(live_service, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    app = FastAPI()
    routes.register(app)
    opened = []

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        session = sess_mod.LiveControlSession(
            mode="dry-run", planner_model="test/m", start_capture=False, start_input_tap=False)
        sess_mod.register_session(session)
        monkeypatch.setattr(type(session), "voice_failed", property(lambda _self: not opened))

        async def refused():
            raise RuntimeError("no network")

        async def reconnect():
            opened.append(True)

        url = f"ws://127.0.0.1:18100/ws/live-control/{session.id}"
        monkeypatch.setattr(session, "reconnect", refused)
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(url):
            pass
        assert closed.value.code == 1011
        monkeypatch.setattr(session, "reconnect", reconnect)
        for _ in range(2):
            with client.websocket_connect(url) as ws:
                assert ws.receive_json()["type"] == "snapshot"
        assert opened == [True]
