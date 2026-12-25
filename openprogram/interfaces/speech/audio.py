"""Audio for speech to text: ffmpeg conversion and the silence check.

Recordings arrive in whatever form they were made: the App records the
microphone as WebM/Opus (or Ogg/MP4, as the browser can), the worker
records the computer's sound as WAV, a chat channel delivers a voice
message. Speech to text takes 16 kHz mono 16-bit WAV: a file already in
that form is used as it is, anything else goes through ``ffmpeg``, which
reads the format from the data, not the file name. One file is converted
at a time, so memory stays at one recording (30 s is about 1 MB of WAV).
"""
from __future__ import annotations

import array
import io
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path

_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")

#: Peak level (of 32767) below which a chunk counts as silence and is not
#: transcribed: Whisper invents text ("Thank you.") for silent audio.
SILENCE_PEAK = 300

_INSTALL = ("`winget install Gyan.FFmpeg`" if sys.platform == "win32"
            else "`brew install ffmpeg` (macOS) or your package manager")
_INSTALL_ZH = ("`winget install Gyan.FFmpeg`" if sys.platform == "win32"
               else "`brew install ffmpeg`（macOS）或系统的软件包管理器")
MISSING = ("ffmpeg is not installed, so recorded audio cannot be converted for transcription. "
           f"Install it with {_INSTALL}, then restart OpenProgram.")
MISSING_ZH = f"没有安装 ffmpeg，因此无法转换录音以进行识别。请用 {_INSTALL_ZH} 安装，然后重启 OpenProgram。"


class AudioError(RuntimeError):
    """A recording could not be converted; the message says why, and ``zh`` says it in Chinese."""

    def __init__(self, message: str, *, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh


def ffmpeg() -> str | None:
    """Path of ``ffmpeg``, or ``None``."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    if sys.platform == "win32":
        # An installer changes the registry's PATH; this process keeps the one it started with.
        from openprogram.host._platform.tool_folders import registry_path
        folders = registry_path()
        return shutil.which("ffmpeg", path=os.pathsep.join(folders)) if folders else None
    for folder in _DIRS:
        candidate = Path(folder) / "ffmpeg"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _speech_ready(data: bytes) -> bool:
    """Whether ``data`` is already 16 kHz mono 16-bit PCM WAV."""
    try:
        with wave.open(io.BytesIO(data)) as reader:
            return (reader.getframerate(), reader.getnchannels(), reader.getsampwidth(),
                    reader.getcomptype()) == (16000, 1, 2, "NONE")
    except (wave.Error, EOFError):
        return False


def to_wav(source: Path) -> bytes:
    """``source`` (any format ffmpeg reads) as 16 kHz mono 16-bit WAV."""
    if source.suffix.lower() == ".wav":
        data = source.read_bytes()
        if _speech_ready(data):
            return data
    tool = ffmpeg()
    if not tool:
        raise AudioError(MISSING, zh=MISSING_ZH)
    argv = [tool, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-vn", "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", "-f", "wav", "pipe:1"]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise AudioError("ffmpeg took longer than 2 minutes to convert the audio.", zh="ffmpeg 转换音频的时间超过 2 分钟。") from exc
    if done.returncode != 0 or not done.stdout:
        tail = done.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
        raise AudioError(f"ffmpeg could not convert the audio: {tail[0]}", zh=f"ffmpeg 无法转换这段音频：{tail[0]}")
    return done.stdout


def wav_info(data: bytes) -> tuple[int, int]:
    """``(duration_ms, peak)`` of 16-bit WAV data; ``(0, 0)`` when it is not WAV."""
    try:
        with wave.open(io.BytesIO(data)) as reader:
            frames = reader.readframes(reader.getnframes())
            rate = reader.getframerate() or 16000
            width = reader.getsampwidth()
            channels = reader.getnchannels() or 1
    except (wave.Error, EOFError):
        return 0, 0
    duration = int(len(frames) / max(1, width * channels) * 1000 / rate)
    if width != 2 or not frames:
        return duration, 32767 if frames else 0
    samples = array.array("h")
    samples.frombytes(frames[: len(frames) // 2 * 2])
    peak = max((abs(v) for v in samples), default=0)
    return duration, peak


__all__ = ["AudioError", "MISSING", "SILENCE_PEAK", "ffmpeg", "to_wav", "wav_info"]
