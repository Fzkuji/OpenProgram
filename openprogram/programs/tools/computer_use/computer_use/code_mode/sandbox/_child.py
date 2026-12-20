"""Copied into the isolated scratch directory; never imported by the host.

This protocol implementation is untrusted once user code runs. Host validation
and OS isolation, not this module's namespace, enforce the execution boundary.
"""
import ast
import asyncio
import inspect
import json
import signal
import struct
import sys
import threading

_reader = sys.stdin.buffer
_writer = sys.stdout.buffer
_namespace = {"__name__": "__main__"}
_sequence = 0
_rpc_sequence = 0
_send_lock = threading.Lock()
_rpc_lock = threading.Lock()
_main_thread = threading.main_thread()
_running = False
_protocol_depth = 0
_interrupted = False


def _on_interrupt(_signum, _frame):
    global _interrupted
    if not _running:
        return
    if _protocol_depth:          # inside _send or a reply read: raise once it is whole
        _interrupted = True
        return
    raise KeyboardInterrupt("the call ran out of time")


class _Protocol:
    def __enter__(self):
        global _protocol_depth
        if threading.current_thread() is _main_thread:
            _protocol_depth += 1

    def __exit__(self, exc_type, exc, tb):
        global _protocol_depth, _interrupted
        if threading.current_thread() is _main_thread:
            _protocol_depth -= 1
            if _protocol_depth == 0 and _interrupted and _running:
                _interrupted = False
                if exc_type is None:
                    raise KeyboardInterrupt("the call ran out of time")
        return False


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("protocol pipe closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _send(message):
    payload = json.dumps(message, ensure_ascii=True).encode()
    with _Protocol():
        with _send_lock:
            _writer.write(struct.pack("!I", len(payload)) + payload)
            _writer.flush()


class _Output:
    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        for start in range(0, len(text), 4096):
            _send({"id": _sequence, "type": "output", "stream": self.stream,
                   "text": text[start:start + 4096]})
        return len(text)

    def flush(self):
        pass


class _UI:
    async def call(self, resource, method, arguments=None, observation=None):
        global _rpc_sequence
        with _rpc_lock:
            with _Protocol():
                _rpc_sequence += 1
                request_id = _rpc_sequence
                _send({"id": _sequence, "type": "rpc", "request_id": request_id,
                       "request": {"resource": resource, "method": method,
                                   "arguments": {} if arguments is None else arguments, "observation": observation}})
                length, = struct.unpack("!I", _read_exact(_reader, 4))
                reply = json.loads(_read_exact(_reader, length))
                if reply.get("id") != _sequence or reply.get("request_id") != request_id:
                    raise RuntimeError("invalid GUI broker response")
                if reply.get("error") is not None:
                    raise RuntimeError(reply["error"])
                return reply["value"]


signal.signal(signal.SIGINT, _on_interrupt)
_namespace["ui"] = _UI()
sys.stdout = _Output("stdout")
sys.stderr = _Output("stderr")
while True:
    header = _reader.read(4)
    if not header:
        break
    if len(header) < 4:
        header += _read_exact(_reader, 4 - len(header))
    length, = struct.unpack("!I", header)
    request = json.loads(_read_exact(_reader, length))
    _sequence = request["id"]
    error = None
    _interrupted = False
    _running = True
    try:
        code = compile(request["code"], "<gui_exec>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        result = eval(code, _namespace)
        if inspect.isawaitable(result):
            asyncio.run(result)
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        _running = False
        _interrupted = False
    _send({"id": _sequence, "type": "done", "error": error})
