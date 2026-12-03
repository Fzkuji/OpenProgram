"""The Gemini SDK's requests are timed on the try, through its injected client.

``build_google_http_options`` hands the SDK OpenProgram's managed sync and
async clients (consumer ``provider.google.sdk``), so a request it sends in a
traced context tells its network times as every managed request does.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from openprogram.host.security.safe_http import observing_network
from openprogram.models.providers import stream_simple
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage


class _Gemini(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - the handler's name
        self.rfile.read(int(self.headers.get("content-length", 0)))
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        chunk = {"candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]}, "finishReason": "STOP"}],
                 "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2}}
        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")

    def log_message(self, *args):
        pass


def test_a_gemini_sdk_request_tells_its_network_times():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gemini)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    model = Model(id="gemini-test", name="Gemini test", api="google-generative-ai", provider="google",
                  base_url=f"http://127.0.0.1:{server.server_address[1]}")
    told: list = []

    async def main() -> list:
        async def produce() -> list:
            return [event.type async for event in stream_simple(
                model, Context(messages=[UserMessage(content="hi", timestamp=0)]), SimpleStreamOptions(api_key="k"))]
        # the call's task starts in the traced context, as the gateway's does
        with observing_network(told.append):
            task = asyncio.get_running_loop().create_task(produce())
        return await task

    try:
        kinds = asyncio.run(main())
    finally:
        server.shutdown()
    assert kinds[-1] == "done"
    assert [t.consumer for t in told] == ["provider.google.sdk"]
    assert told[0].connect is not None and told[0].wait is not None and told[0].head is not None
