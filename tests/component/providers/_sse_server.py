"""A local provider endpoint that answers each request with a scripted reply."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def data(event: dict) -> bytes:
    """One SSE ``data:`` line."""
    return f"data: {json.dumps(event)}\n\n".encode()


def named(kind: str, **fields) -> bytes:
    """One SSE event with its name, as the Anthropic API sends it."""
    return f"event: {kind}\n".encode() + data({"type": kind, **fields})


class SseServer:
    """Answers request ``n`` with ``replies[n]``; the last one repeats.

    A reply is the body of a 200 event stream that then closes cleanly, or
    ``(status, body)`` for a JSON refusal. ``together`` holds the first that
    many requests until all of them have arrived.
    """

    def __init__(self, replies, together: int = 0) -> None:
        self.replies = list(replies)
        self.bodies: list[dict] = []
        self._lock = threading.Lock()
        self._together = threading.Barrier(together) if together else None
        self._held = together
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                with outer._lock:
                    turn = len(outer.bodies)
                    outer.bodies.append(json.loads(body or b"{}"))
                if turn < outer._held:
                    outer._together.wait(20)
                reply = outer.replies[min(turn, len(outer.replies) - 1)]
                status, content, kind = (200, reply, "text/event-stream") if isinstance(reply, bytes) \
                    else (reply[0], json.dumps(reply[1]).encode(), "application/json")
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n" % len(content) + content + b"\r\n0\r\n\r\n")

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64

        self._server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def requests(self) -> int:
        return len(self.bodies)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def sse_server():
    made: list[SseServer] = []

    def make(*replies, together: int = 0) -> SseServer:
        server = SseServer(replies, together)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


# -- replies on each wire ----------------------------------------------------

def anthropic_start() -> bytes:
    return named("message_start", message={
        "id": "m", "type": "message", "role": "assistant", "content": [], "model": "claude-sonnet-4-5",
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}})


def anthropic_block(index: int, block: dict, *deltas: dict, stop: bool = True) -> bytes:
    out = named("content_block_start", index=index, content_block=block)
    for delta in deltas:
        out += named("content_block_delta", index=index, delta=delta)
    return out + (named("content_block_stop", index=index) if stop else b"")


def anthropic_text(text: str, index: int = 0, *, stop: bool = True) -> bytes:
    return anthropic_block(index, {"type": "text", "text": ""}, {"type": "text_delta", "text": text}, stop=stop)


def anthropic_stop(reason: str = "end_turn", output_tokens: int = 5) -> bytes:
    return (named("message_delta", delta={"stop_reason": reason, "stop_sequence": None},
                  usage={"output_tokens": output_tokens}) + named("message_stop"))


def anthropic_error(kind: str, message: str) -> bytes:
    return named("error", error={"type": kind, "message": message})


def responses_text(text: str) -> bytes:
    item = {"type": "message", "id": "m1", "role": "assistant", "content": [], "status": "in_progress"}
    return (data({"type": "response.created", "response": {"id": "r", "status": "in_progress"}})
            + data({"type": "response.output_item.added", "output_index": 0, "item": item})
            + data({"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
                    "item_id": "m1", "delta": text}))


def responses_done(text: str) -> bytes:
    item = {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}
    return (data({"type": "response.output_item.done", "output_index": 0, "item": item})
            + data({"type": "response.completed", "response": {
                "id": "r", "status": "completed", "output": [item],
                "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}}}))


def gemini_text(text: str, finish: str | None = None, *, envelope: bool = False) -> bytes:
    """A Gemini chunk; ``envelope`` puts it under ``response``, as Code Assist does."""
    candidate: dict = {"content": {"role": "model", "parts": [{"text": text}]}, "index": 0}
    if finish:
        candidate["finishReason"] = finish
    chunk = {"candidates": [candidate],
             "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4, "totalTokenCount": 7}}
    return data({"response": chunk} if envelope else chunk)
