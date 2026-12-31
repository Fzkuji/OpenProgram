"""Phase 0A component tests: non-blocking voice turn admission, async prepare stage, and ID-based transcribe route."""
from __future__ import annotations

import base64
import io
import struct
import threading
import wave
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_wav(duration_s: float = 0.5, *, amplitude: int = 3500) -> bytes:
    nframes = int(duration_s * 16_000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        sample = struct.pack("<h", amplitude) + struct.pack("<h", -amplitude)
        writer.writeframes((sample * ((nframes + 1) // 2))[: nframes * 2])
    return buf.getvalue()


def test_persist_attachments_records_pending_audio_without_running_stt(tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import attachments as chat_att
    from openprogram.runtime import speech_link
    from openprogram.state.store.session import SessionStore

    db = SessionStore(tmp_path)
    db.create_session("s_voice_1", "main", title="Voice test")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(
        speech_link,
        "transcribe_attachment",
        lambda *a, **k: pytest.fail("STT must NEVER run synchronously during attachment persistence"),
    )

    wav = _make_wav(0.5)
    incoming = [
        {
            "type": "document",  # legacy iOS shape without explicit voice flag
            "media_type": "audio/wav",
            "filename": "voice.wav",
            "data": base64.b64encode(wav).decode("ascii"),
        }
    ]
    text, audio_entries = chat_att.persist_attachments_with_audio("s_voice_1", incoming, "", named_here=True)
    assert "[attachment: voice.wav" in text
    assert len(audio_entries) == 1
    entry = audio_entries[0]
    assert entry["kind"] == "voice"
    assert entry["transcription"]["status"] == "pending"
    assert entry["duration_ms"] == 500
    assert entry["attachment_id"].startswith("att_")


def test_turn_audio_prepare_runs_async_updates_node_and_skips_llm_on_blocked_voice_only(tmp_path, monkeypatch):
    from openprogram.runtime import speech_link
    from openprogram.runtime.conversation.turn_runtime import audio_prepare
    from openprogram.state import audio_attachments as aa
    from openprogram.state.store.session import SessionStore

    db = SessionStore(tmp_path)
    db.create_session("s_voice_2", "main", title="Voice prep")
    session_dir = db._session_dir("s_voice_2")  # noqa: SLF001
    files_dir = session_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    wav_path = files_dir / "clip.wav"
    wav_path.write_bytes(_make_wav(0.5))

    pending = aa.make_audio_attachment(
        sha256="d" * 64,
        stored_path=str(wav_path),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=wav_path.stat().st_size,
        duration_ms=500,
        kind="voice",
        origin="ios_voice_note",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="pending",
    )
    marker = f'[attachment: voice.wav (wav, 16 KB) @json "{wav_path}"]'
    db.append_message("s_voice_2", {
        "id": "u1",
        "role": "user",
        "content": marker,
        "audio_attachments": [pending],
    })

    events = []
    # Case 1: privacy blocked on voice-only message -> should NOT proceed to LLM.
    monkeypatch.setattr(
        speech_link,
        "transcribe_attachment",
        lambda *a, **k: {
            "status": "blocked_by_privacy",
            "text": "",
            "segments": [],
            "language": "auto",
            "engine": "openai",
            "model": "gpt-4o-mini-transcribe",
            "error_code": "cloud_consent_required",
            "error_message": "Cloud authorization required",
            "service": "OpenAI",
        },
    )
    req = SimpleNamespace(session_id="s_voice_2", user_text=marker, attachments=None)
    outcome = audio_prepare.prepare_turn_audio(
        db=db,
        req=req,
        user_msg_id="u1",
        on_event=events.append,
        cancel_event=threading.Event(),
    )
    assert outcome.proceed_to_llm is False
    assert outcome.reason_code == "cloud_consent_required"
    assert any(
        e.get("type") == "chat_response"
        and isinstance(e.get("data"), dict)
        and e["data"].get("type") == "audio_transcription_updated"
        for e in events
    )
    node = db.get_node("s_voice_2", "u1")
    assert node.metadata["audio_attachments"][0]["transcription"]["status"] == "blocked_by_privacy"

    # Case 2: completed transcript updates node metadata and prepares model prompt without mutating raw content.
    db.create_session("s_voice_2b", "main", title="Voice prep ok")
    session_dir2 = db._session_dir("s_voice_2b")  # noqa: SLF001
    files_dir2 = session_dir2 / "files"
    files_dir2.mkdir(parents=True, exist_ok=True)
    wav_path2 = files_dir2 / "clip2.wav"
    wav_path2.write_bytes(_make_wav(0.5))
    marker2 = f'[attachment: voice.wav (wav, 16 KB) @json "{wav_path2}"]'
    pending2 = aa.make_audio_attachment(
        sha256="f" * 64,
        stored_path=str(wav_path2),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=wav_path2.stat().st_size,
        duration_ms=500,
        kind="voice",
        origin="ios_voice_note",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="transcribing",  # simulate interrupted worker state
        attachment_id="att_2",
    )
    db.append_message("s_voice_2b", {
        "id": "u2",
        "role": "user",
        "content": marker2,
        "audio_attachments": [pending2],
    })
    monkeypatch.setattr(
        speech_link,
        "transcribe_attachment",
        lambda *a, **k: {
            "status": "completed",
            "text": "run the unit tests",
            "segments": [{"start_ms": 0, "end_ms": 500, "text": "run the unit tests"}],
            "language": "en",
            "engine": "local",
            "model": "large-v3-turbo-q5_0",
            "error_code": None,
            "error_message": None,
        },
    )
    req2 = SimpleNamespace(session_id="s_voice_2b", user_text=marker2, attachments=None)
    outcome2 = audio_prepare.prepare_turn_audio(
        db=db,
        req=req2,
        user_msg_id="u2",
        on_event=events.append,
        cancel_event=threading.Event(),
        restarted=True,
    )
    assert outcome2.proceed_to_llm is True
    assert "run the unit tests" in req2.user_text
    node2 = db.get_node("s_voice_2b", "u2")
    assert node2.output == marker2  # raw content untouched
    assert node2.metadata["audio_attachments"][0]["transcription"]["text"] == "run the unit tests"

    # DAG renderer must project the same structured trust-tiered transcript on history reload.
    from openprogram.interfaces.server.transcript.rows import _user_row
    from openprogram.runtime.context.session_dag.render import render_dag_messages
    from openprogram.state.store.session.nodes import Graph

    graph = Graph()
    graph.nodes = {n.id: n for n in db.get_nodes("s_voice_2b")}
    rendered_msgs = render_dag_messages(graph, ["u2"], session_directory=str(session_dir2))
    assert len(rendered_msgs) == 1
    assert '<voice-message filename="voice.wav"' in rendered_msgs[0].content[0].text
    assert "run the unit tests" in rendered_msgs[0].content[0].text

    # Transcript row projection exposes structured ``audioAttachments`` for Web/iOS clients.
    projected = _user_row(db.get_messages("s_voice_2b")[-1], "u2", 1.0, db)
    assert len(projected["audioAttachments"]) == 1
    assert projected["audioAttachments"][0]["attachmentId"] == "att_2"
    assert projected["audioAttachments"][0]["transcription"]["text"] == "run the unit tests"

    # Case 3: cancellation during audio preparation marks attachment cancelled and does not run LLM.
    db.create_session("s_voice_cancel", "main", title="Voice cancel")
    c_dir = db._session_dir("s_voice_cancel")  # noqa: SLF001
    (c_dir / "files").mkdir(parents=True, exist_ok=True)
    c_wav = c_dir / "files" / "c.wav"
    c_wav.write_bytes(_make_wav(0.3))
    c_entry = aa.make_audio_attachment(
        sha256="c" * 64,
        stored_path=str(c_wav),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=c_wav.stat().st_size,
        kind="voice",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="pending",
        attachment_id="att_cancel",
    )
    db.append_message("s_voice_cancel", {
        "id": "u_cancel",
        "role": "user",
        "content": f'[attachment: voice.wav (wav, 10 KB) @json "{c_wav}"]',
        "audio_attachments": [c_entry],
    })
    cancel_ev = threading.Event()
    cancel_ev.set()
    cancel_outcome = audio_prepare.prepare_turn_audio(
        db=db,
        req=SimpleNamespace(session_id="s_voice_cancel", user_text="", attachments=None),
        user_msg_id="u_cancel",
        on_event=events.append,
        cancel_event=cancel_ev,
    )
    assert cancel_outcome.cancelled is True
    assert cancel_outcome.proceed_to_llm is False
    assert db.get_node("s_voice_cancel", "u_cancel").metadata["audio_attachments"][0]["transcription"]["status"] == "cancelled"


def test_session_audio_transcribe_route_resolves_by_id_without_client_path(tmp_path, monkeypatch):
    from openprogram.interfaces.server.routes.settings import voice as routes
    from openprogram.runtime import speech_link
    from openprogram.state import audio_attachments as aa
    from openprogram.state.store.session import SessionStore

    db = SessionStore(tmp_path)
    db.create_session("s_route_1", "main", title="Route test")
    session_dir = db._session_dir("s_route_1")  # noqa: SLF001
    files_dir = session_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    wav_path = files_dir / "note.wav"
    wav_path.write_bytes(_make_wav(0.4))

    entry = aa.make_audio_attachment(
        sha256="e" * 64,
        stored_path=str(wav_path),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=wav_path.stat().st_size,
        duration_ms=400,
        kind="voice",
        origin="ios_voice_note",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="failed",
        error_code="unreachable",
    )
    db.append_message("s_route_1", {
        "id": "u_route",
        "role": "user",
        "content": f'[attachment: voice.wav (wav, 13 KB) @json "{wav_path}"]',
        "audio_attachments": [entry],
    })
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(
        "openprogram.interfaces.server.routes.chat_branches._authorize_chat_write_session",
        lambda actor, sid, bound: None,
    )

    seen_paths = []
    monkeypatch.setattr(
        speech_link,
        "transcribe_attachment",
        lambda path, **kw: seen_paths.append((path, kw))
        or {
            "status": "completed",
            "text": "hello from ios",
            "segments": [],
            "language": "en",
            "engine": "local",
            "model": "large-v3-turbo-q5_0",
            "error_code": None,
            "error_message": None,
        },
    )

    # Inject realistic OwnerAuthMiddleware authority dicts via ASGI middleware so
    # RBAC / limited_access checks run against real scope state (not missing authority).
    from openprogram.runtime.permissions.authority import local_owner_authority

    owner_auth = local_owner_authority()
    owner_id = owner_auth["principal_id"]
    auth_box: dict[str, object] = {
        "authority": dict(owner_auth),
        "session_id": None,
    }

    app = FastAPI()

    @app.middleware("http")
    async def _inject_authority(request, call_next):
        state = request.scope.setdefault("state", {})
        state["authority"] = auth_box["authority"]
        if auth_box["session_id"]:
            state["session_id"] = auth_box["session_id"]
        else:
            state.pop("session_id", None)
        return await call_next(request)

    routes.register(app)
    client = TestClient(app)

    # Unknown attachment ID returns 404.
    missing = client.post("/api/sessions/s_route_1/audio/att_missing/transcribe", json={})
    assert missing.status_code == 404

    # Real unscoped owner succeeds with allow_cloud_once=True -> 200 (and internal cache keys omitted).
    res = client.post(
        f"/api/sessions/s_route_1/audio/{entry['attachment_id']}/transcribe",
        json={"language": "en", "force": True, "allow_cloud_once": True},
    )
    assert res.status_code == 200
    payload = res.json()
    assert payload["attachment"]["transcription"]["status"] == "completed"
    assert payload["attachment"]["transcription"]["text"] == "hello from ios"
    assert "cache_key" not in payload["attachment"]["transcription"]
    assert seen_paths[0][0] == str(wav_path)
    assert seen_paths[0][1]["force"] is True
    assert seen_paths[0][1]["allow_cloud_once"] is True
    updated_node = db.get_node("s_route_1", "u_route")
    assert updated_node.metadata["audio_attachments"][0]["transcription"]["text"] == "hello from ios"

    # Security containment: a tampered stored_path outside session_dir/files MUST be rejected with 404.
    outside = tmp_path / "secret.wav"
    outside.write_bytes(_make_wav(0.2))
    escaped = aa.make_audio_attachment(
        sha256="9" * 64,
        stored_path=str(outside),
        filename="secret.wav",
        mime_type="audio/wav",
        size_bytes=outside.stat().st_size,
        kind="audio",
        trust_level=aa.TRUST_UPLOADED_FILE,
        status="pending",
        attachment_id="att_escape",
    )
    db.create_session("s_route_2", "main", title="Escape test")
    db.append_message("s_route_2", {
        "id": "u_escape",
        "role": "user",
        "content": "hi",
        "audio_attachments": [escaped],
    })
    res_escape = client.post("/api/sessions/s_route_2/audio/att_escape/transcribe", json={})
    assert res_escape.status_code == 404
    assert len(seen_paths) == 1

    # Real scoped api_key actor (even with role="owner" and scopes=["*"]) can transcribe
    # with allow_cloud_once=False (-> 200), but MUST get 403 on allow_cloud_once=True.
    owner_apikey_auth = {
        "speaker_kind": "api_key",
        "speaker_id": "api_key/key_testowner",
        "speaker_display": "CI Owner Key",
        "principal_id": owner_id,
        "authority_tier": "owner",
        "interaction": "non-interactive",
        "role": "owner",
        "scopes": ["*"],
        "workspace_id": "default",
        "tenant_id": "default",
        "org_id": None,
        "key_id": "key_testowner",
    }
    auth_box["authority"] = dict(owner_apikey_auth)
    res_apikey_ok = client.post(
        f"/api/sessions/s_route_1/audio/{entry['attachment_id']}/transcribe",
        json={"allow_cloud_once": False},
    )
    assert res_apikey_ok.status_code == 200
    res_apikey_blocked = client.post(
        f"/api/sessions/s_route_1/audio/{entry['attachment_id']}/transcribe",
        json={"allow_cloud_once": True},
    )
    assert res_apikey_blocked.status_code == 403

    # Real session-bound caller MUST ALSO get 403 on allow_cloud_once=True.
    auth_box["authority"] = dict(owner_auth)
    auth_box["session_id"] = "s_route_1"
    res_bound = client.post(
        f"/api/sessions/s_route_1/audio/{entry['attachment_id']}/transcribe",
        json={"allow_cloud_once": True},
    )
    assert res_bound.status_code == 403

    # Restore unscoped owner for SpeechUnavailable -> 503 test.
    auth_box["authority"] = dict(owner_auth)
    auth_box["session_id"] = None

    def _raise_unavail(*_a, **_k):
        raise speech_link.SpeechUnavailable("speech engine unavailable")

    monkeypatch.setattr(speech_link, "transcribe_attachment", _raise_unavail)
    res_503 = client.post(
        f"/api/sessions/s_route_1/audio/{entry['attachment_id']}/transcribe",
        json={"force": True},
    )
    assert res_503.status_code == 503
    assert res_503.json()["code"] == "speech_unavailable"

    # /api/voice/cloud-consent trust boundaries:
    # 1. Unscoped owner (including paired mobile device over non-loopback) succeeds -> 200.
    approved_list: list[str] = []
    monkeypatch.setattr(
        "openprogram.interfaces.speech.speech_to_text.approve_cloud_provider",
        lambda prov: (
            (_ for _ in ()).throw(ValueError("bad provider"))
            if prov not in ("openai", "groq", "elevenlabs")
            else (approved_list.append(prov) or list(approved_list))
        ),
    )
    res_consent_ok = client.post("/api/voice/cloud-consent", json={"provider": "openai"})
    assert res_consent_ok.status_code == 200
    assert res_consent_ok.json()["cloud_approved_providers"] == ["openai"]

    # 2. Invalid provider -> 400.
    res_consent_bad = client.post("/api/voice/cloud-consent", json={"provider": "bogus"})
    assert res_consent_bad.status_code == 400

    # 3. Scoped role="owner" API key MUST be rejected with 403 (even on loopback).
    auth_box["authority"] = dict(owner_apikey_auth)
    assert client.post("/api/voice/cloud-consent", json={"provider": "groq"}).status_code == 403

    # 4. Member API key MUST be rejected with 403.
    auth_box["authority"] = {
        **owner_apikey_auth,
        "speaker_id": "api_key/key_member",
        "principal_id": "member-1",
        "authority_tier": "paired",
        "role": "member",
        "scopes": ["chat:write"],
        "key_id": "key_member",
    }
    assert client.post("/api/voice/cloud-consent", json={"provider": "groq"}).status_code == 403

    # 5. Session-bound owner MUST be rejected with 403.
    auth_box["authority"] = dict(owner_auth)
    auth_box["session_id"] = "s_route_1"
    assert client.post("/api/voice/cloud-consent", json={"provider": "groq"}).status_code == 403


def test_naming_reply_row_skips_audio_transcription_updated_and_dag_renders_empty_content_audio_node(tmp_path):
    from openprogram.runtime.context.session_dag.render import render_dag_messages
    from openprogram.runtime.conversation.turn_runtime.stream_tap import naming_reply_row
    from openprogram.state import audio_attachments as aa
    from openprogram.state.store.session import SessionStore
    from openprogram.state.store.session.nodes import Graph

    # naming_reply_row must NOT stamp assistant row_id onto user-scoped audio_transcription_updated frames.
    captured = []
    wrapped = naming_reply_row(captured.append, "s_dag", "u1", "u1_reply")
    wrapped({
        "type": "chat_response",
        "data": {
            "type": "audio_transcription_updated",
            "session_id": "s_dag",
            "msg_id": "u1",
            "attachment_id": "att_1",
        },
    })
    assert "row_id" not in captured[0]["data"]

    # DAG renderer must NOT drop a user node with empty output when it carries structured audio_attachments.
    db = SessionStore(tmp_path)
    db.create_session("s_dag", "main", title="Empty output audio")
    entry = aa.make_audio_attachment(
        sha256="1" * 64,
        stored_path=str(tmp_path / "voice.wav"),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=512,
        duration_ms=400,
        kind="voice",
        origin="ios_voice_note",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="completed",
        text="check build status",
    )
    db.append_message("s_dag", {
        "id": "u_empty",
        "role": "user",
        "content": "",
        "audio_attachments": [entry],
    })
    graph = Graph()
    graph.nodes = {n.id: n for n in db.get_nodes("s_dag")}
    msgs = render_dag_messages(graph, ["u_empty"])
    assert len(msgs) == 1
    assert "check build status" in msgs[0].content[0].text


def test_reconcile_interrupted_audio_and_end_failed_before_reply_settle_session_status(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import audio_prepare
    from openprogram.runtime.conversation.turn_runtime.completion import end_failed_before_reply
    from openprogram.runtime.conversation.turn_runtime.types import TurnResult
    from openprogram.state import audio_attachments as aa
    from openprogram.state.store.session import SessionStore

    db = SessionStore(tmp_path)
    db.create_session("s_rec", "main", title="Reconcile test")
    db.update_session("s_rec", status="running")
    entry = aa.make_audio_attachment(
        sha256="2" * 64,
        stored_path=str(tmp_path / "v.wav"),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=512,
        kind="voice",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="transcribing",
        attachment_id="att_rec",
    )
    db.append_message("s_rec", {
        "id": "u_rec",
        "role": "user",
        "content": '[attachment: voice.wav (wav, 1 KB) @json "/tmp/v.wav"]',
        "audio_attachments": [entry],
    })

    emitted = []
    reconciled = audio_prepare.reconcile_interrupted_audio(
        db, "s_rec", "u_rec", reason_code="worker_restarted", on_event=emitted.append,
    )
    assert len(reconciled) == 1
    tx = db.get_node("s_rec", "u_rec").metadata["audio_attachments"][0]["transcription"]
    assert tx["status"] == "failed"
    assert tx["error_code"] == "worker_restarted"
    assert emitted[0]["type"] == "chat_response"
    assert emitted[0]["data"]["type"] == "audio_transcription_updated"

    # end_failed_before_reply settles session status out of "running" and emits error frame.
    frames = []
    req = SimpleNamespace(session_id="s_rec", background=False, source="web", interaction=None)
    monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime._drain_send_message_inbox", lambda _sid: None)
    end_failed_before_reply(
        TurnResult(
            final_text="",
            user_msg_id="u_rec",
            assistant_msg_id="u_rec_reply",
            failed=True,
            error="Cloud authorization required",
            error_reason="cloud_consent_required",
        ),
        {"type": "error", "session_id": "s_rec", "msg_id": "u_rec", "content": "Cloud authorization required"},
        db=db,
        req=req,
        user_msg_id="u_rec",
        on_event=frames.append,
        defer=False,
    )
    assert db.get_session("s_rec")["status"] != "running"
    assert frames[0]["type"] == "chat_response"
    assert frames[0]["data"]["type"] == "error"


def test_execution_event_effects_reconciles_audio_on_paused_restart_pending(tmp_path, monkeypatch):
    from openprogram.runtime.execution.event_effects import ExecutionEventEffects
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.state import audio_attachments as aa
    from openprogram.state.store.session import SessionStore

    db = SessionStore(tmp_path)
    db.create_session("s_paused_rec", "main", title="Paused restart audio")
    entry = aa.make_audio_attachment(
        sha256="3" * 64,
        stored_path=str(tmp_path / "p.wav"),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=512,
        kind="voice",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="transcribing",
        attachment_id="att_paused",
    )
    db.append_message("s_paused_rec", {
        "id": "u_paused",
        "role": "user",
        "content": '[attachment: voice.wav (wav, 1 KB) @json "/tmp/p.wav"]',
        "audio_attachments": [entry],
    })
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)

    paused_exec = SimpleNamespace(
        execution_id="exec_p1",
        session_id="s_paused_rec",
        status=ExecutionStatus.PAUSED,
        status_version=2,
        current_attempt_id=None,
        reason_code="restart_pending",
        parent_execution_id=None,
        terminal_at=None,
        updated_at=1.0,
    )
    fake_store = SimpleNamespace(
        latest_global_event_sequence=lambda: 0,
        execution_snapshot_at=lambda _eid, _seq: paused_exec,
        get_execution=lambda _eid: paused_exec,
        get_execution_input=lambda _eid: SimpleNamespace(
            user_message_id="u_paused",
            assistant_message_id="u_paused_reply",
        ),
    )
    effects = ExecutionEventEffects(fake_store, after=0)
    event = SimpleNamespace(execution_id="exec_p1", sequence=1, kind="execution.updated")
    effects.apply(event, notify_clients=False)

    tx = db.get_node("s_paused_rec", "u_paused").metadata["audio_attachments"][0]["transcription"]
    assert tx["status"] == "failed"
    assert tx["error_code"] == "worker_restarted"


def test_desktop_previewjson_audio_only_marker_does_not_trigger_llm_and_worker_shutdown_keeps_pending(
    tmp_path, monkeypatch,
):
    from openprogram.runtime import speech_link
    from openprogram.runtime.conversation import run_control
    from openprogram.runtime.conversation.turn_runtime import audio_prepare
    from openprogram.state import audio_attachments as aa
    from openprogram.state.messages.attachment_markers import format_marker
    from openprogram.state.store.session import SessionStore

    db = SessionStore(tmp_path)
    db.create_session("s_desktop_audio", "main", title="Desktop audio")
    session_dir = db._session_dir("s_desktop_audio")  # noqa: SLF001
    files_dir = session_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    stored_wav = files_dir / f"{'a' * 64}.wav"
    stored_wav.write_bytes(_make_wav(0.3))
    desktop_src = tmp_path / "Desktop" / "interview.wav"

    # Desktop attachment marker carries @json "<source_path>" @previewjson "<files/sha.wav>".
    marker = format_marker("interview.wav", desktop_src, stored_wav.stat().st_size, "audio/wav", preview_path=stored_wav)
    entry = aa.make_audio_attachment(
        sha256="a" * 64,
        stored_path=str(stored_wav),
        filename="interview.wav",
        mime_type="audio/wav",
        size_bytes=stored_wav.stat().st_size,
        kind="audio",
        origin="desktop_upload",
        trust_level=aa.TRUST_UPLOADED_FILE,
        status="pending",
        attachment_id="att_desk",
    )
    db.append_message("s_desktop_audio", {
        "id": "u_desk",
        "role": "user",
        "content": marker,
        "audio_attachments": [entry],
    })
    monkeypatch.setattr(
        speech_link,
        "transcribe_attachment",
        lambda *a, **k: {
            "status": "blocked_by_privacy",
            "text": "",
            "segments": [],
            "error_code": "cloud_consent_required",
            "error_message": "Cloud authorization required",
        },
    )
    outcome = audio_prepare.prepare_turn_audio(
        db=db,
        req=SimpleNamespace(session_id="s_desktop_audio", user_text=marker, attachments=None),
        user_msg_id="u_desk",
    )
    assert outcome.proceed_to_llm is False
    assert outcome.reason_code == "cloud_consent_required"

    # Graceful worker shutdown interrupts in-flight prepare_turn_audio with worker_stopping=True
    # and keeps the attachment "pending" (NOT user-cancelled).
    db.create_session("s_shut", "main", title="Shutdown test")
    s_dir = db._session_dir("s_shut")  # noqa: SLF001
    (s_dir / "files").mkdir(parents=True, exist_ok=True)
    s_wav = s_dir / "files" / f"{'b' * 64}.wav"
    s_wav.write_bytes(_make_wav(0.3))
    s_entry = aa.make_audio_attachment(
        sha256="b" * 64,
        stored_path=str(s_wav),
        filename="voice.wav",
        mime_type="audio/wav",
        size_bytes=s_wav.stat().st_size,
        kind="voice",
        trust_level=aa.TRUST_VOICE_NOTE,
        status="pending",
        attachment_id="att_shut",
    )
    db.append_message("s_shut", {
        "id": "u_shut",
        "role": "user",
        "content": format_marker("voice.wav", s_wav, s_wav.stat().st_size, "audio/wav"),
        "audio_attachments": [s_entry],
    })

    def _simulate_shutdown(*_a, cancel_event=None, **_k):
        run_control.begin_worker_shutdown()
        assert cancel_event is not None and cancel_event.is_set()
        return {"status": "cancelled", "text": "", "segments": []}

    monkeypatch.setattr(speech_link, "transcribe_attachment", _simulate_shutdown)
    try:
        shut_outcome = audio_prepare.prepare_turn_audio(
            db=db,
            req=SimpleNamespace(session_id="s_shut", user_text="", attachments=None),
            user_msg_id="u_shut",
            cancel_event=threading.Event(),
        )
    finally:
        run_control.reset_worker_shutdown()
    assert shut_outcome.worker_stopping is True
    assert shut_outcome.cancelled is False
    assert db.get_node("s_shut", "u_shut").metadata["audio_attachments"][0]["transcription"]["status"] == "pending"

    # Plain cancel_event.set() mid-transcription (without wakeups.fire) MUST immediately
    # reflect on the cancel_event passed into transcribe_attachment.
    plain_cancel = threading.Event()
    saw_cancelled = []

    def _simulate_plain_cancel(*_a, cancel_event=None, **_k):
        assert cancel_event is not None and not cancel_event.is_set()
        plain_cancel.set()
        saw_cancelled.append(cancel_event.is_set())
        return {"status": "cancelled", "text": "", "segments": []}

    monkeypatch.setattr(speech_link, "transcribe_attachment", _simulate_plain_cancel)
    plain_outcome = audio_prepare.prepare_turn_audio(
        db=db,
        req=SimpleNamespace(session_id="s_shut", user_text="", attachments=None),
        user_msg_id="u_shut",
        cancel_event=plain_cancel,
    )
    assert saw_cancelled == [True]
    assert plain_outcome.cancelled is True
    assert db.get_node("s_shut", "u_shut").metadata["audio_attachments"][0]["transcription"]["status"] == "cancelled"


def test_voice_status_exposes_privacy_settings_and_policy_change_broadcasts(monkeypatch):
    """GET /api/voice/status exposes Phase 0B privacy/audio settings and set_setting broadcasts voice_policy_changed."""
    import asyncio
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server import server as srv_mod
    from openprogram.interfaces.server.routes.settings import voice as voice_routes
    from openprogram.interfaces.server.websocket_actions.settings import handle_set_setting
    from openprogram.state.user import config as user_cfg

    user_cfg.update_config(lambda c: c.update({
        "voice": {
            "cloud_policy": "local_only",
            "cloud_approved_providers": ["openai"],
            "auto_transcribe_voice_messages": False,
            "max_auto_transcribe_minutes": 45,
            "audio_attachment_mode": "path_only",
        }
    }))

    app = FastAPI()
    voice_routes.register(app)
    client = TestClient(app)
    resp = client.get("/api/voice/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["cloud_policy"] == "local_only"
    assert body["cloud_approved_providers"] == ["openai"]
    assert body["auto_transcribe_voice_messages"] is False
    assert body["max_auto_transcribe_minutes"] == 45
    assert body["audio_attachment_mode"] == "path_only"

    broadcasts: list[dict] = []
    monkeypatch.setattr(srv_mod, "_broadcast", lambda payload, **_k: broadcasts.append(json.loads(payload)))

    sent: list[dict] = []

    class _WS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    asyncio.run(handle_set_setting(_WS(), {"key": "voice.cloud_policy", "value": "ask_before_cloud"}))
    assert sent and sent[0]["type"] == "setting_result"
    assert sent[0]["data"]["value"] == "ask_before_cloud"
    assert any(
        b.get("type") == "voice_policy_changed" and b.get("data", {}).get("cloud_policy") == "ask_before_cloud"
        for b in broadcasts
    )

    # ClientIdentity {name: "ios"} resolves origin to "ios_voice_note".
    from openprogram.interfaces.server.websocket_actions.chat import turn as turn_mod
    from types import SimpleNamespace

    captured_surface: list[str] = []

    async def _fake_persist(sid, atts, text, *, named_here, client_surface=""):
        captured_surface.append(client_surface)
        return text, []

    monkeypatch.setattr(turn_mod, "_persist_attachments_with_audio_async", _fake_persist)
    monkeypatch.setattr(turn_mod, "_attachments_for_dispatch", lambda atts, **_k: atts)
    req = SimpleNamespace(
        session_id="s_ios_origin",
        cmd={"client": {"name": "ios"}},
        attachments=[{"data": "AA==", "type": "audio", "voice": True, "filename": "v.m4a"}],
        text="",
        from_owner=True,
        recording_images=None,
        kept_audio=None,
    )
    asyncio.run(turn_mod._persist_turn_attachments(None, req, "m_ios"))  # noqa: SLF001
    assert captured_surface == ["ios"]


