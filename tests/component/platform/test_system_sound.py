"""The computer's sound, recorded on the server: chunking, status and the speech form of its chunks.

ScreenCaptureKit cannot run in tests; a fake source pushes float32 sample
buffers the way the stream's output does, and a fake clock says when.
"""
from __future__ import annotations

import io
import sys
import threading
import wave
from array import array

import pytest

from openprogram.host._platform import screen_capture_audio as sck
from openprogram.host._platform import system_sound as system_audio
from openprogram.interfaces.speech import audio

RATE = system_audio.RATE


def samples(seconds: float, level: float = 0.5) -> bytes:
    return array("f", [level] * int(seconds * RATE)).tobytes()


class Clock:
    def __init__(self):
        self.ms = 0

    def __call__(self) -> int:
        return self.ms


class FakeSource:
    """Pushes nothing on its own; the test feeds ``sink``."""

    def __init__(self, fail: Exception | None = None):
        self.fail = fail
        self.sink = None
        self.stopped = False

    def start(self, sink):
        if self.fail is not None:
            raise self.fail
        self.sink = sink

    def stop(self):
        self.stopped = True


def feed(source: FakeSource, clock: Clock, seconds: float, step: float) -> None:
    """``seconds`` of sound in buffers of ``step`` seconds; each arrives as it ends."""
    sent = 0.0
    while sent < seconds - 1e-9:
        size = min(step, seconds - sent)
        sent += size
        clock.ms = round(sent * 1000)
        source.sink(samples(size))


def durations(chunks):
    out = []
    for seq, t_ms, data in chunks:
        with wave.open(io.BytesIO(data)) as reader:
            assert (reader.getframerate(), reader.getnchannels(), reader.getsampwidth()) == (RATE, 1, 2)
            out.append((seq, t_ms, round(reader.getnframes() * 1000 / RATE)))
    return out


def capture(source, clock):
    chunks = []
    recorder = system_audio.SystemAudio(lambda seq, t_ms, data: chunks.append((seq, t_ms, data)), source, clock)
    return recorder, chunks


def test_seventy_five_seconds_become_two_full_chunks_and_a_flushed_partial():
    source, clock = FakeSource(), Clock()
    recorder, chunks = capture(source, clock)
    recorder.start()
    assert recorder.status() == {"system_audio": "recording", "system_audio_reason": "", "system_audio_message": ""}
    feed(source, clock, 75, 0.5)
    recorder.stop()
    assert source.stopped
    assert durations(chunks) == [(0, 0, 30_000), (1, 30_000, 30_000), (2, 60_000, 15_000)]


def test_a_buffer_across_a_chunk_boundary_starts_the_next_chunk_at_its_remainder():
    source, clock = FakeSource(), Clock()
    recorder, chunks = capture(source, clock)
    recorder.start()
    clock.ms = 1_000                       # the stream began a second into the meeting
    source.sink(samples(0.0))
    for _ in range(45):                    # 0.7 s buffers: 31.5 s of sound
        clock.ms += 700
        source.sink(samples(0.7))
    recorder.stop()
    assert durations(chunks) == [(0, 1_000, 30_000), (1, 31_000, 1_500)]


def test_samples_pushed_from_the_stream_thread_arrive_in_order():
    source, clock = FakeSource(), Clock()
    recorder, chunks = capture(source, clock)
    recorder.start()
    pusher = threading.Thread(target=feed, args=(source, clock, 61, 0.25))
    pusher.start()
    pusher.join()
    recorder.stop()
    assert [(seq, t_ms) for seq, t_ms, _ in durations(chunks)] == [(0, 0), (1, 30_000), (2, 60_000)]


def test_cancel_drops_the_partial_chunk_and_late_samples():
    source, clock = FakeSource(), Clock()
    recorder, chunks = capture(source, clock)
    recorder.start()
    feed(source, clock, 10, 1)
    recorder.cancel()
    source.sink(samples(40))
    assert chunks == []


@pytest.mark.parametrize(("fail", "reason", "message"), [
    (system_audio.Unavailable("permission", "The user declined TCCs"), "permission", "The user declined TCCs"),
    (system_audio.Unavailable("unsupported", "macOS only"), "unsupported", "macOS only"),
    (RuntimeError("stream broke"), "error", "stream broke"),
])
def test_a_source_that_cannot_start_reports_unavailable_with_its_reason(fail, reason, message):
    source = FakeSource(fail)
    recorder, chunks = capture(source, Clock())
    recorder.start()
    assert recorder.status() == {"system_audio": "unavailable", "system_audio_reason": reason,
                                 "system_audio_message": message}
    recorder.stop()
    assert chunks == [] and not source.stopped


def test_screen_capture_source_is_unsupported_off_macos_and_without_pyobjc(monkeypatch):
    monkeypatch.setattr(system_audio.sys, "platform", "linux")
    with pytest.raises(system_audio.Unavailable) as off_mac:
        system_audio.ScreenCaptureSource().start(lambda data: None)
    assert off_mac.value.reason == "unsupported"

    def no_pyobjc():
        raise ImportError("No module named 'ScreenCaptureKit'")
    monkeypatch.setattr(system_audio.sys, "platform", "darwin")
    monkeypatch.setattr(sck, "frameworks", no_pyobjc)
    with pytest.raises(system_audio.Unavailable) as missing:
        system_audio.ScreenCaptureSource().start(lambda data: None)
    assert missing.value.reason == "unsupported" and "ScreenCaptureKit" in missing.value.message


def test_windows_records_everything_through_process_loopback(monkeypatch):
    from openprogram.host._platform import process_loopback_audio

    opened = []

    class Loopback:
        def __init__(self, pid, sink, on_failure):
            opened.append((pid, sink))

        def start(self):
            opened.append("started")

        def stop(self):
            opened.append("stopped")

    monkeypatch.setattr(system_audio.sys, "platform", "win32")
    monkeypatch.setattr(system_audio, "_windows_build", lambda: system_audio.WINDOWS_BUILD)
    monkeypatch.setattr(system_audio, "_installed", lambda module: module == "comtypes")
    monkeypatch.setattr(process_loopback_audio, "ProcessLoopback", Loopback)
    assert system_audio.support() == {"available": True, "reason": ""}
    source = system_audio.default_source()
    source.start(print)
    source.stop()
    assert opened == [(None, print), "started", "stopped"]

    monkeypatch.setattr(system_audio, "_windows_build", lambda: 18363)
    assert not system_audio.support()["available"]
    with pytest.raises(system_audio.Unavailable) as old:
        system_audio.default_source().start(print)
    assert old.value.reason == "unsupported" and "version 2004" in old.value.message


def test_one_program_is_recorded_alone_on_windows(monkeypatch):
    from openprogram.host._platform import playing_programs, process_loopback_audio

    opened = []
    monkeypatch.setattr(process_loopback_audio, "ProcessLoopback", lambda pid, sink, on_failure: type(
        "Loopback", (), {"start": lambda self: opened.append(pid), "stop": lambda self: None})())
    monkeypatch.setattr(system_audio.sys, "platform", "win32")
    monkeypatch.setattr(system_audio, "_windows_build", lambda: system_audio.WINDOWS_BUILD)
    monkeypatch.setattr(system_audio, "_installed", lambda module: module == "comtypes")
    monkeypatch.setattr(playing_programs, "running", lambda program: 42 if program == "42:7" else None)
    system_audio.default_source("42:7").start(print)
    assert opened == [42]
    with pytest.raises(system_audio.Unavailable) as gone:
        system_audio.default_source("43:7").start(print)
    assert gone.value.reason == "program" and opened == [42], "never the whole computer instead"

    monkeypatch.setattr(playing_programs, "list_programs", lambda: [playing_programs.Program("42:7", "Zoom", True)])
    assert system_audio.programs() == {"available": True, "reason": "", "programs": [
        {"id": "42:7", "name": "Zoom", "playing": True}], "computer": True}
    monkeypatch.setattr(system_audio.sys, "platform", "darwin")
    assert system_audio.programs()["reason"] == system_audio.ONE_PROGRAM_UNSUPPORTED
    assert system_audio.programs()["computer"] is False, "without ScreenCaptureKit only the microphone"
    with pytest.raises(system_audio.Unavailable):
        system_audio.default_source("42:7")


def test_sound_is_traced_to_the_program_the_user_knows():
    from openprogram.host._platform import playing_programs

    processes = {4: (0, "explorer.exe"), 10: (4, "chrome.exe"), 11: (10, "chrome.exe"), 20: (4, "ms-teams.exe"),
                 21: (20, "msedgewebview2.exe"), 22: (21, "msedgewebview2.exe"), 30: (4, "gone.exe"), 40: (999, "zoom.exe")}
    images = {10: ("C:\\Chrome\\chrome.exe", 1), 20: ("C:\\Teams\\ms-teams.exe", 2), 40: ("", 4)}
    found = playing_programs._named([(11, False), (22, True), (30, True), (40, False), (11, False)], processes,
                                    lambda pid: images.get(pid, ("", 0)), lambda path: "Google Chrome" if "Chrome" in path else "")
    assert [(item.id, item.name, item.playing) for item in found] == [
        ("20:2", "ms-teams", True), ("10:1", "Google Chrome", False), ("40:4", "zoom", False)]
    assert playing_programs.running("no id") is None


def test_a_recording_names_its_program_and_says_when_it_ended(tmp_path, monkeypatch):
    from openprogram.host._platform import playing_programs
    from openprogram.programs._host.ui import audio as recordings

    alive = {"42:7"}
    monkeypatch.setattr(recordings, "_program_name", lambda program: "Zoom" if program else "")
    monkeypatch.setattr(playing_programs, "running", lambda program: 42 if program in alive else None)
    asked = []
    recording = recordings.Recording({"id": "i"}, {"id": "a", "recording": {"ingest": "x"}}, "k", "f", ("system",), 60,
                                     system_source=lambda program: asked.append(program) or FakeSource(), program="42:7")
    recording._start_system()
    try:
        status = recording.status()
        assert asked == ["42:7"]
        assert (status["system_audio"], status["system_audio_program"], status["system_audio_program_ended"]) == ("recording", "Zoom", False)
        alive.clear()
        assert recording.status()["system_audio_program_ended"] is True
    finally:
        recording._system.cancel()

    def refused(program):
        raise system_audio.Unavailable("unsupported", "older Windows")
    other = recordings.Recording({"id": "i"}, {"id": "a", "recording": {"ingest": "x"}}, "k", "f", ("system",), 60,
                                 system_source=refused, program="42:7")
    other._start_system()
    assert (other.status()["system_audio"], other.status()["system_audio_reason"]) == ("unavailable", "unsupported")


@pytest.mark.skipif(sys.platform != "win32", reason="process loopback is a part of Windows")
def test_sound_that_ends_during_the_recording_is_told_and_what_it_had_is_kept(monkeypatch):
    """The Windows Audio service restarts: the capture fails after it had started."""
    from openprogram.host._platform import process_loopback_audio
    from openprogram.programs._host.ui import audio as recordings

    fail = threading.Event()

    def capture(loopback, _kernel32, _event):
        loopback._sink(samples(1.5))
        loopback._ready.set()
        assert fail.wait(10)
        raise OSError("the device is gone")

    monkeypatch.setattr(process_loopback_audio.ProcessLoopback, "_capture", capture)
    monkeypatch.setattr(system_audio, "_windows_build", lambda: system_audio.WINDOWS_BUILD)
    recording = recordings.Recording({"id": "i"}, {"id": "a", "recording": {"ingest": "x"}}, "k", "f", ("system",), 60,
                                     system_source=system_audio.ProcessLoopbackSource)
    chunks, changed = [], threading.Event()
    monkeypatch.setattr(recording, "take", lambda track, seq, t_ms, data, suffix: chunks.append((seq, 0, data)))
    recording._start_system()
    assert recording.status()["system_audio"] == "recording"
    monkeypatch.setattr(recording, "_changed", changed.set)
    fail.set()
    assert changed.wait(10)
    status = recording.status()
    assert (status["system_audio"], status["system_audio_reason"]) == ("unavailable", "error")
    assert status["system_audio_message"] == "it ended during the recording: the device is gone"
    recording._system.stop()
    assert durations(chunks) == [(0, 0, 1500)]


def test_screen_capture_errors_are_told_apart(monkeypatch):
    declined = RuntimeError("Error Domain=com.apple.ScreenCaptureKit.SCStreamErrorDomain Code=-3801 "
                            "\"The user declined TCCs for application, window, display capture\"")
    assert system_audio.classify(declined, allowed=lambda: None) == "permission"
    assert system_audio.classify(RuntimeError("no answer in time"), allowed=lambda: False) == "permission"
    assert system_audio.classify(RuntimeError("no answer in time"), allowed=lambda: True) == "error"

    monkeypatch.setattr(system_audio.sys, "platform", "darwin")
    monkeypatch.setattr(sck, "frameworks", lambda: (object(), object(), object()))

    def refused():
        raise declined
    monkeypatch.setattr(sck, "shareable_content", refused)
    with pytest.raises(system_audio.Unavailable) as caught:
        system_audio.ScreenCaptureSource().start(lambda data: None)
    assert caught.value.reason == "permission"


def test_wav_chunks_in_speech_form_skip_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ffmpeg", lambda: None)
    data, _ = sck.wav(samples(0.5))
    path = tmp_path / "00000.wav"
    path.write_bytes(data)
    assert audio.to_wav(path) == data
    stereo = tmp_path / "00001.wav"
    with wave.open(str(stereo), "wb") as writer:
        writer.setnchannels(2)
        writer.setsampwidth(2)
        writer.setframerate(44100)
        writer.writeframes(b"\0" * 400)
    with pytest.raises(audio.AudioError):                   # anything else still goes through ffmpeg
        audio.to_wav(stereo)
