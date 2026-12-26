"""Voice routes — speech to text for the composer's microphone, and answers read aloud.

Endpoints:
  GET  /api/voice/status      engine choice, what ``auto`` resolves to, and
                              which engines are usable on this computer
                              (``speech`` names the engine that reads aloud)
  POST /api/voice/transcribe  body = one recorded phrase as WAV → {text}, or
                              {error, code, service} saying why there is none
  POST /api/voice/speak       {text} → MP3 by the engine of ``tts.provider``, or
                              {error, code, service} saying why there is none

The engines live in :mod:`openprogram.interfaces.speech.speech_to_text` and
:mod:`openprogram.interfaces.speech.text_to_speech`.
"""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from openprogram.host._platform.language import said, tr


class SpeakRequest(BaseModel):
    # The page sends an answer in pieces; OpenAI takes at most 4096 characters.
    text: str = Field(min_length=1, max_length=4000)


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
