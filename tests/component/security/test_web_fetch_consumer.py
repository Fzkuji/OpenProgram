from __future__ import annotations

import gzip
import http.server
import io
import ipaddress
import socketserver
import threading
from dataclasses import replace

import httpcore
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from openprogram.programs.tools.web import web_fetch
from openprogram.runtime.permissions import refusal
from openprogram.host.security import safe_http
from openprogram.host.security.safe_http import OutboundSecurityConfig


_REAL_DECISION_BACKEND = safe_http.DecisionNetworkBackend
_PUBLIC_IP = "93.184.216.34"


def _pdf(*pages: str) -> bytes:
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=300, height=300)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = content
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# The PDF is larger than a page may be, and its server calls it bytes.
_PAGES = {
    "/paper": (_pdf("First page of the paper", "Second page of the paper") + b"\n" * (6 * 1024 * 1024), "application/octet-stream"),
    "/long-paper": (_pdf(*(f"Page {number} says " + "word " * 400 for number in range(1, 31))), "application/pdf"),
    "/notice": ("<html><head><meta charset=gb2312><title>放假通知</title></head><body><h1>关于国庆放假的通知</h1></body></html>"
                .encode("gbk"), "text/html"),
}


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.requests: list[str] = []
        super().__init__(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=2)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        server = self.server
        assert isinstance(server, _Server)
        server.requests.append(self.path)
        if self.path == "/redirect-private":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{server.port}/private")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/binary" or self.path.startswith("/private/TOKEN-PATH.png?"):
            body = b"\x89PNG\r\n"
            content_type = "image/png"
            encoding = None
        elif self.path in _PAGES:
            body, content_type = _PAGES[self.path]
            encoding = None
        elif self.path in {"/large", "/large-more"}:
            size = web_fetch.MAX_BYTES + (1 if self.path == "/large" else 1024 * 1024)
            body = gzip.compress(b"a" * size)
            content_type = "text/plain; charset=utf-8"
            encoding = "gzip"
        else:
            body = "caf\xe9".encode("latin-1")
            content_type = "text/plain; charset=iso-8859-1"
            encoding = None
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


class _ReportedStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, peer: str):
        self._stream = stream
        self._peer = peer

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, timeout)

    def close(self) -> None:
        self._stream.close()

    def start_tls(self, *args, **kwargs):
        return self._stream.start_tls(*args, **kwargs)

    def get_extra_info(self, info: str):
        if info == "server_addr":
            return (self._peer, 80)
        return self._stream.get_extra_info(info)


class _LoopbackBackend(httpcore.NetworkBackend):
    def __init__(self, peer: str):
        self._peer = peer
        self._real = httpcore.SyncBackend()

    def connect_tcp(self, _host, port, **kwargs):
        stream = self._real.connect_tcp("127.0.0.1", port, **kwargs)
        return _ReportedStream(stream, self._peer)

    def connect_unix_socket(self, *args, **kwargs):
        return self._real.connect_unix_socket(*args, **kwargs)

    def sleep(self, seconds: float) -> None:
        self._real.sleep(seconds)


class _MalformedHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        request = bytearray()
        while b"\r\n\r\n" not in request:
            chunk = self.request.recv(4096)
            if not chunk:
                break
            request.extend(chunk)
        self.server.requests.append(bytes(request))
        self.request.sendall(b"TOKEN-PATH QUERY-SECRET\r\n\r\n")


class _MalformedServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        self.requests: list[bytes] = []
        super().__init__(("127.0.0.1", 0), _MalformedHandler)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def server():
    instance = _Server()
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def malformed_server():
    instance = _MalformedServer()
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def managed_web_fetch(monkeypatch: pytest.MonkeyPatch, server: _Server):
    spec = safe_http.CONSUMER_REGISTRY["tool.web_fetch"]
    registry = dict(safe_http.CONSUMER_REGISTRY)
    registry[spec.consumer] = replace(spec, allowed_ports=frozenset({server.port}))
    monkeypatch.setattr(safe_http, "CONSUMER_REGISTRY", registry)
    monkeypatch.setattr(
        safe_http,
        "DecisionNetworkBackend",
        lambda decision: _REAL_DECISION_BACKEND(
            decision, underlying=_LoopbackBackend(str(decision.resolved_ips[0]))
        ),
    )

    def resolver(hostname: str, _port: int):
        if hostname == "public.test":
            return (_PUBLIC_IP,)
        if hostname == "private.test":
            return ("10.0.0.1",)
        if hostname == "metadata.test":
            return ("169.254.169.254",)
        return (str(ipaddress.ip_address(hostname)),)

    clients = []
    managed = safe_http.safe_client

    def factory(consumer: str):
        client = managed(
            consumer, security=OutboundSecurityConfig(resolver=resolver)
        )
        clients.append(client)
        return client

    # web_fetch imports the client when it first fetches.
    monkeypatch.setattr(safe_http, "safe_client", factory)
    return clients


def test_web_fetch_public_success_preserves_charset_and_result_shape(
    server: _Server, managed_web_fetch
) -> None:
    result = web_fetch.execute(f"http://public.test:{server.port}/text")

    assert result.startswith(f"# http://public.test:{server.port}/text\n")
    assert "café" in result
    assert server.requests == ["/text"]


def test_web_fetch_malformed_status_hides_peer_echoed_signed_url(
    malformed_server: _MalformedServer,
    managed_web_fetch,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = dict(safe_http.CONSUMER_REGISTRY)
    spec = registry["tool.web_fetch"]
    registry[spec.consumer] = replace(
        spec, allowed_ports=frozenset({malformed_server.port})
    )
    monkeypatch.setattr(safe_http, "CONSUMER_REGISTRY", registry)

    result = web_fetch.execute(
        f"http://public.test:{malformed_server.port}/private/TOKEN-PATH?sig=QUERY-SECRET"
    )

    assert result == (
        "Error: network error RemoteProtocolError for "
        f"http://public.test:{malformed_server.port}"
    )
    rendered = repr(result)
    assert "TOKEN-PATH" not in rendered
    assert "QUERY-SECRET" not in rendered
    assert "TOKEN-PATH" not in repr(managed_web_fetch[-1].audit_events)
    assert "QUERY-SECRET" not in repr(managed_web_fetch[-1].audit_events)


@pytest.mark.parametrize(
    ("hostname", "reason"),
    [
        ("private.test", "NON_GLOBAL_ADDRESS"),
        ("metadata.test", "METADATA_ADDRESS"),
    ],
)
def test_web_fetch_rejects_private_and_metadata_dns_before_connecting(
    server: _Server, managed_web_fetch, hostname: str, reason: str
) -> None:
    with pytest.raises(refusal.Refused) as refused:
        web_fetch.execute(f"http://{hostname}:{server.port}/private")

    assert refused.value.refusal.layer == "setting"
    assert refused.value.refusal.why == web_fetch._ADDRESS_BLOCKS[reason]
    assert "security.outbound_url.model_tools" in refused.value.text
    assert "only reads public sites" not in refused.value.text
    assert server.requests == []


def test_web_fetch_rejects_private_redirect_before_second_request(
    server: _Server, managed_web_fetch
) -> None:
    with pytest.raises(refusal.Refused) as refused:
        web_fetch.execute(f"http://public.test:{server.port}/redirect-private")

    assert refused.value.refusal.code == "OUTBOUND_URL_BLOCKED"
    assert server.requests == ["/redirect-private"]


def test_web_fetch_rejects_binary_mime(server: _Server, managed_web_fetch) -> None:
    result = web_fetch.execute(f"http://public.test:{server.port}/binary")

    assert "Error: unsupported Content-Type 'image/png'" in result


def test_web_fetch_binary_mime_error_hides_signed_path_and_query(
    server: _Server, managed_web_fetch
) -> None:
    result = web_fetch.execute(
        f"http://public.test:{server.port}/private/TOKEN-PATH.png?sig=QUERY-SECRET"
    )

    assert result == (
        "Error: unsupported Content-Type 'image/png' for "
        f"http://public.test:{server.port}. "
        "Use `image_analyze` for images."
    )
    assert "TOKEN-PATH" not in result
    assert "QUERY-SECRET" not in result


def test_web_fetch_decode_error_hides_signed_path_and_query(
    server: _Server,
    managed_web_fetch,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        web_fetch,
        "page_source",
        lambda *_args: (_ for _ in ()).throw(UnicodeError("bad decode")),
    )
    result = web_fetch.execute(
        f"http://public.test:{server.port}/private/TOKEN-PATH.txt?sig=QUERY-SECRET"
    )

    assert result == (
        f"Error: cannot decode http://public.test:{server.port}: "
        "UnicodeError: bad decode"
    )
    assert "TOKEN-PATH" not in result
    assert "QUERY-SECRET" not in result


def test_web_fetch_truncates_after_five_mib_of_decoded_content(
    server: _Server, managed_web_fetch
) -> None:
    result = web_fetch.execute(
        f"http://public.test:{server.port}/large",
        format="text",
        max_chars=web_fetch.MAX_BYTES + 10,
    )

    assert result.endswith("…[response exceeded 5 MB cap, truncated]")
    body = result.split("\n\n", 1)[1].split("\n\n…[", 1)[0]
    assert body == "a" * web_fetch.MAX_BYTES


def test_web_fetch_reads_the_first_five_mib_of_a_larger_page(
    server: _Server, managed_web_fetch
) -> None:
    result = web_fetch.execute(
        f"http://public.test:{server.port}/large-more",
        format="text",
        max_chars=web_fetch.MAX_BYTES + 10,
    )

    assert "a" * 1000 in result
    assert result.endswith("…[response exceeded 5 MB cap, truncated]")


def test_web_fetch_returns_a_pdf_page_by_page(server: _Server, managed_web_fetch) -> None:
    address = f"http://public.test:{server.port}/paper"
    result = web_fetch.execute(address)
    assert result.startswith(f"# {address}\n(content-type: application/pdf)\n\n") and "pages 1-2 of 2" in result
    assert "First page of the paper" in result and "Second page of the paper" in result
    second = web_fetch.execute(address, offset=2)
    assert "Second page of the paper" in second and "First page" not in second
    # A caller that divides the text itself, as the gateway does, gets all pages.
    long = f"http://public.test:{server.port}/long-paper"
    assert "use offset=" in web_fetch.execute(long)
    whole = web_fetch.execute(long, max_chars=10_000_000)
    assert "pages 1-30 of 30" in whole and "Page 30 says" in whole and "use offset=" not in whole


def test_web_fetch_reads_a_gbk_page_that_only_names_its_encoding_itself(server: _Server, managed_web_fetch) -> None:
    result = web_fetch.execute(f"http://public.test:{server.port}/notice")
    assert "Title: 放假通知\n" in result and "# 关于国庆放假的通知" in result
