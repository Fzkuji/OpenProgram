"""Unified audio attachment transcription: duration probing, 5-minute chunking,
privacy gating, bounded concurrency, cancellation, and composite-key caching.

All asynchronous audio ingestion paths (iOS voice notes, Web/Desktop audio
uploads, channel voice messages, and session re-transcription routes) share
this single pipeline so limits, privacy checks, silence filtering, and cache
invalidation stay consistent everywhere.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.speech import audio as audio_mod
from openprogram.interfaces.speech import speech_to_text as stt
from openprogram.state.audio_attachments import (
    CACHE_FILENAME,
    PREPROCESS_VERSION,
    cache_key_for,
    read_audio_cache_entry,
    write_audio_cache_entry,
)

_log = logging.getLogger(__name__)

#: Chunk duration in seconds. 5 minutes of 16 kHz mono 16-bit PCM WAV is
#: ~9.6 MB, well inside both local ``MAX_AUDIO_BYTES`` (20 MB) and cloud
#: API upload caps (25 MB).
CHUNK_SECONDS = 300.0
#: Overlap between adjacent chunks so words at boundaries are not split cleanly in half.
OVERLAP_SECONDS = 1.0
#: Default maximum duration accepted for automatic transcription.
DEFAULT_MAX_MINUTES = 30
#: Timeout for each ffmpeg slice conversion and per-chunk local inference.
SLICE_TIMEOUT_S = 120.0
INFERENCE_TIMEOUT_S = 120.0

_SEMAPHORES: dict[str, threading.Semaphore] = {
    "local": threading.Semaphore(1),
    "openai": threading.Semaphore(4),
    "groq": threading.Semaphore(4),
}


def _cancelled(cancel_event: Any) -> bool:
    return bool(cancel_event is not None and callable(getattr(cancel_event, "is_set", None)) and cancel_event.is_set())


def _acquire_slot(engine: str, cancel_event: Any) -> threading.Semaphore | None:
    sem = _SEMAPHORES.get(engine)
    if sem is None:
        return None
    while True:
        if _cancelled(cancel_event):
            return None
        if sem.acquire(timeout=0.05):
            return sem


def _read_max_minutes(override: int | None) -> int:
    if isinstance(override, int) and override >= 1:
        return override
    try:
        from openprogram.state.user.config import read_config
        val = (read_config().get("voice") or {}).get("max_auto_transcribe_minutes")
        if type(val) is int and 1 <= val <= 240:
            return val
    except Exception:
        _log.debug("falling back to default max_auto_transcribe_minutes", exc_info=True)
    return DEFAULT_MAX_MINUTES


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def _read_cache(cache_dir: str | Path | None, sha256: str, key: str) -> dict[str, Any] | None:
    return read_audio_cache_entry(cache_dir, sha256, key)


def _write_cache(
    cache_dir: str | Path | None,
    sha256: str,
    key: str,
    entry: dict[str, Any],
    *,
    source_path: str | Path | None = None,
) -> None:
    write_audio_cache_entry(cache_dir, sha256, key, entry, source_path=source_path)


def _chunk_windows(duration_ms: int | None) -> list[tuple[float, float]]:
    """Return ``[(start_s, length_s), ...]`` windows covering ``duration_ms``."""
    if duration_ms is None or duration_ms <= 0:
        return [(0.0, CHUNK_SECONDS)]
    total_s = duration_ms / 1000.0
    if total_s <= CHUNK_SECONDS:
        return [(0.0, total_s)]
    step_s = max(1.0, CHUNK_SECONDS - OVERLAP_SECONDS)
    windows: list[tuple[float, float]] = []
    start = 0.0
    while start < total_s - 0.05:
        length = min(CHUNK_SECONDS, total_s - start)
        windows.append((start, length))
        if start + length >= total_s - 0.05:
            break
        start += step_s
    return windows


def _merge_segments(chunks_segments: list[tuple[int, list[dict[str, Any]]]]) -> tuple[str, list[dict[str, Any]]]:
    """Offset chunk-local timestamps onto the recording clock and drop overlap duplicates."""
    merged: list[dict[str, Any]] = []
    prev_end_ms = -1
    for offset_ms, segs in chunks_segments:
        for seg in segs:
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            start_ms = offset_ms + max(0, int(seg.get("start_ms") or 0))
            end_ms = offset_ms + max(0, int(seg.get("end_ms") or 0))
            if end_ms < start_ms:
                end_ms = start_ms
            # Drop segments that lie entirely inside the previous chunk's overlap window
            # and repeat the tail text.
            if merged and start_ms < prev_end_ms and merged[-1]["text"] == text:
                continue
            if merged and start_ms < prev_end_ms and end_ms <= prev_end_ms:
                continue
            merged.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})
            if end_ms > prev_end_ms:
                prev_end_ms = end_ms
    full_text = " ".join(seg["text"] for seg in merged).strip()
    return full_text, merged


def _result(
    status: str,
    *,
    text: str = "",
    segments: list[dict[str, Any]] | None = None,
    language: str = "auto",
    engine: str = "",
    model: str = "",
    cache_key: str = "",
    duration_ms: int | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    service: str = "",
    cached: bool = False,
) -> dict[str, Any]:
    return {
        "status": status,
        "text": text,
        "segments": list(segments or []),
        "language": language,
        "engine": engine,
        "model": model,
        "preprocess_version": PREPROCESS_VERSION,
        "cache_key": cache_key,
        "duration_ms": duration_ms,
        "error_code": error_code,
        "error_message": error_message,
        "service": service,
        "cached": cached,
    }


def _resolve_ingest_engine(
    *,
    cloud_policy: str | None,
    allow_cloud_once: bool,
) -> tuple[str, str, stt.VoiceSettings]:
    """Resolve STT engine & model under privacy policy (defaulting to ``ask_before_cloud``)."""
    # Pass a tiny sentinel buffer so ``_engine_for`` runs policy + resolution without size rejection.
    return stt._engine_for(  # noqa: SLF001
        b"RIFF",
        cloud_policy=cloud_policy,
        default_cloud_policy="ask_before_cloud",
        allow_cloud_once=allow_cloud_once,
    )


def transcribe_attachment(
    path: str | os.PathLike[str],
    *,
    sha256: str = "",
    language: str = "auto",
    cloud_policy: str | None = None,
    allow_cloud_once: bool = False,
    force: bool = False,
    max_minutes: int | None = None,
    cache_dir: str | os.PathLike[str] | None = None,
    cancel_event: Any = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Transcribe an audio file on disk with probing, privacy checks, chunking, and caching."""
    source = Path(path)
    norm_lang = stt._normalize_language(language)  # noqa: SLF001

    if _cancelled(cancel_event):
        return _result("cancelled", language=norm_lang)

    if not source.is_file():
        return _result(
            "failed",
            language=norm_lang,
            error_code="missing_file",
            error_message=tr("Audio file not found.", "找不到音频文件。"),
        )

    duration_ms = audio_mod.probe_duration_ms(source)
    limit_minutes = _read_max_minutes(max_minutes)
    if duration_ms is not None and duration_ms > limit_minutes * 60_000:
        return _result(
            "failed",
            language=norm_lang,
            duration_ms=duration_ms,
            error_code="too_long",
            error_message=tr(
                f"Recording is {duration_ms // 60_000} minutes long, exceeding the {limit_minutes}-minute automatic transcription limit.",
                f"录音时长为 {duration_ms // 60_000} 分钟，超过自动转写 {limit_minutes} 分钟上限。",
            ),
        )

    try:
        engine, model, _settings = _resolve_ingest_engine(
            cloud_policy=cloud_policy,
            allow_cloud_once=allow_cloud_once,
        )
    except stt.VoiceError as exc:
        if exc.code in ("cloud_blocked", "cloud_consent_required"):
            return _result(
                "blocked_by_privacy",
                language=norm_lang,
                duration_ms=duration_ms,
                error_code=exc.code,
                error_message=said(exc),
                service=exc.service,
            )
        return _result(
            "failed",
            language=norm_lang,
            duration_ms=duration_ms,
            error_code=exc.code or "no_engine",
            error_message=said(exc),
            service=exc.service,
        )

    file_sha = sha256 or _file_sha256(source)
    ckey = cache_key_for(
        file_sha,
        preprocess_version=PREPROCESS_VERSION,
        language=norm_lang,
        engine=engine,
        model=model,
    )
    if not force:
        hit = _read_cache(cache_dir, file_sha, ckey)
        if hit is not None and hit.get("status") in ("completed", "silent"):
            return _result(
                str(hit["status"]),
                text=str(hit.get("text") or ""),
                segments=list(hit.get("segments") or []),
                language=str(hit.get("language") or norm_lang),
                engine=str(hit.get("engine") or engine),
                model=str(hit.get("model") or model),
                cache_key=ckey,
                duration_ms=hit.get("duration_ms") if hit.get("duration_ms") is not None else duration_ms,
                cached=True,
            )

    sem = _acquire_slot(engine, cancel_event)
    if _cancelled(cancel_event):
        if sem is not None:
            sem.release()
        return _result("cancelled", language=norm_lang, engine=engine, model=model, cache_key=ckey, duration_ms=duration_ms)

    try:
        runner = stt._SEGMENT_RUNNERS[engine]  # noqa: SLF001
        collected: list[tuple[int, list[dict[str, Any]]]] = []
        observed_duration = 0
        any_audible = False
        limit_s = float(limit_minutes * 60)

        def _invoke_runner(wav_bytes: bytes) -> list[dict[str, Any]]:
            if engine == "local":
                try:
                    return runner(
                        wav_bytes, model=model, language=norm_lang,
                        timeout_s=INFERENCE_TIMEOUT_S, cancel_event=cancel_event,
                    )
                except TypeError:
                    return runner(wav_bytes, model=model, language=norm_lang)
            return runner(wav_bytes, model=model, language=norm_lang)

        if duration_ms is not None and duration_ms > 0:
            windows = _chunk_windows(duration_ms)
            total_chunks = len(windows)
            unprobed = False
        else:
            # Never decode an unprobed file whole into RAM: stream-slice in
            # CHUNK_SECONDS steps up to ``limit_s`` (plus one probe window to
            # detect audio continuing beyond the cap).
            step_s = max(1.0, CHUNK_SECONDS - OVERLAP_SECONDS)
            windows = []
            cursor = 0.0
            while cursor < limit_s + 1.0:
                windows.append((cursor, CHUNK_SECONDS))
                cursor += step_s
            total_chunks = len(windows)
            unprobed = True

        for idx, (start_s, length_s) in enumerate(windows):
            if _cancelled(cancel_event):
                return _result(
                    "cancelled",
                    language=norm_lang,
                    engine=engine,
                    model=model,
                    cache_key=ckey,
                    duration_ms=duration_ms or observed_duration or None,
                )
            if on_progress is not None:
                try:
                    on_progress({
                        "status": "transcribing",
                        "chunk_index": idx + 1,
                        "chunk_total": None if unprobed else total_chunks,
                        "progress": None if unprobed else round(idx / max(1, total_chunks), 3),
                        "engine": engine,
                        "model": model,
                    })
                except Exception:
                    _log.debug("on_progress callback failed", exc_info=True)
            try:
                wav = audio_mod.slice_to_wav(
                    source, start_s=start_s, duration_s=length_s, timeout=SLICE_TIMEOUT_S,
                )
            except audio_mod.AudioError as exc:
                return _result(
                    "failed",
                    language=norm_lang,
                    engine=engine,
                    model=model,
                    cache_key=ckey,
                    duration_ms=duration_ms or observed_duration or None,
                    error_code="audio_convert",
                    error_message=said(exc),
                )
            if not wav:
                if unprobed and idx > 0:
                    break
                continue
            chunk_dur_ms, peak = audio_mod.wav_info(wav)
            if chunk_dur_ms <= 0:
                if unprobed and idx > 0:
                    break
                continue
            observed_duration = max(observed_duration, int(start_s * 1000) + chunk_dur_ms)
            if unprobed and observed_duration > limit_minutes * 60_000:
                return _result(
                    "failed",
                    language=norm_lang,
                    engine=engine,
                    model=model,
                    cache_key=ckey,
                    duration_ms=observed_duration,
                    error_code="too_long",
                    error_message=tr(
                        f"Recording exceeds the {limit_minutes}-minute automatic transcription limit.",
                        f"录音时长超过自动转写 {limit_minutes} 分钟上限。",
                    ),
                )
            if len(wav) > stt.MAX_AUDIO_BYTES:
                return _result(
                    "failed",
                    language=norm_lang,
                    engine=engine,
                    model=model,
                    cache_key=ckey,
                    duration_ms=duration_ms or observed_duration,
                    error_code="too_long",
                    error_message=tr("Decoded audio chunk exceeded the size limit.", "解码后的音频分片超过大小上限。"),
                )
            if peak >= audio_mod.SILENCE_PEAK:
                any_audible = True
                try:
                    segs = _invoke_runner(wav)
                except stt.VoiceError as exc:
                    if exc.code == "cancelled":
                        return _result(
                            "cancelled",
                            language=norm_lang,
                            engine=engine,
                            model=model,
                            cache_key=ckey,
                            duration_ms=duration_ms or observed_duration,
                        )
                    return _result(
                        "failed",
                        language=norm_lang,
                        engine=engine,
                        model=model,
                        cache_key=ckey,
                        duration_ms=duration_ms or observed_duration,
                        error_code=exc.code or "stt_failed",
                        error_message=said(exc),
                        service=exc.service,
                    )
                except Exception as exc:
                    return _result(
                        "failed",
                        language=norm_lang,
                        engine=engine,
                        model=model,
                        cache_key=ckey,
                        duration_ms=duration_ms or observed_duration,
                        error_code="stt_failed",
                        error_message=str(exc) or type(exc).__name__,
                    )
                if _cancelled(cancel_event):
                    return _result(
                        "cancelled",
                        language=norm_lang,
                        engine=engine,
                        model=model,
                        cache_key=ckey,
                        duration_ms=duration_ms or observed_duration,
                    )
                collected.append((int(start_s * 1000), list(segs or [])))
            if unprobed and chunk_dur_ms < int((length_s - 0.25) * 1000):
                break

        final_dur = duration_ms if (duration_ms is not None and duration_ms > 0) else (observed_duration or None)
        if not any_audible:
            res = _result(
                "silent",
                language=norm_lang,
                engine=engine,
                model=model,
                cache_key=ckey,
                duration_ms=final_dur,
            )
            _write_cache(cache_dir, file_sha, ckey, res, source_path=source)
            return res

        full_text, merged_segments = _merge_segments(collected)
        if not full_text:
            res = _result(
                "silent",
                language=norm_lang,
                engine=engine,
                model=model,
                cache_key=ckey,
                duration_ms=final_dur,
            )
            _write_cache(cache_dir, file_sha, ckey, res, source_path=source)
            return res

        res = _result(
            "completed",
            text=full_text,
            segments=merged_segments,
            language=norm_lang,
            engine=engine,
            model=model,
            cache_key=ckey,
            duration_ms=final_dur,
        )
        _write_cache(cache_dir, file_sha, ckey, res, source_path=source)
        return res
    finally:
        if sem is not None:
            sem.release()


__all__ = [
    "CACHE_FILENAME",
    "CHUNK_SECONDS",
    "DEFAULT_MAX_MINUTES",
    "OVERLAP_SECONDS",
    "transcribe_attachment",
]
