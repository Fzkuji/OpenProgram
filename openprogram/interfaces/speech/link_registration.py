"""The speech interface's implementation of the core's speech link.

``openprogram.runtime.speech_link`` is how core code turns audio into text
without importing this interface. This module implements it with
:mod:`openprogram.interfaces.speech.speech_to_text` and registers it when
``openprogram.interfaces.speech`` is imported.

The operation looks ``speech_to_text.transcribe`` up when it runs, so the engines load
on first use and a test that patches ``speech_to_text.transcribe`` is seen.
"""
from __future__ import annotations

from openprogram.runtime import speech_link


class SpeechToText:
    """Speech to text with the engine chosen in Settings → Voice."""

    def transcribe(self, audio: bytes, language: str | None = None) -> dict[str, str]:
        from openprogram.interfaces.speech import speech_to_text
        if language is None:
            return speech_to_text.transcribe(audio)
        try:
            return speech_to_text.transcribe(audio, language=language)
        except TypeError:
            return speech_to_text.transcribe(audio)

    def transcribe_segments(self, audio: bytes, language: str = "") -> dict:
        from openprogram.interfaces.speech import speech_to_text
        return speech_to_text.transcribe_segments(audio, language or "auto")

    def transcribe_file(self, path: str, language: str = "") -> dict:
        from pathlib import Path
        from openprogram.interfaces.speech import audio, speech_to_text
        try:
            wav = audio.to_wav(Path(path))
        except audio.AudioError as exc:
            raise speech_link.TranscriptionError(str(exc), zh=exc.zh) from exc
        duration, peak = audio.wav_info(wav)
        if peak < audio.SILENCE_PEAK:
            # Whisper invents text ("Thank you.") for silent audio.
            return {"duration_ms": duration, "silent": True, "segments": [], "engine": "", "model": ""}
        result = speech_to_text.transcribe_segments(wav, language or "auto")
        return {"duration_ms": duration, "silent": False, **result}

    def diarize(self, chunks: list[tuple[int, str]]) -> list[tuple[int, int, int]]:
        from pathlib import Path
        from openprogram.interfaces.speech import audio, diarize

        def converted():
            for t_ms, path in chunks:
                try:
                    yield int(t_ms), audio.to_wav(Path(path))
                except (audio.AudioError, OSError):
                    continue  # a chunk that does not convert was not transcribed either
        try:
            return diarize.run(converted())
        except diarize.Unavailable as exc:
            raise speech_link.DiarizationUnavailable(exc.reason, str(exc), zh=exc.zh) from exc

    def readiness(self) -> dict:
        from openprogram.interfaces.speech import audio, speech_to_text
        try:
            speech = speech_to_text.resolve_engine() is not None
        except Exception:
            speech = False
        return {"speech": speech, "ffmpeg": audio.ffmpeg() is not None, "ffmpeg_missing": audio.MISSING,
                "ffmpeg_missing_zh": audio.MISSING_ZH}


speech_link.register(SpeechToText())


def _page_speaks(text: str, voice: str) -> bytes | None:
    from openprogram.interfaces.speech import text_to_speech
    return text_to_speech.synthesize(text, voice)


def _page_hears(data: bytes, mime: str, language: str) -> str:
    """An artifact page's dictation: its recording as WAV, then the engine
    chosen in Settings → Voice; silence says nothing."""
    import os
    import tempfile
    from pathlib import Path
    from openprogram.interfaces.speech import audio, speech_to_text
    from openprogram.models.gateway import speech_port

    suffix = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/wav": ".wav"}.get(mime, ".webm")
    fd, path = tempfile.mkstemp(prefix="openprogram-dictation-", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:
            wav = audio.to_wav(Path(path))
        except audio.AudioError as exc:
            raise speech_port.Unavailable(str(exc), zh=exc.zh) from exc
    finally:
        Path(path).unlink(missing_ok=True)
    if audio.wav_info(wav)[1] < audio.SILENCE_PEAK:
        return ""
    try:
        if language:
            found = speech_to_text.transcribe_segments(wav, language.split("-")[0].lower())
            return " ".join(str(s.get("text") or "").strip() for s in found.get("segments") or []).strip()
        return str(speech_to_text.transcribe(wav).get("text") or "").strip()
    except speech_to_text.VoiceError as exc:
        raise speech_port.Unavailable(str(exc), zh=exc.zh) from exc


def _register_page_speech() -> None:
    from openprogram.models.gateway import speech_port
    speech_port.register(speak=_page_speaks, transcribe=_page_hears)


_register_page_speech()
