"""The computer's sound, recorded in the worker and cut into chunks.

On macOS it comes from ScreenCaptureKit: a stream with a content filter
for the whole display (``initWithDisplay_excludingWindows_`` with no
windows excluded) and only an audio output attached, so it hears
everything the computer plays and records no picture. macOS asks for
Screen & System Audio Recording the first time; the worker runs inside
the App's runtime bundle, so the request names the App.

On Windows (10 version 2004 and later) it comes from WASAPI process
loopback, which hears every program on every output device
(``process_loopback_audio``) and delivers silence while nothing plays. Windows asks for nothing.
There one program can be recorded alone (``programs``, ``default_source(program)``).

:class:`SystemAudio` is independent of both: a *source*
pushes 16 kHz mono float32 sample buffers into it, and it cuts them into
chunks of ``CHUNK_MS`` (the App's microphone cadence), each a WAV with its
sequence number and its start offset from the recording's start. A thread
of its own hands each chunk to ``deliver`` (an application recording's
chunk intake, ``programs._host.ui.audio``). ``stop`` flushes the last
partial chunk; ``cancel`` drops it.

When the source cannot start, the capture reports ``unavailable`` with a
reason: ``unsupported`` (another system, an older Windows, or PyObjC's
ScreenCaptureKit is missing), ``permission`` (macOS refused the capture),
``program`` (the chosen program has ended), or ``error``. A source that ends
by itself later reports ``unavailable`` with ``error`` too; what it had recorded
is handed over.
"""
from __future__ import annotations

import logging
import queue
import sys
import threading
from typing import Callable, Protocol

from openprogram.host._platform import screen_capture_audio as _sck
from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)

RATE = _sck.SAMPLE_RATE
CHUNK_MS = 30_000
#: Sample bytes: native float32, one channel.
SAMPLE_BYTES = 4

Sink = Callable[[bytes], None]
#: ``deliver(seq, t_ms, wav)``
Deliver = Callable[[int, int, bytes], None]


class Unavailable(RuntimeError):
    """The computer's sound cannot be recorded; ``reason`` says which way."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


class Source(Protocol):
    """Where the samples come from: pushes float32 buffers into ``sink`` until stopped.

    One that can tell that it ended by itself says why through ``on_failure``,
    which :class:`SystemAudio` sets before the start.
    """

    def start(self, sink: Sink) -> None: ...

    def stop(self) -> None: ...


_PERMISSION_MARKS = ("-3801", "declined", "tcc", "not authorized", "not permitted", "permission")


def _screen_capture_allowed() -> bool | None:
    """macOS's own answer, without asking; ``None`` when it cannot be read."""
    try:
        import Quartz
        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        return None


def classify(exc: BaseException, allowed: Callable[[], bool | None] = _screen_capture_allowed) -> str:
    """``permission`` when ScreenCaptureKit refused for lack of the grant, else ``error``."""
    text = str(exc).lower()
    if any(mark in text for mark in _PERMISSION_MARKS):
        return "permission"
    return "permission" if allowed() is False else "error"


_UNSUPPORTED = Both("The computer's sound is recorded on macOS and on Windows 10 version 2004 or later.",
                    "只有 macOS 和 Windows 10 2004 或更高版本可以录制电脑的声音。")
#: The first Windows build with process loopback (version 2004).
WINDOWS_BUILD = 19041


def _windows_build() -> int:
    """The build number of this Windows, 0 elsewhere."""
    version = getattr(sys, "getwindowsversion", None)
    return int(version().build) if version is not None else 0


def _installed(module: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def support(platform: str | None = None) -> dict:
    """Whether the computer's sound can be recorded here, and why not; asks macOS for nothing.

    A recording still takes the microphone where this is unavailable.
    """
    platform = sys.platform if platform is None else platform
    if platform == "win32" and _windows_build() >= WINDOWS_BUILD:
        if not _installed("comtypes"):
            return {"available": False, "reason": Both("The computer's sound needs comtypes, which is not installed.",
                                                       "录制电脑的声音需要 comtypes，但没有安装。")}
        return {"available": True, "reason": ""}
    if platform != "darwin":
        return {"available": False, "reason": _UNSUPPORTED}
    if not _installed("ScreenCaptureKit"):
        return {"available": False, "reason": Both("ScreenCaptureKit for Python (PyObjC) is not installed.",
                                                   "没有安装 Python 的 ScreenCaptureKit（PyObjC）。")}
    return {"available": True, "reason": ""}


ONE_PROGRAM_UNSUPPORTED = Both("The sound of one program alone is recorded on Windows 10 version 2004 or later.",
                               "只有 Windows 10 2004 或更高版本可以单独录制一个程序的声音。")


def programs() -> dict:
    """The programs that can be recorded alone: ``{available, reason, programs: [{id, name, playing}], computer}``.

    ``computer``: the sound of all programs together can be recorded here."""
    supported = support()
    if sys.platform != "win32" or not supported["available"]:
        reason = supported["reason"] if sys.platform == "win32" else ONE_PROGRAM_UNSUPPORTED
        return {"available": False, "reason": reason, "programs": [], "computer": supported["available"]}
    from dataclasses import asdict

    from openprogram.host._platform.playing_programs import list_programs
    try:
        return {"available": True, "reason": "", "programs": [asdict(program) for program in list_programs()], "computer": True}
    except Exception as exc:  # noqa: BLE001 - the whole computer can still be recorded
        _log.warning("the programs that play sound were not listed", exc_info=True)
        return {"available": False, "reason": str(exc) or type(exc).__name__, "programs": [], "computer": True}


class ScreenCaptureSource:
    """Everything the main display plays, through an audio-only ScreenCaptureKit stream."""

    def __init__(self):
        self._stream: _sck.AudioStream | None = None

    def start(self, sink: Sink) -> None:
        if sys.platform != "darwin":
            raise Unavailable("unsupported", _UNSUPPORTED)
        try:
            sc, _cm, _appkit = _sck.frameworks()
        except ImportError as exc:
            raise Unavailable("unsupported", Both(f"ScreenCaptureKit for Python (PyObjC) is not installed: {exc}",
                                                  f"没有安装 Python 的 ScreenCaptureKit（PyObjC）：{exc}")) from exc
        try:
            content = _sck.shareable_content()
            displays = list(content.displays())
            if not displays:
                raise Unavailable("error", Both("There is no display to record the computer's sound from.",
                                                "没有可用于录制电脑声音的显示器。"))
            content_filter = sc.SCContentFilter.alloc().initWithDisplay_excludingWindows_(displays[0], [])
            self._stream = _sck.open_audio(content_filter, sink)
        except Unavailable:
            raise
        except Exception as exc:
            raise Unavailable(classify(exc), str(exc) or type(exc).__name__) from exc

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.stop()


class ProcessLoopbackSource:
    """Everything the computer plays on Windows, or only what ``program`` (an id of :func:`programs`) plays."""

    def __init__(self, program: str = ""):
        self._program = program
        self._stream = None
        self.on_failure: Callable[[str], None] = _log.warning

    def start(self, sink: Sink) -> None:
        if _windows_build() < WINDOWS_BUILD:
            raise Unavailable("unsupported", _UNSUPPORTED)
        from openprogram.host._platform.process_loopback_audio import ProcessLoopback
        pid = None
        if self._program:
            from openprogram.host._platform.playing_programs import running
            pid = running(self._program)
            if pid is None:
                # Never the whole computer instead: the choice was to leave the rest out.
                raise Unavailable("program", Both("The chosen program is no longer running.", "所选的程序已不在运行。"))
        stream = ProcessLoopback(pid, sink, self.on_failure)
        stream.start()
        self._stream = stream

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.stop()


def default_source(program: str = "") -> Source:
    """The source the computer's sound is recorded from, or that of one program."""
    if program and sys.platform != "win32":
        raise Unavailable("unsupported", ONE_PROGRAM_UNSUPPORTED)
    return ProcessLoopbackSource(program) if sys.platform == "win32" else ScreenCaptureSource()


class SystemAudio:
    """One recording's ``system`` track: samples in, 30-second WAV chunks out."""

    def __init__(self, deliver: Deliver, source: Source, clock_ms: Callable[[], int], *,
                 chunk_ms: int = CHUNK_MS, rate: int = RATE, on_change: Callable[[], None] | None = None):
        """``on_change`` is called when :meth:`status` changes during the recording."""
        self._deliver = deliver
        self._source = source
        self._on_change = on_change
        self._clock = clock_ms
        self._rate = rate
        self._chunk_bytes = max(SAMPLE_BYTES, int(rate * chunk_ms / 1000) * SAMPLE_BYTES)
        self._lock = threading.Lock()
        self._parts: list[bytes] = []
        self._size = 0
        self._chunk_start = 0
        self._seq = 0
        self._closed = False
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self.state = ""
        self.reason = ""
        self.message = ""

    # ------------------------------------------------------------------ life cycle
    def start(self) -> None:
        """Start the source; on failure the capture is ``unavailable`` and the recording goes on."""
        self._thread = threading.Thread(target=self._work, name="system-sound", daemon=True)
        self._thread.start()
        try:
            if hasattr(self._source, "on_failure"):
                self._source.on_failure = self._ended
            self._source.start(self._take)
        except Unavailable as exc:
            self._unavailable(exc.reason, exc.message)
        except Exception as exc:  # the recording takes the microphone regardless
            self._unavailable("error", str(exc) or type(exc).__name__)
        else:
            with self._lock:
                if not self._closed:
                    self.state = "recording"

    def _ended(self, why: str) -> None:
        """The source ended by itself: keep what it recorded and say so."""
        with self._lock:
            if self._closed:
                return
            if self._size:
                self._cut()
        self._unavailable("error", f"it ended during the recording: {why}")
        if self._on_change is not None:
            self._on_change()

    def _unavailable(self, reason: str, message: str) -> None:
        _log.info("system sound unavailable (%s): %s", reason, message)
        with self._lock:
            self.state, self.reason, self.message = "unavailable", reason, message
            self._closed = True
        self._queue.put(None)

    def stop(self, timeout: float = 30.0) -> None:
        """Stop the source, hand over the last partial chunk, and wait for delivery."""
        self._halt(flush=True, timeout=timeout)

    def cancel(self) -> None:
        """Stop without handing over anything more."""
        self._halt(flush=False, timeout=5.0)

    def _halt(self, *, flush: bool, timeout: float) -> None:
        if self.state == "recording":
            try:
                self._source.stop()
            except Exception:
                _log.exception("system sound did not stop cleanly")
        with self._lock:
            if not self._closed:
                if flush and self._size:
                    self._cut()
                self._closed = True
                if not flush:
                    self._drain()
                self._queue.put(None)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def status(self) -> dict:
        return {"system_audio": self.state, "system_audio_reason": self.reason,
                "system_audio_message": self.message}

    # ------------------------------------------------------------------ samples
    def _ms(self, size: int) -> int:
        return int(size // SAMPLE_BYTES * 1000 / self._rate)

    def _take(self, data: bytes) -> None:
        """One buffer from the source (any thread); a full chunk is cut and queued."""
        data = data[: len(data) - len(data) % SAMPLE_BYTES]
        if not data:
            return
        with self._lock:
            if self._closed:
                return
            now = self._clock()
            while data:
                if not self._size:
                    # The chunk starts where this buffer's remaining samples began.
                    self._chunk_start = max(0, now - self._ms(len(data)))
                room = self._chunk_bytes - self._size
                piece, data = data[:room], data[room:]
                self._parts.append(piece)
                self._size += len(piece)
                if self._size >= self._chunk_bytes:
                    self._cut()

    def _cut(self) -> None:
        self._queue.put((self._seq, self._chunk_start, b"".join(self._parts)))
        self._seq += 1
        self._parts, self._size = [], 0

    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            seq, t_ms, samples = job
            try:
                data, _peak = _sck.wav(samples, self._rate)
                self._deliver(seq, t_ms, data)
            except Exception:
                _log.exception("system sound chunk %s was not taken", seq)


__all__ = ["CHUNK_MS", "ProcessLoopbackSource", "RATE", "ScreenCaptureSource", "Source", "SystemAudio", "Unavailable", "classify",
           "default_source", "programs"]
