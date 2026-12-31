"""The passage ``/via/<machine>/``: a computer paired with this one, reached as an address of its own.

A client that shows several computers (the phone) keeps one connection to each.
A computer that only this one can reach has the address
``<this computer>/via/<its id in the list of machines>``: what follows goes there
as if the client had asked there, and the answer comes back, request, answer and
WebSocket frames byte for byte. ``forward`` and ``http_proxy`` serve the merged
lists instead, where a page names no computer.

* **For the owner only.** A credential with less than the owner's access is
  refused before the computer is looked up, and so is a browser's cookie: what
  another computer answers must not run as a page of this one.
* **One step only.** Everything sent on carries ``REMOTE_HOP_HEADER``; a request
  that has it, or that names a passage again, is refused, and an action sent
  through a passage is not forwarded further (``forward.stays_here``).
* **The client's credential stays here.** The other computer gets this one's,
  from their pairing. How that computer signs devices in and lets them go is
  not reached through a passage: it would be done in this computer's name.
* **Both sides end together.** When the client goes, the revoked client's too,
  its request there ends; when the other computer closes, or its pairing here is
  removed, the client is told.

An answer of the passage itself is JSON with an ``error``: 403
``passage_owner_only``, ``passage_one_step`` or ``passage_not_served``, 404
``machine_unknown``, 424 ``machine_revoked`` (the other computer no longer
accepts this one; a 401 would say so of the client), 503 ``machine_unreachable``
and 502 ``machine_connection_lost``.

Design: docs/reference/design/integrations/remote-openprogram.html
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import re
import ssl
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any
from urllib.parse import quote, unquote

from openprogram.host._platform.asyncio import run_in_background
from openprogram.interfaces.server.owner_auth import _http_response, _websocket_response
from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.remote_machines.http_proxy import _STRIPPED_REQUEST_HEADERS, REMOTE_SESSION_HEADER
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER

_log = logging.getLogger(__name__)

PREFIX = "/via"
_PATH = re.compile(rb"^/via/([^/]+)(/.*)?$", re.S)
#: How a computer signs devices in and lets them go. ``http_proxy`` keeps more here, for a page that names no computer.
_SIGN_IN_PREFIXES = ("/api/auth/", "/api/devices/", "/api/remote-access")

#: Headers of the client's own connection or sign-in. Its length and the conversation it names go on.
_NOT_SENT_ON = (_STRIPPED_REQUEST_HEADERS - {"content-length", REMOTE_SESSION_HEADER}) | {
    "expect", "forwarded", "x-api-key", "x-goog-api-key", "x-real-ip"}
#: Headers of the connection to the other computer; this one writes its own date and name.
_NOT_SENT_BACK = frozenset({
    "connection", "date", "keep-alive", "proxy-authenticate", "server", "set-cookie", "te", "trailers",
    "transfer-encoding", "upgrade"})

#: Seconds an unused connection to another computer is kept: less than its Worker keeps it.
IDLE_SECONDS = 3.0
#: Lightweight probe routes get a tighter connect/challenge timeout so offline peers fail fast.
PROBE_PATHS = frozenset({"/api/auth/session"})
PROBE_CONNECT_TIMEOUT_SECONDS = 3.0
#: Short-TTL unreachable circuit breaker per ``(machine_id, route)``.
UNREACHABLE_THRESHOLD = 2
UNREACHABLE_COOLDOWN_SECONDS = 20.0
#: The close code of a revoked device, as its Worker sends it, and what the client hears instead: not it was revoked.
_REVOKED, REVOKED_THERE = 4401, 4424


class _Refused(Exception):
    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status, self.error = status, error


class _ClientGone(Exception):
    """The client left while its request was read."""


# ---- where a request goes ------------------------------------------------------


def _headers(scope: dict) -> dict[str, str]:
    return {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers") or ()}


def _split(scope: dict) -> tuple[str, bytes]:
    """``(machine id, path there)``, the path as it was written."""
    raw = scope.get("raw_path") or quote(str(scope.get("path") or "")).encode("ascii")
    found = _PATH.match(raw.split(b"?", 1)[0])
    if found is None:
        raise _Refused(404, "machine_unknown")
    # An address kept from before two entries of that computer became one.
    return links.current_id(unquote(found.group(1).decode("latin-1"))), found.group(2) or b"/"


def _admit(scope: dict) -> tuple[str, bytes]:
    """The computer and the path a request names, once it may take the passage."""
    from openprogram.interfaces.server.rbac import limited_access

    headers = _headers(scope)
    if limited_access(scope) or "authorization" not in headers:
        raise _Refused(403, "passage_owner_only")
    machine_id, path = _split(scope)
    named, query = unquote(path.decode("latin-1")), (scope.get("query_string") or b"").decode("latin-1")
    if REMOTE_HOP_HEADER in headers or named == PREFIX or named.startswith(PREFIX + "/"):
        raise _Refused(403, "passage_one_step")
    if (named != "/api/auth/session" and (named + "/").startswith(_SIGN_IN_PREFIXES)
            # A path that is resolved on the way would not be the one judged here.
            or any(part in (".", "..") for part in named.split("/"))
            or any(_credential(headers) in text for text in (named, query, unquote(query)))):
        raise _Refused(403, "passage_not_served")
    return machine_id, path


def _credential(headers: dict[str, str]) -> str:
    """What the client signed in with."""
    return headers["authorization"].rpartition(" ")[2] or headers["authorization"]


def _paired(machine_id: str) -> tuple[list[str], str]:
    """The addresses of a computer paired here, the one in use first, and this computer's credential there."""
    from openprogram.host.machines import get_machine
    from openprogram.host.machines.peer import credential, is_paired

    machine = get_machine(machine_id)
    if machine is None or not machine.enabled or not is_paired(machine):
        raise _Refused(404, "machine_unknown")
    routes, token = credential(machine)
    if not routes or not token:
        raise _Refused(424, "machine_revoked")
    known = links.route_of(machine_id)
    return sorted(routes, key=lambda route: route != known), token


# ---- requests --------------------------------------------------------------------


class _Kept:
    """An HTTP client for one address, and how many requests use it now."""

    def __init__(self, client: Any) -> None:
        self.client, self.uses = client, 0
        self.closing: asyncio.TimerHandle | None = None


# (loop, address, proxy, TLS context) -> its client. One is closed soon after its last request, so a changed
# proxy, certificate store or address leaves nothing behind.
_clients: dict[tuple, _Kept] = {}
# (machine_id, route) -> consecutive connect failures, and monotonic expiry of the cooldown.
_unreachable_strikes: dict[tuple[str, str], int] = {}
_unreachable_until: dict[tuple[str, str], float] = {}


def _is_probe_path(path: bytes) -> bool:
    return unquote(path.decode("latin-1")) in PROBE_PATHS


def _is_unreachable(machine_id: str, route: str, now: float | None = None) -> bool:
    key = (machine_id, route)
    until = _unreachable_until.get(key)
    if until is None:
        return False
    current = time.monotonic() if now is None else now
    if current < until:
        return True
    _unreachable_until.pop(key, None)
    return False


def _note_unreachable(machine_id: str, route: str, now: float | None = None) -> None:
    key = (machine_id, route)
    strikes = _unreachable_strikes.get(key, 0) + 1
    _unreachable_strikes[key] = strikes
    if strikes >= UNREACHABLE_THRESHOLD:
        current = time.monotonic() if now is None else now
        _unreachable_until[key] = current + UNREACHABLE_COOLDOWN_SECONDS


def clear_unreachable(machine_id: str, route: str | None = None) -> None:
    """Clear unreachable circuit-breaker state for ``machine_id`` (or one ``route``)."""
    if route is not None:
        key = (machine_id, route)
        _unreachable_strikes.pop(key, None)
        _unreachable_until.pop(key, None)
        return
    for table in (_unreachable_strikes, _unreachable_until):
        for key in [k for k in table if k[0] == machine_id]:
            table.pop(key, None)


def _proxy_for(route: str) -> str | None:
    if links._is_local_route(route):
        return None
    from openprogram.host.machines.peer import proxy_for_route

    return proxy_for_route(route)


@contextlib.asynccontextmanager
async def _client(httpx: Any, route: str) -> AsyncIterator[Any]:
    loop = asyncio.get_running_loop()
    proxy = None if links._is_local_route(route) else await asyncio.to_thread(_proxy_for, route)
    secure = route.startswith("https://") or (proxy or "").startswith("https://")
    tls = await links._tls_context() if secure else None
    key = (loop, route, proxy, tls)
    kept = _clients.get(key)
    if kept is None:
        # Without a context of its own each client loads the trust store.
        verify = tls or ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        kept = _clients[key] = _Kept(httpx.AsyncClient(
            verify=verify, trust_env=False, follow_redirects=False,
            # A context is only for the connection to a proxy that is itself reached over TLS.
            proxy=httpx.Proxy(proxy, ssl_context=tls if proxy.startswith("https://") else None) if proxy else None,
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=8, keepalive_expiry=IDLE_SECONDS),
            # An answer may take as long as one asked there: the client decides how long it waits.
            timeout=httpx.Timeout(None, connect=4.0 if links._is_local_route(route) else 12.0)))
    if kept.closing is not None:
        kept.closing.cancel()
        kept.closing = None
    kept.uses += 1
    try:
        yield kept.client
    finally:
        kept.uses -= 1
        if not kept.uses:
            kept.closing = loop.call_later(IDLE_SECONDS, _close_client, key)


def _close_client(key: tuple) -> None:
    kept = _clients.pop(key, None)
    if kept is not None:
        run_in_background(kept.client.aclose(), what="closing an unused connection to another computer")


def _sent_on(scope: dict, token: str) -> list[tuple[bytes, bytes]]:
    """The client's headers without its connection's and its sign-in, and with this computer's credential."""
    headers = _headers(scope)
    own = _credential(headers)
    dropped = _NOT_SENT_ON | {name.strip().lower() for name in headers.get("connection", "").split(",")}
    kept = [(name, value) for name, value in scope.get("headers") or ()
            if (text := name.decode("latin-1").lower()) not in dropped and not text.startswith("x-forwarded-")
            and own not in value.decode("latin-1")]
    return [*kept, (b"authorization", f"Bearer {token}".encode("latin-1")),
            (REMOTE_HOP_HEADER.encode("latin-1"), b"1")]


_UNSET = object()


def _trusted(route: str, token: str, *, timeout: float | None = None, proxy: Any = _UNSET) -> bool:
    from openprogram.host.machines import peer, proof  # Not before a passage is used: every process loads this module.

    resolved_proxy = (None if links._is_local_route(route) else peer.proxy_for_route(route)) if proxy is _UNSET else proxy
    through: dict[str, Any] = {"trust_env": False, "proxy": resolved_proxy}
    if timeout is None:
        return proof.trusted(route, token, **through)
    row = proof.row_of(token)
    if not row or time.monotonic() - proof._recent.get((route, row), float("-inf")) < proof.RECENT_SECONDS:
        return True
    machine = proof._machine_of(row)
    return machine is None or not machine.proves or proof.admits(route, token, timeout=timeout, **through)


async def _carry_request(scope: dict, receive, send, ended: asyncio.Event) -> None:
    machine_id, path = _admit(scope)
    routes, token = await asyncio.to_thread(_paired, machine_id)
    # The first request loads the library: neither as the Worker starts nor on the event loop.
    httpx = await asyncio.to_thread(importlib.import_module, "httpx")
    headers = _sent_on(scope, token)
    query = scope.get("query_string") or b""
    named = _headers(scope)
    has_body = "transfer-encoding" in named or named.get("content-length", "0") != "0"
    probe_timeout = PROBE_CONNECT_TIMEOUT_SECONDS if _is_probe_path(path) else None
    read = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise _ClientGone
            more = bool(message.get("more_body"))
            if message.get("body"):
                yield message["body"]
        read.set()

    async def exchange() -> None:
        for route in routes:
            if _is_unreachable(machine_id, route):
                continue
            try:
                trusted = (await asyncio.to_thread(_trusted, route, token)
                           if probe_timeout is None
                           else await asyncio.to_thread(_trusted, route, token, timeout=probe_timeout))
                if not trusted:
                    continue
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, httpx.TimeoutException):
                _note_unreachable(machine_id, route)
                continue
            except httpx.HTTPError:
                continue
            async with _client(httpx, route) as client:
                connect_timeout = (probe_timeout if probe_timeout is not None
                                   else (4.0 if links._is_local_route(route) else 12.0))
                request = httpx.Request(
                    scope["method"], httpx.URL(route).copy_with(raw_path=path + (b"?" + query if query else b"")),
                    headers=headers, content=body() if has_body else None,
                    extensions={"timeout": httpx.Timeout(None, connect=connect_timeout).as_dict()})
                try:
                    answer = await client.send(request, stream=True)
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError):
                    _note_unreachable(machine_id, route)
                    continue  # Nothing was sent yet, so another address may take the request.
                except httpx.TransportError as exc:
                    _log.debug("a request to %s was cut off: %s", machine_id, type(exc).__name__)
                    raise _Refused(502, "machine_connection_lost") from None
                clear_unreachable(machine_id, route)
                try:
                    await _carry_answer(httpx, answer, send)
                finally:
                    await answer.aclose()
                return
        raise _Refused(503, "machine_unreachable")

    async def gone() -> None:
        if has_body:
            await read.wait()
        while (await receive())["type"] != "http.disconnect":
            pass

    await _until_one_ends(exchange(), gone(), ended.wait())


async def _carry_answer(httpx: Any, answer: Any, send) -> None:
    head = [(name, value) for name, value in answer.headers.raw if name.decode("latin-1").lower() not in _NOT_SENT_BACK]
    if answer.status_code == 401:
        content = await answer.aread()
        with contextlib.suppress(ValueError, AttributeError):
            if json.loads(content).get("error") == "authentication_required":
                raise _Refused(424, "machine_revoked")
        head = [(name, value) for name, value in head
                if name.lower() not in (b"content-encoding", b"content-length")]
        await send({"type": "http.response.start", "status": 401, "headers": head})
        await send({"type": "http.response.body", "body": content})
        return
    await send({"type": "http.response.start", "status": answer.status_code, "headers": head})
    try:
        async for chunk in answer.aiter_raw():
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
    except httpx.TransportError as exc:
        # Returning before the last part ends the client's connection too, so it sees an answer cut short.
        _log.debug("an answer from another computer was cut off: %s", type(exc).__name__)
        return
    await send({"type": "http.response.body", "body": b""})


async def _until_one_ends(*works) -> None:
    """Run the works together; when the first ends the others are cancelled, and its failure is the outcome."""
    tasks = [asyncio.ensure_future(work) for work in works]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        finished = [task for task in tasks if task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in finished:
        if not task.cancelled() and (failure := task.exception()) is not None:
            raise failure


# ---- the WebSocket -----------------------------------------------------------------


async def _carry_socket(scope: dict, receive, send, ended: asyncio.Event) -> None:
    machine_id, path = _admit(scope)
    if path != b"/ws":
        raise _Refused(403, "passage_not_served")
    routes, token = await asyncio.to_thread(_paired, machine_id)
    closed = (await asyncio.to_thread(importlib.import_module, "websockets.exceptions")).ConnectionClosed
    try:
        _route, there = await links.open_best_socket(routes, token, preferred=links.route_of(machine_id), known=True)
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
            raise _Refused(424, "machine_revoked") from None
        raise _Refused(503, "machine_unreachable") from None

    left = 1000

    async def from_client() -> None:
        nonlocal left
        while (message := await receive())["type"] != "websocket.disconnect":
            if message["type"] == "websocket.receive":
                text = message.get("text")
                await there.send(text if text is not None else message.get("bytes") or b"")
        left = message.get("code") or 1000

    async def from_there() -> None:
        while True:
            frame = await there.recv()
            await send({"type": "websocket.send", "text" if isinstance(frame, str) else "bytes": frame})

    try:
        await send({"type": "websocket.accept"})
        # OSError: the client's connection broke under a frame.
        with contextlib.suppress(closed, OSError):
            await _until_one_ends(from_client(), from_there(), ended.wait())
        # Its own end is what it said; none was said when this side ended first.
        code = there.close_code
        if code is not None or ended.is_set():
            code = {_REVOKED: REVOKED_THERE, None: 1001, 1005: 1000, 1006: 1011}.get(code, code)
            with contextlib.suppress(OSError, RuntimeError):
                await send({"type": "websocket.close", "code": code})
    finally:
        # The codes a peer may send; the others only describe how a connection ended.
        await there.close(left if left in (1000, 1001) or 3000 <= left < 5000 else 1001)


# ---- the application ------------------------------------------------------------------

# machine id -> what is open through it now
_open: dict[str, set[asyncio.Event]] = {}


@contextlib.contextmanager
def _counted(machine_id: str) -> Iterator[asyncio.Event]:
    ended = asyncio.Event()
    through = _open.setdefault(machine_id, set())
    through.add(ended)
    try:
        yield ended
    finally:
        through.discard(ended)
        if not through and _open.get(machine_id) is through:
            del _open[machine_id]


def end(machine_id: str) -> None:
    """Close what is open to a computer that is not paired here any more, or is switched off."""
    clear_unreachable(machine_id)
    for ended in _open.get(machine_id, ()):
        ended.set()


async def passage(scope: dict, receive, send) -> None:
    """The ASGI application served at ``/via``."""
    socket = scope["type"] == "websocket"
    started = False

    async def sender(message: dict) -> None:
        nonlocal started
        started = True
        await send(message)

    try:
        with _counted(_split(scope)[0]) as ended:
            await (_carry_socket if socket else _carry_request)(scope, receive, sender, ended)
            if ended.is_set() and not started:
                raise _Refused(404, "machine_unknown")
    except _ClientGone:
        return
    except _Refused as refused:
        if started:
            return
        if socket:
            await _websocket_response(send, refused.status, refused.error, scope)
        else:
            await _http_response(send, refused.status, refused.error)


__all__ = ["PREFIX", "REVOKED_THERE", "clear_unreachable", "end", "passage"]
