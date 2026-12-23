"""Transcribe one WAV file with whisper.cpp through pywhispercpp, in a process of its own.

    python -I -m openprogram.interfaces.speech.whisper_runner PACKAGES MODEL WAV LANGUAGE TIMED [PROMPT]

``PACKAGES`` is the folders pywhispercpp and the numpy it imports are in,
joined with ``os.pathsep``.

When no ``whisper-cli`` is on the computer, :mod:`speech_to_text` installs
pywhispercpp (whisper.cpp built as a Python extension) into ``PACKAGES`` on
first use and runs this module, so a crash or a stuck model takes this process
down, not the Worker, and a timeout can stop it. The output is what
``whisper-cli`` prints: the text, or with ``TIMED`` = ``1`` one
``[hh:mm:ss.mmm --> hh:mm:ss.mmm]  text`` line per segment.
"""
from __future__ import annotations

import os
import sys
import wave

SAMPLE_RATE = 16_000


def _stamp(centiseconds: int) -> str:
    """whisper.cpp's segment time (hundredths of a second) as ``hh:mm:ss.mmm``."""
    milliseconds = max(0, int(centiseconds)) * 10
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"


def read_wav(path: str):
    """The recording as 16 kHz mono float32 samples, whatever WAV it was."""
    import numpy as np

    with wave.open(path, "rb") as reader:
        channels, width, rate = reader.getnchannels(), reader.getsampwidth(), reader.getframerate()
        frames = reader.readframes(reader.getnframes())
    if width == 1:
        samples = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128) / 128
    elif width == 2:
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768
    elif width == 4:
        samples = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648
    else:
        raise ValueError(f"unsupported WAV sample width: {width} bytes")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE and len(samples):
        length = max(1, round(len(samples) * SAMPLE_RATE / rate))
        samples = np.interp(np.linspace(0, len(samples) - 1, length), np.arange(len(samples)), samples)
    return np.ascontiguousarray(samples, dtype=np.float32)


def _write_utf8() -> None:
    """Output is UTF-8, which :mod:`speech_to_text` reads: ``-I`` leaves out the UTF-8 mode
    of the process that started this one, and Windows writes the system code page then."""
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")


def main(arguments: list[str]) -> int:
    if len(arguments) not in (5, 6):
        sys.stderr.write(__doc__.split("\n\n")[1].strip() + "\n")
        return 2
    packages, model_path, wav_path, language, timed = arguments[:5]
    prompt = arguments[5] if len(arguments) == 6 else ""
    sys.path.extend(path for path in packages.split(os.pathsep) if path)
    from pywhispercpp.model import Model

    model = Model(model_path, redirect_whispercpp_logs_to=None, print_progress=False,
                  print_realtime=False, print_timestamps=False)
    params = {"language": language}
    if prompt:
        params["initial_prompt"] = prompt
    segments = model.transcribe(read_wav(wav_path), **params)
    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        sys.stdout.write((f"[{_stamp(segment.t0)} --> {_stamp(segment.t1)}]  {text}" if timed == "1" else text) + "\n")
    return 0


if __name__ == "__main__":
    _write_utf8()
    raise SystemExit(main(sys.argv[1:]))
