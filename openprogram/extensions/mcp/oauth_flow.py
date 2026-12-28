"""Browser-based OAuth 2.1 PKCE flow plumbing for remote MCP servers.

Two pieces glued to :class:`mcp.client.auth.OAuthClientProvider`:

  * ``_make_redirect_handler(port)`` — opens the authorisation URL in the
    user's default browser. Hands control back immediately; the user
    completes consent in the browser.
  * :class:`LocalhostCallback` — an ephemeral HTTP server that captures
    the redirect, returning ``(code, state)`` to the SDK once received.

The SDK drives both via callbacks passed to its constructor. We never
do the OAuth dance ourselves — the SDK handles metadata discovery,
dynamic client registration, PKCE, token exchange, refresh, step-up.

Lifecycle: ``LocalhostCallback`` is built per OAuth attempt and torn
down as soon as the code arrives (or the context manager exits). Sign-ins
whose redirect address is the same share one listener: the ``state`` of a
request says which of them it answers.
"""
from __future__ import annotations

import asyncio
import contextvars
import html
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import logging
import os
import socket
import sys
import threading
from typing import Optional
import urllib.parse
import webbrowser

_log = logging.getLogger(__name__)


# Module-level so the API endpoint (``GET /api/mcp/servers/{name}
# /auth/pending_url``) and tests can read the currently-pending OAuth
# URL when running headless and the user can't see the worker's stderr.
# Maps each URL to its callback port, which several sign-ins can share.
# Cleared on success / close.
_pending_auth_urls: dict[str, int] = {}

# Set while OpenProgram connects servers by itself, as at startup: nobody asked
# for a sign-in at that moment, so no browser is brought in front of what the
# user is doing. The connection ends as ``needs_reauth``, and connecting the
# server from the App or the CLI opens the sign-in page.
unattended: contextvars.ContextVar[bool] = contextvars.ContextVar("mcp_oauth_unattended", default=False)
_pending_auth_lock = threading.Lock()


def get_all_pending_auth() -> dict[str, int]:
    """Snapshot of every pending URL → its callback port."""
    with _pending_auth_lock:
        return dict(_pending_auth_urls)


def _set_pending_auth_url(port: int, url: str) -> None:
    with _pending_auth_lock:
        _pending_auth_urls[url] = port


def _clear_pending_auth_url(port: int, state: Optional[str]) -> None:
    """Forget the URL of the sign-in with ``state`` on ``port``; without a state, every URL of the port."""
    with _pending_auth_lock:
        for url in [url for url, its_port in _pending_auth_urls.items() if its_port == port]:
            if state is None or _state_of(url.partition("?")[2]) == state:
                del _pending_auth_urls[url]


def _state_of(query: str) -> Optional[str]:
    return urllib.parse.parse_qs(query).get("state", [None])[0]


#: Why an address is not the answer to a sign-in.
NO_ANSWER = "this address does not hold the answer of a sign-in"
ANOTHER_SIGN_IN = "this address belongs to another sign-in"
ALREADY_ENDED = "this sign-in has already ended"


def answer_query(address: str) -> str:
    """The query of the address the browser ended on, as a person pastes it:
    whole, without its scheme, or the query alone."""
    text = "".join(str(address or "").split()).partition("#")[0]
    return text.partition("?")[2] if "?" in text else text


_REASONS_ZH = {
    NO_ANSWER: "这个地址不含登录结果",
    ANOTHER_SIGN_IN: "这个地址属于另一次登录",
    ALREADY_ENDED: "这次登录已经结束",
}


def _answer_page(problem: Optional[str], accept_language: str) -> str:
    """The page the browser ends on, in Chinese for a browser that asks for it first."""
    zh = accept_language.strip().lower().startswith("zh")
    if problem is None:
        title = "已收到登录结果" if zh else "Sign-in received"
        said = "可以关闭这个标签页，回到 OpenProgram。" if zh else "You can close this tab and return to OpenProgram."
    else:
        title = "登录没有完成" if zh else "The sign-in was not finished"
        said = _REASONS_ZH.get(problem, problem) if zh else problem
        said += "。请回到 OpenProgram 重新连接。" if zh else ". Return to OpenProgram and connect again."
    return (
        f"<!doctype html><html lang='{'zh-CN' if zh else 'en'}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>OpenProgram — {title}</title>"
        "<style>:root{color-scheme:light dark}body{font-family:system-ui;padding:48px 24px;max-width:560px;"
        "margin:auto}h1{font-size:20px}p{overflow-wrap:anywhere}</style>"
        f"</head><body><h1>{title}</h1><p>{html.escape(said, quote=True)}</p></body></html>"
    )


def _validate_auth_url(url: str) -> str:
    """Ensure an MCP OAuth authorization URL uses http:// or https:// before recording or opening it."""
    if not isinstance(url, str):
        raise ValueError("MCP OAuth authorization URL must be a string")
    cleaned = url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError("MCP OAuth authorization URL contains invalid control characters")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Refusing non-HTTP(S) MCP OAuth authorization URL (scheme={parsed.scheme!r})"
        )
    return cleaned


def _make_redirect_handler(callback_port: int):
    """Build a redirect handler tagged to a specific callback port so
    the headless-friendly logs / SSH hint reference the right URL.

    Returned coroutine has the signature the MCP SDK's
    ``OAuthClientProvider`` expects: ``async (url: str) -> None``.
    """
    async def _redirect(url: str) -> None:
        safe_url = _validate_auth_url(url)
        # Always remember the URL so the management API can return it
        # to a user who can't see the worker's stderr.
        _set_pending_auth_url(callback_port, safe_url)

        # Always print, even when the browser opens — saves users
        # whose default browser is the wrong one (work account vs
        # personal, etc.) from hunting for the right URL.
        print(f"\n[mcp][oauth] authorisation required.\n"  # noqa: T201 - terminal prompt
              f"  Open this URL in your browser:\n"
              f"    {safe_url}\n", file=sys.stderr)

        # SSH session detected? The redirect target
        # http://127.0.0.1:{port}/callback resolves to the LOCAL
        # machine in the user's browser, not the remote worker. Tell
        # them the exact port-forward command to bridge it. Same
        # pattern hermes-agent uses for the same problem.
        is_ssh = bool(os.getenv("SSH_CLIENT") or os.getenv("SSH_TTY"))
        if is_ssh:
            print(  # noqa: T201 - terminal prompt
                f"  Remote SSH session detected. The callback listens "
                f"on this worker's 127.0.0.1:{callback_port}, but the "
                f"browser you open will hit YOUR laptop's 127.0.0.1.\n"
                f"  Forward the port first in a separate terminal:\n"
                f"    ssh -N -L {callback_port}:127.0.0.1:{callback_port} "
                f"<user>@<this-host>\n"
                f"  Then open the URL above. Without the forward, paste the address the\n"
                f"  browser ends on into the MCP page of OpenProgram.\n",
                file=sys.stderr,
            )

        # Some launchers wait until the browser window closes. They must
        # not delay a pasted answer, the redirect, or the sign-in deadline,
        # or occupy the executor that waits for and releases the listener.
        if _can_open_browser():
            try:
                threading.Thread(target=_open_browser, args=(safe_url,),
                                 name="mcp-oauth-browser", daemon=True).start()
            except RuntimeError:
                _log.debug("could not start MCP OAuth browser thread", exc_info=True)

    return _redirect


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url, new=2)
    except Exception:  # noqa: BLE001
        # The URL is already printed; the user can open it by hand.
        _log.debug("browser open failed for MCP OAuth", exc_info=True)


def _can_open_browser() -> bool:
    """Cheap heuristic: are we somewhere a browser can actually open?

    macOS / Windows: assume yes. Linux: only when DISPLAY or
    WAYLAND_DISPLAY is set (xdg-open inside a bare ssh shell either
    errors or pops on the remote host's screen, neither useful).
    """
    from openprogram.host._platform.environment import can_open_browser

    return can_open_browser()


#: A connection that sends no request in this time is closed.
_REQUEST_SECONDS = 30.0


class _CallbackServer(ThreadingHTTPServer):
    # Each connection has its own thread: a browser opens one it sends nothing
    # on, and that one must not hold up the redirect or the end of the listener.

    # On Windows the option lets a second listener take a port another sign-in
    # waits on, and the redirect reaches either of the two. Without it the bind
    # fails there as on the other systems.
    allow_reuse_address = sys.platform != "win32"


class _Listener:
    """The HTTP server of one redirect address and the sign-ins that wait there."""

    def __init__(self, host: str, port: int) -> None:
        self.waiting: list[LocalhostCallback] = []
        self._taking = threading.Lock()  # one answer at a time
        self.server = _CallbackServer((host, port), _handler_of(self))
        self.address = (host, self.server.server_address[1])
        self.thread = threading.Thread(
            target=self.server.serve_forever, name=f"mcp-oauth-callback:{self.address[1]}", daemon=True)
        self.thread.start()

    def take(self, query: str) -> Optional[str]:
        """Give the answer in ``query`` to the sign-in it belongs to; why there is none, or None."""
        with self._taking:
            return self._give(query)

    def _give(self, query: str) -> Optional[str]:
        state, waiting = _state_of(query), list(self.waiting)
        asked = next((one for one in waiting if state is not None and one.expected_state == state), None)
        if asked is None and len(waiting) == 1:
            asked = waiting[0]
        if asked is None:
            return ANOTHER_SIGN_IN if state else NO_ANSWER
        message = asked.take(query)
        if message == NO_ANSWER and state is not None:
            asked._result_event.set()  # the authorization server sent neither a code nor an error
        return message or asked.refusal

    def close(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
        if self.thread.is_alive():
            self.thread.join(timeout=2)


#: The listeners by redirect address. The lock is held while one opens or
#: closes, so that a sign-in never finds the port of one that is closing.
_listeners: dict[tuple[str, int], _Listener] = {}
_listeners_lock = threading.Lock()


class LocalhostCallback:
    """Ephemeral HTTP server that captures the OAuth redirect.

    Usage::

        cb = LocalhostCallback(port=0)
        await cb.start()
        try:
            # Pass cb.redirect_uri to OAuthClientProvider via the
            # client_metadata.redirect_uris; pass cb.wait to its
            # callback_handler.
            ...
        finally:
            await cb.close()

    ``port=0`` picks a free ephemeral port; explicit ports are needed
    only when the MCP server pre-allowlists redirect URIs.

    ``expected_state`` is the ``state`` of the sign-in it waits for, set before
    ``start``. A request with another one belongs to no sign-in here and ends
    nothing. Two that both have one can wait at the same address.
    """

    def __init__(self, *, port: int = 0,
                 host: str = "127.0.0.1",
                 timeout: float = 300.0) -> None:
        self._host = host
        self._requested_port = int(port)
        self._timeout = float(timeout)

        # Populated in start():
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._result_event = threading.Event()
        self._code: Optional[str] = None
        self._state: Optional[str] = None
        self._error: Optional[str] = None
        self._port: int = 0
        self._listener: Optional[_Listener] = None
        self._closed = False
        self.expected_state: Optional[str] = None

    @property
    def port(self) -> int:
        return self._port

    @property
    def redirect_uri(self) -> str:
        return f"http://{self._host}:{self._port}/callback"

    async def start(self) -> None:
        """Listen at the redirect address. ``OSError`` when something else has its port."""
        await asyncio.to_thread(self._open)

    def _open(self) -> None:
        port = self._requested_port or _pick_free_port(self._host)
        with _listeners_lock:
            if self._closed:
                return
            listener = _listeners.get((self._host, port))
            if listener is None or any(one.expected_state is None for one in (self, *listener.waiting)):
                listener = _Listener(self._host, port)
                _listeners[listener.address] = listener
            listener.waiting.append(self)
            self._listener, self._port = listener, listener.address[1]
            self._server, self._thread = listener.server, listener.thread

    async def wait(self) -> tuple[str, Optional[str]]:
        """Block until the redirect arrives (or timeout).

        Returns ``(code, state)`` on success; raises on timeout or
        OAuth error response.
        """
        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(
            None, self._result_event.wait, self._timeout,
        )
        if not ok:
            raise TimeoutError(
                f"OAuth callback not received within {self._timeout}s"
            )
        if self._error:
            raise RuntimeError(f"OAuth error: {self._error}")
        if not self._code:
            raise RuntimeError("OAuth callback missing 'code' parameter")
        return self._code, self._state

    def take(self, query: str) -> Optional[str]:
        """Take the sign-in's answer from the query of the redirect address;
        why it is none, or None. Usable from any thread."""
        values = urllib.parse.parse_qs(query)
        code, state, error = (values.get(key, [None])[0] for key in ("code", "state", "error"))
        # An authorization server may leave the state out of an error.
        if self.expected_state is not None and state != self.expected_state and not (error and state is None):
            return ANOTHER_SIGN_IN if state else NO_ANSWER
        if not error and not code:
            return NO_ANSWER
        if self._result_event.is_set():
            return ALREADY_ENDED
        if error:
            described = values.get("error_description", [""])[0]
            self._error = f"{error}: {described}" if described else error
        else:
            self._code, self._state = code, state
        _clear_pending_auth_url(self._port or self._requested_port, self.expected_state)
        self._result_event.set()
        return None

    @property
    def refusal(self) -> Optional[str]:
        """The error the authorization server sent back."""
        return self._error

    async def close(self) -> None:
        # A canceled async waiter leaves its executor Event.wait running.
        # Release it without manufacturing an authorization result.
        self._result_event.set()
        self._closed = True
        _clear_pending_auth_url(self._port or self._requested_port, self.expected_state)
        await asyncio.to_thread(self._leave)

    def _leave(self) -> None:
        with _listeners_lock:
            listener, self._listener, self._server, self._thread = self._listener, None, None, None
            if listener is None:
                return
            listener.waiting.remove(self)
            if not listener.waiting:
                _listeners.pop(listener.address, None)
                listener.close()


def _handler_of(listener: _Listener) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        timeout = _REQUEST_SECONDS

        # Silence the default stderr access-log spam.
        def log_message(self, fmt, *args):  # noqa: N802 — stdlib signature
            return

        def do_GET(self):  # noqa: N802 — stdlib signature
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in ("/callback", "/"):
                self.send_response(404)
                self.end_headers()
                return
            problem = listener.take(parsed.query)
            payload = _answer_page(problem, self.headers.get("Accept-Language") or "").encode("utf-8")
            self.send_response(400 if problem else 200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return _Handler


def _pick_free_port(host: str) -> int:
    """Reserve and immediately release a free TCP port. There is a
    tiny race window between release and HTTPServer's own bind, but
    the cost of a stale collision (OAuth flow fails, user retries) is
    much lower than the cost of a longer-held socket.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, 0))
    port = s.getsockname()[1]
    s.close()
    return port
