"""What programs on Windows play, captured through WASAPI process loopback.

``ActivateAudioInterfaceAsync`` on the ``VAD\\Process_Loopback`` device with a
process id gives an audio client (Windows 10 2004 and later) that captures
either what that process tree plays or everything the computer plays except
that tree, on every output device; the user keeps hearing it. Excluding an id
no process has captures everything. The client
converts to 16 kHz mono float32, the format of ``screen_capture_audio``. Computer
use records one application, ``system_sound`` the whole computer. comtypes is
imported only when a capture opens.
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_uint32, c_uint64, c_void_p, wintypes
import sys
import threading
from typing import Callable

from .screen_capture_audio import SAMPLE_RATE

LOOPBACK_DEVICE = "VAD\\Process_Loopback"
ACTIVATION_PROCESS_LOOPBACK = 1
INCLUDE_TARGET_PROCESS_TREE = 0
EXCLUDE_TARGET_PROCESS_TREE = 1
VT_BLOB = 65
STREAMFLAGS = 0x00020000 | 0x00040000 | 0x80000000 | 0x08000000  # loopback, event, autoconvert, SRC quality
BUFFER_100NS = 2_000_000  # 200 ms
FLAG_SILENT = 0x2
START_SECONDS = 8.0
# Process ids are small multiples of 4; no process gets this one.
NO_PROCESS = 0x7FFFFFFC


def _interfaces():
    """comtypes declarations of the WASAPI interfaces process loopback needs."""
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(POINTER(ctypes.c_byte)), "data"),
                      (["out"], POINTER(c_uint32), "frames"), (["out"], POINTER(wintypes.DWORD), "flags"),
                      (["out"], POINTER(c_uint64), "position"), (["out"], POINTER(c_uint64), "qpc")),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "frames")),
            COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "frames")),
        ]

    class IAudioClient(IUnknown):
        _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Initialize", (["in"], ctypes.c_int, "mode"), (["in"], wintypes.DWORD, "flags"),
                      (["in"], ctypes.c_longlong, "buffer"), (["in"], ctypes.c_longlong, "period"),
                      (["in"], c_void_p, "format"), (["in"], c_void_p, "session")),
            COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "frames")),
            COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_longlong), "latency")),
            COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "frames")),
            COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], ctypes.c_int, "mode"), (["in"], c_void_p, "format"),
                      (["out"], POINTER(c_void_p), "closest")),
            COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(c_void_p), "format")),
            COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], POINTER(ctypes.c_longlong), "default"),
                      (["out"], POINTER(ctypes.c_longlong), "minimum")),
            COMMETHOD([], HRESULT, "Start"),
            COMMETHOD([], HRESULT, "Stop"),
            COMMETHOD([], HRESULT, "Reset"),
            COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE, "event")),
            COMMETHOD([], HRESULT, "GetService", (["in"], POINTER(GUID), "iid"),
                      (["out"], POINTER(POINTER(IUnknown)), "service")),
        ]

    class IActivateAudioInterfaceAsyncOperation(IUnknown):
        _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetActivateResult", (["out"], POINTER(HRESULT), "result"),
                      (["out"], POINTER(POINTER(IUnknown)), "interface")),
        ]

    class IActivateAudioInterfaceCompletionHandler(IUnknown):
        _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
        _methods_ = [
            COMMETHOD([], HRESULT, "ActivateCompleted",
                      (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "operation")),
        ]

    class IAgileObject(IUnknown):
        # The handler is called on a worker thread; agile objects need no marshalling.
        _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
        _methods_ = []

    class Handler(comtypes.COMObject):
        _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

        def __init__(self) -> None:
            super().__init__()
            self.done = threading.Event()

        def ActivateCompleted(self, operation):  # noqa: N802 - COM method name
            self.done.set()
            return 0

    return IAudioClient, IAudioCaptureClient, IActivateAudioInterfaceAsyncOperation, \
        IActivateAudioInterfaceCompletionHandler, Handler


class _ProcessLoopbackParams(ctypes.Structure):
    _fields_ = [("TargetProcessId", wintypes.DWORD), ("ProcessLoopbackMode", ctypes.c_int)]


class _ActivationParams(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int), ("ProcessLoopbackParams", _ProcessLoopbackParams)]


class _Blob(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", c_void_p)]


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("blob", _Blob), ("pad", c_void_p)]


class _WaveFormatEx(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort), ("nSamplesPerSec", ctypes.c_uint32),
                ("nAvgBytesPerSec", ctypes.c_uint32), ("nBlockAlign", ctypes.c_ushort),
                ("wBitsPerSample", ctypes.c_ushort), ("cbSize", ctypes.c_ushort)]


def recorder_format() -> _WaveFormatEx:
    """16 kHz mono IEEE float, the format every recorder takes."""
    return _WaveFormatEx(3, 1, SAMPLE_RATE, SAMPLE_RATE * 4, 4, 32, 0)


def _activate(pid: int, mode: int):
    import comtypes
    IAudioClient, _, Operation, CompletionHandler, Handler = _interfaces()
    params = _ActivationParams(ACTIVATION_PROCESS_LOOPBACK, _ProcessLoopbackParams(pid, mode))
    variant = _PropVariant(vt=VT_BLOB, blob=_Blob(ctypes.sizeof(params), ctypes.cast(byref(params), c_void_p)))
    mmdevapi = ctypes.WinDLL("Mmdevapi")
    activate = mmdevapi.ActivateAudioInterfaceAsync
    activate.argtypes = [wintypes.LPCWSTR, POINTER(comtypes.GUID), POINTER(_PropVariant),
                         POINTER(CompletionHandler), POINTER(POINTER(Operation))]
    activate.restype = ctypes.HRESULT
    handler = Handler()
    operation = POINTER(Operation)()
    activate(LOOPBACK_DEVICE, byref(IAudioClient._iid_), byref(variant),
             handler.QueryInterface(CompletionHandler), byref(operation))
    if not handler.done.wait(5):
        raise RuntimeError("Windows did not open the audio stream")
    result, client = operation.GetActivateResult()
    if result < 0:
        raise OSError(f"process loopback is unavailable (HRESULT {result & 0xFFFFFFFF:#010x}); it needs Windows 10 "
                      "version 2004 or later")
    return client.QueryInterface(IAudioClient)


class ProcessLoopback:
    """One running capture: what the process tree of ``pid`` plays, or with ``None`` everything.

    Each buffer's float32 bytes go to ``sink``, on the capture's own thread. There
    ``on_failure`` is told, once, why a capture that had started ended by itself.
    """

    def __init__(self, pid: int | None, sink: Callable[[bytes], None],
                 on_failure: Callable[[str], None] | None = None):
        self._pid = NO_PROCESS if pid is None else pid
        self._mode = EXCLUDE_TARGET_PROCESS_TREE if pid is None else INCLUDE_TARGET_PROCESS_TREE
        self._sink = sink
        self._on_failure = on_failure
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="process-loopback", daemon=True)
        self.error = ""

    def start(self) -> None:
        """Open the stream; RuntimeError says why it could not."""
        self._thread.start()
        self._ready.wait(START_SECONDS)
        if self.error:
            raise RuntimeError(self.error)
        if not self._ready.is_set():
            self._stop.set()
            raise RuntimeError("the audio stream did not start")

    @property
    def ended(self) -> bool:
        return self._ready.is_set() and not self._thread.is_alive()

    def stop(self) -> None:
        """End the capture; called from ``sink`` too, where it does not wait."""
        self._stop.set()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=3)

    def _run(self) -> None:
        try:
            if "comtypes" not in sys.modules:
                sys.coinit_flags = 0  # COINIT_MULTITHREADED, which the import below reads
            import comtypes
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except Exception as exc:  # noqa: BLE001 - reported by start()
            self.error = str(exc) or type(exc).__name__
            self._ready.set()
            return
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        event = kernel32.CreateEventW(None, False, False, None)
        failed_later = False
        try:
            self._capture(kernel32, event)
        except Exception as exc:  # noqa: BLE001 - reported by start(), or kept in ``error``
            self.error = str(exc) or type(exc).__name__
            failed_later = self._ready.is_set() and not self._stop.is_set()
        finally:
            self._ready.set()
            kernel32.CloseHandle(event)
            comtypes.CoUninitialize()
        if failed_later and self._on_failure is not None:
            self._on_failure(self.error)

    def _capture(self, kernel32, event) -> None:
        _, CaptureClient, *_ = _interfaces()
        client = _activate(self._pid, self._mode)
        fmt = recorder_format()
        client.Initialize(0, STREAMFLAGS, BUFFER_100NS, 0, ctypes.cast(byref(fmt), c_void_p), None)
        client.SetEventHandle(event)
        capture = client.GetService(byref(CaptureClient._iid_)).QueryInterface(CaptureClient)
        client.Start()
        self._ready.set()
        try:
            while not self._stop.is_set():
                kernel32.WaitForSingleObject(event, 100)
                while capture.GetNextPacketSize():
                    data, frames, flags, _, _ = capture.GetBuffer()
                    if flags & FLAG_SILENT or not data:
                        samples = bytes(frames * 4)
                    else:
                        samples = ctypes.string_at(data, frames * 4)
                    capture.ReleaseBuffer(frames)
                    self._sink(samples)
        finally:
            client.Stop()


__all__ = ["ProcessLoopback", "recorder_format"]
