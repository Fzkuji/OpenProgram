"""Persistent isolated Python transport, without host or GUI capabilities."""
from __future__ import annotations

from dataclasses import dataclass
import codecs
import json
import math
import os
from pathlib import Path
import selectors
import signal
import struct
import threading
import time

from openprogram.runtime.permissions.refusal import Refused
from .isolation import spawn_gui_python

_MAX_TEXT = 256 * 1024
_MAX_FRAME = 2 * 1024 * 1024
_MAX_WIRE = 4 * 1024 * 1024
MAX_TIMEOUT = 120
_RPC_DRAIN_SECONDS = 5.0
_INTERRUPT_SECONDS = 2.0
_INTERRUPT_INTERVAL = 0.05


def _rpc_error_text(exc: Exception, method: str | None) -> str:
    """Format a broker error for the child without duplicating RuntimeError prefixes."""
    if isinstance(exc, RuntimeError):
        text = str(exc).strip()
        if text and text != "GUI adapter failed":
            return text
        return f"{method} failed" if method else "GUI action failed"
    return f"{type(exc).__name__}: {exc}"


class GuiRunnerError(RuntimeError):
    """The runner cannot safely continue; no implicit restart or replay."""

    def __init__(self, message: str, *, stdout: str = ""):
        super().__init__(message)
        self.stdout = stdout


@dataclass(frozen=True)
class GuiPythonResult:
    stdout: str
    stderr: str
    error: str | None
    images: tuple[bytes, ...] = ()
    # Printed text past the limit was dropped; the code itself ran on.
    truncated: bool = False
    # Set when a soft limit (deadline or operation limit) interrupted the script
    # cleanly via SIGINT, keeping the interpreter and its variables alive.
    stopped_reason: str | None = None


class GuiPythonRunner:
    """Own one interpreter for sequential, bounded calls inside a context.

    Results are untrusted script output, never evidence of a GUI side effect.
    All protocol faults, deadlines and cancellation destroy this interpreter.
    Printing more than the output limit does not: the rest is dropped and the
    result says so, while the transport limit still stops a runaway loop.
    """

    def __init__(self, *, broker=None):
        self._broker = broker
        self._context = None
        self._process = None
        self._sequence = 0
        self._last_rpc_id = 0
        self._lock = threading.Lock()
        self._closed = False

    def __enter__(self):
        if self._closed or self._context is not None:
            raise GuiRunnerError("runner already entered or closed")
        bootstrap = Path(__file__).with_name("_child.py").read_text(encoding="utf-8")
        context = spawn_gui_python(bootstrap)
        process = context.__enter__()
        self._context, self._process = context, process
        try:
            for stream in (process.stdin, process.stdout, process.stderr):
                os.set_blocking(stream.fileno(), False)
            self._stop(time.monotonic() + 1)
        except BaseException:
            self.close()
            raise
        return self

    def _stop(self, deadline):
        """Prevent generated background threads from running between calls."""
        os.kill(self._process.pid, signal.SIGSTOP)
        while time.monotonic() < deadline:
            pid, status = os.waitpid(self._process.pid, os.WUNTRACED | os.WNOHANG)
            if pid:
                if os.WIFSTOPPED(status):
                    return
                self._process.returncode = os.waitstatus_to_exitcode(status)
                raise GuiRunnerError("child exited before idle suspension")
            time.sleep(0.001)
        raise GuiRunnerError("execution deadline exceeded during idle suspension")

    def close(self):
        self._closed = True
        if self._broker is not None:
            self._broker.revoke()
        if self._context is not None:
            context, self._context = self._context, None
            context.__exit__(None, None, None)

    def __exit__(self, *args):
        self.close()

    def execute(self, code: str, *, timeout: float = 30,
                cancel: threading.Event | None = None,
                check_cancelled=None,
                interrupt_on_limit: bool = False) -> GuiPythonResult:
        if not isinstance(code, str) or len(code.encode("utf-8")) > _MAX_TEXT:
            raise ValueError("code exceeds input limit or is not text")
        if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT:
            raise ValueError(f"timeout must be finite and in (0, {MAX_TIMEOUT}]")
        if not self._lock.acquire(blocking=False):
            raise GuiRunnerError("concurrent execution is not allowed")
        try:
            if self._closed or self._context is None:
                raise GuiRunnerError("runner is closed or not entered")
            self._sequence += 1
            return self._exchange(code, time.monotonic() + timeout, cancel, check_cancelled,
                                  interrupt_on_limit=interrupt_on_limit)
        except BaseException:
            self.close()
            raise
        finally:
            self._lock.release()

    def _exchange(self, code, deadline, cancel, check_cancelled=None, *, interrupt_on_limit: bool = False):
        process = self._process
        os.kill(process.pid, signal.SIGCONT)
        payload = json.dumps({"id": self._sequence, "code": code}, ensure_ascii=True).encode()
        pending = memoryview(struct.pack("!I", len(payload)) + payload)
        incoming = bytearray()
        output = {"stdout": [], "stderr": []}
        images = []
        text_size = 0
        wire_size = 0
        operations = 0
        rpc = None
        rpc_id = None
        rpc_method = None
        stderr_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        truncated = False

        def append(stream, text):
            nonlocal text_size, truncated
            size = len(text.encode("utf-8"))
            if truncated or text_size + size > _MAX_TEXT:
                # Keep what fits of this piece, then nothing more.
                if not truncated:
                    kept = text.encode("utf-8")[:max(0, _MAX_TEXT - text_size)].decode("utf-8", errors="ignore")
                    output[stream].append(kept)
                    text_size = _MAX_TEXT
                truncated = True
                return
            text_size += size
            output[stream].append(text)

        def check_cancel():
            if cancel is not None and cancel.is_set():
                raise GuiRunnerError("execution cancelled", stdout="".join(output["stdout"]))
            if check_cancelled is not None:
                try:
                    check_cancelled()
                except BaseException as exc:
                    raise GuiRunnerError("execution cancelled", stdout="".join(output["stdout"])) from exc

        def queue_reply(selector, req_id, response):
            nonlocal pending
            body = json.dumps({"id": self._sequence, "request_id": req_id, **response},
                              allow_nan=False).encode()
            if len(body) > _MAX_FRAME:
                # What a step returns goes to the code, not to the model: it is
                # bounded per step, and too large a one is an error of that step.
                body = json.dumps({"id": self._sequence, "request_id": req_id, "value": None,
                                   "error": f"the result of this step is too large ({len(body)} bytes); "
                                            "read a smaller part"}).encode()
            pending = memoryview(struct.pack("!I", len(body)) + body)
            if process.stdin not in selector.get_map():
                selector.register(process.stdin, selectors.EVENT_WRITE, "input")

        def collect_rpc_response(future, method_name):
            try:
                reply = dict(future.result())
                attachments = reply.pop("_images", ())
                if (not isinstance(attachments, (tuple, list)) or any(not isinstance(image, bytes) for image in attachments)
                        or len(images) + len(attachments) > 4
                        or sum(map(len, images)) + sum(map(len, attachments)) > 16 * 1024 * 1024):
                    raise GuiRunnerError("GUI image output limit exceeded")
                images.extend(attachments)
                return {"value": reply, "error": None}
            except GuiRunnerError:
                raise
            except Exception as exc:
                return {"value": None, "error": _rpc_error_text(exc, method_name)}

        def pop_message():
            if len(incoming) < 4:
                return None
            length, = struct.unpack("!I", incoming[:4])
            if not 0 < length <= _MAX_FRAME:
                raise GuiRunnerError("invalid frame size")
            if len(incoming) < length + 4:
                return None
            raw = bytes(incoming[4:4 + length])
            del incoming[:4 + length]
            try:
                message = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                raise GuiRunnerError("invalid protocol JSON") from exc
            if (not isinstance(message, dict) or type(message.get("id")) is not int
                    or message["id"] != self._sequence):
                raise GuiRunnerError("invalid protocol identity")
            return message

        def read_selected(selector, timeout_seconds):
            nonlocal pending, wire_size
            for key, _ in selector.select(max(0.0, timeout_seconds)):
                try:
                    if key.data == "input":
                        pending = pending[os.write(key.fd, pending):]
                        if not pending:
                            selector.unregister(key.fileobj)
                        continue
                    data = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    raise GuiRunnerError("child pipe failed") from exc
                wire_size += len(data)
                if wire_size > _MAX_WIRE:
                    raise GuiRunnerError("output transport limit exceeded")
                if not data:
                    raise GuiRunnerError("child exited or closed protocol pipe")
                if key.data == "stderr":
                    append("stderr", stderr_decoder.decode(data))
                    continue
                incoming.extend(data)

        def finish_done(message, stop_deadline, stopped_reason=None):
            if rpc is not None:
                raise GuiRunnerError("premature completion during GUI operation")
            error = message.get("error")
            if error is not None and not isinstance(error, str):
                raise GuiRunnerError("invalid protocol error")
            if error is not None and len(error.encode("utf-8")) > _MAX_TEXT:
                error = error.encode("utf-8")[:_MAX_TEXT].decode("utf-8", errors="ignore")
            if incoming or pending:
                raise GuiRunnerError("unexpected protocol data at completion")
            self._stop(stop_deadline)
            # All writes preceding done are now observable. Drain raw
            # stderr before returning; stdout must have no extra frame.
            for stream, name in ((process.stderr, "stderr"), (process.stdout, "stdout")):
                while True:
                    try:
                        tail = os.read(stream.fileno(), 65536)
                    except BlockingIOError:
                        break
                    if not tail:
                        raise GuiRunnerError("child exited at completion")
                    if name == "stdout":
                        raise GuiRunnerError("unexpected protocol data at completion")
                    append("stderr", stderr_decoder.decode(tail))
            append("stderr", stderr_decoder.decode(b"", final=True))
            return GuiPythonResult("".join(output["stdout"]), "".join(output["stderr"]), error,
                                   tuple(images), truncated, stopped_reason=stopped_reason)

        def soft_stop(selector, reason):
            nonlocal rpc, rpc_id, rpc_method
            if rpc is not None:
                drain_deadline = time.monotonic() + _RPC_DRAIN_SECONDS
                while not rpc.done():
                    check_cancel()
                    drain_left = drain_deadline - time.monotonic()
                    if drain_left <= 0:
                        raise GuiRunnerError(reason, stdout="".join(output["stdout"]))
                    read_selected(selector, min(drain_left, _INTERRUPT_INTERVAL))
                    while (message := pop_message()) is not None:
                        if message.get("type") == "output":
                            if (not isinstance(message.get("stream"), str) or message["stream"] not in output
                                    or not isinstance(message.get("text"), str)):
                                raise GuiRunnerError("invalid protocol output")
                            append(message["stream"], message["text"])
                        elif message.get("type") == "rpc":
                            raise GuiRunnerError("pipelined GUI broker request")
                        elif message.get("type") == "done":
                            raise GuiRunnerError("premature completion during GUI operation")
                        else:
                            raise GuiRunnerError("unknown protocol message")
                response = collect_rpc_response(rpc, rpc_method)
                queue_reply(selector, rpc_id, response)
                rpc = None
                rpc_method = None

            interrupt_deadline = time.monotonic() + _INTERRUPT_SECONDS
            next_signal = 0.0
            while True:
                check_cancel()
                while (message := pop_message()) is not None:
                    msg_type = message.get("type")
                    if msg_type == "output":
                        if (not isinstance(message.get("stream"), str) or message["stream"] not in output
                                or not isinstance(message.get("text"), str)):
                            raise GuiRunnerError("invalid protocol output")
                        append(message["stream"], message["text"])
                    elif msg_type == "rpc":
                        if pending:
                            raise GuiRunnerError("pipelined GUI broker request")
                        req_id = message.get("request_id")
                        if type(req_id) is not int or req_id <= self._last_rpc_id:
                            raise GuiRunnerError("invalid GUI broker request identity")
                        self._last_rpc_id = req_id
                        queue_reply(selector, req_id, {"value": None, "error": reason})
                    elif msg_type == "done":
                        return finish_done(message, time.monotonic() + 1.0, stopped_reason=reason)
                    else:
                        raise GuiRunnerError("unknown protocol message")
                now = time.monotonic()
                left = interrupt_deadline - now
                if left <= 0:
                    raise GuiRunnerError(reason, stdout="".join(output["stdout"]))
                if now >= next_signal:
                    try:
                        os.kill(process.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    next_signal = now + _INTERRUPT_INTERVAL
                read_selected(selector, min(left, _INTERRUPT_INTERVAL))

        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE, "input")
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while True:
                check_cancel()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if interrupt_on_limit:
                        return soft_stop(selector, "execution deadline exceeded")
                    raise GuiRunnerError("execution deadline exceeded", stdout="".join(output["stdout"]))
                if rpc is not None and rpc.done():
                    response = collect_rpc_response(rpc, rpc_method)
                    queue_reply(selector, rpc_id, response)
                    rpc = None
                    rpc_method = None
                read_selected(selector, min(remaining, 0.05))
                while (message := pop_message()) is not None:
                    if message.get("type") == "output":
                        if (not isinstance(message.get("stream"), str) or message["stream"] not in output
                                or not isinstance(message.get("text"), str)):
                            raise GuiRunnerError("invalid protocol output")
                        append(message["stream"], message["text"])
                    elif message.get("type") == "rpc":
                        if self._broker is None:
                            raise GuiRunnerError("GUI broker unavailable")
                        if rpc is not None or pending:
                            raise GuiRunnerError("pipelined GUI broker request")
                        operations += 1
                        rpc_id = message.get("request_id")
                        if operations > 100:
                            if not interrupt_on_limit:
                                raise GuiRunnerError("GUI operation limit exceeded")
                            if type(rpc_id) is not int or rpc_id <= self._last_rpc_id:
                                raise GuiRunnerError("invalid GUI broker request identity")
                            self._last_rpc_id = rpc_id
                            queue_reply(selector, rpc_id,
                                        {"value": None, "error": "GUI operation limit exceeded"})
                            return soft_stop(selector, "GUI operation limit exceeded")
                        if type(rpc_id) is not int or rpc_id <= self._last_rpc_id:
                            raise GuiRunnerError("invalid GUI broker request identity")
                        self._last_rpc_id = rpc_id
                        raw_req = message.get("request")
                        rpc_method = raw_req.get("method") if isinstance(raw_req, dict) else None
                        try:
                            rpc = self._broker.submit(
                                raw_req,
                                deadline=deadline,
                                cancel=cancel,
                                check_cancelled=check_cancelled,
                            )
                        except Refused as exc:
                            raise GuiRunnerError(exc.text) from exc
                        except (ValueError, PermissionError) as exc:
                            raise GuiRunnerError(f"invalid GUI broker request: {exc}") from exc
                    elif message.get("type") == "done":
                        return finish_done(message, deadline)
                    else:
                        raise GuiRunnerError("unknown protocol message")
