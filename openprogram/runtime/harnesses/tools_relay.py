"""An MCP server on stdio that passes each message on to the Worker.

Every ACP agent takes MCP servers on stdio; only some take one by address. OpenProgram's
tools for a conversation (``host_tools.py``) are served by the Worker, so the agent starts
this file with OpenProgram's Python as the server, and it posts what it reads to
``OPENPROGRAM_TOOLS_URL``. Only the standard library is used: it starts once for every turn.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.client import HTTPException
from urllib.parse import urlsplit

_output = threading.Lock()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: urllib would send the key on to the address it names."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _answer(line: bytes) -> bytes:
    url = os.environ["OPENPROGRAM_TOOLS_URL"]
    if (urlsplit(url).scheme, urlsplit(url).hostname) != ("http", "127.0.0.1"):
        raise urllib.error.URLError("its address is not on this computer")
    request = urllib.request.Request(url, data=line, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "openprogram-tools/1",
        "Authorization": f"Bearer {os.environ['OPENPROGRAM_TOOLS_KEY']}",
        "X-OpenProgram-Turn": os.environ["OPENPROGRAM_TOOLS_TURN"],
    })
    # The Worker is on this computer: a proxy set for the agent does not apply.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    with opener.open(request) as reply:  # noqa: S310 - the Worker's own loopback address
        return reply.read()


def _pass_on(line: bytes) -> None:
    try:
        message = json.loads(line)
    except ValueError:
        return
    try:
        answer = _answer(line)
    except (OSError, HTTPException) as exc:
        if not isinstance(message, dict) or message.get("id") is None:
            return
        answer = json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": {
            "code": -32603, "message": f"OpenProgram did not answer: {exc}"}}).encode("utf-8")
    if answer.strip():
        with _output:
            sys.stdout.buffer.write(answer.strip().replace(b"\n", b" ") + b"\n")
            sys.stdout.buffer.flush()


def main() -> None:
    first = True
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        if first:
            _pass_on(line)  # nothing is asked before ``initialize`` is answered
            first = False
        else:
            threading.Thread(target=_pass_on, args=(line,), daemon=True).start()


if __name__ == "__main__":
    main()
