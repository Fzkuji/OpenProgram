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
import struct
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


def ffprobe() -> str | None:
    """Path of ``ffprobe``, or ``None``."""
    found = shutil.which("ffprobe")
    if found:
        return found
    if sys.platform == "win32":
        from openprogram.host._platform.tool_folders import registry_path
        folders = registry_path()
        return shutil.which("ffprobe", path=os.pathsep.join(folders)) if folders else None
    for folder in _DIRS:
        candidate = Path(folder) / "ffprobe"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _probe_wav_duration_ms(source: Path) -> int | None:
    try:
        file_size = source.stat().st_size
        with wave.open(str(source), "rb") as reader:
            rate = reader.getframerate()
            frames = reader.getnframes()
            width = reader.getsampwidth()
            channels = reader.getnchannels()
            # Reject streaming/pipe WAV placeholders (0xFFFFFFFF -> 2^31-1 frames)
            # and empty/corrupt headers so ffprobe or bounded streaming handles them.
            if rate > 0 and frames > 0 and width > 0 and channels > 0 and frames * width * channels <= file_size:
                return int(frames * 1000 / rate)
    except (wave.Error, EOFError, OSError):
        return None
    return None


def _probe_ogg_opus_duration_ms(source: Path) -> int | None:
    """Read the last OggS granule position (48 kHz Opus) from the tail of an Ogg Opus file."""
    try:
        size = source.stat().st_size
        if size < 28:
            return None
        tail_size = min(size, 65536)
        with open(source, "rb") as fh:
            head = fh.read(min(size, 1024))
            if not head.startswith(b"OggS") or b"OpusHead" not in head:
                return None
            fh.seek(size - tail_size)
            tail = fh.read(tail_size)
    except OSError:
        return None
    pos = tail.rfind(b"OggS")
    while pos >= 0:
        if pos + 14 <= len(tail) and tail[pos + 4] == 0:
            granule = struct.unpack_from("<Q", tail, pos + 6)[0]
            if 0 < granule != 0xFFFFFFFFFFFFFFFF:
                return int(granule * 1000 / 48_000)
        pos = tail.rfind(b"OggS", 0, pos)
    return None


def _probe_mp4_duration_ms(source: Path) -> int | None:
    """Read duration from an ISO BMFF (M4A/MP4) ``mvhd`` atom in header or tail."""
    try:
        size = source.stat().st_size
        if size < 32:
            return None
        with open(source, "rb") as fh:
            head = fh.read(min(size, 131072))
            if len(head) < 8 or head[4:8] != b"ftyp":
                return None
            chunks = [head]
            if size > len(head):
                tail_len = min(size - len(head), 262144)
                fh.seek(size - tail_len)
                chunks.append(fh.read(tail_len))
    except OSError:
        return None
    for data in chunks:
        search_from = 0
        while True:
            idx = data.find(b"mvhd", search_from)
            if idx < 0:
                break
            search_from = idx + 4
            if idx < 4:
                continue
            box = idx - 4
            if box + 12 > len(data):
                continue
            box_size = struct.unpack_from(">I", data, box)[0]
            version = data[box + 8]
            # ISO/IEC 14496-12: FullBox flags are 3 zero bytes for mvhd.
            if data[box + 9 : box + 12] != b"\x00\x00\x00":
                continue
            if version == 0 and box_size >= 108 and box + 28 <= len(data):
                timescale, duration = struct.unpack_from(">II", data, box + 20)
                if timescale > 0 and 0 < duration < 0xFFFFFFFF:
                    return int(duration * 1000 / timescale)
            elif version == 1 and box_size >= 120 and box + 40 <= len(data):
                timescale = struct.unpack_from(">I", data, box + 28)[0]
                duration = struct.unpack_from(">Q", data, box + 32)[0]
                if timescale > 0 and 0 < duration < 0xFFFFFFFFFFFFFFFF:
                    return int(duration * 1000 / timescale)
    return None


def probe_duration_ms(source: Path) -> int | None:
    """Fast duration probe in milliseconds without decoding the entire file."""
    for probe in (_probe_wav_duration_ms, _probe_ogg_opus_duration_ms, _probe_mp4_duration_ms):
        found = probe(source)
        if found is not None:
            return found
    tool = ffprobe()
    if not tool:
        return None
    argv = [
        tool, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(source),
    ]
    try:
        done = subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        seconds = float((done.stdout or "").strip())
    except ValueError:
        return None
    return int(seconds * 1000) if seconds >= 0 else None


def _slice_speech_wav(source: Path, *, start_s: float, duration_s: float) -> bytes | None:
    """Slice an already 16 kHz mono 16-bit PCM WAV directly without ffmpeg."""
    try:
        file_size = source.stat().st_size
        with wave.open(str(source), "rb") as reader:
            if (reader.getframerate(), reader.getnchannels(), reader.getsampwidth(),
                    reader.getcomptype()) != (16000, 1, 2, "NONE"):
                return None
            rate = reader.getframerate()
            total = reader.getnframes()
            if total <= 0 or total * 2 > file_size:
                return None
            start_frame = max(0, min(total, int(round(start_s * rate))))
            want_frames = max(0, int(round(duration_s * rate)))
            end_frame = min(total, start_frame + want_frames)
            reader.setpos(start_frame)
            frames = reader.readframes(max(0, end_frame - start_frame))
    except (wave.Error, EOFError, OSError):
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(frames)
    return buf.getvalue()


def slice_to_wav(source: Path, *, start_s: float, duration_s: float, timeout: float = 120.0) -> bytes:
    """Convert only ``[start_s, start_s + duration_s]`` of ``source`` into 16 kHz mono 16-bit WAV."""
    if source.suffix.lower() == ".wav":
        direct = _slice_speech_wav(source, start_s=start_s, duration_s=duration_s)
        if direct is not None:
            return direct
    tool = ffmpeg()
    if not tool:
        raise AudioError(MISSING, zh=MISSING_ZH)
    argv = [
        tool, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(start_s)):.3f}",
        "-t", f"{max(0.1, float(duration_s)):.3f}",
        "-i", str(source),
        "-vn", "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", "-f", "wav", "pipe:1",
    ]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AudioError("ffmpeg took longer than 2 minutes to convert the audio slice.",
                         zh="ffmpeg 转换音频分片的时间超过 2 分钟。") from exc
    if done.returncode != 0:
        tail = done.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
        raise AudioError(f"ffmpeg could not convert the audio slice: {tail[0]}",
                         zh=f"ffmpeg 无法转换这段音频分片：{tail[0]}")
    if not done.stdout:
        return b""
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


__all__ = ["AudioError", "MISSING", "MISSING_ZH", "SILENCE_PEAK", "ffmpeg", "ffprobe",
           "probe_duration_ms", "slice_to_wav", "to_wav", "wav_info"]
