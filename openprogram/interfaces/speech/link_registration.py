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

    def transcribe_attachment(
        self,
        path: str,
        *,
        sha256: str = "",
        language: str = "auto",
        cloud_policy: str | None = None,
        allow_cloud_once: bool = False,
        force: bool = False,
        max_minutes: int | None = None,
        cache_dir: str | None = None,
        cancel_event=None,
        on_progress=None,
    ) -> dict:
        from openprogram.interfaces.speech import ingest
        return ingest.transcribe_attachment(
            path,
            sha256=sha256,
            language=language,
            cloud_policy=cloud_policy,
            allow_cloud_once=allow_cloud_once,
            force=force,
            max_minutes=max_minutes,
            cache_dir=cache_dir,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )

    def probe_audio_duration_ms(self, path: str) -> int | None:
        from pathlib import Path
        from openprogram.interfaces.speech import audio
        return audio.probe_duration_ms(Path(path))


speech_link.register(SpeechToText())
