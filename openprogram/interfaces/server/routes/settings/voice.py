"""Voice routes — speech to text for the composer's microphone, session audio
transcription by ID, cloud consent approval, and answers read aloud.

Endpoints:
  GET  /api/voice/status      engine choice, what ``auto`` resolves to, privacy
                              policy, and which engines are usable on this
                              computer (``speech`` names the engine that reads aloud)
  POST /api/voice/transcribe  body = one recorded phrase as WAV → {text}, or
                              {error, code, service} saying why there is none
  POST /api/voice/speak       {text} → MP3 by the engine of ``tts.provider``, or
                              {error, code, service} saying why there is none
  POST /api/voice/cloud-consent
                              {provider} → persist explicit approval for a cloud
                              speech provider under ``ask_before_cloud``
  POST /api/sessions/{session_id}/audio/{attachment_id}/transcribe
                              resolve stored audio strictly from session metadata
                              by ID (never client path), transcribe with cache,
                              update the user node, and broadcast the result

The engines live in :mod:`openprogram.interfaces.speech.speech_to_text`,
:mod:`openprogram.interfaces.speech.ingest`, and
:mod:`openprogram.interfaces.speech.text_to_speech`.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from openprogram.host._platform.language import said, tr

_log = logging.getLogger(__name__)


class SpeakRequest(BaseModel):
    # The page sends an answer in pieces; OpenAI takes at most 4096 characters.
    text: str = Field(min_length=1, max_length=4000)


class CloudConsentRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=40)


class SessionAudioTranscribeRequest(BaseModel):
    language: str | None = Field(default=None, max_length=20)
    force: bool = False
    allow_cloud_once: bool = False


def _locate_session_audio(db: Any, session_id: str, attachment_id: str) -> tuple[str, dict[str, Any], Path, Path] | None:
    """Resolve ``(msg_id, audio_entry, verified_file_path, session_dir)`` strictly inside ``session_dir/files``."""
    try:
        session_dir = Path(db._session_dir(session_id)).resolve()  # noqa: SLF001
        files_root = (session_dir / "files").resolve()
    except Exception:
        return None
    try:
        nodes = db.get_nodes(session_id)
    except Exception:
        return None
    for node in nodes or ():
        if not getattr(node, "is_user", lambda: False)():
            continue
        meta = getattr(node, "metadata", None) or {}
        entries = meta.get("audio_attachments")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("attachment_id") != attachment_id:
                continue
            raw_path = str(entry.get("stored_path") or "").strip()
            if not raw_path:
                return None
            try:
                resolved = Path(raw_path).resolve()
            except OSError:
                return None
            # Hard containment check: file MUST reside strictly under this session's files/ folder.
            if not resolved.is_relative_to(files_root) or not resolved.is_file():
                return None
            return str(node.id), dict(entry), resolved, session_dir
    return None


def _sanitize_route_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``entry`` without internal cache implementation fields."""
    out = dict(entry)
    tx = entry.get("transcription")
    if isinstance(tx, dict):
        out["transcription"] = {
            k: v for k, v in tx.items() if k not in ("cache_key", "preprocess_version")
        }
    return out


def _run_session_audio_transcribe(
    session_id: str,
    attachment_id: str,
    params: SessionAudioTranscribeRequest,
) -> tuple[int, dict[str, Any]]:
    """Blocking worker for ``POST /api/sessions/{session_id}/audio/{attachment_id}/transcribe``."""
    from openprogram.runtime import speech_link
    from openprogram.runtime.context import session_database
    from openprogram.state import audio_attachments as aa

    db = session_database.default_db()
    located = _locate_session_audio(db, session_id, attachment_id)
    if located is None:
        return 404, {
            "error": tr("Audio attachment not found in this conversation.", "在此对话中找不到该音频附件。"),
            "code": "not_found",
        }
    msg_id, entry, resolved_path, session_dir = located
    cache_dir = str(session_dir)
    tx_prev = entry.get("transcription") if isinstance(entry.get("transcription"), dict) else {}
    lang = params.language or str(tx_prev.get("language") or "auto")

    try:
        result = speech_link.transcribe_attachment(
            str(resolved_path),
            sha256=str(entry.get("sha256") or ""),
            language=lang,
            allow_cloud_once=params.allow_cloud_once,
            force=params.force,
            cache_dir=cache_dir,
        )
    except speech_link.SpeechUnavailable as exc:
        return 503, {"error": said(exc), "code": "speech_unavailable"}
    except speech_link.TranscriptionError as exc:
        return 422, {"error": said(exc), "code": getattr(exc, "code", "") or "transcription_failed"}
    updated = aa.merge_audio_attachment_entry(
        db,
        session_id,
        msg_id,
        attachment_id,
        {
            **result,
            "progress": 1.0 if result.get("status") == "completed" else None,
        },
    )
    final_entry = updated or aa.apply_transcription_update(entry, result)
    public_entry = aa.public_audio_attachment(final_entry)

    # Best-effort broadcast to connected Web and mobile views of this session.
    try:
        from openprogram.interfaces.server import server as _srv
        _srv._broadcast(json.dumps({  # noqa: SLF001
            "type": "chat_response",
            "data": {
                "type": "audio_transcription_updated",
                "session_id": session_id,
                "msg_id": msg_id,
                "attachment_id": attachment_id,
                "attachment": public_entry,
            },
        }, default=str))
    except Exception:
        _log.debug("audio_transcription_updated broadcast skipped", exc_info=True)

    status_code = 422 if result.get("status") in ("blocked_by_privacy", "failed") else 200
    return status_code, {
        "session_id": session_id,
        "msg_id": msg_id,
        "attachment": _sanitize_route_entry(final_entry),
        "public_attachment": public_entry,
    }


def register(app):
    @app.get("/api/voice/status")
    async def api_voice_status():
        from openprogram.interfaces.speech import speech_to_text as voice
        from openprogram.interfaces.speech import text_to_speech
        status = await asyncio.to_thread(voice.status)
        return JSONResponse({**status, "speech": await asyncio.to_thread(text_to_speech.status)})

    @app.post("/api/voice/speak")
    def api_voice_speak(body: SpeakRequest):
        from openprogram.interfaces.speech import text_to_speech
        try:
            audio = text_to_speech.audio(body.text)
        except text_to_speech.SpeechError as exc:
            return JSONResponse({"error": said(exc), "code": exc.code, "service": exc.service}, status_code=422)
        return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})

    @app.post("/api/voice/transcribe")
    async def api_voice_transcribe(request: Request):
        from openprogram.interfaces.speech import speech_to_text as voice
        audio = await request.body()
        if len(audio) > voice.MAX_AUDIO_BYTES:
            return JSONResponse({"error": tr("The recording is too long to transcribe in one piece.", "录音太长，无法一次转写。"),
                                 "code": "too_long", "service": ""}, status_code=413)
        try:
            result = await asyncio.to_thread(voice.transcribe, audio)
        except voice.VoiceError as exc:
            return JSONResponse({"error": said(exc), "code": exc.code, "service": exc.service}, status_code=422)
        return JSONResponse(result)

    @app.post("/api/voice/cloud-consent")
    async def api_voice_cloud_consent(request: Request, body: CloudConsentRequest):
        from openprogram.interfaces.server.rbac import limited_access, require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        if limited_access(getattr(request, "scope", None)):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        def _approve() -> list[str]:
            from openprogram.interfaces.speech import speech_to_text as voice
            return voice.approve_cloud_provider(body.provider)

        try:
            approved = await asyncio.to_thread(_approve)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid_provider"}, status_code=400)
        return JSONResponse({"ok": True, "cloud_approved_providers": approved})

    @app.post("/api/sessions/{session_id}/audio/{attachment_id}/transcribe")
    async def api_session_audio_transcribe(
        session_id: str,
        attachment_id: str,
        request: Request,
        body: SessionAudioTranscribeRequest | None = None,
    ):
        from openprogram.interfaces.server.rbac import limited_access
        from openprogram.interfaces.server.routes import chat_branches
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        actor, bound_session, _body, auth_err = chat_branches._require_chat_write_actor(request, None)  # noqa: SLF001
        if auth_err is not None:
            return auth_err
        tenant_err = await asyncio.to_thread(
            chat_branches._authorize_chat_write_session, actor, session_id, bound_session,  # noqa: SLF001
        )
        if tenant_err is not None:
            return tenant_err

        params = body or SessionAudioTranscribeRequest()
        if params.allow_cloud_once:
            scoped = limited_access(getattr(request, "scope", None)) or (
                isinstance(actor, dict) and str(actor.get("speaker_kind") or "") in SCOPED_SPEAKER_KINDS
            )
            if scoped:
                return JSONResponse(
                    {"error": tr("Only the owner may override cloud voice consent.", "只有所有者可以授权云端语音处理。"),
                     "code": "forbidden"},
                    status_code=403,
                )

        status_code, payload = await asyncio.to_thread(
            _run_session_audio_transcribe, session_id, attachment_id, params,
        )
        return JSONResponse(payload, status_code=status_code)
