"""A local provider that speaks TLS, HTTP/1.1 with keep-alive and WebSocket, and counts.

What a connection costs is only seen on a server that has one: how many were
opened, how many TLS handshakes were made, which request came on which
connection, and when a client left. The replies are the wire formats of
``tests/component/providers/_sse_server.py``.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import datetime as dt
from functools import lru_cache
import ipaddress
import json
from pathlib import Path
import socket
import ssl
import sys
import threading
import time
from typing import Any

#: In a reply: keep it open until the client leaves.
HOLD = object()
#: In a reply: cut the connection there, without an end.
CUT = object()

#: A name for the server, for what does not happen with an address.
NAME = "provider.test"
#: A name it answers to behind a proxy, which carries requests of fixed origins only.
PROXIED = "api.anthropic.com"

#: What answers a request: its number and body -> pieces to send, seconds to wait, or the marks above.
Answer = Callable[[int, dict], Iterable[Any]]


@dataclass
class Request:
    number: int
    connection: int
    headers: dict[str, str]
    body: dict
    size: int
    at: float


@dataclass
class Connection:
    number: int
    opened: float
    socket: socket.socket = field(repr=False)
    handshake: bool = False
    websocket: bool = False
    requests: int = 0
    left: threading.Event = field(default_factory=threading.Event, repr=False)
    left_at: float = 0.0


def certificate(folder: Path) -> tuple[Path, Path]:
    """A certificate for the server's names that is its own authority, and its key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "local provider")])
    now = dt.datetime.now(dt.UTC)
    made = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName("localhost"), x509.DNSName(NAME), x509.DNSName(PROXIED), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    pem, private = folder / "provider.pem", folder / "provider.key"
    pem.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    return pem, private


def trust(monkeypatch: Any, pem: Path) -> None:
    """Have the managed HTTP clients and the WebSocket client accept :func:`certificate`'s."""
    import certifi

    from openprogram.host.security import safe_http

    # A context that this process made before knows only the usual certificates, and one made now only this one.
    contexts = lru_cache(maxsize=8)(safe_http._shared_tls_context.__wrapped__)
    monkeypatch.setattr(safe_http, "_shared_tls_context", contexts)
    monkeypatch.setattr(certifi, "where", lambda: str(pem))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


class TlsProvider:
    """One thread per connection. ``answer`` gives an HTTP reply's body pieces,
    ``frames`` a WebSocket message's events."""

    def __init__(self, material: tuple[Path, Path] | None, answer: Answer, *, frames: Answer | None = None,
                 kind: str = "text/event-stream", idle_close_s: float | None = None,
                 headers: dict[str, str] | None = None, refuse_socket: int = 0) -> None:
        self.answer, self.frames, self.kind = answer, frames, kind
        self.idle_close_s = idle_close_s
        self.headers = headers or {}
        self.refuse_socket = refuse_socket
        self.connections: list[Connection] = []
        self.requests: list[Request] = []
        self.streaming = threading.Event()
        #: Called with the open connection after each request is read, before it is answered.
        self.on_request: Callable[[Connection, Request], None] | None = None
        #: A server that takes a WebSocket's ping and says nothing.
        self.mute = False
        self._lock = threading.Lock()
        self._context: ssl.SSLContext | None = None
        if material is not None:
            self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._context.load_cert_chain(*map(str, material))
            self._context.set_alpn_protocols(["http/1.1"])
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self) -> str:
        return f"{'https' if self._context else 'http'}://127.0.0.1:{self._listener.getsockname()[1]}"

    @property
    def handshakes(self) -> int:
        return sum(connection.handshake for connection in self.connections)

    @property
    def open(self) -> list[Connection]:
        return [connection for connection in self.connections if not connection.left.is_set()]

    def close(self) -> None:
        self._listener.close()
        for connection in self.open:
            self.cut(connection)

    @staticmethod
    def cut(connection: Connection) -> None:
        try:
            connection.socket.shutdown(socket.SHUT_RDWR)
            if sys.platform == "win32":
                # There a read that waits in another thread goes on after a
                # shutdown, until the client answers it; a close ends it.
                socket.close(connection.socket.detach())
        except OSError:
            pass

    def _accept(self) -> None:
        while True:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                connection = Connection(len(self.connections), time.monotonic(), raw)
                self.connections.append(connection)
            threading.Thread(target=self._serve, args=(raw, connection), daemon=True).start()

    def _serve(self, raw: socket.socket, connection: Connection) -> None:
        try:
            if self._context is not None:
                raw = connection.socket = self._context.wrap_socket(raw, server_side=True)
                connection.handshake = True
            with raw, raw.makefile("rb") as read:
                self._speak(raw, read, connection)
        except (OSError, ValueError):
            pass
        finally:
            connection.left_at = time.monotonic()
            connection.left.set()

    def _speak(self, raw: socket.socket, read: Any, connection: Connection) -> None:
        while True:
            raw.settimeout(self.idle_close_s if connection.requests else None)
            first = read.readline()
            raw.settimeout(None)
            if not first:
                return
            lines, headers = [first], {}
            while (line := read.readline()).strip():
                lines.append(line)
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            if headers.get("upgrade", "").lower() == "websocket":
                if self.refuse_socket or self.frames is None:
                    raw.sendall(b"HTTP/1.1 %d No\r\ncontent-length: 0\r\n\r\n" % (self.refuse_socket or 404))
                    continue
                connection.websocket = True
                self._speak_websocket(raw, b"".join([*lines, b"\r\n"]), headers, connection)
                return
            body = read.read(int(headers.get("content-length", 0)))
            if not self._reply(raw, self._note(connection, headers, body)):
                read.read(1)  # held: only the client ends it
                return

    def _note(self, connection: Connection, headers: dict[str, str], body: bytes) -> Request:
        plain = body
        if headers.get("content-encoding") == "zstd":
            import zstandard

            plain = zstandard.ZstdDecompressor().decompressobj().decompress(body)
        with self._lock:
            request = Request(len(self.requests), connection.number, headers, json.loads(plain or b"{}"),
                              len(body), time.monotonic())
            self.requests.append(request)
        connection.requests += 1
        if self.on_request is not None:
            self.on_request(connection, request)
        return request

    def _reply(self, raw: socket.socket, request: Request) -> bool:
        more = "".join(f"{name}: {value}\r\n" for name, value in self.headers.items())
        raw.sendall(f"HTTP/1.1 200 OK\r\ncontent-type: {self.kind}\r\n{more}"
                    f"transfer-encoding: chunked\r\n\r\n".encode())
        for piece in self.answer(request.number, request.body):
            if piece is HOLD:
                self.streaming.set()
                return False
            if piece is CUT:
                raise OSError("cut")
            if isinstance(piece, (int, float)):
                time.sleep(piece)
            else:
                raw.sendall(b"%x\r\n" % len(piece) + piece + b"\r\n")
        raw.sendall(b"0\r\n\r\n")
        return True

    def _speak_websocket(self, raw: socket.socket, head: bytes, headers: dict[str, str],
                         connection: Connection) -> None:
        from websockets.frames import Frame, Opcode
        from websockets.http11 import Request as Handshake
        from websockets.server import ServerProtocol

        protocol = ServerProtocol(max_size=None)
        protocol.receive_data(head)

        def send() -> None:
            for data in protocol.data_to_send():
                if not data:
                    raise OSError("closed")
                raw.sendall(data)

        parts: list[bytes] = []
        while True:
            for event in protocol.events_received():
                if isinstance(event, Handshake):
                    protocol.send_response(protocol.accept(event))
                    continue
                assert isinstance(event, Frame)
                if event.opcode in (Opcode.TEXT, Opcode.CONT):
                    parts.append(bytes(event.data))
                    if not event.fin:
                        continue
                    message, parts = b"".join(parts), []
                    request = self._note(connection, headers, message)
                    for piece in (self.frames or self.answer)(request.number, request.body):
                        if piece is HOLD:
                            self.streaming.set()
                            break
                        if piece is CUT:
                            raise OSError("cut")
                        if isinstance(piece, (int, float)):
                            time.sleep(piece)
                            continue
                        protocol.send_text(json.dumps(piece).encode())
                        send()
            if self.mute:
                list(protocol.data_to_send())
            else:
                send()
            data = raw.recv(65536)
            if not data:
                return
            protocol.receive_data(data)


# -- replies ------------------------------------------------------------------

def anthropic(*texts: str, tool: str = "") -> list[bytes]:
    """An Anthropic reply, each text a piece of its own; with ``tool``, it ends in a call of it."""
    from tests.component.providers import _sse_server as wire

    out = [wire.anthropic_start(), wire.named(
        "content_block_start", index=0, content_block={"type": "text", "text": ""})]
    out += [wire.named("content_block_delta", index=0, delta={"type": "text_delta", "text": text}) for text in texts]
    out.append(wire.named("content_block_stop", index=0))
    if tool:
        out.append(wire.anthropic_block(1, {"type": "tool_use", "id": f"toolu_{time.monotonic_ns()}", "name": tool,
                                            "input": {}},
                                        {"type": "input_json_delta", "partial_json": "{}"}))
    out.append(wire.anthropic_stop("tool_use" if tool else "end_turn"))
    return out


def responses(turn: int, text: str = "ok") -> list[dict]:
    """The events of a Responses reply, as the Codex WebSocket sends them."""
    item = {"type": "message", "role": "assistant", "id": f"msg_{turn}", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}
    opened = {**item, "status": "in_progress", "content": []}
    return [
        {"type": "response.created", "response": {"id": f"resp_{turn}", "status": "in_progress"}},
        {"type": "response.output_item.added", "output_index": 0, "item": opened},
        {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "item_id": f"msg_{turn}",
         "delta": text},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {
            "id": f"resp_{turn}", "status": "completed", "output": [item],
            "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}}},
    ]
