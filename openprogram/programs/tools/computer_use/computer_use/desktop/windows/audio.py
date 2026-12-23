"""Record one app's own sound on Windows.

The capture is WASAPI process loopback of the app's process tree
(``openprogram.host._platform.process_loopback_audio``): the user keeps
hearing it and nothing else is recorded. Its samples, 16 kHz mono float32,
become the WAV the tool returns through ``audio.wav``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from openprogram.host._platform.process_loopback_audio import ProcessLoopback, recorder_format

from ..cross_platform import audio


@dataclass
class Recording:
    app: str
    pid: int
    limit: float
    chunks: list[bytes] = field(default_factory=list)
    frames: int = 0
    stream: ProcessLoopback | None = None
    full: bool = False

    def take(self, data: bytes) -> None:
        room = int(self.limit * audio.SAMPLE_RATE) - self.frames
        if room <= 0:
            self.full = True
            if self.stream is not None:
                self.stream.stop()
            return
        data = data[: room * 4]
        self.chunks.append(data)
        self.frames += len(data) // 4

    @property
    def stopped(self) -> bool:
        """Nothing more is recorded: the limit was reached or the stream ended."""
        return self.full or (self.stream is not None and self.stream.ended)

    @property
    def seconds(self) -> float:
        return self.frames / audio.SAMPLE_RATE


def start(pid: int, app: str, limit: float) -> Recording:
    recording = Recording(app=app, pid=pid, limit=limit)
    recording.stream = ProcessLoopback(pid, recording.take)
    recording.stream.start()
    return recording


def finish(recording: Recording) -> tuple[bytes, float]:
    if recording.stream is not None:
        recording.stream.stop()
    return audio.wav(b"".join(recording.chunks))


__all__ = ["Recording", "finish", "recorder_format", "start"]
